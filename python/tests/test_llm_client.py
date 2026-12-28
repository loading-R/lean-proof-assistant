#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""llm_client.py 单测（v0.4）：多平台协议适配、SSE 解析、错误映射、参数回退。

覆盖 PROTOCOL.md §16.3：
- OpenAI 兼容（deepseek/openai/gemini/custom）：`POST {base}/chat/completions`、
  Bearer、SSE `choices[0].delta.content`、finish_reason/usage；
  DeepSeek 才带 thinking.disabled；OpenAI 推理模型 max_completion_tokens +
  400 参数回退；
- Anthropic：`POST {base}/v1/messages`、x-api-key + anthropic-version、system
  合并、SSE message_start/content_block_delta/message_delta/message_stop；
- models 列表 / fallback / 错误映射；
- 传输层（重试、取消、SSE 容错）用 monkeypatch seam 测试，不发真实网络。

所有 HTTP 都是本地 mock 服务（http.server 线程），不联网、不用真实 Key。
"""

import http.server
import json
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import llm_client  # noqa: E402

OPENAI_KEY = "sk-openai-test"
ANTHROPIC_KEY = "sk-ant-test"


# ---------------------------------------------------------------------------
# 本地 mock HTTP 服务
# ---------------------------------------------------------------------------


class _MockRequestHandler(http.server.BaseHTTPRequestHandler):
    """把请求交给 MockApiServer.responder，由测试决定响应。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003 —— 静默，避免污染测试输出
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        record = {
            "method": self.command,
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": body,
        }
        owner = self.server.owner  # type: ignore[attr-defined]
        owner.requests.append(record)
        try:
            status, headers, payload = owner.responder(record)
        except Exception as exc:  # noqa: BLE001 —— mock 服务不能因测试回调异常而炸
            status = 500
            headers = {}
            payload = json.dumps({"error": {"message": str(exc)}})
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        headers = dict(headers or {})
        headers.setdefault("Content-Type", "application/json")
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):  # noqa: N802 —— BaseHTTPRequestHandler 约定
        self._handle()

    def do_POST(self):  # noqa: N802
        self._handle()


class MockApiServer:
    """127.0.0.1 随机端口的 mock LLM 平台（线程内 serve_forever）。"""

    def __init__(self, responder):
        self.requests = []
        self.responder = responder
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockRequestHandler)
        self._httpd.owner = self
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02},
            name="mock-llm", daemon=True,
        )
        self._thread.start()

    @property
    def port(self):
        return self._httpd.server_address[1]

    def url(self, path=""):
        return "http://127.0.0.1:{port}{path}".format(port=self.port, path=path)

    def close(self):
        try:
            self._httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._httpd.server_close()
        except Exception:  # noqa: BLE001
            pass


def openai_sse(texts, finish_reason="stop", usage=None):
    """构造 OpenAI 兼容 SSE 响应体（含 finish_reason / usage / [DONE]）。"""
    lines = []
    for text in texts:
        lines.append(
            "data: "
            + json.dumps({"choices": [{"delta": {"content": text}}]}, ensure_ascii=False)
            + "\n\n"
        )
    final = {"choices": [{"delta": {}, "finish_reason": finish_reason}]}
    if usage:
        final["usage"] = usage
    lines.append("data: " + json.dumps(final, ensure_ascii=False) + "\n\n")
    lines.append("data: [DONE]\n\n")
    return "".join(lines)


