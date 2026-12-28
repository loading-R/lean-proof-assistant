#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mechanical.py 单测：逐洞机械判定（10 行边界）、回退声明、多洞近似（v0.3）。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mechanical  # noqa: E402


def _body(lines):
    """把若干证明行拼成 `by` 体（每行加两格缩进）。"""
    return "\n".join("  " + line for line in lines)


def _filler(count, prefix="have extra{i} : True := trivial"):
    """生成 count 行互不相同的“证明行”（用于精确控制 diff 新增行数）。

    注意：不能用纯注释行做填充——lean_utils 解析声明时会剥注释，
    注释行在 clean 文本里是空行，声明结束行会被裁掉，行数统计会失准。
    """
    return [prefix.format(i=i) for i in range(count)]


class TestHoleLineCounts(unittest.TestCase):
    """行级 diff 估算每个洞新增的证明行数。"""

    def test_single_hole_one_line(self):
        original = "theorem t : True := by\n  sorry"
        final = "theorem t : True := by\n  trivial"
        stats = mechanical.hole_line_counts(original, final)
        self.assertEqual(stats["counts"], [1])
        self.assertEqual(stats["covered"], 1)
        self.assertEqual(stats["total_sorry"], 1)
        self.assertTrue(stats["precise"])

    def test_single_hole_multiple_lines(self):
        original = "theorem t : True := by\n  sorry"
        final = "theorem t : True := by\n" + _body(["norm_num", "-- a", "-- b"])
        stats = mechanical.hole_line_counts(original, final)
        self.assertEqual(stats["counts"], [3])
        self.assertTrue(stats["precise"])

    def test_multi_holes_attributed_separately(self):
        original = (
            "theorem t : True := by\n"
            "  have h1 : True := sorry\n"
            "  have mid : True := trivial\n"
            "  have h2 : True := sorry\n"
            "  exact h1"
        )
        final = (
            "theorem t : True := by\n"
            "  have h1 : True := trivial\n"
            "  have mid : True := trivial\n"
            "  have h2 : True := by\n"
            "    exact trivial\n"
            "  exact h1"
        )
        stats = mechanical.hole_line_counts(original, final)
        self.assertEqual(stats["total_sorry"], 2)
        self.assertEqual(stats["covered"], 2)
        self.assertTrue(stats["precise"])
        self.assertEqual(stats["counts"], [1, 2])

    def test_adjacent_holes_may_merge_into_one_hunk(self):
        """已知近似：两个相邻的 sorry 行会被 diff 合并成一个 hunk（偏保守）。"""
        original = (
            "theorem t : True := by\n"
            "  have h1 : True := sorry\n"
            "  have h2 : True := sorry\n"
            "  exact h1"
        )
        final = (
            "theorem t : True := by\n"
            "  have h1 : True := trivial\n"
            "  have h2 : True := by\n"
            "    exact trivial\n"
            "  exact h1"
        )
        stats = mechanical.hole_line_counts(original, final)
        self.assertEqual(stats["total_sorry"], 2)
        self.assertEqual(stats["covered"], 2)
        self.assertTrue(stats["precise"])
        self.assertEqual(len(stats["counts"]), 1)  # 合并成一个 hunk
        self.assertEqual(stats["counts"][0], 3)

    def test_comment_sorry_not_counted(self):
        original = "theorem t : True := by\n  -- sorry 是占位\n  sorry"
        stats = mechanical.hole_line_counts(original, original)
        self.assertEqual(stats["total_sorry"], 1)


