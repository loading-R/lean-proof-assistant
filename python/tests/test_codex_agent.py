#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex 订阅平台的后端集成测试（v0.6，PROTOCOL.md §18.2）。

覆盖：
- agent.run_chat：provider=codex 不解析/不要求 API Key、Base URL；done 带 provider/model；
  options.codex_path 透传；自定义 model 传 `-m`；明文 default 不传 `-m`；
- 登录失败 → 中文 error 事件（快速）；turn.failed → 中文 error 事件；
- 选区模式 + promptAppend + 历史经 Codex stdin 发送（只含选区，不含 full_file_content）；
- fill_mechanical 修复轮仍走 Codex（codex_path/project_root 透传），prompt 保持选区、
  校验/回填用整份文件；
- 流式生成中取消 → done(cancelled=true)；
- llm_client 的 codex 分派与异常映射（LLMError / RequestCancelled / models fallback）；
- server JSONL：providers 6 平台、models codex fallback、chat codex（假 CLI 成功 / 未登录失败）；
- 真实本机 Codex CLI 未登录错误路径（已登录或未安装时自动 skip）。

除最后一项外均使用假 CLI（无网络、无额度消耗）。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_DIR = os.path.dirname(_HERE)
PROJECT_ROOT = os.path.dirname(_PYTHON_DIR)
sys.path.insert(0, _PYTHON_DIR)
sys.path.insert(0, _HERE)  # 复用 test_server.ServerProcess 与 test_codex_client 的假 CLI 工具

import agent  # noqa: E402
import codex_client  # noqa: E402
import config  # noqa: E402
import llm_client  # noqa: E402
import providers  # noqa: E402
import test_server  # noqa: E402
from test_codex_client import EVENTS_SUCCESS, install_fake_codex, read_records  # noqa: E402

FULL_FILE_MARKER = "FULL_FILE_SECRET_MARKER"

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


def _write_prompt(directory, name, text):
    with open(os.path.join(directory, name), "w", encoding="utf-8") as fp:
        fp.write(text)


