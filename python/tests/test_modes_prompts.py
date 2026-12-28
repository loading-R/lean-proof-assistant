#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""modes.py + prompts.py 单测（v0.8：三个功能、顶层提示词文件、无教练等级）。"""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import modes  # noqa: E402
import prompts  # noqa: E402


class TestModes(unittest.TestCase):
    """v0.8 有三个功能：fill_mechanical / explain_error / mathlib_lookup。"""

    def test_three_modes_and_fixed_behavior(self):
        catalog = modes.mode_catalog()
        self.assertEqual(len(catalog), 3)
        self.assertEqual(
            [item["id"] for item in catalog],
            ["fill_mechanical", "explain_error", "mathlib_lookup"],
        )
        self.assertEqual(
            modes.MODE_ORDER, ["fill_mechanical", "explain_error", "mathlib_lookup"])
        by_id = {item["id"]: item for item in catalog}
        self.assertEqual(by_id["fill_mechanical"]["label"], "补充机械步骤")
        self.assertEqual(by_id["explain_error"]["label"], "解释 Lean 报错")
        self.assertEqual(by_id["mathlib_lookup"]["label"], "定理名称查询")
        # 固定行为：fill 必须编译、3 次尝试、单洞 10 行；explain 不要求编译
        self.assertTrue(by_id["fill_mechanical"]["require_compile"])
        self.assertEqual(by_id["fill_mechanical"]["max_attempts"], 3)
        self.assertEqual(by_id["fill_mechanical"]["max_hole_lines"], 10)
        self.assertFalse(by_id["explain_error"]["require_compile"])
        self.assertEqual(by_id["explain_error"]["max_attempts"], 1)
        # v0.8（协议 §20.3）：第三模式不要求编译、1 次尝试、无洞上限、不优先整文件
        lookup = by_id["mathlib_lookup"]
        self.assertFalse(lookup["require_compile"])
        self.assertEqual(lookup["max_attempts"], 1)
        self.assertIsNone(lookup["max_hole_lines"])
        self.assertTrue(lookup["purpose"])
        self.assertFalse(modes.mode_prefers_full_file("mathlib_lookup"))
        self.assertFalse(modes.mode_requires_compile("mathlib_lookup"))
        self.assertEqual(modes.mode_max_attempts("mathlib_lookup"), 1)
        self.assertIsNone(modes.mode_max_hole_lines("mathlib_lookup"))
        self.assertEqual(modes.mode_prompt_filename("mathlib_lookup"), "mathlib_lookup.md")

    def test_normalize_mode_falls_back_to_fill_mechanical(self):
        self.assertEqual(modes.normalize_mode(""), "fill_mechanical")
        self.assertEqual(modes.normalize_mode(None), "fill_mechanical")
        self.assertEqual(modes.normalize_mode("unknown"), "fill_mechanical")
        # v0.2 的旧模式 id 全部回退
        for old in ("nl2lean", "outline", "dirty_work", "hint", "explain", "fix_error"):
            self.assertEqual(modes.normalize_mode(old), "fill_mechanical")
        self.assertEqual(modes.normalize_mode("explain_error"), "explain_error")
        self.assertEqual(modes.normalize_mode("mathlib_lookup"), "mathlib_lookup")
        self.assertEqual(modes.normalize_mode("  mathlib_lookup  "), "mathlib_lookup")

    def test_mode_helpers(self):
        self.assertEqual(modes.mode_label("fill_mechanical"), "补充机械步骤")
        self.assertEqual(modes.mode_label("explain_error"), "解释 Lean 报错")
        self.assertEqual(modes.mode_label("mathlib_lookup"), "定理名称查询")
        self.assertTrue(modes.mode_requires_compile("fill_mechanical"))
        self.assertFalse(modes.mode_requires_compile("explain_error"))
        self.assertEqual(modes.mode_max_attempts("fill_mechanical"), 3)
        self.assertEqual(modes.mode_max_hole_lines("fill_mechanical"), 10)
        self.assertIsNone(modes.mode_max_hole_lines("explain_error"))
        self.assertTrue(modes.mode_prefers_full_file("fill_mechanical"))
        self.assertEqual(modes.mode_prompt_filename("fill_mechanical"), "fill_mechanical.md")

    def test_no_coach_level_concepts(self):
        """v0.3 删除教练等级/策略概念：模块里不再有相关函数。"""
        for name in ("normalize_coach_level", "coach_level_label", "coach_policy_text",
                     "coach_policy_for_request"):
            self.assertFalse(hasattr(modes, name), "modes 仍含已删除的 {}".format(name))
        self.assertFalse(hasattr(modes, "COACH_LEVELS"), "modes 仍含 COACH_LEVELS")


