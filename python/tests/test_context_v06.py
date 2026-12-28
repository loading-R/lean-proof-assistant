#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v0.6 上下文：选区优先 / full_file_content 永不进 prompt / 校验与回填分离。

对应 PROTOCOL.md §18.1：
- `build_user_message`：selection_only 只渲染选区（文件/1 基行号/“用户只选中了这部分，
  未选中内容未发送”说明）；`full_file_content` 永不进入 prompt；selection_only=False
  保持 v0.5 行为；旧 `useContext` / `use_context` 忽略；诊断/目标状态保留；
- `prepare_check_code` 与 fill_mechanical 的 `original_content` 优先
  `full_file_content`，否则 `file_content`；
- 端到端（mock LLM / mock Lean）：选区模式下模型只见选区，Lean 校验与最终回填用整份文件；
- promptAppend 回归（选区模式下 general/explain 追加仍进入对应 system 消息）。
"""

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

import agent  # noqa: E402

PROMPT_DATA = {
    "system": "系统提示词 SYSTEM_PROMPT_MARKER",
    "mode": "当前模式：解释 Lean 报错（explain_error）\n\n功能提示词 EXPLAIN_MODE_MARKER",
    "system_path": "/tmp/system.md",
    "mode_path": "/tmp/explain_error.md",
    "warnings": [],
}

FULL_FILE = (
    "import Mathlib\n"
    "\n"
    "theorem first_sel : 1 = 1 := by\n"
    "  sorry\n"
    "\n"
    "theorem second_unselected : 2 = 2 := by\n"
    "  sorry\n"
)
# FULL_FILE 的第 3–4 行
SELECTION = "theorem first_sel : 1 = 1 := by\n  sorry"

SELECTION_HEADER = (
    "【选中的代码】（文件 Select.lean，第 3–4 行；"
    "用户只选中了这部分，未选中内容未发送）"
)

FILL_FULL_FILE = (
    "import Mathlib\n"
    "\n"
    "theorem first_sel : 1 = 1 := by\n"
    "  sorry\n"
    "\n"
    "theorem second_unselected : 2 = 2 := by\n"
    "  sorry\n"
)
FILL_SELECTION = "theorem first_sel : 1 = 1 := by\n  sorry"


def make_selection_context(**overrides):
    """选区模式的标准 context（file_content 为空、full_file_content 为整份）。"""
    context = {
        "file_path": "/abs/Select.lean",
        "file_name": "Select.lean",
        "language_id": "lean4",
        "file_content": "",
        "selection": SELECTION,
        "selection_only": True,
        "selection_start_line": 3,
        "selection_end_line": 4,
        "full_file_content": FULL_FILE,
        "cursor_line": 3,
    }
    context.update(overrides)
    return context


def _fake_stream_factory(texts, calls, finish_reasons=None, usage=None):
    """按调用顺序返回回答并记录 stream_chat kwargs 的替身。"""
    reasons = list(finish_reasons or ["stop"] * len(texts))

    def factory(**kwargs):
        index = len(calls)
        calls.append(kwargs)
        answer = texts[index] if index < len(texts) else texts[-1]
        finish = reasons[index] if index < len(reasons) else "stop"

        def generator():
            yield {"delta": answer}
            yield {
                "usage": usage
                or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "finish_reason": finish,
            }

        return generator()

    return factory


def _messages_text(messages):
    """把 messages 里所有 content 拼成一段文本（便于断言泄漏）。"""
    parts = []
    for message in messages or []:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
    return "\n".join(parts)


def _run_chat_with_mock_llm(payload, texts, project_root="/tmp/project",
                            prompts_dir="/tmp/prompts", find_env=None,
                            check_results=None):
    """用 mock stream_chat 运行 run_chat，返回 (events, calls, check_calls)。"""
    events = []
    calls = []
    check_calls = []
    check_queue = list(check_results or [])

    def fake_check(code, **kwargs):
        check_calls.append(code)
        if check_queue:
            return check_queue.pop(0)
        return {"checked": True, "ok": True, "errors": [], "warnings": []}

    factory = _fake_stream_factory(texts, calls)
    with mock.patch.object(agent.prompts, "load_prompts", return_value=PROMPT_DATA):
        with mock.patch.object(agent.config, "resolve_api_key", return_value="sk-test"):
            with mock.patch.object(
                agent.config, "resolve_base_url", return_value="https://api.example.com"
            ):
                with mock.patch.object(
                    agent.llm_client, "stream_chat", side_effect=factory
                ):
                    with mock.patch.object(
                        agent.lean_runner, "find_env", return_value=find_env
                    ):
                        with mock.patch.object(
                            agent.lean_runner, "check_code", side_effect=fake_check
                        ):
                            agent.run_chat(
                                payload,
                                events.append,
                                threading.Event(),
                                project_root=project_root,
                                prompts_dir=prompts_dir,
                            )
    return events, calls, check_calls


# ---------------------------------------------------------------------------
# build_user_message：选区模式
# ---------------------------------------------------------------------------


class TestBuildUserMessageSelectionOnly(unittest.TestCase):
    """协议 §18.1 的选区 prompt 渲染规则。"""

    def test_selection_only_renders_only_selection(self):
        text = agent.build_user_message("解释这里的错误", make_selection_context())
        self.assertIn(SELECTION_HEADER, text)
        self.assertIn(
            "【选中的代码】（文件 Select.lean，第 3–4 行；"
            "用户只选中了这部分，未选中内容未发送）",
            text,
        )
        # 选区正文在 ```lean 块中
        self.assertIn(
            "```lean\ntheorem first_sel : 1 = 1 := by\n  sorry\n```", text
        )
        self.assertIn("【用户请求】\n解释这里的错误", text)
        # 不渲染【当前文件】，不泄露未选中内容（full_file_content）
        self.assertNotIn("【当前文件】", text)
        self.assertNotIn("second_unselected", text)
        self.assertNotIn("import Mathlib", text)
        self.assertNotIn("full_file_content", text)

    def test_selection_only_ignores_file_content_even_if_present(self):
        """selection_only=True 时不渲染 file_content（哪怕客户端误传了全文）。"""
        context = make_selection_context(
            file_content="IMPORT_SHOULD_NOT_RENDER\n" + FULL_FILE,
            full_file_content="FULL_SECRET_MARKER\n" + FULL_FILE,
        )
        text = agent.build_user_message("解释", context)
        self.assertIn("first_sel", text)
        self.assertIn("未选中内容未发送", text)
        self.assertNotIn("IMPORT_SHOULD_NOT_RENDER", text)
        self.assertNotIn("FULL_SECRET_MARKER", text)
        self.assertNotIn("second_unselected", text)
        self.assertNotIn("【当前文件】", text)

    def test_line_range_falls_back_to_full_file_without_leaking_it(self):
        """未给 selection_start/end 时，用 full_file_content 本地定位行号，但不渲染全文。"""
        context = make_selection_context()
        context.pop("selection_start_line")
        context.pop("selection_end_line")
        text = agent.build_user_message("解释", context)
        self.assertIn("文件 Select.lean，第 3–4 行", text)
        self.assertNotIn("second_unselected", text)
        self.assertNotIn("import Mathlib", text)

    def test_line_range_falls_back_to_file_content_without_rendering_it(self):
        context = {
            "file_name": "Select.lean",
            "file_content": FULL_FILE,
            "selection": SELECTION,
            "selection_only": True,
        }
        text = agent.build_user_message("解释", context)
        self.assertIn("文件 Select.lean，第 3–4 行", text)
        self.assertNotIn("second_unselected", text)
        self.assertNotIn("import Mathlib", text)
        self.assertNotIn("【当前文件】", text)

    def test_single_line_range_and_start_only(self):
        text = agent.build_user_message(
            "x",
            {
                "file_name": "A.lean",
                "selection": "example : True := trivial",
                "selection_only": True,
                "selection_start_line": 5,
                "selection_end_line": 5,
            },
        )
        self.assertIn("【选中的代码】（文件 A.lean，第 5 行；用户只选中了这部分，未选中内容未发送）", text)

        # 只给起始行：按选区行数推算结束行
        text = agent.build_user_message(
            "x",
            {
                "file_name": "A.lean",
                "selection": "第一行\n第二行",
                "selection_only": True,
                "selection_start_line": 10,
            },
        )
        self.assertIn("文件 A.lean，第 10–11 行", text)

    def test_reversed_line_numbers_are_swapped(self):
        text = agent.build_user_message(
            "x",
            {
                "file_name": "A.lean",
                "selection": "S",
                "selection_only": True,
                "selection_start_line": 8,
                "selection_end_line": 3,
            },
        )
        self.assertIn("文件 A.lean，第 3–8 行", text)

    def test_unknown_line_range_omits_numbers_but_keeps_note(self):
        text = agent.build_user_message(
            "x",
            {"file_name": "A.lean", "selection": "SELECTED_CODE", "selection_only": True},
        )
        self.assertIn(
            "【选中的代码】（文件 A.lean；用户只选中了这部分，未选中内容未发送）", text
        )
        self.assertIn("SELECTED_CODE", text)

    def test_file_path_basename_used_when_file_name_missing(self):
        text = agent.build_user_message(
            "x",
            {
                "file_path": "/a/b/PathName.lean",
                "selection": "S",
                "selection_only": True,
                "selection_start_line": 1,
                "selection_end_line": 1,
            },
        )
        self.assertIn("文件 PathName.lean，第 1 行", text)

    def test_empty_selection_in_selection_only_renders_no_file_or_full_content(self):
        """selection_only=True 但选区为空：不渲染文件/全文，但诊断与目标状态保留。"""
        text = agent.build_user_message(
            "解释",
            {
                "file_name": "A.lean",
                "file_content": "FILE_CONTENT_LEAK",
                "full_file_content": "FULL_FILE_LEAK",
                "selection": "   ",
                "selection_only": True,
                "diagnostics": [
                    {"line": 2, "column": 3, "severity": "error", "message": "boom"}
                ],
                "goals": {"goals": ["⊢ True"]},
            },
        )
        self.assertNotIn("FILE_CONTENT_LEAK", text)
        self.assertNotIn("FULL_FILE_LEAK", text)
        self.assertNotIn("【当前文件】", text)
        self.assertNotIn("【选中的代码】", text)
        self.assertIn("【Lean 诊断】\n- 2:3 error: boom", text)
        self.assertIn("【当前目标状态（Lean LSP）】", text)
        self.assertIn("【用户请求】\n解释", text)

    def test_diagnostics_and_goals_kept_in_selection_only_mode(self):
        """选区是文件上下文；诊断/目标状态是独立上下文，解释报错时仍需保留。"""
        text = agent.build_user_message(
            "为什么报错",
            make_selection_context(
                diagnostics=[
                    {"line": 4, "column": 2, "severity": "error", "message": "unknown tactic"}
                ],
                goals={"rendered": "```lean\n⊢ 1 = 1\n```", "line": 4},
            ),
        )
        self.assertIn("【选中的代码】", text)
        self.assertIn("- 4:2 error: unknown tactic", text)
        self.assertIn("【当前目标状态（Lean LSP）】\n```lean\n⊢ 1 = 1\n```", text)
        self.assertLess(text.index("【选中的代码】"), text.index("【Lean 诊断】"))
        self.assertLess(text.index("【Lean 诊断】"), text.index("【当前目标状态"))
        self.assertLess(text.index("【当前目标状态"), text.index("【用户请求】"))
        self.assertNotIn("second_unselected", text)


class TestFormatSelectionContext(unittest.TestCase):
    """format_selection_context 纯函数格式。"""

    def test_full_format(self):
        self.assertEqual(
            agent.format_selection_context("X.lean", "example : True := rfl", "12", "18"),
            "【选中的代码】（文件 X.lean，第 12–18 行；"
            "用户只选中了这部分，未选中内容未发送）\n"
            "```lean\nexample : True := rfl\n```",
        )

    def test_single_line_trailing_newline_trimmed(self):
        self.assertEqual(
            agent.format_selection_context("X.lean", "code\n", 12, 12),
            "【选中的代码】（文件 X.lean，第 12 行；"
            "用户只选中了这部分，未选中内容未发送）\n"
            "```lean\ncode\n```",
        )

    def test_no_name_no_range(self):
        self.assertEqual(
            agent.format_selection_context("", "code", 0, 0),
            "【选中的代码】（用户只选中了这部分，未选中内容未发送）\n"
            "```lean\ncode\n```",
        )

    def test_empty_selection_returns_empty(self):
        self.assertEqual(agent.format_selection_context("X.lean", "", 1, 2), "")
        self.assertEqual(agent.format_selection_context("X.lean", "  \n", 1, 2), "")


# ---------------------------------------------------------------------------
# selection_only=False：保持 v0.5 行为；full_file_content 永不进 prompt
# ---------------------------------------------------------------------------


class TestContextLegacyAndFullFileIsolation(unittest.TestCase):
    """v0.5 行为回归 + full_file_content 隔离 + 旧 useContext 忽略。"""

    def test_selection_only_false_keeps_v05_behavior(self):
        context = {
            "file_name": "Foo.lean",
            "file_content": FULL_FILE,
            "selection": SELECTION,
            "selection_start_line": 3,
            "selection_end_line": 4,
            "selection_only": False,
            "full_file_content": FULL_FILE + "\n-- FULL_ONLY_SECRET_MARKER\n",
        }
        text = agent.build_user_message("解释", context)
        self.assertIn("【当前文件】Foo.lean（共 7 行；", text)
        self.assertIn("   3| theorem first_sel : 1 = 1 := by", text)
        self.assertIn("【选中的代码】\n```lean\n", text)
        self.assertLess(text.index("【当前文件】"), text.index("【选中的代码】"))
        # full_file_content 永不进入 prompt
        self.assertNotIn("FULL_ONLY_SECRET_MARKER", text)

    def test_selection_only_omitted_keeps_v05_behavior(self):
        text = agent.build_user_message(
            "看看",
            {"file_name": "Foo.lean", "file_content": "import Mathlib\n\ntheorem a : True := by\n  trivial\n"},
        )
        self.assertIn("【当前文件】Foo.lean（共 4 行；", text)
        self.assertIn("   1| import Mathlib", text)
        self.assertIn("   4|   trivial", text)

    def test_full_file_content_never_rendered_in_any_mode(self):
        """不论 selection_only 真假，full_file_content 的独有内容都不进 prompt。"""
        marker = "FULL_FILE_ONLY_SECRET_MARKER"
        for selection_only in (False, True, None):
            context = {
                "file_name": "Foo.lean",
                "file_content": FULL_FILE,
                "selection": SELECTION,
                "selection_start_line": 3,
                "selection_end_line": 4,
                "full_file_content": marker + "\n" + FULL_FILE,
            }
            if selection_only is not None:
                context["selection_only"] = selection_only
            text = agent.build_user_message("请求", context)
            self.assertNotIn(marker, text, "selection_only={0!r}".format(selection_only))
            self.assertIn("first_sel", text)

    def test_use_context_fields_are_ignored(self):
        """旧 useContext / use_context 字段一律忽略（上下文总是自动携带）。"""
        context = {
            "file_name": "Foo.lean",
            "file_content": "LINE_A\nLINE_B\n",
            "selection": "",
            "useContext": False,
            "use_context": False,
        }
        text = agent.build_user_message("hi", context)
        self.assertIn("【当前文件】Foo.lean", text)
        self.assertIn("LINE_A", text)
        self.assertIn("LINE_B", text)

        options = agent.normalize_options(
            {"use_context": False, "useContext": False, "provider": "deepseek"}
        )
        self.assertNotIn("use_context", options)
        self.assertNotIn("useContext", options)

    def test_selection_only_flag_boolean_coercion(self):
        """selection_only 为字符串布尔时也按语义处理（"false" 不当作选区模式）。"""
        text = agent.build_user_message(
            "x",
            {
                "file_name": "Foo.lean",
                "file_content": FULL_FILE,
                "selection": SELECTION,
                "selection_only": "false",
            },
        )
        self.assertIn("【当前文件】Foo.lean", text)
        self.assertNotIn("未选中内容未发送", text)
        for truthy in ("true", "TRUE", "1", True):
            context = make_selection_context(selection_only=truthy)
            selection_text = agent.build_user_message("x", context)
            self.assertNotIn("【当前文件】", selection_text)
            self.assertIn("未选中内容未发送", selection_text)

    def test_use_context_option_does_not_suppress_context_in_run_chat(self):
        payload = {
            "mode": "explain_error",
            "text": "解释",
            "context": {
                "file_name": "Foo.lean",
                "file_content": "CONTEXT_LINE_MARKER",
                "selection": "",
            },
            "options": {
                "provider": "deepseek",
                "api_key": "sk-test",
                "base_url": "https://api.example.com",
                "use_context": False,
                "useContext": False,
            },
        }
        events, calls, _checks = _run_chat_with_mock_llm(payload, ["解释如下。"])
        self.assertTrue(any(event.get("event") == "done" for event in events))
        all_text = _messages_text(calls[0]["messages"])
        self.assertIn("CONTEXT_LINE_MARKER", all_text)
        self.assertIn("【当前文件】Foo.lean", all_text)


# ---------------------------------------------------------------------------
# prepare_check_code / fill：优先 full_file_content
# ---------------------------------------------------------------------------


CHECK_FULL = (
    "import Mathlib\n"
    "\n"
    "namespace Demo\n"
    "\n"
    "theorem target_decl : 1 = 1 := by\n"
    "  sorry\n"
    "\n"
    "theorem other_decl : 2 = 2 := by\n"
    "  sorry\n"
    "\n"
    "end Demo\n"
)
TARGET_FRAGMENT = "```lean\ntheorem target_decl : 1 = 1 := by\n  norm_num\n```"


class TestPrepareCheckCodeUsesFullFile(unittest.TestCase):
    """协议 §18.1：prepare_check_code 的 original_content 优先 full_file_content。"""

    def test_selection_only_context_uses_full_file_for_splicing(self):
        context = {
            "file_name": "Demo.lean",
            "file_content": "",
            "selection": "theorem target_decl : 1 = 1 := by\n  sorry",
            "selection_only": True,
            "full_file_content": CHECK_FULL,
        }
        prepared = agent.prepare_check_code(TARGET_FRAGMENT, context, is_mathlib=True)
        self.assertIsNotNone(prepared)
        self.assertEqual(prepared["target"], "spliced")
        self.assertEqual(prepared["decl_names"], ["target_decl"])
        self.assertIn("other_decl", prepared["code"])
        self.assertIn("namespace Demo", prepared["code"])
        self.assertIn("end Demo", prepared["code"])
        self.assertIn("norm_num", prepared["code"])
        self.assertNotIn("sorry", prepared["code"].split("theorem target_decl")[1].split("theorem other_decl")[0])

    def test_full_file_content_takes_precedence_over_file_content(self):
        """两者都在时用 full_file_content（片段只在 full 里能匹配到）。"""
        context = {
            "file_name": "Demo.lean",
            "file_content": "import Mathlib\n\ntheorem other_decl : 2 = 2 := by\n  sorry\n",
            "full_file_content": CHECK_FULL,
        }
        prepared = agent.prepare_check_code(TARGET_FRAGMENT, context, is_mathlib=True)
        self.assertEqual(prepared["target"], "spliced")
        self.assertEqual(prepared["decl_names"], ["target_decl"])
        self.assertIn("other_decl", prepared["code"])

    def test_falls_back_to_file_content_when_full_missing(self):
        context = {"file_name": "Demo.lean", "file_content": CHECK_FULL}
        prepared = agent.prepare_check_code(TARGET_FRAGMENT, context, is_mathlib=True)
        self.assertEqual(prepared["target"], "spliced")
        self.assertEqual(prepared["decl_names"], ["target_decl"])

    def test_blank_full_file_content_falls_back_to_file_content(self):
        for blank in ("", "   ", "\n\t\n"):
            context = {
                "file_name": "Demo.lean",
                "file_content": CHECK_FULL,
                "full_file_content": blank,
            }
            prepared = agent.prepare_check_code(TARGET_FRAGMENT, context, is_mathlib=True)
            self.assertEqual(prepared["target"], "spliced")
            self.assertEqual(prepared["decl_names"], ["target_decl"])

    def test_context_original_content_helper(self):
        self.assertEqual(
            agent._context_original_content(
                {"full_file_content": "FULL", "file_content": "FILE"}
            ),
            "FULL",
        )
        self.assertEqual(agent._context_original_content({"file_content": "FILE"}), "FILE")
        self.assertEqual(
            agent._context_original_content(
                {"full_file_content": "", "file_content": "FILE"}
            ),
            "FILE",
        )
        self.assertEqual(
            agent._context_original_content(
                {"full_file_content": " \n ", "file_content": "FILE"}
            ),
            "FILE",
        )
        self.assertEqual(agent._context_original_content(None), "")
        self.assertEqual(agent._context_original_content({"file_content": 123}), "")


# ---------------------------------------------------------------------------
# 端到端：选区 prompt vs 整文件校验 / 回填
# ---------------------------------------------------------------------------


class TestRunChatSelectionSeparation(unittest.TestCase):
    """mock LLM + mock Lean：验证“模型只见选区，校验/回填用整份文件”。"""

    def test_explain_prompt_has_selection_but_not_full_file(self):
        payload = {
            "mode": "explain_error",
            "text": "解释这里的错误",
            "context": make_selection_context(
                diagnostics=[
                    {"line": 4, "column": 2, "severity": "error", "message": "unknown tactic"}
                ]
            ),
            "options": {
                "provider": "deepseek",
                "model": "deepseek-flash",
                "api_key": "sk-test",
                "base_url": "https://api.example.com",
            },
        }
        events, calls, _checks = _run_chat_with_mock_llm(payload, ["因为 tactic 不适用。"])
        done = [event for event in events if event.get("event") == "done"][-1]
        self.assertEqual(done["text"], "因为 tactic 不适用。")
        self.assertFalse(done["lean"]["checked"])
        self.assertEqual(len(calls), 1)
        user_message = calls[0]["messages"][-1]["content"]
        self.assertIn("【选中的代码】", user_message)
        self.assertIn("未选中内容未发送", user_message)
        self.assertIn("first_sel", user_message)
        self.assertIn("unknown tactic", user_message)
        self.assertNotIn("second_unselected", user_message)
        self.assertNotIn("import Mathlib", user_message)
        self.assertNotIn("【当前文件】", user_message)
        # 系统提示词里也不能出现 full_file_content 的独有内容
        all_text = _messages_text(calls[0]["messages"])
        self.assertNotIn("second_unselected", all_text)

    def test_fill_validation_and_output_use_full_file_while_prompt_uses_selection(self):
        """fill_mechanical：模型只见选区；spliced 校验与最终完整文件来自 full_file_content。"""
        answer = (
            "已补全：\n\n"
            "```lean\n"
            "theorem first_sel : 1 = 1 := by\n"
            "  norm_num\n"
            "```\n"
        )
        context = {
            "file_path": "/abs/Select.lean",
            "file_name": "Select.lean",
            "language_id": "lean4",
            "file_content": "",
            "selection": FILL_SELECTION,
            "selection_only": True,
            "selection_start_line": 3,
            "selection_end_line": 4,
            "full_file_content": FILL_FULL_FILE,
            "cursor_line": 3,
        }
        payload = {
            "mode": "fill_mechanical",
            "text": "补全当前选区里的机械步骤",
            "context": context,
            "options": {
                "provider": "deepseek",
                "model": "deepseek-flash",
                "api_key": "sk-test",
                "base_url": "https://api.example.com",
                "max_tokens": 4096,
            },
        }
        fake_env = {
            "kind": "mathlib",
            "path": "/fake/lean/env",
            "is_mathlib": True,
            "toolchain": "leanprover/test",
        }
        ok_check = {
            "checked": True,
            "ok": True,
            "env": "/fake/lean/env",
            "toolchain": "leanprover/test",
            "errors": [],
            "warnings": [
                {
                    "line": 7,
                    "column": 1,
                    "severity": "warning",
                    "message": "declaration uses 'sorry'",
                }
            ],
            "duration_ms": 3,
        }
        events, calls, check_calls = _run_chat_with_mock_llm(
            payload, [answer], find_env=fake_env, check_results=[ok_check]
        )
        done = [event for event in events if event.get("event") == "done"][-1]

        # 1) 发给模型的 prompt 只含选区，不含未选中的声明
        self.assertEqual(len(calls), 1)
        prompt_text = _messages_text(calls[0]["messages"])
        self.assertIn("first_sel", prompt_text)
        self.assertIn("未选中内容未发送", prompt_text)
        self.assertNotIn("second_unselected", prompt_text)
        self.assertNotIn("【当前文件】", prompt_text)

        # 2) Lean 校验的是拼进整份文件后的完整代码（含未选中声明）
        self.assertEqual(len(check_calls), 1)
        checked_code = check_calls[0]
        self.assertIn("import Mathlib", checked_code)
        self.assertIn("theorem first_sel", checked_code)
        self.assertIn("norm_num", checked_code)
        self.assertIn("second_unselected", checked_code)
        self.assertIn("sorry", checked_code)

        # 3) 最终回答 / 机械判定用整份文件：保留未选中声明，补全 first_sel
        self.assertTrue(done["lean"]["final_ok"])
        self.assertTrue(done["lean"]["mechanical"]["filled"])
        self.assertEqual(done["lean"]["mechanical"]["filled"][0]["name"], "first_sel")
        self.assertIn("second_unselected", done["text"])
        self.assertIn("norm_num", done["text"])
        self.assertIn("```lean", done["text"])

    def test_fill_fallback_output_uses_full_file_content(self):
        """fill 失败整体回退时，original_content 取 full_file_content（非空选区）。"""
        full = (
            "import Mathlib\n\n"
            "-- FULL_FILE_FALLBACK_MARKER\n"
            "theorem hole : True := by\n"
            "  sorry\n"
        )
        context = {
            "file_name": "Fallback.lean",
            "file_content": "",
            "selection": "theorem hole : True := by\n  sorry",
            "selection_only": True,
            "selection_start_line": 4,
            "selection_end_line": 5,
            "full_file_content": full,
        }
        payload = {
            "mode": "fill_mechanical",
            "text": "补全",
            "context": context,
            "options": {
                "provider": "deepseek",
                "model": "deepseek-flash",
                "api_key": "sk-test",
                "base_url": "https://api.example.com",
            },
        }
        # 找不到 Lean 环境 → 直接整体回退为 original_content
        events, calls, check_calls = _run_chat_with_mock_llm(
            payload, ["回答"], find_env=None, check_results=[]
        )
        done = [event for event in events if event.get("event") == "done"][-1]
        self.assertEqual(check_calls, [])
        self.assertTrue(done["lean"]["mechanical"]["fallback"])
        self.assertFalse(done["lean"]["final_ok"])
        self.assertIn("FULL_FILE_FALLBACK_MARKER", done["text"])
        self.assertIn("theorem hole", done["text"])
        # 模型 prompt 仍只有选区
        prompt_text = _messages_text(calls[0]["messages"])
        self.assertNotIn("FULL_FILE_FALLBACK_MARKER", prompt_text)
        self.assertIn("theorem hole", prompt_text)


# ---------------------------------------------------------------------------
# promptAppend 回归（选区模式下）
# ---------------------------------------------------------------------------


class TestPromptAppendWithSelection(unittest.TestCase):
    """选区模式下 promptAppend 仍进入对应 system 消息（v0.5 回归）。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="context_append_test_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.prompts_dir = os.path.join(self.root, "prompts")
        os.makedirs(self.prompts_dir)
        files = {
            "system_prompt.md": "内置系统提示词 SYSTEM_BUILTIN_MARKER。\n",
            "fill_mechanical.md": "内置机械规则 FILL_BUILTIN_MARKER。\n",
            "explain_error.md": "内置报错规则 EXPLAIN_BUILTIN_MARKER。\n",
        }
        for name, text in files.items():
            with open(os.path.join(self.prompts_dir, name), "w", encoding="utf-8") as fp:
                fp.write(text)

    def _run(self, mode, prompt_append):
        calls = []
        events = []
        payload = {
            "mode": mode,
            "text": "解释这个错误",
            "history": [
                {"role": "user", "content": "HISTORY_USER_MARKER"},
                {"role": "assistant", "content": "HISTORY_ASSISTANT_MARKER"},
            ],
            "context": make_selection_context(),
            "options": {
                "provider": "deepseek",
                "model": "deepseek-flash",
                "api_key": "sk-test",
                "base_url": "https://api.example.com",
                "prompt_append": prompt_append,
                "use_context": False,
                "useContext": False,
            },
        }
        factory = _fake_stream_factory(["回答。"], calls)
        with mock.patch.object(agent.config, "resolve_api_key", return_value="sk-test"):
            with mock.patch.object(
                agent.config, "resolve_base_url", return_value="https://api.example.com"
            ):
                with mock.patch.object(
                    agent.llm_client, "stream_chat", side_effect=factory
                ):
                    agent.run_chat(
                        payload,
                        events.append,
                        threading.Event(),
                        project_root=self.root,
                        prompts_dir=self.prompts_dir,
                    )
        return events, calls

    def test_append_reaches_system_and_mode_messages_with_selection_prompt(self):
        events, calls = self._run(
            "explain_error",
            {
                "general": "GENERAL_APPEND_MARKER",
                "fill_mechanical": "FILL_APPEND_MARKER",
                "explain_error": "EXPLAIN_APPEND_MARKER",
            },
        )
        self.assertTrue(any(event.get("event") == "done" for event in events))
        messages = calls[0]["messages"]
        self.assertEqual([m["role"] for m in messages[:2]], ["system", "system"])
        system_text, mode_text = messages[0]["content"], messages[1]["content"]
        self.assertIn("SYSTEM_BUILTIN_MARKER", system_text)
        self.assertIn("GENERAL_APPEND_MARKER", system_text)
        self.assertNotIn("FILL_APPEND_MARKER", system_text)
        self.assertNotIn("EXPLAIN_APPEND_MARKER", system_text)
        self.assertIn("EXPLAIN_BUILTIN_MARKER", mode_text)
        self.assertIn("EXPLAIN_APPEND_MARKER", mode_text)
        self.assertNotIn("GENERAL_APPEND_MARKER", mode_text)
        self.assertNotIn("FILL_APPEND_MARKER", mode_text)
        # 历史仍在（v0.5 行为），选区 prompt 只含选区
        all_text = _messages_text(messages)
        self.assertIn("HISTORY_USER_MARKER", all_text)
        self.assertIn("HISTORY_ASSISTANT_MARKER", all_text)
        user_text = messages[-1]["content"]
        self.assertIn("first_sel", user_text)
        self.assertIn("未选中内容未发送", user_text)
        self.assertNotIn("second_unselected", user_text)
        self.assertNotIn("【当前文件】", user_text)

    def test_fill_mode_append_only_fill_segment_with_selection_prompt(self):
        events, calls = self._run(
            "fill_mechanical",
            {
                "general": "GENERAL_APPEND_MARKER",
                "fill_mechanical": "FILL_APPEND_MARKER",
                "explain_error": "EXPLAIN_APPEND_MARKER",
            },
        )
        self.assertTrue(any(event.get("event") == "done" for event in events))
        messages = calls[0]["messages"]
        system_text, mode_text = messages[0]["content"], messages[1]["content"]
        self.assertIn("GENERAL_APPEND_MARKER", system_text)
        self.assertIn("FILL_BUILTIN_MARKER", mode_text)
        self.assertIn("FILL_APPEND_MARKER", mode_text)
        self.assertNotIn("EXPLAIN_APPEND_MARKER", mode_text)
        user_text = messages[-1]["content"]
        self.assertIn("未选中内容未发送", user_text)
        self.assertNotIn("second_unselected", user_text)


if __name__ == "__main__":
    unittest.main()
