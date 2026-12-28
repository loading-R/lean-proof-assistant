#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""deepseek_client.py 单测（v0.4）：v0.3 兼容封装层。

v0.4 起真正的多平台实现与协议测试见 `test_llm_client.py`；本文件只验证
`deepseek_client` 作为兼容层仍保持 v0.3 的函数名 / 参数顺序 / 默认 DeepSeek 平台。
"""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
import deepseek_client  # noqa: E402
import llm_client  # noqa: E402


class TestDeepSeekCompat(unittest.TestCase):
    """兼容导出的名称与行为（固定 provider="deepseek"）。"""

    def test_error_and_cancel_aliases(self):
        self.assertIs(deepseek_client.DeepSeekError, llm_client.LLMError)
        self.assertIs(deepseek_client.RequestCancelled, llm_client.RequestCancelled)
        self.assertIs(deepseek_client.parse_sse_line, llm_client.parse_sse_line)
        self.assertIs(deepseek_client.display_name, llm_client.display_name)

    def test_constants(self):
        self.assertEqual(deepseek_client.DEFAULT_MODEL, "deepseek-flash")
        self.assertEqual(deepseek_client.DEFAULT_BASE_URL, "https://api.deepseek.com")
        self.assertEqual(deepseek_client.DEFAULT_THINKING, "disabled")

    def test_stream_chat_forwards_deepseek_provider(self):
        captured = {}

        def fake_stream(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            yield {"delta": "x"}
            yield {"usage": llm_client._empty_usage(), "finish_reason": "stop"}

        with mock.patch.object(llm_client, "stream_chat", side_effect=fake_stream):
            chunks = list(
                deepseek_client.stream_chat(
                    "sk-test", "https://api.example.com", "deepseek-flash",
                    [{"role": "user", "content": "hi"}],
                )
            )
        self.assertEqual([c["delta"] for c in chunks if "delta" in c], ["x"])
        self.assertEqual(captured["kwargs"]["provider"], "deepseek")
        self.assertEqual(captured["args"][0], "sk-test")
        self.assertEqual(captured["args"][1], "https://api.example.com")
        self.assertEqual(captured["args"][2], "deepseek-flash")

    def test_complete_chat_forwards_deepseek_provider(self):
        with mock.patch.object(
            llm_client, "complete_chat",
            return_value={"text": "ok", "usage": {}, "finish_reason": "stop"},
        ) as mocked:
            result = deepseek_client.complete_chat(
                "sk-test", "https://api.example.com", "m",
                [{"role": "user", "content": "hi"}],
            )
        self.assertEqual(result["text"], "ok")
        self.assertEqual(mocked.call_args.kwargs["provider"], "deepseek")

    def test_list_models_legacy_signature(self):
        payload = {"data": [{"id": "deepseek-flash"}]}
        with mock.patch.object(llm_client, "_get_json", return_value=payload):
            models = deepseek_client.list_models("sk-test", "https://api.example.com")
        self.assertEqual(models, [{"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash"}])

    def test_list_models_propagates_error(self):
        with mock.patch.object(
            llm_client, "_get_json",
            side_effect=llm_client.LLMError("网络错误", code="network"),
        ):
            with self.assertRaises(deepseek_client.DeepSeekError):
                deepseek_client.list_models("sk-test", "https://api.example.com")

    def test_fallback_models_returns_copy(self):
        models = deepseek_client.fallback_models()
        self.assertEqual(
            [item["id"] for item in models], ["deepseek-flash", "deepseek-v4-pro"]
        )
        models[0]["id"] = "changed"
        self.assertEqual(deepseek_client.fallback_models()[0]["id"], "deepseek-flash")
        self.assertEqual(config.FALLBACK_MODELS[0]["id"], "deepseek-flash")

    def test_build_body_and_error_passthrough(self):
        body = json.loads(
            deepseek_client._build_body("deepseek-flash", [], 0.3, 128, True).decode("utf-8")
        )
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertEqual(body["max_tokens"], 128)
        error = deepseek_client._error_from_http(401, b"{}")
        self.assertEqual(error.code, "auth")
        self.assertIn("DeepSeek", error.message)


if __name__ == "__main__":
    unittest.main()
