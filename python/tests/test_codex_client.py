#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""codex_client.py 单测（v0.6，PROTOCOL.md §18.2）。

覆盖：
- CLI 路径解析优先级（codex_path > CODEX_CLI_PATH > macOS 内置 > PATH）、缺 CLI 中文错误；
- `codex login status` 预检：未登录快速失败 + 中文登录提示、登录超时/取消、缺 CLI；
- `codex exec` 参数（固定 flags、default 不传 -m、自定义 model 传 -m、-C project_root、`-`）；
- stdin prompt：全部 system（含 promptAppend）+ 历史 + 当前 user + 角色标记 + 不要修改文件提醒；
- 子进程 env：移除 OPENAI_API_KEY / CODEX_API_KEY / OPENAI_BASE_URL，保留 CODEX_HOME；
- JSONL 解析：单条 item.completed、item.updated 累计转增量、phase（仅 final_answer）、
  无 phase 全计入、message content[]、turn.completed/usage、turn.failed/error、
  无文本错误、非零退出 + stderr 截断、杂散 stdout；
- 取消 / 超时终止子进程；complete_chat。

全部用 python/tests/fake_codex_cli.py（复制到临时目录并 chmod +x）模拟，不调用真实 Codex。
真实 Codex 未登录路径见 test_codex_agent.py（自动跳过已登录环境）。
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_DIR = os.path.dirname(_HERE)
sys.path.insert(0, _PYTHON_DIR)

import codex_client  # noqa: E402

FAKE_SOURCE = os.path.join(_HERE, "fake_codex_cli.py")

EVENTS_SUCCESS = [
    {"type": "thread.started", "thread_id": "thread-1"},
    {"type": "turn.started"},
    {
        "type": "item.completed",
        "item": {"id": "item-1", "type": "agent_message", "text": "这是 Codex 的回答。"},
    },
    {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 12,
            "cached_input_tokens": 3,
            "output_tokens": 5,
            "reasoning_output_tokens": 2,
        },
    },
]


def install_fake_codex(directory, name="codex"):
    """把 fake_codex_cli.py 安装到临时目录（可执行；shebang 指向当前解释器）。"""
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, name)
    with open(FAKE_SOURCE, "r", encoding="utf-8") as fp:
        source = fp.read()
    lines = source.split("\n")
    if lines and lines[0].startswith("#!"):
        # 用绝对解释器路径，避免测试把子进程 PATH 设为空时 #!/usr/bin/env python3 失败
        lines[0] = (
            "#!/usr/bin/env python3"
            if " " in sys.executable
            else "#!" + sys.executable
        )
    with open(target, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines))
    os.chmod(target, 0o755)
    return target


def write_script(directory, name, body):
    """写一个临时可执行 Python 脚本（测试特殊 CLI 行为用）。"""
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, name)
    shebang = (
        "#!/usr/bin/env python3"
        if " " in sys.executable
        else "#!" + sys.executable
    )
    with open(target, "w", encoding="utf-8") as fp:
        fp.write(shebang + "\n" + body)
    os.chmod(target, 0o755)
    return target


