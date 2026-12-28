#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lean_runner.py 单测。

- 纯解析部分（--json 行解析、坐标换算、消息拼接）不依赖 Lean；
- 真实校验部分依赖本机 Lean 环境（优先 ~/mathematics_in_lean），
  环境不存在时自动 skip，不会失败。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lean_runner  # noqa: E402

# 模块加载时探测一次环境（真实 Lean 测试用）
ENV = lean_runner.find_env(None)
HAS_LAKE_ENV = bool(ENV and ENV.get("kind") == "lake")


class TestEnvironmentDetection(unittest.TestCase):
    """环境 / 可执行文件探测（只断言本机应有的客观事实，缺环境时跳过）。"""

    def test_find_env_returns_dict(self):
        self.assertIsInstance(ENV, dict)
        self.assertIn("kind", ENV)
        self.assertIn("path", ENV)
        self.assertIn("toolchain", ENV)
        self.assertIn("is_mathlib", ENV)

    @unittest.skipUnless(HAS_LAKE_ENV, "本机没有可用的 lake 环境")
    def test_default_mathlib_env(self):
        self.assertEqual(ENV["kind"], "lake")
        self.assertTrue(ENV["path"].endswith("mathematics_in_lean"))
        self.assertTrue(ENV["is_mathlib"])
        self.assertIn("leanprover/lean4", ENV["toolchain"])
        self.assertIsNotNone(lean_runner.find_lake())

    def test_invalid_override_falls_back(self):
        env = lean_runner.find_env(None, "/definitely/not/a/lake/project")
        # 无效路径被忽略，最终结果仍然是一个合法环境描述（或 None）
        self.assertIn(env["kind"], (None, "lake", "core"))


class TestParseJsonLines(unittest.TestCase):
    """Lean --json 输出解析（坐标实测：pos.line 1 基、pos.column 0 基）。"""

    def test_sorry_warning_line(self):
        # 2026-11-24 实测：/tmp/lean_ok.lean 第 1 行 sorry → pos {"line":1,"column":8}
        line = (
            '{"caption":"","data":"declaration uses `sorry`","endPos":{"column":9,"line":1},'
            '"fileName":"/tmp/lean_ok.lean","isSilent":false,"keepFullRange":false,'
            '"kind":"hasSorry","pos":{"column":8,"line":1},"severity":"warning"}'
        )
        item = lean_runner.parse_lean_json_line(line)
        self.assertIsNotNone(item)
        self.assertEqual(item["severity"], "warning")
        self.assertEqual(item["line"], 0)  # 1 基 → 0 基
        self.assertEqual(item["column"], 8)  # column 本来就是 0 基，保持不变
        self.assertIn("declaration uses `sorry`", item["message"])

    def test_error_line_coordinates(self):
        # 2026-11-24 实测：第 2 行缩进 2 格 rfl 报错 → pos {"line":2,"column":2}
        line = (
            '{"caption":"","data":"Tactic `rfl` failed","endPos":{"column":5,"line":2},'
            '"fileName":"/tmp/lean_bad.lean","kind":"[anonymous]",'
            '"pos":{"column":2,"line":2},"severity":"error"}'
        )
        item = lean_runner.parse_lean_json_line(line)
        self.assertEqual(item["severity"], "error")
        self.assertEqual(item["line"], 1)
        self.assertEqual(item["column"], 2)

    def test_caption_and_data_combined(self):
        line = (
            '{"caption":"application type mismatch","data":["参数 1 类型不对","期望 Nat"],'
            '"pos":{"line":5,"column":4},"severity":"error"}'
        )
        item = lean_runner.parse_lean_json_line(line)
        self.assertIn("application type mismatch", item["message"])
        self.assertIn("期望 Nat", item["message"])
        self.assertEqual(item["line"], 4)

    def test_ignores_non_json_and_unknown_severity(self):
        self.assertIsNone(lean_runner.parse_lean_json_line("lake: 一些日志"))
        self.assertIsNone(lean_runner.parse_lean_json_line(""))
        self.assertIsNone(lean_runner.parse_lean_json_line("{}"))
        self.assertIsNone(
            lean_runner.parse_lean_json_line('{"severity":"hint","pos":{"line":1,"column":0}}')
        )

    def test_information_severity_normalized(self):
        line = '{"caption":"x","pos":{"line":1,"column":0},"severity":"information"}'
        item = lean_runner.parse_lean_json_line(line)
        self.assertEqual(item["severity"], "info")

    def test_parse_lean_output_splits_errors_and_warnings(self):
        stdout = "\n".join(
            [
                '{"caption":"","data":"declaration uses `sorry`","pos":{"line":2,"column":2},"severity":"warning"}',
                '{"caption":"","data":"unknown tactic","pos":{"line":5,"column":4},"severity":"error"}',
                "一些无法解析的文本",
            ]
        )
        errors, warnings = lean_runner.parse_lean_output(stdout, "")
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(errors[0]["line"], 4)
        self.assertEqual(warnings[0]["line"], 1)


