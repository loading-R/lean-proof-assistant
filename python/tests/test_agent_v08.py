#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent.py v0.8 单测：mathlib-query 查证块 + 流式过滤 + 工具循环 + 第三模式 + fill 未知名修复。

覆盖（PROTOCOL.md §20.2 / §20.3）：
- extract_mathlib_queries / strip_mathlib_query_blocks：围栏识别（mathlib-query /
  mathlib_query、大小写/空白容忍、跨行、未闭合、普通 ```lean 块不受影响）、
  JSON/字段/数量/长度校验、非法错误说明；
- MathlibQueryStreamFilter + `_stream_into(filter_mathlib=True)`：100 段流式、
  跨 delta 的 query 块、未闭合尾部块、被扣留的潜在开围栏前缀、普通代码块；
- generate_with_mathlib_queries：首轮 query → 查证 → 二轮最终；两轮用完；非法
  JSON 重试；格式错误 + 合法块同轮；取消（首轮/第二轮）；LLMError 上抛；
  usage / finish_reason / meta；messages 原地追加 assistant+user；
- run_chat：mathlib_lookup 模式（不跑 Lean、done.lean.checked=false、带
  provider/model）；fill / explain 回归；fill 未知名修复（查证结果附到修复 prompt、
  无结果 fallback 文案、不改变 3 次尝试/机械判定）、fill 修复轮工具循环；
- 真实 prompts/ 三个模式文件加载回归（prompts-v08 已落盘）。
"""

import os
import sys
import threading
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_DIR = os.path.dirname(_HERE)
_PROJECT_ROOT = os.path.dirname(_PYTHON_DIR)
sys.path.insert(0, _PYTHON_DIR)

import agent  # noqa: E402
import llm_client  # noqa: E402
import modes  # noqa: E402
import prompts  # noqa: E402

PROMPT_DATA = {
    "system": "系统提示词",
    "mode": "当前模式提示词",
    "system_path": "/tmp/system.md",
    "mode_path": "/tmp/mode.md",
    "warnings": [],
}

FAKE_ENV = {
    "kind": "lake",
    "path": "/tmp/mathlib",
    "is_mathlib": True,
    "toolchain": "v4.30.0",
}

CONTEXT_FILE = "import Mathlib\n\ntheorem t : True := by\n  sorry\n"

EVEN_ADD_TYPE = (
    "∀ {α : Type u_1} [inst : AddCommSemigroup α] {a b : α}, "
    "Even a → Even b → Even (a + b)"
)
DEFAULT_LOOKUP = {
    "ok": True,
    "verified": [{
        "name": "Even.add",
        "type": EVEN_ADD_TYPE,
        "module": "Mathlib.Algebra.Group.Even",
        "doc": "",
        "source": "local",
        "verified": True,
    }],
    "missing": [],
    "related": [],
    "errors": [],
    "local_verified": True,
    "loogle_ok": True,
    "suggestions": [],
}

QUERY_ROUND = (
    "我先查证一下。\n\n"
    "```mathlib-query\n"
    '{"names": ["Even.add"], "queries": ["Even _ → Even _ → Even (_ + _)"]}\n'
    "```\n"
)
QUERY_ONLY = (
    "```mathlib-query\n"
    '{"names": ["Even.add"], "queries": ["Even _ → Even _ → Even (_ + _)"]}\n'
    "```\n"
)
FINAL_ANSWER = "两个偶数之和是偶数，用 `Even.add`（本地已核实）。"
FINAL_ANSWER_WITH_CODE = (
    "用 `Even.add` 即可。\n\n"
    "```lean\nexample : Even (2 + 2) := by\n  exact Even.add (by decide) (by decide)\n```\n"
)


def _lookup_result(verified=None, missing=None, related=None, errors=None,
                   local_verified=True, loogle_ok=True, suggestions=None):
    return {
        "ok": True,
        "verified": list(verified) if verified is not None else [],
        "missing": list(missing) if missing is not None else [],
        "related": list(related) if related is not None else [],
        "errors": list(errors) if errors is not None else [],
        "local_verified": bool(local_verified),
        "loogle_ok": bool(loogle_ok),
        "suggestions": list(suggestions) if suggestions is not None else [],
    }


def _text_factory(texts, finish_reasons=None, chunk_size=None):
    """按调用顺序返回 texts[i]；可切成 chunk_size 个字符的 delta。"""
    calls = []

    def factory(**kwargs):
        index = len(calls)
        # 快照 messages：工具循环会原地追加，调用方事后看到的必须是当时那一轮
        snapshot = dict(kwargs)
        snapshot["messages"] = list(kwargs.get("messages") or [])
        calls.append(snapshot)
        text = texts[index] if index < len(texts) else ""
        reason = "stop"
        if finish_reasons and index < len(finish_reasons):
            reason = finish_reasons[index]

        def generator():
            if chunk_size and chunk_size > 0:
                for pos in range(0, len(text), chunk_size):
                    yield {"delta": text[pos:pos + chunk_size]}
            elif text:
                yield {"delta": text}
            yield {
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15},
                "finish_reason": reason,
            }

        return generator()

    return factory, calls


def _ok_check():
    return {
        "checked": True, "ok": True, "env": "/tmp/mathlib",
        "toolchain": "v4.30.0", "errors": [],
        "warnings": [{"line": 3, "column": 1, "severity": "warning",
                      "message": "declaration uses 'sorry'"}],
        "duration_ms": 5, "exit_code": 0,
    }


def _err_check(message="unknown tactic", line=3):
    return {
        "checked": True, "ok": False, "env": "/tmp/mathlib",
        "toolchain": "v4.30.0",
        "errors": [{"line": line, "column": 2, "severity": "error",
                    "message": message}],
        "warnings": [], "duration_ms": 5, "exit_code": 1,
    }


def _fragment(body_lines, name="t", statement="True"):
    body = "\n".join("  " + line for line in body_lines)
    return "```lean\ntheorem {name} : {statement} := by\n{body}\n```\n".format(
        name=name, statement=statement, body=body)


def _payload(mode, text, context_content=CONTEXT_FILE, **options):
    options.setdefault("max_tokens", 4096)
    payload = {"mode": mode, "text": text, "options": options}
    if context_content is not None:
        payload["context"] = {"file_name": "Exercises.lean",
                              "file_content": context_content}
    return payload