def read_records(path):
    """读取假 CLI 记录的调用（JSONL）。"""
    if not os.path.exists(path):
        return []
    records = []
    with open(path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


# ---------------------------------------------------------------------------
# 路径解析
# ---------------------------------------------------------------------------


class TestResolveCodexPath(unittest.TestCase):
    """协议 §18.2：codex_path → CODEX_CLI_PATH → macOS 内置 → PATH。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codex_path_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_resolve_priority_and_fallbacks(self):
        explicit = install_fake_codex(os.path.join(self.tmp, "a"))
        env_path = install_fake_codex(os.path.join(self.tmp, "b"))
        mac_path = install_fake_codex(os.path.join(self.tmp, "c"))
        path_dir = os.path.join(self.tmp, "d")
        path_bin = install_fake_codex(path_dir)

        # 1) 请求 codex_path 最优先
        self.assertEqual(
            codex_client.resolve_codex_path(
                explicit, env={"PATH": "", "CODEX_CLI_PATH": env_path}
            ),
            (explicit, "codex_path"),
        )
        # 2) 环境变量 CODEX_CLI_PATH 次之
        self.assertEqual(
            codex_client.resolve_codex_path(
                "", env={"PATH": "", "CODEX_CLI_PATH": env_path}
            ),
            (env_path, "CODEX_CLI_PATH"),
        )
        # 3) 高优先级路径无效时回退 macOS 内置路径
        with mock.patch.object(codex_client, "MACOS_BUNDLED_CODEX_PATH", mac_path):
            self.assertEqual(
                codex_client.resolve_codex_path(
                    "/no/such/codex",
                    env={"PATH": "", "CODEX_CLI_PATH": "/no/such/env-codex"},
                ),
                (mac_path, "macOS 内置路径"),
            )
        # 4) macOS 内置路径不存在时回退 PATH 中的 codex
        with mock.patch.object(
            codex_client, "MACOS_BUNDLED_CODEX_PATH", "/no/such/mac-codex"
        ):
            self.assertEqual(
                codex_client.resolve_codex_path(
                    "", env={"PATH": path_dir, "CODEX_CLI_PATH": ""}
                ),
                (path_bin, "PATH"),
            )
        # 5) 全都没有 → ("", "")
        with mock.patch.object(
            codex_client, "MACOS_BUNDLED_CODEX_PATH", "/no/such/mac-codex"
        ):
            self.assertEqual(
                codex_client.resolve_codex_path("", env={"PATH": ""}), ("", "")
            )

    def test_explicit_command_name_looked_up_in_path(self):
        path_dir = os.path.join(self.tmp, "bin")
        path_bin = install_fake_codex(path_dir)
        resolved, source = codex_client.resolve_codex_path(
            "codex", env={"PATH": path_dir}
        )
        self.assertEqual((resolved, source), (path_bin, "codex_path"))

    def test_sanitize_env_case_insensitive_and_keeps_others(self):
        source = {
            "OPENAI_API_KEY": "sk-a",
            "openai_api_key": "sk-b",
            "CODEX_API_KEY": "sk-c",
            "OPENAI_BASE_URL": "https://api.openai.com/v1",
            "CODEX_HOME": "/tmp/codex-home",
            "PATH": "/usr/bin",
            "OTHER": "keep",
        }
        cleaned = codex_client.sanitize_env(source)
        self.assertEqual(
            cleaned,
            {"CODEX_HOME": "/tmp/codex-home", "PATH": "/usr/bin", "OTHER": "keep"},
        )
        # 不修改调用方传入的字典
        self.assertIn("OPENAI_API_KEY", source)


# ---------------------------------------------------------------------------
# prompt / 参数纯函数
# ---------------------------------------------------------------------------


class TestBuildPromptAndArgs(unittest.TestCase):
    """build_codex_prompt / build_exec_args / usage 映射（纯函数）。"""

    def test_prompt_structure_and_role_markers(self):
        prompt = codex_client.build_codex_prompt(
            [
                {"role": "system", "content": "SYS_GENERAL_MARKER"},
                {"role": "system", "content": "SYS_MODE_MARKER\nAPPEND_MARKER"},
                {"role": "user", "content": "HISTORY_USER_MARKER"},
                {"role": "assistant", "content": "HISTORY_ASSISTANT_MARKER"},
                {"role": "user", "content": "CURRENT_USER_MARKER"},
            ]
        )
        for token in (
            "SYS_GENERAL_MARKER",
            "SYS_MODE_MARKER",
            "APPEND_MARKER",
            "HISTORY_USER_MARKER",
            "HISTORY_ASSISTANT_MARKER",
            "CURRENT_USER_MARKER",
        ):
            self.assertIn(token, prompt)
        self.assertIn("【系统指令 1】", prompt)
        self.assertIn("【系统指令 2】", prompt)
        self.assertIn("【对话历史】", prompt)
        self.assertIn("【历史用户】", prompt)
        self.assertIn("【历史助手】", prompt)
        self.assertIn("【当前用户请求】", prompt)
        self.assertIn("不要修改", prompt)
        self.assertIn("直接回答", prompt)
        # 顺序：system → 历史 → 当前请求
        self.assertLess(prompt.index("SYS_GENERAL_MARKER"), prompt.index("SYS_MODE_MARKER"))
        self.assertLess(prompt.index("SYS_MODE_MARKER"), prompt.index("HISTORY_USER_MARKER"))
        self.assertLess(
            prompt.index("HISTORY_USER_MARKER"), prompt.index("HISTORY_ASSISTANT_MARKER")
        )
        self.assertLess(
            prompt.index("HISTORY_ASSISTANT_MARKER"), prompt.index("CURRENT_USER_MARKER")
        )

    def test_prompt_without_history_and_content_array(self):
        prompt = codex_client.build_codex_prompt(
            [
                {"role": "system", "content": "只有系统提示"},
                {"role": "user", "content": [{"type": "text", "text": "数组形式输入"}]},
            ]
        )
        self.assertIn("【系统指令】", prompt)
        self.assertNotIn("【对话历史】", prompt)
        self.assertIn("数组形式输入", prompt)
        self.assertIn("只有系统提示", prompt)

    def test_prompt_empty_messages_does_not_crash(self):
        prompt = codex_client.build_codex_prompt([])
        self.assertIn("【当前用户请求】", prompt)
        self.assertIn("不要修改", prompt)

    def test_exec_args_default_model_omits_minus_m(self):
        args = codex_client.build_exec_args(
            "/opt/codex", model="", project_root="/proj"
        )
        self.assertEqual(
            args,
            [
                "/opt/codex",
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--ephemeral",
                "--color",
                "never",
                "--sandbox",
                "read-only",
                "--ignore-user-config",
                "-C",
                "/proj",
                "-",
            ],
        )
        for model in ("default", "DEFAULT", "  default  "):
            got = codex_client.build_exec_args(
                "/opt/codex", model=model, project_root="/proj"
            )
            self.assertNotIn("-m", got, "model={0!r} 不应传 -m".format(model))

    def test_exec_args_custom_model_passes_minus_m(self):
        args = codex_client.build_exec_args(
            "/opt/codex", model="gpt-5.3-codex", project_root="/proj"
        )
        self.assertEqual(
            args[-5:], ["-C", "/proj", "-m", "gpt-5.3-codex", "-"]
        )
        self.assertIn("--ignore-user-config", args)

    def test_map_codex_usage(self):
        self.assertEqual(
            codex_client.map_codex_usage(
                {
                    "input_tokens": 7,
                    "cached_input_tokens": 2,
                    "output_tokens": 3,
                    "reasoning_output_tokens": 1,
                }
            ),
            {
                "prompt_tokens": 7,
                "completion_tokens": 3,
                "total_tokens": 10,
                "reasoning_tokens": 1,
            },
        )
        # 显式 total_tokens 优先；cached 不重复计入
        self.assertEqual(
            codex_client.map_codex_usage(
                {"input_tokens": 7, "output_tokens": 3, "total_tokens": 20}
            ),
            {
                "prompt_tokens": 7,
                "completion_tokens": 3,
                "total_tokens": 20,
                "reasoning_tokens": 0,
            },
        )
        self.assertEqual(codex_client.map_codex_usage(None), {})
        self.assertEqual(
            codex_client.map_codex_usage({"input_tokens": "9", "output_tokens": None}),
            {
                "prompt_tokens": 9,
                "completion_tokens": 0,
                "total_tokens": 9,
                "reasoning_tokens": 0,
            },
        )


# ---------------------------------------------------------------------------
# JSONL 解析纯逻辑（CodexEventParser）
# ---------------------------------------------------------------------------


class TestCodexEventParser(unittest.TestCase):
    """协议 §18.2 的 JSONL 事件解析规则。"""

    def feed_all(self, events):
        parser = codex_client.CodexEventParser()
        deltas = []
        for event in events:
            deltas.extend(parser.feed(event))
        return parser, deltas

    def test_thread_and_turn_started_ignored(self):
        parser, deltas = self.feed_all(
            [
                {"type": "thread.started", "thread_id": "t1"},
                {"type": "turn.started"},
            ]
        )
        self.assertEqual(deltas, [])
        self.assertEqual(parser.text, "")
        self.assertFalse(parser.saw_completed)

    def test_incremental_updates_become_deltas(self):
        events = [
            {
                "type": "item.updated",
                "item": {"id": "i1", "type": "agent_message", "text": "Hello"},
            },
            {
                "type": "item.updated",
                "item": {"id": "i1", "type": "agent_message", "text": "Hello, world"},
            },
            {
                "type": "item.completed",
                "item": {"id": "i1", "type": "agent_message", "text": "Hello, world!"},
            },
        ]
        parser, deltas = self.feed_all(events)
        self.assertEqual(deltas, ["Hello", ", world", "!"])
        self.assertEqual(parser.text, "Hello, world!")

    def test_duplicate_completed_and_shorter_update_emit_nothing(self):
        events = [
            {
                "type": "item.updated",
                "item": {"id": "i1", "type": "agent_message", "text": "abc"},
            },
            # 回退到更短文本：已发出的 "abc" 无法撤回，不重复发送
            {
                "type": "item.updated",
                "item": {"id": "i1", "type": "agent_message", "text": "ab"},
            },
            {
                "type": "item.completed",
                "item": {"id": "i1", "type": "agent_message", "text": "abc"},
            },
            # 重复 completed：不再产生 delta
            {
                "type": "item.completed",
                "item": {"id": "i1", "type": "agent_message", "text": "abc"},
            },
            {
                "type": "item.updated",
                "item": {"id": "i1", "type": "agent_message", "text": "abcd"},
            },
        ]
        parser, deltas = self.feed_all(events)
        self.assertEqual(deltas, ["abc", "d"])
        self.assertEqual(parser.text, "abcd")

    def test_phase_only_final_answer_counted(self):
        events = [
            {
                "type": "item.updated",
                "item": {
                    "id": "c1",
                    "type": "agent_message",
                    "phase": "commentary",
                    "text": "我先想一想",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "c1",
                    "type": "agent_message",
                    "phase": "commentary",
                    "text": "我先想完了",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "p1",
                    "type": "agent_message",
                    "phase": "partial_answer",
                    "text": "部分答案",
                },
            },
            {
                "type": "item.updated",
                "item": {
                    "id": "f1",
                    "type": "agent_message",
                    "phase": "final_answer",
                    "text": "最终",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "f1",
                    "type": "agent_message",
                    "phase": "final_answer",
                    "text": "最终答案",
                },
            },
        ]
        parser, deltas = self.feed_all(events)
        self.assertEqual(deltas, ["最终", "答案"])
        self.assertEqual(parser.text, "最终答案")
        self.assertNotIn("先想", parser.text)
        self.assertNotIn("部分答案", parser.text)

    def test_no_phase_counts_all_items(self):
        events = [
            {
                "type": "item.completed",
                "item": {"id": "a1", "type": "agent_message", "text": "甲"},
            },
            {
                "type": "item.completed",
                "item": {"id": "a2", "type": "agent_message", "text": "乙"},
            },
            {
                "type": "item.updated",
                "item": {"id": "a3", "type": "agent_message", "text": "丙"},
            },
            {
                "type": "item.completed",
                "item": {"id": "a3", "type": "agent_message", "text": "丙丁"},
            },
        ]
        parser, deltas = self.feed_all(events)
        self.assertEqual(deltas, ["甲", "乙", "丙", "丁"])
        self.assertEqual(parser.text, "甲乙丙丁")

    def test_message_content_array_compat(self):
        events = [
            {
                "type": "item.completed",
                "item": {
                    "id": "m1",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "来自 "},
                        {"type": "output_text", "text": "content 数组"},
                    ],
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "m2",
                    "type": "message",
                    "content": [{"type": "text", "text": "无 role 也接受"}],
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "m3",
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "用户消息不应计入"}],
                },
            },
        ]
        parser, deltas = self.feed_all(events)
        self.assertEqual("".join(deltas), "来自 content 数组无 role 也接受")
        self.assertNotIn("用户消息", parser.text)

    def test_turn_completed_sets_flag_and_usage(self):
        parser, deltas = self.feed_all(
            [
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 4, "output_tokens": 6},
                }
            ]
        )
        self.assertEqual(deltas, [])
        self.assertTrue(parser.saw_completed)
        self.assertEqual(
            parser.usage,
            {
                "prompt_tokens": 4,
                "completion_tokens": 6,
                "total_tokens": 10,
                "reasoning_tokens": 0,
            },
        )

    def test_turn_failed_generic_and_auth(self):
        parser = codex_client.CodexEventParser()
        with self.assertRaises(codex_client.CodexError) as ctx:
            parser.feed(
                {
                    "type": "turn.failed",
                    "error": {"message": "internal server error", "codex_error_info": None},
                }
            )
        self.assertEqual(ctx.exception.code, "api")
        self.assertIn("Codex 执行失败", ctx.exception.message)
        self.assertIn("internal server error", ctx.exception.message)
        self.assertNotIn("登录", ctx.exception.message)

        with self.assertRaises(codex_client.CodexError) as ctx:
            parser.feed(
                {
                    "type": "turn.failed",
                    "error": {"message": "Not logged in. Please run codex login."},
                }
            )
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("Lean 证明助手：登录 Codex（订阅）", ctx.exception.message)
        self.assertIn("Sign in with ChatGPT", ctx.exception.message)
        self.assertIn("无需 API Key", ctx.exception.message)

    def test_error_event_variants(self):
        parser = codex_client.CodexEventParser()
        with self.assertRaises(codex_client.CodexError) as ctx:
            parser.feed({"type": "error", "message": "stream disconnected"})
        self.assertEqual(ctx.exception.code, "api")
        self.assertIn("Codex 返回错误", ctx.exception.message)
        self.assertIn("stream disconnected", ctx.exception.message)

        with self.assertRaises(codex_client.CodexError) as ctx:
            parser.feed({"type": "error", "error": {"message": "401 Unauthorized"}})
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("codex login", ctx.exception.message)

    def test_unknown_events_and_non_dict_ignored(self):
        parser = codex_client.CodexEventParser()
        self.assertEqual(parser.feed({"type": "future.event", "x": 1}), [])
        self.assertEqual(
            parser.feed(
                {
                    "type": "item.completed",
                    "item": {"id": "r1", "type": "reasoning", "text": "思考过程"},
                }
            ),
            [],
        )
        self.assertEqual(parser.feed("not-a-dict"), [])
        self.assertEqual(parser.feed({"type": "item.completed", "item": None}), [])
        self.assertEqual(parser.text, "")


# ---------------------------------------------------------------------------
# 假 CLI 端到端（路径 / 登录预检 / exec / env / 取消 / 超时）
# ---------------------------------------------------------------------------


class CodexFakeBase(unittest.TestCase):
    """准备临时假 Codex CLI 与隔离 env。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codex_client_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = install_fake_codex(os.path.join(self.tmp, "bin"))
        self.record_path = os.path.join(self.tmp, "records.jsonl")
        self.project_root = os.path.join(self.tmp, "project")
        os.makedirs(self.project_root, exist_ok=True)
        self.base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.tmp,
            "FAKE_CODEX_RECORD": self.record_path,
            "FAKE_CODEX_LOGIN": "ok",
            "CODEX_HOME": os.path.join(self.tmp, "codex_home"),
        }

    def env(self, **overrides):
        env = dict(self.base_env)
        env.update(overrides)
        return env

    def set_events(self, events, **overrides):
        env = self.env(**overrides)
        env["FAKE_CODEX_EXEC_EVENTS"] = json.dumps(events, ensure_ascii=False)
        return env

    def records(self, kind=None):
        records = read_records(self.record_path)
        if kind == "exec":
            return [item for item in records if item["args"][:1] == ["exec"]]
        if kind == "login":
            return [item for item in records if item["args"][:2] == ["login", "status"]]
        return records

    def stream(self, events=None, messages=None, model="", timeout_s=None,
               cancel_event=None, extra_env=None):
        env = self.env(**(extra_env or {}))
        if events is not None:
            env["FAKE_CODEX_EXEC_EVENTS"] = json.dumps(events, ensure_ascii=False)
        chunks = []
        for chunk in codex_client.stream_chat(
            messages=messages
            if messages is not None
            else [{"role": "user", "content": "你好"}],
            model=model,
            codex_path=self.fake,
            project_root=self.project_root,
            env=env,
            cancel_event=cancel_event,
            timeout_s=timeout_s,
        ):
            chunks.append(chunk)
        return chunks

    @staticmethod
    def deltas(chunks):
        return [chunk["delta"] for chunk in chunks if "delta" in chunk]

    @staticmethod
    def final(chunks):
        return chunks[-1]


