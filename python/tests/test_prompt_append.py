#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v0.5 提示词追加单测（PROTOCOL.md §17.3）。

覆盖：
- `prompts.normalize_prompt_append`：缺省 / 非字典 / 非字符串 / 空串 / 未知键 /
  camelCase 兼容别名 / 单段超长截断 + stderr 警告 / 三段互不影响；
- `prompts.load_prompts`：general 追加到系统提示词末尾；fill_mechanical /
  explain_error 各自追加到对应模式提示词末尾、互不串味；空追加时输出与 v0.4
  完全一致；与 `system_prompt_path` 完整替换组合；内置规则保留（不覆盖/不删除）；
- `agent.normalize_options` / `agent.run_chat`：选项规范化与透传；
- 本地 mock HTTP 捕获真实 chat 请求的 messages，断言追加文本确实进入
  system（general）与模式消息（对应模式段）——不联网、不用真实 Key。
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_DIR = os.path.dirname(_HERE)
sys.path.insert(0, _PYTHON_DIR)
sys.path.insert(0, _HERE)  # 复用 test_llm_client 的本地 mock HTTP 基础设施

import agent  # noqa: E402
import prompts  # noqa: E402
import test_llm_client  # noqa: E402

HEADING = prompts.PROMPT_APPEND_HEADING
LIMIT = prompts.PROMPT_APPEND_MAX_CHARS

EMPTY_APPEND = {"general": "", "fill_mechanical": "", "explain_error": ""}


def _expected_block(text):
    """追加块的规范格式（标题行 + 用户文本 + 末尾换行）。"""
    return HEADING + "\n" + text + "\n"


# ---------------------------------------------------------------------------
# normalize_prompt_append
# ---------------------------------------------------------------------------


class TestNormalizePromptAppend(unittest.TestCase):
    """协议 §17.3：缺省/非字符串/空串忽略，未知键忽略，单段上限 20000。"""

    def test_defaults_all_empty(self):
        for raw in (None, {}, "not-a-dict", [("general", "x")], 123):
            self.assertEqual(prompts.normalize_prompt_append(raw), EMPTY_APPEND)

    def test_non_string_and_empty_values_ignored(self):
        normalized = prompts.normalize_prompt_append(
            {
                "general": 123,
                "fill_mechanical": None,
                "explain_error": ["不是字符串"],
            }
        )
        self.assertEqual(normalized, EMPTY_APPEND)
        self.assertEqual(
            prompts.normalize_prompt_append(
                {"general": "", "fill_mechanical": "   ", "explain_error": "\n\t "}
            ),
            EMPTY_APPEND,
        )

    def test_values_are_stripped_and_kept_verbatim_inside(self):
        normalized = prompts.normalize_prompt_append(
            {"general": "  规则 A：第一行\n第二行  \n", "fill_mechanical": " 机械规则 "}
        )
        self.assertEqual(normalized["general"], "规则 A：第一行\n第二行")
        self.assertEqual(normalized["fill_mechanical"], "机械规则")
        self.assertEqual(normalized["explain_error"], "")

    def test_unknown_keys_ignored(self):
        normalized = prompts.normalize_prompt_append(
            {"unknown": "忽略我", "fillMechanicalX": "x", "general": "保留我"}
        )
        self.assertEqual(normalized["general"], "保留我")
        self.assertEqual(set(normalized.keys()), set(prompts.PROMPT_APPEND_KEYS))

    def test_camel_case_aliases_accepted_canonical_wins(self):
        normalized = prompts.normalize_prompt_append(
            {"fillMechanical": "别名机械", "explainError": "别名报错"}
        )
        self.assertEqual(normalized["fill_mechanical"], "别名机械")
        self.assertEqual(normalized["explain_error"], "别名报错")
        # 规范键存在时优先（即使值为空串，也不被别名顶替）
        normalized = prompts.normalize_prompt_append(
            {"fill_mechanical": "规范机械", "fillMechanical": "别名机械"}
        )
        self.assertEqual(normalized["fill_mechanical"], "规范机械")

    def test_over_limit_truncated_and_warned(self):
        long_general = "甲" * (LIMIT + 17)
        with mock.patch.object(prompts, "log_warning") as mocked_warning:
            normalized = prompts.normalize_prompt_append(
                {"general": long_general, "fill_mechanical": "机械段不受影响"}
            )
        self.assertEqual(len(normalized["general"]), LIMIT)
        self.assertTrue(normalized["general"].startswith("甲"))
        self.assertEqual(normalized["fill_mechanical"], "机械段不受影响")
        self.assertTrue(mocked_warning.called)
        warning_text = str(mocked_warning.call_args)
        self.assertIn("general", warning_text)
        self.assertIn("20000", warning_text)
        self.assertIn("截断", warning_text)

    def test_each_segment_limit_is_independent(self):
        with mock.patch.object(prompts, "log_warning") as mocked_warning:
            normalized = prompts.normalize_prompt_append(
                {
                    "general": "g" * (LIMIT + 1),
                    "fill_mechanical": "f" * (LIMIT + 1),
                    "explain_error": "正常长度",
                }
            )
        self.assertEqual(len(normalized["general"]), LIMIT)
        self.assertEqual(len(normalized["fill_mechanical"]), LIMIT)
        self.assertEqual(normalized["explain_error"], "正常长度")
        self.assertEqual(mocked_warning.call_count, 2)

    def test_segments_independent(self):
        normalized = prompts.normalize_prompt_append(
            {"general": "G", "fill_mechanical": "F", "explain_error": "E"}
        )
        self.assertEqual(normalized, {"general": "G", "fill_mechanical": "F",
                                      "explain_error": "E"})