def _run_tool_loop(texts, lookup_result=None, chunk_size=None, finish_reasons=None,
                   max_query_rounds=2, messages=None, cancel_event=None):
    factory, calls = _text_factory(texts, finish_reasons=finish_reasons,
                                   chunk_size=chunk_size)
    events = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
             "reasoning_tokens": 0}
    meta = {}
    messages = messages if messages is not None else [
        {"role": "user", "content": "测试问题"}]
    lookup_mock = mock.Mock(return_value=lookup_result or dict(DEFAULT_LOOKUP))
    with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory), \
            mock.patch.object(agent.mathlib_lookup, "lookup", lookup_mock):
        result = agent.generate_with_mathlib_queries(
            messages, agent.normalize_options({"max_tokens": 4096}),
            "sk-test", "https://api.example.com", events.append,
            cancel_event or threading.Event(), usage, meta,
            project_root="/tmp/project", max_query_rounds=max_query_rounds,
        )
    return {"result": result, "events": events, "calls": calls, "meta": meta,
            "usage": usage, "messages": messages, "lookup": lookup_mock}


class _RunHarness:
    """跑一次 run_chat 并收集事件（mock 提示词 / API 配置 / LLM / Lean / lookup）。"""

    def __init__(self, payload, cancel_event=None):
        self.payload = payload
        self.events = []
        self.cancel_event = cancel_event or threading.Event()

    def emit(self, event):
        self.events.append(dict(event))

    def run(self):
        with mock.patch.object(agent.prompts, "load_prompts", return_value=PROMPT_DATA), \
                mock.patch.object(agent.config, "resolve_api_key", return_value="sk-test"), \
                mock.patch.object(agent.config, "resolve_base_url",
                                  return_value="https://api.example.com"):
            agent.run_chat(
                self.payload, self.emit, self.cancel_event,
                project_root="/tmp/project", prompts_dir="/tmp/prompts",
            )
        return self.events

    def topics(self):
        return [event.get("event") for event in self.events]

    def done(self):
        for event in self.events:
            if event.get("event") == "done":
                return event
        return None

    def errors(self):
        return [event for event in self.events if event.get("event") == "error"]

    def statuses(self):
        return [event.get("text", "") for event in self.events
                if event.get("event") == "status"]

    def deltas(self):
        return "".join(event.get("text", "") for event in self.events
                       if event.get("event") == "delta")


def _run_chat(texts, payload, lookup_result=None, chunk_size=None,
              finish_reasons=None, find_env=None, check_results=None,
              cancel_event=None):
    factory, calls = _text_factory(texts, finish_reasons=finish_reasons,
                                   chunk_size=chunk_size)
    harness = _RunHarness(payload, cancel_event=cancel_event)
    lookup_mock = mock.Mock(return_value=lookup_result or dict(DEFAULT_LOOKUP))
    with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory), \
            mock.patch.object(agent.mathlib_lookup, "lookup", lookup_mock), \
            mock.patch.object(agent.lean_runner, "find_env",
                              return_value=find_env) as env_mock, \
            mock.patch.object(agent.lean_runner, "check_code",
                              side_effect=check_results or []) as check_mock:
        harness.run()
    return {"harness": harness, "events": harness.events, "calls": calls,
            "lookup": lookup_mock, "env": env_mock, "check": check_mock}


# ---------------------------------------------------------------------------
# 查证块解析 / 剥离
# ---------------------------------------------------------------------------


