#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""providers.py 单测（v0.4 / v0.6）：平台注册表 / 规范化 / fallback 模型预设。

对应 PROTOCOL.md §16.1 / §18.2：Python 是平台注册表的唯一数据源；
v0.6 新增第 6 个平台 codex（Codex 订阅，无需 API Key / Base URL）。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import providers  # noqa: E402

EXPECTED_IDS = ["deepseek", "openai", "anthropic", "gemini", "custom", "codex"]


class TestRegistry(unittest.TestCase):
    """注册表内容与公开字段。"""

    def test_default_provider_is_deepseek(self):
        self.assertEqual(providers.DEFAULT_PROVIDER, "deepseek")

    def test_six_providers_in_order(self):
        items = providers.list_providers()
        self.assertEqual([item["id"] for item in items], EXPECTED_IDS)

    def test_public_fields(self):
        for item in providers.list_providers():
            for key in (
                "id", "label", "protocol", "default_base_url",
                "requires_base_url", "requires_key", "models", "display", "env",
            ):
                self.assertIn(key, item, "平台 {0} 缺少字段 {1}".format(item.get("id"), key))
            self.assertIn(item["protocol"], ("openai", "anthropic", "codex"))
            self.assertIsInstance(item["requires_key"], bool)
            self.assertIsInstance(item["models"], list)
            self.assertTrue(all(isinstance(model_id, str) for model_id in item["models"]))
            self.assertTrue(item["label"])
            self.assertTrue(item["display"])

    def test_protocols_match_protocol_doc(self):
        protocols = {
            item["id"]: item["protocol"] for item in providers.list_providers()
        }
        self.assertEqual(protocols["deepseek"], "openai")
        self.assertEqual(protocols["openai"], "openai")
        self.assertEqual(protocols["anthropic"], "anthropic")
        self.assertEqual(protocols["gemini"], "openai")
        self.assertEqual(protocols["custom"], "openai")
        self.assertEqual(protocols["codex"], "codex")
        # provider_protocol 未知平台按 openai（协议默认）
        self.assertEqual(providers.provider_protocol("nope"), "openai")

    def test_default_base_urls(self):
        expected = {
            "deepseek": "https://api.deepseek.com",
            "openai": "https://api.openai.com/v1",
            "anthropic": "https://api.anthropic.com",
            "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
            "custom": "",
            "codex": "",
        }
        for provider_id, base_url in expected.items():
            self.assertEqual(
                providers.get_provider(provider_id)["default_base_url"], base_url
            )

    def test_requires_base_url_only_custom(self):
        for item in providers.list_providers():
            self.assertEqual(
                bool(item["requires_base_url"]),
                item["id"] == "custom",
                "requires_base_url 只在 custom 平台为 True",
            )
        self.assertTrue(providers.requires_base_url("custom"))
        self.assertFalse(providers.requires_base_url("deepseek"))

    def test_env_names(self):
        self.assertEqual(providers.provider_env_names("deepseek"), ["DEEPSEEK_API_KEY"])
        self.assertEqual(providers.provider_env_names("openai"), ["OPENAI_API_KEY"])
        self.assertEqual(
            providers.provider_env_names("anthropic"), ["ANTHROPIC_API_KEY"]
        )
        self.assertEqual(
            providers.provider_env_names("gemini"), ["GEMINI_API_KEY", "GOOGLE_API_KEY"]
        )
        self.assertEqual(
            providers.provider_env_names("custom"), ["LEAN_COACH_API_KEY"]
        )
        # v0.6：Codex 订阅平台不使用 API Key
        self.assertEqual(providers.provider_env_names("codex"), [])
        self.assertEqual(providers.GLOBAL_API_KEY_ENV, "LEAN_COACH_API_KEY")

    def test_codex_entry_matches_v06_protocol(self):
        """协议 §18.2：第 6 个平台 codex 的标签 / 协议 / 模型 / 无 Key 无 Base URL。"""
        codex = providers.get_provider("codex")
        self.assertIsNotNone(codex)
        self.assertEqual(codex["label"], "Codex（ChatGPT 订阅）")
        self.assertEqual(codex["protocol"], "codex")
        self.assertEqual(codex["default_base_url"], "")
        self.assertFalse(codex["requires_base_url"])
        self.assertFalse(codex["requires_key"])
        self.assertEqual(
            codex["models"], [{"id": "default", "name": "默认（Codex 自动选择）"}]
        )
        self.assertEqual(codex["env"], [])
        self.assertEqual(codex["env_base_url"], [])
        self.assertTrue(codex["display"])
        self.assertTrue(providers.is_codex("codex"))
        self.assertFalse(providers.is_codex("deepseek"))
        self.assertFalse(providers.requires_api_key("codex"))
        for provider_id in EXPECTED_IDS:
            if provider_id != "codex":
                self.assertTrue(
                    providers.requires_api_key(provider_id),
                    "{0} 仍需要 API Key".format(provider_id),
                )

    def test_registry_is_copy(self):
        item = providers.get_provider("deepseek")
        item["models"][0]["id"] = "changed"
        item["label"] = "changed"
        self.assertEqual(
            providers.get_provider("deepseek")["models"][0]["id"], "deepseek-flash"
        )
        self.assertEqual(providers.get_provider("deepseek")["label"], "DeepSeek")
        self.assertIsNone(providers.get_provider("no-such-provider"))


