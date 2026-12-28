#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""config.py 单测：.env 容错解析与 API Key / Base URL / 模型优先级。"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

# 让 `python3 -m unittest discover -s python/tests` 能 import 后端模块
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402


class TestParseEnvText(unittest.TestCase):
    """`.env` 文本解析的容错性。"""

    def test_basic_spaces_and_no_trailing_newline(self):
        text = "Deepseek_api = sk-abcdef"
        parsed = config.parse_env_text(text)
        self.assertEqual(parsed["Deepseek_api"], "sk-abcdef")

    def test_bom_crlf_comments_export_quotes(self):
        text = (
            "\ufeffDeepseek_api = sk-abc\r\n"
            "# 这是一行注释\r\n"
            "  # 缩进注释\r\n"
            "export OTHER = hello\r\n"
            'QUOTED = "a b c"\r\n'
            "SINGLE = 'x y'\r\n"
            "INLINE = value # 行内注释\r\n"
            "NOEQUAL\r\n"
            "\r\n"
        )
        parsed = config.parse_env_text(text)
        self.assertEqual(parsed["Deepseek_api"], "sk-abc")
        self.assertEqual(parsed["OTHER"], "hello")
        self.assertEqual(parsed["QUOTED"], "a b c")
        self.assertEqual(parsed["SINGLE"], "x y")
        self.assertEqual(parsed["INLINE"], "value")
        self.assertNotIn("NOEQUAL", parsed)

    def test_empty_and_missing_file(self):
        self.assertEqual(config.parse_env_text(""), {})
        self.assertEqual(config.parse_env_text(None), {})
        self.assertEqual(config.load_env_file("/nonexistent/path/.env"), {})