class TestQueryBlockParsing(unittest.TestCase):
    def test_valid_block_with_preamble_and_trailing(self):
        raw = (
            "我先查证一下。\n"
            "```mathlib-query\n"
            '{"names": ["Even.add"], "queries": ["Even _ → Even _ → Even (_ + _)"]}\n'
            "```\n"
            "现在给答案。"
        )
        parsed = agent.extract_mathlib_queries(raw)
        self.assertTrue(parsed["has_query_blocks"])
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(parsed["queries"], [{
            "names": ["Even.add"],
            "queries": ["Even _ → Even _ → Even (_ + _)"],
        }])
        self.assertEqual(parsed["clean_text"], "我先查证一下。\n现在给答案。")
        self.assertNotIn("mathlib-query", parsed["clean_text"])
        self.assertNotIn("Even _", parsed["clean_text"])
        self.assertEqual(len(parsed["blocks"]), 1)
        block = parsed["blocks"][0]
        self.assertTrue(block["valid"])
        self.assertTrue(block["closed"])
        self.assertEqual(block["names"], ["Even.add"])

    def test_marker_variants_and_whitespace(self):
        for marker in ("mathlib-query", "mathlib_query", "MATHLIB-QUERY",
                       "Mathlib_Query"):
            raw = "  ```  {m}  \n{{\"names\": [\"Even.add\"]}}\n  ```  \n".format(m=marker)
            parsed = agent.extract_mathlib_queries(raw)
            self.assertTrue(parsed["has_query_blocks"], marker)
            self.assertEqual(parsed["errors"], [], marker)
            self.assertEqual(parsed["queries"][0]["names"], ["Even.add"], marker)
            self.assertEqual(parsed["clean_text"].strip(), "", marker)

    def test_crlf_block(self):
        raw = "前文\r\n```mathlib-query\r\n{\"names\": [\"Even.add\"]}\r\n```\r\n后文\r\n"
        parsed = agent.extract_mathlib_queries(raw)
        self.assertEqual(parsed["queries"][0]["names"], ["Even.add"])
        self.assertEqual(parsed["clean_text"], "前文\r\n后文\r\n")

    def test_optional_fields_empty_and_null(self):
        parsed = agent.extract_mathlib_queries(
            "```mathlib-query\n{\"names\": [\"Even.add\"], \"queries\": null}\n```\n")
        self.assertEqual(parsed["queries"][0], {"names": ["Even.add"], "queries": []})
        self.assertEqual(parsed["errors"], [])
        parsed2 = agent.extract_mathlib_queries(
            "```mathlib-query\n{\"queries\": [\"add_comm\"]}\n```\n")
        self.assertEqual(parsed2["queries"][0], {"names": [], "queries": ["add_comm"]})

    def test_invalid_json_reports_error(self):
        parsed = agent.extract_mathlib_queries(
            "```mathlib-query\n{names: [Even.add]}\n```\n")
        self.assertTrue(parsed["has_query_blocks"])
        self.assertEqual(parsed["queries"], [])
        self.assertTrue(parsed["errors"])
        self.assertIn("JSON 解析失败", parsed["errors"][0])
        self.assertFalse(parsed["blocks"][0]["valid"])
        self.assertEqual(parsed["clean_text"], "")

    def test_invalid_payload_shapes(self):
        cases = [
            ("```mathlib-query\n[1, 2]\n```\n", "JSON 对象"),
            ("```mathlib-query\n{}\n```\n", "至少"),
            ("```mathlib-query\n{\"names\": \"Even.add\"}\n```\n", "names 必须是字符串数组"),
            ("```mathlib-query\n{\"queries\": \"add_comm\"}\n```\n", "queries 必须是字符串数组"),
            ("```mathlib-query\n{\"names\": [1]}\n```\n", "必须是字符串"),
            ("```mathlib-query\n{\"names\": [\"\"]}\n```\n", "不能为空"),
        ]
        for raw, needle in cases:
            parsed = agent.extract_mathlib_queries(raw)
            self.assertTrue(parsed["errors"], raw)
            self.assertIn(needle, parsed["errors"][0], raw)
            self.assertEqual(parsed["queries"], [], raw)
            self.assertFalse(parsed["blocks"][0]["valid"], raw)

    def test_limits_too_many_names(self):
        names = ", ".join('"T{0}"'.format(i) for i in range(11))
        parsed = agent.extract_mathlib_queries(
            "```mathlib-query\n{{\"names\": [{0}]}}\n```\n".format(names))
        self.assertTrue(any("最多 10 个" in err for err in parsed["errors"]))
        self.assertEqual(parsed["queries"], [])

    def test_limits_too_many_queries_and_too_long(self):
        queries = ", ".join('"q{0}"'.format(i) for i in range(7))
        parsed = agent.extract_mathlib_queries(
            "```mathlib-query\n{{\"queries\": [{0}]}}\n```\n".format(queries))
        self.assertTrue(any("最多 6 条" in err for err in parsed["errors"]))

        long_query = "x" * 301
        parsed2 = agent.extract_mathlib_queries(
            "```mathlib-query\n{{\"queries\": [\"{0}\"]}}\n```\n".format(long_query))
        self.assertTrue(any("300" in err for err in parsed2["errors"]))

        long_name = "A" * 301
        parsed3 = agent.extract_mathlib_queries(
            "```mathlib-query\n{{\"names\": [\"{0}\"]}}\n```\n".format(long_name))
        self.assertTrue(any("300" in err for err in parsed3["errors"]))

    def test_invalid_name_syntax_reports_error(self):
        parsed = agent.extract_mathlib_queries(
            "```mathlib-query\n{\"names\": [\"bad name\"]}\n```\n")
        self.assertTrue(any("不是合法的 Lean 常量名" in err for err in parsed["errors"]))
        parsed2 = agent.extract_mathlib_queries(
            "```mathlib-query\n{\"names\": [\"@Even.add\"]}\n```\n")
        self.assertEqual(parsed2["errors"], [])
        self.assertEqual(parsed2["queries"][0]["names"], ["@Even.add"])

    def test_multiple_blocks_and_dedup(self):
        raw = (
            "```mathlib-query\n{\"names\": [\"Even.add\"], \"queries\": [\"Even.add\"]}\n```\n"
            "中间文字\n"
            "```mathlib_query\n{\"names\": [\"Even.add\", \"Nat.add_comm\"], \"queries\": [\"Even.add\"]}\n```\n"
            "结尾"
        )
        parsed = agent.extract_mathlib_queries(raw)
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(len(parsed["queries"]), 2)
        self.assertEqual(parsed["clean_text"], "中间文字\n结尾")
        # 工具循环里的合并去重
        names, queries = agent._merge_query_payloads(
            [block for block in parsed["blocks"] if block["valid"]])
        self.assertEqual(names, ["Even.add", "Nat.add_comm"])
        self.assertEqual(queries, ["Even.add"])

    def test_unclosed_trailing_block_removed(self):
        raw = "先说明。\n```mathlib-query\n{\"names\": [\"Even.add\"]"
        parsed = agent.extract_mathlib_queries(raw)
        self.assertTrue(parsed["has_query_blocks"])
        self.assertTrue(any("没有闭合" in err for err in parsed["errors"]))
        self.assertEqual(parsed["clean_text"], "先说明。\n")
        self.assertFalse(parsed["blocks"][0]["closed"])
        self.assertEqual(parsed["queries"], [])

    def test_normal_code_blocks_unaffected(self):
        raw = (
            "解释：\n\n```lean\ntheorem t : True := by\n  trivial\n```\n\n"
            "还有：\n```json\n{\"names\": [\"Even.add\"]}\n```\n完。"
        )
        parsed = agent.extract_mathlib_queries(raw)
        self.assertFalse(parsed["has_query_blocks"])
        self.assertEqual(parsed["queries"], [])
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(parsed["clean_text"], raw)
        self.assertEqual(agent.strip_mathlib_query_blocks(raw), raw)

    def test_strip_helpers(self):
        self.assertEqual(agent.strip_mathlib_query_blocks(""), "")
        self.assertEqual(agent.strip_mathlib_query_blocks(None), "")
        self.assertEqual(agent.strip_mathlib_query_blocks("普通文本"), "普通文本")
        raw = "```mathlib-query\n{\"names\": [\"A\"]}\n```\n"
        self.assertEqual(agent.strip_mathlib_query_blocks(raw), "")
        # 4 个反引号的围栏也要能识别（闭围栏长度 ≥ 开围栏）
        raw4 = "前\n````mathlib-query\n{\"names\": [\"A\"]}\n````\n后\n"
        parsed = agent.extract_mathlib_queries(raw4)
        self.assertEqual(parsed["queries"][0]["names"], ["A"])
        self.assertEqual(parsed["clean_text"], "前\n后\n")

    def test_extract_unknown_names(self):
        errors = [
            {"message": "Unknown constant `Nat.fake_add_comm`"},
            {"message": "Unknown identifier `NoSuchThm`"},
            {"message": "unknown identifier 'foo_bar'"},
            {"message": "unknown namespace `NoSuchNS`"},
            {"message": "Invalid field `foo`: The environment does not contain "
                        "`Nat.foo`, so it is not possible to project the field `foo`"},
            {"message": "unknown tactic"},
            {"message": "Unknown constant `Nat.fake_add_comm`"},  # 重复
        ]
        names = agent.extract_unknown_names(errors)
        self.assertIn("Nat.fake_add_comm", names)
        self.assertIn("NoSuchThm", names)
        self.assertIn("foo_bar", names)
        self.assertIn("NoSuchNS", names)
        self.assertIn("Nat.foo", names)
        self.assertEqual(names.count("Nat.fake_add_comm"), 1)
        self.assertNotIn("unknown tactic", names)
        # 字符串 / 单条也支持
        self.assertEqual(agent.extract_unknown_names("Unknown constant `A.b`"), ["A.b"])
        self.assertEqual(agent.extract_unknown_names([{"message": "unknown tactic"}]), [])