class TestNormalize(unittest.TestCase):
    """normalize_provider：空 / 未知 / 别名 / 大小写。"""

    def test_normalize_known(self):
        for provider_id in EXPECTED_IDS:
            self.assertEqual(providers.normalize_provider(provider_id), provider_id)

    def test_normalize_case_and_space(self):
        self.assertEqual(providers.normalize_provider("  DeepSeek "), "deepseek")
        self.assertEqual(providers.normalize_provider("ANTHROPIC"), "anthropic")

    def test_normalize_empty_and_unknown(self):
        for value in (None, "", "   ", "no-such", 123, "openai-compatible"):
            self.assertEqual(providers.normalize_provider(value), "deepseek")

    def test_normalize_aliases(self):
        self.assertEqual(providers.normalize_provider("gpt"), "openai")
        self.assertEqual(providers.normalize_provider("claude"), "anthropic")
        self.assertEqual(providers.normalize_provider("google"), "gemini")
        self.assertEqual(providers.normalize_provider("codex"), "codex")
        self.assertEqual(providers.normalize_provider("codex-cli"), "codex")
        self.assertEqual(providers.normalize_provider("CODEX-CLI"), "codex")

    def test_normalize_provider_accepts_alias_inputs_elsewhere(self):
        self.assertEqual(providers.provider_label("claude"), "Anthropic (Claude)")
        self.assertEqual(providers.provider_env_names("gpt"), ["OPENAI_API_KEY"])


class TestDefaultModels(unittest.TestCase):
    """provider_default_models：fallback 预设（协议 §16.1 表格）。"""

    def test_deepseek_presets(self):
        models = providers.provider_default_models("deepseek")
        self.assertEqual(
            [item["id"] for item in models], ["deepseek-flash", "deepseek-v4-pro"]
        )
        self.assertEqual(models[0]["name"], "DeepSeek-V4.1-Flash")
        self.assertEqual(providers.provider_default_model("deepseek"), "deepseek-flash")

    def test_openai_presets(self):
        ids = [item["id"] for item in providers.provider_default_models("openai")]
        for model_id in ("gpt-4o", "gpt-4o-mini", "gpt-4.1", "o4-mini"):
            self.assertIn(model_id, ids)

    def test_anthropic_presets(self):
        ids = [item["id"] for item in providers.provider_default_models("anthropic")]
        self.assertEqual(
            ids, ["claude-sonnet-4-5", "claude-opus-4-1", "claude-haiku-4-5"]
        )

    def test_gemini_presets(self):
        ids = [item["id"] for item in providers.provider_default_models("gemini")]
        self.assertEqual(ids, ["gemini-2.5-pro", "gemini-2.5-flash"])

    def test_custom_has_no_presets(self):
        self.assertEqual(providers.provider_default_models("custom"), [])
        self.assertEqual(providers.provider_default_model("custom"), "")

    def test_codex_default_model_is_default(self):
        self.assertEqual(
            providers.provider_default_models("codex"),
            [{"id": "default", "name": "默认（Codex 自动选择）"}],
        )
        self.assertEqual(providers.provider_default_model("codex"), "default")

    def test_presets_are_copies(self):
        models = providers.provider_default_models("deepseek")
        models[0]["id"] = "changed"
        self.assertEqual(
            providers.provider_default_models("deepseek")[0]["id"], "deepseek-flash"
        )

    def test_model_display_names(self):
        names = providers.model_display_names()
        self.assertEqual(names["deepseek-flash"], "DeepSeek-V4.1-Flash")
        self.assertEqual(names["deepseek-v4-pro"], "DeepSeek-V4-Pro")
        self.assertEqual(names["claude-sonnet-4-5"], "claude-sonnet-4-5")


if __name__ == "__main__":
    unittest.main()
