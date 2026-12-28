#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lean_utils.py 单测：代码块提取、注释剥离、顶层声明与证明体解析、降级改写。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lean_utils  # noqa: E402


def _decls(code):
    return lean_utils.proof_declarations(code)


class TestExtractBlocks(unittest.TestCase):
    """Markdown lean 代码块提取。"""

    def test_multiple_blocks_and_plain_fence(self):
        text = (
            "说明\n```lean\nimport Mathlib\n```\n中间\n"
            "```lean4\ntheorem t : True := by sorry\n```\n"
            "```python\nprint(1)\n```\n"
            "```Lean\nexample : True := by trivial\n```\n"
        )
        blocks = lean_utils.extract_lean_blocks(text)
        self.assertEqual(len(blocks), 3)
        self.assertIn("import Mathlib", blocks[0]["code"])
        self.assertIn("theorem t", blocks[1]["code"])
        self.assertIn("example", blocks[2]["code"])
        # start/end 必须能在原文中切出 code
        for block in blocks:
            self.assertEqual(text[block["start"]:block["end"]], block["code"])

    def test_unclosed_block(self):
        text = "前言\n```lean\ntheorem t : True := by\n  sorry\n"
        blocks = lean_utils.extract_lean_blocks(text)
        self.assertEqual(len(blocks), 1)
        self.assertIn("sorry", blocks[0]["code"])

    def test_empty_block_ignored_and_no_block(self):
        self.assertEqual(lean_utils.extract_lean_blocks("```lean\n\n```"), [])
        self.assertEqual(lean_utils.extract_lean_blocks("纯文本，没有代码"), [])
        self.assertIsNone(lean_utils.last_lean_block("纯文本"))
        self.assertEqual(lean_utils.last_lean_block("```lean\nrfl\n```"), "rfl\n")

    def test_has_import_and_ensure_mathlib_import(self):
        self.assertFalse(lean_utils.has_import("theorem t : True := by sorry"))
        self.assertTrue(lean_utils.has_import("import Mathlib\ntheorem t : True := by sorry"))
        self.assertTrue(lean_utils.has_import("  import Mathlib"))
        self.assertEqual(
            lean_utils.ensure_mathlib_import("theorem t : True := by sorry"),
            "import Mathlib\n\ntheorem t : True := by sorry",
        )
        already = "import Mathlib\ntheorem t : True := by sorry"
        self.assertEqual(lean_utils.ensure_mathlib_import(already), already)


class TestStripComments(unittest.TestCase):
    """注释剥离（保持长度不变，字符串里的 `--` 不算注释）。"""

    def test_line_and_nested_block_comments(self):
        code = (
            "a -- 行注释\n"
            "b /- 外层 /- 内层 -/ 还是注释 -/ c\n"
            'def s : String := "-- 不是注释"\n'
        )
        stripped = lean_utils.strip_comments(code)
        self.assertEqual(len(stripped), len(code))
        self.assertEqual(stripped.count("\n"), code.count("\n"))
        self.assertNotIn("行注释", stripped)
        self.assertNotIn("内层", stripped)
        self.assertIn('"-- 不是注释"', stripped)
        # 行首的 a / b / c 保留
        self.assertTrue(stripped.startswith("a "))
        self.assertIn("b ", stripped)
        self.assertIn(" c", stripped)

    def test_sorry_in_comments_not_counted(self):
        code = (
            "theorem t : True := by\n"
            "  -- 我写了 sorry 但其实没有\n"
            "  /- 这里也是 sorry -/\n"
            "  trivial\n"
        )
        decl = _decls(code)[0]
        self.assertTrue(decl["complete"])
        self.assertFalse(decl["has_sorry"])