class TestLoginStatus(CodexFakeBase):
    """协议 §18.2：调用前先 `codex login status`，未登录快速失败。"""

    def test_login_ok_returns_output(self):
        output = codex_client.check_login_status(self.fake, env=self.env())
        self.assertIn("Logged in", output)
        self.assertEqual(len(self.records("login")), 1)
        self.assertEqual(self.records("exec"), [])

    def test_login_failure_fails_fast_with_chinese_hint(self):
        env = self.set_events(EVENTS_SUCCESS, FAKE_CODEX_LOGIN="fail")
        started = time.monotonic()
        with self.assertRaises(codex_client.CodexError) as ctx:
            list(
                codex_client.stream_chat(
                    messages=[{"role": "user", "content": "hi"}],
                    codex_path=self.fake,
                    project_root=self.project_root,
                    env=env,
                )
            )
        elapsed = time.monotonic() - started
        error = ctx.exception
        self.assertEqual(error.code, "auth")
        for token in (
            "未登录",
            "Lean 证明助手：登录 Codex（订阅）",
            "codex login",
            "Sign in with ChatGPT",
            "无需 API Key",
        ):
            self.assertIn(token, error.message)
        self.assertLess(elapsed, 3.0, "未登录必须快速失败，不能等 exec 的 ~20s 重试")
        # 只执行了 login status，没有进入 exec
        self.assertEqual(len(self.records("login")), 1)
        self.assertEqual(self.records("exec"), [])

    def test_login_failure_even_when_exit_code_zero_but_says_not_logged_in(self):
        """退出码 0 但输出含 Not logged in → 仍视为未登录（协议：非零 / 含 not logged in）。"""
        script = write_script(
            os.path.join(self.tmp, "zero-exit"),
            "codex",
            "import sys\nsys.stdout.write('Not logged in\\n')\nsys.exit(0)\n",
        )
        with self.assertRaises(codex_client.CodexError) as ctx:
            codex_client.check_login_status(script, env=self.env(), timeout_s=3)
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("未登录", ctx.exception.message)

    def test_login_status_timeout_terminates_child(self):
        env = self.env(FAKE_CODEX_LOGIN="slow:10")
        started = time.monotonic()
        with self.assertRaises(codex_client.CodexError) as ctx:
            codex_client.check_login_status(self.fake, env=env, timeout_s=0.3)
        elapsed = time.monotonic() - started
        self.assertEqual(ctx.exception.code, "network")
        self.assertIn("登录状态", ctx.exception.message)
        self.assertIn("超时", ctx.exception.message)
        self.assertLess(elapsed, 3.0)

    def test_login_status_cancel(self):
        env = self.env(FAKE_CODEX_LOGIN="slow:10")
        cancel = threading.Event()
        timer = threading.Timer(0.1, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with self.assertRaises(codex_client.CodexCancelled):
            codex_client.check_login_status(
                self.fake, env=env, cancel_event=cancel, timeout_s=5
            )
        self.assertLess(time.monotonic() - started, 3.0)


class TestExecStream(CodexFakeBase):
    """codex exec --json 的完整解析与错误处理。"""

    def test_success_single_completed_message(self):
        chunks = self.stream(events=EVENTS_SUCCESS)
        self.assertEqual(self.deltas(chunks), ["这是 Codex 的回答。"])
        final = self.final(chunks)
        self.assertEqual(final["finish_reason"], "stop")
        self.assertEqual(
            final["usage"],
            {
                "prompt_tokens": 12,
                "completion_tokens": 5,
                "total_tokens": 17,
                "reasoning_tokens": 2,
            },
        )
        self.assertEqual(len(self.records("login")), 1)
        self.assertEqual(len(self.records("exec")), 1)

    def test_incremental_updates_stream_as_deltas(self):
        events = [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            {
                "type": "item.updated",
                "item": {"id": "i1", "type": "agent_message", "text": "Hello"},
            },
            {
                "type": "item.updated",
                "item": {"id": "i1", "type": "agent_message", "text": "Hello, world"},
            },
            {
                "type": "item.completed",
                "item": {"id": "i1", "type": "agent_message", "text": "Hello, world!"},
            },
            {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 4}},
        ]
        chunks = self.stream(events=events)
        self.assertEqual(self.deltas(chunks), ["Hello", ", world", "!"])
        self.assertEqual(self.final(chunks)["finish_reason"], "stop")

    def test_phase_filters_commentary_and_partial_answer(self):
        events = [
            {"type": "turn.started"},
            {
                "type": "item.updated",
                "item": {
                    "id": "c1",
                    "type": "agent_message",
                    "phase": "commentary",
                    "text": "思考中，不应展示",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "c1",
                    "type": "agent_message",
                    "phase": "commentary",
                    "text": "思考结束",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "p1",
                    "type": "agent_message",
                    "phase": "partial_answer",
                    "text": "部分答案",
                },
            },
            {
                "type": "item.updated",
                "item": {
                    "id": "f1",
                    "type": "agent_message",
                    "phase": "final_answer",
                    "text": "最终",
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "id": "f1",
                    "type": "agent_message",
                    "phase": "final_answer",
                    "text": "最终答案",
                },
            },
            {"type": "turn.completed", "usage": {}},
        ]
        chunks = self.stream(events=events)
        self.assertEqual(self.deltas(chunks), ["最终", "答案"])
        self.assertNotIn("思考", "".join(self.deltas(chunks)))
        self.assertNotIn("部分答案", "".join(self.deltas(chunks)))

    def test_message_content_array_compat(self):
        events = [
            {
                "type": "item.completed",
                "item": {
                    "id": "m1",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "兼容 "},
                        {"type": "output_text", "text": "content 数组"},
                    ],
                },
            },
            {"type": "turn.completed", "usage": {}},
        ]
        chunks = self.stream(events=events)
        self.assertEqual(self.deltas(chunks), ["兼容 content 数组"])

    def test_no_text_returns_chinese_error(self):
        events = [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 0}},
        ]
        with self.assertRaises(codex_client.CodexError) as ctx:
            self.stream(events=events)
        self.assertEqual(ctx.exception.code, "api")
        self.assertIn("没有返回任何正文内容", ctx.exception.message)

    def test_commentary_only_counts_as_no_text(self):
        events = [
            {
                "type": "item.completed",
                "item": {
                    "id": "c1",
                    "type": "agent_message",
                    "phase": "commentary",
                    "text": "只有思考过程",
                },
            },
            {"type": "turn.completed", "usage": {}},
        ]
        with self.assertRaises(codex_client.CodexError) as ctx:
            self.stream(events=events)
        self.assertIn("没有返回任何正文内容", ctx.exception.message)

    def test_turn_failed_generic(self):
        events = [
            {"type": "turn.started"},
            {
                "type": "turn.failed",
                "error": {"message": "internal server error", "codex_error_info": None},
            },
        ]
        with self.assertRaises(codex_client.CodexError) as ctx:
            self.stream(events=events)
        error = ctx.exception
        self.assertEqual(error.code, "api")
        self.assertIn("Codex 执行失败", error.message)
        self.assertIn("internal server error", error.message)

    def test_turn_failed_auth_related_includes_login_hint(self):
        events = [
            {
                "type": "turn.failed",
                "error": {"message": "Not logged in. Please run `codex login`."},
            }
        ]
        with self.assertRaises(codex_client.CodexError) as ctx:
            self.stream(events=events)
        error = ctx.exception
        self.assertEqual(error.code, "auth")
        self.assertIn("登录", error.message)
        self.assertIn("Lean 证明助手：登录 Codex（订阅）", error.message)
        self.assertIn("codex login", error.message)

    def test_error_event(self):
        events = [{"type": "error", "message": "stream disconnected before completion"}]
        with self.assertRaises(codex_client.CodexError) as ctx:
            self.stream(events=events)
        error = ctx.exception
        self.assertEqual(error.code, "api")
        self.assertIn("Codex 返回错误", error.message)
        self.assertIn("stream disconnected", error.message)

    def test_nonzero_exit_reports_truncated_stderr(self):
        env = self.set_events(
            [], FAKE_CODEX_STDERR="E" * 5000 + "\n", FAKE_CODEX_EXIT="2"
        )
        with self.assertRaises(codex_client.CodexError) as ctx:
            list(
                codex_client.stream_chat(
                    messages=[{"role": "user", "content": "hi"}],
                    codex_path=self.fake,
                    project_root=self.project_root,
                    env=env,
                )
            )
        error = ctx.exception
        self.assertEqual(error.code, "api")
        self.assertIn("退出码 2", error.message)
        self.assertIn("…（已截断）", error.message)
        self.assertLess(len(error.message), 1500, "stderr 必须截断，不能整段回传")
        self.assertNotIn("E" * 900, error.message)

    def test_nonzero_exit_auth_stderr_adds_login_hint(self):
        env = self.set_events(
            [], FAKE_CODEX_STDERR="Error: not logged in\n", FAKE_CODEX_EXIT="1"
        )
        with self.assertRaises(codex_client.CodexError) as ctx:
            list(
                codex_client.stream_chat(
                    messages=[{"role": "user", "content": "hi"}],
                    codex_path=self.fake,
                    project_root=self.project_root,
                    env=env,
                )
            )
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("登录", ctx.exception.message)
        self.assertIn("codex login", ctx.exception.message)

    def test_nonzero_exit_without_stderr_uses_raw_stdout(self):
        env = self.set_events(
            [],
            FAKE_CODEX_RAW_STDOUT=json.dumps(["fatal: disk full"]),
            FAKE_CODEX_STDERR="",
            FAKE_CODEX_EXIT="3",
        )
        with self.assertRaises(codex_client.CodexError) as ctx:
            list(
                codex_client.stream_chat(
                    messages=[{"role": "user", "content": "hi"}],
                    codex_path=self.fake,
                    project_root=self.project_root,
                    env=env,
                )
            )
        self.assertIn("退出码 3", ctx.exception.message)
        self.assertIn("fatal: disk full", ctx.exception.message)

    def test_stdout_noise_and_unknown_events_ignored(self):
        events = [
            {"type": "future.event", "payload": {}},
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {"id": "i1", "type": "agent_message", "text": "回答正常"},
            },
            {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
        ]
        env = self.set_events(
            events, FAKE_CODEX_RAW_STDOUT=json.dumps(["[codex] starting", "{not-json"])
        )
        chunks = list(
            codex_client.stream_chat(
                messages=[{"role": "user", "content": "hi"}],
                codex_path=self.fake,
                project_root=self.project_root,
                env=env,
            )
        )
        self.assertEqual(self.deltas(chunks), ["回答正常"])

    def test_complete_chat_collects_text_and_usage(self):
        env = self.set_events(EVENTS_SUCCESS)
        result = codex_client.complete_chat(
            messages=[{"role": "user", "content": "hi"}],
            model="default",
            codex_path=self.fake,
            project_root=self.project_root,
            env=env,
        )
        self.assertEqual(result["text"], "这是 Codex 的回答。")
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(result["usage"]["prompt_tokens"], 12)
        self.assertEqual(result["usage"]["completion_tokens"], 5)


