#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v0.9 语言支持单测（PROTOCOL.md §21.3）。

覆盖：
- i18n.normalize_language / tr：zh-CN（zh/zh-Hans）默认，en（en-US/english）别名，
  未知值回退 zh-CN；
- modes：英文标签、mode_label(mode, language) 兼容、mode_catalog label_en、MODE_ORDER；
- prompts：language=en 读取 prompts/en（system + 模式，英文标签/前缀/追加标题）；
  英文文件缺失回退中文并 warning（system / mode 各自独立）；自定义系统提示词仍完整
  替换通用提示词；promptAppend 仍追加；missing_prompt_files 按语言检查；
  混合语言不串文件；真实 prompts/en 四文件回归；默认中文回归；
- mechanical：英文 note / reverted.reason（判定逻辑不变）；
- mathlib_lookup：英文校验/Loogle/missing 错误说明（默认中文不变）；
- agent：language 选项规范化；英文上下文块标题（【Current File】等）；英文查证
  工具结果 / name repair / 工具循环 status / 错误事件 / fill 编译-回退-机械摘要
  status 与 done.lean 字段 / 最终 fallback 文本 / 修复 prompt；默认中文输出回归；
- run_chat：language=en 的 lookup / fill 成功 / fill 未知名修复 / fill 回退 /
  explain 截断 / 错误事件；done/start 带 language；默认 zh 完全回归。
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_PYTHON_DIR = os.path.dirname(_HERE)
_PROJECT_ROOT = os.path.dirname(_PYTHON_DIR)
_REAL_PROMPTS_DIR = os.path.join(_PROJECT_ROOT, "prompts")
sys.path.insert(0, _PYTHON_DIR)

import agent  # noqa: E402
import config  # noqa: E402
import i18n  # noqa: E402
import mathlib_lookup  # noqa: E402
import mechanical  # noqa: E402
import modes  # noqa: E402
import prompts  # noqa: E402
import server  # noqa: E402


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

PROMPT_DATA_ZH = {
    "system": "系统提示词",
    "mode": "当前模式提示词",
    "system_path": "/tmp/system.md",
    "mode_path": "/tmp/mode.md",
    "warnings": [],
}
PROMPT_DATA_EN = {
    "system": "EN SYSTEM PROMPT",
    "mode": "Current mode: Look Up Theorems (mathlib_lookup)",
    "system_path": "/tmp/en/system.md",
    "mode_path": "/tmp/en/mode.md",
    "warnings": [],
}

EVEN_ADD_TYPE = (
    "∀ {α : Type u_1} [inst : AddCommSemigroup α] {a b : α}, "
    "Even a → Even b → Even (a + b)"
)
DEFAULT_LOOKUP = {
    "ok": True,
    "verified": [{
        "name": "Even.add",
        "type": EVEN_ADD_TYPE,
        "module": "Mathlib.Algebra.Group.Even",
        "doc": "",
        "source": "local",
        "verified": True,
    }],
    "missing": [],
    "related": [],
    "errors": [],
    "local_verified": True,
    "loogle_ok": True,
    "suggestions": [],
}

CONTEXT_FILE = "import Mathlib\n\ntheorem t : True := by\n  sorry\n"
QUERY_ROUND = (
    "Let me verify these names first.\n\n"
    "```mathlib-query\n"
    '{"names": ["Even.add"], "queries": ["Even _ → Even _ → Even (_ + _)"]}\n'
    "```\n"
)
QUERY_ONLY = (
    "```mathlib-query\n"
    '{"names": ["Even.add"], "queries": ["Even _ → Even _ → Even (_ + _)"]}\n'
    "```\n"
)
FINAL_ANSWER_EN = "The theorem is `Even.add` (locally verified)."
FINAL_ANSWER_ZH = "两个偶数之和是偶数，用 `Even.add`（本地已核实）。"

FAKE_ENV = {
    "kind": "lake",
    "path": "/tmp/mathlib",
    "is_mathlib": True,
    "toolchain": "v4.30.0",
}


def _ok_check():
    return {
        "checked": True, "ok": True, "env": "/tmp/mathlib",
        "toolchain": "v4.30.0", "errors": [],
        "warnings": [{"line": 3, "column": 1, "severity": "warning",
                      "message": "declaration uses 'sorry'"}],
        "duration_ms": 5, "exit_code": 0,
    }


def _err_check(message="unknown tactic", line=3):
    return {
        "checked": True, "ok": False, "env": "/tmp/mathlib",
        "toolchain": "v4.30.0",
        "errors": [{"line": line, "column": 2, "severity": "error",
                    "message": message}],
        "warnings": [], "duration_ms": 5, "exit_code": 1,
    }


def _text_factory(texts, finish_reasons=None, chunk_size=None):
    """按调用顺序返回 texts[i]；可切成 chunk_size 个字符的 delta。"""
    calls = []

    def factory(**kwargs):
        index = len(calls)
        snapshot = dict(kwargs)
        snapshot["messages"] = list(kwargs.get("messages") or [])
        calls.append(snapshot)
        text = texts[index] if index < len(texts) else ""
        reason = "stop"
        if finish_reasons and index < len(finish_reasons):
            reason = finish_reasons[index]

        def generator():
            if chunk_size and chunk_size > 0:
                for pos in range(0, len(text), chunk_size):
                    yield {"delta": text[pos:pos + chunk_size]}
            elif text:
                yield {"delta": text}
            yield {
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15},
                "finish_reason": reason,
            }

        return generator()

    return factory, calls


class _RunHarness:
    """跑一次 run_chat 并收集事件（mock 提示词 / API 配置）。"""

    def __init__(self, payload, prompt_data=None, cancel_event=None):
        self.payload = payload
        self.prompt_data = prompt_data if prompt_data is not None else PROMPT_DATA_ZH
        self.events = []
        self.cancel_event = cancel_event or threading.Event()
        self.load_mock = None

    def emit(self, event):
        self.events.append(dict(event))

    def run(self, api_key="sk-test", base_url="https://api.example.com",
            model=None, load_side_effect=None):
        if load_side_effect is not None:
            load_patch = mock.patch.object(
                agent.prompts, "load_prompts", side_effect=load_side_effect)
        else:
            load_patch = mock.patch.object(
                agent.prompts, "load_prompts", return_value=self.prompt_data)
        model_patch = (
            mock.patch.object(agent.config, "resolve_model", return_value=model)
            if model is not None else nullcontext()
        )
        with load_patch as load_mock, \
                mock.patch.object(agent.config, "resolve_api_key",
                                  return_value=api_key), \
                mock.patch.object(agent.config, "resolve_base_url",
                                  return_value=base_url), \
                model_patch:
            agent.run_chat(
                self.payload, self.emit, self.cancel_event,
                project_root="/tmp/project", prompts_dir="/tmp/prompts",
            )
        self.load_mock = load_mock
        return self.events

    def done(self):
        for event in self.events:
            if event.get("event") == "done":
                return event
        return None

    def errors(self):
        return [event for event in self.events if event.get("event") == "error"]

    def statuses(self):
        return [event.get("text", "") for event in self.events
                if event.get("event") == "status"]

    def start(self):
        for event in self.events:
            if event.get("event") == "start":
                return event
        return None

    def deltas(self):
        return "".join(event.get("text", "") for event in self.events
                       if event.get("event") == "delta")


def _run_chat(texts, payload, prompt_data=None, prompt_data_en=False,
              lookup_result=None, find_env=None, check_results=None,
              api_key="sk-test", base_url="https://api.example.com",
              model=None, load_side_effect=None, finish_reasons=None,
              lookup_side_effect=None):
    factory, calls = _text_factory(texts, finish_reasons=finish_reasons)
    data = prompt_data
    if data is None:
        data = PROMPT_DATA_EN if prompt_data_en else PROMPT_DATA_ZH
    harness = _RunHarness(payload, prompt_data=data)
    if lookup_side_effect is not None:
        lookup_mock = mock.Mock(side_effect=lookup_side_effect)
    else:
        lookup_mock = mock.Mock(return_value=lookup_result or dict(DEFAULT_LOOKUP))
    with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory), \
            mock.patch.object(agent.mathlib_lookup, "lookup", lookup_mock), \
            mock.patch.object(agent.lean_runner, "find_env", return_value=find_env), \
            mock.patch.object(agent.lean_runner, "check_code",
                              side_effect=check_results or []) as check_mock:
        harness.run(api_key=api_key, base_url=base_url, model=model,
                    load_side_effect=load_side_effect)
    return {"harness": harness, "events": harness.events, "calls": calls,
            "lookup": lookup_mock, "load": harness.load_mock, "check": check_mock}


def _payload(mode, text, language="en", context_content=None, **options):
    if language is not None:
        options["language"] = language
    options.setdefault("max_tokens", 4096)
    payload = {"mode": mode, "text": text, "options": options}
    if context_content is not None:
        payload["context"] = {"file_name": "Exercises.lean",
                              "file_content": context_content}
    return payload


def _has_cjk(text):
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


# ---------------------------------------------------------------------------
# i18n / modes
# ---------------------------------------------------------------------------


class TestI18n(unittest.TestCase):
    def test_normalize_language_aliases(self):
        for value in ("zh-CN", "zh", "zh-Hans", "ZH", "zh_CN", "zh-hans-cn",
                      "中文", "chinese", " zh-CN "):
            self.assertEqual(i18n.normalize_language(value), "zh-CN", value)
        for value in ("en", "en-US", "en_US", "EN", "english", "English",
                      "en-GB", " en-us "):
            self.assertEqual(i18n.normalize_language(value), "en", value)
        for value in (None, "", "   ", "fr", "ja-JP", "de", 123, [], {}):
            self.assertEqual(i18n.normalize_language(value), "zh-CN", repr(value))

    def test_tr_and_constants(self):
        self.assertEqual(i18n.DEFAULT_LANGUAGE, "zh-CN")
        self.assertEqual(i18n.SUPPORTED_LANGUAGES, ("zh-CN", "en"))
        self.assertEqual(i18n.tr("zh-CN", "中文", "English"), "中文")
        self.assertEqual(i18n.tr("en", "中文", "English"), "English")
        self.assertEqual(i18n.tr("en-US", "中文", "English"), "English")
        self.assertEqual(i18n.tr("fr", "中文", "English"), "中文")
        self.assertTrue(i18n.is_english("english"))
        self.assertFalse(i18n.is_english("zh-Hans"))
        self.assertFalse(i18n.is_english(None))


