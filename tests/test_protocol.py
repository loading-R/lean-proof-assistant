#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
前后端协议集成测试（root 维护）。

不依赖 unittest 之外的库。启动真实的 `python/server.py` 进程，
用 JSONL 协议逐条验证 ping / models / check_lean / lsp_goals / chat / cancel。

用法：
    # 离线测试（默认；其中 check_lean 需要本机 Lean，环境不存在时自动跳过）
    python3 -m unittest tests.test_protocol -v

    # 含真实 DeepSeek API 的在线测试（会产生少量 token 费用）
    LEAN_COACH_LIVE=1 python3 -m unittest tests.test_protocol -v
"""
import json
import os
import queue
import re
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sys
import threading
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER = PROJECT_ROOT / "python" / "server.py"
LIVE = os.environ.get("LEAN_COACH_LIVE") == "1"


class BackendProcess:
    """管理一个 server.py 子进程，提供发送请求 / 收取 JSONL 消息的辅助方法。"""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER), "--project-root", str(PROJECT_ROOT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            cwd=str(PROJECT_ROOT),
        )
        self.messages = queue.Queue()
        self.stderr_lines = []
        self._counter = 0
        # 后台线程持续读 stdout，把每行 JSON 放进队列
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        # 后台线程收集 stderr，测试失败时打印，方便定位
        self._err_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._err_reader.start()

    def _read_stdout(self):
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self.messages.put(json.loads(line))
            except json.JSONDecodeError:
                self.messages.put({"type": "invalid_line", "raw": line})

    def _read_stderr(self):
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip())

    def next_id(self, prefix="t") -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    def send(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def recv(self, timeout=180) -> dict:
        """取一条消息；超时抛 TimeoutError。"""
        try:
            return self.messages.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"等待后端消息超时（{timeout}s）；stderr 末尾：{self.stderr_lines[-5:]}")

    def collect_until(self, req_id: str, timeout=180) -> list:
        """收齐某个请求的所有消息，直到 result / done / error。"""
        deadline = time.time() + timeout
        collected = []
        while time.time() < deadline:
            msg = self.recv(timeout=max(1.0, deadline - time.time()))
            if msg.get("id") != req_id:
                continue
            collected.append(msg)
            if msg.get("type") in ("result", "error"):
                return collected
            if msg.get("type") == "event" and msg.get("event") in ("done", "error"):
                return collected
        raise TimeoutError(f"请求 {req_id} 未在 {timeout}s 内结束；已收到 {len(collected)} 条")

    def request(self, req_type, payload=None, timeout=180) -> list:
        req_id = self.next_id(req_type)
        self.send({"id": req_id, "type": req_type, "payload": payload or {}})
        return self.collect_until(req_id, timeout=timeout)

    def close(self):
        try:
            self.send({"id": "shutdown", "type": "shutdown", "payload": {}})
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _has_lean_env() -> bool:
    """判断本机是否有可用的 lake 工程（简单看 ~/mathematics_in_lean）。"""
    return (Path.home() / "mathematics_in_lean" / "lakefile.toml").exists()


class ProtocolBase(unittest.TestCase):
    backend = None

    @classmethod
    def setUpClass(cls):
        if not SERVER.exists():
            raise unittest.SkipTest("python/server.py 尚未实现")
        cls.backend = BackendProcess()

    @classmethod
    def tearDownClass(cls):
        if cls.backend:
            cls.backend.close()


class TestBasicProtocol(ProtocolBase):
    def test_ping(self):
        """ping 必须返回 result.ok=true、版本号与 python 版本。"""
        msgs = self.backend.request("ping", {}, timeout=15)
        self.assertEqual(len(msgs), 1)
        msg = msgs[0]
        self.assertEqual(msg.get("type"), "result")
        result = msg.get("result", {})
        self.assertTrue(result.get("ok"))
        self.assertTrue(result.get("python"))
        self.assertTrue(result.get("version"))

    def test_unknown_type_returns_error(self):
        """未知请求类型应回 error，而不是让进程退出。"""
        msgs = self.backend.request("definitely_not_a_real_type", {}, timeout=10)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].get("type"), "error")
        self.assertIn("message", msgs[0])
        # 进程仍活着
        self.assertTrue(self.backend.request("ping", {}, timeout=10)[0]["result"]["ok"])

    def test_malformed_json_is_ignored(self):
        """stdout 协议之外：输入一行坏 JSON 不应导致后端崩溃。"""
        assert self.backend.proc.stdin is not None
        self.backend.proc.stdin.write("{这不是合法 JSON\n")
        self.backend.proc.stdin.flush()
        time.sleep(0.2)
        self.assertTrue(self.backend.request("ping", {}, timeout=10)[0]["result"]["ok"])


class TestLeanCheck(ProtocolBase):
    @unittest.skipUnless(_has_lean_env(), "本机没有 ~/mathematics_in_lean 环境，跳过 Lean 校验测试")
    def test_sorry_code_ok_with_warning(self):
        """带 sorry 的代码应编译通过（ok=true），但有 sorry warning。"""
        code = "import Mathlib\n\ntheorem t : 1 = 1 := by sorry\n"
        msgs = self.backend.request("check_lean", {"code": code, "timeout_s": 180}, timeout=240)
        self.assertEqual(msgs[-1].get("type"), "result")
        result = msgs[-1]["result"]
        self.assertTrue(result.get("checked"))
        self.assertTrue(result.get("ok"), f"期望编译通过，实际：{result}")
        text = json.dumps(result, ensure_ascii=False)
        self.assertIn("sorry", text)

    @unittest.skipUnless(_has_lean_env(), "本机没有 ~/mathematics_in_lean 环境，跳过 Lean 校验测试")
    def test_error_code_reports_error(self):
        """真实类型错误应 ok=false，并给出 error 级诊断与坐标。"""
        code = "import Mathlib\n\ntheorem bad : (1 : Nat) = 2 := by rfl\n"
        msgs = self.backend.request("check_lean", {"code": code, "timeout_s": 180}, timeout=240)
        result = msgs[-1]["result"]
        self.assertFalse(result.get("ok"))
        errors = result.get("errors") or []
        self.assertGreaterEqual(len(errors), 1, f"期望至少一个 error，实际：{result}")
        first = errors[0]
        self.assertEqual(first.get("severity"), "error")
        self.assertIsInstance(first.get("line"), int)
        self.assertIsInstance(first.get("column"), int)


class TestLSPGoals(ProtocolBase):
    @unittest.skipUnless(_has_lean_env(), "本机没有 ~/mathematics_in_lean 环境，跳过 Lean LSP 测试")
    def test_plain_goal_from_real_lean_lsp(self):
        """真实 Lean LSP：在 sorry 处请求 $/lean/plainGoal，应返回含 ⊢ 的目标状态。"""
        code = (
            "import Mathlib\n\n"
            "example (a b : ℕ) (h : a = b) : b = a := by\n"
            "  sorry\n"
        )
        payload = {
            "file_path": "/tmp/LeanCoachProtocolLSP.lean",
            "file_content": code,
            "line": 3,
            "character": 2,
            "timeout_s": 60,
        }
        msgs = self.backend.request("lsp_goals", payload, timeout=180)
        self.assertEqual(msgs[-1].get("type"), "result")
        result = msgs[-1]["result"]
        self.assertTrue(result.get("checked"), f"没有真正发起 LSP 查询：{result}")
        self.assertTrue(result.get("ok"), f"LSP goals 失败：{result}")
        rendered = result.get("rendered") or ""
        self.assertIn("⊢", rendered, f"rendered 中没有目标符号：{rendered[:300]}")
        self.assertTrue(result.get("env"), f"缺少 Lean 环境：{result}")


class TestModels(ProtocolBase):
    def test_models_result_shape(self):
        """models 无论 API 是否成功，都必须返回可用的模型列表（失败时 fallback）。"""
        msgs = self.backend.request("models", {}, timeout=60)
        result = msgs[-1]["result"]
        models = result.get("models") or []
        ids = [m.get("id") for m in models]
        self.assertIn("deepseek-flash", ids)

    def test_models_codex_fallback(self):
        """v0.6：Codex 订阅平台 models 返回 default fallback。"""
        msgs = self.backend.request(
            "models", {"provider": "codex", "api_key": "", "base_url": ""}, timeout=60)
        result = msgs[-1]["result"]
        self.assertEqual(result.get("provider"), "codex")
        self.assertEqual(result.get("source"), "fallback")
        ids = [m.get("id") for m in result.get("models") or []]
        self.assertIn("default", ids)

    def test_models_anthropic_fallback_without_key(self):
        """v0.4：无 key 的其他平台 models 应返回 fallback 预设而不是 error。"""
        msgs = self.backend.request(
            "models", {"provider": "anthropic", "api_key": "", "base_url": ""}, timeout=60)
        result = msgs[-1]["result"]
        self.assertEqual(result.get("provider"), "anthropic")
        self.assertEqual(result.get("source"), "fallback")
        ids = [m.get("id") for m in result.get("models") or []]
        self.assertTrue(any("claude" in str(i).lower() for i in ids), f"缺少 Claude fallback 模型：{ids}")


class TestProviders(ProtocolBase):
    def test_providers_registry(self):
        """v0.4：providers 请求必须返回五个平台与默认平台。"""
        msgs = self.backend.request("providers", {}, timeout=30)
        result = msgs[-1]["result"]
        self.assertEqual(result.get("default_provider"), "deepseek")
        providers = {item.get("id") for item in result.get("providers") or []}
        for pid in ("deepseek", "openai", "anthropic", "gemini", "custom", "codex"):
            self.assertIn(pid, providers, f"缺少平台 {pid}：{providers}")


class TestMathlibLookup(ProtocolBase):
    """v0.8：mathlib_lookup 接口（本地 Lean #check 核验 + Loogle 检索）。"""

    def test_lookup_known_and_unknown(self):
        msgs = self.backend.request(
            "mathlib_lookup",
            {"names": ["Even.add", "NoSuchTheoremXYZ_abc"], "queries": ["Even.add"]},
            timeout=120,
        )
        result = msgs[-1]["result"]
        self.assertTrue(result.get("ok"), f"lookup 失败：{result}")
        verified = {item.get("name"): item for item in result.get("verified") or []}
        self.assertIn("Even.add", verified, f"Even.add 应被本地 #check 核验：{verified}")
        even = verified["Even.add"]
        self.assertIn("Even", str(even.get("type") or ""), f"Even.add 类型异常：{even}")
        self.assertTrue(even.get("verified"))
        missing = [item.get("name") for item in result.get("missing") or []]
        self.assertIn("NoSuchTheoremXYZ_abc", missing, f"未知定理名应进入 missing：{missing}")
        self.assertIsInstance(result.get("related"), list)

    def test_lookup_bad_payload(self):
        msgs = self.backend.request(
            "mathlib_lookup", {"names": "not-a-list", "queries": 123}, timeout=30)
        result = msgs[-1]["result"]
        self.assertFalse(result.get("ok", True), "非法 payload 应返回 ok=false 或 errors")
        self.assertTrue(result.get("errors"), "非法 payload 应带 errors 说明")


