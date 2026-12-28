#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机械步骤判定（fill_mechanical 后端的确定性兜底，v0.3）。

对应 PROTOCOL.md §15.2：模型补全后**后端强制**做两件事：
1. 3 次编译尝试（由 agent.py 执行）；
2. 编译通过后，逐个检查“原本含 `sorry` 的声明”：
   - 用行级 diff（difflib）估算该洞/该声明新增（替换）的证明行数；
   - 若某个被补的洞新增 > 10 行 → 判定“不属于机械步骤”，把**该声明**回退为
     原始含 `sorry` 的版本；其余机械补全保留；
   - 回退后重新交给 Lean 校验（agent.py 执行），只剩 `sorry` warning 是允许的。

为什么不调用 LLM：模型对“是否机械”的判断不可靠，协议要求后端确定性兜底；
本模块只做启发式行级 diff，已知近似见函数 docstring。

只依赖标准库与 lean_utils，兼容 Python 3.9+。
"""

import difflib
import re

import i18n
import lean_utils

# 协议 §15.2：单个洞新增/替换的证明超过 10 行即非机械
MAX_MECHANICAL_HOLE_LINES = 10

# 行内的 sorry / admit（用词边界，避免匹配到 sorryFree 之类的标识符）
_SORRY_RE = re.compile(r"\b(?:sorry|admit)\b")


def _clean_lines(code):
    """剥离 Lean 注释后的行列表（行数与原文一致，便于按行号对齐）。"""
    text = str(code or "").replace("\r\n", "\n").replace("\r", "\n")
    clean = lean_utils.strip_comments(text)
    return clean.split("\n")


def _is_sorry_line(line):
    """该行（已剥注释）是否含 sorry/admit。"""
    return bool(_SORRY_RE.search(line or ""))


def _decl_lines(lines, decl):
    """取出一个声明在行列表里的原文行（[start_line, end_line)）。"""
    start = max(0, int(decl.get("start_line", 0)))
    end = max(start, int(decl.get("end_line", start)))
    return [lines[index] for index in range(start, min(end, len(lines)))]


def hole_line_counts(original_decl_code, final_decl_code):
    """用行级 diff 估算“每个被补的洞新增的证明行数”（纯函数）。

    做法：把原声明的行与最终声明的行做 `difflib.SequenceMatcher`，
    对每个删除/替换 hunk：
    - 被删除的行里含 `sorry`/`admit` → 说明这是一个被补的洞；
    - 该 hunk 新增的行数（j2 - j1）即这个洞的证明行数估计。

    返回字典：
    ```
    {
      "counts": [每个被补洞新增行数, ...],   # 按 hunk 顺序
      "covered": 被 hunk 覆盖的原 sorry 行数,
      "total_sorry": 原声明的 sorry 行数,
      "precise": covered == total_sorry,     # 是否每个洞都精确定位到
      "inserted_total": 整个声明新增的行数,   # 无法精确定位时的保守兜底
    }
    ```
    已知近似：
    - 一个 replace hunk 同时删除多行（含多个 sorry）时无法拆分行数，
      按整个 hunk 的新增行数算作一个洞（保守，偏严格）；
    - 新增但没对应删除 sorry 的行（如模型加了辅助 have）不计入洞行数；
    - `precise=False` 时调用方按“声明总新增行数”保守判定。
    """
    original_lines = str(original_decl_code or "").split("\n")
    final_lines = str(final_decl_code or "").split("\n")
    # 用剥注释后的文本判断 sorry（注释里的 sorry 不算洞），但行数与原文一致
    original_clean = _clean_lines(original_decl_code)
    matcher = difflib.SequenceMatcher(None, original_lines, final_lines, autojunk=False)
    counts = []
    covered = 0
    total_inserted = 0
    total_sorry = sum(1 for line in original_clean if _is_sorry_line(line))
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        inserted = max(0, j2 - j1)
        if tag in ("replace", "insert"):
            total_inserted += inserted
        if tag not in ("replace", "delete"):
            continue
        sorry_hits = 0
        for index in range(i1, min(i2, len(original_clean))):
            if _is_sorry_line(original_clean[index]):
                sorry_hits += 1
        if sorry_hits <= 0:
            continue
        covered += sorry_hits
        if tag == "replace":
            # 一个 hunk 里删掉多个 sorry 时无法再拆分：按一个洞计（保守）
            counts.append(inserted)
        else:  # delete：洞被整行删除，新增 0 行
            counts.extend([0] * sorry_hits)
    return {
        "counts": counts,
        "covered": covered,
        "total_sorry": total_sorry,
        "precise": covered == total_sorry,
        "inserted_total": total_inserted,
    }


def analyze_mechanical_completion(original_content, final_code,
                                  max_added_lines=MAX_MECHANICAL_HOLE_LINES,
                                  language="zh-CN"):
    """判定最终代码里哪些洞属于机械步骤，并给出回退后的完整文件（纯函数）。

    参数：
    - `original_content`：chat context 的 `file_content`（用户原始文件，含 sorry）；
    - `final_code`：Lean 校验通过的**完整文件**（模型整文件输出，或片段拼进原文件）；
    - `max_added_lines`：单洞行数上限（协议 §15.2 为 10）；
    - `language`：v0.9（协议 §21.3）说明文案语言（默认 zh-CN；en 时 note/reason 为英文，
      判定逻辑完全不变）。

    返回字典：
    ```
    {
      "filled": [{"name", "holes", "added_lines"}, ...],  # 保留的机械补全
      "reverted": [{"name", "reason"}, ...],             # 回退为原始 sorry 的声明
      "final_code": 回退后的完整文件文本,
      "holes_filled": 实际补上的洞数,
      "revert_count": 回退的声明数,
      "unrecoverable": bool,  # 最终文件里找不到原声明等：调用方应整体回退原文件
      "note": 说明（默认中文；language=en 时为英文；可为空）,
    }
    ```
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    result = {
        "filled": [],
        "reverted": [],
        "final_code": str(final_code or ""),
        "holes_filled": 0,
        "revert_count": 0,
        "unrecoverable": False,
        "note": "",
    }
    original = str(original_content or "")
    final = str(final_code or "")
    if not original.strip():
        result["note"] = tr(
            "没有当前文件内容，无法逐洞判定机械性（按编译结果返回）",
            "No current file content; cannot judge mechanicality hole by hole "
            "(returning the compile result)",
        )
        return result
    if not final.strip():
        result["unrecoverable"] = True
        result["note"] = tr(
            "最终代码为空，无法判定机械性",
            "Final code is empty; cannot determine mechanicality",
        )
        return result
    if final.strip() == original.strip():
        result["note"] = tr(
            "最终代码与原文件一致（没有补全任何洞）",
            "Final code is identical to the original file (no hole was filled)",
        )
        return result

    original_lines = original.split("\n")
    final_lines = final.split("\n")
    original_clean = _clean_lines(original)
    try:
        original_decls = lean_utils.parse_declarations(original)
        final_decls = lean_utils.parse_declarations(final)
    except Exception:  # noqa: BLE001 —— 解析失败不应让整次对话失败
        result["note"] = tr(
            "Lean 声明解析失败，跳过逐洞机械性判定",
            "Failed to parse Lean declarations; skipping the hole-by-hole "
            "mechanicality check",
        )
        return result

    reverts = []  # (start, end, original_decl_lines, name, reason)
    notes = []
    for decl in original_decls:
        if not decl.get("has_sorry"):
            continue
        name = str(decl.get("name") or decl.get("kind") or tr("(匿名声明)", "(anonymous declaration)"))
        target = lean_utils.find_declaration(final_decls, decl.get("name"))
        if target is None:
            result["unrecoverable"] = True
            result["note"] = tr(
                "最终回答的完整文件里找不到原声明 `{name}`，无法逐洞判定；".format(name=name)
                + "已整体回退为原始文件",
                "The original declaration `{name}` was not found in the final full "
                "file; cannot judge hole by hole; ".format(name=name)
                + "reverted entirely to the original file",
            )
            return result

        original_decl_code = "\n".join(_decl_lines(original_lines, decl))
        final_decl_code = "\n".join(_decl_lines(final_lines, target))
        stats = hole_line_counts(original_decl_code, final_decl_code)
        if stats["covered"] <= 0:
            # 原声明的 sorry 行在最终文件里没被替换（可能是模型原样保留）
            if target.get("has_sorry"):
                notes.append(tr(
                    "`{name}` 仍有未补全的洞（保留 sorry）".format(name=name),
                    "`{name}` still has an unfilled hole (kept `sorry`)".format(name=name),
                ))
            continue

        if not stats["precise"]:
            # 无法精确定位每个洞：按声明总新增行数保守判定（协议允许的近似）
            added_lines = max(stats["inserted_total"], max(stats["counts"] or [0]))
            reason = tr(
                "无法精确定位每个洞，按该声明总新增 {added} 行保守判定（> {max_lines} 行），"
                "不属于机械步骤".format(added=added_lines, max_lines=max_added_lines),
                "Cannot pinpoint each hole; conservatively judging by the declaration's "
                "total {added} added line(s) (> {max_lines} lines): not a mechanical "
                "step".format(added=added_lines, max_lines=max_added_lines),
            )
            if added_lines > max_added_lines:
                reverts.append(
                    (int(target["start_line"]), int(target["end_line"]),
                     _decl_lines(original_lines, decl), name,
                     tr(
                         "无法精确拆分洞，按声明总新增 {added} 行（> {max_lines} 行）判定非机械".format(
                             added=added_lines, max_lines=max_added_lines),
                         "Cannot split holes precisely; judged non-mechanical by the "
                         "declaration's total {added} added line(s) (> {max_lines} "
                         "lines)".format(added=added_lines, max_lines=max_added_lines),
                     )))
                continue
            # 未超限：保守保留，但 note 说明近似
            notes.append(tr(
                "`{name}` 的洞无法精确拆分，按声明总新增 {added} 行（≤ {max_lines}）保留".format(
                    name=name, added=added_lines, max_lines=max_added_lines),
                "`{name}` holes cannot be split precisely; kept based on the "
                "declaration's total {added} added line(s) (≤ {max_lines})".format(
                    name=name, added=added_lines, max_lines=max_added_lines),
            ))
            # covered = 被替换掉的原 sorry 行数（相邻洞可能被 diff 合并成一 hunk，
            # 所以“洞数”用 covered 而不是 hunk 数，更贴近实际补的洞）
            holes = max(1, int(stats["covered"]))
            result["filled"].append(
                {"name": name, "holes": holes, "added_lines": added_lines})
            result["holes_filled"] += holes
            continue

        max_hole = max(stats["counts"]) if stats["counts"] else 0
        added_total = sum(stats["counts"])
        if max_hole > max_added_lines:
            reverts.append(
                (int(target["start_line"]), int(target["end_line"]),
                 _decl_lines(original_lines, decl), name,
                 tr(
                     "某个洞新增 {lines} 行（> {max_lines} 行），不属于机械步骤，"
                     "已回退该声明为原始 sorry 版本".format(
                         lines=max_hole, max_lines=max_added_lines),
                     "A hole added {lines} line(s) (> {max_lines} lines): not a "
                     "mechanical step; reverted the declaration to the original "
                     "sorry version".format(
                         lines=max_hole, max_lines=max_added_lines),
                 ))
            )
            continue
        holes = max(1, int(stats["covered"]))
        result["filled"].append(
            {"name": name, "holes": holes, "added_lines": added_total})
        result["holes_filled"] += holes
        if target.get("has_sorry"):
            notes.append(tr(
                "`{name}` 仍有未补全的洞（保留 sorry，不影响编译）".format(name=name),
                "`{name}` still has an unfilled hole (kept `sorry`; does not affect "
                "compilation)".format(name=name),
            ))

    if reverts:
        new_lines = list(final_lines)
        # 从后往前替换，保证前面的行号不受影响
        for start, end, original_decl_lines, name, reason in sorted(
                reverts, key=lambda item: item[0], reverse=True):
            start = max(0, start)
            end = min(len(new_lines), max(start, end))
            new_lines[start:end] = original_decl_lines
            result["reverted"].append({"name": name, "reason": reason})
        result["final_code"] = "\n".join(new_lines)
        result["revert_count"] = len(result["reverted"])
        notes.append(tr(
            "已把 {count} 个非机械声明回退为原始 sorry 版本".format(
                count=result["revert_count"]),
            "Reverted {count} non-mechanical declaration(s) to the original sorry "
            "version".format(count=result["revert_count"]),
        ))

    result["note"] = (i18n.tr(lang, "；", "; ")).join(notes)
    return result
