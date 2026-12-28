#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""server.py 单测：JSONL 协议、ping / providers / models 回退 / check_lean 路由 /
错误处理 / --check（v0.4 多平台）。

通过真实子进程启动 `python3 python/server.py`，验证 stdin/stdout 的 JSONL 契约。
chat 真实 API 的冒烟测试不放在单测里（避免网络依赖），见验收记录。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# 目录关系：<project>/python/tests/test_server.py
TEST_DIR = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.dirname(TEST_DIR)
PROJECT_ROOT = os.path.dirname(PYTHON_DIR)
SERVER_PATH = os.path.join(PYTHON_DIR, "server.py")


class ServerProcess:
    """管理一个后端子进程，提供按行读写与超时。"""

    def __init__(self, project_root=None, prompts_dir=None, env_extra=None):
        self.project_root = project_root or PROJECT_ROOT
        self.prompts_dir = prompts_dir
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(env_extra or {})
        args = [sys.executable, SERVER_PATH, "--project-root", self.project_root]
        if prompts_dir:
            args += ["--prompts-dir", prompts_dir]
        self.proc = subprocess.Popen(
            args,
            cwd=self.project_root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.stderr_lines = []

    def send(self, message):
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def read_response(self, timeout=30):
        """读一行 JSON 响应（带超时，避免测试挂死）。"""
        result = {}

        def reader():
            result["line"] = self.proc.stdout.readline()

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError("等待后端响应超时")
        line = result.get("line") or ""
        if not line:
            raise RuntimeError("后端 stdout 已关闭")
        return json.loads(line)

    def request(self, message, timeout=30):
        self.send(message)
        return self.read_response(timeout)

    def close(self):
        try:
            if self.proc.poll() is None:
                self.send({"id": "shutdown-test", "type": "shutdown", "payload": {}})
                try:
                    self.read_response(5)
                except (TimeoutError, RuntimeError, json.JSONDecodeError):
                    pass
                self.proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            try:
                self.proc.kill()
            except OSError:
                pass
        finally:
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass


class TestServerProtocol(unittest.TestCase):
    """真实子进程协议测试。"""

    def setUp(self):
        self.server = ServerProcess()

    def tearDown(self):
        self.server.close()

    def test_ping(self):
        response = self.server.request({"id": "r-1", "type": "ping", "payload": {}})
        self.assertEqual(response["id"], "r-1")
        self.assertEqual(response["type"], "result")
        self.assertTrue(response["result"]["ok"])
        self.assertEqual(response["result"]["version"], "0.9.0")
        self.assertIn("python", response["result"])
        self.assertIsInstance(response["result"]["pid"], int)

    def test_unknown_type_returns_error(self):
        response = self.server.request({"id": "r-2", "type": "no_such_type", "payload": {}})
        self.assertEqual(response["id"], "r-2")
        self.assertEqual(response["type"], "error")
        self.assertEqual(response["code"], "bad_request")
        self.assertIn("未知的请求类型", response["message"])

    def test_missing_type_returns_error(self):
        self.server.send({"id": "r-3", "payload": {}})
        response = self.server.read_response()
        self.assertEqual(response["type"], "error")
        self.assertIn("type", response["message"])

    def test_malformed_json_line_returns_error(self):
        self.server.proc.stdin.write("{这不是 JSON\n")
        self.server.proc.stdin.flush()
        response = self.server.read_response()
        self.assertEqual(response["type"], "error")
        self.assertEqual(response["code"], "bad_request")

    def test_cancel_unknown_target(self):
        response = self.server.request(
            {"id": "r-5", "type": "cancel", "payload": {"target": "nope"}}
        )
        self.assertEqual(response["type"], "result")
        self.assertFalse(response["result"]["cancelled"])

    def test_shutdown_exits_process(self):
        response = self.server.request({"id": "r-6", "type": "shutdown", "payload": {}})
        self.assertEqual(response["type"], "result")
        self.assertTrue(response["result"]["ok"])
        self.server.proc.wait(timeout=5)
        self.assertEqual(self.server.proc.returncode, 0)

    def test_lsp_goals_invalid_env_returns_result_in_chinese(self):
        """lsp_goals 用无效 Lean 环境：回 result（不是 error），带中文 error，进程仍可用。"""
        response = self.server.request(
            {
                "id": "r-lsp-1",
                "type": "lsp_goals",
                "payload": {
                    "file_path": "/tmp/NoSuchLeanFile.lean",
                    "file_content": "import Mathlib\n",
                    "line": 0,
                    "character": 0,
                    "lean_env_path": "/tmp/no-such-lake-env-for-server-test",
                    "timeout_s": 5,
                },
            },
            timeout=30,
        )
        self.assertEqual(response["id"], "r-lsp-1")
        self.assertEqual(response["type"], "result")
        result = response["result"]
        for key in (
            "ok", "checked", "goals", "rendered", "file_path", "line",
            "character", "env", "elapsed_ms", "error",
        ):
            self.assertIn(key, result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["checked"])
        self.assertIn("未找到 Lean lake 工程", result["error"])
        # 单个 lsp_goals 失败不能影响后端进程
        ping = self.server.request({"id": "r-lsp-2", "type": "ping", "payload": {}})
        self.assertTrue(ping["result"]["ok"])

    def test_lsp_goals_missing_content_returns_error_result(self):
        """lsp_goals 缺少 file_content：回带中文 error 的 result，不崩。"""
        response = self.server.request(
            {
                "id": "r-lsp-3",
                "type": "lsp_goals",
                "payload": {"file_path": "/tmp/NoSuchLeanFile.lean", "line": 0, "character": 0},
            },
            timeout=30,
        )
        self.assertEqual(response["type"], "result")
        self.assertFalse(response["result"]["ok"])
        self.assertIn("file_content", response["result"]["error"])


class TestServerWithoutKey(unittest.TestCase):
    """临时项目根目录（没有 .env、没有 API Key）下的 models / chat 行为。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="server_test_")
        self.prompts_dir = os.path.join(self.root, "prompts")
        os.makedirs(self.prompts_dir)
        with open(os.path.join(self.prompts_dir, "system_prompt.md"), "w", encoding="utf-8") as fp:
            fp.write("系统提示 {{today}}\n")
        for mode_id in ("fill_mechanical", "explain_error"):
            with open(
                os.path.join(self.prompts_dir, mode_id + ".md"), "w", encoding="utf-8"
            ) as fp:
                fp.write("功能 {0} {{mode_label}}\n".format(mode_id))
        self.server = ServerProcess(
            project_root=self.root,
            prompts_dir=self.prompts_dir,
            env_extra={"DEEPSEEK_API_KEY": ""},
        )

    def tearDown(self):
        self.server.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_models_falls_back_without_key(self):
        response = self.server.request({"id": "m-1", "type": "models", "payload": {}})
        self.assertEqual(response["type"], "result")
        models = response["result"]["models"]
        self.assertEqual(response["result"]["source"], "fallback")
        self.assertEqual([item["id"] for item in models], ["deepseek-flash", "deepseek-v4-pro"])

    def test_chat_without_key_returns_auth_error_event(self):
        response = self.server.request(
            {"id": "c-1", "type": "chat", "payload": {"mode": "fill_mechanical", "text": "你好"}}
        )
        self.assertEqual(response["id"], "c-1")
        self.assertEqual(response["type"], "event")
        self.assertEqual(response["event"], "error")
        self.assertEqual(response["code"], "auth")
        self.assertIn("API Key", response["message"])


class TestCheckMode(unittest.TestCase):
    """--check 自检模式（协议 §4.1）。"""

    @staticmethod
    def _run_check(project_root=None, prompts_dir=None):
        args = [sys.executable, SERVER_PATH, "--check"]
        if project_root:
            args += ["--project-root", project_root]
        if prompts_dir:
            args += ["--prompts-dir", prompts_dir]
        completed = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60
        )
        return completed

    def test_check_outputs_single_json_line(self):
        completed = self._run_check()
        self.assertEqual(completed.returncode, 0, msg=completed.stderr.decode("utf-8", "replace"))
        stdout = completed.stdout.decode("utf-8").strip()
        self.assertEqual(len(stdout.splitlines()), 1)
        payload = json.loads(stdout)
        for key in (
            "ok",
            "python",
            "project_root",
            "prompts_ok",
            "missing_prompts",
            "has_api_key",
            "lean_env",
            "lean_toolchain",
            "model_default",
            "provider_default",
            "provider_count",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["project_root"], PROJECT_ROOT)
        self.assertEqual(payload["model_default"], "deepseek-flash")
        # v0.4：--check 顺带报告平台注册表信息（§16.2 可选增量）
        self.assertEqual(payload["provider_default"], "deepseek")
        self.assertEqual(payload["provider_count"], 6)
        self.assertIsInstance(payload["prompts_ok"], bool)
        self.assertEqual(payload["prompts_ok"], not payload["missing_prompts"])
        # v0.8（协议 §20.1）：--check 顺带报告 Mathlib 查证通道信息（可选增量）
        self.assertIn("mathlib_search", payload)
        mathlib_search = payload["mathlib_search"]
        self.assertIsInstance(mathlib_search.get("loogle_url"), str)
        self.assertTrue(mathlib_search["loogle_url"])
        self.assertEqual(mathlib_search["max_names"], 10)
        self.assertEqual(mathlib_search["max_queries"], 6)
        self.assertEqual(mathlib_search["max_query_chars"], 300)
        self.assertIn("local_check", mathlib_search)

    def test_check_reports_missing_prompts(self):
        root = tempfile.mkdtemp(prefix="check_test_")
        try:
            completed = self._run_check(project_root=root)
            self.assertEqual(completed.returncode, 0)
            payload = json.loads(completed.stdout.decode("utf-8").strip())
            self.assertFalse(payload["prompts_ok"])
            self.assertEqual(len(payload["missing_prompts"]), 4)
            self.assertTrue(all(os.path.isabs(path) for path in payload["missing_prompts"]))
            self.assertFalse(payload["ok"])
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# v0.4：providers / models 多平台（PROTOCOL.md §16.2）
# ---------------------------------------------------------------------------

_V04_CLEAR_ENV = {
    "DEEPSEEK_API_KEY": "",
    "OPENAI_API_KEY": "",
    "ANTHROPIC_API_KEY": "",
    "GEMINI_API_KEY": "",
    "GOOGLE_API_KEY": "",
    "LEAN_COACH_API_KEY": "",
}


class TestProvidersV04(unittest.TestCase):
    """providers 请求：Python 是平台注册表唯一数据源。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="server_providers_")
        self.server = ServerProcess(project_root=self.root, env_extra=_V04_CLEAR_ENV)

    def tearDown(self):
        self.server.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_providers_result_shape(self):
        response = self.server.request(
            {"id": "p-1", "type": "providers", "payload": {}}
        )
        self.assertEqual(response["type"], "result")
        result = response["result"]
        self.assertEqual(result["default_provider"], "deepseek")
        items = result["providers"]
        self.assertEqual(
            [item["id"] for item in items],
            ["deepseek", "openai", "anthropic", "gemini", "custom", "codex"],
        )
        by_id = {item["id"]: item for item in items}
        for key in (
            "label", "protocol", "default_base_url", "requires_base_url",
            "requires_key", "models",
        ):
            for item in items:
                self.assertIn(key, item, "平台 {0} 缺少字段 {1}".format(item["id"], key))
        self.assertEqual(by_id["deepseek"]["protocol"], "openai")
        self.assertEqual(by_id["anthropic"]["protocol"], "anthropic")
        self.assertTrue(by_id["custom"]["requires_base_url"])
        self.assertEqual(by_id["custom"]["models"], [])
        self.assertIn("deepseek-flash", by_id["deepseek"]["models"])
        self.assertTrue(any("claude" in model for model in by_id["anthropic"]["models"]))
        # v0.6：Codex 订阅平台（协议 §18.2）
        self.assertEqual(by_id["codex"]["label"], "Codex（ChatGPT 订阅）")
        self.assertEqual(by_id["codex"]["protocol"], "codex")
        self.assertEqual(by_id["codex"]["default_base_url"], "")
        self.assertFalse(by_id["codex"]["requires_base_url"])
        self.assertFalse(by_id["codex"]["requires_key"])
        self.assertEqual(by_id["codex"]["models"], ["default"])
        for item in items:
            if item["id"] != "codex":
                self.assertTrue(item["requires_key"], item["id"])