@unittest.skipUnless(LIVE, "跳过真实 API 测试（设置 LEAN_COACH_LIVE=1 启用）")
class TestLiveChat(ProtocolBase):
    def test_short_chat(self):
        """真实 API 短对话：应流式返回 delta，并以 done 结束，含 policy/lean 字段。"""
        payload = {
            "mode": "fill_mechanical",
            "text": "用一句话说明 Lean 4 中 omega 战术的作用。",
            "options": {"max_tokens": 256, "auto_lean_check": False},
        }
        msgs = self.backend.request("chat", payload, timeout=180)
        self.assertTrue(any(m.get("event") == "delta" for m in msgs), "没有收到流式 delta")
        done = msgs[-1]
        self.assertEqual(done.get("event"), "done")
        self.assertTrue(done.get("text"))
        self.assertIsInstance(done.get("policy"), dict)
        self.assertIsInstance(done.get("lean"), dict)
        # 回答应该是中文（粗略判断包含中文字符）
        self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in done["text"]))

    def test_explain_error_skips_lean_check(self):
        """v0.3：解释报错模式不要求 Lean 编译，后端应强制跳过自动校验。"""
        payload = {
            "mode": "explain_error",
            "text": "这段代码为什么报类型不匹配？请解释原因并给出修改，不要直接给证明。\n\n"
                    "```lean\nimport Mathlib\n\nexample (x : ℝ) (hx : x > 0) : x ≥ 0 := by\n  exact hx\n```",
            "options": {"max_tokens": 600, "auto_lean_check": True},
        }
        msgs = self.backend.request("chat", payload, timeout=180)
        done = msgs[-1]
        self.assertEqual(done.get("event"), "done")
        self.assertTrue(done.get("text"))
        lean = done.get("lean") or {}
        self.assertFalse(lean.get("checked"), f"解释报错模式不应自动校验：{lean}")
        self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in done["text"]))

    def test_mathlib_lookup_mode(self):
        """v0.8：自然语言查询定理名称 → 返回真实 Even.add 及定理内容。"""
        payload = {
            "mode": "mathlib_lookup",
            "text": "两个偶数之和是偶数，用哪个 Mathlib 定理？",
            "options": {"model": "deepseek-flash", "max_tokens": 4096, "temperature": 0.1},
        }
        msgs = self.backend.request("chat", payload, timeout=240)
        done = msgs[-1]
        self.assertEqual(done.get("event"), "done", f"lookup 未正常完成：{done}")
        text = str(done.get("text") or "")
        self.assertIn("Even.add", text, f"lookup 回答未返回 Even.add：{text[:300]}")
        self.assertIn("Even", text)
        self.assertFalse((done.get("lean") or {}).get("checked"), "lookup 模式不应跑 Lean 校验")

    def test_mathlib_lookup_mode_english(self):
        """v0.9：英文定理查询应返回英文回答与真实 Even.add。"""
        payload = {
            "mode": "mathlib_lookup",
            "text": "Which Mathlib theorem states that the sum of two even numbers is even?",
            "options": {"model": "deepseek-flash", "max_tokens": 4096, "temperature": 0.1,
                        "language": "en"},
        }
        msgs = self.backend.request("chat", payload, timeout=240)
        done = msgs[-1]
        self.assertEqual(done.get("event"), "done", f"英文 lookup 未正常完成：{done}")
        self.assertEqual(done.get("language"), "en")
        text = str(done.get("text") or "")
        self.assertIn("Even.add", text, f"英文回答未返回 Even.add：{text[:300]}")
        self.assertIn("Even", text)
        self.assertIsNone(re.search(r"[\u4e00-\u9fff]", text), "英文回答不应含中文")
        self.assertFalse((done.get("lean") or {}).get("checked"), "lookup 模式不应跑 Lean 校验")

    def test_cancel_streaming_chat(self):
        """流式生成中取消：应尽快收到 done(cancelled=true)。"""
        req_id = self.backend.next_id("cancel")
        self.backend.send({
            "id": req_id, "type": "chat",
            "payload": {"mode": "explain_error", "text": "请详细解释 Lean 4 里 omega 战术，尽量写长一些。",
                        "options": {"max_tokens": 2000, "auto_lean_check": False}},
        })
        first = self.backend.recv(timeout=30)
        self.assertEqual(first.get("id"), req_id)
        self.backend.send({"id": self.backend.next_id("c"), "type": "cancel",
                           "payload": {"target": req_id}})
        deadline = time.time() + 15
        done = None
        while time.time() < deadline:
            msg = self.backend.recv(timeout=max(0.5, deadline - time.time()))
            if msg.get("id") == req_id and msg.get("event") == "done":
                done = msg
                break
        self.assertIsNotNone(done, "取消后没有收到 done")
        self.assertTrue(done.get("cancelled"), f"期望 cancelled=true，实际：{done}")