class TestResolve(unittest.TestCase):
    """API Key / Base URL / 模型的解析优先级。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="config_test_")
        with open(os.path.join(self.root, ".env"), "w", encoding="utf-8") as fp:
            fp.write("Deepseek_api = sk-from-dotenv\nSECOND = ignored\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_api_key_priority_explicit_then_env_then_dotenv(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-from-env"}, clear=False):
            self.assertEqual(
                config.resolve_api_key(self.root, "sk-explicit"), "sk-explicit"
            )
            self.assertEqual(config.resolve_api_key(self.root, ""), "sk-from-env")
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
            self.assertEqual(config.resolve_api_key(self.root, ""), "sk-from-dotenv")
            self.assertEqual(config.resolve_api_key(self.root, "  "), "sk-from-dotenv")
        # 没有 .env 且没有环境变量时为空
        other_root = tempfile.mkdtemp(prefix="config_test_empty_")
        try:
            with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}, clear=False):
                self.assertEqual(config.resolve_api_key(other_root, ""), "")
                self.assertEqual(config.api_key_source(other_root), "none")
                self.assertEqual(config.api_key_source(self.root), "dotenv")
        finally:
            shutil.rmtree(other_root, ignore_errors=True)

    def test_base_url_priority_and_trailing_slash(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_BASE_URL": ""}, clear=False):
            self.assertEqual(
                config.resolve_base_url(self.root, "https://example.com/v1/"),
                "https://example.com/v1",
            )
            self.assertEqual(config.resolve_base_url(self.root, ""), config.DEFAULT_BASE_URL)
        with mock.patch.dict(
            os.environ, {"DEEPSEEK_BASE_URL": "https://env.example.com/"}, clear=False
        ):
            self.assertEqual(
                config.resolve_base_url(self.root, ""), "https://env.example.com"
            )

    def test_resolve_model(self):
        self.assertEqual(config.resolve_model(""), config.DEFAULT_MODEL)
        self.assertEqual(config.resolve_model("deepseek-v4-pro"), "deepseek-v4-pro")

    def test_mask_key_never_full(self):
        self.assertEqual(config.mask_key(""), "")
        self.assertEqual(config.mask_key("short"), "***")
        masked = config.mask_key("sk-1234567890abcdef")
        self.assertEqual(masked, "sk-123...")
        self.assertNotIn("4567890", masked)

    def test_fallback_models_shape(self):
        models = config.FALLBACK_MODELS
        self.assertEqual(len(models), 2)
        for item in models:
            self.assertIn("id", item)
            self.assertIn("name", item)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# v0.4：多平台 Key / Base URL 解析（PROTOCOL.md §16.1）
# ---------------------------------------------------------------------------

# 所有平台相关环境变量：测试里统一清空，保证结果只由用例设置决定
_PROVIDER_ENV_VARS = (
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "LEAN_COACH_API_KEY",
    "DEEPSEEK_BASE_URL",
    "OPENAI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "GEMINI_BASE_URL",
    "GOOGLE_BASE_URL",
    "LEAN_COACH_BASE_URL",
)


def _clean_env(**values):
    """清空所有平台环境变量后再写入指定值（不 clear=True，保留 PATH 等）。"""
    env = {name: "" for name in _PROVIDER_ENV_VARS}
    env.update(values)
    return mock.patch.dict(os.environ, env, clear=False)


class TestProviderResolve(unittest.TestCase):
    """v0.4：Key / Base URL 按 provider 解析的优先级（§16.1）。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="config_provider_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_env(self, text):
        with open(os.path.join(self.root, ".env"), "w", encoding="utf-8") as fp:
            fp.write(text)

    # ---- API Key ----

    def test_deepseek_key_priority_request_env_dotenv(self):
        self._write_env("Deepseek_api = sk-dotenv\n")
        with _clean_env(DEEPSEEK_API_KEY="sk-env"):
            self.assertEqual(
                config.resolve_api_key(self.root, "sk-request", "deepseek"), "sk-request"
            )
            self.assertEqual(
                config.resolve_api_key(self.root, "", "deepseek"), "sk-env"
            )
        with _clean_env():
            self.assertEqual(
                config.resolve_api_key(self.root, "", "deepseek"), "sk-dotenv"
            )

    def test_openai_key_from_env_and_dotenv(self):
        self._write_env("OPENAI_API_KEY = sk-openai-dotenv\n")
        with _clean_env(OPENAI_API_KEY="sk-openai-env"):
            self.assertEqual(
                config.resolve_api_key(self.root, "", "openai"), "sk-openai-env"
            )
        with _clean_env():
            self.assertEqual(
                config.resolve_api_key(self.root, "", "openai"), "sk-openai-dotenv"
            )
            # 别名匹配：GPT_API_KEY 也算 OpenAI
            self._write_env("GPT_API_KEY = sk-gpt\n")
            self.assertEqual(config.resolve_api_key(self.root, "", "openai"), "sk-gpt")

    def test_anthropic_key_from_dotenv_alias(self):
        self._write_env("CLAUDE_API_KEY = sk-claude\n")
        with _clean_env():
            self.assertEqual(
                config.resolve_api_key(self.root, "", "anthropic"), "sk-claude"
            )
        with _clean_env(ANTHROPIC_API_KEY="sk-anthropic-env"):
            self.assertEqual(
                config.resolve_api_key(self.root, "", "anthropic"), "sk-anthropic-env"
            )

    def test_gemini_key_env_and_google_alias(self):
        with _clean_env(GOOGLE_API_KEY="sk-google-env"):
            self.assertEqual(
                config.resolve_api_key(self.root, "", "gemini"), "sk-google-env"
            )
        with _clean_env(GEMINI_API_KEY="sk-gemini-env", GOOGLE_API_KEY="sk-google-env"):
            # 环境变量按注册表顺序：GEMINI_API_KEY 优先
            self.assertEqual(
                config.resolve_api_key(self.root, "", "gemini"), "sk-gemini-env"
            )
        with _clean_env():
            self._write_env("GOOGLE_API_KEY = sk-google-dotenv\n")
            self.assertEqual(
                config.resolve_api_key(self.root, "", "gemini"), "sk-google-dotenv"
            )

    def test_dotenv_keys_do_not_leak_across_providers(self):
        self._write_env("OPENAI_API_KEY = sk-openai\nANTHROPIC_API_KEY = sk-anthropic\n")
        with _clean_env():
            self.assertEqual(config.resolve_api_key(self.root, "", "deepseek"), "")
            self.assertEqual(config.resolve_api_key(self.root, "", "openai"), "sk-openai")
            self.assertEqual(
                config.resolve_api_key(self.root, "", "anthropic"), "sk-anthropic"
            )

    def test_global_lean_coach_key_last(self):
        with _clean_env(LEAN_COACH_API_KEY="sk-global"):
            self.assertEqual(config.resolve_api_key(self.root, "", "deepseek"), "sk-global")
            self.assertEqual(config.resolve_api_key(self.root, "", "custom"), "sk-global")
        # 请求 key 永远最优先
        with _clean_env(LEAN_COACH_API_KEY="sk-global"):
            self.assertEqual(
                config.resolve_api_key(self.root, "sk-request", "custom"), "sk-request"
            )

    def test_custom_key_from_dotenv(self):
        self._write_env("LEAN_COACH_API_KEY = sk-custom\n")
        with _clean_env():
            self.assertEqual(config.resolve_api_key(self.root, "", "custom"), "sk-custom")

    def test_api_key_source_labels(self):
        self._write_env("Deepseek_api = sk-dotenv\n")
        with _clean_env():
            self.assertEqual(config.api_key_source(self.root), "dotenv")
            self.assertEqual(config.api_key_source(self.root, "sk-req"), "request")
        with _clean_env(DEEPSEEK_API_KEY="sk-env"):
            self.assertEqual(config.api_key_source(self.root), "env")
        with _clean_env(LEAN_COACH_API_KEY="sk-global"):
            empty_root = tempfile.mkdtemp(prefix="config_provider_empty_")
            try:
                # custom 的 LEAN_COACH_API_KEY 是它自己的平台环境变量（env）；
                # 对其它平台才是最后的全局兜底（global）
                self.assertEqual(
                    config.api_key_source(empty_root, "", "custom"), "env"
                )
                self.assertEqual(config.api_key_source(empty_root, "", "deepseek"), "global")
            finally:
                shutil.rmtree(empty_root, ignore_errors=True)

    # ---- Base URL ----

    def test_base_url_provider_defaults(self):
        with _clean_env():
            self.assertEqual(
                config.resolve_base_url(self.root, "", "deepseek"),
                "https://api.deepseek.com",
            )
            self.assertEqual(
                config.resolve_base_url(self.root, "", "openai"),
                "https://api.openai.com/v1",
            )
            self.assertEqual(
                config.resolve_base_url(self.root, "", "anthropic"),
                "https://api.anthropic.com",
            )
            self.assertEqual(
                config.resolve_base_url(self.root, "", "gemini"),
                "https://generativelanguage.googleapis.com/v1beta/openai",
            )

    def test_base_url_request_and_env_override(self):
        with _clean_env(OPENAI_BASE_URL="https://proxy.example.com/v1/"):
            self.assertEqual(
                config.resolve_base_url(self.root, "", "openai"),
                "https://proxy.example.com/v1",
            )
            self.assertEqual(
                config.resolve_base_url(self.root, "https://request.example.com/", "openai"),
                "https://request.example.com",
            )

    def test_base_url_from_dotenv_provider_alias(self):
        self._write_env("DEEPSEEK_BASE_URL = https://legacy.example.com/\n")
        with _clean_env():
            self.assertEqual(
                config.resolve_base_url(self.root, "", "deepseek"),
                "https://legacy.example.com",
            )

    def test_custom_requires_base_url_with_chinese_error(self):
        with _clean_env():
            with self.assertRaises(config.ConfigError) as ctx:
                config.resolve_base_url(self.root, "", "custom")
            self.assertIn("Base URL", str(ctx.exception))
            self.assertIn("自定义", str(ctx.exception))
            self.assertEqual(
                config.resolve_base_url(self.root, "https://api.example.com/v1/", "custom"),
                "https://api.example.com/v1",
            )

    def test_unknown_provider_falls_back_to_deepseek(self):
        with _clean_env():
            self.assertEqual(
                config.resolve_base_url(self.root, "", "no-such-provider"),
                "https://api.deepseek.com",
            )
            self.assertEqual(
                config.resolve_model("", "no-such-provider"), "deepseek-flash"
            )

    # ---- 模型 ----

    def test_resolve_model_per_provider(self):
        self.assertEqual(config.resolve_model("", "deepseek"), "deepseek-flash")
        self.assertEqual(config.resolve_model("custom-model", "deepseek"), "custom-model")
        self.assertEqual(config.resolve_model("", "anthropic"), "claude-sonnet-4-5")
        self.assertEqual(config.resolve_model("", "openai"), "gpt-4o")
        self.assertEqual(config.resolve_model("", "custom"), "")