class TestModesV09(unittest.TestCase):
    def test_english_labels_and_compat(self):
        self.assertEqual(
            modes.mode_label("fill_mechanical", language="en"),
            "Fill Mechanical Steps")
        self.assertEqual(
            modes.mode_label("explain_error", "en"), "Explain Lean Error")
        self.assertEqual(
            modes.mode_label("mathlib_lookup", "en-US"), "Look Up Theorems")
        self.assertEqual(
            modes.mode_label("mathlib_lookup", "english"), "Look Up Theorems")
        # 默认中文完全不变（旧调用/测试兼容）
        self.assertEqual(modes.mode_label("fill_mechanical"), "补充机械步骤")
        self.assertEqual(modes.mode_label("explain_error"), "解释 Lean 报错")
        self.assertEqual(modes.mode_label("mathlib_lookup"), "定理名称查询")
        self.assertEqual(
            modes.mode_label("fill_mechanical", "zh-CN"), "补充机械步骤")
        self.assertEqual(
            modes.mode_label("fill_mechanical", "zh-Hans"), "补充机械步骤")
        # 未知模式 + 未知语言：回退 fill_mechanical / 中文
        self.assertEqual(modes.mode_label("unknown"), "补充机械步骤")
        self.assertEqual(
            modes.mode_label("unknown", "en"), "Fill Mechanical Steps")
        self.assertEqual(
            modes.mode_label("fill_mechanical", "fr"), "补充机械步骤")

    def test_catalog_keeps_old_fields_and_adds_label_en(self):
        catalog = modes.mode_catalog()
        self.assertEqual(
            [item["id"] for item in catalog], modes.MODE_ORDER)
        self.assertEqual(
            modes.MODE_ORDER,
            ["fill_mechanical", "explain_error", "mathlib_lookup"])
        by_id = {item["id"]: item for item in catalog}
        self.assertEqual(by_id["fill_mechanical"]["label"], "补充机械步骤")
        self.assertEqual(
            by_id["fill_mechanical"]["label_en"], "Fill Mechanical Steps")
        self.assertEqual(
            by_id["explain_error"]["label_en"], "Explain Lean Error")
        self.assertEqual(
            by_id["mathlib_lookup"]["label_en"], "Look Up Theorems")
        # 原字段保持
        for item in catalog:
            for key in ("id", "label", "purpose", "require_compile",
                        "max_attempts", "max_hole_lines", "label_en"):
                self.assertIn(key, item)
        self.assertTrue(by_id["fill_mechanical"]["require_compile"])
        self.assertEqual(by_id["fill_mechanical"]["max_attempts"], 3)
        self.assertEqual(by_id["fill_mechanical"]["max_hole_lines"], 10)
        self.assertFalse(by_id["explain_error"]["require_compile"])
        self.assertFalse(by_id["mathlib_lookup"]["require_compile"])
        self.assertEqual(modes.mode_prompt_filename("mathlib_lookup"),
                         "mathlib_lookup.md")
        # 可选 language 参数：默认中文；en 时 label 为英文、label_en 不变
        en_catalog = modes.mode_catalog(language="en")
        self.assertEqual(
            [item["label"] for item in en_catalog],
            ["Fill Mechanical Steps", "Explain Lean Error", "Look Up Theorems"])
        self.assertEqual(
            [item["label_en"] for item in en_catalog],
            ["Fill Mechanical Steps", "Explain Lean Error", "Look Up Theorems"])
        zh_catalog = modes.mode_catalog()
        self.assertEqual(zh_catalog[0]["label"], "补充机械步骤")
        self.assertEqual(zh_catalog[0]["label_en"], "Fill Mechanical Steps")


# ---------------------------------------------------------------------------
# prompts：英文加载 / 回退 / 追加 / 缺失检查
# ---------------------------------------------------------------------------