def anthropic_sse(texts, stop_reason="end_turn", input_tokens=9, output_tokens=5):
    """构造 Anthropic Messages SSE 响应体。"""
    def event(name, data):
        return "event: {name}\ndata: {data}\n\n".format(
            name=name, data=json.dumps(data, ensure_ascii=False)
        )

    events = [
        event("message_start", {
            "type": "message_start",
            "message": {
                "id": "msg_1", "type": "message", "role": "assistant", "content": [],
                "model": "claude-sonnet-4-5",
                "usage": {"input_tokens": input_tokens, "output_tokens": 1},
            },
        }),
        event("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        event("ping", {"type": "ping"}),
    ]
    for text in texts:
        events.append(event("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }))
    events.extend([
        event("content_block_stop", {"type": "content_block_stop", "index": 0}),
        event("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": output_tokens},
        }),
        event("message_stop", {"type": "message_stop"}),
    ])
    return "".join(events)


class _MockHttpCase(unittest.TestCase):
    """mock HTTP 服务 + 关闭重试退避等待。"""

    def setUp(self):
        self._orig_delay = llm_client.RETRY_DELAY
        llm_client.RETRY_DELAY = 0
        self.server = None

    def tearDown(self):
        llm_client.RETRY_DELAY = self._orig_delay
        if self.server is not None:
            self.server.close()

    def start_server(self, responder):
        self.server = MockApiServer(responder)
        return self.server


# ---------------------------------------------------------------------------
# OpenAI 兼容协议（mock HTTP）
# ---------------------------------------------------------------------------


class TestOpenAIProtocol(_MockHttpCase):
    """OpenAI 兼容平台：流式、非流式、models、参数。"""

    def test_openai_stream_deltas_usage_finish(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(
                ["你好", "，世界"], "stop",
                {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            )

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                OPENAI_KEY, server.url("/v1"), "gpt-4o",
                [{"role": "user", "content": "hi"}], provider="openai",
            )
        )
        deltas = [chunk["delta"] for chunk in chunks if "delta" in chunk]
        self.assertEqual(deltas, ["你好", "，世界"])
        self.assertEqual(chunks[-1]["usage"]["total_tokens"], 18)
        self.assertEqual(chunks[-1]["finish_reason"], "stop")

        request = server.requests[-1]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["headers"].get("authorization"), "Bearer " + OPENAI_KEY)
        body = json.loads(request["body"].decode("utf-8"))
        self.assertEqual(body["model"], "gpt-4o")
        self.assertTrue(body["stream"])
        self.assertEqual(body["max_tokens"], 8192)
        self.assertAlmostEqual(body["temperature"], 0.3)
        self.assertNotIn("thinking", body)  # 非 DeepSeek 平台不带 thinking

    def test_deepseek_sends_thinking_disabled(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(["ok"])

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                "sk-deepseek", server.url(""), "deepseek-flash",
                [{"role": "user", "content": "hi"}], provider="deepseek",
            )
        )
        self.assertEqual([chunk["delta"] for chunk in chunks if "delta" in chunk], ["ok"])
        request = server.requests[-1]
        self.assertEqual(request["path"], "/chat/completions")
        body = json.loads(request["body"].decode("utf-8"))
        self.assertEqual(body["thinking"], {"type": "disabled"})

    def test_gemini_compatible_base_path_and_no_thinking(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(["hi"])

        server = self.start_server(responder)
        list(
            llm_client.stream_chat(
                "sk-gemini", server.url("/v1beta/openai"), "gemini-2.5-flash",
                [{"role": "user", "content": "hi"}], provider="gemini",
            )
        )
        request = server.requests[-1]
        self.assertEqual(request["path"], "/v1beta/openai/chat/completions")
        self.assertNotIn("thinking", json.loads(request["body"].decode("utf-8")))

    def test_custom_provider_chat(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(["自定义"])

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                "sk-custom", server.url("/api"), "my-model",
                [{"role": "user", "content": "hi"}], provider="custom",
            )
        )
        self.assertEqual([c["delta"] for c in chunks if "delta" in c], ["自定义"])
        self.assertEqual(server.requests[-1]["path"], "/api/chat/completions")

    def test_complete_chat_openai(self):
        payload = {
            "choices": [{"message": {"content": "回答"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

        def responder(request):
            return 200, {}, json.dumps(payload)

        server = self.start_server(responder)
        result = llm_client.complete_chat(
            OPENAI_KEY, server.url("/v1"), "gpt-4o",
            [{"role": "user", "content": "hi"}], provider="openai",
        )
        self.assertEqual(result["text"], "回答")
        self.assertEqual(result["usage"]["total_tokens"], 5)
        self.assertEqual(result["finish_reason"], "stop")
        body = json.loads(server.requests[-1]["body"].decode("utf-8"))
        self.assertFalse(body["stream"])

    def test_finish_reason_length_is_exposed(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(
                ["写到一半"], "length"
            )

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                OPENAI_KEY, server.url("/v1"), "gpt-4o",
                [{"role": "user", "content": "hi"}], provider="openai",
            )
        )
        self.assertEqual(chunks[-1]["finish_reason"], "length")

    def test_list_models_openai(self):
        payload = {"data": [{"id": "gpt-4o"}, {"id": "o4-mini", "name": "o4-mini"}]}

        def responder(request):
            return 200, {}, json.dumps(payload)

        server = self.start_server(responder)
        result = llm_client.list_models("openai", OPENAI_KEY, server.url("/v1"))
        self.assertEqual(result["source"], "api")
        self.assertEqual(result["provider"], "openai")
        self.assertEqual(result["base_url"], server.url("/v1"))
        self.assertEqual([m["id"] for m in result["models"]], ["gpt-4o", "o4-mini"])
        self.assertEqual(result["models"][0]["name"], "gpt-4o")
        request = server.requests[-1]
        self.assertEqual(request["method"], "GET")
        self.assertEqual(request["path"], "/v1/models")
        self.assertEqual(request["headers"].get("authorization"), "Bearer " + OPENAI_KEY)

    def test_list_models_openai_failure_falls_back(self):
        def responder(request):
            return 401, {}, json.dumps({"error": {"message": "bad key"}})

        server = self.start_server(responder)
        result = llm_client.list_models("openai", OPENAI_KEY, server.url("/v1"))
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(
            [m["id"] for m in result["models"]],
            ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "o4-mini"],
        )
        self.assertIn("OpenAI", result["warning"])
        self.assertIn("API Key 无效", result["warning"])

    def test_list_models_without_key_falls_back_without_network(self):
        server = self.start_server(lambda request: (500, {}, "{}"))
        result = llm_client.list_models("deepseek", "", server.url(""))
        self.assertEqual(result["source"], "fallback")
        self.assertEqual([m["id"] for m in result["models"]], ["deepseek-flash", "deepseek-v4-pro"])
        self.assertIn("API Key", result["warning"])
        self.assertEqual(server.requests, [])

    def test_list_models_custom_without_base_url(self):
        result = llm_client.list_models("custom", "sk-x", "")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(result["models"], [])
        self.assertIn("Base URL", result["warning"])
        self.assertIn("自定义", result["warning"])

    def test_stream_http_error_mapping(self):
        def responder(request):
            return 401, {}, json.dumps({"error": {"message": "invalid key"}})

        server = self.start_server(responder)
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    OPENAI_KEY, server.url("/v1"), "gpt-4o",
                    [{"role": "user", "content": "hi"}], provider="openai",
                )
            )
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("API Key 无效", ctx.exception.message)
        self.assertIn("OpenAI", ctx.exception.message)
        self.assertEqual(len(server.requests), 1)  # 401 不重试

    def test_stream_retries_5xx_then_succeeds(self):
        calls = {"count": 0}

        def responder(request):
            calls["count"] += 1
            if calls["count"] < 3:
                return 503, {}, json.dumps({"error": {"message": "unavailable"}})
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(["恢复"])

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                OPENAI_KEY, server.url("/v1"), "gpt-4o",
                [{"role": "user", "content": "hi"}], provider="openai",
            )
        )
        self.assertEqual(calls["count"], 3)
        self.assertEqual([c["delta"] for c in chunks if "delta" in c], ["恢复"])

    def test_stream_429_maps_to_chinese_retry_message(self):
        def responder(request):
            return 429, {}, json.dumps({"error": {"message": "rate limit"}})

        server = self.start_server(responder)
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    OPENAI_KEY, server.url("/v1"), "gpt-4o",
                    [{"role": "user", "content": "hi"}], provider="openai",
                )
            )
        self.assertEqual(ctx.exception.code, "api")
        self.assertIn("请求过于频繁", ctx.exception.message)
        self.assertEqual(len(server.requests), 3)  # 429 也按可重试处理

    def test_network_error_is_readable(self):
        def responder(request):  # pragma: no cover —— 不会走到
            return 200, {}, "{}"

        server = self.start_server(responder)
        # 关掉 mock 服务制造连接失败
        server.close()
        self.server = None
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    OPENAI_KEY, "http://127.0.0.1:1/v1", "gpt-4o",
                    [{"role": "user", "content": "hi"}], provider="openai",
                )
            )
        self.assertEqual(ctx.exception.code, "network")
        self.assertIn("无法连接", ctx.exception.message)


