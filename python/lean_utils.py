#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lean 代码解析工具（纯确定性解析，不调用 LLM）。

职责：
- 从 Markdown 回答中提取 ```lean 代码块（含源码位置，便于原地改写）；
- 剥离 Lean 注释（`--` 行注释、`/- ... -/` 可嵌套块注释，保持字符长度不变）；
- 识别顶层声明（theorem / lemma / example / def / instance / structure ...，
  支持 `@[...]` 属性、`private`/`noncomputable` 等修饰符、多行签名）；
- 判定定理证明体：是否 `:= by`、是否含 `sorry`/`admit`、证明行数、使用的 tactic；
- 把模型回答里的“同名声明片段”拼回上下文文件（v0.2.1 起供 Lean 校验用）；
- 检测输出截断（未闭合代码围栏 / 未闭合块注释），供 agent 在 max_tokens 截断时提示/重试。

供 agent.py（Lean 校验拼装）与 mechanical.py（逐洞机械性判定）使用；
只依赖标准库，兼容 Python 3.9+。
"""

import difflib
import re

# ---------------------------------------------------------------------------
# 代码块提取
# ---------------------------------------------------------------------------

# 匹配 Markdown 的 ```lean / ```lean4 / ```Lean 代码块（允许未闭合到文末）
_LEAN_BLOCK_RE = re.compile(
    r"(?is)(?P<open>^[ \t]*```[ \t]*lean[0-9]?[ \t]*\r?\n)"
    r"(?P<code>.*?)"
    r"(?P<close>^[ \t]*```[ \t]*$|\Z)",
    re.MULTILINE,
)

# 常见 tactic 集合（供 _extract_tactics 统计/调试使用；v0.3 无教练模式判据）
SAFE_TACTICS = frozenset(
    """
    exact apply intro intros simp simpa omega norm_num linarith ring positivity
    decide rfl assumption constructor refine calc use rw rwa trans norm_cast
    push_cast field_simp
    """.split()
)

# 常见复杂构造 tactic（仅用于统计/调试，不再作为策略判据）
UNSAFE_TACTICS = frozenset(
    """
    induction cases rcases obtain nlinarith wlog by_contra by_cases interval_cases
    """.split()
)

# tactic 词汇表：用于从证明体里抽取 tactic 名字（只做展示/调试统计）
_TACTIC_VOCAB = SAFE_TACTICS | UNSAFE_TACTICS | frozenset(
    """
    have show suffices specialize subst clear rename_i next case left right split
    contradiction exfalso trivial simp_all ring_nf omega lia gcongr aesop
    exact_mod_cast repeat first try all_goals any_goals focus swap rotate_left
    rotate_right ext funext congr unfold change generalize apply symm
    """.split()
)

# Lean 顶层命令/声明关键字：出现在顶格行时意味着“上一个声明结束”
TOP_LEVEL_KEYWORDS = frozenset(
    """
    import open namespace section end variable variables universe universes
    set_option local attribute export initialize mutual macro macro_rules syntax
    elab notation infix infixl infixr prefix postfix instance example theorem
    lemma def abbrev abbreviation structure class inductive axiom opaque
    noncomputable private protected partial unsafe nonrec deriving
    """.split()
)

# 声明关键字（parse_declarations 识别为“声明”的顶层关键字；
# 其余 top-level 关键字也会被扫描但 kind 不是证明，analyse 阶段会过滤）
DECL_KEYWORDS = TOP_LEVEL_KEYWORDS

# 声明修饰符（可出现在声明关键字之前）
MODIFIERS = frozenset(
    ["private", "protected", "noncomputable", "partial", "unsafe", "nonrec"]
)

# 视为“证明声明”的关键字（只有它们才有证明体）
PROOF_KEYWORDS = frozenset(["theorem", "lemma", "example"])

# 允许 `where` / termination_by 等子句跟在声明后面（不算新声明）
_DECL_CONTINUATION_KEYWORDS = frozenset(
    ["where", "termination_by", "decreasing_by", "deriving"]
)