class TestParseDeclarations(unittest.TestCase):
    """顶层声明识别与证明体解析。"""

    def test_simple_theorem_and_sorry(self):
        code = "theorem t : 1 = 1 := by\n  sorry\n"
        decl = _decls(code)[0]
        self.assertEqual(decl["kind"], "theorem")
        self.assertEqual(decl["name"], "t")
        self.assertTrue(decl["has_body"])
        self.assertFalse(decl["complete"])
        self.assertTrue(decl["has_sorry"])

    def test_complete_one_liner_and_next_line_by(self):
        code1 = "theorem t : 1 = 1 := rfl"
        decl1 = _decls(code1)[0]
        self.assertTrue(decl1["complete"])
        self.assertEqual(decl1["proof_lines"], 1)

        code2 = "theorem t : True\n    := by\n  trivial\n"
        decl2 = _decls(code2)[0]
        self.assertTrue(decl2["complete"])
        self.assertIn("trivial", decl2["proof_body"])

    def test_multiline_signature(self):
        code = (
            "theorem foo\n    (n : ℕ)\n    (h : n > 0) :\n    n ≥ 1 := by\n"
            "  omega\n"
        )
        decl = _decls(code)[0]
        self.assertEqual(decl["name"], "foo")
        self.assertTrue(decl["complete"])
        self.assertEqual(decl["start_line"], 0)
        self.assertEqual(decl["end_line"], 5)

    def test_attributes_and_modifiers(self):
        code = (
            "@[simp]\n"
            "theorem foo : True := by\n  trivial\n\n"
            "@[simp,\n  norm_num]\n"
            "private theorem bar : True := by\n  trivial\n\n"
            "noncomputable def baz : Nat := 0\n\n"
            "protected lemma qux : True := by\n  trivial\n"
        )
        decls = _decls(code)
        self.assertEqual([d["name"] for d in decls], ["foo", "bar", "qux"])
        self.assertTrue(all(d["complete"] for d in decls))

    def test_calc_chain(self):
        code = (
            "theorem c (a b : ℕ) (h : a = b) : a ≤ b := by\n"
            "  calc a = b := h\n"
            "       _ ≤ b := le_refl b\n"
        )
        decl = _decls(code)[0]
        self.assertTrue(decl["complete"])
        self.assertEqual(decl["proof_lines"], 3)
        self.assertIn("calc", decl["tactics"])

    def test_nested_have(self):
        code = (
            "theorem nest (n : ℕ) : n = n := by\n"
            "  have h : n + 0 = n := by simp\n"
            "  simpa using h\n"
        )
        decl = _decls(code)[0]
        self.assertTrue(decl["complete"])
        self.assertIn("have", decl["tactics"])

    def test_example_trivial(self):
        for code in (
            "example : 1 = 1 := rfl",
            "example : True := by trivial",
            "example : True := by\n  trivial",
            "example : 1 = 1 := by simp",
        ):
            decl = _decls(code)[0]
            self.assertTrue(decl["complete"], code)
            self.assertTrue(decl["trivial_example"], code)

    def test_example_nontrivial(self):
        code = (
            "example (a b : ℕ) : a + b = b + a := by\n"
            "  exact Nat.add_comm a b\n"
        )
        decl = _decls(code)[0]
        self.assertTrue(decl["complete"])
        self.assertFalse(decl["trivial_example"])

    def test_multiple_declarations_with_defs(self):
        code = (
            "import Mathlib\n\n"
            "def helper (n : Nat) : Nat := n + 1\n\n"
            "theorem t1 : True := by\n  sorry\n\n"
            "theorem t2 : True := by\n  trivial\n\n"
            "structure Point where\n  x : Nat\n  y : Nat\n"
        )
        decls = lean_utils.parse_declarations(code)
        kinds = [(d["kind"], d["name"]) for d in decls]
        self.assertEqual(
            kinds,
            [
                ("import", "Mathlib"),
                ("def", "helper"),
                ("theorem", "t1"),
                ("theorem", "t2"),
                ("structure", "Point"),
            ],
        )
        by_name = {d["name"]: d for d in decls}
        self.assertFalse(by_name["t1"]["complete"])
        self.assertTrue(by_name["t2"]["complete"])
        self.assertFalse(by_name["Point"]["has_body"])

    def test_where_clause_does_not_swallow_next_decl(self):
        code = (
            "def f : Nat := 0\n"
            "where\n"
            "  g : Nat := 1\n\n"
            "theorem after : True := by\n  sorry\n"
        )
        decls = lean_utils.parse_declarations(code)
        self.assertEqual([d["name"] for d in decls], ["f", "after"])
        self.assertEqual(decls[1]["start_line"], 4)

    def test_proof_lines_threshold(self):
        body_lines = "\n".join("  simp" for _ in range(13))
        code = "theorem long : True := by\n" + body_lines + "\n"
        decl = _decls(code)[0]
        self.assertEqual(decl["proof_lines"], 14)
        self.assertTrue(decl["complete"])