class TestExecArgsAndEnv(CodexFakeBase):
    """exec 参数、-m 规则、-C/cwd、env 清理、stdin prompt。"""

    def test_exec_argv_default_model_omits_minus_m(self):
        chunks = self.stream(events=EVENTS_SUCCESS, model="")
        self.assertEqual(self.deltas(chunks), ["这是 Codex 的回答。"])
        record = self.records("exec")[0]
        self.assertEqual(
            record["args"],
            [
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--ephemeral",
                "--color",
                "never",
                "--sandbox",
                "read-only",
                "--ignore-user-config",
                "-C",
                self.project_root,
                "-",
            ],
        )
        self.assertNotIn("-m", record["args"])

    def test_exec_argv_default_literal_omits_minus_m(self):
        self.stream(events=EVENTS_SUCCESS, model="default")
        record = self.records("exec")[0]
        self.assertNotIn("-m", record["args"])
        self.assertEqual(record["args"][-2:], [self.project_root, "-"])

    def test_exec_argv_custom_model_passes_minus_m(self):
        self.stream(events=EVENTS_SUCCESS, model="gpt-5.3-codex")
        record = self.records("exec")[0]
        self.assertEqual(
            record["args"][-5:],
            ["-C", self.project_root, "-m", "gpt-5.3-codex", "-"],
        )

    def test_project_root_used_for_dash_c_and_cwd(self):
        self.stream(events=EVENTS_SUCCESS)
        record = self.records("exec")[0]
        index = record["args"].index("-C")
        self.assertEqual(record["args"][index + 1], self.project_root)
        # macOS 的 /var 是 /private/var 的符号链接：比较真实路径
        self.assertEqual(
            os.path.realpath(record["cwd"]), os.path.realpath(self.project_root)
        )
        self.assertEqual(record["args"][-1], "-", "必须用 `-` 让 prompt 从 stdin 读取")

    def test_child_env_removes_api_keys_and_keeps_codex_home(self):
        codex_home = os.path.join(self.tmp, "codex_home")
        env = self.set_events(
            EVENTS_SUCCESS,
            OPENAI_API_KEY="sk-openai-should-not-leak",
            CODEX_API_KEY="sk-codex-should-not-leak",
            OPENAI_BASE_URL="https://api.openai.com/v1",
            CODEX_HOME=codex_home,
        )
        list(
            codex_client.stream_chat(
                messages=[{"role": "user", "content": "hi"}],
                codex_path=self.fake,
                project_root=self.project_root,
                env=env,
            )
        )
        records = self.records()
        self.assertEqual(len(records), 2, "应有 login status 与 exec 两次调用")
        for record in records:
            keys = record["env_keys"]
            for blocked in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
                self.assertNotIn(blocked, keys, "{0} 不应传给子进程".format(blocked))
                self.assertIsNone(record["env"][blocked])
            self.assertIn("CODEX_HOME", keys)
            self.assertEqual(record["env"]["CODEX_HOME"], codex_home)

    def test_stdin_prompt_has_system_history_user_and_append(self):
        messages = [
            {"role": "system", "content": "SYSTEM_GENERAL_MARKER 通用提示词"},
            {
                "role": "system",
                "content": "SYSTEM_MODE_MARKER 模式提示词\n## 用户附加要求\nPROMPT_APPEND_MARKER",
            },
            {"role": "user", "content": "HISTORY_USER_MARKER"},
            {"role": "assistant", "content": "HISTORY_ASSISTANT_MARKER"},
            {
                "role": "user",
                "content": "CURRENT_USER_MARKER\n【选中的代码】SELECTION_MARKER",
            },
        ]
        chunks = self.stream(events=EVENTS_SUCCESS, messages=messages)
        self.assertEqual(self.deltas(chunks), ["这是 Codex 的回答。"])
        stdin = self.records("exec")[0]["stdin"]
        for token in (
            "SYSTEM_GENERAL_MARKER",
            "SYSTEM_MODE_MARKER",
            "PROMPT_APPEND_MARKER",
            "HISTORY_USER_MARKER",
            "HISTORY_ASSISTANT_MARKER",
            "CURRENT_USER_MARKER",
            "SELECTION_MARKER",
        ):
            self.assertIn(token, stdin)
        for marker in (
            "【系统指令 1】",
            "【系统指令 2】",
            "【对话历史】",
            "【历史用户】",
            "【历史助手】",
            "【当前用户请求】",
            "【用户】",
        ):
            self.assertIn(marker, stdin)
        self.assertIn("不要修改", stdin)
        self.assertIn("直接回答", stdin)
        self.assertLess(
            stdin.index("SYSTEM_MODE_MARKER"), stdin.index("HISTORY_USER_MARKER")
        )
        self.assertLess(
            stdin.index("HISTORY_USER_MARKER"), stdin.index("HISTORY_ASSISTANT_MARKER")
        )
        self.assertLess(
            stdin.index("HISTORY_ASSISTANT_MARKER"), stdin.index("CURRENT_USER_MARKER")
        )