_IMPORT_RE = re.compile(r"(?m)^[ \t]*import[ \t]+\S")
_SORRY_RE = re.compile(r"\b(sorry|admit)\b")
_NAME_RE = re.compile(r"^[ \t]*([^\s:(\[{]+)")
_IDENT_RE = re.compile(r"[A-Za-z_#][A-Za-z0-9_'!?]*")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_']*")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def count_lines(text):
    """统计文本行数（末尾换行不额外算一行）。"""
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def extract_lean_blocks(text):
    """提取 Markdown 中的所有 ```lean 代码块。

    返回列表，每项：`{"index", "code", "start", "end"}`，其中 `start`/`end`
    是 `code` 在原文中的字符区间，供原地改写使用。空代码块会被忽略。
    """
    blocks = []
    if not text:
        return blocks
    for match in _LEAN_BLOCK_RE.finditer(text):
        code = match.group("code")
        if not code.strip():
            continue
        blocks.append(
            {
                "index": len(blocks),
                "code": code,
                "start": match.start("code"),
                "end": match.end("code"),
            }
        )
    return blocks


def last_lean_block(text):
    """返回回答中最后一个 lean 代码块的代码；没有则返回 None。"""
    blocks = extract_lean_blocks(text)
    if not blocks:
        return None
    return blocks[-1]["code"]


def has_unclosed_code_fence(text):
    """判断 Markdown 文本里是否有**未闭合**的 ``` 代码围栏（输出被截断的症状）。

    按行扫描围栏：遇到 ``` 开头行切换开/关状态，扫到文末仍是打开状态即未闭合。
    语言标记（```lean / ```lean4）不参与判断。
    """
    if not text:
        return False
    fence_open = False
    for line in str(text).split("\n"):
        if not line.strip().startswith("```"):
            continue
        fence_open = not fence_open
    return fence_open


def has_import(code):
    """判断代码中是否有 `import ...` 行。"""
    return bool(_IMPORT_RE.search(code or ""))


def has_top_level_import(code):
    """判断代码里是否有**顶格** `import ...` 行（整文件块的必要特征）。

    片段里即使带 `  import ...` 缩进也不算：那通常只是模型在片段前补的
    `import Mathlib`，不代表它是完整文件。
    """
    return bool(re.search(r"(?m)^import[ \t]+\S", code or ""))


def ensure_mathlib_import(code):
    """若代码没有任何 import 行，则在最前面补 `import Mathlib`（协议 §8）。"""
    if not code:
        return code
    if has_import(code):
        return code
    return "import Mathlib\n\n" + code.lstrip("\n")


def has_sorry(code):
    """判断代码（已剥离注释后的文本）是否含 `sorry` / `admit`。"""
    return bool(_SORRY_RE.search(code or ""))


# ---------------------------------------------------------------------------
# 注释剥离（长度保持不变，便于按字符偏移改写）
# ---------------------------------------------------------------------------