class TestAnalyzeMechanicalCompletion(unittest.TestCase):
    """整体判定：保留机械补全、回退非机械声明、重新拼出最终文件。"""

    ORIGINAL = (
        "import Mathlib\n\n"
        "theorem first : (1 : ℕ) = 1 := by\n"
        "  sorry\n\n"
        "/-- 第二个定理 -/\n"
        "theorem second : (2 : ℕ) = 2 := by\n"
        "  sorry\n"
    )

    @staticmethod
    def _fill(name, statement, body_lines):
        return "theorem {name} : {statement} := by\n".format(
            name=name, statement=statement) + _body(body_lines)

    def test_all_mechanical_kept(self):
        final = (
            "import Mathlib\n\n"
            + self._fill("first", "(1 : ℕ) = 1", ["norm_num"])
            + "\n\n/-- 第二个定理 -/\n"
            + self._fill("second", "(2 : ℕ) = 2", ["norm_num"])
        )
        result = mechanical.analyze_mechanical_completion(self.ORIGINAL, final)
        self.assertFalse(result["unrecoverable"])
        self.assertEqual(result["revert_count"], 0)
        names = [item["name"] for item in result["filled"]]
        self.assertEqual(names, ["first", "second"])
        self.assertEqual(result["holes_filled"], 2)
        self.assertEqual(result["final_code"], final)

    def test_over_ten_lines_declaration_reverted(self):
        """second 的洞新增 11 行（> 10）→ 回退该声明为原始 sorry，first 保留。"""
        long_body = ["exact trivial"] + _filler(10)  # 共 11 行（> 10）
        final = (
            "import Mathlib\n\n"
            + self._fill("first", "(1 : ℕ) = 1", ["norm_num"])
            + "\n\n/-- 第二个定理 -/\n"
            + self._fill("second", "(2 : ℕ) = 2", long_body)
        )
        result = mechanical.analyze_mechanical_completion(self.ORIGINAL, final)
        self.assertEqual(result["revert_count"], 1)
        self.assertEqual([item["name"] for item in result["filled"]], ["first"])
        self.assertEqual([item["name"] for item in result["reverted"]], ["second"])
        self.assertIn("11 行", result["reverted"][0]["reason"])
        # 回退后的完整文件：first 保留补全，second 恢复原始 sorry
        self.assertIn("  norm_num", result["final_code"])
        self.assertIn("second : (2 : ℕ) = 2 := by\n  sorry", result["final_code"])
        self.assertIn("/-- 第二个定理 -/", result["final_code"])  # 声明外内容保留

    def test_boundary_ten_lines_kept(self):
        # 10 行（norm_num + 9 行注释）= 边界，保留
        body = ["exact trivial"] + _filler(9)  # 共 10 行（= 边界）
        final = (
            "import Mathlib\n\n"
            + self._fill("first", "(1 : ℕ) = 1", body)
            + "\n\n/-- 第二个定理 -/\n"
            + self._fill("second", "(2 : ℕ) = 2", ["norm_num"])
        )
        result = mechanical.analyze_mechanical_completion(self.ORIGINAL, final)
        self.assertEqual(result["revert_count"], 0)
        self.assertEqual(len(result["filled"]), 2)
        self.assertEqual(result["filled"][0]["added_lines"], 10)

    def test_boundary_eleven_lines_reverted(self):
        body = ["exact trivial"] + _filler(10)  # 共 11 行（> 10）
        final = (
            "import Mathlib\n\n"
            + self._fill("first", "(1 : ℕ) = 1", body)
            + "\n\n/-- 第二个定理 -/\n"
            + self._fill("second", "(2 : ℕ) = 2", ["norm_num"])
        )
        result = mechanical.analyze_mechanical_completion(self.ORIGINAL, final)
        self.assertEqual(result["revert_count"], 1)
        self.assertEqual([item["name"] for item in result["reverted"]], ["first"])

    def test_multiple_holes_partially_reverted(self):
        """多洞声明：一个洞 >10 行 → 整个声明回退（其余洞也回到 sorry）。"""
        original = (
            "import Mathlib\n\n"
            "theorem multi : True := by\n"
            "  have h1 : True := sorry\n"
            "  have h2 : True := sorry\n"
            "  exact h1\n"
        )
        long_body = ["have h1 : True := trivial", "have h2 : True := by"]
        long_body += ["  exact trivial"] + ["  have extra{i} : True := trivial".format(i=i)
                                            for i in range(10)]
        long_body += ["exact h1"]
        final = "import Mathlib\n\ntheorem multi : True := by\n" + _body(long_body)
        result = mechanical.analyze_mechanical_completion(original, final)
        self.assertEqual(result["revert_count"], 1)
        self.assertEqual(result["filled"], [])
        self.assertIn("theorem multi : True := by\n  have h1 : True := sorry",
                      result["final_code"])

    def test_adjacent_holes_counted_by_replaced_sorry_lines(self):
        """相邻的多个洞会被 diff 合并成一个 hunk：holes 按被替换的 sorry 行数统计。"""
        original = (
            "import Mathlib\n\n"
            "theorem t : True := by\n"
            "  have h1 : True := sorry\n"
            "  have h2 : True := sorry\n"
            "  exact h1\n"
        )
        final = (
            "import Mathlib\n\n"
            "theorem t : True := by\n"
            "  have h1 : True := trivial\n"
            "  have h2 : True := trivial\n"
            "  exact h1\n"
        )
        result = mechanical.analyze_mechanical_completion(original, final)
        self.assertEqual(result["revert_count"], 0)
        self.assertEqual(result["filled"][0]["holes"], 2)  # 两个洞都被补上
        self.assertEqual(result["filled"][0]["added_lines"], 2)

    def test_partially_filled_declaration_kepts_with_sorry(self):
        """一个洞补全、另一个洞保留 sorry：保留补全，不整体回退。"""
        original = (
            "import Mathlib\n\n"
            "theorem multi : True := by\n"
            "  have h1 : True := sorry\n"
            "  have h2 : True := sorry\n"
            "  exact h1\n"
        )
        final = (
            "import Mathlib\n\n"
            "theorem multi : True := by\n"
            "  have h1 : True := trivial\n"
            "  have h2 : True := sorry\n"
            "  exact h1\n"
        )
        result = mechanical.analyze_mechanical_completion(original, final)
        self.assertEqual(result["revert_count"], 0)
        self.assertEqual(len(result["filled"]), 1)
        self.assertEqual(result["filled"][0]["holes"], 1)
        self.assertIn("sorry", result["final_code"].split("h2")[1])

    def test_missing_declaration_is_unrecoverable(self):
        final = "import Mathlib\n\ntheorem other : True := by\n  trivial\n"
        result = mechanical.analyze_mechanical_completion(self.ORIGINAL, final)
        self.assertTrue(result["unrecoverable"])
        self.assertIn("找不到原声明", result["note"])

    def test_identical_code_has_no_filled_holes(self):
        result = mechanical.analyze_mechanical_completion(self.ORIGINAL, self.ORIGINAL)
        self.assertEqual(result["filled"], [])
        self.assertEqual(result["reverted"], [])
        self.assertIn("没有补全任何洞", result["note"])

    def test_empty_original_content(self):
        result = mechanical.analyze_mechanical_completion("", "theorem t : True := by\n  trivial")
        self.assertEqual(result["filled"], [])
        self.assertFalse(result["unrecoverable"])
        self.assertIn("没有当前文件内容", result["note"])


if __name__ == "__main__":
    unittest.main()