class _PromptFixture(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="prompts_v09_")
        self.base = os.path.join(self.root, "prompts")
        self.en_dir = os.path.join(self.base, "en")
        os.makedirs(self.en_dir)
        self._write("system_prompt.md",
                    "ZH-SYSTEM mode={{mode_label}} id={{mode_id}} date={{today}} "
                    "unknown={{keep}}\n")
        self._write("fill_mechanical.md", "ZH-FILL fill {{mode_label}} {{mode_id}}\n")
        self._write("explain_error.md", "ZH-EXPLAIN explain {{mode_label}}\n")
        self._write("mathlib_lookup.md", "ZH-LOOKUP lookup {{mode_label}}\n")
        self._write("en/system_prompt.md",
                    "EN-SYSTEM mode={{mode_label}} id={{mode_id}} date={{today}} "
                    "unknown={{keep}}\n")
        self._write("en/fill_mechanical.md", "EN-FILL fill {{mode_label}} {{mode_id}}\n")
        self._write("en/explain_error.md", "EN-EXPLAIN explain {{mode_label}}\n")
        self._write("en/mathlib_lookup.md", "EN-LOOKUP lookup {{mode_label}}\n")

    def _write(self, rel, text):
        path = os.path.join(self.base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            fp.write(text)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


class TestPromptsLanguage(_PromptFixture):
    def test_load_english_system_and_modes(self):
        for mode_id, label in (
            ("fill_mechanical", "Fill Mechanical Steps"),
            ("explain_error", "Explain Lean Error"),
            ("mathlib_lookup", "Look Up Theorems"),
        ):
            data = prompts.load_prompts(
                self.root, self.base, mode_id, language="en")
            self.assertEqual(data["warnings"], [])
            self.assertEqual(data["language"], "en")
            self.assertTrue(data["system_path"].endswith(
                os.path.join("en", "system_prompt.md")))
            self.assertTrue(data["mode_path"].endswith(
                os.path.join("en", mode_id + ".md")))
            self.assertEqual(
                data["system"],
                "EN-SYSTEM mode={0} id={1} date={2} unknown={{{{keep}}}}\n".format(
                    label, mode_id, data["variables"]["today"]))
            self.assertIn("{{keep}}", data["system"])
            self.assertTrue(data["mode"].startswith(
                "Current mode: {0} ({1})\n\n".format(label, mode_id)))
            self.assertIn("EN-", data["mode"])
            self.assertIn("fill {0} {1}".format(label, mode_id)
                          if mode_id == "fill_mechanical" else "explain " + label
                          if mode_id == "explain_error" else "lookup " + label,
                          data["mode"])
            self.assertNotIn("ZH-", data["mode"])
            self.assertNotIn("ZH-SYSTEM", data["system"])
            self.assertEqual(data["variables"]["mode_label"], label)
            self.assertEqual(data["variables"]["mode_id"], mode_id)

    def test_load_english_aliases(self):
        for alias in ("en-US", "en_US", "english", "EN"):
            data = prompts.load_prompts(
                self.root, self.base, "mathlib_lookup", language=alias)
            self.assertEqual(data["language"], "en")
            self.assertTrue(data["mode"].startswith(
                "Current mode: Look Up Theorems (mathlib_lookup)"))

    def test_default_chinese_regression(self):
        data = prompts.load_prompts(self.root, self.base, "fill_mechanical")
        self.assertEqual(data["language"], "zh-CN")
        self.assertEqual(data["warnings"], [])
        self.assertTrue(data["system_path"].endswith("system_prompt.md"))
        self.assertFalse(data["system_path"].endswith(os.path.join("en", "system_prompt.md")))
        self.assertTrue(data["mode_path"].endswith("fill_mechanical.md"))
        self.assertIn("ZH-SYSTEM mode=补充机械步骤 id=fill_mechanical", data["system"])
        self.assertIn("ZH-FILL", data["mode"])
        self.assertTrue(data["mode"].startswith(
            "当前模式：补充机械步骤（fill_mechanical）"))
        self.assertNotIn("EN-", data["mode"])
        # 未知语言回退 zh-CN
        data2 = prompts.load_prompts(
            self.root, self.base, "explain_error", language="fr")
        self.assertEqual(data2["language"], "zh-CN")
        self.assertTrue(data2["mode"].startswith(
            "当前模式：解释 Lean 报错（explain_error）"))

    def test_zh_load_ignores_en_files(self):
        data = prompts.load_prompts(
            self.root, self.base, "mathlib_lookup", language="zh-CN")
        self.assertTrue(data["mode"].startswith(
            "当前模式：定理名称查询（mathlib_lookup）"))
        self.assertNotIn("EN-LOOKUP", data["mode"])
        self.assertIn("ZH-LOOKUP", data["mode"])

    def test_missing_english_mode_falls_back_to_chinese_with_warning(self):
        os.remove(os.path.join(self.en_dir, "fill_mechanical.md"))
        with mock.patch.object(prompts, "log_warning") as mocked:
            data = prompts.load_prompts(
                self.root, self.base, "fill_mechanical", language="en")
        self.assertTrue(mocked.called)
        self.assertTrue(data["warnings"])
        warning = "\n".join(data["warnings"])
        self.assertIn("en", warning)
        self.assertIn("fill_mechanical.md", warning)
        self.assertIn("ZH-FILL", data["mode"])
        self.assertNotIn("EN-FILL", data["mode"])
        # 系统提示词仍用英文；标签/前缀仍为英文（混合语言但文件不串）
        self.assertIn("EN-SYSTEM", data["system"])
        self.assertTrue(data["system_path"].endswith(
            os.path.join("en", "system_prompt.md")))
        self.assertTrue(data["mode_path"].endswith("fill_mechanical.md"))
        self.assertFalse(data["mode_path"].endswith(
            os.path.join("en", "fill_mechanical.md")))
        self.assertTrue(data["mode"].startswith(
            "Current mode: Fill Mechanical Steps (fill_mechanical)"))
        self.assertEqual(data["variables"]["mode_label"], "Fill Mechanical Steps")
        # 缺一个英文模式文件不应影响另一个英文模式
        other = prompts.load_prompts(
            self.root, self.base, "explain_error", language="en")
        self.assertIn("EN-EXPLAIN", other["mode"])
        self.assertEqual(other["warnings"], [])

    def test_missing_english_system_falls_back_to_chinese_with_warning(self):
        os.remove(os.path.join(self.en_dir, "system_prompt.md"))
        with mock.patch.object(prompts, "log_warning") as mocked:
            data = prompts.load_prompts(
                self.root, self.base, "mathlib_lookup", language="en")
        self.assertTrue(mocked.called)
        self.assertTrue(data["warnings"])
        self.assertIn("ZH-SYSTEM", data["system"])
        self.assertTrue(data["system_path"].endswith("system_prompt.md"))
        self.assertFalse(data["system_path"].endswith(
            os.path.join("en", "system_prompt.md")))
        self.assertIn("EN-LOOKUP", data["mode"])
        self.assertTrue(data["mode_path"].endswith(
            os.path.join("en", "mathlib_lookup.md")))
        self.assertIn("mode=Look Up Theorems id=mathlib_lookup", data["system"])

    def test_english_missing_entire_en_dir_falls_back_to_chinese(self):
        shutil.rmtree(self.en_dir)
        data = prompts.load_prompts(
            self.root, self.base, "fill_mechanical", language="en")
        self.assertEqual(len(data["warnings"]), 2)
        self.assertIn("ZH-SYSTEM", data["system"])
        self.assertIn("ZH-FILL", data["mode"])
        self.assertTrue(data["mode"].startswith(
            "Current mode: Fill Mechanical Steps (fill_mechanical)"))
        self.assertEqual(data["variables"]["mode_label"], "Fill Mechanical Steps")

    def test_english_missing_both_raises_english_error(self):
        os.remove(os.path.join(self.en_dir, "system_prompt.md"))
        os.remove(os.path.join(self.base, "system_prompt.md"))
        with self.assertRaises(prompts.PromptError) as ctx:
            prompts.load_prompts(
                self.root, self.base, "fill_mechanical", language="en")
        message = str(ctx.exception)
        self.assertIn("System prompt file is missing or unreadable", message)
        self.assertIn("en", message)
        self.assertIn("system_prompt.md", message)
        self.assertIn("Chinese fallback", message)

    def test_english_missing_mode_both_raises_english_error(self):
        os.remove(os.path.join(self.en_dir, "explain_error.md"))
        os.remove(os.path.join(self.base, "explain_error.md"))
        with self.assertRaises(prompts.PromptError) as ctx:
            prompts.load_prompts(
                self.root, self.base, "explain_error", language="en")
        message = str(ctx.exception)
        self.assertIn("Mode prompt file is missing or unreadable", message)
        self.assertIn("explain_error.md", message)
        self.assertIn("Chinese fallback", message)

    def test_chinese_missing_error_unchanged(self):
        os.remove(os.path.join(self.base, "fill_mechanical.md"))
        with self.assertRaises(prompts.PromptError) as ctx:
            prompts.load_prompts(self.root, self.base, "fill_mechanical")
        message = str(ctx.exception)
        self.assertIn("功能提示词文件缺失或不可读", message)
        self.assertIn("fill_mechanical.md", message)

    def test_custom_system_prompt_replaces_english_default_and_appends(self):
        custom_path = os.path.join(self.root, "custom.md")
        with open(custom_path, "w", encoding="utf-8") as fp:
            fp.write("CUSTOM SYSTEM {{mode_label}} {{mode_id}}")
        data = prompts.load_prompts(
            self.root, self.base, "explain_error",
            system_prompt_path_custom=custom_path,
            prompt_append={"general": "GEN RULE", "explain_error": "EXP RULE"},
            language="en",
        )
        self.assertIn("CUSTOM SYSTEM Explain Lean Error explain_error", data["system"])
        self.assertNotIn("EN-SYSTEM", data["system"])
        self.assertNotIn("ZH-SYSTEM", data["system"])
        self.assertEqual(data["system_path"], custom_path)
        self.assertIn(prompts.PROMPT_APPEND_HEADING_EN + "\nGEN RULE",
                      data["system"])
        self.assertIn("EN-EXPLAIN", data["mode"])
        self.assertIn(prompts.PROMPT_APPEND_HEADING_EN + "\nEXP RULE", data["mode"])
        self.assertNotIn("ZH-EXPLAIN", data["mode"])

    def test_custom_system_prompt_missing_english_falls_back_to_english_default(self):
        with mock.patch.object(prompts, "log_warning") as mocked:
            data = prompts.load_prompts(
                self.root, self.base, "fill_mechanical",
                system_prompt_path_custom=os.path.join(self.root, "nope.md"),
                language="en",
            )
        self.assertTrue(mocked.called)
        self.assertIn("EN-SYSTEM", data["system"])
        self.assertTrue(data["warnings"])
        warning = "\n".join(data["warnings"])
        self.assertIn("Custom system prompt could not be read", warning)

    def test_prompt_append_english_heading_and_targets(self):
        data = prompts.load_prompts(
            self.root, self.base, "fill_mechanical",
            prompt_append={
                "general": "GENERAL EN",
                "fill_mechanical": "FILL EN",
                "explain_error": "EXPLAIN EN",
            },
            language="en",
        )
        self.assertIn("EN-FILL", data["mode"])
        self.assertIn("FILL EN", data["mode"])
        self.assertNotIn("EXPLAIN EN", data["mode"])
        self.assertNotIn("GENERAL EN", data["mode"])
        self.assertIn("GENERAL EN", data["system"])
        self.assertIn("EN-SYSTEM", data["system"])
        self.assertNotIn(prompts.PROMPT_APPEND_HEADING, data["system"])
        self.assertIn(prompts.PROMPT_APPEND_HEADING_EN, data["system"])
        # explain 模式只追加 explain 段（general 仍进系统）
        explain = prompts.load_prompts(
            self.root, self.base, "explain_error",
            prompt_append={"general": "GENERAL EN",
                           "fill_mechanical": "FILL EN",
                           "explain_error": "EXPLAIN EN"},
            language="en",
        )
        self.assertIn("EXPLAIN EN", explain["mode"])
        self.assertNotIn("FILL EN", explain["mode"])
        # lookup 无追加键：保持空追加（与中文行为一致）
        lookup = prompts.load_prompts(
            self.root, self.base, "mathlib_lookup",
            prompt_append={"general": "GENERAL EN", "fill_mechanical": "FILL EN",
                           "explain_error": "EXPLAIN EN"},
            language="en",
        )
        self.assertNotIn("GENERAL EN", lookup["mode"])
        self.assertNotIn("FILL EN", lookup["mode"])
        self.assertNotIn("EXPLAIN EN", lookup["mode"])

    def test_prompt_append_zh_heading_unchanged(self):
        data = prompts.load_prompts(
            self.root, self.base, "fill_mechanical",
            prompt_append={"general": "通用 G", "fill_mechanical": "机械 F"})
        self.assertIn(prompts.PROMPT_APPEND_HEADING + "\n通用 G", data["system"])
        self.assertIn(prompts.PROMPT_APPEND_HEADING + "\n机械 F", data["mode"])
        self.assertNotIn(prompts.PROMPT_APPEND_HEADING_EN, data["mode"])

    def test_empty_append_ast_unchanged(self):
        base_en = prompts.load_prompts(self.root, self.base, "fill_mechanical",
                                       language="en")
        appended = prompts.load_prompts(
            self.root, self.base, "fill_mechanical",
            prompt_append={"general": "", "fill_mechanical": "  "},
            language="en")
        self.assertEqual(appended["system"], base_en["system"])
        self.assertEqual(appended["mode"], base_en["mode"])
        base_zh = prompts.load_prompts(self.root, self.base, "fill_mechanical")
        appended_zh = prompts.load_prompts(
            self.root, self.base, "fill_mechanical", prompt_append={})
        self.assertEqual(appended_zh["system"], base_zh["system"])
        self.assertEqual(appended_zh["mode"], base_zh["mode"])

    def test_build_variables_language(self):
        zh = prompts.build_variables("explain_error", today="2026-12-28")
        en = prompts.build_variables("explain_error", today="2026-12-28",
                                     language="en")
        self.assertEqual(sorted(zh.keys()), ["mode_id", "mode_label", "today"])
        self.assertEqual(sorted(en.keys()), ["mode_id", "mode_label", "today"])
        self.assertEqual(zh["mode_label"], "解释 Lean 报错")
        self.assertEqual(en["mode_label"], "Explain Lean Error")
        self.assertEqual(en["mode_id"], "explain_error")
        self.assertEqual(en["today"], "2026-12-28")

    def test_prompt_paths_and_missing_by_language(self):
        en_system = prompts.system_prompt_path(
            self.root, self.base, language="en")
        self.assertEqual(en_system, os.path.join(self.base, "en", "system_prompt.md"))
        self.assertEqual(
            prompts.mode_prompt_path(self.root, self.base, "mathlib_lookup",
                                     language="en"),
            os.path.join(self.base, "en", "mathlib_lookup.md"))
        self.assertEqual(
            prompts.system_prompt_path(self.root, self.base),
            os.path.join(self.base, "system_prompt.md"))
        self.assertEqual(prompts.missing_prompt_files(
            self.root, self.base, language="en"), [])
        self.assertEqual(prompts.missing_prompt_files(
            self.root, self.base, language="zh-CN"), [])
        os.remove(os.path.join(self.en_dir, "mathlib_lookup.md"))
        missing_en = prompts.missing_prompt_files(
            self.root, self.base, language="en")
        self.assertEqual(
            missing_en, [os.path.join(self.en_dir, "mathlib_lookup.md")])
        self.assertEqual(prompts.missing_prompt_files(
            self.root, self.base, language="zh-CN"), [])

    def test_missing_prompt_files_empty_root_by_language(self):
        empty_root = tempfile.mkdtemp(prefix="prompts_v09_empty_")
        try:
            zh_missing = prompts.missing_prompt_files(empty_root)
            en_missing = prompts.missing_prompt_files(
                empty_root, language="en")
            self.assertEqual(len(zh_missing), 4)
            self.assertEqual(len(en_missing), 4)
            self.assertTrue(all(os.path.join("prompts", "en") in path
                                for path in en_missing))
            self.assertTrue(all(os.path.join("prompts", "en") not in path
                                for path in zh_missing))
            self.assertEqual(
                sorted(os.path.basename(p) for p in en_missing),
                ["explain_error.md", "fill_mechanical.md", "mathlib_lookup.md",
                 "system_prompt.md"])
        finally:
            shutil.rmtree(empty_root, ignore_errors=True)


@unittest.skipUnless(
    os.path.isdir(os.path.join(_REAL_PROMPTS_DIR, "en")),
    "prompts/en 尚未落盘（由 prompts-v09 提供）",
)
class TestRealEnglishPrompts(unittest.TestCase):
    def test_real_english_prompts_exist_and_load(self):
        missing = prompts.missing_prompt_files(
            _PROJECT_ROOT, _REAL_PROMPTS_DIR, language="en")
        self.assertEqual(missing, [])
        for mode_id, label in (
            ("fill_mechanical", "Fill Mechanical Steps"),
            ("explain_error", "Explain Lean Error"),
            ("mathlib_lookup", "Look Up Theorems"),
        ):
            data = prompts.load_prompts(
                _PROJECT_ROOT, _REAL_PROMPTS_DIR, mode=mode_id, language="en")
            self.assertEqual(data["warnings"], [])
            self.assertTrue(data["mode"].startswith(
                "Current mode: {0} ({1})".format(label, mode_id)))
            self.assertTrue(data["system"].startswith(
                "# Role: Lean 4 + Mathlib Proof Assistant"))
            self.assertIn("Always reply in English", data["system"])
            self.assertIn("Always reply in English", data["mode"])
            self.assertNotIn("{{mode_label}}", data["system"])
            self.assertNotIn("{{mode_id}}", data["system"])
            self.assertNotIn("{{today}}", data["system"])
            self.assertEqual(data["variables"]["mode_label"], label)
            self.assertTrue(data["system_path"].endswith(
                os.path.join("prompts", "en", "system_prompt.md")))
            self.assertTrue(data["mode_path"].endswith(
                os.path.join("prompts", "en", mode_id + ".md")))
            self.assertNotIn("当前模式：", data["mode"])
        lookup = prompts.load_prompts(
            _PROJECT_ROOT, _REAL_PROMPTS_DIR, mode="mathlib_lookup", language="en")
        self.assertIn("mathlib-query", lookup["system"])
        self.assertIn("mathlib-query", lookup["mode"])
        self.assertIn("Even.add", lookup["mode"])
        fill = prompts.load_prompts(
            _PROJECT_ROOT, _REAL_PROMPTS_DIR, mode="fill_mechanical", language="en")
        self.assertIn("mathlib-query", fill["mode"])
        self.assertIn("10 lines", fill["mode"])
        explain = prompts.load_prompts(
            _PROJECT_ROOT, _REAL_PROMPTS_DIR, mode="explain_error", language="en")
        self.assertIn("mathlib-query", explain["mode"])
        self.assertIn("explain **only that error**", explain["mode"])
        # 中文仍按 zh 路径加载（不被 en 目录劫持）
        zh = prompts.load_prompts(
            _PROJECT_ROOT, _REAL_PROMPTS_DIR, mode="fill_mechanical")
        self.assertIn("当前模式：补充机械步骤（fill_mechanical）", zh["mode"])
        self.assertTrue(zh["mode_path"].endswith("fill_mechanical.md"))
        self.assertFalse(zh["mode_path"].endswith(
            os.path.join("en", "fill_mechanical.md")))

    def test_real_prompts_english_append_and_custom_system(self):
        data = prompts.load_prompts(
            _PROJECT_ROOT, _REAL_PROMPTS_DIR, mode="mathlib_lookup",
            prompt_append={"general": "Always mention module names."},
            language="en")
        self.assertIn("Always mention module names.", data["system"])
        self.assertIn(prompts.PROMPT_APPEND_HEADING_EN, data["system"])
        custom = os.path.join(tempfile.mkdtemp(prefix="prompts_v09_custom_"),
                              "custom.md")
        try:
            with open(custom, "w", encoding="utf-8") as fp:
                fp.write("CUSTOM SYSTEM PROMPT for {{mode_label}}")
            with mock.patch.object(prompts, "log_warning"):
                replaced = prompts.load_prompts(
                    _PROJECT_ROOT, _REAL_PROMPTS_DIR, mode="explain_error",
                    system_prompt_path_custom=custom, language="en")
            self.assertIn("CUSTOM SYSTEM PROMPT for Explain Lean Error",
                          replaced["system"])
            self.assertNotIn("# Role: Lean 4", replaced["system"])
            self.assertIn("Current mode: Explain Lean Error (explain_error)",
                          replaced["mode"])
            self.assertIn("Always reply in English", replaced["mode"])
        finally:
            shutil.rmtree(os.path.dirname(custom), ignore_errors=True)


    def test_run_chat_uses_real_english_prompts_and_context(self):
        """真实 prompts/en 经 run_chat 进入请求 messages（不 mock load_prompts）。"""
        events = []
        factory, calls = _text_factory([FINAL_ANSWER_EN])
        with mock.patch.object(agent.llm_client, "stream_chat", side_effect=factory), \
                mock.patch.object(agent.config, "resolve_api_key",
                                  return_value="sk-test"), \
                mock.patch.object(agent.config, "resolve_base_url",
                                  return_value="https://api.example.com"):
            agent.run_chat(
                {
                    "mode": "mathlib_lookup",
                    "text": "Which Mathlib theorem states that the sum of two even "
                            "numbers is even?",
                    "context": {"file_name": "Even.lean",
                                "file_content": CONTEXT_FILE},
                    "options": {"language": "en", "max_tokens": 4096},
                },
                events.append, threading.Event(),
                project_root=_PROJECT_ROOT, prompts_dir=_REAL_PROMPTS_DIR,
            )
        done = [e for e in events if e.get("event") == "done"][-1]
        self.assertEqual(done["language"], "en")
        self.assertEqual(done["text"], FINAL_ANSWER_EN)
        self.assertIn("The theorem lookup mode does not require Lean compilation",
                      done["lean"]["note"])
        self.assertFalse(_has_cjk(done["lean"]["note"]))
        start = [e for e in events if e.get("event") == "start"][0]
        self.assertEqual(start["language"], "en")
        messages = calls[0]["messages"]
        self.assertTrue(messages[0]["content"].startswith(
            "# Role: Lean 4 + Mathlib Proof Assistant"))
        self.assertIn("Always reply in English", messages[0]["content"])
        self.assertTrue(messages[1]["content"].startswith(
            "Current mode: Look Up Theorems (mathlib_lookup)"))
        self.assertIn("Always reply in English", messages[1]["content"])
        user_content = messages[-1]["content"]
        self.assertIn("【Current File】Even.lean", user_content)
        self.assertIn("【User Request】\nWhich Mathlib theorem states", user_content)
        self.assertNotIn("【当前文件】", user_content)
        self.assertNotIn("【用户请求】", user_content)


# ---------------------------------------------------------------------------
# mechanical / mathlib_lookup 文案
# ---------------------------------------------------------------------------


class TestMechanicalLanguage(unittest.TestCase):
    ORIGINAL = "import Mathlib\n\ntheorem t : True := by\n  sorry\n"

    def _long_final(self):
        lines = ["import Mathlib", "", "theorem t : True := by"]
        for index in range(10):
            lines.append("  have h{0} : True := by trivial".format(index))
        lines.append("  trivial")
        return "\n".join(lines) + "\n"

    def test_english_notes_and_reasons(self):
        evaluation = mechanical.analyze_mechanical_completion(
            self.ORIGINAL, self._long_final(), language="en")
        self.assertTrue(evaluation["reverted"])
        self.assertEqual(evaluation["revert_count"], 1)
        reason = evaluation["reverted"][0]["reason"]
        self.assertIn("A hole added", reason)
        self.assertIn("not a mechanical step", reason)
        self.assertIn("reverted the declaration to the original sorry", reason)
        self.assertFalse(_has_cjk(reason))
        self.assertIn("Reverted 1 non-mechanical declaration(s)", evaluation["note"])
        self.assertFalse(_has_cjk(evaluation["note"]))

    def test_chinese_default_notes_unchanged(self):
        evaluation = mechanical.analyze_mechanical_completion(
            self.ORIGINAL, self._long_final())
        self.assertIn("不属于机械步骤", evaluation["reverted"][0]["reason"])
        self.assertIn("已把 1 个非机械声明回退为原始 sorry 版本", evaluation["note"])

    def test_no_original_note_english(self):
        evaluation = mechanical.analyze_mechanical_completion(
            "", self.ORIGINAL, language="en")
        self.assertIn("No current file content", evaluation["note"])
        self.assertFalse(_has_cjk(evaluation["note"]))

    def test_identical_file_note_english(self):
        evaluation = mechanical.analyze_mechanical_completion(
            self.ORIGINAL, self.ORIGINAL, language="en")
        self.assertIn("identical to the original file", evaluation["note"])


class TestMathlibLookupLanguage(unittest.TestCase):
    def test_validate_args_english(self):
        zh = mathlib_lookup._validate_lookup_args("x", 3)
        en = mathlib_lookup._validate_lookup_args("x", 3, language="en")
        self.assertIn("必须是字符串数组", zh["errors"][0])
        self.assertIn("must be an array of strings", en["errors"][0])
        self.assertIn("must be an array of strings", en["errors"][1])
        self.assertFalse(_has_cjk(" ".join(en["errors"])))

    def test_lookup_bad_payload_english_and_default_chinese(self):
        en = mathlib_lookup.lookup(names="not-a-list", queries=123, language="en")
        self.assertFalse(en["ok"])
        self.assertTrue(en["errors"])
        self.assertFalse(_has_cjk(" ".join(en["errors"])))
        self.assertTrue(any("names must be an array of strings" in err
                            for err in en["errors"]))
        zh = mathlib_lookup.lookup(names="not-a-list", queries=123)
        self.assertTrue(any("names 必须是字符串数组" in err for err in zh["errors"]))

    def test_loogle_error_english(self):
        en = mathlib_lookup.loogle_search("   ", language="en")
        self.assertFalse(en["ok"])
        self.assertEqual(en["error"], "Loogle query must not be empty")
        zh = mathlib_lookup.loogle_search("   ")
        self.assertEqual(zh["error"], "Loogle 查询不能为空")

    def test_missing_reason_english(self):
        entry = {"error": "Unknown constant `Nat.fake`"}
        self.assertIn("本地 Mathlib 未找到该名字",
                      mathlib_lookup._missing_reason(entry))
        en = mathlib_lookup._missing_reason(entry, language="en")
        self.assertIn("Name not found in local Mathlib", en)
        self.assertIn("Unknown constant", en)
        en_unverified = mathlib_lookup._missing_reason(
            {"error": "Local Lean #check did not complete verification"},
            language="en")
        self.assertIn("Name not found in local Mathlib", en_unverified)
        self.assertFalse(_has_cjk(en))
        self.assertFalse(_has_cjk(en_unverified))

    def test_verify_names_no_env_english(self):
        mathlib_lookup.clear_verify_cache()
        with mock.patch.object(mathlib_lookup.lean_runner, "find_env",
                               return_value=None):
            en = mathlib_lookup.verify_names(
                ["Even.add"], "/tmp/project", language="en")
        self.assertFalse(en["local_verified"])
        self.assertTrue(en["errors"])
        self.assertIn("No usable Lean environment found", en["errors"][0])
        self.assertFalse(_has_cjk(" ".join(en["errors"])))
        with mock.patch.object(mathlib_lookup.lean_runner, "find_env",
                               return_value=None):
            zh = mathlib_lookup.verify_names(["Even.add"], "/tmp/project")
        self.assertIn("未找到可用的 Lean 环境", zh["errors"][0])

    def test_lookup_invalid_name_missing_reason_english(self):
        local = {"local_verified": False, "results": [], "errors": []}
        fake_loogle = mock.Mock(return_value={
            "ok": True, "query": "bad name", "count": 0, "header": "",
            "hits": [], "error": "", "suggestions": [], "kind": ""})
        with mock.patch.object(mathlib_lookup, "verify_names", return_value=local), \
                mock.patch.object(mathlib_lookup, "loogle_search", fake_loogle):
            result = mathlib_lookup.lookup(names=["bad name"], language="en")
        self.assertEqual(result["missing"][0]["name"], "bad name")
        self.assertIn("invalid theorem name", result["missing"][0]["reason"])
        self.assertFalse(_has_cjk(result["missing"][0]["reason"]))
        self.assertIn("Ignored invalid theorem name", result["errors"][0])
        self.assertFalse(_has_cjk(" ".join(result["errors"])))


# ---------------------------------------------------------------------------
# agent：上下文 / 格式化 / 提示词 / options
# ---------------------------------------------------------------------------


class TestAgentContextEnglish(unittest.TestCase):
    def _context(self):
        return {
            "file_name": "Foo.lean",
            "file_content": "import Mathlib\n\ntheorem t : True := by\n  sorry\n",
            "selection": "theorem t : True := by\n  sorry",
            "cursor_line": 3,
            "diagnostics": [{"line": 4, "column": 2, "severity": "error",
                             "message": "type mismatch"}],
            "goals": {"rendered": "```lean\n⊢ True\n```"},
        }

    def test_english_headings_and_notes(self):
        text = agent.build_user_message(
            "Please explain this error.", self._context(), language="en")
        for heading in ("【Current File】", "【Selected Code】",
                        "【Lean Diagnostics】", "【Current Goal State (Lean LSP)】",
                        "【User Request】"):
            self.assertIn(heading, text)
        for chinese in ("【当前文件】", "【选中的代码】", "【Lean 诊断】",
                        "【当前目标状态（Lean LSP）】", "【用户请求】"):
            self.assertNotIn(chinese, text)
        self.assertIn("(4 lines; the line-number prefix `12| ` is only for locating; "
                      "do not include line numbers when outputting code)", text)
        self.assertIn("- 4:2 error: type mismatch", text)
        self.assertIn("⊢ True", text)
        self.assertTrue(text.endswith("【User Request】\nPlease explain this error."))

    def test_english_selection_only(self):
        ctx = {
            "file_name": "Foo.lean",
            "selection": "theorem t : True := by\n  sorry",
            "selection_only": True,
            "selection_start_line": 3,
            "selection_end_line": 4,
            "full_file_content": "SECRET_FULL_FILE_CONTENT",
        }
        text = agent.build_user_message("Explain", ctx, language="en")
        self.assertIn("【Selected Code】", text)
        self.assertIn("file Foo.lean, lines 3–4; the user selected only this part; "
                      "unselected content was not sent", text)
        self.assertNotIn("【Current File】", text)
        self.assertNotIn("SECRET_FULL_FILE_CONTENT", text)
        self.assertNotIn("【当前文件】", text)

    def test_default_chinese_headings_unchanged(self):
        text = agent.build_user_message("请解释", self._context())
        for heading in ("【当前文件】", "【选中的代码】", "【Lean 诊断】",
                        "【当前目标状态（Lean LSP）】", "【用户请求】"):
            self.assertIn(heading, text)
        self.assertIn("（共 4 行；行号前缀 `12| ` 仅用于定位，输出代码时不要带行号）", text)
        self.assertNotIn("【Current File】", text)

    def test_english_file_truncation_notes(self):
        lines = ["line {0}".format(i) for i in range(1, 1600)]
        ctx = {"file_name": "Big.lean", "file_content": "\n".join(lines)}
        text = agent.build_user_message("x", ctx, language="en")
        self.assertIn("【Current File】Big.lean (1599 lines;", text)
        self.assertIn("middle: omitted 599 line(s) at lines 501–1099", text)
        self.assertFalse(_has_cjk(text))
        zh = agent.build_user_message("x", ctx)
        self.assertIn("【当前文件】Big.lean（共 1599 行；", zh)
        self.assertIn("中间省略 599 行：第 501–1099 行", zh)

    def test_english_goals_and_truncation(self):
        long_goal = "⊢ " + "x" * 2100
        text = agent.format_goals_context({"goals": [long_goal]}, language="en")
        self.assertTrue(text.startswith("【Current Goal State (Lean LSP)】"))
        self.assertIn("\n… (truncated)", text)
        self.assertFalse(_has_cjk(text))
        zh = agent.format_goals_context({"goals": [long_goal]})
        self.assertTrue(zh.startswith("【当前目标状态（Lean LSP）】"))
        self.assertIn("\n…（已截断）", zh)

    def test_english_selection_context(self):
        text = agent.format_selection_context(
            "X.lean", "example : True := rfl", 12, 18, language="en")
        self.assertTrue(text.startswith(
            "【Selected Code】(file X.lean, lines 12–18; the user selected only "
            "this part; unselected content was not sent)"))
        self.assertNotIn("当前", text)
        zh = agent.format_selection_context("X.lean", "example : True := rfl", 12, 18)
        self.assertTrue(zh.startswith(
            "【选中的代码】（文件 X.lean，第 12–18 行；用户只选中了这部分，未选中内容未发送）"))

    def test_build_messages_passes_language(self):
        shared = {"file_name": "Foo.lean", "file_content": "theorem t : True := by\n  sorry"}
        msgs_en = agent.build_messages(
            {"system": "S", "mode": "M"}, [], "Explain", shared, 8, language="en")
        self.assertIn("【Current File】", msgs_en[-1]["content"])
        self.assertIn("【User Request】", msgs_en[-1]["content"])
        msgs_zh = agent.build_messages(
            {"system": "S", "mode": "M"}, [], "请解释", shared, 8)
        self.assertIn("【当前文件】", msgs_zh[-1]["content"])
        self.assertIn("【用户请求】", msgs_zh[-1]["content"])

    def test_english_diagnostics_only_one(self):
        ctx = {
            "file_name": "One.lean",
            "file_content": "example : True := by\n  sorry\n",
            "diagnostics": [{"line": 2, "column": 2, "severity": "error",
                             "message": "only this error"}],
        }
        text = agent.build_user_message("Explain only this error", ctx, language="en")
        self.assertIn("【Lean Diagnostics】\n- 2:2 error: only this error", text)
        self.assertEqual(text.count("error:"), 1)


class TestAgentFormattingEnglish(unittest.TestCase):
    def test_lookup_result_message_english(self):
        result = {
            "ok": True,
            "verified": [{
                "name": "Even.add", "type": EVEN_ADD_TYPE,
                "module": "Mathlib.Algebra.Group.Even", "doc": "",
                "source": "local", "verified": True,
            }],
            "missing": [{"name": "Nat.fake",
                         "reason": "Name not found in local Mathlib"}],
            "related": [{
                "name": "Even.other", "type": "T", "module": "M", "doc": "",
                "source": "loogle", "verified": False,
            }],
            "errors": ["Loogle query \"Even.add\" failed: unknown error"],
            "local_verified": True, "loogle_ok": True,
            "suggestions": ['"Even.add"'],
        }
        text = agent.format_lookup_result_message(
            result, round_index=1, remaining_rounds=1, language="en")
        for expected in (
            "【Mathlib Verification Results (Round 1)】",
            "1. Local Lean #check (authoritative for this machine's Mathlib)",
            "- ✅ `Even.add` : " + EVEN_ADD_TYPE
            + " — module: Mathlib.Algebra.Group.Even",
            "- ❌ `Nat.fake` : Name not found in local Mathlib",
            "2. Loogle search (external query API; names not verified by local "
            "#check are candidates only)",
            "- `Even.other` — type: T — module: M",
            "Additional information (lookup notes/errors):",
            "- Loogle query \"Even.add\" failed: unknown error",
            "- Suggested Loogle keywords: \"Even.add\"",
            "Note: types follow local #check;",
            "Based on the verification results above, continue and complete the "
            "user's original request",
            "At most 1 verification round(s) remain after this one.",
        ):
            self.assertIn(expected, text)
        self.assertFalse(_has_cjk(text))

    def test_lookup_result_message_no_remaining_rounds_english(self):
        text = agent.format_lookup_result_message(
            {"verified": [], "missing": [], "related": [],
             "local_verified": False, "errors": ["No usable Lean environment found; "
                                                 "cannot run local #check verification"]},
            round_index=2, remaining_rounds=0, language="en")
        self.assertIn("Local Lean #check was not run: No usable Lean environment found",
                      text)
        self.assertIn("Verification rounds are exhausted: do not send any more "
                      "mathlib-query blocks", text)
        self.assertIn("- (No Loogle hits.)", text)
        self.assertFalse(_has_cjk(text))
        # 本地已核实但本轮没有提交名字时的提示（中文同结构）
        none_submitted = agent.format_lookup_result_message(
            {"verified": [], "missing": [], "related": [],
             "local_verified": True, "errors": []},
            round_index=1, remaining_rounds=0, language="en")
        self.assertIn("- (No theorem names were submitted for local #check in this "
                      "round.)", none_submitted)
        self.assertIn("Verification rounds are exhausted", none_submitted)

    def test_lookup_result_message_zh_default(self):
        result = {
            "verified": [{"name": "Even.add", "type": EVEN_ADD_TYPE,
                          "module": "M", "doc": ""}],
            "missing": [], "related": [], "errors": [],
            "local_verified": True, "loogle_ok": True,
        }
        text = agent.format_lookup_result_message(
            result, round_index=1, remaining_rounds=2)
        self.assertTrue(text.startswith("【Mathlib 查证结果（第 1 轮）】"))
        self.assertIn("一、本地 Lean #check（本机 Mathlib 权威）", text)
        self.assertIn("- ✅ `Even.add` : " + EVEN_ADD_TYPE + " — 模块：M", text)
        self.assertIn("二、Loogle 检索（外部查询接口；本地 #check 未核实者仅作候选）", text)
        self.assertIn("- （无 Loogle 命中）", text)
        self.assertIn("说明：类型以本地 #check 为准", text)
        self.assertIn("本轮之后最多还能查证 2 轮。", text)

    def test_name_repair_section_english(self):
        result = {
            "verified": [{"name": "Nat.add_comm", "type": "T", "module": "M",
                          "doc": ""}],
            "missing": [], "related": [], "errors": [],
            "local_verified": True, "loogle_ok": True,
        }
        text = agent.format_name_repair_section(
            result, ["Nat.fake_add_comm"], language="en")
        self.assertIn("【Theorem Name Verification Results】", text)
        self.assertIn("Unknown names in the previous Lean errors: `Nat.fake_add_comm`. "
                      "The backend looked them up automatically", text)
        self.assertIn("1. Local Lean #check", text)
        self.assertIn("`-- TODO: needs verification`", text)
        self.assertFalse(_has_cjk(text))

        empty = agent.format_name_repair_section(
            {"verified": [], "related": [], "errors": ["Loogle query failed"]},
            ["Nat.fake_add_comm"], language="en")
        self.assertIn("No close candidates found; switch to a more general tactic",
                      empty)
        self.assertIn("(lookup notes: Loogle query failed)", empty)
        self.assertFalse(_has_cjk(empty))

    def test_name_repair_section_zh_default(self):
        result = {
            "verified": [{"name": "Nat.add_comm", "type": "T", "module": "M",
                          "doc": ""}],
            "missing": [], "related": [], "errors": [],
            "local_verified": True, "loogle_ok": True,
        }
        text = agent.format_name_repair_section(result, ["Nat.fake_add_comm"])
        self.assertTrue(text.startswith("【定理名查证结果】"))
        self.assertIn("上一轮 Lean 报错中的未知名字：`Nat.fake_add_comm`", text)
        self.assertIn("`-- TODO: 待查证`", text)

    def test_extract_mathlib_queries_errors_english(self):
        raw = "```mathlib-query\n{not json}\n```\n"
        en = agent.extract_mathlib_queries(raw, language="en")
        self.assertTrue(en["errors"])
        joined = "\n".join(en["errors"])
        self.assertIn("mathlib-query block 1 has invalid JSON", joined)
        self.assertIn("strict JSON is required", joined)
        self.assertFalse(_has_cjk(joined))
        zh = agent.extract_mathlib_queries(raw)
        self.assertIn("第 1 个 mathlib-query 块 JSON 解析失败", zh["errors"][0])

    def test_validate_mathlib_query_payload_english(self):
        _, _, errors = agent._validate_mathlib_query_payload(
            {"names": ["bad name", 3], "queries": "x"}, index=2, language="en")
        joined = "\n".join(errors)
        self.assertIn("mathlib-query block 2:", joined)
        self.assertIn("is not a valid Lean constant name", joined)
        self.assertIn("names item 2 must be a string", joined)
        self.assertIn("queries must be an array of strings", joined)
        self.assertFalse(_has_cjk(joined))

    def test_lean_error_lines_and_fix_prompt_english(self):
        errors = [{"line": 2, "column": 1, "severity": "error",
                   "message": "type mismatch"}]
        detail = agent._format_lean_error_lines(errors, language="en")
        self.assertEqual(detail, "- checked code line 3, column 2 [error] type mismatch")
        prompt = agent._build_lean_fix_prompt(
            errors, "example : True := by\n  exact 1",
            target=agent.CHECK_TARGET_FULL_FILE, language="en")
        self.assertIn("failed local Lean verification", prompt)
        self.assertIn("This check ran on the **full file**.", prompt)
        self.assertIn("briefly explain in English what you changed", prompt)
        self.assertIn("Original checked code:", prompt)
        self.assertFalse(_has_cjk(prompt))
        no_code = agent._build_lean_no_code_prompt(
            {"truncated": True, "reasons": ["finish_reason=length (hit max_tokens)"]},
            language="en")
        self.assertIn("truncated or incomplete", no_code)
        self.assertIn("**Output only one complete ```lean code block**", no_code)
        self.assertFalse(_has_cjk(no_code))

    def test_fill_prompts_english(self):
        errors = [{"line": 3, "column": 2, "severity": "error",
                   "message": "unknown identifier 'Nat.fake'"}]
        prepared = agent.prepare_check_code(
            "```lean\nimport Mathlib\n\ntheorem t : True := by\n  exact Nat.fake\n```\n",
            {"file_name": "A.lean",
             "file_content": "import Mathlib\n\ntheorem t : True := by\n  sorry\n"},
            is_mathlib=True,
        )
        fix = agent._build_fill_fix_prompt(
            errors, prepared, {"truncated": False, "reasons": []},
            name_repair_section="【Theorem Name Verification Results】",
            language="en")
        self.assertIn("automatic fix round for fill_mechanical", fix)
        self.assertIn("Only fill **mechanical steps**", fix)
        self.assertIn("【Theorem Name Verification Results】", fix)
        self.assertFalse(_has_cjk(fix))
        no_code = agent._build_fill_no_code_prompt(
            {"truncated": False, "reasons": []}, has_original_file=True,
            language="en")
        self.assertIn("full modified content of the current file", no_code)
        self.assertIn("keep `sorry` and add `-- TODO:`", no_code)
        self.assertFalse(_has_cjk(no_code))

    def test_fill_success_fallback_attempt_text_english(self):
        original = "import Mathlib\n\ntheorem t : True := by\n  sorry\n"
        final = "import Mathlib\n\ntheorem t : True := by\n  trivial\n"
        evaluation = mechanical.analyze_mechanical_completion(
            original, final, language="en")
        info = {"filled": evaluation["filled"], "reverted": evaluation["reverted"],
                "note": evaluation["note"]}
        text = agent._build_fill_success_text(
            "All holes filled.", evaluation, info, language="en")
        self.assertIn("All holes filled.", text)
        self.assertIn("> Filled 1 mechanical step(s) (1 declaration(s), 1 proof line(s) "
                      "added). The complete modified file is below (ready to apply):",
                      text)
        self.assertIn("```lean\n" + final.rstrip("\n") + "\n```", text)
        self.assertFalse(_has_cjk(text))

        fallback = agent._build_fill_fallback_text(
            "Lean verification still did not pass within 3 compilation attempts",
            original, language="en")
        self.assertIn("within 3 compilation attempts", fallback)
        self.assertIn("reverted to the original file", fallback)
        self.assertIn("The original file content is below (unchanged):", fallback)
        self.assertFalse(_has_cjk(fallback))

        prepared_full = {"target": agent.CHECK_TARGET_FULL_FILE}
        self.assertEqual(
            agent._fill_attempt_status_text(1, prepared_full, language="en"),
            "Compile attempt 1/3: verifying the full modified file with Lean…")
        prepared_spliced = {"target": agent.CHECK_TARGET_SPLICED}
        self.assertIn(
            "the answer fragment spliced into the current file",
            agent._fill_attempt_status_text(2, prepared_spliced, language="en"))
        self.assertEqual(
            agent._fill_attempt_status_text(1, {"target": agent.CHECK_TARGET_SPLICED}),
            "第 1/3 次编译尝试：正在用 Lean 校验已把回答片段拼进当前文件…")

    def test_fill_success_text_zh_default_unchanged(self):
        original = "import Mathlib\n\ntheorem t : True := by\n  sorry\n"
        final = "import Mathlib\n\ntheorem t : True := by\n  trivial\n"
        evaluation = mechanical.analyze_mechanical_completion(original, final)
        info = {"filled": evaluation["filled"], "reverted": evaluation["reverted"],
                "note": evaluation["note"]}
        text = agent._build_fill_success_text("已补全。", evaluation, info)
        self.assertIn("> 已补全 1 处机械步骤（1 个声明，共新增 1 行证明）。"
                      "完整修改后的文件如下（可直接应用修改）：", text)
        self.assertIn("已补全。", text)

    def test_lean_info_notes_and_truncation_english(self):
        en = agent.explain_lean_info("answer", language="en")
        self.assertEqual(
            en["note"],
            "The error-explanation mode does not require Lean compilation; "
            "automatic Lean checking was not run (checked=false)")
        self.assertFalse(_has_cjk(en["note"]))
        lookup = agent.mathlib_lookup_lean_info("answer", language="en")
        self.assertEqual(
            lookup["note"],
            "The theorem lookup mode does not require Lean compilation; automatic "
            "Lean checking was not run (checked=false)")
        self.assertFalse(_has_cjk(lookup["note"]))
        zh = agent.explain_lean_info("answer")
        self.assertIn("解释报错模式不要求 Lean 编译", zh["note"])
        zh_lookup = agent.mathlib_lookup_lean_info("answer")
        self.assertIn("定理名称查询模式不要求 Lean 编译", zh_lookup["note"])

        trunc = agent.detect_output_truncation(
            "text\n```lean\nexample : True := by\n  trivial", "length",
            language="en")
        self.assertTrue(trunc["truncated"])
        self.assertIn("finish_reason=length (hit max_tokens)", trunc["reasons"])
        self.assertIn("unclosed ``` code fence", trunc["reasons"])
        self.assertFalse(_has_cjk(" ".join(trunc["reasons"])))
        self.assertEqual(agent.truncation_reason_text(trunc, language="en"),
                         "finish_reason=length (hit max_tokens), "
                         "unclosed ``` code fence")
        info = agent.explain_lean_info(
            "text\n```lean\nexample : True := by\n  trivial", "length",
            language="en")
        self.assertTrue(info["truncated"])
        self.assertFalse(_has_cjk(" ".join(info["truncation"]["reasons"])))
        zh_trunc = agent.detect_output_truncation(
            "text\n```lean\nexample : True := by\n  trivial", "length")
        self.assertIn("finish_reason=length（达到 max_tokens）", zh_trunc["reasons"])

    def test_record_generation_round_english(self):
        lean_info = agent._base_lean()
        agent._record_generation_round(
            lean_info,
            {"truncated": True, "reasons": ["finish_reason=length (hit max_tokens)"]},
            "length", 4096, language="en")
        message = lean_info["rounds"][0]["errors"][0]["message"]
        self.assertEqual(
            message,
            "This round's answer contained no verifiable Lean code block "
            "(output may be truncated: finish_reason=length (hit max_tokens))")
        self.assertFalse(_has_cjk(message))
        lean_info_zh = agent._base_lean()
        agent._record_generation_round(lean_info_zh, None, "stop", 4096)
        self.assertEqual(
            lean_info_zh["rounds"][0]["errors"][0]["message"],
            "本轮回答没有可校验的 Lean 代码块")


class TestLanguageOptions(unittest.TestCase):
    def test_default_options_language(self):
        self.assertEqual(agent.DEFAULT_OPTIONS["language"], "zh-CN")
        options = agent.normalize_options(None)
        self.assertEqual(options["language"], "zh-CN")

    def test_language_aliases_normalized(self):
        for value in ("en", "en-US", "en_US", "english", "EN"):
            self.assertEqual(
                agent.normalize_options({"language": value})["language"], "en",
                value)
        for value in ("zh-CN", "zh", "zh-Hans", "fr", "", None, 123):
            self.assertEqual(
                agent.normalize_options({"language": value})["language"],
                "zh-CN", repr(value))

    def test_start_done_carry_language_default_zh(self):
        run = _run_chat(
            ["Hi."],
            {"mode": "explain_error", "text": "hello"},
        )
        done = run["harness"].done()
        self.assertEqual(done["language"], "zh-CN")
        self.assertEqual(run["harness"].start()["language"], "zh-CN")
        self.assertEqual(
            run["load"].call_args.kwargs["language"], "zh-CN")

    def test_start_done_carry_language_en(self):
        run = _run_chat(
            ["Hello."],
            _payload("explain_error", "say hi", context_content=CONTEXT_FILE),
            prompt_data_en=True,
        )
        done = run["harness"].done()
        self.assertEqual(done["language"], "en")
        self.assertEqual(run["harness"].start()["language"], "en")
        self.assertEqual(run["load"].call_args.kwargs["language"], "en")
        # 英文提示词（mock）与英文上下文块进入请求 messages
        messages = run["calls"][0]["messages"]
        self.assertEqual(messages[0]["content"], "EN SYSTEM PROMPT")
        self.assertEqual(messages[1]["content"],
                         "Current mode: Look Up Theorems (mathlib_lookup)")
        self.assertIn("【User Request】\nsay hi", messages[-1]["content"])


# ---------------------------------------------------------------------------
# run_chat：英文 full flow / 错误事件 / 中文回归
# ---------------------------------------------------------------------------


class TestEnglishRunChat(unittest.TestCase):
    def test_lookup_mode_english_tool_loop(self):
        payload = _payload("mathlib_lookup", "Which theorem proves Even a + b?",
                           context_content="theorem q : True := by\n  sorry\n")
        run = _run_chat(
            [QUERY_ROUND, FINAL_ANSWER_EN], payload, prompt_data_en=True,
            lookup_result=dict(DEFAULT_LOOKUP))
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(done["language"], "en")
        self.assertEqual(done["lean"]["mode"], "mathlib_lookup")
        self.assertFalse(done["lean"]["checked"])
        self.assertIn("The theorem lookup mode does not require Lean compilation",
                      done["lean"]["note"])
        self.assertFalse(_has_cjk(done["lean"]["note"]))
        self.assertEqual(done["text"], FINAL_ANSWER_EN)
        self.assertNotIn("mathlib-query", done["text"])
        self.assertEqual(done["lean"]["query_rounds"], 1)
        self.assertEqual(
            done["lean"]["mathlib_lookups"][0]["verified"], ["Even.add"])
        # status / 查证结果 / msgs 全部英文
        self.assertEqual(
            harness.statuses(),
            ["Looking up Mathlib theorem names (local #check + Loogle)…"])
        self.assertEqual(len(run["calls"]), 2)
        feedback = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("【Mathlib Verification Results (Round 1)】", feedback)
        self.assertIn("1. Local Lean #check (authoritative for this machine's Mathlib)",
                      feedback)
        self.assertIn("- ✅ `Even.add` : " + EVEN_ADD_TYPE
                      + " — module: Mathlib.Algebra.Group.Even", feedback)
        self.assertIn("2. Loogle search (external query API;", feedback)
        self.assertIn("Note: types follow local #check;", feedback)
        self.assertIn("At most 1 verification round(s) remain after this one.",
                      feedback)
        self.assertFalse(_has_cjk(feedback))
        # 首轮 messages：英文提示词 + 英文上下文标题
        first_messages = run["calls"][0]["messages"]
        self.assertEqual(first_messages[0]["content"], "EN SYSTEM PROMPT")
        self.assertIn("【Current File】Exercises.lean", first_messages[-1]["content"])
        self.assertIn("【User Request】\nWhich theorem proves Even a + b?",
                      first_messages[-1]["content"])
        # 查证调用带 language=en
        kwargs = run["lookup"].call_args.kwargs
        self.assertEqual(kwargs["names"], ["Even.add"])
        self.assertEqual(kwargs["language"], "en")

    def test_lookup_mode_english_exhausted_query_only_error(self):
        payload = _payload("mathlib_lookup", "Find a theorem")
        run = _run_chat([QUERY_ONLY, QUERY_ONLY, QUERY_ONLY], payload,
                        prompt_data_en=True)
        errors = run["harness"].errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "api")
        self.assertIn("only sent mathlib-query verification requests", errors[0]["message"])
        self.assertIn("all 2 verification round(s) were used", errors[0]["message"])
        self.assertFalse(_has_cjk(errors[0]["message"]))
        self.assertIsNone(run["harness"].done())

    def test_explain_mode_english_truncation(self):
        payload = _payload("explain_error", "Why is this wrong?")
        answer = "Use this:\n```lean\nexample : True := by\n  trivial"
        run = _run_chat([answer], payload, prompt_data_en=True,
                        finish_reasons=["length"])
        done = run["harness"].done()
        self.assertEqual(done["language"], "en")
        self.assertEqual(done["lean"]["mode"], "explain_error")
        self.assertFalse(done["lean"]["checked"])
        self.assertIn("The error-explanation mode does not require Lean compilation",
                      done["lean"]["note"])
        self.assertTrue(done["lean"]["truncated"])
        reasons = done["lean"]["truncation"]["reasons"]
        self.assertIn("finish_reason=length (hit max_tokens)", reasons)
        self.assertIn("unclosed ``` code fence", reasons)
        self.assertFalse(_has_cjk(" ".join(reasons)))
        self.assertEqual(done["text"], answer)

    def test_fill_mechanical_english_success(self):
        answer = (
            "All holes filled.\n\n"
            "```lean\nimport Mathlib\n\ntheorem t : True := by\n  trivial\n```\n"
        )
        payload = _payload("fill_mechanical", "Fill the sorry",
                           context_content=CONTEXT_FILE)
        run = _run_chat([answer], payload, prompt_data_en=True,
                        find_env=FAKE_ENV, check_results=[_ok_check()])
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(done["language"], "en")
        self.assertTrue(done["lean"]["checked"])
        self.assertTrue(done["lean"]["final_ok"])
        self.assertEqual(done["lean"]["mechanical"]["attempts"], 1)
        self.assertEqual(done["lean"]["mechanical"]["filled"][0]["name"], "t")
        self.assertIn("All holes filled.", done["text"])
        self.assertIn("> Filled 1 mechanical step(s) (1 declaration(s), 1 proof line(s) "
                      "added). The complete modified file is below (ready to apply):",
                      done["text"])
        self.assertIn("theorem t : True := by\n  trivial", done["text"])
        self.assertIn("Compile attempt 1/3: verifying the full modified file with "
                      "Lean…", harness.statuses())
        self.assertFalse(_has_cjk(done["text"]))
        self.assertEqual(run["check"].call_count, 1)

    def test_fill_mechanical_english_nonmechanical_revert(self):
        lines = ["import Mathlib", "", "theorem t : True := by"]
        for index in range(10):
            lines.append("  have h{0} : True := by trivial".format(index))
        lines.append("  trivial")
        answer = "```lean\n" + "\n".join(lines) + "\n```\n"
        payload = _payload("fill_mechanical", "Fill the sorry",
                           context_content=CONTEXT_FILE)
        run = _run_chat([answer], payload, prompt_data_en=True,
                        find_env=FAKE_ENV,
                        check_results=[_ok_check(), _ok_check()])
        harness = run["harness"]
        done = harness.done()
        self.assertTrue(done["lean"]["final_ok"])
        self.assertEqual(len(done["lean"]["mechanical"]["reverted"]), 1)
        reason = done["lean"]["mechanical"]["reverted"][0]["reason"]
        self.assertIn("A hole added 11 line(s) (> 10 lines)", reason)
        self.assertIn("not a mechanical step", reason)
        self.assertFalse(_has_cjk(reason))
        self.assertEqual(
            done["lean"]["mechanical"]["note"],
            "Reverted 1 non-mechanical declaration(s) to the original sorry version")
        self.assertFalse(_has_cjk(done["lean"]["mechanical"]["note"]))
        statuses = harness.statuses()
        self.assertIn(
            "Detected 1 declaration(s) that are not mechanical steps (a hole "
            "exceeded 10 lines); reverted them to the original sorry and "
            "re-checking with Lean…", statuses)
        self.assertIn("Lean check passed after reverting (only sorry warnings allowed)",
                      statuses)
        self.assertIn("1 declaration(s) are not mechanical steps (a hole exceeded "
                      "10 lines) and were reverted to the original sorry: `t`",
                      done["text"])
        self.assertIn("Reverted 1 non-mechanical declaration(s) to the original "
                      "sorry version", done["text"])
        self.assertIn("theorem t : True := by\n  sorry", done["text"])
        self.assertFalse(_has_cjk(done["text"]))
        self.assertEqual(run["check"].call_count, 2)

    def test_fill_mechanical_english_no_lean_env_fallback(self):
        payload = _payload("fill_mechanical", "Fill the sorry",
                           context_content=CONTEXT_FILE)
        run = _run_chat(["I cannot fill this safely."], payload,
                        prompt_data_en=True, find_env=None)
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(done["language"], "en")
        self.assertFalse(done["lean"]["checked"])
        mechanical_info = done["lean"]["mechanical"]
        self.assertTrue(mechanical_info["fallback"])
        self.assertIn(
            "Lean environment not found; cannot verify whether the completion is "
            "mechanical", mechanical_info["note"])
        self.assertIn("reverted entirely to the original file (original sorry kept)",
                      mechanical_info["note"])
        self.assertIn("Lean environment not found; cannot confirm the original "
                      "file's compilation status", mechanical_info["note"])
        self.assertFalse(_has_cjk(mechanical_info["note"]))
        self.assertIn("Lean environment not found; cannot verify whether the "
                      "completion is mechanical", done["lean"]["fallback_reason"])
        statuses = harness.statuses()
        self.assertIn("Lean environment not found; cannot verify whether the "
                      "completion is mechanical", statuses)
        self.assertIn("Reverted entirely to the original file; checking the "
                      "original file's status with Lean…", statuses)
        self.assertIn("> Could not get a mechanical completion that passes Lean "
                      "verification within 3 compilation attempts", done["text"])
        self.assertIn("The original file content is below (unchanged):", done["text"])
        self.assertIn(CONTEXT_FILE.rstrip("\n"), done["text"])
        self.assertFalse(_has_cjk(done["text"]))
        self.assertEqual(run["check"].call_count, 0)

    def test_fill_mechanical_english_unknown_name_repair(self):
        first = (
            "```lean\nimport Mathlib\n\ntheorem t : True := by\n"
            "  exact Nat.fake_add_comm\n```\n"
        )
        second = (
            "Fixed.\n\n```lean\nimport Mathlib\n\ntheorem t : True := by\n"
            "  trivial\n```\n"
        )
        payload = _payload("fill_mechanical", "Fill the sorry",
                           context_content=CONTEXT_FILE)
        lookup_result = {
            "ok": True,
            "verified": [{"name": "Nat.add_comm", "type": "T", "module": "M",
                          "doc": "", "source": "local", "verified": True}],
            "missing": [], "related": [], "errors": [],
            "local_verified": True, "loogle_ok": True, "suggestions": [],
        }
        run = _run_chat(
            [first, second], payload, prompt_data_en=True, find_env=FAKE_ENV,
            lookup_result=lookup_result,
            check_results=[_err_check("unknown identifier 'Nat.fake_add_comm'"),
                           _ok_check()])
        harness = run["harness"]
        done = harness.done()
        self.assertTrue(done["lean"]["final_ok"])
        self.assertEqual(len(done["lean"]["name_repair"]), 1)
        self.assertEqual(done["lean"]["name_repair"][0]["names"],
                         ["Nat.fake_add_comm"])
        statuses = harness.statuses()
        self.assertIn(
            "Detected unknown theorem name(s) `Nat.fake_add_comm`; looking them "
            "up in Mathlib (local #check + Loogle)…", statuses)
        self.assertTrue(any(
            status.startswith("Lean reported 1 error(s); asking the model to fix "
                              "them… (attempt 2/3, output budget ")
            for status in statuses))
        # lookup 带 language=en；修复 prompt 是英文【Theorem Name Verification Results】
        kwargs = run["lookup"].call_args.kwargs
        self.assertEqual(kwargs["language"], "en")
        self.assertEqual(kwargs["names"], ["Nat.fake_add_comm"])
        repair_prompt = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("【Theorem Name Verification Results】", repair_prompt)
        self.assertIn("Unknown names in the previous Lean errors: `Nat.fake_add_comm`",
                      repair_prompt)
        self.assertIn("1. Local Lean #check (authoritative for this machine's Mathlib)",
                      repair_prompt)
        self.assertIn("automatic fix round for fill_mechanical", repair_prompt)
        self.assertIn("This check ran on the **full file**.", repair_prompt)
        self.assertIn("briefly explain in English what you changed", repair_prompt)
        self.assertNotIn("【定理名查证结果】", repair_prompt)
        self.assertFalse(_has_cjk(repair_prompt))
        self.assertIn("Fixed.", done["text"])
        self.assertFalse(_has_cjk(done["text"]))

    def test_fill_mechanical_english_no_code_retry(self):
        first = "I could not produce code yet."
        second = (
            "```lean\nimport Mathlib\n\ntheorem t : True := by\n  trivial\n```\n"
        )
        payload = _payload("fill_mechanical", "Fill the sorry",
                           context_content=CONTEXT_FILE)
        run = _run_chat([first, second], payload, prompt_data_en=True,
                        find_env=FAKE_ENV, check_results=[_ok_check()])
        harness = run["harness"]
        done = harness.done()
        self.assertTrue(done["lean"]["final_ok"])
        statuses = harness.statuses()
        self.assertTrue(any(
            "The latest answer has no verifiable Lean code block (attempt 1/3); "
            "raising the output budget" in status for status in statuses))
        retry_prompt = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("Your previous answer contained **no Lean code block**", retry_prompt)
        self.assertIn("full modified content of the current file", retry_prompt)
        self.assertFalse(_has_cjk(retry_prompt))
        self.assertEqual(len(done["lean"]["rounds"]), 2)
        first_round = done["lean"]["rounds"][0]
        self.assertTrue(first_round["generation_only"])
        self.assertEqual(
            first_round["errors"][0]["message"],
            "This round's answer contained no verifiable Lean code block")
        self.assertEqual(run["check"].call_count, 1)