class TestCancelAndTimeout(CodexFakeBase):
    """取消 / 超时必须终止子进程并尽快返回。"""

    def test_cancel_before_start_does_not_spawn(self):
        cancel = threading.Event()
        cancel.set()
        env = self.set_events(EVENTS_SUCCESS)
        with self.assertRaises(codex_client.CodexCancelled):
            list(
                codex_client.stream_chat(
                    messages=[{"role": "user", "content": "hi"}],
                    codex_path=self.fake,
                    project_root=self.project_root,
                    env=env,
                    cancel_event=cancel,
                )
            )
        self.assertEqual(self.records(), [], "取消后不应再启动 CLI")

    def test_cancel_mid_stream_terminates_child_promptly(self):
        cancel = threading.Event()
        env = self.set_events(
            [
                {"type": "thread.started", "thread_id": "t1"},
                {"type": "turn.started"},
                {
                    "type": "item.updated",
                    "item": {"id": "i1", "type": "agent_message", "text": "部分回答"},
                },
            ],
            FAKE_CODEX_SLEEP="30",
        )
        generator = codex_client.stream_chat(
            messages=[{"role": "user", "content": "hi"}],
            codex_path=self.fake,
            project_root=self.project_root,
            env=env,
            cancel_event=cancel,
        )
        first = next(generator)
        self.assertEqual(first, {"delta": "部分回答"})
        started = time.monotonic()
        cancel.set()
        with self.assertRaises(codex_client.CodexCancelled):
            next(generator)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0, "取消必须终止子进程，不能等 fake 睡满 30s")

    def test_timeout_terminates_child_promptly(self):
        env = self.set_events(
            [
                {
                    "type": "item.updated",
                    "item": {"id": "i1", "type": "agent_message", "text": "慢"},
                }
            ],
            FAKE_CODEX_SLEEP="30",
        )
        generator = codex_client.stream_chat(
            messages=[{"role": "user", "content": "hi"}],
            codex_path=self.fake,
            project_root=self.project_root,
            env=env,
            timeout_s=0.5,
        )
        self.assertEqual(next(generator), {"delta": "慢"})
        started = time.monotonic()
        with self.assertRaises(codex_client.CodexError) as ctx:
            next(generator)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0, "超时必须终止子进程，不能等 fake 睡满 30s")
        self.assertEqual(ctx.exception.code, "network")
        self.assertIn("超时", ctx.exception.message)
        self.assertIn("0.5", ctx.exception.message)