class TestOpenAIReasoningFallback(_MockHttpCase):
    """OpenAI 推理模型：max_completion_tokens + 400 回退 max_tokens（一次）。"""

    def test_stream_reasoning_model_uses_max_completion_tokens(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(["推理"])

        server = self.start_server(responder)
        list(
            llm_client.stream_chat(
                OPENAI_KEY, server.url("/v1"), "o4-mini",
                [{"role": "user", "content": "hi"}], provider="openai",
            )
        )
        body = json.loads(server.requests[-1]["body"].decode("utf-8"))
        self.assertEqual(body["max_completion_tokens"], 8192)
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("temperature", body)

    def test_stream_400_falls_back_once_to_max_tokens(self):
        def responder(request):
            body = json.loads(request["body"].decode("utf-8"))
            if "max_completion_tokens" in body:
                return 400, {}, json.dumps(
                    {"error": {"message": "Unsupported parameter: max_completion_tokens"}}
                )
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(["回退成功"])

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                OPENAI_KEY, server.url("/v1"), "gpt-5-mini",
                [{"role": "user", "content": "hi"}], provider="openai",
            )
        )
        self.assertEqual([c["delta"] for c in chunks if "delta" in c], ["回退成功"])
        self.assertEqual(len(server.requests), 2)
        first = json.loads(server.requests[0]["body"].decode("utf-8"))
        second = json.loads(server.requests[1]["body"].decode("utf-8"))
        self.assertIn("max_completion_tokens", first)
        self.assertNotIn("max_completion_tokens", second)
        self.assertEqual(second["max_tokens"], 8192)
        self.assertIn("temperature", second)

    def test_complete_chat_400_falls_back_once(self):
        state = {"count": 0}

        def responder(request):
            state["count"] += 1
            body = json.loads(request["body"].decode("utf-8"))
            if "max_completion_tokens" in body:
                return 400, {}, json.dumps({"error": {"message": "bad param"}})
            return 200, {}, json.dumps({
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            })

        server = self.start_server(responder)
        result = llm_client.complete_chat(
            OPENAI_KEY, server.url("/v1"), "o3-mini",
            [{"role": "user", "content": "hi"}], provider="openai",
        )
        self.assertEqual(result["text"], "ok")
        self.assertEqual(state["count"], 2)

    def test_standard_model_no_reasoning_params(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, openai_sse(["普通"])

        server = self.start_server(responder)
        list(
            llm_client.stream_chat(
                OPENAI_KEY, server.url("/v1"), "gpt-4o",
                [{"role": "user", "content": "hi"}], provider="openai",
            )
        )
        body = json.loads(server.requests[-1]["body"].decode("utf-8"))
        self.assertNotIn("max_completion_tokens", body)
        self.assertEqual(body["max_tokens"], 8192)

    def test_reasoning_model_detection(self):
        for model in ("o1", "o1-mini", "o3-mini", "o4-mini", "gpt-5", "gpt-5-mini",
                      "openai/gpt-5.1"):
            self.assertTrue(
                llm_client._is_openai_reasoning_model(model), model
            )
        for model in ("gpt-4o", "deepseek-flash", "claude-sonnet-4-5", "gemini-2.5-pro", ""):
            self.assertFalse(
                llm_client._is_openai_reasoning_model(model), model
            )


# ---------------------------------------------------------------------------
# Anthropic Messages 协议（mock HTTP）
# ---------------------------------------------------------------------------


class TestAnthropicProtocol(_MockHttpCase):
    """Anthropic：端点 / 鉴权头 / system 合并 / SSE / models。"""

    MESSAGES = [
        {"role": "system", "content": "系统一"},
        {"role": "user", "content": "问题"},
        {"role": "system", "content": "系统二"},
        {"role": "assistant", "content": "上一轮回答"},
        {"role": "user", "content": "继续"},
    ]

    def test_anthropic_stream_system_merge_and_headers(self):
        def responder(request):
            self.last = request
            return 200, {"Content-Type": "text/event-stream"}, anthropic_sse(
                ["根因是", "类型不匹配"], "end_turn", input_tokens=12, output_tokens=8
            )

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                ANTHROPIC_KEY, server.url(""), "claude-sonnet-4-5",
                self.MESSAGES, provider="anthropic",
            )
        )
        deltas = [chunk["delta"] for chunk in chunks if "delta" in chunk]
        self.assertEqual(deltas, ["根因是", "类型不匹配"])
        self.assertEqual(chunks[-1]["finish_reason"], "stop")
        self.assertEqual(chunks[-1]["usage"]["prompt_tokens"], 12)
        self.assertEqual(chunks[-1]["usage"]["completion_tokens"], 8)
        self.assertEqual(chunks[-1]["usage"]["total_tokens"], 20)

        request = server.requests[-1]
        self.assertEqual(request["path"], "/v1/messages")
        self.assertEqual(request["headers"].get("x-api-key"), ANTHROPIC_KEY)
        self.assertEqual(request["headers"].get("anthropic-version"), "2023-06-01")
        self.assertNotIn("authorization", request["headers"])
        body = json.loads(request["body"].decode("utf-8"))
        self.assertEqual(body["system"], "系统一\n\n系统二")
        self.assertEqual(
            [message["role"] for message in body["messages"]],
            ["user", "assistant", "user"],
        )
        self.assertTrue(body["stream"])
        self.assertEqual(body["max_tokens"], 8192)
        self.assertIn("temperature", body)

    def test_anthropic_stop_reason_max_tokens_maps_to_length(self):
        def responder(request):
            return 200, {"Content-Type": "text/event-stream"}, anthropic_sse(
                ["截断"], "max_tokens", output_tokens=100
            )

        server = self.start_server(responder)
        chunks = list(
            llm_client.stream_chat(
                ANTHROPIC_KEY, server.url(""), "claude-sonnet-4-5",
                [{"role": "user", "content": "hi"}], provider="anthropic",
            )
        )
        self.assertEqual(chunks[-1]["finish_reason"], "length")

    def test_anthropic_stream_error_event(self):
        def responder(request):
            payload = (
                'event: error\ndata: {"type": "error", "error": '
                '{"type": "overloaded_error", "message": "Overloaded"}}\n\n'
            )
            return 200, {"Content-Type": "text/event-stream"}, payload

        server = self.start_server(responder)
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    ANTHROPIC_KEY, server.url(""), "claude-sonnet-4-5",
                    [{"role": "user", "content": "hi"}], provider="anthropic",
                )
            )
        self.assertEqual(ctx.exception.code, "api")
        self.assertIn("Anthropic", ctx.exception.message)
        self.assertIn("Overloaded", ctx.exception.message)

    def test_anthropic_http_error_label(self):
        def responder(request):
            return 401, {}, json.dumps(
                {"type": "error", "error": {"type": "authentication_error",
                                            "message": "invalid x-api-key"}}
            )

        server = self.start_server(responder)
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    ANTHROPIC_KEY, server.url(""), "claude-sonnet-4-5",
                    [{"role": "user", "content": "hi"}], provider="anthropic",
                )
            )
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("Anthropic", ctx.exception.message)
        self.assertIn("API Key 无效", ctx.exception.message)

    def test_anthropic_complete_chat(self):
        payload = {
            "content": [
                {"type": "thinking", "thinking": "内部思考"},
                {"type": "text", "text": "回答正文"},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 4, "output_tokens": 6},
        }

        def responder(request):
            return 200, {}, json.dumps(payload)

        server = self.start_server(responder)
        result = llm_client.complete_chat(
            ANTHROPIC_KEY, server.url(""), "claude-sonnet-4-5",
            [{"role": "user", "content": "hi"}], provider="anthropic",
        )
        self.assertEqual(result["text"], "回答正文")
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(result["usage"]["prompt_tokens"], 4)
        self.assertEqual(result["usage"]["completion_tokens"], 6)
        body = json.loads(server.requests[-1]["body"].decode("utf-8"))
        self.assertFalse(body["stream"])

    def test_list_models_anthropic(self):
        payload = {
            "data": [
                {"type": "model", "id": "claude-sonnet-4-5",
                 "display_name": "Claude Sonnet 4.5"},
                {"type": "model", "id": "claude-opus-4-1",
                 "display_name": "Claude Opus 4.1"},
            ],
            "has_more": False,
        }

        def responder(request):
            return 200, {}, json.dumps(payload)

        server = self.start_server(responder)
        result = llm_client.list_models("anthropic", ANTHROPIC_KEY, server.url(""))
        self.assertEqual(result["source"], "api")
        self.assertEqual(
            [(m["id"], m["name"]) for m in result["models"]],
            [
                ("claude-sonnet-4-5", "Claude Sonnet 4.5"),
                ("claude-opus-4-1", "Claude Opus 4.1"),
            ],
        )
        request = server.requests[-1]
        self.assertEqual(request["path"], "/v1/models")
        self.assertEqual(request["headers"].get("x-api-key"), ANTHROPIC_KEY)
        self.assertEqual(request["headers"].get("anthropic-version"), "2023-06-01")

    def test_list_models_anthropic_failure_falls_back(self):
        def responder(request):
            return 500, {}, json.dumps({"error": {"message": "overloaded"}})

        server = self.start_server(responder)
        result = llm_client.list_models("anthropic", ANTHROPIC_KEY, server.url(""))
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(
            [m["id"] for m in result["models"]],
            ["claude-sonnet-4-5", "claude-opus-4-1", "claude-haiku-4-5"],
        )
        self.assertIn("claude", json.dumps(result["models"]).lower())
        self.assertIn("Anthropic", result["warning"])

    def test_anthropic_split_messages_merges_consecutive_roles(self):
        system_text, messages = llm_client._split_anthropic_messages([
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a1"},
            {"role": "tool", "content": "tool-result"},
        ])
        self.assertEqual(system_text, "s")
        self.assertEqual(
            messages,
            [
                {"role": "user", "content": "u1\n\nu2"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "tool-result"},
            ],
        )