class TestEnglishErrorEvents(unittest.TestCase):
    def test_empty_input_english(self):
        payload = {"mode": "fill_mechanical", "text": "   ",
                   "options": {"language": "en"}}
        run = _run_chat([], payload, prompt_data_en=True)
        errors = run["harness"].errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["message"],
                         "The input is empty. Please enter a question or Lean code.")
        self.assertEqual(errors[0]["code"], "bad_request")
        self.assertEqual(run["calls"], [])

    def test_empty_input_chinese_default_unchanged(self):
        payload = {"mode": "fill_mechanical", "text": "   "}
        run = _run_chat([], payload)
        errors = run["harness"].errors()
        self.assertEqual(errors[0]["message"], "用户输入为空，请输入问题或 Lean 代码。")

    def test_missing_api_key_english(self):
        payload = _payload("fill_mechanical", "hello")
        run = _run_chat([], payload, prompt_data_en=True, api_key="")
        errors = run["harness"].errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "auth")
        message = errors[0]["message"]
        self.assertIn("No DeepSeek API key is configured.", message)
        self.assertIn("DEEPSEEK_API_KEY", message)
        self.assertIn("Enter it in Settings", message)
        self.assertFalse(_has_cjk(message))
        self.assertEqual(run["calls"], [])

    def test_missing_api_key_chinese_default_unchanged(self):
        payload = {"mode": "fill_mechanical", "text": "hello"}
        run = _run_chat([], payload, api_key="")
        message = run["harness"].errors()[0]["message"]
        self.assertIn("未配置 DeepSeek API Key：请在面板中填写，或在 .env / 环境变量 "
                      "DEEPSEEK_API_KEY 中配置。", message)

    def test_missing_model_english(self):
        payload = _payload("fill_mechanical", "hello")
        run = _run_chat([], payload, prompt_data_en=True, model="")
        errors = run["harness"].errors()
        self.assertEqual(errors[0]["code"], "bad_request")
        self.assertEqual(
            errors[0]["message"],
            "No model is selected. Please choose a DeepSeek model in the model "
            "dropdown first.")
        self.assertEqual(run["calls"], [])

    def test_prompt_error_english_passthrough(self):
        payload = _payload("fill_mechanical", "hello")
        message = ("Mode prompt file is missing or unreadable: /tmp/prompts/en/"
                   "fill_mechanical.md (mode=fill_mechanical, missing); the Chinese "
                   "fallback is also unavailable: /tmp/prompts/fill_mechanical.md "
                   "(missing)")
        run = _run_chat([], payload, prompt_data_en=True,
                        load_side_effect=prompts.PromptError(message))
        errors = run["harness"].errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "prompt")
        self.assertEqual(errors[0]["message"], message)
        self.assertFalse(_has_cjk(errors[0]["message"]))

    def test_prompt_error_chinese_default_unchanged(self):
        payload = {"mode": "fill_mechanical", "text": "hello"}
        message = "功能提示词文件缺失或不可读：/tmp/prompts/fill_mechanical.md（missing）"
        run = _run_chat([], payload,
                        load_side_effect=prompts.PromptError(message))
        self.assertEqual(run["harness"].errors()[0]["message"], message)

    def test_config_error_english_mapping(self):
        payload = _payload("fill_mechanical", "hello")
        original = "自定义平台必须填写 Base URL：请在设置中填写 OpenAI 兼容服务的地址（如 https://api.example.com/v1）。"
        with mock.patch.object(
            agent.config, "resolve_base_url",
            side_effect=config.ConfigError(original),
        ):
            harness = _RunHarness(payload, prompt_data=PROMPT_DATA_EN)
            # 手动 patch load / key（resolve_base_url 由外层 patch 提供）
            with mock.patch.object(agent.prompts, "load_prompts",
                                   return_value=PROMPT_DATA_EN), \
                    mock.patch.object(agent.config, "resolve_api_key",
                                      return_value="sk-test"):
                agent.run_chat(payload, harness.emit, harness.cancel_event,
                               project_root="/tmp/project",
                               prompts_dir="/tmp/prompts")
        errors = harness.errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "bad_request")
        self.assertIn("requires a Base URL", errors[0]["message"])
        self.assertFalse(_has_cjk(errors[0]["message"]))
        # 中文默认保持原样
        self.assertEqual(agent._config_error_message(original, "zh-CN"), original)
        self.assertEqual(
            agent._config_error_message("Base URL 为空，请检查设置。", "en"),
            "Base URL is empty; please check your settings.")

    def test_empty_model_answer_english_error(self):
        payload = _payload("mathlib_lookup", "Find a theorem")
        run = _run_chat([""], payload, prompt_data_en=True)
        errors = run["harness"].errors()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "api")
        self.assertIn("The model returned no answer text", errors[0]["message"])
        self.assertIn("increase max_tokens in Settings", errors[0]["message"])
        self.assertFalse(_has_cjk(errors[0]["message"]))

    def test_empty_model_answer_chinese_default_unchanged(self):
        payload = {"mode": "mathlib_lookup", "text": "查一个定理"}
        run = _run_chat([""], payload)
        message = run["harness"].errors()[0]["message"]
        self.assertIn("模型没有返回正文内容", message)
        self.assertIn("或在设置中调大 max_tokens", message)

    def test_lookup_request_exception_english_feedback(self):
        """查证接口抛异常时，回填给模型的结果与 status 仍为英文。"""
        payload = _payload("mathlib_lookup", "Find a theorem")
        # 第一轮查证抛异常 → 模型第二轮给最终答案
        run = _run_chat([QUERY_ROUND, FINAL_ANSWER_EN], payload,
                        prompt_data_en=True,
                        lookup_side_effect=RuntimeError("boom"))
        done = run["harness"].done()
        self.assertEqual(done["text"], FINAL_ANSWER_EN)
        feedback = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("Mathlib lookup error: boom", feedback)
        self.assertIn("Mathlib Verification Results (Round 1)", feedback)
        self.assertFalse(_has_cjk(feedback))
        self.assertEqual(
            run["harness"].statuses(),
            ["Looking up Mathlib theorem names (local #check + Loogle)…"])