class TestNoEnvironment(unittest.TestCase):
    """没有 Lean 环境时返回可读的未校验结果。"""

    def test_check_code_without_env(self):
        result = lean_runner.check_code(
            "theorem t : True := by sorry",
            env={"kind": None, "path": "", "toolchain": "", "is_mathlib": False},
        )
        self.assertFalse(result["checked"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"])
        self.assertIn("未找到 Lean 环境", result["errors"][0]["message"])


@unittest.skipUnless(HAS_LAKE_ENV, "本机没有可用的 lake 环境")
class TestRealLeanCheck(unittest.TestCase):
    """真实调用 lake env lean --json（Mathlib 环境）。"""

    def test_sorry_code_ok_with_warning(self):
        result = lean_runner.check_code(
            "theorem t : 1 = 1 := by\n  sorry\n", env=ENV, timeout_s=180
        )
        self.assertTrue(result["checked"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["env"], ENV["path"])
        self.assertTrue(any(w["severity"] == "warning" for w in result["warnings"]))
        self.assertTrue(any("sorry" in w["message"] for w in result["warnings"]))

    def test_type_error_coordinates(self):
        result = lean_runner.check_code(
            "theorem bad : 1 = 2 := by\n  rfl\n", env=ENV, timeout_s=180
        )
        self.assertTrue(result["checked"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["exit_code"], 1)
        self.assertTrue(result["errors"])
        error = result["errors"][0]
        self.assertEqual(error["severity"], "error")
        self.assertEqual(error["line"], 1)  # 第 2 行 → 0 基 1
        self.assertEqual(error["column"], 2)  # 列本身 0 基
        self.assertIn("rfl", error["message"])

    def test_import_mathlib_sorry(self):
        result = lean_runner.check_code(
            "import Mathlib\n\ntheorem t : 1 = 1 := by\n  sorry\n", env=ENV, timeout_s=180
        )
        self.assertTrue(result["checked"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["warnings"])

    def test_timeout_returns_error(self):
        result = lean_runner.check_code(
            "theorem t : 1 = 1 := by\n  sorry\n", env=ENV, timeout_s=0.001
        )
        self.assertTrue(result["checked"])
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["errors"][0]["message"])

    def test_cancel_event_stops_check(self):
        import threading

        cancel = threading.Event()
        cancel.set()
        result = lean_runner.check_code(
            "theorem t : True := by\n  sorry\n",
            env=ENV,
            timeout_s=180,
            cancel_event=cancel,
        )
        self.assertTrue(result.get("cancelled"))
        self.assertFalse(result["ok"])

    def test_sorry_skeleton_compiles(self):
        """只含 sorry 的骨架能通过 Lean 校验（只有 warning，没有 error）。"""
        code = (
            "import Mathlib\n\n"
            "theorem demo (n : ℕ) : n + 0 = n := by\n  sorry\n"
        )
        result = lean_runner.check_code(code, env=ENV, timeout_s=180)
        self.assertTrue(result["checked"])
        self.assertTrue(result["ok"], msg=result["errors"])
        self.assertTrue(result["warnings"])


if __name__ == "__main__":
    unittest.main()