# ---------------------------------------------------------------------------
# 传输层 / SSE / 参数构造（monkeypatch seam，不发网络）
# ---------------------------------------------------------------------------


class FakeStreamResponse:
    """模拟 `_open_stream_request` 的返回值。"""

    def __init__(self, lines):
        self.lines = iter(lines)
        self.closed = False

    def close(self):
        self.closed = True


def _sse_ok_lines():
    return [
        "data: {\"choices\":[{\"delta\":{\"content\":\"你好\"}}]}\n",
        "\n",
        ": keep-alive\n",
        "data: 这不是 JSON\n",
        "data: {\"choices\":[{\"delta\":{\"content\":\"，世界\"}}]}\n",
        "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}],"
        "\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":7,\"total_tokens\":18}}\n",
        "data: [DONE]\n",
    ]


class TestSseParsing(unittest.TestCase):
    """SSE 单行解析（两种协议共用）。"""

    def test_parse_cases(self):
        self.assertEqual(llm_client.parse_sse_line(""), (False, None))
        self.assertEqual(llm_client.parse_sse_line(": comment"), (False, None))
        self.assertEqual(llm_client.parse_sse_line("event: x"), (False, None))
        self.assertEqual(llm_client.parse_sse_line("data: "), (False, None))
        self.assertEqual(llm_client.parse_sse_line("data: [DONE]"), (True, None))
        self.assertEqual(llm_client.parse_sse_line("data: {bad json"), (False, None))

        done, chunk = llm_client.parse_sse_line(
            'data: {"choices":[{"delta":{"content":"x"}}]}'
        )
        self.assertFalse(done)
        self.assertEqual(chunk["choices"][0]["delta"]["content"], "x")

    def test_parse_ignores_reasoning_content(self):
        done, chunk = llm_client.parse_sse_line(
            'data: {"choices":[{"delta":{"reasoning_content":"思考"}}]}'
        )
        self.assertFalse(done)
        self.assertNotIn("content", chunk["choices"][0]["delta"])