class TestChineseRegressionRunChat(unittest.TestCase):
    def test_lookup_mode_chinese_default_tool_loop(self):
        payload = _payload("mathlib_lookup", "两个偶数之和是偶数，用哪个定理？",
                           language=None, context_content=CONTEXT_FILE)
        run = _run_chat([QUERY_ROUND, FINAL_ANSWER_ZH], payload,
                        lookup_result=dict(DEFAULT_LOOKUP))
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(done["language"], "zh-CN")
        self.assertEqual(harness.start()["language"], "zh-CN")
        self.assertEqual(run["load"].call_args.kwargs["language"], "zh-CN")
        self.assertIn("定理名称查询模式不要求 Lean 编译", done["lean"]["note"])
        self.assertEqual(
            harness.statuses(),
            ["正在查证 Mathlib 定理名（本地 #check + Loogle）…"])
        feedback = run["calls"][1]["messages"][-1]["content"]
        self.assertIn("【Mathlib 查证结果（第 1 轮）】", feedback)
        self.assertIn("一、本地 Lean #check（本机 Mathlib 权威）", feedback)
        self.assertIn("- ✅ `Even.add` : " + EVEN_ADD_TYPE
                      + " — 模块：Mathlib.Algebra.Group.Even", feedback)
        self.assertIn("二、Loogle 检索（外部查询接口；本地 #check 未核实者仅作候选）",
                      feedback)
        self.assertIn("说明：类型以本地 #check 为准", feedback)
        self.assertIn("本轮之后最多还能查证 1 轮。", feedback)
        kwargs = run["lookup"].call_args.kwargs
        self.assertEqual(kwargs["names"], ["Even.add"])
        # 中文默认不额外传 language（保持既有 mock 兼容）
        self.assertNotIn("language", kwargs)
        # 中文上下文标题
        self.assertIn("【当前文件】Exercises.lean", run["calls"][0]["messages"][-1]["content"])
        self.assertIn("【用户请求】\n两个偶数之和是偶数，用哪个定理？",
                      run["calls"][0]["messages"][-1]["content"])

    def test_fill_no_env_chinese_default_unchanged(self):
        payload = _payload("fill_mechanical", "补全这个 sorry", language=None,
                           context_content=CONTEXT_FILE)
        run = _run_chat(["这个洞不适合机械补全。"], payload, find_env=None)
        harness = run["harness"]
        done = harness.done()
        self.assertEqual(done["language"], "zh-CN")
        self.assertIn("未找到 Lean 环境，无法验证补全是否属于机械步骤",
                      harness.statuses())
        self.assertIn("已整体回退为原始文件，正在用 Lean 确认原文件状态…",
                      harness.statuses())
        self.assertTrue(done["lean"]["mechanical"]["fallback"])
        note = done["lean"]["mechanical"]["note"]
        self.assertIn("未找到 Lean 环境，无法验证是否属于机械步骤；"
                      "已整体回退为原始文件（保留原 sorry）", note)
        self.assertIn("；未找到 Lean 环境，无法确认原始文件的编译状态", note)
        self.assertEqual(
            done["lean"]["fallback_reason"],
            "未找到 Lean 环境，无法验证是否属于机械步骤")
        self.assertTrue(done["text"].startswith(
            "> 未在 3 次编译尝试内得到通过 Lean 校验的机械补全（未找到 Lean 环境，"
            "无法验证是否属于机械步骤），"))
        self.assertIn("原始文件内容如下（未改动）：", done["text"])
        self.assertIn(CONTEXT_FILE.rstrip("\n"), done["text"])

    def test_explain_mode_chinese_note_unchanged(self):
        payload = _payload("explain_error", "解释一下", language=None)
        run = _run_chat(["这是错误的原因。"], payload)
        done = run["harness"].done()
        self.assertEqual(done["text"], "这是错误的原因。")
        self.assertEqual(
            done["lean"]["note"],
            "解释报错模式不要求 Lean 编译，未运行自动 Lean 校验（checked=false）")
        self.assertEqual(done["language"], "zh-CN")

    def test_name_repair_lookup_kwargs_zh_no_language(self):
        """zh 默认下 lookup_unknown_names 不额外传 language（兼容旧 mock）。"""
        with mock.patch.object(agent.mathlib_lookup, "lookup") as lookup_mock:
            lookup_mock.return_value = {"ok": True}
            agent.lookup_unknown_names(["Nat.fake"], project_root="/tmp/project")
        kwargs = lookup_mock.call_args.kwargs
        self.assertEqual(kwargs["names"], ["Nat.fake"])
        self.assertNotIn("language", kwargs)
        with mock.patch.object(agent.mathlib_lookup, "lookup") as lookup_mock:
            lookup_mock.return_value = {"ok": True}
            agent.lookup_unknown_names(["Nat.fake"], project_root="/tmp/project",
                                       language="en")
        self.assertEqual(lookup_mock.call_args.kwargs["language"], "en")