class _MockLLMHandler(BaseHTTPRequestHandler):
    """本地 mock LLM：OpenAI 兼容 /chat/completions 与 Anthropic /v1/messages 的 SSE。"""

    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):  # noqa: N802
        pass

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:  # noqa: BLE001
            body = {"_raw": raw.decode("utf-8", "replace")}
        self.server.requests.append({
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
        })
        return body

    def _sse(self, chunks):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()

    def do_GET(self):  # noqa: N802
        self._record()
        if self.path.endswith("/models"):
            payload = {"data": [{"id": "mock-model-1", "name": "Mock Model 1"}]}
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):  # noqa: N802
        body = self._record()
        if self.path.endswith("/chat/completions"):
            chunks = []
            for piece in ("你好，", "我是 ", "mock GPT。"):
                obj = {"choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                chunks.append("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
            obj = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            chunks.append("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
            chunks.append("data: [DONE]\n\n")
            self._sse(chunks)
            return
        if self.path.endswith("/v1/messages"):
            events = [
                ("message_start", {"type": "message_start",
                                   "message": {"id": "msg_mock", "usage": {"input_tokens": 12}}}),
                ("content_block_start", {"type": "content_block_start", "index": 0,
                                          "content_block": {"type": "text", "text": ""}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                          "delta": {"type": "text_delta", "text": "你好，"}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                          "delta": {"type": "text_delta", "text": "mock Claude。"}}),
                ("message_delta", {"type": "message_delta",
                                    "delta": {"stop_reason": "end_turn"},
                                    "usage": {"output_tokens": 6}}),
                ("message_stop", {"type": "message_stop"}),
            ]
            chunks = []
            for name, obj in events:
                chunks.append("event: " + name + "\n")
                chunks.append("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
            self._sse(chunks)
            return
        self.send_response(404)
        self.end_headers()


class TestProviderChatMock(ProtocolBase):
    """v0.4：用本地 mock HTTP 服务验证 OpenAI 兼容与 Anthropic 的完整 chat 链路。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mock_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _MockLLMHandler)
        cls.mock_httpd.requests = []
        cls.mock_thread = threading.Thread(target=cls.mock_httpd.serve_forever, daemon=True)
        cls.mock_thread.start()
        host, port = cls.mock_httpd.server_address
        cls.mock_base = "http://{}:{}".format(host, port)

    @classmethod
    def tearDownClass(cls):
        cls.mock_httpd.shutdown()
        cls.mock_httpd.server_close()
        super().tearDownClass()

    def setUp(self):
        self.mock_httpd.requests.clear()

    def _chat(self, provider, options=None, text="用一句话打个招呼。"):
        payload = {
            "mode": "explain_error",
            "text": text,
            "options": dict({"provider": provider, "api_key": "test-key",
                             "base_url": self.mock_base, "model": "mock-model-1",
                             "max_tokens": 128, "temperature": 0.2}, **(options or {})),
        }
        msgs = self.backend.request("chat", payload, timeout=120)
        done = msgs[-1]
        self.assertEqual(done.get("type"), "event")
        self.assertEqual(done.get("event"), "done")
        return done, list(self.mock_httpd.requests)

    def test_openai_compatible_chat(self):
        done, requests = self._chat("openai")
        self.assertIn("mock GPT", done.get("text") or "")
        self.assertFalse((done.get("lean") or {}).get("checked"))
        self.assertTrue(requests, "mock OpenAI 服务没有收到请求")
        last = requests[-1]
        self.assertIn("/chat/completions", last["path"])
        self.assertEqual(last["headers"].get("authorization"), "Bearer test-key")
        self.assertNotIn("thinking", last["body"], "非 DeepSeek 平台不应发送 thinking 字段")
        self.assertEqual(last["body"].get("model"), "mock-model-1")
        self.assertTrue(any(m.get("role") == "system" for m in last["body"].get("messages") or []))

    def test_prompt_append_reaches_openai_messages(self):
        """v0.5：general/fill 追加文本应进入发给平台的 system 消息。"""
        payload = {
            "mode": "fill_mechanical",
            "text": "你好",
            "context": {"file_name": "X.lean", "file_content": "",
                        "selection": "", "language_id": "lean4"},
            "options": {
                "provider": "openai", "api_key": "test-key", "base_url": self.mock_base,
                "model": "mock-model-1", "max_tokens": 128, "temperature": 0.2,
                "prompt_append": {
                    "general": "GENERAL_RULE_XYZ",
                    "fill_mechanical": "FILL_RULE_XYZ",
                    "explain_error": "EXPLAIN_RULE_XYZ",
                },
            },
        }
        msgs = self.backend.request("chat", payload, timeout=120)
        self.assertEqual(msgs[-1].get("event"), "done")
        last = self.mock_httpd.requests[-1]
        system_text = "\n".join(
            str(m.get("content") or "") for m in last["body"].get("messages") or []
            if m.get("role") == "system")
        self.assertIn("GENERAL_RULE_XYZ", system_text)
        self.assertIn("FILL_RULE_XYZ", system_text)
        self.assertNotIn("EXPLAIN_RULE_XYZ", system_text)

    def test_prompt_append_reaches_explain_mode(self):
        """v0.5：explain_error 模式应追加 general + explain 文本。"""
        payload = {
            "mode": "explain_error",
            "text": "你好",
            "options": {
                "provider": "openai", "api_key": "test-key", "base_url": self.mock_base,
                "model": "mock-model-1", "max_tokens": 128, "temperature": 0.2,
                "prompt_append": {
                    "general": "GENERAL_RULE_XYZ",
                    "fill_mechanical": "FILL_RULE_XYZ",
                    "explain_error": "EXPLAIN_RULE_XYZ",
                },
            },
        }
        msgs = self.backend.request("chat", payload, timeout=120)
        self.assertEqual(msgs[-1].get("event"), "done")
        last = self.mock_httpd.requests[-1]
        system_text = "\n".join(
            str(m.get("content") or "") for m in last["body"].get("messages") or []
            if m.get("role") == "system")
        self.assertIn("GENERAL_RULE_XYZ", system_text)
        self.assertIn("EXPLAIN_RULE_XYZ", system_text)
        self.assertNotIn("FILL_RULE_XYZ", system_text)

    def test_selection_only_context_never_leaks_full_file(self):
        """v0.6：选区模式只把选区发给模型，full_file_content 仅本地校验用。"""
        payload = {
            "mode": "explain_error",
            "text": "解释这里的错误",
            "context": {
                "file_path": "Select.lean",
                "file_name": "Select.lean",
                "language_id": "lean4",
                "file_content": "",
                "selection": "SELECTED_MARKER : 1 = 2 := by\n  rfl",
                "selection_only": True,
                "selection_start_line": 12,
                "selection_end_line": 13,
                "full_file_content": "FULL_FILE_SECRET_MARKER\nimport Mathlib\n",
                "cursor_line": 12,
                "diagnostics": [],
            },
            "options": {
                "provider": "openai", "api_key": "test-key", "base_url": self.mock_base,
                "model": "mock-model-1", "max_tokens": 128, "temperature": 0.2,
            },
        }
        msgs = self.backend.request("chat", payload, timeout=120)
        self.assertEqual(msgs[-1].get("event"), "done")
        last = self.mock_httpd.requests[-1]
        all_text = "\n".join(str(m.get("content") or "") for m in last["body"].get("messages") or [])
        self.assertIn("SELECTED_MARKER", all_text)
        self.assertNotIn("FULL_FILE_SECRET_MARKER", all_text, "full_file_content 绝不能发给模型")
        self.assertIn("12", all_text)
        self.assertIn("未选中", all_text)

    def test_english_prompt_language(self):
        """v0.9：language=en 应加载英文提示词并进入请求的 system 消息。"""
        payload = {
            "mode": "explain_error",
            "text": "Why does exact hx fail here?",
            "options": {
                "provider": "openai", "api_key": "test-key", "base_url": self.mock_base,
                "model": "mock-model-1", "max_tokens": 128, "temperature": 0.2,
                "language": "en",
            },
        }
        msgs = self.backend.request("chat", payload, timeout=120)
        done = msgs[-1]
        self.assertEqual(done.get("event"), "done")
        self.assertEqual(done.get("language"), "en")
        last = self.mock_httpd.requests[-1]
        system_text = "\n".join(
            str(m.get("content") or "") for m in last["body"].get("messages") or []
            if m.get("role") == "system")
        self.assertIn("Always reply in English", system_text)
        self.assertIn("Explain Lean Error", system_text)
        self.assertNotIn("你是", system_text, "英文模式不应加载中文提示词")
        self.assertNotIn("解释 Lean 报错", system_text)

    def test_anthropic_chat(self):
        done, requests = self._chat("anthropic")
        self.assertIn("mock Claude", done.get("text") or "")
        self.assertFalse((done.get("lean") or {}).get("checked"))
        self.assertTrue(requests, "mock Anthropic 服务没有收到请求")
        last = requests[-1]
        self.assertIn("/v1/messages", last["path"])
        self.assertEqual(last["headers"].get("x-api-key"), "test-key")
        self.assertTrue(last["headers"].get("anthropic-version"))
        body = last["body"]
        self.assertIsInstance(body.get("system"), str)
        self.assertIn("system", body)
        roles = [m.get("role") for m in body.get("messages") or []]
        self.assertNotIn("system", roles)
        self.assertIn("user", roles)


if __name__ == "__main__":
    unittest.main(verbosity=2)