class TestStreamChatSeams(unittest.TestCase):
    """stream_chat：流式拼接 / 重试 / 取消 / 错误映射（seam 替换）。"""

    def setUp(self):
        self._orig_delay = llm_client.RETRY_DELAY
        llm_client.RETRY_DELAY = 0
        self.messages = [{"role": "user", "content": "hi"}]

    def tearDown(self):
        llm_client.RETRY_DELAY = self._orig_delay

    def test_stream_deltas_and_usage(self):
        fake = FakeStreamResponse(_sse_ok_lines())
        with mock.patch.object(llm_client, "_open_stream_request", return_value=fake):
            chunks = list(
                llm_client.stream_chat(
                    "sk-test", "https://api.example.com", "deepseek-flash",
                    self.messages, provider="deepseek",
                )
            )
        deltas = [chunk["delta"] for chunk in chunks if "delta" in chunk]
        self.assertEqual(deltas, ["你好", "，世界"])
        self.assertTrue(fake.closed)
        self.assertEqual(chunks[-1]["usage"]["total_tokens"], 18)
        self.assertEqual(chunks[-1]["finish_reason"], "stop")

    def test_stream_finish_reason_keeps_last_non_empty(self):
        lines = [
            'data: {"choices":[{"delta":{"content":"a"},"finish_reason":null}]}\n',
            'data: {"choices":[{"delta":{"content":"b"},"finish_reason":"stop"}]}\n',
            "data: [DONE]\n",
        ]
        fake = FakeStreamResponse(lines)
        with mock.patch.object(llm_client, "_open_stream_request", return_value=fake):
            chunks = list(
                llm_client.stream_chat(
                    "sk-test", "https://api.example.com", "m", self.messages,
                )
            )
        self.assertEqual(chunks[-1]["finish_reason"], "stop")

    def test_stream_auth_error_not_retried(self):
        calls = {"count": 0}

        def unauthorized(*args, **kwargs):
            calls["count"] += 1
            raise llm_client.LLMError(
                "API Key 无效或无权限，请在面板中重新填写", code="auth", status=401
            )

        with mock.patch.object(llm_client, "_open_stream_request", side_effect=unauthorized):
            with self.assertRaises(llm_client.LLMError) as ctx:
                list(
                    llm_client.stream_chat(
                        "sk-test", "https://api.example.com", "m", self.messages
                    )
                )
        self.assertEqual(ctx.exception.code, "auth")
        self.assertEqual(calls["count"], 1)

    def test_stream_gives_up_after_max_retries(self):
        calls = {"count": 0}

        def always_500(*args, **kwargs):
            calls["count"] += 1
            raise llm_client.LLMError(
                "服务暂时不可用", code="api", status=500, retryable=True
            )

        with mock.patch.object(llm_client, "_open_stream_request", side_effect=always_500):
            with self.assertRaises(llm_client.LLMError):
                list(
                    llm_client.stream_chat(
                        "sk-test", "https://api.example.com", "m", self.messages
                    )
                )
        self.assertEqual(calls["count"], 3)  # 首次 + 2 次重试

    def test_stream_cancel_before_start(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(llm_client.RequestCancelled):
            list(
                llm_client.stream_chat(
                    "sk-test", "https://api.example.com", "m", self.messages,
                    cancel_event=cancel,
                )
            )

    def test_stream_cancel_midway(self):
        cancel = threading.Event()

        def lines():
            yield 'data: {"choices":[{"delta":{"content":"第一段"}}]}\n'
            cancel.set()
            yield 'data: {"choices":[{"delta":{"content":"不应出现"}}]}\n'
            yield "data: [DONE]\n"

        fake = FakeStreamResponse(lines())
        with mock.patch.object(llm_client, "_open_stream_request", return_value=fake):
            chunks = []
            with self.assertRaises(llm_client.RequestCancelled):
                for chunk in llm_client.stream_chat(
                    "sk-test", "https://api.example.com", "m", self.messages,
                    cancel_event=cancel,
                ):
                    chunks.append(chunk)
        self.assertEqual([c["delta"] for c in chunks if "delta" in c], ["第一段"])

    def test_stream_missing_api_key(self):
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(llm_client.stream_chat("", "https://api.example.com", "m", self.messages))
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("DeepSeek", ctx.exception.message)

    def test_missing_api_key_message_uses_provider_label(self):
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    "", "https://api.anthropic.com", "claude-sonnet-4-5",
                    self.messages, provider="anthropic",
                )
            )
        self.assertEqual(ctx.exception.code, "auth")
        self.assertIn("Anthropic", ctx.exception.message)
        self.assertIn("ANTHROPIC_API_KEY", ctx.exception.message)

    def test_stream_invalid_base_url(self):
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    "sk-test", "not-a-url", "m", self.messages
                )
            )
        self.assertEqual(ctx.exception.code, "bad_request")

    def test_custom_without_base_url_is_chinese_error(self):
        with self.assertRaises(llm_client.LLMError) as ctx:
            list(
                llm_client.stream_chat(
                    "sk-test", "", "m", self.messages, provider="custom"
                )
            )
        self.assertEqual(ctx.exception.code, "bad_request")
        self.assertIn("Base URL", ctx.exception.message)
        self.assertIn("自定义", ctx.exception.message)

    def test_reasoning_content_counted_not_used_as_text(self):
        lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"思考中……"}}]}\n',
            'data: {"choices":[{"delta":{"content":"正文"}}]}\n',
            'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":9,'
            '"total_tokens":14,"completion_tokens_details":{"reasoning_tokens":6}}}\n',
            "data: [DONE]\n",
        ]
        fake = FakeStreamResponse(lines)
        with mock.patch.object(llm_client, "_open_stream_request", return_value=fake):
            chunks = list(
                llm_client.stream_chat(
                    "sk-test", "https://api.example.com", "deepseek-flash",
                    self.messages,
                )
            )
        deltas = [chunk["delta"] for chunk in chunks if "delta" in chunk]
        self.assertEqual(deltas, ["正文"])
        self.assertEqual(chunks[-1]["usage"]["reasoning_tokens"], 6)