def strip_comments(code):
    """剥离 Lean 注释，返回与原文字符数完全相同、换行位置一致的文本。

    处理规则：
    - `--` 到行尾为行注释；
    - `/- ... -/` 为块注释，Lean 允许嵌套；
    - 字符串字面量 `"..."` 原样保留（其中的 `--` 不算注释）；
    - 注释内容一律替换为空格（换行保留为换行）。
    """
    if not code:
        return code
    out = []
    i = 0
    length = len(code)
    while i < length:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < length else ""
        if ch == "-" and nxt == "-":
            while i < length and code[i] != "\n":
                out.append(" ")
                i += 1
        elif ch == "/" and nxt == "-":
            depth = 1
            out.append("  ")
            i += 2
            while i < length and depth > 0:
                if code.startswith("/-", i):
                    depth += 1
                    out.append("  ")
                    i += 2
                elif code.startswith("-/", i):
                    depth -= 1
                    out.append("  ")
                    i += 2
                else:
                    out.append("\n" if code[i] == "\n" else " ")
                    i += 1
        elif ch == '"':
            out.append(ch)
            i += 1
            while i < length:
                current = code[i]
                if current == "\\" and i + 1 < length:
                    out.append(code[i : i + 2])
                    i += 2
                    continue
                out.append(current)
                i += 1
                if current == '"':
                    break
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def has_unclosed_block_comment(code):
    """判断 Lean 代码里是否有**未闭合**的 `/- ... -/` 块注释。

    输出被 max_tokens 截断时最常见的就是注释写到一半（`unterminated comment`）；
    本函数按与 `strip_comments` 相同的规则扫描（处理嵌套、字符串、行注释），
    结束时块注释深度仍 > 0 即返回 True。
    """
    if not code:
        return False
    i = 0
    length = len(code)
    depth = 0
    while i < length:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < length else ""
        if ch == "-" and nxt == "-":
            while i < length and code[i] != "\n":
                i += 1
        elif ch == "/" and nxt == "-":
            depth += 1
            i += 2
            while i < length and depth > 0:
                if code.startswith("/-", i):
                    depth += 1
                    i += 2
                elif code.startswith("-/", i):
                    depth -= 1
                    i += 2
                elif code[i] == '"':
                    i += 1
                    while i < length:
                        if code[i] == "\\" and i + 1 < length:
                            i += 2
                            continue
                        if code[i] == '"':
                            i += 1
                            break
                        i += 1
                else:
                    i += 1
        elif ch == '"':
            i += 1
            while i < length:
                if code[i] == "\\" and i + 1 < length:
                    i += 2
                    continue
                if code[i] == '"':
                    i += 1
                    break
                i += 1
        else:
            i += 1
    return depth > 0


# ---------------------------------------------------------------------------
# 行 / 声明扫描
# ---------------------------------------------------------------------------


def _leading_indent(line):
    """返回行首缩进（tab 记 1，只关心是否顶格）。"""
    return len(line) - len(line.lstrip())


def _first_word(text):
    """取一段文本的第一个标识符/关键字（没有则返回空串）。"""
    match = re.match(r"[A-Za-z_#][A-Za-z0-9_'!?]*", text.lstrip())
    if match:
        return match.group(0)
    return ""


def _consume_attributes(clean_lines, line_idx, total_lines):
    """消费顶格的 `@[...]` 属性（可能跨行），返回 (属性结束行号, 该行剩余文本)。"""
    idx = line_idx
    if idx >= total_lines:
        return idx, ""
    text = clean_lines[idx]
    # 顶格行：属性从第 0 列开始（允许前导空格，但调用方只对顶格行调用）
    pos = _leading_indent(text)
    text = text[pos:]
    while text.lstrip().startswith("@["):
        start = text.find("@[")
        depth = 0
        cursor = start + 1  # 指向 '['
        while True:
            while cursor < len(text):
                ch = text[cursor]
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        cursor += 1
                        break
                cursor += 1
            if depth == 0:
                break
            idx += 1
            if idx >= total_lines:
                return idx, ""
            text = clean_lines[idx]
            cursor = 0
            # 跨行属性：新行整体都在属性内部，从头扫描
        text = text[cursor:]
    return idx, text


def _scan_decl_keyword(clean_lines, line_idx, total_lines):
    """从顶格行 line_idx 开始，跳过属性/修饰符，找到声明关键字。

    返回 `(关键字所在行号, 关键字)`；若该行不是声明起点则返回 `(None, None)`。
    """
    idx = line_idx
    guard = 0
    while idx < total_lines and guard < 20:
        rest = None
        idx, rest = _consume_attributes(clean_lines, idx, total_lines)
        if not rest or not rest.strip():
            idx += 1
            guard += 1
            continue
        words = rest.split()
        while words and words[0] in MODIFIERS:
            words = words[1:]
        if not words:
            # 整行只有修饰符（如 `noncomputable` 单独一行），继续看下一行
            idx += 1
            guard += 1
            continue
        keyword = words[0]
        if keyword in DECL_KEYWORDS:
            return idx, keyword
        return None, None
    return None, None