class TestPrompts(unittest.TestCase):
    """提示词加载 / 占位符渲染 / 缺失文件报错（v0.3 顶层文件）。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="prompts_test_")
        self.prompts_dir = os.path.join(self.root, "prompts")
        os.makedirs(self.prompts_dir)
        self._write(
            "system_prompt.md",
            "模式={{mode_label}}（{{mode_id}}） 日期={{today}}\n"
            "未知占位符={{unknown_key}}\n",
        )
        self._write("fill_mechanical.md", "补充机械步骤专属指令：{{mode_label}} {{today}}。")
        self._write("explain_error.md", "解释报错专属指令：{{mode_id}}。")
        self._write("mathlib_lookup.md", "定理名称查询专属指令：{{mode_label}}（{{mode_id}}）。")

    def _write(self, name, text):
        with open(os.path.join(self.prompts_dir, name), "w", encoding="utf-8") as fp:
            fp.write(text)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_render_template_replaces_known_keeps_unknown(self):
        rendered = prompts.render_template("{{a}}-{{ b }}-{{missing}}", {"a": "1", "b": 2})
        self.assertEqual(rendered, "1-2-{{missing}}")

    def test_load_prompts_renders_only_three_placeholders(self):
        data = prompts.load_prompts(self.root, self.prompts_dir, "fill_mechanical")
        self.assertIn("模式=补充机械步骤（fill_mechanical）", data["system"])
        self.assertIn("日期=", data["system"])
        self.assertIn("{{unknown_key}}", data["system"])  # 未知占位符原样保留
        self.assertTrue(data["mode"].startswith("当前模式：补充机械步骤（fill_mechanical）"))
        self.assertIn("补充机械步骤专属指令：补充机械步骤", data["mode"])
        # v0.3 顶层文件路径（不再是 prompts/modes/）
        self.assertEqual(os.path.basename(data["system_path"]), "system_prompt.md")
        self.assertEqual(os.path.dirname(data["mode_path"]), self.prompts_dir)
        self.assertTrue(data["mode_path"].endswith("fill_mechanical.md"))

    def test_old_coach_placeholders_kept_verbatim(self):
        self._write("explain_error.md", "等级={{coach_level}} 策略={{coach_policy}}")
        data = prompts.load_prompts(self.root, self.prompts_dir, "explain_error")
        self.assertIn("{{coach_level}}", data["mode"])
        self.assertIn("{{coach_policy}}", data["mode"])

    def test_missing_mode_prompt_raises_with_path(self):
        os.remove(os.path.join(self.prompts_dir, "fill_mechanical.md"))
        with self.assertRaises(prompts.PromptError) as ctx:
            prompts.load_prompts(self.root, self.prompts_dir, "fill_mechanical")
        self.assertIn("fill_mechanical.md", str(ctx.exception))
        self.assertIn(self.prompts_dir, str(ctx.exception))
        self.assertIn("功能提示词文件缺失", str(ctx.exception))

    def test_missing_system_prompt_raises_with_path(self):
        os.remove(os.path.join(self.prompts_dir, "system_prompt.md"))
        with self.assertRaises(prompts.PromptError) as ctx:
            prompts.load_prompts(self.root, self.prompts_dir, "explain_error")
        self.assertIn("system_prompt.md", str(ctx.exception))
        self.assertIn("系统提示词文件缺失", str(ctx.exception))

    def test_missing_prompts_dir_raises_chinese_error(self):
        empty_root = tempfile.mkdtemp(prefix="prompts_empty_")
        try:
            with self.assertRaises(prompts.PromptError) as ctx:
                prompts.load_prompts(empty_root, os.path.join(empty_root, "prompts"),
                                     "fill_mechanical")
            self.assertIn("系统提示词文件缺失或不可读", str(ctx.exception))
        finally:
            shutil.rmtree(empty_root, ignore_errors=True)

    def test_custom_system_prompt_used(self):
        custom_path = os.path.join(self.root, "custom.md")
        with open(custom_path, "w", encoding="utf-8") as fp:
            fp.write("自定义系统提示 {{mode_id}}")
        data = prompts.load_prompts(
            self.root, self.prompts_dir, "explain_error",
            system_prompt_path_custom=custom_path,
        )
        self.assertIn("自定义系统提示 explain_error", data["system"])
        self.assertEqual(data["system_path"], custom_path)

    def test_custom_system_prompt_missing_falls_back_with_warning(self):
        with mock.patch.object(prompts, "log_warning") as mocked_warning:
            data = prompts.load_prompts(
                self.root,
                self.prompts_dir,
                "fill_mechanical",
                system_prompt_path_custom=os.path.join(self.root, "nope.md"),
            )
        self.assertEqual(os.path.basename(data["system_path"]), "system_prompt.md")
        self.assertTrue(data["warnings"])
        self.assertTrue(mocked_warning.called)

    def test_load_prompts_for_mathlib_lookup_mode(self):
        """v0.8：第三模式按 prompts/<id>.md 加载，变量为 mathlib_lookup 的标签。"""
        data = prompts.load_prompts(self.root, self.prompts_dir, "mathlib_lookup")
        self.assertTrue(
            data["mode"].startswith("当前模式：定理名称查询（mathlib_lookup）"))
        self.assertIn("定理名称查询专属指令：定理名称查询（mathlib_lookup）", data["mode"])
        self.assertTrue(data["mode_path"].endswith("mathlib_lookup.md"))
        self.assertEqual(data["variables"]["mode_id"], "mathlib_lookup")
        self.assertEqual(data["variables"]["mode_label"], "定理名称查询")
        self.assertIn("模式=定理名称查询（mathlib_lookup）", data["system"])

    def test_missing_prompt_files_lists_four(self):
        empty_root = tempfile.mkdtemp(prefix="prompts_empty_")
        try:
            missing = prompts.missing_prompt_files(empty_root)
            self.assertEqual(len(missing), 4)  # 1 个 system + 3 个功能
            self.assertTrue(all(os.path.isabs(path) for path in missing))
            names = sorted(os.path.basename(path) for path in missing)
            self.assertEqual(
                names,
                ["explain_error.md", "fill_mechanical.md", "mathlib_lookup.md",
                 "system_prompt.md"],
            )
        finally:
            shutil.rmtree(empty_root, ignore_errors=True)

    def test_build_variables_only_three_keys(self):
        variables = prompts.build_variables("explain_error", today="2026-12-01")
        self.assertEqual(
            sorted(variables.keys()), ["mode_id", "mode_label", "today"])
        self.assertEqual(variables["mode_id"], "explain_error")
        self.assertEqual(variables["mode_label"], "解释 Lean 报错")
        self.assertEqual(variables["today"], "2026-12-01")
        self.assertNotIn("coach_level", variables)
        self.assertNotIn("coach_policy", variables)


if __name__ == "__main__":
    unittest.main()