class TestModelsV04(unittest.TestCase):
    """models 请求：按平台解析 key/base，失败/无 key 回 fallback 而不是 error。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="server_models_")
        self.server = ServerProcess(project_root=self.root, env_extra=_V04_CLEAR_ENV)

    def tearDown(self):
        self.server.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_models_without_key_returns_deepseek_fallback(self):
        response = self.server.request(
            {"id": "m-1", "type": "models", "payload": {}}
        )
        self.assertEqual(response["type"], "result")
        result = response["result"]
        self.assertEqual(result["provider"], "deepseek")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(
            [item["id"] for item in result["models"]],
            ["deepseek-flash", "deepseek-v4-pro"],
        )
        self.assertTrue(result["warning"])

    def test_models_anthropic_without_key_falls_back(self):
        response = self.server.request(
            {
                "id": "m-2", "type": "models",
                "payload": {"provider": "anthropic", "api_key": "", "base_url": ""},
            }
        )
        result = response["result"]
        self.assertEqual(result["provider"], "anthropic")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(result["base_url"], "https://api.anthropic.com")
        ids = [item["id"] for item in result["models"]]
        self.assertTrue(any("claude" in model_id for model_id in ids), ids)
        self.assertIn("Anthropic", result["warning"])

    def test_models_openai_without_key_falls_back(self):
        response = self.server.request(
            {
                "id": "m-3", "type": "models",
                "payload": {"provider": "openai"},
            }
        )
        result = response["result"]
        self.assertEqual(result["provider"], "openai")
        self.assertEqual(result["source"], "fallback")
        ids = [item["id"] for item in result["models"]]
        self.assertIn("gpt-4o", ids)

    def test_models_codex_returns_default_fallback_without_network(self):
        """v0.6：codex models 直接回 fallback default（无 warning、不联网、不需 Key）。"""
        response = self.server.request(
            {
                "id": "m-codex", "type": "models",
                "payload": {"provider": "codex", "api_key": "", "base_url": ""},
            }
        )
        self.assertEqual(response["type"], "result")
        result = response["result"]
        self.assertEqual(result["provider"], "codex")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(result["base_url"], "")
        self.assertEqual(result["warning"], "")
        self.assertEqual(
            result["models"],
            [{"id": "default", "name": "默认（Codex 自动选择）"}],
        )

    def test_models_custom_without_base_url_returns_empty_with_warning(self):
        response = self.server.request(
            {
                "id": "m-4", "type": "models",
                "payload": {"provider": "custom", "api_key": "sk-x", "base_url": ""},
            }
        )
        self.assertEqual(response["type"], "result")
        result = response["result"]
        self.assertEqual(result["provider"], "custom")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(result["models"], [])
        self.assertIn("Base URL", result["warning"])
        self.assertIn("自定义", result["warning"])

    def test_models_unknown_provider_falls_back_to_deepseek(self):
        response = self.server.request(
            {
                "id": "m-5", "type": "models",
                "payload": {"provider": "no-such-provider"},
            }
        )
        result = response["result"]
        self.assertEqual(result["provider"], "deepseek")
        self.assertEqual(result["source"], "fallback")

    def test_models_provider_alias(self):
        response = self.server.request(
            {
                "id": "m-6", "type": "models",
                "payload": {"provider": "claude", "api_key": ""},
            }
        )
        result = response["result"]
        self.assertEqual(result["provider"], "anthropic")
        self.assertEqual(result["source"], "fallback")


class TestProvidersWithRealProjectKey(unittest.TestCase):
    """真实项目根（.env 有 DeepSeek key）：models 默认平台应走 API（source=api）。"""

    def setUp(self):
        if not os.path.exists(os.path.join(PROJECT_ROOT, ".env")):
            self.skipTest("项目根没有 .env，跳过真实 Key 的 models 测试")
        self.server = ServerProcess()

    def tearDown(self):
        self.server.close()

    def test_deepseek_models_uses_api_when_key_available(self):
        response = self.server.request(
            {"id": "m-real", "type": "models", "payload": {"provider": "deepseek"}},
            timeout=60,
        )
        result = response["result"]
        if result.get("source") != "api":
            self.skipTest("真实 DeepSeek /models 不可用：{0}".format(result.get("warning")))
        ids = [item["id"] for item in result["models"]]
        self.assertIn("deepseek-flash", ids)
        self.assertEqual(result["base_url"], "https://api.deepseek.com")


# ---------------------------------------------------------------------------
# v0.8：mathlib_lookup 请求（PROTOCOL.md §20.1）
# ---------------------------------------------------------------------------

_ML_CLEAR_ENV = {
    "DEEPSEEK_API_KEY": "",
    "OPENAI_API_KEY": "",
    "ANTHROPIC_API_KEY": "",
    "GEMINI_API_KEY": "",
    "GOOGLE_API_KEY": "",
    "LEAN_COACH_API_KEY": "",
    "LEAN_COACH_ENV": "",
}


class _MockLoogleServer:
    """本地 mock Loogle（ThreadingHTTPServer），供 server 子进程查询。"""

    def __init__(self, hits_for=None):
        self.hits_for = hits_for or (lambda query: [])
        self.queries = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query).get("q", [""])[0]
                outer.queries.append(query)
                hits = outer.hits_for(query)
                payload = {"count": len(hits), "header": "", "hits": hits}
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return "http://{host}:{port}/json".format(host=host, port=port)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class TestMathlibLookupRequest(unittest.TestCase):
    """v0.8：server 的 mathlib_lookup 请求（校验 / 降级 / Loogle 查询）。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="server_mathlib_")
        self.home = tempfile.mkdtemp(prefix="server_mathlib_home_")
        # HOME 指向临时目录 → 探测不到 ~/mathematics_in_lean（不跑真实 Lean，测试更快）
        env = dict(_ML_CLEAR_ENV)
        env["HOME"] = self.home
        self.env = env
        self.server = None

    def tearDown(self):
        if self.server is not None:
            self.server.close()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)

    def _start(self, extra_env=None):
        env = dict(self.env)
        env.update(extra_env or {})
        self.server = ServerProcess(project_root=self.root, env_extra=env)
        return self.server

    def test_invalid_payload_returns_result_ok_false_and_server_survives(self):
        self._start()
        cases = [
            {"names": "Even.add"},
            {"names": ["T{0}".format(i) for i in range(11)]},
            {"queries": ["q"] * 7},
            {"queries": ["x" * 301]},
            {"names": [1, 2]},
            {"queries": "Even.add"},
        ]
        for index, payload in enumerate(cases):
            response = self.server.request({
                "id": "ml-bad-{0}".format(index),
                "type": "mathlib_lookup",
                "payload": payload,
            })
            self.assertEqual(response["type"], "result", payload)
            result = response["result"]
            self.assertFalse(result["ok"], payload)
            self.assertTrue(result["errors"], payload)
            for key in ("verified", "missing", "related", "local_verified", "loogle_ok"):
                self.assertIn(key, result)
            self.assertEqual(result["verified"], [])
            self.assertEqual(result["related"], [])
        ping = self.server.request({"id": "ml-ping", "type": "ping", "payload": {}})
        self.assertTrue(ping["result"]["ok"])

    def test_empty_payload_returns_ok_true_structure(self):
        self._start()
        response = self.server.request({
            "id": "ml-empty", "type": "mathlib_lookup", "payload": {},
        })
        self.assertEqual(response["type"], "result")
        result = response["result"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["verified"], [])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["related"], [])
        self.assertEqual(result["errors"], [])
        self.assertFalse(result["local_verified"])
        self.assertTrue(result["loogle_ok"])

    def test_queries_only_uses_loogle_mock(self):
        def hits_for(query):
            if "Even" in query:
                return [{
                    "name": "Even.add",
                    "type": " {α : Type u_2} [AddCommSemigroup α] {a b : α} : Even a → Even b → Even (a + b)",
                    "module": "Mathlib.Algebra.Group.Even",
                    "doc": "",
                }]
            return []

        with _MockLoogleServer(hits_for) as mock_loogle:
            self._start({"LEAN_COACH_LOOGLE_URL": mock_loogle.url})
            response = self.server.request({
                "id": "ml-q",
                "type": "mathlib_lookup",
                "payload": {"names": [], "queries": ["Even _ → Even _ → Even (_ + _)"]},
            }, timeout=60)
            self.assertEqual(mock_loogle.queries,
                             ["Even _ → Even _ → Even (_ + _)"])
        self.assertEqual(response["type"], "result")
        result = response["result"]
        self.assertTrue(result["ok"])
        self.assertTrue(result["loogle_ok"])
        self.assertFalse(result["local_verified"])
        self.assertEqual(result["verified"], [])
        self.assertEqual([item["name"] for item in result["related"]], ["Even.add"])
        self.assertEqual(result["related"][0]["source"], "loogle")
        self.assertFalse(result["related"][0]["verified"])
        self.assertEqual(result["related"][0]["module"], "Mathlib.Algebra.Group.Even")
        self.assertEqual(result["errors"], [])

    def test_names_without_local_env_degrades_and_loogle_gives_related(self):
        def hits_for(query):
            if query == "Even.add":
                return [{
                    "name": "Even.add",
                    "type": "Even a → Even b → Even (a + b)",
                    "module": "Mathlib.Algebra.Group.Even",
                    "doc": "",
                }]
            return []

        with _MockLoogleServer(hits_for) as mock_loogle:
            self._start({"LEAN_COACH_LOOGLE_URL": mock_loogle.url})
            response = self.server.request({
                "id": "ml-names",
                "type": "mathlib_lookup",
                "payload": {"names": ["Even.add"], "queries": []},
            }, timeout=60)
            self.assertIn("Even.add", mock_loogle.queries)
        result = response["result"]
        self.assertTrue(result["ok"])
        self.assertFalse(result["local_verified"])
        self.assertTrue(result["loogle_ok"])
        self.assertEqual(result["verified"], [])
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["unverified"], ["Even.add"])
        self.assertEqual([item["name"] for item in result["related"]], ["Even.add"])
        self.assertNotIn("local_missing", result["related"][0])
        self.assertTrue(any("Lean" in err or "Mathlib" in err for err in result["errors"]))