class CodexAgentBase(unittest.TestCase):
    """准备临时项目（含最小 prompts）、假 CLI、记录文件与隔离 env。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codex_agent_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = install_fake_codex(os.path.join(self.tmp, "bin"))
        self.record_path = os.path.join(self.tmp, "records.jsonl")
        self.root = os.path.join(self.tmp, "project")
        self.prompts_dir = os.path.join(self.root, "prompts")
        os.makedirs(self.prompts_dir)
        _write_prompt(
            self.prompts_dir, "system_prompt.md", "内置系统提示词 SYSTEM_PROMPT_MARKER。\n"
        )
        _write_prompt(
            self.prompts_dir, "fill_mechanical.md", "内置机械步骤规则 FILL_RULE_MARKER。\n"
        )
        _write_prompt(
            self.prompts_dir, "explain_error.md", "内置解释报错规则 EXPLAIN_RULE_MARKER。\n"
        )
        self.codex_home = os.path.join(self.tmp, "codex_home")
        self.base_fake_env = {
            "FAKE_CODEX_RECORD": self.record_path,
            "FAKE_CODEX_LOGIN": "ok",
            "FAKE_CODEX_EXEC_EVENTS": json.dumps(EVENTS_SUCCESS, ensure_ascii=False),
            "FAKE_CODEX_EXEC_EVENTS_BY_CALL": "",
            "FAKE_CODEX_RAW_STDOUT": "[]",
            "FAKE_CODEX_STDERR": "",
            "FAKE_CODEX_DELAY": "0",
            "FAKE_CODEX_SLEEP": "0",
            "FAKE_CODEX_EXIT": "0",
            "CODEX_HOME": self.codex_home,
            "OPENAI_API_KEY": "",
            "CODEX_API_KEY": "",
            "OPENAI_BASE_URL": "",
        }
        patcher = mock.patch.dict(os.environ, self.base_fake_env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- 工具 ----
    def set_env(self, **values):
        """设置假 CLI 相关环境变量（字符串原样，其他值 JSON 编码）。"""
        for key, value in values.items():
            if isinstance(value, str):
                os.environ[key] = value
            else:
                os.environ[key] = json.dumps(value, ensure_ascii=False)

    def set_events(self, events):
        self.set_env(FAKE_CODEX_EXEC_EVENTS=events, FAKE_CODEX_EXEC_EVENTS_BY_CALL="")

    def records(self, kind=None):
        records = read_records(self.record_path)
        if kind == "exec":
            return [item for item in records if item["args"][:1] == ["exec"]]
        if kind == "login":
            return [item for item in records if item["args"][:2] == ["login", "status"]]
        return records

    def codex_payload(self, text="请解释这个错误", mode="explain_error", options=None,
                      context=None, history=None):
        opts = {"provider": "codex", "codex_path": self.fake}
        opts.update(options or {})
        payload = {"mode": mode, "text": text, "options": opts}
        if context is not None:
            payload["context"] = context
        if history is not None:
            payload["history"] = history
        return payload

    def run_chat(self, payload, cancel_event=None):
        events = []
        agent.run_chat(
            payload,
            lambda event: events.append(dict(event)),
            cancel_event or threading.Event(),
            project_root=self.root,
            prompts_dir=self.prompts_dir,
        )
        return events

    @staticmethod
    def done_of(events):
        dones = [event for event in events if event.get("event") == "done"]
        return dones[-1] if dones else None

    @staticmethod
    def errors_of(events):
        return [event for event in events if event.get("event") == "error"]


# ---------------------------------------------------------------------------
# options / provider 注册表
# ---------------------------------------------------------------------------


class TestCodexOptions(unittest.TestCase):
    """agent.normalize_options 的 codex 字段与 provider 注册表。"""

    def test_normalize_options_codex_path(self):
        options = agent.normalize_options(None)
        self.assertEqual(options["codex_path"], "")
        self.assertEqual(options["provider"], "deepseek")
        options = agent.normalize_options(
            {"provider": "codex-cli", "codex_path": "  /opt/codex  "}
        )
        self.assertEqual(options["provider"], "codex")
        self.assertEqual(options["codex_path"], "/opt/codex")
        # camelCase 兼容别名
        options = agent.normalize_options({"codexPath": "/alias/codex"})
        self.assertEqual(options["codex_path"], "/alias/codex")
        options = agent.normalize_options({"codex_path": "/snake/codex", "codexPath": "/camel"})
        self.assertEqual(options["codex_path"], "/snake/codex")

    def test_provider_registry_has_codex_sixth(self):
        items = providers.list_providers()
        self.assertEqual(
            [item["id"] for item in items],
            ["deepseek", "openai", "anthropic", "gemini", "custom", "codex"],
        )
        codex = [item for item in items if item["id"] == "codex"][0]
        self.assertEqual(codex["label"], "Codex（ChatGPT 订阅）")
        self.assertEqual(codex["protocol"], "codex")
        self.assertEqual(codex["default_base_url"], "")
        self.assertFalse(codex["requires_base_url"])
        self.assertFalse(codex["requires_key"])
        self.assertEqual(codex["models"], ["default"])
        self.assertEqual(codex["env"], [])
        self.assertTrue(codex["display"])
        # 其余平台仍需要 API Key / Base URL 语义不变
        for item in items:
            if item["id"] != "codex":
                self.assertTrue(item["requires_key"], item["id"])
        self.assertFalse(providers.requires_api_key("codex"))
        self.assertTrue(providers.requires_api_key("deepseek"))
        self.assertTrue(providers.is_codex("codex"))
        self.assertFalse(providers.is_codex("deepseek"))

    def test_provider_normalize_and_defaults(self):
        for alias in ("codex", "Codex", "codex-cli", "codex_cli", " CODEX-CLI "):
            self.assertEqual(providers.normalize_provider(alias), "codex")
        self.assertEqual(providers.provider_protocol("codex"), "codex")
        self.assertEqual(
            providers.provider_default_models("codex"),
            [{"id": "default", "name": "默认（Codex 自动选择）"}],
        )
        self.assertEqual(providers.provider_default_model("codex"), "default")
        self.assertEqual(config.resolve_model("", "codex"), "default")
        self.assertEqual(config.resolve_model("default", "codex"), "default")
        self.assertEqual(config.resolve_model("gpt-5.3-codex", "codex"), "gpt-5.3-codex")

    def test_config_codex_never_resolves_api_key_or_base_url(self):
        root = tempfile.mkdtemp(prefix="codex_config_test_")
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, ".env"), "w", encoding="utf-8") as fp:
            fp.write("Deepseek_api = sk-deepseek\nCODEX_API_KEY = sk-codex-should-be-ignored\n")
        with mock.patch.dict(
            os.environ, {"CODEX_CLI_PATH": "", "OPENAI_API_KEY": "sk-openai"}, clear=False
        ):
            self.assertEqual(config.resolve_api_key(root, "sk-explicit", "codex"), "")
            self.assertEqual(config.resolve_api_key(root, "", "codex"), "")
            self.assertEqual(config.api_key_source(root, "sk-explicit", "codex"), "none")
            self.assertEqual(config.resolve_base_url(root, "https://x.example/v1", "codex"), "")
            self.assertEqual(config.resolve_base_url(root, "", "codex"), "")
        # 其他平台不受影响
        self.assertEqual(config.resolve_api_key(root, "sk-explicit", "openai"), "sk-explicit")


# ---------------------------------------------------------------------------
# agent.run_chat 走 Codex
# ---------------------------------------------------------------------------


class TestCodexAgentChat(CodexAgentBase):
    """run_chat(provider=codex) 的成功 / 错误 / 取消 / 选区 prompt 行为。"""

    def test_explain_chat_success_without_key_or_base_url(self):
        self.set_events(EVENTS_SUCCESS)
        with mock.patch.object(
            agent.config, "resolve_api_key",
            side_effect=AssertionError("codex 不应解析 API Key"),
        ) as key_mock:
            with mock.patch.object(
                agent.config, "resolve_base_url",
                side_effect=AssertionError("codex 不应解析 Base URL"),
            ) as base_mock:
                events = self.run_chat(self.codex_payload("解释一下"))

        self.assertFalse(key_mock.called, "codex 不应调用 resolve_api_key")
        self.assertFalse(base_mock.called, "codex 不应调用 resolve_base_url")

        start = events[0]
        self.assertEqual(start["event"], "start")
        self.assertEqual(start["provider"], "codex")
        self.assertEqual(start["model"], "default")
        self.assertEqual(
            [e["text"] for e in events if e.get("event") == "delta"],
            ["这是 Codex 的回答。"],
        )
        done = self.done_of(events)
        self.assertIsNotNone(done)
        self.assertEqual(done["text"], "这是 Codex 的回答。")
        self.assertEqual(done["provider"], "codex")
        self.assertEqual(done["model"], "default")
        self.assertFalse(done["cancelled"])
        self.assertFalse(done["lean"]["checked"])
        self.assertEqual(
            done["usage"],
            {
                "prompt_tokens": 12,
                "completion_tokens": 5,
                "total_tokens": 17,
                "reasoning_tokens": 2,
            },
        )
        self.assertEqual(self.errors_of(events), [])

        # 先 login status 预检，再 exec；不传 -m；-C project_root
        self.assertEqual(len(self.records("login")), 1)
        execs = self.records("exec")
        self.assertEqual(len(execs), 1)
        self.assertNotIn("-m", execs[0]["args"])
        self.assertEqual(execs[0]["args"][-2:], [self.root, "-"])
        stdin = execs[0]["stdin"]
        self.assertIn("SYSTEM_PROMPT_MARKER", stdin)
        self.assertIn("EXPLAIN_RULE_MARKER", stdin)
        self.assertIn("解释一下", stdin)
        self.assertIn("不要修改", stdin)
        self.assertIn("直接回答", stdin)

    def test_explicit_default_model_omits_minus_m(self):
        self.set_events(EVENTS_SUCCESS)
        events = self.run_chat(
            self.codex_payload("解释", options={"model": "default"})
        )
        self.assertEqual(self.done_of(events)["model"], "default")
        self.assertNotIn("-m", self.records("exec")[0]["args"])

    def test_custom_model_passed_as_minus_m_and_in_done(self):
        self.set_events(EVENTS_SUCCESS)
        events = self.run_chat(
            self.codex_payload("解释", options={"model": "gpt-5.3-codex"})
        )
        done = self.done_of(events)
        self.assertEqual(done["model"], "gpt-5.3-codex")
        self.assertEqual(events[0]["model"], "gpt-5.3-codex")
        args = self.records("exec")[0]["args"]
        self.assertEqual(
            args[-5:], ["-C", self.root, "-m", "gpt-5.3-codex", "-"]
        )

    def test_codex_path_option_reaches_llm_client(self):
        """run_chat 把 options.codex_path 与 project_root 透传给 llm_client.stream_chat。"""
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)

            def generator():
                yield {"delta": "好"}
                yield {
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    "finish_reason": "stop",
                }

            return generator()

        with mock.patch.object(agent.config, "resolve_api_key") as key_mock:
            with mock.patch.object(agent.config, "resolve_base_url") as base_mock:
                with mock.patch.object(
                    agent.llm_client, "stream_chat", side_effect=factory
                ):
                    events = []
                    agent.run_chat(
                        self.codex_payload("解释", options={"codex_path": "/custom/codex"}),
                        events.append,
                        threading.Event(),
                        project_root=self.root,
                        prompts_dir=self.prompts_dir,
                    )
        self.assertFalse(key_mock.called)
        self.assertFalse(base_mock.called)
        self.assertEqual(calls[0]["provider"], "codex")
        self.assertEqual(calls[0]["model"], "default")
        self.assertEqual(calls[0]["codex_path"], "/custom/codex")
        self.assertEqual(calls[0]["project_root"], self.root)
        self.assertEqual(self.done_of(events)["text"], "好")

    def test_login_failure_returns_fast_friendly_error_event(self):
        self.set_env(FAKE_CODEX_LOGIN="fail")
        started = time.monotonic()
        events = self.run_chat(self.codex_payload("解释"))
        elapsed = time.monotonic() - started
        errors = self.errors_of(events)
        self.assertEqual(len(errors), 1)
        error = errors[0]
        self.assertEqual(error["code"], "auth")
        for token in (
            "未登录",
            "Lean 证明助手：登录 Codex（订阅）",
            "codex login",
            "Sign in with ChatGPT",
            "无需 API Key",
        ):
            self.assertIn(token, error["message"])
        self.assertIsNone(self.done_of(events))
        self.assertLess(elapsed, 3.0, "未登录错误必须快速返回（不等 ~20s 重试）")
        self.assertEqual(len(self.records("login")), 1)
        self.assertEqual(self.records("exec"), [])

    def test_turn_failed_returns_error_event(self):
        self.set_events(
            [
                {"type": "turn.started"},
                {"type": "turn.failed", "error": {"message": "quota exceeded"}},
            ]
        )
        events = self.run_chat(self.codex_payload("解释"))
        errors = self.errors_of(events)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "api")
        self.assertIn("quota exceeded", errors[0]["message"])
        self.assertIsNone(self.done_of(events))

    def test_selection_only_prompt_with_append_and_history_goes_to_stdin(self):
        self.set_events(EVENTS_SUCCESS)
        context = {
            "file_path": "/abs/Select.lean",
            "file_name": "Select.lean",
            "language_id": "lean4",
            "file_content": "",
            "selection": "SELECTED_MARKER : 1 = 2 := by\n  rfl",
            "selection_only": True,
            "selection_start_line": 12,
            "selection_end_line": 13,
            "full_file_content": FULL_FILE_MARKER + "\nimport Mathlib\n",
            "cursor_line": 12,
            "diagnostics": [],
        }
        payload = self.codex_payload(
            "解释这里的错误",
            context=context,
            history=[
                {"role": "user", "content": "HISTORY_USER_MARKER"},
                {"role": "assistant", "content": "HISTORY_ASSISTANT_MARKER"},
            ],
            options={
                "prompt_append": {
                    "general": "GENERAL_APPEND_MARKER",
                    "fill_mechanical": "FILL_APPEND_MARKER",
                    "explain_error": "EXPLAIN_APPEND_MARKER",
                },
                "use_context": False,
                "useContext": False,
            },
        )
        events = self.run_chat(payload)
        self.assertIsNotNone(self.done_of(events))
        self.assertEqual(len(self.records("exec")), 1)
        stdin = self.records("exec")[0]["stdin"]
        for token in (
            "SYSTEM_PROMPT_MARKER",
            "EXPLAIN_RULE_MARKER",
            "GENERAL_APPEND_MARKER",
            "EXPLAIN_APPEND_MARKER",
            "HISTORY_USER_MARKER",
            "HISTORY_ASSISTANT_MARKER",
            "SELECTED_MARKER",
            "解释这里的错误",
            "未选中内容未发送",
            "第 12–13 行",
            "文件 Select.lean",
            "【当前用户请求】",
            "【历史用户】",
            "【历史助手】",
            "不要修改",
            "直接回答",
        ):
            self.assertIn(token, stdin)
        for forbidden in ("FULL_FILE_SECRET_MARKER", "FILL_APPEND_MARKER", "【当前文件】"):
            self.assertNotIn(forbidden, stdin, "Codex stdin 不得包含 {0}".format(forbidden))
        # 历史在当前请求之前
        self.assertLess(
            stdin.index("HISTORY_USER_MARKER"), stdin.index("SELECTED_MARKER")
        )

    def test_fill_repair_round_uses_codex_full_file_for_checks_and_selection_for_prompt(self):
        """fill_mechanical 修复轮仍走 Codex：prompt 只见选区，校验/回填用整份文件。"""
        answer1 = (
            "已补全：\n\n"
            "```lean\n"
            "theorem first_sel : 1 = 1 := by\n"
            "  wrong_tactic\n"
            "```\n"
        )
        answer2 = (
            "修复：\n\n"
            "```lean\n"
            "theorem first_sel : 1 = 1 := by\n"
            "  norm_num\n"
            "```\n"
        )
        groups = [
            [
                {"type": "thread.started", "thread_id": "t1"},
                {"type": "turn.started"},
                {
                    "type": "item.completed",
                    "item": {"id": "a1", "type": "agent_message", "text": answer1},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            ],
            [
                {"type": "thread.started", "thread_id": "t2"},
                {"type": "turn.started"},
                {
                    "type": "item.completed",
                    "item": {"id": "a2", "type": "agent_message", "text": answer2},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 20, "output_tokens": 6},
                },
            ],
        ]
        self.set_env(
            FAKE_CODEX_EXEC_EVENTS_BY_CALL=groups, FAKE_CODEX_EXEC_EVENTS=[]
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
            "text": "补全选区里的机械步骤",
            "context": context,
            "options": {
                "provider": "codex",
                "codex_path": self.fake,
                "max_tokens": 4096,
            },
        }
        fake_env = {
            "kind": "mathlib",
            "path": "/fake/lean/env",
            "is_mathlib": True,
            "toolchain": "leanprover/test",
        }
        error_check = {
            "checked": True,
            "ok": False,
            "env": "/fake/lean/env",
            "toolchain": "leanprover/test",
            "errors": [
                {
                    "line": 4,
                    "column": 2,
                    "severity": "error",
                    "message": "unknown tactic",
                }
            ],
            "warnings": [],
            "duration_ms": 2,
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
            "duration_ms": 2,
        }
        check_calls = []

        def fake_check(code, **kwargs):
            check_calls.append(code)
            return error_check if len(check_calls) == 1 else ok_check

        with mock.patch.object(
            agent.lean_runner, "find_env", return_value=fake_env
        ):
            with mock.patch.object(
                agent.lean_runner, "check_code", side_effect=fake_check
            ):
                events = self.run_chat(payload)

        done = self.done_of(events)
        self.assertIsNotNone(done)
        execs = self.records("exec")
        self.assertEqual(len(execs), 2, "首轮 + 1 次修复轮应各调用一次 Codex CLI")
        self.assertEqual(len(self.records("login")), 2)
        for record in execs:
            self.assertNotIn("-m", record["args"])
            self.assertEqual(record["args"][-2:], [self.root, "-"])

        # 首轮 prompt：只有选区，没有未选中声明
        first_stdin = execs[0]["stdin"]
        self.assertIn("first_sel", first_stdin)
        self.assertIn("未选中内容未发送", first_stdin)
        self.assertNotIn("second_unselected", first_stdin)
        self.assertNotIn("【当前文件】", first_stdin)

        # 修复轮 prompt：带 Lean 报错与上一轮片段，但仍不含未选中声明
        second_stdin = execs[1]["stdin"]
        self.assertIn("unknown tactic", second_stdin)
        self.assertIn("wrong_tactic", second_stdin)
        self.assertIn("未选中内容未发送", second_stdin)
        self.assertNotIn("second_unselected", second_stdin)
        self.assertNotIn("【当前文件】", second_stdin)

        # Lean 校验用整份文件（spliced 后含未选中声明）
        self.assertEqual(len(check_calls), 2)
        self.assertIn("second_unselected", check_calls[0])
        self.assertIn("wrong_tactic", check_calls[0])
        self.assertIn("second_unselected", check_calls[1])
        self.assertIn("norm_num", check_calls[1])

        # 最终结果使用整份文件，并记录两次 usage 之和
        self.assertTrue(done["lean"]["final_ok"])
        self.assertEqual(
            done["lean"]["mechanical"]["filled"][0]["name"], "first_sel"
        )
        self.assertIn("second_unselected", done["text"])
        self.assertIn("norm_num", done["text"])
        self.assertEqual(done["usage"]["prompt_tokens"], 30)
        self.assertEqual(done["usage"]["completion_tokens"], 11)
        self.assertEqual(done["usage"]["total_tokens"], 41)

    def test_mid_stream_cancel_returns_done_cancelled(self):
        self.set_env(
            FAKE_CODEX_EXEC_EVENTS=[
                {"type": "thread.started", "thread_id": "t1"},
                {"type": "turn.started"},
                {
                    "type": "item.updated",
                    "item": {"id": "i1", "type": "agent_message", "text": "部分回答"},
                },
            ],
            FAKE_CODEX_SLEEP="30",
        )
        cancel_event = threading.Event()
        events = []

        def _emit(event):
            events.append(dict(event))

        def _run():
            agent.run_chat(
                self.codex_payload("解释"),
                _emit,
                cancel_event,
                project_root=self.root,
                prompts_dir=self.prompts_dir,
            )

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        deadline = time.time() + 10
        while time.time() < deadline and not any(
            event.get("event") == "delta" for event in events
        ):
            time.sleep(0.02)
        self.assertTrue(
            any(event.get("event") == "delta" for event in events),
            "未收到首个 delta：{0}".format(events),
        )
        started = time.monotonic()
        cancel_event.set()
        thread.join(timeout=8)
        elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive(), "取消后 run_chat 未及时返回")
        done = self.done_of(events)
        self.assertIsNotNone(done)
        self.assertTrue(done["cancelled"])
        self.assertIn("部分回答", done["text"])
        self.assertEqual(self.errors_of(events), [])
        self.assertLess(elapsed, 5.0)


# ---------------------------------------------------------------------------
# llm_client 的 codex 协议分派
# ---------------------------------------------------------------------------


class TestLlmClientCodex(CodexAgentBase):
    """llm_client.stream_chat / complete_chat / list_models 对 codex 的分派与异常映射。"""

    def test_stream_chat_codex_needs_no_api_key_and_maps_usage(self):
        self.set_events(EVENTS_SUCCESS)
        chunks = list(
            llm_client.stream_chat(
                "",
                "",
                "default",
                [{"role": "user", "content": "hi"}],
                provider="codex",
                codex_path=self.fake,
                project_root=self.root,
            )
        )
        self.assertEqual(
            [chunk["delta"] for chunk in chunks if "delta" in chunk],
            ["这是 Codex 的回答。"],
        )
        final = chunks[-1]
        self.assertEqual(final["finish_reason"], "stop")
        self.assertEqual(final["usage"]["prompt_tokens"], 12)
        self.assertEqual(final["usage"]["completion_tokens"], 5)

    def test_stream_chat_codex_login_error_maps_to_llm_error(self):
        self.set_env(FAKE_CODEX_LOGIN="fail")
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    "",
                    "",
                    "default",
                    [{"role": "user", "content": "hi"}],
                    provider="codex",
                    codex_path=self.fake,
                    project_root=self.root,
                )
            )
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("未登录", ctx.exception.message)
        self.assertIn("codex login", ctx.exception.message)

    def test_stream_chat_codex_cancel_maps_to_request_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        self.set_events(EVENTS_SUCCESS)
        with self.assertRaises(llm_client.RequestCancelled):
            list(
                llm_client.stream_chat(
                    "",
                    "",
                    "default",
                    [{"role": "user", "content": "hi"}],
                    provider="codex",
                    codex_path=self.fake,
                    project_root=self.root,
                    cancel_event=cancel,
                )
            )
        self.assertEqual(self.records(), [])

    def test_complete_chat_codex(self):
        self.set_events(EVENTS_SUCCESS)
        result = llm_client.complete_chat(
            "",
            "",
            "default",
            [{"role": "user", "content": "hi"}],
            provider="codex",
            codex_path=self.fake,
            project_root=self.root,
        )
        self.assertEqual(result["text"], "这是 Codex 的回答。")
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(result["usage"]["total_tokens"], 17)

    def test_list_models_codex_returns_fallback_without_network(self):
        result = llm_client.list_models("codex", "", "")
        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(
            result["models"], [{"id": "default", "name": "默认（Codex 自动选择）"}]
        )
        self.assertEqual(result["base_url"], "")
        self.assertEqual(result["warning"], "")
        # 不通过 API 拉取
        with self.assertRaises(llm_client.LLMError) as ctx:
            llm_client.list_models_api("", "", provider="codex")
        self.assertEqual(ctx.exception.code, "bad_request")
        self.assertIn("Codex", ctx.exception.message)


# ---------------------------------------------------------------------------
# server JSONL 协议（真实子进程 + 假 CLI）
# ---------------------------------------------------------------------------


class TestCodexServerJsonl(CodexAgentBase):
    """通过真实 `python/server.py` 子进程验证 codex 的 providers / models / chat。"""

    def _start_server(self, env_extra=None):
        server = test_server.ServerProcess(
            project_root=self.root,
            prompts_dir=self.prompts_dir,
            env_extra=env_extra or {},
        )
        self.addCleanup(server.close)
        return server

    def _read_chat_until_terminal(self, server, timeout=15.0):
        messages = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.5, deadline - time.monotonic())
            message = server.read_response(timeout=remaining)
            messages.append(message)
            if message.get("event") in ("done", "error") or message.get("type") == "error":
                break
        return messages

    def test_providers_include_codex(self):
        server = self._start_server()
        response = server.request({"id": "p-1", "type": "providers", "payload": {}})
        result = response["result"]
        self.assertEqual(result["default_provider"], "deepseek")
        self.assertEqual(
            [item["id"] for item in result["providers"]],
            ["deepseek", "openai", "anthropic", "gemini", "custom", "codex"],
        )
        codex = [item for item in result["providers"] if item["id"] == "codex"][0]
        self.assertEqual(codex["label"], "Codex（ChatGPT 订阅）")
        self.assertEqual(codex["protocol"], "codex")
        self.assertEqual(codex["default_base_url"], "")
        self.assertFalse(codex["requires_base_url"])
        self.assertFalse(codex["requires_key"])
        self.assertEqual(codex["models"], ["default"])

    def test_models_codex_returns_default_fallback(self):
        server = self._start_server(
            env_extra={"DEEPSEEK_API_KEY": "", "LEAN_COACH_API_KEY": ""}
        )
        response = server.request(
            {
                "id": "m-codex",
                "type": "models",
                "payload": {"provider": "codex", "api_key": "", "base_url": ""},
            }
        )
        result = response["result"]
        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(result["base_url"], "")
        self.assertEqual(
            [item["id"] for item in result["models"]], ["default"]
        )
        self.assertEqual(result["models"][0]["name"], "默认（Codex 自动选择）")

    def test_chat_codex_via_server_jsonl_with_fake_cli(self):
        self.set_events(EVENTS_SUCCESS)
        self.set_env(FAKE_CODEX_LOGIN="ok")
        server = self._start_server(
            env_extra={
                "OPENAI_API_KEY": "sk-openai-should-not-leak",
                "CODEX_API_KEY": "sk-codex-should-not-leak",
                "OPENAI_BASE_URL": "https://api.openai.com/v1",
                "CODEX_HOME": self.codex_home,
            }
        )
        server.send(
            {
                "id": "c-codex-1",
                "type": "chat",
                "payload": {
                    "mode": "explain_error",
                    "text": "请解释这个错误",
                    "options": {
                        "provider": "codex",
                        "codex_path": self.fake,
                    },
                },
            }
        )
        messages = self._read_chat_until_terminal(server)
        done = [m for m in messages if m.get("event") == "done"]
        self.assertEqual(len(done), 1, "没有收到 done：{0}".format(messages))
        done = done[0]
        self.assertEqual(done["text"], "这是 Codex 的回答。")
        self.assertEqual(done["provider"], "codex")
        self.assertEqual(done["model"], "default")
        self.assertEqual(done["usage"]["prompt_tokens"], 12)
        self.assertEqual(done["usage"]["completion_tokens"], 5)
        self.assertEqual(
            [m["text"] for m in messages if m.get("event") == "delta"],
            ["这是 Codex 的回答。"],
        )

        # 假 CLI 记录：login status + exec；子进程 env 不含 API Key 但保留 CODEX_HOME
        self.assertEqual(len(self.records("login")), 1)
        execs = self.records("exec")
        self.assertEqual(len(execs), 1)
        record = execs[0]
        self.assertNotIn("-m", record["args"])
        self.assertEqual(record["args"][-2:], [self.root, "-"])
        for blocked in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
            self.assertNotIn(blocked, record["env_keys"])
            self.assertIsNone(record["env"][blocked])
        self.assertIn("CODEX_HOME", record["env_keys"])
        self.assertEqual(record["env"]["CODEX_HOME"], self.codex_home)
        stdin = record["stdin"]
        self.assertIn("SYSTEM_PROMPT_MARKER", stdin)
        self.assertIn("EXPLAIN_RULE_MARKER", stdin)
        self.assertIn("请解释这个错误", stdin)
        self.assertIn("不要修改", stdin)

        # 服务端进程仍健康
        ping = server.request({"id": "p-after", "type": "ping", "payload": {}})
        self.assertTrue(ping["result"]["ok"])

    def test_chat_codex_login_failure_via_server_jsonl_is_fast(self):
        self.set_env(FAKE_CODEX_LOGIN="fail")
        server = self._start_server()
        started = time.monotonic()
        server.send(
            {
                "id": "c-codex-login",
                "type": "chat",
                "payload": {
                    "mode": "explain_error",
                    "text": "你好",
                    "options": {"provider": "codex", "codex_path": self.fake},
                },
            }
        )
        messages = self._read_chat_until_terminal(server, timeout=10.0)
        elapsed = time.monotonic() - started
        errors = [m for m in messages if m.get("event") == "error"]
        self.assertEqual(len(errors), 1, "期望一个 error 事件：{0}".format(messages))
        error = errors[0]
        self.assertEqual(error["code"], "auth")
        for token in (
            "未登录",
            "Lean 证明助手：登录 Codex（订阅）",
            "codex login",
            "Sign in with ChatGPT",
            "无需 API Key",
        ):
            self.assertIn(token, error["message"])
        self.assertFalse(any(m.get("event") == "done" for m in messages))
        self.assertLess(elapsed, 5.0, "未登录应快速失败（不等 ~20s 重试）")
        self.assertEqual(len(self.records("login")), 1)
        self.assertEqual(self.records("exec"), [])


# ---------------------------------------------------------------------------
# 真实本机 Codex CLI：未登录错误路径（已登录/未安装自动 skip）
# ---------------------------------------------------------------------------


class TestRealCodexNotLoggedIn(unittest.TestCase):
    """真实 Codex CLI 未登录时，经 server JSONL 应快速返回友好中文错误。

    本机未安装 Codex CLI → skip；已登录 → skip（避免测试真实调用订阅额度）。
    """

    def setUp(self):
        self.real_path, self.source = codex_client.resolve_codex_path()
        if not self.real_path:
            self.skipTest("本机未找到真实 Codex CLI，跳过真实未登录错误路径测试")
        try:
            completed = subprocess.run(
                [self.real_path, "login", "status"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.skipTest("无法检查真实 Codex 登录状态：{0}".format(exc))
        output = ((completed.stdout or "") + "\n" + (completed.stderr or "")).lower()
        if completed.returncode == 0 and "not logged in" not in output:
            self.skipTest(
                "本机 Codex CLI 已登录，跳过未登录错误路径测试"
                "（真实订阅对话由用户登录后人工验证）"
            )

    def test_real_unlogged_chat_fast_friendly_error(self):
        server = test_server.ServerProcess(project_root=str(PROJECT_ROOT))
        try:
            started = time.monotonic()
            server.send(
                {
                    "id": "real-codex-login",
                    "type": "chat",
                    "payload": {
                        "mode": "explain_error",
                        "text": "你好",
                        "options": {
                            "provider": "codex",
                            "codex_path": self.real_path,
                            "model": "default",
                        },
                    },
                }
            )
            messages = []
            deadline = started + 15.0
            while time.monotonic() < deadline:
                message = server.read_response(
                    timeout=max(0.5, deadline - time.monotonic())
                )
                messages.append(message)
                if message.get("event") in ("error", "done") or message.get("type") == "error":
                    break
            elapsed = time.monotonic() - started
        finally:
            server.close()

        errors = [m for m in messages if m.get("event") == "error"]
        self.assertEqual(
            len(errors), 1, "期望 error 事件（真实 Codex 未登录）：{0}".format(messages)
        )
        error = errors[0]
        self.assertEqual(error["code"], "auth")
        for token in (
            "未登录",
            "Lean 证明助手：登录 Codex（订阅）",
            "codex login",
            "Sign in with ChatGPT",
            "无需 API Key",
        ):
            self.assertIn(token, error["message"])
        self.assertFalse(any(m.get("event") == "done" for m in messages))
        self.assertLess(
            elapsed,
            8.0,
            "真实未登录应快速失败（不能等 exec 的 ~20s 重试），实际 {0:.2f}s".format(elapsed),
        )


if __name__ == "__main__":
    unittest.main()