def _find_decl_end(clean_lines, keyword_line, total_lines):
    """找声明结束行（不含）：下一个顶格顶层命令所在行。"""
    idx = keyword_line + 1
    while idx < total_lines:
        text = clean_lines[idx]
        stripped = text.strip()
        if not stripped:
            idx += 1
            continue
        if _leading_indent(text) == 0:
            first = _first_word(stripped)
            if first in _DECL_CONTINUATION_KEYWORDS:
                idx += 1
                continue
            if first in TOP_LEVEL_KEYWORDS or stripped.startswith("@["):
                return idx
        idx += 1
    return total_lines


def _find_body_split(clean_text):
    """在声明文本里找顶层的 `:=`，返回 `:=` 的字符偏移；找不到返回 -1。

    只统计括号深度为 0 的 `:=`，从而跳过 `def f (x : Nat := 3)` 之类的默认参数。
    """
    depth = 0
    i = 0
    length = len(clean_text)
    while i < length:
        ch = clean_text[i]
        if ch in "([{⦃":
            depth += 1
        elif ch in ")]}⦄":
            if depth > 0:
                depth -= 1
        elif ch == ":" and i + 1 < length and clean_text[i + 1] == "=" and depth == 0:
            return i
        elif ch == '"':
            # 跳过字符串（注释已剥离，这里只防字符串里出现 :=）
            i += 1
            while i < length:
                if clean_text[i] == "\\" and i + 1 < length:
                    i += 2
                    continue
                if clean_text[i] == '"':
                    break
                i += 1
        i += 1
    return -1


def _decl_name(clean_text, kind):
    """从声明文本里取声明名（`example` 无名，返回 "example"）。"""
    if kind == "example":
        return "example"
    match = re.search(r"\b" + re.escape(kind) + r"\b\s+([^\s:(\[{]+)", clean_text)
    if match:
        return match.group(1).strip()
    match = _NAME_RE.match(clean_text.strip())
    if match:
        return match.group(1)
    return kind


def _extract_tactics(proof_body):
    """从证明体里启发式抽取 tactic 名字（仅用于统计/展示）。"""
    found = []
    seen = set()

    def add(token):
        if token in _TACTIC_VOCAB and token not in seen:
            seen.add(token)
            found.append(token)

    for line in proof_body.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        # 去掉行首的 goal 分隔符 / case 标记
        stripped = re.sub(r"^(?:[·.;]|<;>)\s*", "", stripped)
        stripped = re.sub(r"^case\b[^=]*=>\s*", "", stripped)
        stripped = re.sub(r"^\|\s*", "", stripped)
        match = _IDENT_RE.match(stripped)
        if match:
            add(match.group(0))
        # 行内 `by xxx` 形式
        for by_match in re.finditer(r"\bby\b\s+([A-Za-z_][A-Za-z0-9_']*)", stripped):
            add(by_match.group(1))
    return found


def _is_trivial_example(decl):
    """协议 §7.1 里所说的“example ... := rfl 这类一行平凡式”。

    处理：
    - `example : 1 = 1 := rfl`（body 只有一行 `rfl`）；
    - `example : True := by trivial` / `example : True := by\\n  trivial`
      （去掉 `by` 后只剩一个安全 tactic）。
    """
    if decl.get("kind") != "example" or not decl.get("complete"):
        return False
    body = decl.get("proof_body") or ""
    meaningful = [line.strip() for line in body.split("\n") if line.strip()]
    if meaningful and meaningful[0] == "by":
        meaningful = meaningful[1:]
    if not meaningful:
        return False
    if len(meaningful) > 1:
        return False
    text = re.sub(r"^by\b\s*", "", meaningful[0]).strip()
    head = _first_word(text)
    return head in ("rfl", "trivial", "simp", "decide", "norm_num", "assumption")


