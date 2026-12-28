#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
静态契约测试（root 维护）：不启动 VS Code，检查扩展清单 / JS 语法 / 提示词 / demo 任务是否符合协议。

用法：
    python3 -m unittest tests.test_static -v
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CODE_BIN = Path("/Applications/Visual Studio Code.app/Contents/MacOS/Code")

# 协议 §9.1 要求的命令 id
REQUIRED_COMMANDS = {
    "leanProofCoach.openChat",
    "leanProofCoach.fillDirtyWork",
    "leanProofCoach.fixErrors",
    "leanProofCoach.checkFile",
    "leanProofCoach.setApiKey",
    "leanProofCoach.selectModel",
    "leanProofCoach.openSystemPrompt",
    "leanProofCoach.openPromptFiles",
    "leanProofCoach.newSession",
    "leanProofCoach.restartBackend",
    "leanProofCoach.showOutput",
    "leanProofCoach.selectContextFile",
    "leanProofCoach.refreshGoals",
    "leanProofCoach.selectProvider",
    "leanProofCoach.clearApiKey",
    "leanProofCoach.openSettings",
    "leanProofCoach.codexLogin",
    "leanProofCoach.codexStatus",
    "leanProofCoach.lookupTheorem",
}

REQUIRED_SETTINGS = {
    "leanProofCoach.provider",
    "leanProofCoach.model",
    "leanProofCoach.baseUrl",
    "leanProofCoach.pythonPath",
    "leanProofCoach.leanEnvPath",
    "leanProofCoach.temperature",
    "leanProofCoach.maxHistoryTurns",
    "leanProofCoach.systemPromptPath",
    "leanProofCoach.autoOpenWithLeanFile",
    "leanProofCoach.autoGoals",
    "leanProofCoach.checkAfterApply",
    "leanProofCoach.promptAppend.general",
    "leanProofCoach.promptAppend.fillMechanical",
    "leanProofCoach.promptAppend.explainError",
    "leanProofCoach.codexPath",
    "leanProofCoach.apiKey",
    "leanProofCoach.language",
}

MODES = ["fill_mechanical", "explain_error", "mathlib_lookup"]


def node_check(js_file: Path) -> tuple:
    """用 VS Code 内置 Node 做 JS 语法检查，返回 (ok, 输出)。"""
    if not CODE_BIN.exists():
        return False, "找不到 VS Code 内置 Node"
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    proc = subprocess.run([str(CODE_BIN), "--check", str(js_file)],
                          capture_output=True, text=True, timeout=60, env=env)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


class TestExtensionManifest(unittest.TestCase):
    def setUp(self):
        self.pkg_path = PROJECT_ROOT / "package.json"
        if not self.pkg_path.exists():
            self.skipTest("package.json 还未生成")
        self.pkg = json.loads(self.pkg_path.read_text(encoding="utf-8"))
        self.contrib = self.pkg.get("contributes", {})

    def test_basic_fields(self):
        pkg = self.pkg
        self.assertEqual(pkg.get("name"), "lean-proof-coach")
        self.assertTrue(pkg.get("displayName"))
        self.assertTrue(re.match(r"^\d+\.\d+\.\d+", pkg.get("version", "")))
        major, minor, patch = (int(x) for x in pkg["version"].split(".")[:3])
        self.assertGreaterEqual((major, minor, patch), (0, 9, 0), "v0.9.0 要求版本号 >= 0.9.0")
        self.assertTrue(pkg.get("engines", {}).get("vscode"))
        self.assertEqual(pkg.get("main"), "./extension.js")
        self.assertTrue((PROJECT_ROOT / "extension.js").exists())

    def test_activation_events(self):
        events = self.pkg.get("activationEvents", [])
        self.assertIn("onStartupFinished", events)
        self.assertIn("onView:leanProofCoach.chat", events)
        self.assertIn("onLanguage:lean4", events)

    def test_views_contribution(self):
        containers = self.contrib.get("viewsContainers", {}).get("activitybar", [])
        self.assertTrue(any(c.get("id") == "leanProofCoach" for c in containers), containers)
        views = self.contrib.get("views", {})
        view_list = views.get("leanProofCoach", [])
        self.assertTrue(any(v.get("id") == "leanProofCoach.chat" and v.get("type") == "webview"
                            for v in view_list), view_list)

    def test_required_commands(self):
        commands = self.contrib.get("commands", [])
        ids = {c.get("command") for c in commands}
        missing = REQUIRED_COMMANDS - ids
        self.assertFalse(missing, f"缺少命令：{sorted(missing)}")
        for c in commands:
            if c.get("command") in REQUIRED_COMMANDS:
                self.assertTrue(c.get("title"), f"命令 {c['command']} 缺少中文 title")

    def test_required_settings(self):
        configuration = self.contrib.get("configuration", {})
        properties = configuration.get("properties", {})
        missing = REQUIRED_SETTINGS - set(properties.keys())
        self.assertFalse(missing, f"缺少配置项：{sorted(missing)}")

    def test_assistant_defaults(self):
        """v0.3：应用后默认校验；三档等级/自动校验/修复轮数设置已删除。"""
        properties = self.contrib.get("configuration", {}).get("properties", {})
        self.assertIs(properties.get("leanProofCoach.checkAfterApply", {}).get("default"), True)
        for removed in ("leanProofCoach.coachLevel", "leanProofCoach.autoLeanCheck",
                        "leanProofCoach.maxLeanRounds"):
            self.assertNotIn(removed, properties, f"v0.3 应删除设置 {removed}")

    def test_editor_context_menus(self):
        menus = self.contrib.get("menus", {})
        editor_menu = menus.get("editor/context", [])
        self.assertGreaterEqual(len(editor_menu), 2, f"右键菜单过少：{editor_menu}")