class TestCompleteChatSeams(unittest.TestCase):
    """complete_chat（seam 替换）。"""

    def setUp(self):
        self._orig_delay = llm_client.RETRY_DELAY
        llm_client.RETRY_DELAY = 0
        self.messages = [{"role": "user", "content": "hi"}]

    def tearDown(self):
        llm_client.RETRY_DELAY = self._orig_delay

    def test_complete_chat_returns_text_and_usage(self):
        payload = {
            "choices": [{"message": {"content": "回答"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }
        with mock.patch.object(llm_client, "_post_json", return_value=payload) as mocked:
            result = llm_client.complete_chat(
                "sk-test", "https://api.example.com", "deepseek-flash", self.messages
            )
        self.assertEqual(result["text"], "回答")
        self.assertEqual(result["usage"]["total_tokens"], 5)
        self.assertEqual(result["finish_reason"], "")
        body = json.loads(mocked.call_args.args[2].decode("utf-8"))
        self.assertFalse(body["stream"])
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["thinking"], {"type": "disabled"})

    def test_complete_chat_returns_finish_reason(self):
        payload = {
            "choices": [{"message": {"content": "截断的回答"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }
        with mock.patch.object(llm_client, "_post_json", return_value=payload):
            result = llm_client.complete_chat(
                "sk-test", "https://api.example.com", "deepseek-flash", self.messages
            )
        self.assertEqual(result["text"], "截断的回答")
        self.assertEqual(result["finish_reason"], "length")

    def test_complete_chat_retries_then_fails(self):
        calls = {"count": 0}

        def always_network(*args, **kwargs):
            calls["count"] += 1
            raise llm_client.LLMError("无法连接", code="network", retryable=True)

        with mock.patch.object(llm_client, "_post_json", side_effect=always_network):
            with self.assertRaises(llm_client.LLMError):
                llm_client.complete_chat(
                    "sk-test", "https://api.example.com", "m", self.messages
                )
        self.assertEqual(calls["count"], 3)


class TestBodyBuilding(unittest.TestCase):
    """请求体构造：thinking 开关 / 协议分派。"""

    def test_build_body_default_disables_thinking(self):
        body = json.loads(
            llm_client._build_body("deepseek-flash", [], 0.3, 256, True).decode("utf-8")
        )
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["max_tokens"], 256)
        self.assertEqual(body["temperature"], 0.3)

    def test_build_body_auto_omits_thinking(self):
        body = json.loads(
            llm_client._build_body(
                "deepseek-flash", [], 0.3, 256, False, thinking="auto"
            ).decode("utf-8")
        )
        self.assertNotIn("thinking", body)

    def test_build_body_other_provider_never_sends_thinking(self):
        for provider in ("openai", "gemini", "custom"):
            body = json.loads(
                llm_client._build_body(
                    "some-model", [], 0.3, 256, True, provider=provider
                ).decode("utf-8")
            )
            self.assertNotIn("thinking", body, provider)

    def test_build_body_anthropic_merges_system(self):
        body = json.loads(
            llm_client._build_body(
                "claude-sonnet-4-5",
                [
                    {"role": "system", "content": "a"},
                    {"role": "system", "content": "b"},
                    {"role": "user", "content": "u"},
                ],
                0.3, 512, True, provider="anthropic",
            ).decode("utf-8")
        )
        self.assertEqual(body["system"], "a\n\nb")
        self.assertEqual(body["messages"], [{"role": "user", "content": "u"}])
        self.assertEqual(body["max_tokens"], 512)

    def test_normalize_thinking(self):
        self.assertEqual(llm_client.normalize_thinking(None), "disabled")
        self.assertEqual(llm_client.normalize_thinking(""), "disabled")
        self.assertEqual(llm_client.normalize_thinking("disabled"), "disabled")
        self.assertEqual(llm_client.normalize_thinking("auto"), "auto")
        self.assertEqual(llm_client.normalize_thinking("enabled"), "auto")
        self.assertEqual(llm_client.normalize_thinking("AUTO"), "auto")


class TestErrorsAndModelsHelpers(unittest.TestCase):
    """错误映射 / 模型列表解析 / fallback / 展示名。"""

    def test_error_from_http_mapping(self):
        error_401 = llm_client._error_from_http(401, b'{"error":{"message":"bad key"}}')
        self.assertEqual(error_401.code, "auth")
        self.assertIn("API Key 无效", error_401.message)
        self.assertFalse(error_401.retryable)

        error_429 = llm_client._error_from_http(429, b"{}")
        self.assertEqual(error_429.code, "api")
        self.assertIn("请求过于频繁", error_429.message)

        error_500 = llm_client._error_from_http(500, b"{}")
        self.assertTrue(error_500.retryable)
        self.assertIn("DeepSeek", error_500.message)

        error_500_anthropic = llm_client._error_from_http(
            500, b"{}", provider="anthropic"
        )
        self.assertIn("Anthropic", error_500_anthropic.message)

        error_400 = llm_client._error_from_http(400, b'{"error":{"message":"bad request"}}')
        self.assertEqual(error_400.code, "bad_request")
        self.assertIn("bad request", error_400.message)

    def test_parse_models_payload_openai(self):
        models = llm_client._parse_models_payload(
            {"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"},
                      {"id": ""}]},
            "deepseek",
        )
        self.assertEqual(
            models,
            [
                {"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash"},
                {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro"},
            ],
        )

    def test_parse_models_payload_anthropic_display_name(self):
        models = llm_client._parse_models_payload(
            {"data": [{"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"}]},
            "anthropic",
        )
        self.assertEqual(models, [{"id": "claude-sonnet-4-5", "name": "Claude Sonnet 4.5"}])

    def test_parse_models_payload_bad_shape(self):
        self.assertEqual(llm_client._parse_models_payload(None, "openai"), [])
        self.assertEqual(llm_client._parse_models_payload({"data": "x"}, "openai"), [])

    def test_list_models_api_propagates_error(self):
        with mock.patch.object(
            llm_client, "_get_json",
            side_effect=llm_client.LLMError("网络错误", code="network"),
        ):
            with self.assertRaises(llm_client.LLMError):
                llm_client.list_models_api(
                    "sk-test", "https://api.example.com", provider="deepseek"
                )

    def test_fallback_models(self):
        models = llm_client.fallback_models()
        self.assertEqual([item["id"] for item in models], ["deepseek-flash", "deepseek-v4-pro"])
        models[0]["id"] = "changed"
        self.assertEqual(
            llm_client.fallback_models()[0]["id"], "deepseek-flash"
        )
        self.assertEqual(
            [item["id"] for item in llm_client.fallback_models("anthropic")],
            ["claude-sonnet-4-5", "claude-opus-4-1", "claude-haiku-4-5"],
        )
        self.assertEqual(llm_client.fallback_models("custom"), [])

    def test_models_fallback_result_shape(self):
        result = llm_client.models_fallback_result(
            "deepseek", "https://api.deepseek.com/", "警告"
        )
        self.assertEqual(result["provider"], "deepseek")
        self.assertEqual(result["source"], "fallback")
        self.assertEqual(result["base_url"], "https://api.deepseek.com")
        self.assertEqual(result["warning"], "警告")

    def test_display_name(self):
        self.assertEqual(llm_client.display_name("deepseek-flash"), "DeepSeek-V4.1-Flash")
        self.assertEqual(llm_client.display_name("unknown-model"), "unknown-model")
        self.assertEqual(llm_client.display_name(""), "")

    def test_deepseek_error_alias(self):
        self.assertIs(llm_client.DeepSeekError, llm_client.LLMError)


if __name__ == "__main__":
    unittest.main()