# ---------------------------------------------------------------------------
# 流式过滤
# ---------------------------------------------------------------------------


def _run_stream_into(text, chunk_size=None, pieces=None):
    """用 fake stream_chat 跑 `_stream_into(filter_mathlib=True)`，返回 (deltas, parts, events)。"""
    events = []

    def factory(**kwargs):
        def generator():
            step = chunk_size or len(text) or 1
            seq = pieces if pieces is not None else [
                text[i:i + step] for i in range(0, len(text), step)
            ]
            for piece in seq:
                if piece:
                    yield {"delta": piece}
            yield {"usage": {"prompt_tokens": 1, "completion_tokens": 1,
                             "total_tokens": 2}, "finish_reason": "stop"}

        return generator()

    parts = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
             "reasoning_tokens": 0}
    options = agent.normalize_options({"max_tokens": 4096})
    with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory):
        agent._stream_into(
            parts, [{"role": "user", "content": "x"}], options, "sk", "u",
            events.append, threading.Event(), usage, meta={}, project_root="/tmp",
            filter_mathlib=True,
        )
    deltas = "".join(event["text"] for event in events if event["event"] == "delta")
    return deltas, parts, events


class TestStreamFilter(unittest.TestCase):
    def test_100_chunks_across_query_block(self):
        text = (
            "好的，我先确认一下这个引理。\n\n"
            "```mathlib-query\n"
            '{"names": ["Even.add"], "queries": ["Even _ → Even _ → Even (_ + _)"]}\n'
            "```\n\n"
            "确认完毕：两个偶数之和是偶数，使用 `Even.add`。\n"
        )
        # 把文本切成 100 段逐段流式（query 块跨 100 段中的几十段）
        pieces = [
            text[len(text) * i // 100:len(text) * (i + 1) // 100]
            for i in range(100)
        ]
        self.assertEqual(len(pieces), 100)
        deltas, parts, events = _run_stream_into(text, pieces=pieces)
        self.assertEqual("".join(parts), text)
        self.assertEqual(deltas, agent.strip_mathlib_query_blocks(text))
        self.assertNotIn("mathlib-query", deltas)
        self.assertNotIn("Even _ →", deltas)
        self.assertIn("好的，我先确认一下这个引理。", deltas)
        self.assertIn("确认完毕：两个偶数之和是偶数", deltas)
        self.assertGreaterEqual(len([e for e in events if e["event"] == "delta"]), 20)

    def test_query_block_split_arbitrarily_never_leaks(self):
        text = (
            "前言\n```mathlib-query\n"
            '{"names": ["Even.add", "Nat.add_comm"], "queries": ["add_comm"]}\n'
            "```\n后记"
        )
        expected = "前言\n后记"
        for size in (1, 2, 3, 5, 7, 11, 13):
            deltas, parts, _ = _run_stream_into(text, chunk_size=size)
            self.assertEqual(deltas, expected, "chunk_size={0}".format(size))
            self.assertNotIn("mathlib-query", deltas)
            self.assertNotIn("add_comm", deltas)
            self.assertEqual("".join(parts), text)

    def test_unclosed_query_tail_is_not_streamed(self):
        text = "先说明。\n```mathlib-query\n{\"names\": [\"Even.add\"]}"
        for size in (1, 3, 100):
            deltas, parts, _ = _run_stream_into(text, chunk_size=size)
            self.assertEqual(deltas, "先说明。\n", "chunk_size={0}".format(size))
            self.assertNotIn("mathlib-query", deltas)
            self.assertEqual("".join(parts), text)

    def test_normal_lean_code_block_streams_unchanged(self):
        text = (
            "做法如下：\n\n```lean\nimport Mathlib\n\n"
            "theorem t : 1 = 1 := by\n  rfl\n```\n\n完成。\n"
        )
        # 单 delta：与旧行为完全一致（一次 emit 全文）
        deltas, parts, events = _run_stream_into(text)
        self.assertEqual(deltas, text)
        self.assertEqual([e["text"] for e in events if e["event"] == "delta"], [text])
        # 多段：拼接后仍与原文完全一致
        deltas2, _, _ = _run_stream_into(text, chunk_size=4)
        self.assertEqual(deltas2, text)
        self.assertEqual("".join(parts), text)

    def test_holdback_across_deltas_for_query_opener(self):
        pieces = [
            "hello\n`",
            "``mathlib-query\n{\"names\": [\"Even.add\"]}\n`",
            "``\nworld",
        ]
        text = "".join(pieces)
        deltas, _, _ = _run_stream_into(text, pieces=pieces)
        self.assertEqual(deltas, "hello\nworld")
        # 不是查证块（只是普通文本）→ 扣留的文本最终被 flush 出来
        pieces2 = ["hello\n```mathlib", "x\n"]
        deltas2, _, _ = _run_stream_into("".join(pieces2), pieces=pieces2)
        self.assertEqual(deltas2, "hello\n```mathlibx\n")

    def test_lean_closing_fence_at_end_flushed(self):
        text = "```lean\nexample : True := trivial\n```"
        deltas, _, _ = _run_stream_into(text)
        self.assertEqual(deltas, text)


# ---------------------------------------------------------------------------
# 工具循环
# ---------------------------------------------------------------------------


class TestToolLoop(unittest.TestCase):
    def test_first_round_query_then_final(self):
        run = _run_tool_loop([QUERY_ROUND, FINAL_ANSWER])
        result = run["result"]
        events = run["events"]
        calls = run["calls"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["text"], FINAL_ANSWER)
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["error"], "")
        self.assertEqual(result["query_rounds"], 1)
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(run["meta"]["finish_reason"], "stop")
        self.assertEqual(run["meta"]["query_rounds"], 1)
        self.assertEqual(run["usage"]["total_tokens"], 30)
        # 查证调用参数
        self.assertEqual(run["lookup"].call_count, 1)
        kwargs = run["lookup"].call_args.kwargs
        self.assertEqual(kwargs["names"], ["Even.add"])
        self.assertEqual(kwargs["queries"], ["Even _ → Even _ → Even (_ + _)"])
        self.assertEqual(kwargs["project_root"], "/tmp/project")
        # 流式：无 query 块泄漏；有 status；最终文本只有最后一轮
        deltas = "".join(e["text"] for e in events if e["event"] == "delta")
        self.assertNotIn("mathlib-query", deltas)
        self.assertNotIn("Even _ →", deltas)
        self.assertIn("我先查证一下。", deltas)
        self.assertIn(FINAL_ANSWER, deltas)
        self.assertTrue(any("正在查证 Mathlib 定理名（本地 #check + Loogle）…" in text
                            for text in [e["text"] for e in events if e["event"] == "status"]))
        # messages 原地追加：assistant(raw) + user(查证结果 + 继续指示)
        messages = run["messages"]
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["content"], QUERY_ROUND)
        self.assertEqual(messages[2]["role"], "user")
        feedback = messages[2]["content"]
        self.assertIn("【Mathlib 查证结果（第 1 轮）】", feedback)
        self.assertIn("一、本地 Lean #check（本机 Mathlib 权威）", feedback)
        self.assertIn("二、Loogle 检索（外部查询接口；本地 #check 未核实者仅作候选）", feedback)
        self.assertIn("✅ `Even.add`", feedback)
        self.assertIn(EVEN_ADD_TYPE, feedback)
        self.assertIn("Mathlib.Algebra.Group.Even", feedback)
        self.assertIn("说明：类型以本地 #check 为准", feedback)
        self.assertIn("还能查证 1 轮", feedback)
        # 第二次调用的 messages 已含查证结果（同一 list 对象）
        self.assertEqual(calls[1]["messages"][-1]["content"], feedback)
        self.assertEqual(len(calls[1]["messages"]), 3)

    def test_two_query_rounds_then_final(self):
        second_query = (
            "```mathlib_query\n"
            '{"names": ["Even.add_neg"], "queries": ["Even.add"]}\n```\n'
        )
        run = _run_tool_loop([QUERY_ROUND, second_query, FINAL_ANSWER])
        result = run["result"]
        self.assertEqual(len(run["calls"]), 3)
        self.assertEqual(run["lookup"].call_count, 2)
        self.assertEqual(result["text"], FINAL_ANSWER)
        self.assertEqual(result["query_rounds"], 2)
        self.assertEqual(run["meta"]["query_rounds"], 2)
        self.assertEqual(run["usage"]["total_tokens"], 45)
        feedback2 = run["messages"][-1]["content"]
        self.assertIn("【Mathlib 查证结果（第 2 轮）】", feedback2)
        self.assertIn("查证轮数已用完", feedback2)
        statuses = [e["text"] for e in run["events"] if e["event"] == "status"]
        self.assertEqual(
            len([text for text in statuses if "正在查证 Mathlib 定理名" in text]), 2)

    def test_exhausted_with_remaining_clean_text_uses_it(self):
        last_query = (
            "查不到确切名字，先按这个结论回答。\n"
            "```mathlib-query\n{\"names\": [\"Even.add\"]}\n```\n"
        )
        run = _run_tool_loop([QUERY_ROUND, QUERY_ROUND, last_query])
        result = run["result"]
        self.assertEqual(len(run["calls"]), 3)
        self.assertEqual(run["lookup"].call_count, 2)
        self.assertEqual(result["error"], "")
        self.assertEqual(result["text"], "查不到确切名字，先按这个结论回答。\n")
        self.assertEqual(result["query_rounds"], 2)
        self.assertNotIn("mathlib-query", result["text"])

    def test_exhausted_with_empty_text_returns_error(self):
        run = _run_tool_loop([QUERY_ROUND, QUERY_ROUND, QUERY_ONLY])
        result = run["result"]
        self.assertEqual(len(run["calls"]), 3)
        self.assertEqual(run["lookup"].call_count, 2)
        self.assertEqual(result["text"], "")
        self.assertTrue(result["error"])
        self.assertIn("只发了 mathlib-query", result["error"])
        self.assertIn("已用完 2 轮", result["error"])
        self.assertEqual(result["error_code"], "api")

    def test_invalid_json_round_then_valid_then_final(self):
        bad = "```mathlib-query\n{not valid json}\n```\n"
        run = _run_tool_loop([bad, QUERY_ONLY, FINAL_ANSWER])
        self.assertEqual(len(run["calls"]), 3)
        self.assertEqual(run["lookup"].call_count, 1)  # 非法 JSON 不调查证接口
        self.assertEqual(run["result"]["text"], FINAL_ANSWER)
        self.assertEqual(run["result"]["query_rounds"], 2)
        # 第二轮模型看到的反馈包含格式错误说明
        round2_feedback = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("mathlib-query 块格式错误（第 1 轮）", round2_feedback)
        self.assertIn("JSON 解析失败", round2_feedback)
        self.assertIn("请修正", round2_feedback)
        # 第三轮的反馈含第 2 轮查证结果
        round3_feedback = run["calls"][2]["messages"][-1]["content"]
        self.assertIn("【Mathlib 查证结果（第 2 轮）】", round3_feedback)

    def test_format_error_and_valid_block_same_round(self):
        raw = (
            "```mathlib-query\n{broken}\n```\n"
            "```mathlib-query\n{\"names\": [\"Even.add\"]}\n```\n"
        )
        run = _run_tool_loop([raw, FINAL_ANSWER])
        self.assertEqual(run["lookup"].call_count, 1)
        self.assertEqual(run["lookup"].call_args.kwargs["names"], ["Even.add"])
        feedback = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("格式错误（第 1 轮）", feedback)
        self.assertIn("【Mathlib 查证结果（第 1 轮）】", feedback)
        self.assertEqual(run["result"]["text"], FINAL_ANSWER)

    def test_no_query_single_call_and_deltas_unchanged(self):
        run = _run_tool_loop([FINAL_ANSWER_WITH_CODE], chunk_size=5)
        self.assertEqual(len(run["calls"]), 1)
        self.assertFalse(run["lookup"].called)
        self.assertEqual(run["result"]["text"], FINAL_ANSWER_WITH_CODE)
        deltas = "".join(e["text"] for e in run["events"] if e["event"] == "delta")
        self.assertEqual(deltas, FINAL_ANSWER_WITH_CODE)
        self.assertEqual(run["meta"]["finish_reason"], "stop")
        self.assertEqual(run["result"]["query_rounds"], 0)

    def test_cancel_in_first_round(self):
        cancel = threading.Event()
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)

            def generator():
                yield {"delta": "已经生成的一部分"}
                cancel.set()
                raise llm_client.RequestCancelled()

            return generator()

        events = []
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                 "reasoning_tokens": 0}
        meta = {}
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory), \
                mock.patch.object(agent.mathlib_lookup, "lookup") as lookup_mock:
            result = agent.generate_with_mathlib_queries(
                [{"role": "user", "content": "x"}], agent.normalize_options({}),
                "sk", "u", events.append, cancel, usage, meta)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["text"], "已经生成的一部分")
        self.assertEqual(len(calls), 1)
        self.assertFalse(lookup_mock.called)
        self.assertEqual(meta["finish_reason"], "")

    def test_cancel_in_second_round(self):
        cancel = threading.Event()
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            index = len(calls) - 1

            def generator():
                if index == 0:
                    yield {"delta": QUERY_ONLY}
                    yield {"usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                     "total_tokens": 2}, "finish_reason": "stop"}
                else:
                    yield {"delta": "正在写最终答案"}
                    cancel.set()
                    raise llm_client.RequestCancelled()

            return generator()

        events = []
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                 "reasoning_tokens": 0}
        meta = {}
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory), \
                mock.patch.object(agent.mathlib_lookup, "lookup",
                                  return_value=dict(DEFAULT_LOOKUP)) as lookup_mock:
            result = agent.generate_with_mathlib_queries(
                [{"role": "user", "content": "x"}], agent.normalize_options({}),
                "sk", "u", events.append, cancel, usage, meta)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["text"], "正在写最终答案")
        self.assertEqual(result["query_rounds"], 1)
        self.assertEqual(lookup_mock.call_count, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(meta["query_rounds"], 1)

    def test_llm_error_propagates(self):
        def failing(**kwargs):
            raise llm_client.LLMError("API Key 无效或无权限", code="auth")

        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=failing):
            with self.assertRaises(llm_client.LLMError) as ctx:
                agent.generate_with_mathlib_queries(
                    [{"role": "user", "content": "x"}], agent.normalize_options({}),
                    "sk", "u", lambda e: None, threading.Event(),
                    {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    {})
        self.assertEqual(ctx.exception.code, "auth")

    def test_usage_and_finish_reason_from_last_round(self):
        run = _run_tool_loop([QUERY_ROUND, FINAL_ANSWER],
                             finish_reasons=["stop", "length"])
        self.assertEqual(run["result"]["finish_reason"], "length")
        self.assertEqual(run["meta"]["finish_reason"], "length")
        self.assertEqual(run["usage"]["prompt_tokens"], 20)
        self.assertEqual(run["usage"]["completion_tokens"], 10)
        self.assertEqual(run["usage"]["total_tokens"], 30)

    def test_lookup_exception_degrades(self):
        factory, calls = _text_factory([QUERY_ROUND, FINAL_ANSWER])
        events = []
        meta = {}
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory), \
                mock.patch.object(agent.mathlib_lookup, "lookup",
                                  side_effect=RuntimeError("boom")):
            result = agent.generate_with_mathlib_queries(
                [{"role": "user", "content": "x"}], agent.normalize_options({}),
                "sk", "u", events.append, threading.Event(),
                {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, meta)
        self.assertEqual(result["text"], FINAL_ANSWER)
        self.assertEqual(len(calls), 2)
        feedback = calls[1]["messages"][-1]["content"]
        self.assertIn("Mathlib 查证异常", feedback)

    def test_max_query_rounds_one(self):
        run = _run_tool_loop([QUERY_ROUND, QUERY_ONLY, FINAL_ANSWER],
                             max_query_rounds=1)
        # 第二轮仍有 query 块 → 轮数已用尽 → clean 为空 → error（不会再调第 3 次）
        self.assertEqual(len(run["calls"]), 2)
        self.assertEqual(run["lookup"].call_count, 1)
        self.assertTrue(run["result"]["error"])


# ---------------------------------------------------------------------------
# run_chat：mathlib_lookup 模式 / fill / explain
# ---------------------------------------------------------------------------


class TestRunChatLookupMode(unittest.TestCase):
    def test_lookup_mode_query_then_final_no_lean(self):
        payload = _payload(
            "mathlib_lookup",
            "两个偶数之和是偶数，用哪个 Mathlib 定理？",
            context_content=None,
        )
        run = _run_chat([QUERY_ROUND, FINAL_ANSWER], payload,
                        lookup_result=dict(DEFAULT_LOOKUP), chunk_size=4)
        harness = run["harness"]
        done = harness.done()
        self.assertIsNotNone(done)
        self.assertEqual(done["text"], FINAL_ANSWER)
        self.assertNotIn("mathlib-query", done["text"])
        self.assertEqual(done["lean"]["mode"], "mathlib_lookup")
        self.assertFalse(done["lean"]["checked"])
        self.assertFalse(done["lean"]["final_ok"])
        self.assertEqual(done["lean"]["rounds"], [])
        self.assertEqual(done["provider"], "deepseek")
        self.assertEqual(done["model"], "deepseek-flash")
        self.assertEqual(done["lean"]["query_rounds"], 1)
        self.assertEqual(done["lean"]["mathlib_lookups"][0]["verified"], ["Even.add"])
        self.assertEqual(done["lean"]["mathlib_lookups"][0]["names"], ["Even.add"])
        # 不跑 Lean
        self.assertFalse(run["env"].called)
        self.assertFalse(run["check"].called)
        # 工具循环真正查询了
        self.assertEqual(run["lookup"].call_count, 1)
        self.assertEqual(run["lookup"].call_args.kwargs["names"], ["Even.add"])
        self.assertEqual(len(run["calls"]), 2)
        # 事件：start.mode / status / 无 query 块 delta
        start = harness.events[0]
        self.assertEqual(start["event"], "start")
        self.assertEqual(start["mode"], "mathlib_lookup")
        self.assertTrue(any("正在查证 Mathlib 定理名" in text
                            for text in harness.statuses()))
        self.assertNotIn("mathlib-query", harness.deltas())
        self.assertIn(FINAL_ANSWER, harness.deltas())
        # 发给模型的 messages 含查证结果
        feedback = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("【Mathlib 查证结果（第 1 轮）】", feedback)
        self.assertIn("✅ `Even.add`", feedback)

    def test_lookup_mode_direct_answer_no_query(self):
        payload = _payload("mathlib_lookup", "ℕ 上加法交换律叫什么？",
                           context_content=None)
        answer = "`Nat.add_comm : ∀ (n m : ℕ), n + m = m + n`（本地已核实）。"
        run = _run_chat([answer], payload)
        done = run["harness"].done()
        self.assertEqual(done["text"], answer)
        self.assertFalse(done["lean"]["checked"])
        self.assertEqual(done["lean"]["mode"], "mathlib_lookup")
        self.assertFalse(run["lookup"].called)
        self.assertFalse(run["env"].called)
        self.assertFalse(run["check"].called)
        self.assertEqual(len(run["calls"]), 1)

    def test_lookup_mode_exhausted_query_only_emits_error_event(self):
        payload = _payload("mathlib_lookup", "查一个东西", context_content=None)
        run = _run_chat([QUERY_ROUND, QUERY_ROUND, QUERY_ONLY], payload)
        harness = run["harness"]
        self.assertIsNone(harness.done())
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "api")
        self.assertIn("只发了 mathlib-query", errors[0]["message"])
        self.assertFalse(run["env"].called)
        self.assertFalse(run["check"].called)

    def test_lookup_mode_llm_error(self):
        payload = _payload("mathlib_lookup", "查一个东西", context_content=None)

        def failing(**kwargs):
            raise llm_client.LLMError("API Key 无效或无权限", code="auth")

        harness = _RunHarness(payload)
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=failing), \
                mock.patch.object(agent.prompts, "load_prompts", return_value=PROMPT_DATA), \
                mock.patch.object(agent.config, "resolve_api_key", return_value="sk"), \
                mock.patch.object(agent.config, "resolve_base_url", return_value="u"):
            harness.run()
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "auth")
        self.assertIsNone(harness.done())


