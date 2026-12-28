#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent.py 单测（v0.4）：messages 组装、fill_mechanical 3 次尝试/10 行判定/回退、
explain_error 不校验、取消与错误处理。"""

import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent  # noqa: E402
import llm_client  # noqa: E402

PROMPT_DATA = {
    "system": "系统提示词",
    "mode": "当前模式：补充机械步骤（fill_mechanical）\n\n功能提示",
    "system_path": "/tmp/system.md",
    "mode_path": "/tmp/fill_mechanical.md",
    "warnings": [],
}


def _fake_stream(chunks, usage=None):
    """构造 stream_chat 的替身：按顺序 yield 给定 delta，最后 yield usage。"""

    def factory(**kwargs):
        def generator():
            for piece in chunks:
                yield {"delta": piece}
            yield {
                "usage": usage
                or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            }

        return generator()

    return factory


def _fake_stream_factory(generators):
    """按调用顺序返回不同生成器。"""
    iterator = iter(generators)

    def factory(**kwargs):
        generator_func = next(iterator)
        return generator_func(**kwargs)

    return factory


def _gen_from_chunks(chunks, usage=None):
    def factory(**kwargs):
        def generator():
            for piece in chunks:
                yield {"delta": piece}
            yield {
                "usage": usage
                or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            }

        return generator()

    return factory


def _recording_stream_factory(texts, finish_reasons=None):
    """按调用顺序返回不同回答，记录每次 stream_chat 的 kwargs。

    结束 chunk 带 finish_reason（v0.2.1 截断识别用）。
    """
    calls = []
    reasons = list(finish_reasons or ["stop"] * len(texts))

    def factory(**kwargs):
        index = len(calls)
        calls.append(kwargs)
        answer = texts[index] if index < len(texts) else texts[-1]
        finish = reasons[index] if index < len(reasons) else "stop"

        def generator():
            yield {"delta": answer}
            yield {
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15},
                "finish_reason": finish,
            }

        return generator()

    return factory, calls


class _ChatHarness:
    """运行一次 agent.run_chat 并收集事件的测试工具。"""

    def __init__(self, payload, cancel_event=None):
        self.payload = payload
        self.events = []
        self.cancel_event = cancel_event or threading.Event()

    def emit(self, event):
        self.events.append(dict(event))

    def run(self):
        with mock.patch.object(agent.prompts, "load_prompts", return_value=PROMPT_DATA):
            with mock.patch.object(agent.config, "resolve_api_key", return_value="sk-test"):
                with mock.patch.object(
                    agent.config, "resolve_base_url", return_value="https://api.example.com"
                ):
                    agent.run_chat(
                        self.payload,
                        self.emit,
                        self.cancel_event,
                        project_root="/tmp/project",
                        prompts_dir="/tmp/prompts",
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
        return [event.get("text", "") for event in self.events if event.get("event") == "status"]


class TestBuildUserMessage(unittest.TestCase):
    """协议 §6 的 user 上下文块格式。"""

    def test_full_context(self):
        text = agent.build_user_message(
            "怎么证明这个？",
            {
                "file_path": "/tmp/Foo.lean",
                "file_name": "Foo.lean",
                "file_content": "line1\nline2\nline3",
                "selection": "theorem t : True := by\n  sorry",
                "cursor_line": 3,
                "diagnostics": [
                    {"line": 3, "column": 2, "severity": "error", "message": "unknown tactic"}
                ],
            },
        )
        self.assertIn("【当前文件】Foo.lean（共 3 行；行号前缀", text)
        self.assertIn("仅用于定位，输出代码时不要带行号", text)
        # v0.2.1：整份文件必须真的进消息，带 1 基行号前缀
        self.assertIn("```lean\n   1| line1\n   2| line2\n   3| line3\n```", text)
        self.assertIn("【选中的代码】\n```lean\ntheorem t : True := by\n  sorry\n```", text)
        self.assertIn("- 3:2 error: unknown tactic", text)
        self.assertIn("【用户请求】\n怎么证明这个？", text)
        # 段落顺序：当前文件 → 选区（避免模型只看到标题看不到内容）
        self.assertLess(text.index("【当前文件】"), text.index("【选中的代码】"))
        self.assertLess(text.index("【选中的代码】"), text.index("【Lean 诊断】"))

    def test_file_content_is_numbered_and_kept_after_selection(self):
        """没有选区时也要给全文；行号 1 基、段内不丢空行。"""
        content = "import Mathlib\n\n\ndef foo : Nat := 1\n"
        text = agent.build_user_message(
            "看看这个文件", {"file_name": "Foo.lean", "file_content": content}
        )
        self.assertIn("【当前文件】Foo.lean（共 4 行；", text)
        self.assertIn("   1| import Mathlib", text)
        self.assertIn("   4| def foo : Nat := 1", text)
        self.assertIn("```lean\n   1| import Mathlib", text)
        self.assertLess(text.index("【当前文件】"), text.index("【用户请求】"))

    def test_long_file_keeps_head_and_tail_with_omitted_note(self):
        """超过 1500 行：保留开头 500 行 + 末尾 500 行，并写明中间省略行数。"""
        lines = ["line {0:04d}".format(index) for index in range(1, 2001)]
        text = agent.build_user_message(
            "找一下问题", {"file_name": "Big.lean", "file_content": "\n".join(lines)}
        )
        self.assertIn("【当前文件】Big.lean（共 2000 行；", text)
        self.assertIn("   1| line 0001", text)
        self.assertIn("2000| line 2000", text)
        self.assertIn("中间省略 1000 行", text)
        self.assertNotIn("line 1000\n", text)

    def test_selection_window_priority_when_file_too_long(self):
        """超长文件有选区时优先保留选区前后各 100 行。"""
        lines = ["line {0:04d}".format(index) for index in range(1, 2001)]
        selection = "line 1000\nline 1001\nline 1002"
        text = agent.build_user_message(
            "改这里",
            {
                "file_name": "Big.lean",
                "file_content": "\n".join(lines),
                "selection": selection,
                "cursor_line": 1001,
            },
        )
        self.assertIn(" 900| line 0900", text)
        self.assertIn("1000| line 1000", text)
        self.assertIn("1102| line 1102", text)
        self.assertIn("前面省略", text)
        self.assertIn("后面省略", text)
        self.assertNotIn("line 0001\n", text)
        self.assertLess(text.index("【当前文件】"), text.index("【选中的代码】"))

    def test_file_char_limit_truncated(self):
        """行数没超但字符超过 60000 时同样截断。"""
        content = "\n".join("x" * 400 for _ in range(300))
        text = agent.build_user_message(
            "看看", {"file_name": "Wide.lean", "file_content": content}
        )
        self.assertIn("【当前文件】Wide.lean（共 300 行；", text)
        self.assertIn("省略", text)
        self.assertLess(len(text), 90000)

    def test_single_huge_line_truncated(self):
        """单行超长（无法按行截断）时退化为字符截断，仍可读。"""
        content = "x" * 70000
        text = agent.build_user_message(
            "看看", {"file_name": "One.lean", "file_content": content}
        )
        self.assertIn("共 1 行", text)
        self.assertIn("内容过长已截断", text)
        self.assertLess(len(text), 80000)

    def test_file_context_keeps_goals_and_diagnostics_order(self):
        """文件全文段落不影响诊断/目标状态的既有顺序。"""
        text = agent.build_user_message(
            "继续",
            {
                "file_name": "Foo.lean",
                "file_content": "theorem a : True := by\n  sorry\n",
                "diagnostics": [
                    {"line": 2, "column": 2, "severity": "error", "message": "boom"}
                ],
                "goals": {"goals": ["⊢ True"]},
            },
        )
        self.assertIn("   2|   sorry", text)
        self.assertLess(text.index("【当前文件】"), text.index("【Lean 诊断】"))
        self.assertLess(text.index("【Lean 诊断】"), text.index("【当前目标状态"))
        self.assertLess(text.index("【当前目标状态"), text.index("【用户请求】"))

    def test_no_context_returns_plain_text(self):
        self.assertEqual(agent.build_user_message("你好", {}), "你好")
        self.assertEqual(agent.build_user_message("你好", None), "你好")

    def test_empty_sections_omitted(self):
        text = agent.build_user_message(
            "hi",
            {"file_name": "Foo.lean", "file_content": "", "selection": "  ", "diagnostics": []},
        )
        self.assertEqual(text, "hi")

    def test_selection_only(self):
        text = agent.build_user_message("解释一下", {"selection": "example : True := rfl"})
        self.assertIn("【选中的代码】", text)
        self.assertNotIn("【当前文件】", text)
        self.assertIn("【用户请求】", text)

    # ---- v0.2：当前目标状态（Lean LSP）上下文块（协议 §13.3） ----

    def test_goals_section_between_diagnostics_and_request(self):
        """【当前目标状态】必须渲染在【Lean 诊断】之后、【用户请求】之前。"""
        text = agent.build_user_message(
            "怎么继续？",
            {
                "file_name": "Foo.lean",
                "file_content": "line1\nline2\nline3",
                "diagnostics": [
                    {"line": 3, "column": 2, "severity": "error", "message": "unknown tactic"}
                ],
                "goals": {
                    "rendered": "```lean\na b : ℕ\nh : a = b\n⊢ b = a\n```",
                    "goals": ["a b : ℕ\nh : a = b\n⊢ b = a"],
                    "line": 3,
                },
            },
        )
        self.assertIn("【当前目标状态（Lean LSP）】", text)
        # rendered 自带的外层 ```lean 围栏要剥掉，只留一层
        self.assertIn(
            "【当前目标状态（Lean LSP）】\n```lean\na b : ℕ\nh : a = b\n⊢ b = a\n```", text
        )
        # v0.2.1：文件全文也有一个 ```lean 围栏；目标状态只贡献一个
        self.assertEqual(text.count("```lean"), 2)
        self.assertIn("   1| line1", text)
        self.assertLess(
            text.index("【Lean 诊断】"), text.index("【当前目标状态（Lean LSP）】")
        )
        self.assertLess(
            text.index("【当前目标状态（Lean LSP）】"), text.index("【用户请求】")
        )

    def test_goals_from_goals_array_when_rendered_missing(self):
        """没有 rendered 时用 goals 数组拼接（多个目标用空行分隔）。"""
        text = agent.build_user_message(
            "继续",
            {"goals": {"goals": ["x : ℕ\n⊢ x = x", "y : ℕ\n⊢ y = y"]}},
        )
        self.assertIn("【当前目标状态（Lean LSP）】\n```lean\n", text)
        self.assertIn("x : ℕ\n⊢ x = x", text)
        self.assertIn("y : ℕ\n⊢ y = y", text)

    def test_goals_only_context(self):
        """只有 goals（没有文件/选区/诊断）时也要渲染段落与【用户请求】。"""
        text = agent.build_user_message("继续", {"goals": {"rendered": "```lean\n⊢ True\n```"}})
        self.assertTrue(text.startswith("【当前目标状态（Lean LSP）】\n```lean\n⊢ True\n```"))
        self.assertIn("【用户请求】\n继续", text)

    def test_goals_invalid_or_empty_is_ignored(self):
        """goals 缺失/为空/格式不对时忽略该段落，退回纯文本或原有上下文块。"""
        for bad_goals in (None, [], "bad", {}, {"goals": []},
                          {"rendered": "", "goals": []}, {"rendered": 123}):
            self.assertEqual(agent.build_user_message("hi", {"goals": bad_goals}), "hi")
        text = agent.build_user_message(
            "hi", {"selection": "x", "goals": {"goals": []}}
        )
        self.assertNotIn("【当前目标状态", text)
        self.assertIn("【选中的代码】", text)

    def test_goals_truncated_to_reasonable_length(self):
        """单个目标超过 2000 字时截断，避免超长 infoview 内容撑爆提示词。"""
        long_goal = "a : ℕ\n⊢ " + "x = x ∧ " * 800
        text = agent.build_user_message("继续", {"goals": {"goals": [long_goal]}})
        self.assertIn("【当前目标状态（Lean LSP）】", text)
        self.assertIn("…（已截断）", text)
        self.assertLess(len(text), agent.GOALS_MAX_ITEM_CHARS + 400)

    def test_format_goals_context_strips_outer_fence(self):
        """format_goals_context 纯函数：剥围栏、无围栏时补围栏、非法输入返回空串。"""
        self.assertEqual(
            agent.format_goals_context({"rendered": "```lean\na : ℕ\n⊢ a = a\n```"}),
            "【当前目标状态（Lean LSP）】\n```lean\na : ℕ\n⊢ a = a\n```",
        )
        self.assertEqual(
            agent.format_goals_context({"rendered": "plain text"}),
            "【当前目标状态（Lean LSP）】\n```lean\nplain text\n```",
        )
        self.assertEqual(agent.format_goals_context(None), "")
        self.assertEqual(agent.format_goals_context({"rendered": "  "}), "")


class TestBuildMessages(unittest.TestCase):
    """messages 组装顺序与历史裁剪。"""

    def test_order_and_history_trim(self):
        history = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3"},
        ]
        messages = agent.build_messages(PROMPT_DATA, history, "new", {"selection": "x"}, 1)
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[0]["content"], PROMPT_DATA["system"])
        self.assertEqual(messages[1]["role"], "system")
        self.assertEqual(messages[1]["content"], PROMPT_DATA["mode"])
        # max_history_turns=1 → 只保留最后 2 条历史
        self.assertEqual([m["content"] for m in messages[2:4]], ["a2", "u3"])
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("【用户请求】\nnew", messages[-1]["content"])

    def test_invalid_history_entries_dropped(self):
        history = [
            {"role": "system", "content": "不应出现"},
            {"role": "user", "content": ""},
            {"role": "user", "content": "ok"},
            "not-a-dict",
        ]
        messages = agent.build_messages(PROMPT_DATA, history, "x", {}, 4)
        self.assertEqual(messages[2:], [{"role": "user", "content": "ok"},
                                        {"role": "user", "content": "x"}])

    def test_max_history_turns_zero_drops_history(self):
        messages = agent.build_messages(
            PROMPT_DATA, [{"role": "user", "content": "旧"}], "x", {}, 0
        )
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[-1]["content"], "x")


class TestNormalizeOptions(unittest.TestCase):
    """options 缺省值与裁剪（v0.3 删除 coach_level / auto_lean_check / max_lean_rounds）。"""

    def test_defaults(self):
        options = agent.normalize_options(None)
        self.assertEqual(options["max_tokens"], 16384)
        self.assertEqual(options["thinking"], "disabled")
        self.assertAlmostEqual(options["temperature"], 0.3)
        for removed in ("coach_level", "auto_lean_check", "max_lean_rounds"):
            self.assertNotIn(removed, options)

    def test_overrides_and_clamp(self):
        options = agent.normalize_options(
            {
                "model": "deepseek-v4-pro",
                "coach_level": 9,
                "auto_lean_check": "false",
                "max_lean_rounds": 99,
                "max_tokens": 256,
                "temperature": "1.5",
                "max_history_turns": -3,
                "thinking": "auto",
            }
        )
        self.assertEqual(options["model"], "deepseek-v4-pro")
        self.assertEqual(options["max_tokens"], 256)
        self.assertAlmostEqual(options["temperature"], 1.5)
        self.assertEqual(options["max_history_turns"], 0)
        self.assertEqual(options["thinking"], "auto")
        # 旧选项被忽略，不会出现在内部配置里
        for removed in ("coach_level", "auto_lean_check", "max_lean_rounds"):
            self.assertNotIn(removed, options)


class TestPrepareCheckCode(unittest.TestCase):
    """v0.2.1：Lean 校验对象选择 + 用上下文文件拼装真实检查代码。"""

    CONTEXT = (
        "import Mathlib\n\n"
        "namespace Demo\n\n"
        "theorem first : 1 = 1 := by\n"
        "  sorry\n\n"
        "/-- 第二个定理 -/\n"
        "theorem second : 2 = 2 := by\n"
        "  sorry\n\n"
        "end Demo\n"
    )

    def _context(self, content=None):
        return {"file_name": "Demo.lean", "file_content": content or self.CONTEXT}

    def test_none_when_no_lean_block(self):
        self.assertIsNone(agent.prepare_check_code("没有代码", self._context()))
        self.assertIsNone(agent.prepare_check_code("", {}))

    def test_spliced_fragment_replaces_same_named_decl(self):
        answer = (
            "补全如下：\n\n"
            "```lean\n"
            "/-- 第二个定理 -/\n"
            "theorem second : 2 = 2 := by\n"
            "  norm_num\n"
            "```\n"
        )
        prepared = agent.prepare_check_code(answer, self._context(), is_mathlib=True)
        self.assertEqual(prepared["target"], "spliced")
        self.assertEqual(prepared["block_index"], 0)
        self.assertEqual(prepared["decl_names"], ["second"])
        self.assertFalse(prepared["import_added"])
        code = prepared["code"]
        # 拼出的是完整文件：namespace/其他定理/end 都在，原文件 import 保留
        self.assertIn("import Mathlib", code)
        self.assertIn("namespace Demo", code)
        self.assertIn("theorem first", code)
        self.assertIn("end Demo", code)
        self.assertIn("  norm_num", code)
        # 文档注释在替换范围外，原样保留
        self.assertIn("/-- 第二个定理 -/", code)
        # first 仍是 sorry，second 已被替换（片段里的 sorry 覆盖了原声明）
        self.assertEqual(code.count("sorry"), 1)
        # 校验代码里 `norm_num` 所在行 → 原文件同一行号（0 基）
        code_lines = code.split("\n")
        checked_index = code_lines.index("  norm_num")
        self.assertEqual(prepared["line_map"][checked_index], checked_index)

    def test_full_file_block_used_directly(self):
        full_file = self.CONTEXT.replace(
            "theorem first : 1 = 1 := by\n  sorry", "theorem first : 1 = 1 := by\n  rfl"
        )
        answer = "整个文件如下：\n```lean\n" + full_file + "```\n"
        prepared = agent.prepare_check_code(answer, self._context(), is_mathlib=True)
        self.assertEqual(prepared["target"], "full-file")
        self.assertEqual(prepared["block_index"], 0)
        self.assertFalse(prepared["import_added"])
        self.assertEqual(prepared["code"].strip(), full_file.strip())

    def test_fallback_without_matching_decl_uses_import_only(self):
        answer = "```lean\ntheorem other : 3 = 3 := by\n  sorry\n```\n"
        prepared = agent.prepare_check_code(answer, self._context(), is_mathlib=True)
        self.assertEqual(prepared["target"], "import-only")
        self.assertTrue(prepared["import_added"])
        self.assertTrue(prepared["code"].startswith("import Mathlib\n\n"))
        self.assertNotIn("namespace Demo", prepared["code"])
        self.assertIsNone(prepared["line_map"])

    def test_multiple_blocks_prefers_matching_over_last_block(self):
        answer = (
            "第一版：\n```lean\ntheorem first : 1 = 1 := by\n  norm_num\n```\n\n"
            "补充说明：\n```lean\nexample : True := by\n  trivial\n```\n"
        )
        prepared = agent.prepare_check_code(answer, self._context(), is_mathlib=True)
        self.assertEqual(prepared["target"], "spliced")
        self.assertEqual(prepared["block_index"], 0)
        self.assertEqual(prepared["decl_names"], ["first"])

    def test_multiple_unmatched_blocks_fall_back_to_last_block(self):
        answer = (
            "```lean\ntheorem aaa : True := by\n  trivial\n```\n\n"
            "```lean\ntheorem bbb : True := by\n  trivial\n```\n"
        )
        prepared = agent.prepare_check_code(answer, self._context(), is_mathlib=True)
        self.assertEqual(prepared["target"], "import-only")
        self.assertEqual(prepared["block_index"], 1)
        self.assertIn("bbb", prepared["code"])

    def test_no_context_import_block_is_full_file(self):
        answer = "```lean\nimport Mathlib\n\ntheorem t : True := by\n  trivial\n```\n"
        prepared = agent.prepare_check_code(answer, {}, is_mathlib=False)
        self.assertEqual(prepared["target"], "full-file")
        self.assertFalse(prepared["import_added"])

    def test_no_context_fragment_gets_mathlib_import(self):
        answer = "```lean\ntheorem t : True := by\n  trivial\n```\n"
        prepared = agent.prepare_check_code(answer, {}, is_mathlib=True)
        self.assertEqual(prepared["target"], "import-only")
        self.assertTrue(prepared["import_added"])
        self.assertEqual(prepared["code"].split("\n")[0], "import Mathlib")

    def test_spliced_context_without_import_gets_mathlib_and_shifted_line_map(self):
        context = (
            "namespace Demo\n\n"
            "theorem first : 1 = 1 := by\n"
            "  sorry\n\n"
            "end Demo\n"
        )
        answer = "```lean\ntheorem first : 1 = 1 := by\n  norm_num\n```\n"
        prepared = agent.prepare_check_code(answer, self._context(context), is_mathlib=True)
        self.assertEqual(prepared["target"], "spliced")
        self.assertTrue(prepared["import_added"])
        self.assertTrue(prepared["code"].startswith("import Mathlib\n\n"))
        code_lines = prepared["code"].split("\n")
        checked_index = code_lines.index("  norm_num")
        # 补的 2 行 import 前缀对应 line_map 的 None，其余整体后移 2 行
        self.assertIsNone(prepared["line_map"][0])
        self.assertIsNone(prepared["line_map"][1])
        original_lines = context.split("\n")
        # 补 import 后整体后移 2 行：校验代码映射到原文件的行号应为 3（0 基）
        self.assertEqual(prepared["line_map"][checked_index], 3)
        self.assertEqual(original_lines[3], "  sorry")

    def test_build_lean_fix_prompt_requires_complete_declaration_for_spliced(self):
        prompt = agent._build_lean_fix_prompt(
            [{"line": 7, "column": 2, "severity": "error", "message": "unknown tactic"}],
            "theorem second : 2 = 2 := by\n  wrong\n",
            target="spliced",
            line_map=[None, 0, 1, 2, 3, 4, 5, 6],
            decl_names=["second"],
            fragment="theorem second : 2 = 2 := by\n  wrong\n",
        )
        self.assertIn("完整文件", prompt)
        self.assertIn("完整代码块", prompt)
        self.assertIn("不要只给局部", prompt)
        self.assertIn("`second`", prompt)
        self.assertIn("原文件第 7 行", prompt)
        self.assertIn("theorem second", prompt)

    def test_build_lean_fix_prompt_full_file_and_import_only(self):
        full_prompt = agent._build_lean_fix_prompt(
            [], "import Mathlib\n", target="full-file"
        )
        self.assertIn("完整文件", full_prompt)
        self.assertIn("顶格的 `import`", full_prompt)
        plain_prompt = agent._build_lean_fix_prompt(
            [{"line": 1, "column": 0, "severity": "error", "message": "boom"}],
            "theorem t : True := by\n  wrong\n",
        )
        self.assertIn("独立代码片段", plain_prompt)
        self.assertIn("校验代码第 2 行", plain_prompt)


class TestTruncationDetection(unittest.TestCase):
    """v0.2.1：输出截断检测与修复轮输出预算（纯函数）。"""

    TRUNCATED_TEXT = (
        "说明：\n```lean\nimport Mathlib\n\n/-!\n# 说明\n"
        "/-- 13. 附近相等 -/\n\ntheorem t : 1 = 1 := by\n  sorry\n\n/- 14. 多项式 -"
    )

    def test_detect_finish_reason_length(self):
        result = agent.detect_output_truncation("正常代码", "length")
        self.assertTrue(result["truncated"])
        self.assertIn("finish_reason=length", "、".join(result["reasons"]))
        self.assertEqual(result["finish_reason"], "length")

    def test_detect_unclosed_fence_and_comment(self):
        result = agent.detect_output_truncation(self.TRUNCATED_TEXT)
        self.assertTrue(result["truncated"])
        reasons = "、".join(result["reasons"])
        self.assertIn("未闭合的 ``` 代码围栏", reasons)
        self.assertIn("未闭合的 /-", reasons)

    def test_detect_normal_output_not_truncated(self):
        normal = (
            "```lean\nimport Mathlib\n\n/-! 说明 -/\n"
            "theorem t : 1 = 1 := by\n  rfl\n```\n完成。"
        )
        result = agent.detect_output_truncation(normal, "stop")
        self.assertFalse(result["truncated"])
        self.assertEqual(result["reasons"], [])
        self.assertEqual(agent.truncation_reason_text(result), "")

    def test_next_repair_max_tokens_escalates_with_ceiling(self):
        self.assertEqual(agent.next_repair_max_tokens(4000), 16384)
        self.assertEqual(agent.next_repair_max_tokens(8192), 16384)
        self.assertEqual(agent.next_repair_max_tokens(16384), 32768)
        self.assertEqual(agent.next_repair_max_tokens(32768), 32768)
        self.assertEqual(agent.next_repair_max_tokens(0), 16384)

    def test_no_code_prompt_requires_code_block_first(self):
        prompt = agent._build_lean_no_code_prompt(
            {"truncated": True, "reasons": ["finish_reason=length（达到 max_tokens）"],
             "finish_reason": "length"}
        )
        self.assertIn("被截断或不完整", prompt)
        self.assertIn("只输出一个完整的 ```lean 代码块", prompt)
        self.assertIn("放在回答最前面", prompt)
        self.assertIn("不要用省略号", prompt)
        self.assertIn("中文解释省略", prompt)

    def test_fix_prompt_mentions_truncation_and_code_first(self):
        prompt = agent._build_lean_fix_prompt(
            [{"line": 1, "column": 0, "severity": "error", "message": "unterminated comment"}],
            "import Mathlib\n\n/- 截断的注释",
            target="full-file",
            truncated={"truncated": True,
                       "reasons": ["finish_reason=length（达到 max_tokens）"],
                       "finish_reason": "length"},
        )
        self.assertIn("上一次输出被截断", prompt)
        self.assertIn("先只输出一个完整的 ```lean 代码块", prompt)
        self.assertIn("不完整，仅参考", prompt)

    def test_fix_prompt_large_file_asks_code_first(self):
        large = "\n".join("theorem t{0} : True := by\n  trivial".format(i) for i in range(120))
        prompt = agent._build_lean_fix_prompt([], large, target="full-file")
        self.assertIn("较大的文件", prompt)
        self.assertIn("先只输出一个完整的 ```lean 代码块", prompt)
        self.assertIn("中文解释省略或放到代码块之后", prompt)

# ---------------------------------------------------------------------------
# v0.3：fill_mechanical / explain_error 的 run_chat 流程
# ---------------------------------------------------------------------------

FAKE_ENV = {
    "kind": "lake",
    "path": "/tmp/mathlib",
    "is_mathlib": True,
    "toolchain": "v4.30.0",
}

# 一个最简的“用户文件”：一个带 sorry 的定理，可被片段/整文件两种方式补全
CONTEXT_FILE = "import Mathlib\n\ntheorem t : True := by\n  sorry\n"

# 带两个洞的文件（多洞 / 部分补全测试用）
MULTI_HOLE_CONTEXT = (
    "import Mathlib\n\n"
    "theorem t : True := by\n"
    "  have h1 : True := sorry\n"
    "  have h2 : True := sorry\n"
    "  exact h1\n"
)


def _ok_check(warnings=None):
    """Lean 校验通过（可能带 sorry warning）。"""
    return {
        "checked": True,
        "ok": True,
        "env": "/tmp/mathlib",
        "toolchain": "v4.30.0",
        "errors": [],
        "warnings": list(
            warnings
            if warnings is not None
            else [{"line": 3, "column": 1, "severity": "warning",
                   "message": "declaration uses 'sorry'"}]
        ),
        "duration_ms": 5,
        "exit_code": 0,
    }


def _err_check(message="unknown tactic", line=3):
    """Lean 校验失败。"""
    return {
        "checked": True,
        "ok": False,
        "env": "/tmp/mathlib",
        "toolchain": "v4.30.0",
        "errors": [{"line": line, "column": 2, "severity": "error", "message": message}],
        "warnings": [],
        "duration_ms": 5,
        "exit_code": 1,
    }


def _filler(count):
    """生成 count 行互不相同的“证明行”。

    不能用纯注释行做填充：lean_utils 解析声明时会剥离注释，注释行在 clean
    文本里是空行，声明结束行会被裁掉，行数统计会失准。
    """
    return ["have extra{i} : True := trivial".format(i=i) for i in range(count)]


def _fragment(body_lines, name="t", statement="True"):
    """构造一个同名声明片段代码块（body_lines 每行自动缩进两格）。"""
    body = "\n".join("  " + line for line in body_lines)
    return "```lean\ntheorem {name} : {statement} := by\n{body}\n```\n".format(
        name=name, statement=statement, body=body)


def _context_payload(mode, text, context_content=CONTEXT_FILE, **options):
    options.setdefault("max_tokens", 4096)
    return {
        "mode": mode,
        "text": text,
        "context": {"file_name": "Exercises.lean", "file_content": context_content},
        "options": options,
    }


class _RunCase(unittest.TestCase):
    """run_chat 流程测试的公共工具（mock 提示词/API Key/Lean 环境）。"""

    def run_harness(self, harness, stream_factory, find_env=None, check_results=None):
        with mock.patch.object(
            agent.llm_client, "stream_chat", side_effect=stream_factory
        ):
            with mock.patch.object(
                agent.lean_runner, "find_env", return_value=find_env
            ) as mocked_env:
                with mock.patch.object(
                    agent.lean_runner, "check_code", side_effect=check_results or []
                ) as mocked_check:
                    harness.run()
        return mocked_env, mocked_check


class TestExplainError(_RunCase):
    """explain_error：不要求编译、强制跳过自动 Lean 校验（协议 §15.3）。"""

    def test_done_fields_without_lean(self):
        answer = "原因是漏了 `h2` 这个条件。\n\n```lean\nexample (h : 1 = 2) : True := by sorry\n```\n"
        harness = _ChatHarness({"mode": "explain_error", "text": "为什么报错"})
        mocked_env, mocked_check = self.run_harness(
            harness, _fake_stream([answer]), find_env=FAKE_ENV, check_results=[])
        done = harness.done()
        self.assertEqual(done["text"], answer)
        self.assertFalse(done["cancelled"])
        self.assertIsInstance(done["policy"], dict)  # 兼容旧客户端：字段可为空对象
        self.assertFalse(done["lean"]["checked"])
        self.assertFalse(done["lean"]["final_ok"])
        self.assertEqual(done["lean"]["rounds"], [])
        self.assertEqual(done["lean"]["mode"], "explain_error")
        self.assertIn("未运行自动 Lean 校验", done["lean"]["note"])
        self.assertFalse(mocked_env.called)
        self.assertFalse(mocked_check.called)

    def test_ignores_client_auto_lean_check_true(self):
        """旧客户端传 auto_lean_check=true 也必须跳过校验。"""
        answer = "类型不匹配：`hx : x > 0` 不能直接 `exact hx` 证 `x ≥ 0`。"
        harness = _ChatHarness(
            {"mode": "explain_error", "text": "解释",
             "options": {"auto_lean_check": True, "coach_level": 3,
                         "max_lean_rounds": 2}}
        )
        mocked_env, mocked_check = self.run_harness(
            harness, _fake_stream([answer]), find_env=FAKE_ENV, check_results=[])
        done = harness.done()
        self.assertEqual(done["text"], answer)
        self.assertFalse(done["lean"]["checked"])
        self.assertFalse(mocked_env.called)
        self.assertFalse(mocked_check.called)

    def test_truncated_explain_output_is_reported(self):
        harness = _ChatHarness(
            {"mode": "explain_error", "text": "解释",
             "options": {"max_tokens": 100}}
        )
        factory, _calls = _recording_stream_factory(["说明写到一半就被截断"], ["length"])
        self.run_harness(harness, factory, find_env=FAKE_ENV, check_results=[])
        done = harness.done()
        self.assertTrue(done["lean"]["truncated"])
        self.assertEqual(done["lean"]["finish_reason"], "length")
        self.assertFalse(done["lean"]["checked"])


class TestFillMechanical(_RunCase):
    """fill_mechanical：固定 3 次编译尝试 + 逐洞 10 行判定 + 失败整体回退。"""

    def test_three_attempts_third_passes(self):
        first = _fragment(["wrong_tactic"])
        second = _fragment(["wrong_tactic_2"])
        third = _fragment(["trivial"])
        factory, calls = _recording_stream_factory(
            [first, second, third], ["stop", "stop", "stop"]
        )
        checks = [_err_check("unknown tactic 1"), _err_check("unknown tactic 2"), _ok_check()]
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全机械洞"))
        _env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        self.assertEqual(mocked_check.call_count, 3)
        self.assertEqual(done["lean"]["mechanical"]["attempts"], 3)
        self.assertEqual(len(done["lean"]["rounds"]), 3)
        self.assertTrue(done["lean"]["final_ok"])
        self.assertTrue(done["lean"]["checked"])
        self.assertFalse(done["lean"]["mechanical"]["fallback"])
        filled = done["lean"]["mechanical"]["filled"]
        self.assertEqual([item["name"] for item in filled], ["t"])
        self.assertEqual(filled[0]["holes"], 1)
        self.assertEqual(filled[0]["added_lines"], 1)
        # 修复轮把真实 Lean 报错作为新 user 消息追加
        repair_user_message = calls[1]["messages"][-1]["content"]
        self.assertIn("unknown tactic 1", repair_user_message)
        # 最终回答：完整修改后的文件（不是只给片段）
        self.assertIn("import Mathlib", done["text"])
        self.assertIn("theorem t : True := by\n  trivial", done["text"])
        self.assertNotIn("wrong_tactic", done["text"])
        self.assertIn("第 3/3 次", " ".join(harness.statuses()))

    def test_forces_lean_check_even_if_client_disables(self):
        """fill_mechanical 强制校验：auto_lean_check=false 也要跑 Lean。"""
        factory, _calls = _recording_stream_factory([_fragment(["trivial"])])
        checks = [_ok_check()]
        harness = _ChatHarness(
            _context_payload("fill_mechanical", "补全", auto_lean_check=False))
        mocked_env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        self.assertTrue(mocked_env.called)
        self.assertTrue(mocked_check.called)
        self.assertTrue(done["lean"]["checked"])
        self.assertTrue(done["lean"]["final_ok"])

    def test_all_three_attempts_fail_falls_back_to_original_file(self):
        factory, _calls = _recording_stream_factory(
            [_fragment(["wrong_a"]), _fragment(["wrong_b"]), _fragment(["wrong_c"])]
        )
        checks = [
            _err_check("error a"), _err_check("error b"), _err_check("error c"),
            _ok_check(),  # 回退后重新校验原始文件：只有 sorry warning
        ]
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全机械洞"))
        _env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        mechanical = done["lean"]["mechanical"]
        self.assertEqual(mechanical["attempts"], 3)
        self.assertTrue(mechanical["fallback"])
        self.assertEqual(mechanical["filled"], [])
        # 失败轮 + 回退后校验原始文件轮
        self.assertEqual(len(done["lean"]["rounds"]), 4)
        self.assertTrue(done["lean"]["rounds"][-1].get("original_file_fallback"))
        self.assertTrue(done["lean"]["checked"])
        self.assertTrue(done["lean"]["final_ok"])
        # 最终只给原始文件 + 说明，不输出未通过编译的代码
        self.assertIn("原始文件", done["text"])
        self.assertIn("theorem t : True := by\n  sorry", done["text"])
        self.assertNotIn("wrong_a", done["text"])
        self.assertEqual(mocked_check.call_count, 4)

    def test_no_lean_env_falls_back_without_checks(self):
        factory, _calls = _recording_stream_factory([_fragment(["trivial"])])
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全"))
        mocked_env, mocked_check = self.run_harness(
            harness, factory, find_env={"kind": None, "path": ""}, check_results=[])
        done = harness.done()
        self.assertFalse(mocked_check.called)
        self.assertTrue(done["lean"]["mechanical"]["fallback"])
        self.assertFalse(done["lean"]["checked"])
        self.assertFalse(done["lean"]["final_ok"])
        self.assertIn("theorem t : True := by\n  sorry", done["text"])
        self.assertIn("未找到 Lean 环境", done["lean"]["mechanical"]["note"])

    def test_over_ten_lines_reverted_then_rechecked(self):
        long_body = ["exact trivial"] + _filler(10)  # 共 11 行（> 10）
        factory, _calls = _recording_stream_factory([_fragment(long_body)])
        checks = [_ok_check(), _ok_check()]  # 首轮通过；回退后重新校验也通过
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全"))
        _env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        mechanical = done["lean"]["mechanical"]
        self.assertEqual(mechanical["attempts"], 1)
        self.assertFalse(mechanical["fallback"])
        self.assertEqual(mechanical["filled"], [])
        self.assertEqual([item["name"] for item in mechanical["reverted"]], ["t"])
        self.assertIn("11 行", mechanical["reverted"][0]["reason"])
        # 回退后重新校验（rounds 第 2 轮带 mechanical_revert 标记）
        self.assertEqual(len(done["lean"]["rounds"]), 2)
        self.assertTrue(done["lean"]["rounds"][1].get("mechanical_revert"))
        self.assertTrue(done["lean"]["final_ok"])
        # 最终回答是回退后的完整文件：该声明恢复原始 sorry
        self.assertIn("theorem t : True := by\n  sorry", done["text"])
        self.assertEqual(mocked_check.call_count, 2)

    def test_ten_lines_kept_as_mechanical(self):
        """边界：单洞恰好 10 行仍算机械步骤（协议要求“超过 10 行”才回退）。"""
        body = ["exact trivial"] + _filler(9)  # 共 10 行（边界）
        factory, _calls = _recording_stream_factory([_fragment(body)])
        checks = [_ok_check()]
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全"))
        _env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        mechanical = done["lean"]["mechanical"]
        self.assertEqual(mechanical["reverted"], [])
        self.assertEqual(mechanical["filled"][0]["added_lines"], 10)
        self.assertEqual(mocked_check.call_count, 1)
        self.assertIn("已补全 1 处机械步骤", done["text"])

    def test_partially_filled_multi_hole_keeps_sorry(self):
        """多洞文件只补其中一个：保留补全，另一个洞仍是 sorry（允许 warning）。"""
        final = (
            "import Mathlib\n\n"
            "theorem t : True := by\n"
            "  have h1 : True := trivial\n"
            "  have h2 : True := sorry\n"
            "  exact h1\n"
        )
        factory, _calls = _recording_stream_factory(
            ["这里只补了机械的第一个洞：\n```lean\n" + final + "```\n"])
        checks = [_ok_check()]
        harness = _ChatHarness(_context_payload(
            "fill_mechanical", "补全", context_content=MULTI_HOLE_CONTEXT))
        _env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        mechanical = done["lean"]["mechanical"]
        self.assertEqual(mechanical["reverted"], [])
        self.assertEqual(mechanical["filled"][0]["holes"], 1)
        self.assertIn("sorry", done["text"])
        self.assertIn("h1 : True := trivial", done["text"])

    def test_revert_recheck_failure_falls_back(self):
        long_body = ["exact trivial"] + _filler(10)  # 共 11 行（> 10）
        factory, _calls = _recording_stream_factory([_fragment(long_body)])
        checks = [_ok_check(), _err_check("回退后仍有错误"), _ok_check()]
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全"))
        _env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        self.assertTrue(done["lean"]["mechanical"]["fallback"])
        self.assertTrue(done["lean"]["final_ok"])  # 原始文件重新校验通过
        self.assertEqual(mocked_check.call_count, 3)

    def test_no_code_block_three_times_falls_back(self):
        factory, _calls = _recording_stream_factory(
            ["只有说明一", "只有说明二", "只有说明三"])
        checks = [_ok_check()]  # 只有“回退后校验原始文件”这一轮
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全"))
        _env, mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        mechanical = done["lean"]["mechanical"]
        self.assertEqual(mechanical["attempts"], 3)
        self.assertTrue(mechanical["fallback"])
        generation_rounds = [
            item for item in done["lean"]["rounds"] if item.get("generation_only")]
        self.assertEqual(len(generation_rounds), 3)
        self.assertIn("theorem t : True := by\n  sorry", done["text"])
        self.assertEqual(mocked_check.call_count, 1)

    def test_truncated_first_round_raises_budget_and_recovers(self):
        first = "```lean\nimport Mathlib\n\ntheorem t : True := by\n  wrong_tactic\n```\n"
        fixed = "```lean\nimport Mathlib\n\ntheorem t : True := by\n  trivial\n```\n"
        factory, calls = _recording_stream_factory([first, fixed], ["length", "stop"])
        checks = [_err_check("unknown tactic"), _ok_check()]
        harness = _ChatHarness(_context_payload("fill_mechanical", "补全"))
        _env, _mocked_check = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        self.assertTrue(done["lean"]["truncated"])
        self.assertEqual(done["lean"]["rounds"][0]["finish_reason"], "length")
        self.assertTrue(done["lean"]["rounds"][0]["truncated"])
        # 修复轮的输出预算被提高（max(16384, 4096*2)）
        self.assertEqual(calls[1]["max_tokens"], 16384)
        self.assertTrue(done["lean"]["final_ok"])
        self.assertIn("theorem t : True := by\n  trivial", done["text"])

    def test_done_text_prefers_complete_file_with_explanation(self):
        factory, _calls = _recording_stream_factory(
            ["补全思路：用 trivial。\n\n" + _fragment(["trivial"])])
        checks = [_ok_check()]
        harness = _ChatHarness(
            {"mode": "fill_mechanical", "text": "补全",
             "options": {"max_tokens": 4096}})
        _env, _mocked = self.run_harness(
            harness, factory, find_env=FAKE_ENV, check_results=checks)
        done = harness.done()
        # 没有上下文文件时：仍输出完整代码块 + 说明，不崩
        self.assertIn("补全思路", done["text"])
        self.assertIn("```lean", done["text"])
        mechanical = done["lean"]["mechanical"]
        self.assertFalse(mechanical["fallback"])
        self.assertIn("没有当前文件内容", mechanical["note"])


class TestLegacyModeAndOptions(_RunCase):
    """旧客户端兼容：旧 mode id 回退 fill_mechanical，coach_level 等被忽略。"""

    def test_old_mode_falls_back_to_fill_mechanical(self):
        factory, _calls = _recording_stream_factory([_fragment(["trivial"])])
        harness = _ChatHarness(
            _context_payload("hint", "补全", auto_lean_check=False))
        self.run_harness(harness, factory, find_env={"kind": None, "path": ""},
                         check_results=[])
        start = harness.events[0]
        self.assertEqual(start["event"], "start")
        self.assertEqual(start["mode"], "fill_mechanical")
        done = harness.done()
        self.assertEqual(done["lean"]["mode"], "fill_mechanical")
        # 未知模式按 fill 处理：没有 Lean 环境 → 整体回退原始文件
        self.assertTrue(done["lean"]["mechanical"]["fallback"])

    def test_legacy_coach_level_ignored(self):
        factory, _calls = _recording_stream_factory([_fragment(["trivial"])])
        harness = _ChatHarness({
            "mode": "fill_mechanical",
            "text": "补全",
            "options": {"coach_level": 9, "auto_lean_check": False,
                        "max_lean_rounds": 0, "max_tokens": 4096},
        })
        self.run_harness(harness, factory, find_env={"kind": None, "path": ""},
                         check_results=[])
        self.assertEqual(harness.errors(), [])  # 旧选项不应引发错误
        done = harness.done()
        self.assertIsInstance(done["policy"], dict)
        self.assertNotIn("coach_level", done["policy"])


class TestRunChatBasics(_RunCase):
    """取消 / API 错误 / 空输入 / 提示词错误等基础路径。"""

    def test_cancel_mid_stream(self):
        cancel_event = threading.Event()

        def streaming(**kwargs):
            def generator():
                yield {"delta": "已经生成的一部分"}
                cancel_event.set()
                raise llm_client.RequestCancelled()

            return generator()

        harness = _ChatHarness(
            {"mode": "fill_mechanical", "text": "x"}, cancel_event=cancel_event)
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=streaming):
            harness.run()
        done = harness.done()
        self.assertIsNotNone(done)
        self.assertTrue(done["cancelled"])
        self.assertEqual(done["text"], "已经生成的一部分")
        self.assertEqual(harness.topics()[-1], "done")

    def test_cancel_during_fill_repair_returns_done_cancelled(self):
        """首轮校验失败、修复轮被取消：done(cancelled=true)，text 保留已生成部分。"""
        cancel_event = threading.Event()
        calls = []

        def stream_factory(**kwargs):
            calls.append(kwargs)

            def generator():
                if len(calls) == 1:
                    yield {"delta": _fragment(["wrong_tactic"])}
                    yield {"usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                     "total_tokens": 2}}
                    return
                cancel_event.set()
                raise llm_client.RequestCancelled()

            return generator()

        harness = _ChatHarness(
            _context_payload("fill_mechanical", "补全"), cancel_event=cancel_event)
        with mock.patch.object(agent.llm_client, "stream_chat",
                               side_effect=stream_factory):
            with mock.patch.object(agent.lean_runner, "find_env", return_value=FAKE_ENV):
                with mock.patch.object(agent.lean_runner, "check_code",
                                       side_effect=[_err_check()]):
                    harness.run()
        done = harness.done()
        self.assertIsNotNone(done)
        self.assertTrue(done["cancelled"])
        self.assertIn("wrong_tactic", done["text"])

    def test_cancel_before_start(self):
        cancel_event = threading.Event()
        cancel_event.set()
        harness = _ChatHarness({"mode": "fill_mechanical", "text": "x"},
                               cancel_event=cancel_event)
        with mock.patch.object(agent.llm_client, "stream_chat") as mocked_stream:
            harness.run()
        done = harness.done()
        self.assertIsNotNone(done)
        self.assertTrue(done["cancelled"])
        self.assertFalse(mocked_stream.called)

    def test_api_error_sends_error_event(self):
        def failing(**kwargs):
            raise llm_client.LLMError(
                "API Key 无效或无权限，请在面板中重新填写", code="auth")

        harness = _ChatHarness({"mode": "fill_mechanical", "text": "x"})
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=failing):
            harness.run()
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "auth")
        self.assertIn("API Key 无效", errors[0]["message"])
        self.assertIsNone(harness.done())

    def test_empty_text_bad_request(self):
        harness = _ChatHarness({"mode": "fill_mechanical", "text": "   "})
        with mock.patch.object(agent.llm_client, "stream_chat") as mocked_stream:
            harness.run()
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "bad_request")
        self.assertFalse(mocked_stream.called)

    def test_missing_api_key_auth_error(self):
        harness = _ChatHarness({"mode": "fill_mechanical", "text": "x"})
        with mock.patch.object(agent.prompts, "load_prompts", return_value=PROMPT_DATA):
            with mock.patch.object(agent.config, "resolve_api_key", return_value=""):
                agent.run_chat(
                    harness.payload, harness.emit, harness.cancel_event,
                    project_root="/tmp/project",
                )
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "auth")

    def test_prompt_error(self):
        harness = _ChatHarness({"mode": "fill_mechanical", "text": "x"})
        with mock.patch.object(
            agent.prompts,
            "load_prompts",
            side_effect=agent.prompts.PromptError(
                "功能提示词文件缺失或不可读：/tmp/prompts/fill_mechanical.md"),
        ):
            agent.run_chat(
                harness.payload, harness.emit, harness.cancel_event,
                project_root="/tmp/project",
            )
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "prompt")
        self.assertIn("/tmp/prompts/fill_mechanical.md", errors[0]["message"])

    def test_empty_content_retries_with_thinking_disabled_and_recovers(self):
        """长提示 + 小 max_tokens 时推理可能耗尽额度：应自动关闭思考重试并返回非空正文。"""
        calls = []

        def stream_factory(**kwargs):
            calls.append(kwargs)

            def generator():
                if len(calls) == 1:
                    yield {
                        "usage": {
                            "prompt_tokens": 2100,
                            "completion_tokens": 150,
                            "total_tokens": 2250,
                            "reasoning_tokens": 150,
                        }
                    }
                else:
                    for piece in ["这是", "非空", "正文。"]:
                        yield {"delta": piece}
                    yield {"usage": {"prompt_tokens": 2100, "completion_tokens": 8,
                                     "total_tokens": 2108, "reasoning_tokens": 0}}

            return generator()

        harness = _ChatHarness(
            {"mode": "explain_error", "text": "x",
             "options": {"max_tokens": 150, "thinking": "auto"}}
        )
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=stream_factory):
            harness.run()
        done = harness.done()
        self.assertIsNotNone(done)
        self.assertEqual(done["text"], "这是非空正文。")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["thinking"], "auto")
        self.assertEqual(calls[1]["thinking"], "disabled")
        self.assertIn("正在关闭思考模式重试", " ".join(harness.statuses()))
        self.assertEqual(done["usage"]["reasoning_tokens"], 150)

    def test_empty_content_still_empty_after_retry_returns_error(self):
        calls = []

        def stream_factory(**kwargs):
            calls.append(kwargs)

            def generator():
                yield {"usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                 "total_tokens": 15, "reasoning_tokens": 5}}

            return generator()

        harness = _ChatHarness(
            {"mode": "explain_error", "text": "x",
             "options": {"thinking": "auto"}}
        )
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=stream_factory):
            harness.run()
        self.assertEqual(len(calls), 2)
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "api")
        self.assertIn("没有返回正文内容", errors[0]["message"])
        self.assertIsNone(harness.done())

    def test_chat_request_contains_numbered_file_content(self):
        """根因回归：没有选区时，user 消息里也必须带上当前文件全文（带行号）。"""
        captured = {}

        def stream_factory(**kwargs):
            captured.update(kwargs)

            def generator():
                yield {"delta": "好的"}
                yield {"usage": {"prompt_tokens": 10, "completion_tokens": 1,
                                 "total_tokens": 11}}

            return generator()

        file_content = "import Mathlib\n\ntheorem t : True := by\n  sorry\n"
        harness = _ChatHarness(
            {
                "mode": "fill_mechanical",
                "text": "补全第 61 到 79 行",
                "context": {"file_name": "Exercises.lean", "file_content": file_content},
                "options": {},
            }
        )
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=stream_factory):
            with mock.patch.object(
                agent.lean_runner, "find_env", return_value={"kind": None, "path": ""}
            ):
                harness.run()
        user_message = captured["messages"][-1]["content"]
        self.assertIn("【当前文件】Exercises.lean（共 4 行；", user_message)
        self.assertIn("   1| import Mathlib", user_message)
        self.assertIn("   4|   sorry", user_message)
        self.assertIn("【用户请求】\n补全第 61 到 79 行", user_message)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# v0.4：多平台 provider（PROTOCOL.md §16.2 / §16.3）
# ---------------------------------------------------------------------------


class TestProviderOptions(unittest.TestCase):
    """chat options 的 provider 解析。"""

    def test_default_provider_deepseek(self):
        options = agent.normalize_options(None)
        self.assertEqual(options["provider"], "deepseek")
        self.assertEqual(options["model"], "")

    def test_provider_normalized(self):
        self.assertEqual(
            agent.normalize_options({"provider": "openai"})["provider"], "openai"
        )
        self.assertEqual(
            agent.normalize_options({"provider": "claude"})["provider"], "anthropic"
        )
        self.assertEqual(
            agent.normalize_options({"provider": "unknown-llm"})["provider"],
            "deepseek",
        )
        self.assertEqual(
            agent.normalize_options({"provider": ""})["provider"], "deepseek"
        )
        self.assertEqual(
            agent.normalize_options({"provider": "  Anthropic  "})["provider"],
            "anthropic",
        )


class TestRunChatProvider(_RunCase):
    """run_chat：provider / api_key / base_url 传给客户端，done 元数据带 provider/model。"""

    def test_default_provider_deepseek_passed_to_client(self):
        factory, calls = _recording_stream_factory(["解释如下。"])
        harness = _ChatHarness({"mode": "explain_error", "text": "为什么报错"})
        self.run_harness(harness, factory, find_env=FAKE_ENV, check_results=[])
        self.assertEqual(calls[0]["provider"], "deepseek")
        self.assertEqual(calls[0]["model"], "deepseek-flash")
        done = harness.done()
        self.assertEqual(done["provider"], "deepseek")
        self.assertEqual(done["model"], "deepseek-flash")
        self.assertEqual(harness.events[0]["provider"], "deepseek")

    def test_explicit_provider_and_model_passed_to_client(self):
        factory, calls = _recording_stream_factory(["解释如下。"])
        harness = _ChatHarness({
            "mode": "explain_error",
            "text": "为什么报错",
            "options": {"provider": "openai", "model": "gpt-4o"},
        })
        self.run_harness(harness, factory, find_env=FAKE_ENV, check_results=[])
        self.assertEqual(calls[0]["provider"], "openai")
        self.assertEqual(calls[0]["model"], "gpt-4o")
        done = harness.done()
        self.assertEqual(done["provider"], "openai")
        self.assertEqual(done["model"], "gpt-4o")

    def test_anthropic_default_model_from_preset(self):
        factory, calls = _recording_stream_factory(["解释如下。"])
        harness = _ChatHarness({
            "mode": "explain_error",
            "text": "为什么报错",
            "options": {"provider": "anthropic"},
        })
        self.run_harness(harness, factory, find_env=FAKE_ENV, check_results=[])
        self.assertEqual(calls[0]["provider"], "anthropic")
        self.assertEqual(calls[0]["model"], "claude-sonnet-4-5")
        self.assertEqual(harness.done()["model"], "claude-sonnet-4-5")

    def test_unknown_provider_falls_back_to_deepseek(self):
        factory, calls = _recording_stream_factory(["解释如下。"])
        harness = _ChatHarness({
            "mode": "explain_error",
            "text": "为什么报错",
            "options": {"provider": "no-such-provider"},
        })
        self.run_harness(harness, factory, find_env=FAKE_ENV, check_results=[])
        self.assertEqual(calls[0]["provider"], "deepseek")
        self.assertEqual(harness.done()["provider"], "deepseek")

    def test_provider_used_for_fill_repair_rounds(self):
        """fill_mechanical 的修复轮沿用同一 provider（repair_options 继承）。"""
        factory, calls = _recording_stream_factory(
            [_fragment(["wrong_tactic"]), _fragment(["trivial"])]
        )
        harness = _ChatHarness({
            "mode": "fill_mechanical",
            "text": "补全",
            "context": {"file_name": "Exercises.lean", "file_content": CONTEXT_FILE},
            "options": {"provider": "openai", "model": "gpt-4o", "max_tokens": 4096},
        })
        self.run_harness(
            harness, factory, find_env=FAKE_ENV,
            check_results=[_err_check(), _ok_check()],
        )
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(call["provider"] == "openai" for call in calls))
        self.assertEqual(harness.done()["provider"], "openai")

    def test_missing_key_message_mentions_provider_env(self):
        factory, calls = _recording_stream_factory(["不应生成"])
        harness = _ChatHarness({
            "mode": "explain_error",
            "text": "x",
            "options": {"provider": "anthropic"},
        })
        with mock.patch.object(agent.prompts, "load_prompts", return_value=PROMPT_DATA):
            with mock.patch.object(agent.config, "resolve_api_key", return_value=""):
                agent.run_chat(
                    harness.payload, harness.emit, harness.cancel_event,
                    project_root="/tmp/project",
                )
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "auth")
        self.assertIn("Anthropic", errors[0]["message"])
        self.assertIn("ANTHROPIC_API_KEY", errors[0]["message"])
        self.assertEqual(calls, [])

    def test_custom_without_base_url_returns_config_error(self):
        harness = _ChatHarness({
            "mode": "explain_error",
            "text": "x",
            "options": {"provider": "custom", "model": "my-model"},
        })
        with mock.patch.object(agent.prompts, "load_prompts", return_value=PROMPT_DATA):
            with mock.patch.object(agent.config, "resolve_api_key", return_value="sk-test"):
                with mock.patch.object(
                    agent.config, "resolve_base_url",
                    side_effect=agent.config.ConfigError(
                        "自定义平台必须填写 Base URL：请在设置中填写。"
                    ),
                ):
                    agent.run_chat(
                        harness.payload, harness.emit, harness.cancel_event,
                        project_root="/tmp/project",
                    )
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "bad_request")
        self.assertIn("Base URL", errors[0]["message"])

    def test_custom_without_model_returns_bad_request(self):
        harness = _ChatHarness({
            "mode": "explain_error",
            "text": "x",
            "options": {"provider": "custom"},
        })
        self.run_harness(harness, _recording_stream_factory(["x"])[0] if False else _fake_stream(["x"]),
                          find_env=FAKE_ENV, check_results=[])
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "bad_request")
        self.assertIn("模型", errors[0]["message"])