class TestMissingCli(unittest.TestCase):
    """缺 CLI → 中文错误（提示 codexPath / 安装 Codex CLI）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="codex_missing_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_missing_cli_mentions_settings_and_install(self):
        with mock.patch.object(
            codex_client, "MACOS_BUNDLED_CODEX_PATH", "/no/such/mac-codex"
        ):
            with mock.patch.object(codex_client.shutil, "which", return_value=None):
                with self.assertRaises(codex_client.CodexError) as ctx:
                    list(
                        codex_client.stream_chat(
                            messages=[{"role": "user", "content": "hi"}],
                            project_root=self.tmp,
                            env={"PATH": ""},
                        )
                    )
        error = ctx.exception
        self.assertEqual(error.code, "bad_request")
        self.assertIn("未找到 Codex CLI", error.message)
        self.assertIn("leanProofCoach.codexPath", error.message)
        self.assertIn("CODEX_CLI_PATH", error.message)
        self.assertIn("安装 Codex CLI", error.message)

    def test_explicit_bad_path_reported(self):
        with mock.patch.object(
            codex_client, "MACOS_BUNDLED_CODEX_PATH", "/no/such/mac-codex"
        ):
            with mock.patch.object(codex_client.shutil, "which", return_value=None):
                with self.assertRaises(codex_client.CodexError) as ctx:
                    list(
                        codex_client.stream_chat(
                            messages=[{"role": "user", "content": "hi"}],
                            codex_path="/no/such/custom-codex",
                            project_root=self.tmp,
                            env={"PATH": ""},
                        )
                    )
        error = ctx.exception
        self.assertEqual(error.code, "bad_request")
        self.assertIn("/no/such/custom-codex", error.message)
        self.assertIn("leanProofCoach.codexPath", error.message)

    def test_bad_env_path_reported(self):
        with mock.patch.object(
            codex_client, "MACOS_BUNDLED_CODEX_PATH", "/no/such/mac-codex"
        ):
            with mock.patch.object(codex_client.shutil, "which", return_value=None):
                with self.assertRaises(codex_client.CodexError) as ctx:
                    list(
                        codex_client.stream_chat(
                            messages=[{"role": "user", "content": "hi"}],
                            project_root=self.tmp,
                            env={"PATH": "", "CODEX_CLI_PATH": "/no/such/env-codex"},
                        )
                    )
        error = ctx.exception
        self.assertEqual(error.code, "bad_request")
        self.assertIn("/no/such/env-codex", error.message)
        self.assertIn("CODEX_CLI_PATH", error.message)


if __name__ == "__main__":
    unittest.main()