class TestRunChatExplainAndFillV08(unittest.TestCase):
    def test_explain_mode_uses_tool_loop(self):
        payload = _payload("explain_error", "为什么报错")
        run = _run_chat([QUERY_ROUND, FINAL_ANSWER], payload)
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(done["text"], FINAL_ANSWER)
        self.assertEqual(done["lean"]["mode"], "explain_error")
        self.assertFalse(done["lean"]["checked"])
        self.assertEqual(done["lean"]["rounds"], [])
        self.assertIn("未运行自动 Lean 校验", done["lean"]["note"])
        self.assertEqual(run["lookup"].call_count, 1)
        self.assertEqual(len(run["calls"]), 2)
        self.assertEqual(done["lean"]["query_rounds"], 1)
        self.assertFalse(run["env"].called)
        self.assertFalse(run["check"].called)

    def test_explain_mode_no_query_unchanged(self):
        payload = _payload("explain_error", "为什么报错")
        answer = "原因是漏了 `h2`。"
        run = _run_chat([answer], payload)
        done = run["harness"].done()
        self.assertEqual(done["text"], answer)
        self.assertFalse(run["lookup"].called)
        self.assertEqual(len(run["calls"]), 1)

    def test_fill_mode_query_before_code(self):
        payload = _payload("fill_mechanical", "补全机械洞")
        # 首轮 query → 查证 → 次轮给完整文件代码块 → 编译通过
        run = _run_chat(
            [QUERY_ROUND, _fragment(["trivial"])], payload,
            find_env=FAKE_ENV, check_results=[_ok_check()],
        )
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(len(run["calls"]), 2)
        self.assertEqual(run["lookup"].call_count, 1)
        self.assertEqual(run["check"].call_count, 1)
        self.assertTrue(done["lean"]["checked"])
        self.assertTrue(done["lean"]["final_ok"])
        self.assertEqual(done["lean"]["mechanical"]["attempts"], 1)
        self.assertEqual(done["lean"]["query_rounds"], 1)
        self.assertIn("theorem t : True := by\n  trivial", done["text"])
        self.assertNotIn("mathlib-query", done["text"])
        # 校验的是最终轮（含 trivial）的代码
        checked_code = run["check"].call_args[0][0]
        self.assertIn("trivial", checked_code)
        self.assertNotIn("mathlib-query", checked_code)

    def test_fill_unknown_name_repair_appends_section_and_uses_suggestion_queries(self):
        first = _fragment(["wrong_tactic"])
        second = _fragment(["trivial"])
        lookup_result = _lookup_result(
            verified=[],
            missing=[{"name": "Nat.fake_add_comm",
                      "reason": "本地 Mathlib 未找到该名字（Unknown constant `Nat.fake_add_comm`）"}],
            related=[{"name": "Nat.add_comm",
                      "type": "∀ (n m : ℕ), n + m = m + n",
                      "module": "Init.Data.Nat.Basic", "doc": "",
                      "source": "loogle", "verified": False, "local_missing": True}],
            local_verified=True,
        )
        payload = _payload("fill_mechanical", "补全机械洞")
        run = _run_chat(
            [first, second], payload, lookup_result=lookup_result,
            find_env=FAKE_ENV,
            check_results=[_err_check("Unknown constant `Nat.fake_add_comm`"),
                           _ok_check()],
        )
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(run["check"].call_count, 2)
        self.assertEqual(done["lean"]["mechanical"]["attempts"], 2)
        self.assertTrue(done["lean"]["final_ok"])
        # 查证调用：names = 提取的未知定理名；queries = 自动片段建议
        self.assertEqual(run["lookup"].call_count, 1)
        kwargs = run["lookup"].call_args.kwargs
        self.assertEqual(kwargs["names"], ["Nat.fake_add_comm"])
        self.assertIn("Nat.fake_add_comm", kwargs["queries"])
        self.assertIn("fake_add_comm", kwargs["queries"])
        self.assertIn('"add_comm"', kwargs["queries"])
        self.assertIn('"fake_add_comm"', kwargs["queries"])
        # 修复 prompt 含【定理名查证结果】+ ✅/❌ + Loogle 候选
        repair_prompt = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("【定理名查证结果】", repair_prompt)
        self.assertIn("Nat.fake_add_comm", repair_prompt)
        self.assertIn("一、本地 Lean #check（本机 Mathlib 权威）", repair_prompt)
        self.assertIn("❌ `Nat.fake_add_comm`", repair_prompt)
        self.assertIn("二、Loogle 检索", repair_prompt)
        self.assertIn("`Nat.add_comm`", repair_prompt)
        self.assertIn("本地 #check 判否，不可用", repair_prompt)
        # 记录到 done.lean.name_repair（不改 3 次编译上限/机械判定）
        name_repair = done["lean"]["name_repair"]
        self.assertEqual(len(name_repair), 1)
        self.assertEqual(name_repair[0]["attempt"], 1)
        self.assertEqual(name_repair[0]["names"], ["Nat.fake_add_comm"])
        self.assertEqual(name_repair[0]["missing"], ["Nat.fake_add_comm"])
        self.assertEqual(name_repair[0]["related"], ["Nat.add_comm"])
        # 状态提示：检测到未知定理名 + 正在查证
        joined = " ".join(harness.statuses())
        self.assertIn("检测到未知定理名", joined)
        self.assertIn("正在查证 Mathlib 定理名", joined)

    def test_fill_unknown_name_repair_without_candidates_still_appends_fallback(self):
        first = _fragment(["wrong_tactic"])
        second = _fragment(["trivial"])
        empty = _lookup_result(verified=[], missing=[
            {"name": "Nat.fake_add_comm", "reason": "本地 Mathlib 未找到该名字"}],
            related=[], local_verified=True)
        payload = _payload("fill_mechanical", "补全机械洞")
        run = _run_chat(
            [first, second], payload, lookup_result=empty,
            find_env=FAKE_ENV,
            check_results=[_err_check("Unknown constant `Nat.fake_add_comm`"),
                           _ok_check()],
        )
        repair_prompt = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("【定理名查证结果】", repair_prompt)
        self.assertIn("未找到相近候选，请换更通用 tactic 或保留 sorry", repair_prompt)
        self.assertEqual(run["check"].call_count, 2)
        self.assertTrue(run["harness"].done()["lean"]["final_ok"])

    def test_fill_unknown_name_repair_keeps_three_attempt_limit(self):
        texts = [_fragment(["wrong_a"]), _fragment(["wrong_b"]), _fragment(["wrong_c"])]
        empty = _lookup_result(verified=[], missing=[
            {"name": "Nat.fake_add_comm", "reason": "本地 Mathlib 未找到该名字"}],
            related=[], local_verified=True)
        payload = _payload("fill_mechanical", "补全机械洞")
        run = _run_chat(
            texts, payload, lookup_result=empty, find_env=FAKE_ENV,
            check_results=[
                _err_check("Unknown constant `Nat.fake_add_comm`"),
                _err_check("Unknown constant `Nat.fake_add_comm`"),
                _err_check("Unknown constant `Nat.fake_add_comm`"),
                _ok_check(),  # 回退后重新校验原始文件
            ],
        )
        done = run["harness"].done()
        # 3 次编译尝试 + 回退缩回 1 次原文件校验 = check 4 次（与既有行为一致）
        self.assertEqual(run["check"].call_count, 4)
        self.assertEqual(done["lean"]["mechanical"]["attempts"], 3)
        self.assertTrue(done["lean"]["mechanical"]["fallback"])
        # 只在 attempt 1、2 失败后有下一轮修复 prompt → 查证 2 次（不是 3 次）
        self.assertEqual(run["lookup"].call_count, 2)
        self.assertEqual(len(done["lean"]["name_repair"]), 2)
        self.assertEqual(len(run["calls"]), 3)

    def test_fill_repair_round_uses_tool_loop(self):
        first = _fragment(["wrong_tactic"])
        second = _fragment(["trivial"])
        payload = _payload("fill_mechanical", "补全机械洞")
        run = _run_chat(
            [first, QUERY_ROUND, second], payload,
            find_env=FAKE_ENV,
            check_results=[_err_check("unknown tactic 1"), _ok_check()],
        )
        done = run["harness"].done()
        self.assertEqual(run["check"].call_count, 2)
        self.assertEqual(run["lookup"].call_count, 1)
        self.assertEqual(len(run["calls"]), 3)  # 首轮 + 修复轮 query + 修复轮最终
        # 第 2 次模型调用是修复轮（修复 prompt 在最后）；第 3 次带第 1 轮查证结果
        fix_prompt = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("unknown tactic 1", fix_prompt)
        self.assertIn("本次是 fill_mechanical", fix_prompt)
        feedback = run["calls"][2]["messages"][-1]["content"]
        self.assertIn("【Mathlib 查证结果（第 1 轮）】", feedback)
        self.assertEqual(run["lookup"].call_args.kwargs["names"], ["Even.add"])
        self.assertTrue(done["lean"]["final_ok"])
        self.assertEqual(done["lean"]["query_rounds"], 1)
        self.assertEqual(done["lean"]["mathlib_lookups"][0]["generation"], "repair")
        self.assertEqual(done["lean"]["mathlib_lookups"][0]["attempt"], 2)

    def test_fill_unknown_name_skips_lookup_when_error_has_no_unknown_name(self):
        first = _fragment(["wrong_tactic"])
        second = _fragment(["trivial"])
        payload = _payload("fill_mechanical", "补全机械洞")
        run = _run_chat(
            [first, second], payload, find_env=FAKE_ENV,
            check_results=[_err_check("unknown tactic 1"), _ok_check()],
        )
        self.assertFalse(run["lookup"].called)
        repair_prompt = run["calls"][1]["messages"][-1]["content"]
        self.assertNotIn("【定理名查证结果】", repair_prompt)
        self.assertTrue(run["harness"].done()["lean"]["final_ok"])