def _build_decl(original_lines, clean_lines, start_line, keyword_line, end_line, kind):
    """构造一个声明描述字典。"""
    # 去掉声明末尾的空行（避免把下一条声明前的空白吞掉）
    while end_line > keyword_line + 1 and not clean_lines[end_line - 1].strip():
        end_line -= 1
    decl_original = "\n".join(original_lines[start_line:end_line])
    decl_clean = "\n".join(clean_lines[start_line:end_line])
    name = _decl_name(decl_clean, kind)

    body_offset = _find_body_split(decl_clean)
    complete = False
    has_body = body_offset >= 0
    proof_body = ""
    proof_body_original = ""
    if has_body:
        proof_body = decl_clean[body_offset + 2 :]
        proof_body_original = decl_original[body_offset + 2 :]
        is_proof_kind = kind in PROOF_KEYWORDS
        complete = is_proof_kind and not has_sorry(proof_body)
    proof_lines = 0
    if has_body:
        proof_lines = sum(1 for line in proof_body.split("\n") if line.strip())

    decl = {
        "kind": kind,
        "name": name,
        "start_line": start_line,
        "keyword_line": keyword_line,
        "end_line": end_line,
        "has_body": has_body,
        "body_offset": body_offset,
        "complete": complete,
        "proof_lines": proof_lines,
        "has_sorry": has_sorry(proof_body),
        "tactics": _extract_tactics(proof_body),
        "header_text": decl_original[:body_offset] if has_body else decl_original,
        "proof_body": proof_body,
        "proof_body_original": proof_body_original,
    }
    decl["trivial_example"] = _is_trivial_example(decl)
    return decl


def parse_declarations(code):
    """解析 Lean 代码里的顶层声明（启发式，足够覆盖常见写法）。

    返回列表，每项包含：`kind`、`name`、`start_line`、`keyword_line`、`end_line`、
    `has_body`、`body_offset`、`complete`、`proof_lines`、`has_sorry`、`tactics`、
    `header_text`、`proof_body`、`trivial_example` 等字段。
    """
    if not code:
        return []
    clean = strip_comments(code)
    original_lines = code.split("\n")
    clean_lines = clean.split("\n")
    total = len(original_lines)
    decls = []
    idx = 0
    while idx < total:
        if not clean_lines[idx].strip() or _leading_indent(clean_lines[idx]) > 0:
            idx += 1
            continue
        keyword_line, kind = _scan_decl_keyword(clean_lines, idx, total)
        if kind is None:
            idx += 1
            continue
        end_line = _find_decl_end(clean_lines, keyword_line, total)
        decls.append(_build_decl(original_lines, clean_lines, idx, keyword_line, end_line, kind))
        idx = max(end_line, idx + 1)
    return decls


def proof_declarations(code):
    """只返回定理类（theorem / lemma / example）声明。"""
    return [decl for decl in parse_declarations(code) if decl["kind"] in PROOF_KEYWORDS]


# ---------------------------------------------------------------------------
# 上下文文件拼接（v0.2.1：把模型给的“同名声明片段”拼回当前文件再校验）
# ---------------------------------------------------------------------------

# 可以被同名片段整体替换的声明类型（协议要求 theorem/lemma/example/def/instance/...）
SPLICEABLE_KINDS = frozenset(
    """
    theorem lemma example def abbrev abbreviation instance structure class
    inductive opaque axiom
    """.split()
)

# 视为同一种声明的关键字组（Lean 里 theorem 与 lemma 等价）
_PROOF_LIKE_KINDS = frozenset(["theorem", "lemma"])


def _kind_group(kind):
    """把声明关键字归组：theorem/lemma 视为同类，其余看原文。"""
    return "theorem" if kind in _PROOF_LIKE_KINDS else kind


def find_declaration(declarations, name, kinds=None):
    """在 `parse_declarations` 的结果里按名字找声明（找不到返回 None）。

    `kinds` 非空时只在这些关键字里找。同名重复声明返回第一个。
    """
    if not name:
        return None
    for decl in declarations or []:
        if decl.get("name") != name:
            continue
        if kinds is not None and decl.get("kind") not in kinds:
            continue
        return decl
    return None


def line_similarity(text_a, text_b):
    """行级相似度（0..1）：按去空行/去首尾空白后的行做 difflib 比对。

    用于判断一个回答代码块是不是“近似整份文件”。超长输入先截断，
    避免 SequenceMatcher 在病态输入上过慢（本模块只做启发式判断）。
    """
    lines_a = [line.strip() for line in str(text_a or "").splitlines() if line.strip()]
    lines_b = [line.strip() for line in str(text_b or "").splitlines() if line.strip()]
    if not lines_a or not lines_b:
        return 0.0
    if len(lines_a) > 4000:
        lines_a = lines_a[:4000]
    if len(lines_b) > 4000:
        lines_b = lines_b[:4000]
    return difflib.SequenceMatcher(None, lines_a, lines_b, autojunk=False).ratio()