# ---------------------------------------------------------------------------
# server：--check 语言信息
# ---------------------------------------------------------------------------


class TestServerCheckLanguage(unittest.TestCase):
    def test_build_check_reports_supported_languages_and_prompt_status(self):
        payload = server.build_check(_PROJECT_ROOT, _REAL_PROMPTS_DIR)
        self.assertEqual(payload["supported_languages"], ["zh-CN", "en"])
        self.assertEqual(payload["default_language"], "zh-CN")
        self.assertIn("prompts_by_language", payload)
        by_lang = payload["prompts_by_language"]
        self.assertTrue(by_lang["zh-CN"]["ok"])
        self.assertEqual(by_lang["zh-CN"]["missing"], [])
        self.assertTrue(by_lang["en"]["ok"])
        self.assertEqual(by_lang["en"]["missing"], [])
        self.assertTrue(by_lang["en"]["fallback_ok"])
        self.assertTrue(payload["prompts_ok"])

    def test_english_prompts_missing_does_not_break_global_prompts_ok(self):
        root = tempfile.mkdtemp(prefix="check_v09_")
        prompts_dir = os.path.join(root, "prompts")
        os.makedirs(prompts_dir)
        try:
            with open(os.path.join(prompts_dir, "system_prompt.md"), "w",
                      encoding="utf-8") as fp:
                fp.write("zh system {{today}}\n")
            for mode_id in ("fill_mechanical", "explain_error", "mathlib_lookup"):
                with open(os.path.join(prompts_dir, mode_id + ".md"), "w",
                          encoding="utf-8") as fp:
                    fp.write("zh {0} {{{{mode_label}}}}\n".format(mode_id))
            payload = server.build_check(root, prompts_dir)
            # 全局 prompts_ok 仍按默认 zh-CN 判定；英文缺失只体现在 en 详情里，
            # 并标记中文回退可用（请求会回退中文 + warning）
            self.assertTrue(payload["prompts_ok"])
            self.assertEqual(payload["missing_prompts"], [])
            en = payload["prompts_by_language"]["en"]
            self.assertFalse(en["ok"])
            self.assertEqual(len(en["missing"]), 4)
            self.assertTrue(en["fallback_ok"])
            self.assertTrue(all(os.path.join("prompts", "en") in path
                                for path in en["missing"]))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_english_prompts_status_cli_check(self):
        """真实 `server.py --check` 输出包含语言信息且默认 zh 通过。"""
        import subprocess
        completed = subprocess.run(
            [sys.executable, os.path.join(_PYTHON_DIR, "server.py"), "--check"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertEqual(completed.returncode, 0)
        payload = json.loads(completed.stdout.decode("utf-8").strip())
        self.assertTrue(payload["prompts_ok"])
        self.assertEqual(payload["supported_languages"], ["zh-CN", "en"])
        self.assertTrue(payload["prompts_by_language"]["zh-CN"]["ok"])
        self.assertTrue(payload["prompts_by_language"]["en"]["ok"])


if __name__ == "__main__":
    unittest.main()