# ---------------------------------------------------------------------------
# 真实 prompts/ 文件回归（prompts-v08 已落盘三个模式 + system）
# ---------------------------------------------------------------------------


class TestRealPromptsV08(unittest.TestCase):
    def test_real_prompt_files_exist_and_load_for_three_modes(self):
        prompts_dir = os.path.join(_PROJECT_ROOT, "prompts")
        self.assertEqual(prompts.missing_prompt_files(_PROJECT_ROOT, prompts_dir), [])
        for mode_id, label in (
            ("fill_mechanical", "补充机械步骤"),
            ("explain_error", "解释 Lean 报错"),
            ("mathlib_lookup", "定理名称查询"),
        ):
            data = prompts.load_prompts(_PROJECT_ROOT, prompts_dir, mode=mode_id)
            self.assertIn("当前模式：{0}（{1}）".format(label, mode_id), data["mode"])
            self.assertIn("当前功能：{0}（`{1}`）".format(label, mode_id), data["system"])
            self.assertTrue(data["mode_path"].endswith(mode_id + ".md"))
        lookup = prompts.load_prompts(_PROJECT_ROOT, prompts_dir, mode="mathlib_lookup")
        self.assertIn("mathlib-query", lookup["system"])
        self.assertIn("mathlib-query", lookup["mode"])
        self.assertIn("定理名称查询", lookup["mode"])
        fill = prompts.load_prompts(_PROJECT_ROOT, prompts_dir, mode="fill_mechanical")
        self.assertIn("mathlib-query", fill["mode"])
        explain = prompts.load_prompts(_PROJECT_ROOT, prompts_dir, mode="explain_error")
        self.assertIn("mathlib-query", explain["mode"])


if __name__ == "__main__":
    unittest.main()