class TestExtensionV02Hooks(unittest.TestCase):
    """v0.2 扩展壳/Webview 的静态钩子（不启动 VS Code）。"""

    def test_extension_has_lsp_goals_and_apply_edit(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("lsp_goals", "autoOpenWithLeanFile", "autoGoals",
                      "computeMinimalEdits", "applyEdit", "selectContextFile"):
            self.assertIn(token, text, f"extension.js 缺少 v0.2 钩子：{token}")

    def test_webview_has_context_goal_panel(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("context-panel", "context-file", "goals-content",
                      "goals-status", "refresh-goals", "auto-goals", "applyEdit"):
            self.assertIn(token, text, f"chat.js 缺少 v0.2 DOM/消息钩子：{token}")


class TestAssistantV03(unittest.TestCase):
    """v0.3 助手化：只有两个模式、无三档等级。"""

    def test_extension_has_two_modes_and_no_levels(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("fill_mechanical", "explain_error"):
            self.assertIn(token, text, f"extension.js 缺少模式 {token}")
        for removed in ("coachLevel", "level-group", "explainSelection", "designProof",
                        'data-mode="hint"', "leanProofCoach.hint"):
            self.assertNotIn(removed, text, f"extension.js 仍含已删除内容 {removed}")

    def test_webview_has_two_modes_and_no_levels(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("fill_mechanical", "explain_error"):
            self.assertIn(token, text, f"chat.js 缺少模式 {token}")
        for removed in ("coachLevel", "setCoachLevel", "level-group"):
            self.assertNotIn(removed, text, f"chat.js 仍含已删除内容 {removed}")

    def test_package_removed_commands_and_settings(self):
        path = PROJECT_ROOT / "package.json"
        if not path.exists():
            self.skipTest("package.json 还未生成")
        pkg = json.loads(path.read_text(encoding="utf-8"))
        ids = {c.get("command") for c in pkg.get("contributes", {}).get("commands", [])}
        for removed in ("leanProofCoach.explainSelection", "leanProofCoach.designProof",
                        "leanProofCoach.hint"):
            self.assertNotIn(removed, ids, f"package.json 仍含已删除命令 {removed}")
        props = pkg.get("contributes", {}).get("configuration", {}).get("properties", {})
        for removed in ("leanProofCoach.coachLevel", "leanProofCoach.autoLeanCheck",
                        "leanProofCoach.maxLeanRounds"):
            self.assertNotIn(removed, props, f"package.json 仍含已删除设置 {removed}")


class TestProvidersV04(unittest.TestCase):
    """v0.4 多平台 API 兼容与模型下拉。"""

    def test_extension_has_provider_ui_and_secrets(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("provider-select", "deepseek", "openai", "anthropic", "gemini",
                      "custom", "apiKey.", "selectProvider"):
            self.assertIn(token, text, f"extension.js 缺少 v0.4 多平台钩子：{token}")

    def test_webview_has_provider_and_base_url(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("provider-select", "setProvider", "setBaseUrl", "providers"):
            self.assertIn(token, text, f"chat.js 缺少 v0.4 多平台 UI：{token}")

    def test_package_provider_setting(self):
        path = PROJECT_ROOT / "package.json"
        if not path.exists():
            self.skipTest("package.json 还未生成")
        pkg = json.loads(path.read_text(encoding="utf-8"))
        props = pkg.get("contributes", {}).get("configuration", {}).get("properties", {})
        provider = props.get("leanProofCoach.provider", {})
        self.assertEqual(provider.get("default"), "deepseek")
        ids = {c.get("command") for c in pkg.get("contributes", {}).get("commands", [])}
        self.assertIn("leanProofCoach.selectProvider", ids)


class TestUIv05(unittest.TestCase):
    """v0.5：Webview 设置移除、布局重排、三段 promptAppend 设置。"""

    def test_extension_html_layout_and_settings(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        self.assertNotIn('id="settings"', text, "v0.5 应移除 Webview 设置面板")
        self.assertIn('id="mode-select"', text, "模式应为紧凑下拉")
        self.assertNotIn('<nav id="modes"', text, "v0.5.1 应移除大模式按钮")
        for absent in ('id="api-key"', 'id="base-url"', 'id="check-file"'):
            self.assertNotIn(absent, text, f"v0.5 Webview 不应再有 {absent}")
        for token in ("prompt_append", "clearApiKey", "openSettings",
                      "promptAppend", "openPromptFiles", "diag-card", "explainDiagnostic",
                      "more-menu", "runCommand", "context-chip", "goals-chip"):
            self.assertIn(token, text, f"extension.js 缺少 v0.5 钩子：{token}")

    def test_package_prompt_append_settings(self):
        path = PROJECT_ROOT / "package.json"
        if not path.exists():
            self.skipTest("package.json 还未生成")
        pkg = json.loads(path.read_text(encoding="utf-8"))
        props = pkg.get("contributes", {}).get("configuration", {}).get("properties", {})
        for key in ("leanProofCoach.promptAppend.general",
                    "leanProofCoach.promptAppend.fillMechanical",
                    "leanProofCoach.promptAppend.explainError"):
            prop = props.get(key, {})
            self.assertEqual(prop.get("default"), "", f"{key} 默认应为空串")
            self.assertEqual(prop.get("editPresentation"), "multilineText")
        ids = {c.get("command") for c in pkg.get("contributes", {}).get("commands", [])}
        for cmd in ("leanProofCoach.clearApiKey", "leanProofCoach.openSettings"):
            self.assertIn(cmd, ids, f"package.json 缺少命令 {cmd}")

    def test_webview_no_settings_actions(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("type: 'saveKey'", "type: 'clearKey'", "type: 'setBaseUrl'",
                      "type: 'checkFile'"):
            self.assertNotIn(token, text, f"chat.js 不应再发送设置消息 {token}")


class TestV06(unittest.TestCase):
    """v0.6：无提示行/无上下文开关、选区优先、Codex 订阅。"""

    def test_extension_layout_cleanup_and_context(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for absent in ('id="provider-hint"', 'id="use-context"', 'id="context-info"'):
            self.assertNotIn(absent, text, f"v0.6 应删除 {absent}")
        for token in ("selection_only", "full_file_content", "codexPath",
                      "codexLogin", "codexStatus", "codex_path"):
            self.assertIn(token, text, f"extension.js 缺少 v0.6 钩子：{token}")

    def test_webview_cleanup(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("provider-hint", "'use-context'", "'context-info'"):
            self.assertNotIn(token, text, f"chat.js 不应再引用 {token}")

    def test_package_codex(self):
        path = PROJECT_ROOT / "package.json"
        if not path.exists():
            self.skipTest("package.json 还未生成")
        pkg = json.loads(path.read_text(encoding="utf-8"))
        props = pkg.get("contributes", {}).get("configuration", {}).get("properties", {})
        self.assertEqual(props.get("leanProofCoach.codexPath", {}).get("default"), "")
        ids = {c.get("command") for c in pkg.get("contributes", {}).get("commands", [])}
        for cmd in ("leanProofCoach.codexLogin", "leanProofCoach.codexStatus"):
            self.assertIn(cmd, ids, f"package.json 缺少命令 {cmd}")


class TestV07(unittest.TestCase):
    """v0.7：UI 方案 A（诊断卡片/chips/菜单）+ API Key 回到设置。"""

    def test_extension_ui_a_and_api_key(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("diag-card", "diag-explain", "explainDiagnostic", "runCommand",
                      "more-menu", "context-chip", "selection-chip", "goals-chip",
                      "consumeApiKeySetting", "apiKey"):
            self.assertIn(token, text, f"extension.js 缺少 v0.7 钩子：{token}")
        self.assertNotIn('id="composer-api-row"', text)

    def test_package_api_key_setting(self):
        path = PROJECT_ROOT / "package.json"
        if not path.exists():
            self.skipTest("package.json 还未生成")
        pkg = json.loads(path.read_text(encoding="utf-8"))
        props = pkg.get("contributes", {}).get("configuration", {}).get("properties", {})
        api = props.get("leanProofCoach.apiKey", {})
        self.assertEqual(api.get("default"), "")
        self.assertEqual(api.get("type"), "string")
        self.assertEqual(len(props), 17, f"v0.9 应为 17 项设置，实际 {len(props)}")
        ids = {c.get("command") for c in pkg.get("contributes", {}).get("commands", [])}
        self.assertEqual(len(ids), 19, f"v0.8 应为 19 个命令，实际 {len(ids)}")

    def test_webview_ui_a(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("diag-card", "diag-explain", "explainDiagnostic", "runCommand",
                      "more-menu", "context-chip", "selection-chip", "goals-chip"):
            self.assertIn(token, text, f"chat.js 缺少 v0.7 钩子：{token}")


class TestV08(unittest.TestCase):
    """v0.8：Mathlib 查证接口 + 定理名称查询模式。"""

    def test_extension_lookup_mode_and_command(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("mathlib_lookup", "定理名称查询", "lookupTheorem", "查询定理名称"):
            self.assertIn(token, text, f"extension.js 缺少 v0.8 钩子：{token}")

    def test_webview_lookup_mode(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("mathlib_lookup", "定理名称查询"):
            self.assertIn(token, text, f"chat.js 缺少 v0.8 模式：{token}")

    def test_package_lookup_command(self):
        path = PROJECT_ROOT / "package.json"
        if not path.exists():
            self.skipTest("package.json 还未生成")
        pkg = json.loads(path.read_text(encoding="utf-8"))
        ids = {c.get("command") for c in pkg.get("contributes", {}).get("commands", [])}
        self.assertIn("leanProofCoach.lookupTheorem", ids)
        self.assertEqual(len(ids), 19)

    def test_mathlib_prompts(self):
        base = PROJECT_ROOT / "prompts"
        system = base / "system_prompt.md"
        fill = base / "fill_mechanical.md"
        explain = base / "explain_error.md"
        lookup = base / "mathlib_lookup.md"
        if not system.exists():
            self.skipTest("提示词还未生成")
        sys_text = system.read_text(encoding="utf-8")
        for kw in ("mathlib-query", "查证", "Loogle", "定理名称查询"):
            self.assertIn(kw, sys_text, f"system_prompt.md 缺少 v0.8 关键词 {kw}")
        fill_text = fill.read_text(encoding="utf-8")
        for kw in ("查证", "mathlib-query"):
            self.assertIn(kw, fill_text, f"fill_mechanical.md 缺少 v0.8 关键词 {kw}")
        explain_text = explain.read_text(encoding="utf-8")
        for kw in ("查证",):
            self.assertIn(kw, explain_text, f"explain_error.md 缺少 v0.8 关键词 {kw}")
        self.assertTrue(lookup.exists(), "缺少 prompts/mathlib_lookup.md")
        lookup_text = lookup.read_text(encoding="utf-8")
        for kw in ("mathlib-query", "定理", "类型", "模块", "核实"):
            self.assertIn(kw, lookup_text, f"mathlib_lookup.md 缺少关键词 {kw}")


class TestV09(unittest.TestCase):
    """v0.9：诊断单条选择/模式修复 + 语言选择（英文）。"""

    def test_extension_v09_hooks(self):
        path = PROJECT_ROOT / "extension.js"
        if not path.exists():
            self.skipTest("extension.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("language", "setLanguage", "modeLabels", "menuLabels", "diag-select",
                      "diagnostic", "Fill Mechanical Steps", "Explain Lean Error",
                      "Look Up Theorems"):
            self.assertIn(token, text, f"extension.js 缺少 v0.9 钩子：{token}")

    def test_webview_v09_hooks(self):
        path = PROJECT_ROOT / "media" / "chat.js"
        if not path.exists():
            self.skipTest("media/chat.js 还未生成")
        text = path.read_text(encoding="utf-8")
        for token in ("diag-select", "diagSelectedIndex", "setLanguage", "applyLanguage",
                      "Fill Mechanical Steps", "Explain Lean Error", "Look Up Theorems"):
            self.assertIn(token, text, f"chat.js 缺少 v0.9 钩子：{token}")

    def test_package_language_setting(self):
        path = PROJECT_ROOT / "package.json"
        if not path.exists():
            self.skipTest("package.json 还未生成")
        pkg = json.loads(path.read_text(encoding="utf-8"))
        props = pkg.get("contributes", {}).get("configuration", {}).get("properties", {})
        lang = props.get("leanProofCoach.language", {})
        self.assertEqual(lang.get("default"), "zh-CN")
        self.assertEqual(lang.get("enum"), ["zh-CN", "en"])
        self.assertEqual(len(props), 17)
        ids = {c.get("command") for c in pkg.get("contributes", {}).get("commands", [])}
        self.assertEqual(len(ids), 19)

    def test_english_prompts_and_single_error_rule(self):
        base = PROJECT_ROOT / "prompts"
        en = base / "en"
        if not (base / "system_prompt.md").exists():
            self.skipTest("提示词还未生成")
        for name in ("system_prompt", "fill_mechanical", "explain_error", "mathlib_lookup"):
            path = en / f"{name}.md"
            self.assertTrue(path.exists(), f"缺少英文提示词 {path}")
            self.assertGreater(len(path.read_text(encoding="utf-8")), 300, f"{path} 内容太短")
        explain_en = (en / "explain_error.md").read_text(encoding="utf-8")
        for kw in ("only", "error", "have", "sorry"):
            self.assertIn(kw, explain_en.lower(), f"英文 explain_error.md 缺少关键词 {kw}")
        explain_zh = (base / "explain_error.md").read_text(encoding="utf-8")
        self.assertIn("一条", explain_zh, "中文 explain_error.md 应包含只解释指定一条报错的规则")


class TestJavaScript(unittest.TestCase):
    def test_extension_js_syntax(self):
        js = PROJECT_ROOT / "extension.js"
        if not js.exists():
            self.skipTest("extension.js 还未生成")
        ok, out = node_check(js)
        self.assertTrue(ok, f"extension.js 语法检查失败：\n{out}")

    def test_webview_js_syntax(self):
        js = PROJECT_ROOT / "media" / "chat.js"
        if not js.exists():
            self.skipTest("media/chat.js 还未生成")
        ok, out = node_check(js)
        self.assertTrue(ok, f"media/chat.js 语法检查失败：\n{out}")

    def test_webview_uses_vscode_api(self):
        js = PROJECT_ROOT / "media" / "chat.js"
        if not js.exists():
            self.skipTest("media/chat.js 还未生成")
        text = js.read_text(encoding="utf-8")
        self.assertIn("acquireVsCodeApi", text)
        # 协议要求的关键交互消息
        for msg_type in ("chat", "saveKey", "insert", "cancel", "checkFile",
                         "selectContextFile", "refreshFiles", "refreshGoals", "setAutoGoals", "applyEdit"):
            self.assertIn(msg_type, text, f"webview 未处理消息类型 {msg_type}")


class TestVscodeIgnore(unittest.TestCase):
    def test_vscodeignore_excludes_secrets(self):
        path = PROJECT_ROOT / ".vscodeignore"
        if not path.exists():
            self.skipTest(".vscodeignore 还未生成")
        text = path.read_text(encoding="utf-8")
        self.assertIn(".env", text)
        # 不能把 .env 打进 vsix
        self.assertNotIn("!.env", text.replace(" ", ""))


class TestPrompts(unittest.TestCase):
    def test_prompt_files_exist(self):
        base = PROJECT_ROOT / "prompts"
        system = base / "system_prompt.md"
        if not system.exists():
            self.skipTest("提示词还未生成")
        self.assertGreater(len(system.read_text(encoding="utf-8")), 300, "系统提示词太短")
        for mode in MODES:
            path = base / f"{mode}.md"
            self.assertTrue(path.exists(), f"缺少模式提示词 {path}（v0.3 应为顶层独立文件）")
            self.assertGreater(len(path.read_text(encoding="utf-8")), 100, f"{path} 内容太短")
        self.assertFalse((base / "modes").exists(), "v0.3 应删除 prompts/modes/ 旧目录")

    def test_prompt_placeholders_are_known(self):
        base = PROJECT_ROOT / "prompts"
        if not (base / "system_prompt.md").exists():
            self.skipTest("提示词还未生成")
        known = {"mode_label", "mode_id", "today"}
        for path in base.rglob("*.md"):
            text = path.read_text(encoding="utf-8")
            found = set(re.findall(r"\{\{\s*([a-zA-Z_]+)\s*\}\}", text))
            unknown = found - known
            self.assertFalse(unknown, f"{path} 有未知占位符 {sorted(unknown)}")

    def test_two_assistant_prompts(self):
        """v0.3：机械步骤与解释报错各有独立提示词，且符合各自规则。"""
        base = PROJECT_ROOT / "prompts"
        fill = base / "fill_mechanical.md"
        explain = base / "explain_error.md"
        system = base / "system_prompt.md"
        if not (fill.exists() and explain.exists() and system.exists()):
            self.skipTest("提示词还未生成")
        fill_text = fill.read_text(encoding="utf-8")
        for kw in ("机械", "10", "sorry", "完整"):
            self.assertIn(kw, fill_text, f"fill_mechanical.md 缺少关键词 {kw}")
        explain_text = explain.read_text(encoding="utf-8")
        for kw in ("报错", "have", "sorry", "证明"):
            self.assertIn(kw, explain_text, f"explain_error.md 缺少关键词 {kw}")
        self.assertNotIn("coach_level", system.read_text(encoding="utf-8"))
        self.assertNotIn("coach_policy", system.read_text(encoding="utf-8"))


class TestDemoTasks(unittest.TestCase):
    def test_tasks_schema(self):
        path = PROJECT_ROOT / "demo" / "tasks.json"
        if not path.exists():
            self.skipTest("demo/tasks.json 还未生成")
        data = json.loads(path.read_text(encoding="utf-8"))
        tasks = data.get("tasks")
        self.assertIsInstance(tasks, list)
        self.assertGreaterEqual(len(tasks), 2)
        modes = set()
        for task in tasks:
            for key in ("id", "title", "mode", "text"):
                self.assertTrue(task.get(key), f"任务 {task.get('id')} 缺少字段 {key}")
            self.assertIn(task["mode"], MODES, f"任务 {task['id']} 模式非法")
            modes.add(task["mode"])
        self.assertGreaterEqual(len(modes), 2, f"demo 任务模式覆盖不足：{modes}")


class TestDocs(unittest.TestCase):
    def test_protocol_exists(self):
        self.assertTrue((PROJECT_ROOT / "docs" / "PROTOCOL.md").exists())

    def test_readme_mentions_key_features(self):
        readme = PROJECT_ROOT / "README.md"
        text = readme.read_text(encoding="utf-8")
        for kw in (".vsix", "系统提示词", "Lean", "模型", "API Key", "demo"):
            self.assertIn(kw, text, f"README 缺少关键词 {kw}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