def splice_declarations(context_code, fragment_code):
    """把片段里与上下文文件同名的顶层声明替换进上下文文件。

    典型场景：用户让模型补全/修改当前文件里的 `theorem limit_add`，模型只回
    一个同名定理片段。单独校验该片段必然 unknown identifier；这里把原文件中
    该声明所在行范围换成片段里的声明文本，得到完整文件再交 Lean 校验。

    参数：
    - `context_code`：当前文件全文（chat context 的 file_content）；
    - `fragment_code`：模型回答里的一个 ```lean 代码块。

    返回字典（没有可替换的声明时返回 None）：
    - `code`：拼接后的完整文件；
    - `names`：被替换的声明名列表（按文件顺序）；
    - `line_map`：长度与 `code.split("\\n")` 一致；每个校验代码行（0 基）对应
      的原文件行号（0 基），插入的新行记 None，用于把 Lean 报错行号映射回原文件；
    - `ranges`：每个被替换声明在原文件里的行范围 `(起始行, 结束行)`（1 基，含两端）。

    替换规则：
    - 只替换 `SPLICEABLE_KINDS` 里的声明，名称相同且种类相容（theorem/lemma 互通）；
    - 替换范围就是原声明的 `[start_line, end_line)`（文档注释在范围外，原样保留）；
    - 范围不会越过下一个顶层声明（`parse_declarations` 已保证）。
    """
    context_text = str(context_code or "")
    fragment_text = str(fragment_code or "")
    if not context_text.strip() or not fragment_text.strip():
        return None

    context_lines = context_text.split("\n")
    fragment_lines = fragment_text.split("\n")
    context_decls = parse_declarations(context_text)
    fragment_decls = parse_declarations(fragment_text)
    if not context_decls or not fragment_decls:
        return None

    context_by_name = {}
    for decl in context_decls:
        name = decl.get("name")
        if not name or name in context_by_name:
            continue
        if decl.get("kind") in SPLICEABLE_KINDS:
            context_by_name[name] = decl
    if not context_by_name:
        return None

    replacements = []
    used_names = set()
    for frag_decl in fragment_decls:
        kind = frag_decl.get("kind")
        if kind not in SPLICEABLE_KINDS:
            continue
        name = frag_decl.get("name")
        if not name or name in used_names:
            continue
        target = context_by_name.get(name)
        if target is None:
            continue
        if _kind_group(target.get("kind")) != _kind_group(kind):
            continue
        start = frag_decl.get("start_line", 0)
        end = frag_decl.get("end_line", 0)
        fragment_body = "\n".join(fragment_lines[start:end])
        if not fragment_body.strip():
            continue
        replacements.append({"target": target, "text": fragment_body})
        used_names.add(name)

    if not replacements:
        return None

    replacements.sort(key=lambda item: item["target"].get("start_line", 0))
    output_lines = []
    line_map = []
    names = []
    ranges = []
    cursor = 0
    for item in replacements:
        target = item["target"]
        start = int(target.get("start_line", 0))
        end = int(target.get("end_line", 0))
        if start < cursor:  # 异常区间：跳过，避免重复/错位
            continue
        while cursor < start:
            output_lines.append(context_lines[cursor])
            line_map.append(cursor)
            cursor += 1
        for offset, fragment_line in enumerate(item["text"].split("\n")):
            output_lines.append(fragment_line)
            original_line = start + offset
            if 0 <= original_line < len(context_lines):
                line_map.append(original_line)
            else:
                line_map.append(None)
        cursor = end
        names.append(target.get("name") or "")
        ranges.append((start + 1, end))

    while cursor < len(context_lines):
        output_lines.append(context_lines[cursor])
        line_map.append(cursor)
        cursor += 1

    return {
        "code": "\n".join(output_lines),
        "names": names,
        "line_map": line_map,
        "ranges": ranges,
    }