class TestTruncationDetection(unittest.TestCase):
    """v0.2.1：输出截断检测（未闭合代码围栏 / 未闭合块注释）。"""

    def test_unclosed_code_fence(self):
        self.assertFalse(lean_utils.has_unclosed_code_fence("普通文字"))
        self.assertFalse(
            lean_utils.has_unclosed_code_fence(
                "说明\n```lean\ntheorem t : True := by\n  trivial\n```\n结束"
            )
        )
        self.assertTrue(
            lean_utils.has_unclosed_code_fence(
                "说明\n```lean\ntheorem t : True := by"
            )
        )
        # 两个块：第二个没闭合
        self.assertTrue(
            lean_utils.has_unclosed_code_fence(
                "```lean\nexample : True := by trivial\n```\n```lean\nexample : 2 = 2"
            )
        )
        self.assertFalse(
            lean_utils.has_unclosed_code_fence(
                "```lean\nexample : True := by trivial\n```\n```lean\n"
                "example : 2 = 2 := rfl\n```"
            )
        )

    def test_unclosed_block_comment(self):
        # 真实 API 回归症状：文档注释 `/-- 13. …` 写到一半被 max_tokens 截断
        self.assertTrue(
            lean_utils.has_unclosed_block_comment(
                "/-- 13. 附近相等则极限相同。提示：δ = min r δ₁；rw [heq ...]。 -/"
            ) is False
        )
        self.assertTrue(
            lean_utils.has_unclosed_block_comment(
                "/-- 14. 多项式极限。提示：limit_pow、limit_const_mul。"
            )
        )
        self.assertFalse(lean_utils.has_unclosed_block_comment("theorem t : True := by trivial"))
        # 嵌套块注释
        self.assertFalse(lean_utils.has_unclosed_block_comment("/- 外 /- 内 -/ 外 -/"))
        self.assertTrue(lean_utils.has_unclosed_block_comment("/- 外 /- 内 -/"))
        # 行注释里的 /- 不算；字符串里的 /- 不算
        self.assertFalse(lean_utils.has_unclosed_block_comment("-- /- 只是行注释\ntheorem t : True := by trivial"))
        self.assertFalse(
            lean_utils.has_unclosed_block_comment('def s : String := "/- 不是注释"')
        )
        # 跨多行的文档注释正常闭合
        self.assertFalse(
            lean_utils.has_unclosed_block_comment(
                "/-- 第一行\n第二行 -/\ntheorem t : True := by trivial"
            )
        )


class TestSpliceContextFile(unittest.TestCase):
    """v0.2.1：把回答里的同名声明片段拼回上下文文件。"""

    CONTEXT = (
        "import Mathlib\n\n"
        "namespace Demo\n\n"
        "theorem first : 1 = 1 := by\n"
        "  sorry\n\n"
        "/-- 第二个 -/\n"
        "theorem second : 2 = 2 := by\n"
        "  sorry\n\n"
        "end Demo\n"
    )

    def test_has_top_level_import(self):
        self.assertTrue(lean_utils.has_top_level_import("import Mathlib\n\ntheorem t : True"))
        self.assertFalse(lean_utils.has_top_level_import("  import Mathlib\ntheorem t : True"))
        self.assertFalse(lean_utils.has_top_level_import("-- import Mathlib\ntheorem t"))

    def test_line_similarity(self):
        self.assertEqual(lean_utils.line_similarity("a\nb\nc", "a\nb\nc"), 1.0)
        self.assertLess(lean_utils.line_similarity("a\nb\nc", "x\ny\nz"), 0.2)
        self.assertEqual(lean_utils.line_similarity("", "a"), 0.0)

    def test_splice_replaces_declaration_and_keeps_rest(self):
        fragment = "theorem second : 2 = 2 := by\n  norm_num\n"
        result = lean_utils.splice_declarations(self.CONTEXT, fragment)
        self.assertIsNotNone(result)
        self.assertEqual(result["names"], ["second"])
        self.assertEqual(result["ranges"], [(9, 10)])  # 原文件第 9–10 行（1 基）
        code = result["code"]
        self.assertIn("import Mathlib", code)
        self.assertIn("theorem first", code)
        self.assertIn("/-- 第二个 -/", code)  # 文档注释不在替换范围内
        self.assertIn("  norm_num", code)
        self.assertIn("end Demo", code)
        self.assertEqual(code.count("sorry"), 1)  # 只替换了 second
        # line_map 长度与代码行数一致
        self.assertEqual(len(result["line_map"]), len(code.split("\n")))
        checked_index = code.split("\n").index("  norm_num")
        self.assertEqual(result["line_map"][checked_index], checked_index)

    def test_splice_returns_none_when_no_match(self):
        self.assertIsNone(
            lean_utils.splice_declarations(self.CONTEXT, "theorem other : True := by\n  sorry\n")
        )
        self.assertIsNone(lean_utils.splice_declarations("", "theorem t : True := by sorry"))

    def test_splice_lemma_and_theorem_same_name_compatible(self):
        fragment = "lemma second : 2 = 2 := by\n  norm_num\n"
        result = lean_utils.splice_declarations(self.CONTEXT, fragment)
        self.assertIsNotNone(result)
        self.assertIn("lemma second", result["code"])

    def test_find_declaration(self):
        decls = lean_utils.parse_declarations(self.CONTEXT)
        self.assertEqual(lean_utils.find_declaration(decls, "second")["kind"], "theorem")
        self.assertIsNone(lean_utils.find_declaration(decls, "missing"))


if __name__ == "__main__":
    unittest.main()