# ---------------------------------------------------------------------------
# load_prompts：内置提示词 + 追加
# ---------------------------------------------------------------------------


class _PromptFixture(unittest.TestCase):
    """临时 prompts 目录（system + 两个模式文件），并记录 v0.4 基线输出。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="prompt_append_")
        self.prompts_dir = os.path.join(self.root, "prompts")
        os.makedirs(self.prompts_dir)
        self._write("system_prompt.md",
                    "内置系统提示词：当前功能 {{mode_label}}（{{mode_id}}），保留规则。\n")
        self._write("fill_mechanical.md", "内置补充机械步骤规则：≤10 行、3 次编译。")
        self._write("explain_error.md", "内置解释报错规则：讲清根因、不给证明。")
        # v0.4 基线（无任何追加）
        self.fill_base = prompts.load_prompts(self.root, self.prompts_dir, "fill_mechanical")
        self.explain_base = prompts.load_prompts(self.root, self.prompts_dir, "explain_error")

    def _write(self, name, text):
        with open(os.path.join(self.prompts_dir, name), "w", encoding="utf-8") as fp:
            fp.write(text)

    def _load(self, mode, prompt_append=None, **kwargs):
        return prompts.load_prompts(
            self.root, self.prompts_dir, mode, prompt_append=prompt_append, **kwargs
        )

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


class TestLoadPromptsAppend(_PromptFixture):
    """general → 系统提示词末尾；模式段 → 对应模式提示词末尾；互不影响。"""

    def test_empty_append_output_identical_to_v04(self):
        """空追加（None / {} / 全空串 / 非法值）时 system 与 mode 与 v0.4 完全一致。"""
        empty_variants = [
            None,
            {},
            dict(EMPTY_APPEND),
            {"general": 1, "fill_mechanical": None, "explain_error": ["x"]},
            {"unknown": "忽略"},
        ]
        for mode, base in (("fill_mechanical", self.fill_base),
                           ("explain_error", self.explain_base)):
            for empty in empty_variants:
                data = self._load(mode, empty)
                self.assertEqual(data["system"], base["system"])
                self.assertEqual(data["mode"], base["mode"])
                self.assertNotIn(HEADING, data["system"])
                self.assertNotIn(HEADING, data["mode"])

    def test_general_appended_to_system_end_only(self):
        data = self._load("fill_mechanical", {"general": "用户通用规则 G"})
        expected_system = (
            self.fill_base["system"].rstrip() + "\n\n" + _expected_block("用户通用规则 G")
        )
        self.assertEqual(data["system"], expected_system)
        # 内置规则仍在（不覆盖 / 不删除）
        self.assertIn("内置系统提示词：当前功能 补充机械步骤（fill_mechanical）",
                      data["system"])
        # 追加文本只有 general 进系统消息，不影响模式消息
        self.assertEqual(data["mode"], self.fill_base["mode"])
        self.assertNotIn("用户通用规则 G", data["mode"])

    def test_fill_mechanical_append_only_to_fill_mode(self):
        append = {"fill_mechanical": "用户机械规则 F"}
        fill = self._load("fill_mechanical", append)
        explain = self._load("explain_error", append)
        self.assertEqual(
            fill["mode"],
            self.fill_base["mode"].rstrip() + "\n\n" + _expected_block("用户机械规则 F"),
        )
        self.assertIn("内置补充机械步骤规则", fill["mode"])
        # 不影响另一个模式，也不进系统提示词
        self.assertEqual(explain["mode"], self.explain_base["mode"])
        self.assertNotIn("用户机械规则 F", explain["mode"])
        self.assertEqual(fill["system"], self.fill_base["system"])
        self.assertNotIn("用户机械规则 F", fill["system"])

    def test_explain_error_append_only_to_explain_mode(self):
        append = {"explain_error": "用户报错规则 E"}
        fill = self._load("fill_mechanical", append)
        explain = self._load("explain_error", append)
        self.assertEqual(
            explain["mode"],
            self.explain_base["mode"].rstrip() + "\n\n" + _expected_block("用户报错规则 E"),
        )
        self.assertIn("内置解释报错规则", explain["mode"])
        self.assertEqual(fill["mode"], self.fill_base["mode"])
        self.assertNotIn("用户报错规则 E", fill["mode"])
        self.assertEqual(explain["system"], self.explain_base["system"])

    def test_three_segments_appended_independently(self):
        append = {
            "general": "通用附加 G",
            "fill_mechanical": "机械附加 F",
            "explain_error": "报错附加 E",
        }
        fill = self._load("fill_mechanical", append)
        explain = self._load("explain_error", append)
        # 系统提示词只有 general（系统模板含 {{mode_*}}，两个模式渲染结果本身不同）
        self.assertTrue(fill["system"].endswith(_expected_block("通用附加 G")))
        self.assertTrue(explain["system"].endswith(_expected_block("通用附加 G")))
        self.assertNotIn("机械附加 F", fill["system"])
        self.assertNotIn("报错附加 E", fill["system"])
        self.assertNotIn("机械附加 F", explain["system"])
        self.assertNotIn("报错附加 E", explain["system"])
        # fill 模式只有 fill 段；explain 模式只有 explain 段
        self.assertTrue(fill["mode"].endswith(_expected_block("机械附加 F")))
        self.assertNotIn("报错附加 E", fill["mode"])
        self.assertNotIn("通用附加 G", fill["mode"])
        self.assertTrue(explain["mode"].endswith(_expected_block("报错附加 E")))
        self.assertNotIn("机械附加 F", explain["mode"])
        self.assertNotIn("通用附加 G", explain["mode"])

    def test_custom_system_prompt_path_still_gets_general_append(self):
        custom_path = os.path.join(self.root, "custom_system.md")
        with open(custom_path, "w", encoding="utf-8") as fp:
            fp.write("自定义系统提示词：完整替换内置通用提示词。\n")
        data = self._load(
            "fill_mechanical",
            {"general": "自定义也追加 G", "fill_mechanical": "机械 F"},
            system_prompt_path_custom=custom_path,
        )
        self.assertEqual(data["system_path"], custom_path)
        self.assertIn("自定义系统提示词：完整替换内置通用提示词。", data["system"])
        self.assertTrue(data["system"].endswith(_expected_block("自定义也追加 G")))
        self.assertNotIn("内置系统提示词", data["system"])
        # 模式段照常追加
        self.assertTrue(data["mode"].endswith(_expected_block("机械 F")))

    def test_append_text_is_plain_not_placeholdered(self):
        data = self._load("explain_error", {"general": "用户写的 {{today}} 原样保留"})
        # 内置模板里的占位符照常渲染
        self.assertIn("当前功能 解释 Lean 报错（explain_error）", data["system"])
        # 用户追加文本不做占位符替换
        self.assertIn("用户写的 {{today}} 原样保留", data["system"])

    def test_multiline_append_preserved(self):
        text = "第一行规则\n第二行规则\n\n第四行规则"
        data = self._load("explain_error", {"explain_error": text})
        self.assertIn(HEADING + "\n" + text, data["mode"])

    def test_prompt_append_reported_in_result(self):
        data = self._load("explain_error", {"general": "G"})
        self.assertEqual(
            data["prompt_append"],
            {"general": "G", "fill_mechanical": "", "explain_error": ""},
        )

    def test_append_prompt_section_edge_cases(self):
        # 空追加原样返回（含空 base）
        self.assertEqual(prompts.append_prompt_section("base", ""), "base")
        self.assertEqual(prompts.append_prompt_section("", None), "")
        # base 为空时只输出追加块
        self.assertEqual(
            prompts.append_prompt_section("", "只有追加"),
            _expected_block("只有追加"),
        )


# ---------------------------------------------------------------------------
# agent：options 规范化 + run_chat 透传
# ---------------------------------------------------------------------------


class TestAgentPromptAppendOptions(unittest.TestCase):
    """agent.normalize_options 的 prompt_append 规范化。"""

    def test_defaults_all_empty(self):
        options = agent.normalize_options(None)
        self.assertEqual(options["prompt_append"], EMPTY_APPEND)
        self.assertEqual(options["prompt_append"], dict(EMPTY_APPEND))

    def test_values_normalized_unknown_ignored(self):
        options = agent.normalize_options(
            {
                "prompt_append": {
                    "general": "  G  ",
                    "fill_mechanical": 123,
                    "explain_error": "E",
                    "unknown": "忽略",
                }
            }
        )
        self.assertEqual(
            options["prompt_append"],
            {"general": "G", "fill_mechanical": "", "explain_error": "E"},
        )

    def test_camel_case_option_alias(self):
        options = agent.normalize_options(
            {"promptAppend": {"general": "G", "fillMechanical": "F"}}
        )
        self.assertEqual(
            options["prompt_append"],
            {"general": "G", "fill_mechanical": "F", "explain_error": ""},
        )

    def test_over_long_truncated_with_warning(self):
        with mock.patch.object(prompts, "log_warning") as mocked_warning:
            options = agent.normalize_options(
                {"prompt_append": {"general": "x" * (LIMIT + 1)}}
            )
        self.assertEqual(len(options["prompt_append"]["general"]), LIMIT)
        self.assertTrue(mocked_warning.called)

    def test_run_chat_passes_normalized_append_to_load_prompts(self):
        prompt_data = {
            "system": "系统提示词",
            "mode": "当前模式：解释 Lean 报错（explain_error）",
            "system_path": "",
            "mode_path": "",
            "warnings": [],
            "variables": {},
            "prompt_append": {},
        }
        events = []

        def fake_stream(**kwargs):
            def generator():
                yield {"delta": "错误原因是类型不匹配。"}
                yield {
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                              "total_tokens": 15},
                    "finish_reason": "stop",
                }

            return generator()

        payload = {
            "mode": "explain_error",
            "text": "为什么报错",
            "options": {
                "api_key": "sk-test",
                "base_url": "https://api.example.com",
                "prompt_append": {
                    "general": "通用 G",
                    "fill_mechanical": 1,  # 非字符串 → 忽略（规范化后为空串）
                    "explain_error": "报错 E",
                    "unknown": "忽略",
                },
            },
        }
        with mock.patch.object(
            agent.prompts, "load_prompts", return_value=prompt_data
        ) as mocked_load:
            with mock.patch.object(agent.llm_client, "stream_chat",
                                   side_effect=fake_stream):
                agent.run_chat(
                    payload, events.append, threading.Event(),
                    project_root="/tmp/project", prompts_dir="/tmp/prompts",
                )
        self.assertTrue(mocked_load.called)
        kwargs = mocked_load.call_args.kwargs
        self.assertEqual(
            kwargs["prompt_append"],
            {"general": "通用 G", "fill_mechanical": "", "explain_error": "报错 E"},
        )
        self.assertEqual(kwargs["mode"], "explain_error")
        self.assertEqual(kwargs["system_prompt_path_custom"], "")
        self.assertTrue(any(event.get("event") == "done" for event in events))


# ---------------------------------------------------------------------------
# 端到端：本地 mock HTTP 捕获真实 chat 请求 messages
# ---------------------------------------------------------------------------


class TestChatRequestContainsAppend(_PromptFixture):
    """真实 run_chat + 本地 mock LLM HTTP：检查追加文本确实进入请求 messages。

    不联网、不用真实 Key：mock 服务返回 OpenAI 兼容 SSE；explain_error 模式
    不做 Lean 校验，因此无需本机 Lean 环境。
    """

    def _run_chat_capture_messages(self, mode, prompt_append):
        def responder(request):
            return (
                200,
                {"Content-Type": "text/event-stream"},
                test_llm_client.openai_sse(["这是 mock 回答。"]),
            )

        server = test_llm_client.MockApiServer(responder)
        self.addCleanup(server.close)
        events = []
        payload = {
            "mode": mode,
            "text": "请处理",
            "options": {
                "api_key": "sk-test",
                "base_url": server.url(),
                "max_tokens": 256,
                "prompt_append": prompt_append,
            },
        }
        agent.run_chat(
            payload, events.append, threading.Event(),
            project_root=self.root, prompts_dir=self.prompts_dir,
        )
        self.assertTrue(
            any(event.get("event") == "done" for event in events),
            "没有收到 done：{events}".format(events=events),
        )
        self.assertEqual(len(server.requests), 1)
        body = json.loads(server.requests[-1]["body"].decode("utf-8"))
        return body["messages"]

    def test_request_contains_general_and_explain_append(self):
        messages = self._run_chat_capture_messages(
            "explain_error",
            {
                "general": "请求级通用规则",
                "fill_mechanical": "请求级机械规则",
                "explain_error": "请求级报错规则",
            },
        )
        self.assertEqual([message["role"] for message in messages[:2]],
                         ["system", "system"])
        system, mode_message = messages[0]["content"], messages[1]["content"]
        # general → 第一条 system 消息（系统提示词）末尾
        self.assertTrue(system.endswith(_expected_block("请求级通用规则")))
        self.assertIn("内置系统提示词", system)
        self.assertNotIn("请求级机械规则", system)
        self.assertNotIn("请求级报错规则", system)
        # explain_error 段 → 第二条 system 消息（模式提示词）末尾
        self.assertTrue(mode_message.endswith(_expected_block("请求级报错规则")))
        self.assertIn("内置解释报错规则", mode_message)
        self.assertNotIn("请求级通用规则", mode_message)
        self.assertNotIn("请求级机械规则", mode_message)

    def test_request_without_append_matches_v04_prompts(self):
        messages = self._run_chat_capture_messages("explain_error", {})
        system, mode_message = messages[0]["content"], messages[1]["content"]
        self.assertNotIn(HEADING, system)
        self.assertNotIn(HEADING, mode_message)
        self.assertEqual(system, self.explain_base["system"])
        self.assertEqual(mode_message, self.explain_base["mode"])

    def test_only_matching_mode_segment_sent(self):
        messages = self._run_chat_capture_messages(
            "explain_error", {"fill_mechanical": "只属于机械模式"}
        )
        system, mode_message = messages[0]["content"], messages[1]["content"]
        self.assertNotIn("只属于机械模式", system)
        self.assertNotIn("只属于机械模式", mode_message)
        self.assertEqual(system, self.explain_base["system"])
        self.assertEqual(mode_message, self.explain_base["mode"])


if __name__ == "__main__":
    unittest.main()
