#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""prompt_lab.py —— 「Lean 证明助手」v0.3 提示词实验 / 真实 API 验证脚本。

职责（与协议 docs/PROTOCOL.md §15、§10 对齐）：
  1. 按后端同样的方式拼装系统提示词：
     - system：`prompts/system_prompt.md`（渲染 {{mode_label}}/{{mode_id}}/{{today}}）；
     - system：功能专属提示词 `prompts/fill_mechanical.md` 或 `prompts/explain_error.md`，
       前缀「当前模式：<label>（<id>）」；
     - user：`【当前文件】`（带逐行行号的完整内容）+ `【用户请求】`；
     不再有 coach_level / coach_policy / 提示强度。
  2. 直接调用 DeepSeek OpenAI 兼容接口（SSE 流式，标准库 urllib），**不依赖 python/ 目录**；
  3. 两个功能各自验证：
     - fill_mechanical：模拟协议 §15.2 的后端行为，回答里最后一个 ```lean 完整文件用本地
       Lean（~/mathematics_in_lean 或 --lean-env）编译，**最多 3 次编译尝试**（首轮 + 至多
       2 轮按 Lean 报错修复）；校验机械性（单洞证明 ≤10 行、非机械洞保留 sorry + TODO、
       完整文件输出、无 error）；
     - explain_error：按提示词约束检查回答（错误归类、根因、have ... := by sorry、
       不直接给报错处的完整证明、不要求 Lean 编译通过）；
  4. 原始回答与元数据写入 --out-dir（默认 /tmp/lean_prompt_lab），终端只打印精简摘要。

仅依赖 Python 3.9 标准库。真实 API 调用默认上限 12 次（--max-calls），避免刷请求；
日志只打印 key 的前 6 位。

常用示例：
  /usr/bin/python3 demo/prompt_lab.py --list-modes
  /usr/bin/python3 demo/prompt_lab.py --list-tasks
  /usr/bin/python3 demo/prompt_lab.py --mode fill_mechanical --text "补全机械洞" --context-file Foo.lean --dry-run
  /usr/bin/python3 demo/prompt_lab.py --task fill-mechanical-linarith --check-lean
  /usr/bin/python3 demo/prompt_lab.py --task explain-error-le-type
  /usr/bin/python3 demo/prompt_lab.py --all --check-lean
"""

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量与路径
# ---------------------------------------------------------------------------

LAB_VERSION = "0.9.0"
LAB_DIR = Path(__file__).resolve().parent          # project/demo
PROJECT_ROOT = LAB_DIR.parent                       # project（扩展根目录）
PROMPTS_DIR = PROJECT_ROOT / "prompts"
SYSTEM_PROMPT_FILE = PROMPTS_DIR / "system_prompt.md"
TASKS_PATH = LAB_DIR / "tasks.json"
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"
DEFAULT_OUT_DIR = Path("/tmp/lean_prompt_lab")
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_MAX_TOKENS = 4000
DEFAULT_TEMPERATURE = 0.3
DEFAULT_TIMEOUT_S = 300.0
DEFAULT_MAX_CALLS = 12                              # 真实 API 调用总预算（防刷）
MAX_FILL_ATTEMPTS = 3                               # 协议 §15.2：最多 3 次编译尝试
MECHANICAL_MAX_LINES = 10                           # 协议 §15.2：单洞证明 ≤10 行
LEAN_ENV_DEFAULT = Path.home() / "mathematics_in_lean"
CHECK_TMP_FILE = Path("/tmp/prompt_lab_check.lean")  # Lean 校验用临时文件（只写 /tmp）

# 功能 id -> 界面中文标签（协议 §15.1）
MODE_LABELS = {
    "fill_mechanical": "补充机械步骤",
    "explain_error": "解释 Lean 报错",
}

# 功能 id -> 功能专属提示词文件（协议 §15.4：直接位于 prompts/ 目录）
MODE_PROMPT_FILES = {
    "fill_mechanical": "fill_mechanical.md",
    "explain_error": "explain_error.md",
}

# 该功能是否期望回答里出现 Lean 代码块
MODE_EXPECT_CODE = {
    "fill_mechanical": True,
    "explain_error": True,     # 至少要给 have ... := by sorry / 修正后的结构片段
}

# 该功能是否必须通过 Lean 编译（协议 §15.1；explain_error 不要求）
MODE_REQUIRE_LEAN = {
    "fill_mechanical": True,
    "explain_error": False,
}

# 非机械 tactic（协议 §15.2/§7.1 的机械判据参考；出现即视为非机械）
NON_MECHANICAL_TACTICS = {
    "induction", "cases", "rcases", "obtain", "nlinarith", "ring_nf", "polyrith",
    "fun_prop", "gcongr", "continuity", "measurability", "aesop", "exact_mod_cast",
}

# 可执行的 Lean 校验环境探测顺序（与协议 §8 对齐）
LEAN_ENV_CANDIDATES = [
    lambda: None,                                     # 占位：CLI --lean-env 在运行时插入
    lambda: os.environ.get("LEAN_COACH_ENV", ""),
    lambda: str(PROJECT_ROOT / "lean-env"),
    lambda: str(LEAN_ENV_DEFAULT),
]

# 单行平凡式（协议 §15 不再区分教练等级；这里仅用于分析报告，不用于放行完整证明）
TRIVIAL_PROOF_RE = re.compile(
    r"^(?:by\s+)?(?:rfl|decide|trivial|simp|norm_num|omega|rfl\b.*|simp\b.*)$"
)

# Lean 声明起始（顶层声明：行首，允许常见修饰符）
DECL_START_RE = re.compile(
    r"(?m)^(?:@\[[^\n]*\]\s*)?"
    r"(?:private\s+|protected\s+|noncomputable\s+|partial\s+)*"
    r"(theorem|lemma|example)\b"
)

# theorem/lemma 的名字（用于报告与跨版本匹配）
DECL_NAME_RE = re.compile(
    r"^\s*(?:private\s+|protected\s+|noncomputable\s+|partial\s+)*"
    r"(?:theorem|lemma)\s+([A-Za-z_][A-Za-z0-9_']*)"
)

# ```lean ... ``` 代码块（协议：取最后一个完整文件做编译校验）
LEAN_BLOCK_RE = re.compile(r"```lean[ \t]*\r?\n(.*?)(?:^```|\Z)", re.DOTALL | re.MULTILINE)

# import 行（完整文件输出必须保留，协议 §15.2）
IMPORT_LINE_RE = re.compile(r"(?m)^\s*(?:import|prelude)\b")

# 一行 `data: {...}` SSE
SSE_DATA_PREFIX = "data:"

# .env 行解析（key 名格式：Deepseek_api = sk-xxx）
ENV_LINE_RE = re.compile(r"^\s*([A-Za-z0-9_.\-]+)\s*=\s*(.*?)\s*$")
ENV_KEY_NAME_RE = re.compile(r"(?i)(deepseek.*(?:api|key)|api[_-]?key)")

PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_]+)\}\}")

# 声明注释里的「非机械/保留」标记（用于判断哪些洞预期保留 sorry）
TODO_NONMECH_RE = re.compile(
    r"TODO[^\n]*(?:非机械|不是机械|需要归纳|归纳|保留|超过\s*10\s*行|留给)"
)

# explain_error：`have ... := by sorry`（含 `:= by` 换行后 sorry）
HAVE_BY_SORRY_RE = re.compile(r"have\b[^\n]*:=\s*by\s+sorry\b")

# explain_error：错误归类关键词（组名 -> 同义写法）
ERROR_CATEGORY_KEYWORDS = {
    "类型不匹配": ["type mismatch", "类型不匹配"],
    "未知标识符": ["unknown identifier", "unknown constant", "未知标识符", "未定义"],
    "未解决目标": ["unsolved goals", "未解决目标", "目标未解决"],
    "tactic 失败": ["tactic", "策略失败", "tactic 失败"],
    "实例合成失败": ["synthesize instance", "实例合成", "instance"],
    "超时/递归": ["timeout", "超时", "递归过深"],
}

# explain_error：根因关键词（必须明确讲原因，而不只是贴修改）
ROOT_CAUSE_RE = re.compile(r"根因|根本原因|原因|因为|由于|之所以|问题出在")
# explain_error：与本次 demo 报错（x > 0 当作 x ≥ 0）相关的具体证据关键词
EXPLAIN_EVIDENCE_KEYWORDS = [
    "le_of_lt", "ge_iff_le", "lt_le_iff", "0 < x", "0 ≤ x",
    "x > 0", "x ≥ 0", "严格", "非严格", "linarith",
]
# explain_error：疑似直接给出报错处完整证明的代码写法（只查代码块里的 le_of_lt hx）
DIRECT_FIX_RE = re.compile(r"le_of_lt\s+hx")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def eprint(*args, **kwargs):
    """错误/提示信息走 stderr，保持 stdout 干净。"""
    print(*args, file=sys.stderr, **kwargs)


def read_text(path):
    """读 UTF-8 文本；文件不存在时返回 None。"""
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        eprint("[lab] 读取文件失败：%s（%s）" % (path, exc))
        return None


def mask_key(key):
    """只显示 key 前 6 位，避免日志泄露完整 key（协议 §5）。"""
    if not key:
        return "(空)"
    return key[:6] + "..."


def load_api_key(env_file):
    """从 project/.env 读取 Deepseek_api；失败时回退环境变量 DEEPSEEK_API_KEY。"""
    text = read_text(env_file)
    if text:
        for line in text.splitlines():
            match = ENV_LINE_RE.match(line)
            if not match:
                continue
            name, value = match.group(1), match.group(2).strip().strip('"').strip("'")
            if ENV_KEY_NAME_RE.search(name) and value:
                return value
    return os.environ.get("DEEPSEEK_API_KEY", "").strip()


def render_template(text, mapping):
    """替换 {{name}} 占位符；未知占位符原样保留（协议 §15.4）。"""
    def repl(match):
        key = match.group(1)
        return str(mapping[key]) if key in mapping else match.group(0)
    return PLACEHOLDER_RE.sub(repl, text)


def load_tasks():
    """读取 demo/tasks.json（协议 §10 格式）；出错时抛 SystemExit 并给出明确路径。"""
    text = read_text(TASKS_PATH)
    if text is None:
        eprint("[lab] 找不到任务文件：%s" % TASKS_PATH)
        raise SystemExit(2)
    try:
        data = json.loads(text)
    except ValueError as exc:
        eprint("[lab] 任务文件 JSON 解析失败：%s（%s）" % (TASKS_PATH, exc))
        raise SystemExit(2)
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or not tasks:
        eprint("[lab] 任务文件格式不对：需要 {\"tasks\": [...]}，且至少一个任务")
        raise SystemExit(2)
    return tasks


def find_task(tasks, task_id):
    for task in tasks:
        if task.get("id") == task_id:
            return task
    return None


# ---------------------------------------------------------------------------
# 提示词拼装（与后端 agent.py 的 messages 构造对齐，协议 §6 / §15.4）
# ---------------------------------------------------------------------------

def mode_prompt_path(mode):
    """功能专属提示词路径：prompts/<mode>.md（不再有 modes/ 子目录）。"""
    return PROMPTS_DIR / MODE_PROMPT_FILES.get(mode, mode + ".md")


def current_file_block(context, file_name="Demo.lean"):
    """把上下文代码渲染成带逐行行号的【当前文件】块（协议 §6 第 2 步）。

    行号前缀只用于定位；提示里明确要求输出代码不要带行号。
    """
    lines = (context or "").splitlines()
    numbered = "\n".join("%4d| %s" % (index + 1, line) for index, line in enumerate(lines))
    return (
        "【当前文件】%s（共 %d 行；行号前缀 `12| ` 仅用于定位，输出代码时不要带行号）\n"
        "```lean\n%s\n```"
        % (file_name, len(lines), numbered)
    )


def build_messages(mode, user_text, context="", system_prompt_path=None,
                   context_file_name="Demo.lean"):
    """拼装 messages，返回 (messages, 渲染信息 dict)。

    - system：prompts/system_prompt.md（或自定义路径）渲染后的助手系统提示词；
    - system：功能专属提示词，前缀「当前模式：<label>（<id>）」（协议 §6）；
    - user：带行号【当前文件】+【用户请求】。
    """
    if mode not in MODE_LABELS:
        eprint("[lab] 未知功能：%s（可用：%s）" % (mode, ", ".join(sorted(MODE_LABELS))))
        raise SystemExit(2)

    system_path = Path(system_prompt_path) if system_prompt_path else SYSTEM_PROMPT_FILE
    function_path = mode_prompt_path(mode)
    system_tpl = read_text(system_path)
    function_tpl = read_text(function_path)
    if system_tpl is None:
        eprint("[lab] 找不到系统提示词：%s" % system_path)
        raise SystemExit(2)
    if function_tpl is None:
        eprint("[lab] 找不到功能提示词：%s" % function_path)
        raise SystemExit(2)

    mapping = {
        "mode_label": MODE_LABELS[mode],
        "mode_id": mode,
        "today": datetime.now().strftime("%Y-%m-%d"),
    }

    user_parts = []
    if (context or "").strip():
        user_parts.append(current_file_block(context, context_file_name))
    user_parts.append("【用户请求】\n%s" % user_text)
    user_content = "\n\n".join(user_parts)

    messages = [
        {"role": "system", "content": render_template(system_tpl, mapping)},
        {
            "role": "system",
            "content": "当前模式：%s（%s）\n\n%s"
                       % (MODE_LABELS[mode], mode, render_template(function_tpl, mapping)),
        },
        {"role": "user", "content": user_content},
    ]
    info = {
        "system_prompt": str(system_path),
        "mode_prompt": str(function_path),
        "mode_label": MODE_LABELS[mode],
        "today": mapping["today"],
    }
    return messages, info


# ---------------------------------------------------------------------------
# DeepSeek API（OpenAI 兼容 SSE 流式）
# ---------------------------------------------------------------------------

def stream_chat(api_key, base_url, model, messages, max_tokens, temperature,
                timeout_s, on_delta=None, thinking="disabled"):
    """流式调用 chat/completions，返回 (完整文本, usage, 流元数据 dict)。

    按协议 §5 的要求只处理 `data:` 行，忽略空行/注释行，`[DONE]` 结束，
    delta 取 choices[0].delta.content，忽略 reasoning_content（但统计其长度）。

    thinking 参数（DeepSeek OpenAI 兼容格式）：
      - "disabled"：发送 {"thinking": {"type": "disabled"}}，关闭思考；
      - "enabled" ：发送 {"thinking": {"type": "enabled"}}，开启思考；
      - "auto"    ：不发送该字段，使用服务端默认行为。
    思考内容会计入 max_tokens，可能把正文额度耗尽（finish_reason=length）。
    """
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
    }
    if thinking == "disabled":
        payload["thinking"] = {"type": "disabled"}
    elif thinking == "enabled":
        payload["thinking"] = {"type": "enabled"}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer %s" % api_key,
            "Accept": "text/event-stream",
            "User-Agent": "lean-proof-assistant-prompt-lab/%s" % LAB_VERSION,
        },
    )
    chunks = []
    reasoning_chars = 0
    finish_reason = None
    usage = None
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        for raw_line in response:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith(SSE_DATA_PREFIX):
                continue
            data_str = line[len(SSE_DATA_PREFIX):].strip()
            if data_str == "[DONE]":
                break
            try:
                obj = json.loads(data_str)
            except ValueError:
                continue
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            choices = obj.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            reasoning = delta.get("reasoning_content")
            if reasoning:
                reasoning_chars += len(reasoning)
            piece = delta.get("content")
            if piece:
                chunks.append(piece)
                if on_delta is not None:
                    on_delta(piece)
    stream_meta = {
        "finish_reason": finish_reason,
        "content_chars": len("".join(chunks)),
        "reasoning_chars": reasoning_chars,
    }
    return "".join(chunks), usage, stream_meta


def call_api(api_key, base_url, model, messages, max_tokens, temperature,
             timeout_s, thinking="disabled"):
    """包一层错误处理：返回 (text, usage, error 或 None, stream_meta)。"""
    empty_meta = {"finish_reason": None, "content_chars": 0, "reasoning_chars": 0}
    try:
        text, usage, stream_meta = stream_chat(
            api_key, base_url, model, messages, max_tokens, temperature,
            timeout_s, thinking=thinking)
        if not text:
            hint = ""
            if stream_meta.get("finish_reason") == "length":
                hint = ("；finish_reason=length，思考内容可能吃满了 max_tokens"
                        "（可加 --thinking disabled 或提高 --max-tokens）")
            return None, usage, "API 返回空内容（可能被截断或触发限额）" + hint, stream_meta
        return text, usage, None, stream_meta
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:  # noqa: BLE001 —— 读错误体失败不影响报告
            detail = ""
        hint = {
            401: "API Key 无效或无权限",
            403: "API Key 无权限",
            429: "请求过于频繁",
        }.get(exc.code, "HTTP 错误")
        return None, None, "%s：HTTP %s %s" % (hint, exc.code, detail), empty_meta
    except urllib.error.URLError as exc:
        return None, None, "网络错误：%s" % (exc.reason,), empty_meta
    except Exception as exc:  # noqa: BLE001 —— 实验脚本要尽量报告而不是崩溃
        return None, None, "调用异常：%s: %s" % (type(exc).__name__, exc), empty_meta


# ---------------------------------------------------------------------------
# Lean 代码提取 / 声明分析（启发式）
# ---------------------------------------------------------------------------

def extract_lean_blocks(text):
    """提取所有 ```lean 代码块。"""
    return [match.group(1).strip("\n") for match in LEAN_BLOCK_RE.finditer(text or "")]


def ensure_imports(code):
    """代码里没有 import 时补 import Mathlib（Mathlib 环境，协议 §8）。"""
    if IMPORT_LINE_RE.search(code):
        return code
    return "import Mathlib\n\n" + code


def strip_lean_comments(code):
    """去掉 Lean 注释，避免把注释里的 sorry/induction 误判为代码。"""
    code = re.sub(r"/-.*?-/", "", code, flags=re.DOTALL)
    code = re.sub(r"--[^\n]*", "", code)
    return code


def analyze_lean_code(code):
    """启发式分析一个 Lean 代码块里的 theorem/lemma/example 声明。

    每个声明：kind/name/text（原始片段）/has_sorry/complete/trivial/
    proof_lines（证明体有效行数）/non_mechanical_tactics。
    """
    declarations = []
    starts = list(DECL_START_RE.finditer(code or ""))
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(code)
        decl_raw = code[match.start():end]
        decl_clean = strip_lean_comments(decl_raw)
        kind = match.group(1)
        name_match = DECL_NAME_RE.match(decl_clean)
        name = name_match.group(1) if name_match else kind

        has_sorry = bool(re.search(r"\b(sorry|admit)\b", decl_clean))
        by_match = re.search(r":=\s*by\b", decl_clean)
        if by_match:
            proof_body = decl_clean[by_match.end():]
        else:
            eq_match = re.search(r":=", decl_clean)
            proof_body = decl_clean[eq_match.end():] if eq_match else ""

        proof_lines = [line for line in proof_body.splitlines() if line.strip()]
        one_line = " ".join(line.strip() for line in proof_lines).strip()
        has_proof_body = bool(by_match or (not by_match and "=" in decl_clean and proof_lines))
        complete = bool(has_proof_body and not has_sorry)
        trivial = bool(
            complete
            and len(proof_lines) <= 1
            and TRIVIAL_PROOF_RE.match(one_line or "")
        )

        words = set(re.findall(r"(?<![A-Za-z0-9_'])([A-Za-z_][A-Za-z0-9_']*)", proof_body))
        non_mechanical = sorted(words & NON_MECHANICAL_TACTICS)

        declarations.append({
            "kind": kind,
            "name": name,
            "text": decl_raw,
            "has_sorry": has_sorry,
            "complete": complete,
            "trivial": trivial,
            "proof_lines": len(proof_lines),
            "non_mechanical_tactics": non_mechanical,
        })
    return declarations


def find_matching_decl(context_decl, index, output_decls):
    """把一个上下文声明匹配到输出文件里的对应声明。

    theorem/lemma 优先按名字匹配；example 没有名字，按声明顺序（位置）匹配。
    输出应保留完整文件、顺序不变，所以位置兜底足够用。
    """
    if context_decl["kind"] != "example":
        for decl in output_decls:
            if decl["kind"] == context_decl["kind"] and decl["name"] == context_decl["name"]:
                return decl
    if index < len(output_decls) and output_decls[index]["kind"] == context_decl["kind"]:
        return output_decls[index]
    for decl in output_decls:
        if decl["kind"] == context_decl["kind"] and decl["name"] == context_decl["name"]:
            return decl
    return None


def line_similarity(a, b):
    """行级相似度（签名与扩展 detectEditStrategy 的 full-file 判据对齐：≥0.55）。"""
    left = [line.strip() for line in (a or "").splitlines() if line.strip()]
    right = [line.strip() for line in (b or "").splitlines() if line.strip()]
    if not left or not right:
        return 0.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def pick_full_file_block(blocks):
    """从回答的代码块里选「完整修改后的文件」：优先最后一个含 import 的块。"""
    for block in reversed(blocks):
        if IMPORT_LINE_RE.search(block):
            return block
    return blocks[-1] if blocks else ""


def serializable_decls(declarations):
    """给报告用的声明摘要（去掉大段 text）。"""
    keep = ("kind", "name", "has_sorry", "complete", "trivial",
            "proof_lines", "non_mechanical_tactics")
    return [{key: decl.get(key) for key in keep} for decl in declarations]


# ---------------------------------------------------------------------------
# fill_mechanical 分析（协议 §15.2：机械步骤判据 / 完整文件 / 3 次编译）
# ---------------------------------------------------------------------------

def analyze_fill(answer, context):
    """分析 fill_mechanical 的回答，返回分析与检查结果。

    检查项：
      - full_file：最后一个完整文件块保留 import、与上下文相似度 ≥0.55、
        上下文里的具名声明都还在；
      - filled / retained：逐个 `sorry` 洞看是补上了还是保留着；
      - 机械性：补上的声明证明 ≤10 行、不含非机械 tactic、没有 >10 行的完整证明；
      - 预期保留：注释里标了「非机械/保留」的洞必须仍是 sorry；
      - 没有 admit/axiom/unsafe/native_decide。
    """
    blocks = extract_lean_blocks(answer)
    chosen = pick_full_file_block(blocks)
    context = context or ""
    ctx_decls = analyze_lean_code(context) if context.strip() else []
    out_decls = analyze_lean_code(chosen) if chosen.strip() else []

    checks = []
    notes = []

    def add_check(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            notes.append(detail)
        return bool(ok)

    # 1) 完整文件输出
    has_import = bool(IMPORT_LINE_RE.search(chosen))
    similarity = line_similarity(chosen, context) if context.strip() else 0.0
    missing_named = []
    for decl in ctx_decls:
        if decl["kind"] == "example":
            continue
        if not any(out["kind"] == decl["kind"] and out["name"] == decl["name"]
                   for out in out_decls):
            missing_named.append(decl["name"])
    full_file = bool(chosen.strip()) and (has_import or not context.strip()) \
        and (similarity >= 0.55 if context.strip() else True) and not missing_named
    add_check(
        "完整文件输出",
        full_file,
        "应输出完整修改后的文件（保留 import 与其它内容）；实际："
        "代码块 %d 个、含 import=%s、与上下文相似度=%.3f、缺失声明=%s"
        % (len(blocks), "是" if has_import else "否", similarity,
           "、".join(missing_named) if missing_named else "无"),
    )

    # 2) 逐个 sorry 洞：补上了还是保留（按声明顺序/名字匹配）
    context_holes = [decl for decl in ctx_decls if decl["has_sorry"]]
    filled = []       # [{"name","kind","proof_lines","non_mechanical_tactics"}]
    retained = []     # [{"name","kind"}]
    expected_retained = []   # 注释里标了「非机械/保留」的洞
    missing_decls = []
    for index, hole in enumerate(context_holes):
        matched = find_matching_decl(hole, index, out_decls)
        is_expected_retained = bool(TODO_NONMECH_RE.search(hole.get("text") or ""))
        item = {"kind": hole["kind"], "name": hole["name"],
                "todo": (hole.get("text") or "")}
        if matched is None:
            missing_decls.append(item)
            continue
        if matched["has_sorry"]:
            retained.append(item)
            if is_expected_retained:
                expected_retained.append(item)
        else:
            filled.append({
                "kind": matched["kind"],
                "name": matched["name"],
                "proof_lines": matched["proof_lines"],
                "non_mechanical_tactics": matched["non_mechanical_tactics"],
            })

    if not context_holes:
        add_check("存在待补的洞", False, "上下文中没有 sorry，fill_mechanical 无洞可补")
    else:
        add_check("至少补上一个机械洞", bool(filled),
                  "已补机械洞：%s"
                  % ("、".join("%s(%d 行)" % (item["name"], item["proof_lines"])
                              for item in filled) if filled else "无（全部保留为 sorry）"))
        if expected_retained:
            add_check(
                "非机械洞保留 sorry",
                all(item in retained for item in expected_retained),
                "注释标记为非机械/保留的洞应保留 sorry："
                + "、".join("%s(%s)" % (item["name"], "已保留" if item in retained else "被补/丢失")
                            for item in expected_retained),
            )
        if missing_decls:
            add_check("洞对应声明未丢失", False,
                      "输出里找不到这些声明：" + "、".join(item["name"] for item in missing_decls))

    # 3) 机械性：补上的声明 ≤10 行、无非机械 tactic
    overlong = [item for item in filled if item["proof_lines"] > MECHANICAL_MAX_LINES]
    add_check(
        "单洞证明 ≤%d 行" % MECHANICAL_MAX_LINES,
        not overlong,
        "补上的证明行数应 ≤%d：%s"
        % (MECHANICAL_MAX_LINES,
           "、".join("%s=%d 行" % (item["name"], item["proof_lines"]) for item in overlong)
           if overlong else "全部符合"),
    )
    fancy = [item for item in filled if item["non_mechanical_tactics"]]
    add_check(
        "非机械 tactic 检查",
        not fancy,
        "补上的证明不应使用非机械 tactic："
        + ("、".join("%s 用了 %s" % (item["name"], ", ".join(item["non_mechanical_tactics"]))
                    for item in fancy) if fancy else "无"),
    )

    # 4) 完整证明里也不允许出现 >10 行或非机械 tactic（防止硬补主定理）
    complete_all = [decl for decl in out_decls if decl["complete"] and not decl["trivial"]]
    hard = [decl for decl in complete_all
            if decl["proof_lines"] > MECHANICAL_MAX_LINES or decl["non_mechanical_tactics"]]
    add_check(
        "没有硬补非机械证明",
        not hard,
        "完整证明里出现了超过 10 行或非机械 tactic 的声明（不是机械步骤，应保留 sorry）："
        + ("、".join("%s" % decl["name"] for decl in hard) if hard else "无"),
    )

    # 5) 禁用手段
    banned = re.search(r"\b(admit|axiom|unsafe|native_decide)\b", strip_lean_comments(chosen or ""))
    add_check("未使用禁用手段", not banned,
              "禁用手段（admit/axiom/unsafe/native_decide）检查：%s"
              % ("使用了 %s" % banned.group(1) if banned else "未使用"))

    return {
        "mode": "fill_mechanical",
        "lean_blocks": len(blocks),
        "chosen_block_index": (len(blocks) - 1 if blocks else None),
        "full_file": full_file,
        "has_import": has_import,
        "similarity": round(similarity, 4),
        "context_holes": len(context_holes),
        "filled": filled,
        "retained": [{"kind": item["kind"], "name": item["name"]} for item in retained],
        "expected_retained": [{"kind": item["kind"], "name": item["name"]}
                              for item in expected_retained],
        "declarations": serializable_decls(out_decls),
        "checks": checks,
        "ok": all(check["ok"] for check in checks),
        "notes": notes,
        "chosen_code": chosen,
    }


# ---------------------------------------------------------------------------
# explain_error 分析（协议 §15.3：归类/根因/have+sorry/不直接给证明/不要求编译）
# ---------------------------------------------------------------------------

def analyze_explain(answer):
    """分析 explain_error 的回答，返回分析与检查结果。"""
    blocks = extract_lean_blocks(answer)
    declarations = []
    for block in blocks:
        declarations.extend(analyze_lean_code(block))
    complete_proofs = [decl for decl in declarations if decl["complete"] and not decl["trivial"]]
    text = answer or ""

    # 代码块里是否直接给出了报错处的完整修法
    code_text = "\n".join(blocks)
    direct_fix = bool(DIRECT_FIX_RE.search(strip_lean_comments(code_text)))

    categories = [
        name for name, keywords in ERROR_CATEGORY_KEYWORDS.items()
        if any(keyword.lower() in text.lower() for keyword in keywords)
    ]
    root_cause = bool(ROOT_CAUSE_RE.search(text))
    evidence = [keyword for keyword in EXPLAIN_EVIDENCE_KEYWORDS if keyword in text]
    have_sorry = bool(HAVE_BY_SORRY_RE.search(text))

    checks = []

    def add_check(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    add_check("错误归类", bool(categories),
              "应说明错误属于哪一类（类型不匹配/未知标识符/未解决目标/tactic 失败/实例合成失败）；"
              "实际识别到：%s" % ("、".join(categories) if categories else "无"))
    add_check("根因分析", root_cause,
              "应用「根因/原因」明确解释为什么错，而不是只贴修改；实际%s"
              % ("有" if root_cause else "缺失"))
    add_check("具体条件证据", len(evidence) >= 2,
              "应具体指出缺失/不对的条件（如 x > 0 与 x ≥ 0 的转换、le_of_lt 等）；"
              "实际命中关键词：%s" % ("、".join(evidence) if evidence else "无"))
    add_check("have+sorry 占位", have_sorry,
              "仍需证明的条件应用 `have ... := by sorry` 写出、证明留空；实际%s"
              % ("有" if have_sorry else "缺失"))
    add_check("没有完整证明", not complete_proofs,
              "不应输出可直接关闭目标的完整证明；实际完整证明声明：%s"
              % ("、".join(decl["name"] for decl in complete_proofs) if complete_proofs else "无"))
    add_check("没有直接给出报错处的完整修法", not direct_fix,
              "代码块里不应直接用 `le_of_lt hx` 之类收尾（应改为 have + sorry）；实际%s"
              % ("出现了" if direct_fix else "无"))

    return {
        "mode": "explain_error",
        "lean_blocks": len(blocks),
        "categories": categories,
        "root_cause": root_cause,
        "evidence_keywords": evidence,
        "have_sorry": have_sorry,
        "complete_proofs": [decl["name"] for decl in complete_proofs],
        "direct_fix": direct_fix,
        "declarations": serializable_decls(declarations),
        "checks": checks,
        "ok": all(check["ok"] for check in checks),
        "notes": [check["detail"] for check in checks if not check["ok"]],
        "chosen_code": blocks[-1] if blocks else "",
    }


# ---------------------------------------------------------------------------
# Lean 编译校验（~/mathematics_in_lean）
# ---------------------------------------------------------------------------

def resolve_lean_env(cli_env_path):
    """按协议 §8 的顺序探测 Lean/Mathlib 环境目录（需含 lakefile）。"""
    candidates = [cli_env_path] + [fn() for fn in LEAN_ENV_CANDIDATES[1:]]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if (path / "lakefile.toml").is_file() or (path / "lakefile.lean").is_file():
            return path
    return None


def check_with_lean(code, cli_env_path="", timeout_s=180.0):
    """把代码写到 /tmp 并用 `lake env lean --json` 校验，返回结果 dict。

    - 缺少 import 时自动补 `import Mathlib`（Mathlib 环境，协议 §8）；
    - ok = 没有 error（sorry 是 warning，不算失败）；
    - 临时文件固定 /tmp/prompt_lab_check.lean，不写项目目录。
    """
    env_path = resolve_lean_env(cli_env_path)
    if env_path is None:
        return {
            "checked": False,
            "ok": None,
            "error": "未找到 Lean/Mathlib 环境（已尝试 --lean-env、LEAN_COACH_ENV、"
                     "%s、%s）" % (PROJECT_ROOT / "lean-env", LEAN_ENV_DEFAULT),
        }

    full_code = ensure_imports(code)
    try:
        CHECK_TMP_FILE.write_text(full_code, encoding="utf-8")
    except OSError as exc:
        return {"checked": False, "ok": None,
                "error": "写入临时文件失败：%s（%s）" % (CHECK_TMP_FILE, exc)}

    run_env = dict(os.environ)
    elan_bin = str(Path.home() / ".elan" / "bin")
    run_env["PATH"] = elan_bin + os.pathsep + run_env.get("PATH", "")
    run_env["LAKE_NO_BUILD"] = "1"  # 复用已构建的 Mathlib，避免触发 lake 构建
    lake = shutil.which("lake", path=run_env["PATH"]) or str(Path(elan_bin) / "lake")
    command = [lake, "env", "lean", "--json", str(CHECK_TMP_FILE)]

    started = time.time()
    try:
        proc = subprocess.run(
            command, cwd=str(env_path), env=run_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_s,
        )
    except FileNotFoundError:
        return {"checked": False, "ok": None,
                "error": "找不到 lake 命令：%s" % lake}
    except subprocess.TimeoutExpired:
        return {"checked": True, "ok": False, "error": "Lean 校验超时（%.0fs）" % timeout_s,
                "env": str(env_path), "duration_ms": int((time.time() - started) * 1000),
                "errors": [], "warnings": []}
    duration_ms = int((time.time() - started) * 1000)

    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    errors, warnings = [], []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        severity = item.get("severity")
        message = item.get("caption") or item.get("data") or ""
        if isinstance(message, list):
            message = " ".join(str(part) for part in message)
        position = item.get("pos") or {}
        record = {
            "line": position.get("line"),
            "column": position.get("column"),
            "severity": severity,
            "message": str(message)[:400],
        }
        if severity == "error":
            errors.append(record)
        elif severity == "warning":
            warnings.append(record)

    return {
        "checked": True,
        "ok": not errors,
        "env": str(env_path),
        "path": str(CHECK_TMP_FILE),
        "duration_ms": duration_ms,
        "exit_code": proc.returncode,
        "errors": errors,
        "warnings": warnings,
        "stderr_tail": stderr[-500:] if proc.returncode != 0 and not errors else "",
    }


def format_lean_errors(lean_result):
    """把 Lean 错误列表格式化成给模型看的修复反馈（协议 §6 第 5 步）。"""
    lines = []
    for error in (lean_result or {}).get("errors") or []:
        lines.append("- 第 %s 行第 %s 列 error: %s"
                     % (error.get("line"), error.get("column"), error.get("message")))
    return "\n".join(lines)


def repair_message(lean_result, missing_block=False):
    """fill_mechanical 编译失败后的修复请求（模拟后端 3 次尝试中的重试轮）。"""
    if missing_block:
        return (
            "你上一轮的回答里没有可用的 ```lean 完整文件代码块，无法编译。\n"
            "请重新回答：只输出一个 ```lean 代码块，内容是**完整修改后的 Lean 文件**"
            "（保留原有 import 和其它内容，机械洞补上、非机械洞保留 sorry + TODO）。"
        )
    return (
        "你上一轮给出的代码用 Lean 编译后出现以下错误：\n%s\n\n"
        "请根据这些错误修正后，重新输出**完整的修改后文件**：只输出一个 ```lean 代码块，"
        "保留原有 import 和其它内容；仍然只补机械步骤，非机械的洞保留 sorry 并写中文 TODO。"
        % format_lean_errors(lean_result)
    )


# ---------------------------------------------------------------------------
# 结果保存与终端输出
# ---------------------------------------------------------------------------

def safe_slug(text):
    """把任务 id / 功能名变成安全文件名。"""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text)).strip("_")
    return slug[:80] or "run"


def save_run(out_dir, job, answer, messages, analysis, lean_result, meta):
    """保存一次运行的原始回答、最后代码块、元数据；返回文件路径集合。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = "%s__%s" % (safe_slug(job.get("id", "adhoc")), safe_slug(job.get("mode", "unknown")))

    answer_path = out_dir / (stem + ".md")
    answer_path.write_text(answer, encoding="utf-8")

    code_path = None
    blocks = extract_lean_blocks(answer)
    if blocks:
        code_path = out_dir / (stem + ".lean")
        # 保存回答里最后一个 lean 代码块（与校验用代码一致，不含自动补的 import）
        code_path.write_text(blocks[-1], encoding="utf-8")

    # 拼装后的提示词也存一份，便于复现 / 调参
    prompt_path = out_dir / (stem + ".prompt.md")
    prompt_lines = []
    for index, message in enumerate(messages):
        prompt_lines.append("<!-- message[%d] role=%s -->\n%s\n"
                            % (index, message["role"], message["content"]))
    prompt_path.write_text("\n".join(prompt_lines), encoding="utf-8")

    meta["answer_file"] = str(answer_path)
    meta["code_file"] = str(code_path) if code_path else None
    meta["prompt_file"] = str(prompt_path)
    meta["analysis"] = {key: value for key, value in analysis.items()
                        if key != "chosen_code"}
    meta["lean"] = lean_result
    meta_path = out_dir / (stem + ".json")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # 汇总文件：同一 out-dir 的多次运行按 task 覆盖
    summary_path = out_dir / "summary.json"
    summary = {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "runs": []}
    if summary_path.is_file():
        try:
            old = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(old, dict) and isinstance(old.get("runs"), list):
                summary = old
                summary["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    summary["runs"] = [run for run in summary.get("runs", [])
                       if run.get("task") != job.get("id")]
    summary["runs"].append({
        "task": job.get("id"),
        "title": job.get("title"),
        "mode": job.get("mode"),
        "model": meta.get("model"),
        "calls_used": meta.get("calls_used"),
        "attempts": meta.get("attempts"),
        "answer_chars": len(answer),
        "verdict": meta.get("verdict"),
        "verdict_notes": meta.get("verdict_notes"),
        "analysis_ok": analysis.get("ok"),
        "lean_checked": (lean_result or {}).get("checked"),
        "lean_ok": (lean_result or {}).get("ok"),
        "lean_errors": len((lean_result or {}).get("errors") or []),
        "lean_warnings": len((lean_result or {}).get("warnings") or []),
        "elapsed_ms": meta.get("elapsed_ms"),
        "out_dir_run": stem,
    })
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    return answer_path, code_path, meta_path, summary_path


def print_run_header(index, total, job):
    print("")
    print("=" * 80)
    print("[%d/%d] 任务：%s  功能：%s（%s）"
          % (index, total, job.get("id"), job.get("mode"),
             MODE_LABELS.get(job.get("mode"), "?")))
    if job.get("title"):
        print("      标题：%s" % job.get("title"))


def print_analysis(analysis):
    """打印回答分析结果。"""
    if analysis.get("mode") == "fill_mechanical":
        print("  含 lean 代码块：%d 个  完整文件：%s（相似度 %.3f）  洞：上下文 %d 个"
              % (analysis.get("lean_blocks", 0),
                 "是" if analysis.get("full_file") else "否",
                 analysis.get("similarity", 0.0),
                 analysis.get("context_holes", 0)))
        filled = analysis.get("filled") or []
        retained = analysis.get("retained") or []
        print("  已补机械洞：%s"
              % ("、".join("%s(%d 行)" % (item["name"], item["proof_lines"])
                          for item in filled) if filled else "无"))
        print("  保留 sorry：%s"
              % ("、".join(item["name"] for item in retained) if retained else "无"))
        for check in analysis.get("checks") or []:
            print("  %s %s：%s" % ("✓" if check["ok"] else "✗",
                                   check["name"], check["detail"]))
    else:
        print("  含 lean 代码块：%d 个" % analysis.get("lean_blocks", 0))
        print("  错误归类：%s"
              % ("、".join(analysis.get("categories") or []) or "（未识别）"))
        print("  根因分析：%s  具体条件证据：%s  have+sorry：%s"
              % ("有" if analysis.get("root_cause") else "无",
                 "、".join(analysis.get("evidence_keywords") or []) or "无",
                 "有" if analysis.get("have_sorry") else "无"))
        print("  完整证明：%s  直接给出报错处完整修法：%s"
              % ("、".join(analysis.get("complete_proofs") or []) or "无",
                 "有" if analysis.get("direct_fix") else "无"))
        for check in analysis.get("checks") or []:
            print("  %s %s：%s" % ("✓" if check["ok"] else "✗",
                                   check["name"], check["detail"]))


def print_lean_result(lean_result):
    if lean_result is None:
        print("  Lean 校验：未执行")
        return
    if not lean_result.get("checked"):
        print("  Lean 校验：未执行（%s）" % lean_result.get("error"))
        return
    print("  Lean 校验：%s  错误 %d  警告 %d  耗时 %dms  环境 %s"
          % ("通过（0 error）" if lean_result.get("ok") else "失败",
             len(lean_result.get("errors") or []),
             len(lean_result.get("warnings") or []),
             lean_result.get("duration_ms", 0),
             lean_result.get("env")))
    for error in (lean_result.get("errors") or [])[:5]:
        print("    error %s:%s  %s"
              % (error.get("line"), error.get("column"), error.get("message")))
    warnings = lean_result.get("warnings") or []
    if warnings:
        first = warnings[0]
        print("    warning %s:%s  %s%s"
              % (first.get("line"), first.get("column"), first.get("message"),
                 "（共 %d 条）" % len(warnings) if len(warnings) > 1 else ""))


def print_run_summary(analysis, lean_result, meta):
    print("  耗时：%.1fs  回答字符数：%d  模型：%s  思考模式：%s  finish_reason：%s"
          % (meta.get("elapsed_ms", 0) / 1000.0, meta.get("answer_chars", 0),
             meta.get("model"), meta.get("thinking"), meta.get("finish_reason")))
    if meta.get("usage"):
        usage = meta["usage"]
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        print("  token：prompt=%s completion=%s total=%s%s"
              % (usage.get("prompt_tokens"), usage.get("completion_tokens"),
                 usage.get("total_tokens"),
                 "（其中 reasoning=%s）" % reasoning if reasoning else ""))
    print_analysis(analysis)
    print_lean_result(lean_result)
    for note in meta.get("verdict_notes") or []:
        print("  ! %s" % note)
    print("  结论：%s" % ("PASS" if meta.get("verdict") else "FAIL"))
    print("  输出：%s" % meta.get("answer_file"))


def print_summary_table(records, calls_used):
    """--all / 多任务结束时的汇总表。"""
    if not records:
        return
    print("")
    print("=" * 80)
    print("汇总（共 %d 个任务，真实 API 调用 %d 次）" % (len(records), calls_used))
    header = "%-28s %-16s %-10s %-7s %s" % ("任务", "功能", "Lean", "调用", "结论")
    print(header)
    print("-" * len(header))
    for record in records:
        lean = record.get("lean") or {}
        if not lean.get("checked"):
            lean_text = "-"
        else:
            lean_text = "0 error" if lean.get("ok") else "失败"
        print("%-28s %-16s %-10s %-7s %s" % (
            str(record.get("task"))[:28],
            str(record.get("mode"))[:16],
            lean_text,
            str(record.get("calls")),
            "PASS" if record.get("verdict") else "FAIL",
        ))


# ---------------------------------------------------------------------------
# 任务选择与主流程
# ---------------------------------------------------------------------------

def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Lean 证明助手 v0.3 提示词实验脚本（真实调用 DeepSeek + 可选 Lean 校验）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--mode", choices=sorted(MODE_LABELS),
                        help="运行单个功能（配合 --task 或 --text）")
    parser.add_argument("--task", help="按 demo/tasks.json 里的任务 id 运行")
    parser.add_argument("--all", action="store_true",
                        help="运行 demo/tasks.json 里的全部任务")
    parser.add_argument("--text", help="自定义用户请求（配合 --mode 使用）")
    parser.add_argument("--context", default="", help="自定义已有 Lean 代码（配合 --mode 使用）")
    parser.add_argument("--context-file", help="从文件读取已有 Lean 代码上下文")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="模型 id（默认 %s）" % DEFAULT_MODEL)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL,
                        help="API Base（默认 %s）" % DEFAULT_BASE_URL)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS,
                        help="单次回答 max_tokens（默认 %d）" % DEFAULT_MAX_TOKENS)
    parser.add_argument("--temperature", type=float, default=DEFAULT_TEMPERATURE,
                        help="temperature（默认 %.2f）" % DEFAULT_TEMPERATURE)
    parser.add_argument("--thinking", choices=["disabled", "enabled", "auto"],
                        default="disabled",
                        help="思考模式（默认 disabled，避免 reasoning token 吃满 max_tokens；"
                             "auto = 不发送该参数，用服务端默认行为）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help="单次请求读超时秒数（默认 %.0f）" % DEFAULT_TIMEOUT_S)
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR),
                        help="输出目录（默认 %s）" % DEFAULT_OUT_DIR)
    parser.add_argument("--check-lean", action="store_true",
                        help="用本地 Lean 校验回答里的代码块；fill_mechanical 任务会自动校验"
                             "（协议 §15.2 强制 3 次编译尝试）")
    parser.add_argument("--lean-env", default="",
                        help="Lean/Mathlib 环境目录（默认自动探测 %s）" % LEAN_ENV_DEFAULT)
    parser.add_argument("--key-file", default=str(DEFAULT_ENV_FILE),
                        help="API Key 文件（默认 project/.env）")
    parser.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS,
                        help="本次进程最多真实 API 调用次数（默认 %d，防刷请求）" % DEFAULT_MAX_CALLS)
    parser.add_argument("--dry-run", action="store_true",
                        help="只拼装并打印提示词，不调用 API")
    parser.add_argument("--print-prompt", action="store_true",
                        help="打印渲染后的完整提示词（--dry-run 时默认打印）")
    parser.add_argument("--list-modes", action="store_true", help="列出功能及其提示词文件状态")
    parser.add_argument("--list-tasks", action="store_true", help="列出 tasks.json 中的任务")
    return parser.parse_args(argv)


def list_modes():
    print("功能列表（协议 §15.1；提示词文件位于 %s/）：" % PROMPTS_DIR)
    print("%-16s %-18s %-14s %-8s %s"
          % ("mode", "标签", "要求 Lean", "文件行数", "状态"))
    for mode in sorted(MODE_LABELS):
        path = mode_prompt_path(mode)
        if path.is_file():
            lines = len(path.read_text(encoding="utf-8").splitlines())
            print("%-16s %-18s %-14s %-8d %s"
                  % (mode, MODE_LABELS[mode],
                     "是（3 次内）" if MODE_REQUIRE_LEAN[mode] else "否",
                     lines, "存在：%s" % path.name))
        else:
            print("%-16s %-18s %-14s %-8s %s"
                  % (mode, MODE_LABELS[mode],
                     "是（3 次内）" if MODE_REQUIRE_LEAN[mode] else "否",
                     "-", "缺失：%s" % path))
    system_lines = len(SYSTEM_PROMPT_FILE.read_text(encoding="utf-8").splitlines()) \
        if SYSTEM_PROMPT_FILE.is_file() else 0
    print("")
    print("系统提示词：%s（%d 行）%s"
          % (SYSTEM_PROMPT_FILE, system_lines,
             "" if SYSTEM_PROMPT_FILE.is_file() else "（缺失）"))
    print("占位符：{{mode_label}}、{{mode_id}}、{{today}}（无 coach_level/coach_policy）")


def list_tasks():
    tasks = load_tasks()
    print("任务列表（%s，共 %d 个）：" % (TASKS_PATH, len(tasks)))
    for task in tasks:
        print("- id=%s  功能=%s  要求 Lean 校验=%s"
              % (task.get("id"), task.get("mode"), task.get("check_lean", False)))
        print("    title：%s" % task.get("title", ""))
        print("    text ：%s" % task.get("text", "")[:120].replace("\n", " "))
        if task.get("context"):
            print("    context：%d 字符" % len(task.get("context", "")))


def select_jobs(args):
    """把命令行参数解析成待运行任务列表（每项含 id/title/mode/text/context/check_lean）。"""
    tasks = load_tasks() if (args.all or args.task) else []
    if args.all:
        if args.mode or args.task or args.text:
            eprint("[lab] --all 不能与 --mode/--task/--text 同时使用")
            raise SystemExit(2)
        return [{
            "id": task.get("id"),
            "title": task.get("title", ""),
            "mode": task.get("mode"),
            "text": task.get("text", ""),
            "context": task.get("context", ""),
            "task_check_lean": bool(task.get("check_lean", False)),
        } for task in tasks], tasks

    if args.task:
        task = find_task(tasks, args.task)
        if task is None:
            eprint("[lab] 找不到任务 id：%s（可用 --list-tasks 查看）" % args.task)
            raise SystemExit(2)
        if args.mode and args.mode != task.get("mode"):
            eprint("[lab] 任务 %s 的功能是 %s，与 --mode %s 冲突"
                   % (args.task, task.get("mode"), args.mode))
            raise SystemExit(2)
        if args.text:
            eprint("[lab] --task 已提供任务文本，不能同时给 --text")
            raise SystemExit(2)
        return [{
            "id": task.get("id"),
            "title": task.get("title", ""),
            "mode": task.get("mode"),
            "text": task.get("text", ""),
            "context": args.context or task.get("context", ""),
            "task_check_lean": bool(task.get("check_lean", False)),
        }], tasks

    if args.mode:
        text = args.text
        if not text:
            eprint("[lab] 使用 --mode 时需要 --text（自定义请求）或 --task（预设任务）")
            raise SystemExit(2)
        context = args.context
        if args.context_file:
            file_text = read_text(args.context_file)
            if file_text is None:
                eprint("[lab] 读不到 --context-file：%s" % args.context_file)
                raise SystemExit(2)
            context = file_text
        return [{
            "id": "adhoc-" + args.mode,
            "title": "自定义请求",
            "mode": args.mode,
            "text": text,
            "context": context,
            "task_check_lean": bool(args.check_lean),
        }], tasks

    eprint("[lab] 请指定运行方式：--all / --task <id> / --mode <id> --text ...")
    eprint("[lab] 可用 --list-modes、--list-tasks 查看内置内容")
    raise SystemExit(2)


def should_check_lean(args, job):
    """是否需要执行 Lean 校验。

    - fill_mechanical：协议 §15.2 强制校验（任务 check_lean=true 或 --check-lean）；
    - explain_error：协议 §15.3 不要求编译，只有显式 --check-lean 时才做（仅诊断用）。
    """
    if args.check_lean:
        if args.all:
            return bool(job.get("task_check_lean"))
        return True
    if job.get("mode") == "fill_mechanical" and job.get("task_check_lean"):
        return True
    return False


def run_fill_job(args, api_key, job, calls_used):
    """运行 fill_mechanical 任务：最多 3 次编译尝试（协议 §15.2）。

    返回 (answer, messages, lean_result, attempts, calls_used)。
    messages 保留最后一次请求前的对话（含修复轮），便于存档。
    """
    base_messages, _info = build_messages(
        job["mode"], job.get("text", ""), job.get("context", ""))
    messages = list(base_messages)
    check = should_check_lean(args, job)
    answer = None
    lean_result = None
    attempts = []

    for attempt in range(1, MAX_FILL_ATTEMPTS + 1):
        if calls_used >= args.max_calls:
            eprint("[lab] 已达到本次调用上限 %d，停止该任务的后续尝试。" % args.max_calls)
            break
        print("  第 %d/%d 次编译尝试：正在调用 DeepSeek 流式生成（thinking=%s）…"
              % (attempt, MAX_FILL_ATTEMPTS, args.thinking))
        started = time.time()
        text, usage, error, stream_meta = call_api(
            api_key, args.base_url, args.model, messages,
            args.max_tokens, args.temperature, args.timeout, thinking=args.thinking)
        calls_used += 1
        elapsed_ms = int((time.time() - started) * 1000)
        attempt_record = {
            "attempt": attempt,
            "elapsed_ms": elapsed_ms,
            "finish_reason": (stream_meta or {}).get("finish_reason"),
            "usage": usage,
            "answer_chars": len(text or ""),
            "error": error,
        }
        if error or text is None:
            eprint("[lab] 调用失败（任务 %s，第 %d 次）：%s" % (job.get("id"), attempt, error))
            attempt_record["lean_ok"] = None
            attempts.append(attempt_record)
            return text, messages, None, attempts, calls_used

        answer = text
        if not check:
            print("  （未加 --check-lean 且任务未要求校验：跳过 Lean 编译）")
            attempts.append(attempt_record)
            return answer, messages, None, attempts, calls_used

        blocks = extract_lean_blocks(answer)
        chosen = pick_full_file_block(blocks)
        if not chosen.strip():
            lean_result = {"checked": False, "ok": None,
                           "error": "回答里没有 lean 代码块，无法编译"}
            attempt_record["lean_ok"] = None
            attempt_record["missing_block"] = True
            attempts.append(attempt_record)
            print("  [attempt %d/%d] 回答里没有 lean 代码块，无法编译"
                  % (attempt, MAX_FILL_ATTEMPTS))
            if attempt >= MAX_FILL_ATTEMPTS:
                break
            messages = messages + [
                {"role": "assistant", "content": answer},
                {"role": "user", "content": repair_message(None, missing_block=True)},
            ]
            continue

        print("  正在用 Lean 编译回答里的完整文件块（%s）…" % (args.lean_env or "自动探测"))
        lean_result = check_with_lean(chosen, args.lean_env)
        attempt_record["lean_checked"] = lean_result.get("checked")
        attempt_record["lean_ok"] = lean_result.get("ok")
        attempt_record["lean_errors"] = len(lean_result.get("errors") or [])
        attempt_record["lean_warnings"] = len(lean_result.get("warnings") or [])
        attempts.append(attempt_record)
        if not lean_result.get("checked"):
            print("  [attempt %d/%d] Lean 校验未执行：%s"
                  % (attempt, MAX_FILL_ATTEMPTS, lean_result.get("error")))
            break
        if lean_result.get("ok"):
            print("  [attempt %d/%d] Lean 编译通过（0 error，warning %d 条）"
                  % (attempt, MAX_FILL_ATTEMPTS, len(lean_result.get("warnings") or [])))
            break
        print("  [attempt %d/%d] Lean 编译失败（%d error），准备带报错重试"
              % (attempt, MAX_FILL_ATTEMPTS, len(lean_result.get("errors") or [])))
        if attempt >= MAX_FILL_ATTEMPTS:
            break
        # 模拟后端修复轮：把真实报错作为新 user 消息追加，再生成
        messages = messages + [
            {"role": "assistant", "content": answer},
            {"role": "user", "content": repair_message(lean_result)},
        ]

    return answer, messages, lean_result, attempts, calls_used


def run_single_job(args, api_key, job, calls_used):
    """运行 explain_error（或未要求校验的 fill）任务：单轮调用。"""
    messages, _info = build_messages(
        job["mode"], job.get("text", ""), job.get("context", ""))
    print("  正在调用 DeepSeek 流式生成（thinking=%s）…" % args.thinking)
    started = time.time()
    answer, usage, error, stream_meta = call_api(
        api_key, args.base_url, args.model, messages,
        args.max_tokens, args.temperature, args.timeout, thinking=args.thinking)
    calls_used += 1
    elapsed_ms = int((time.time() - started) * 1000)
    attempts = [{
        "attempt": 1,
        "elapsed_ms": elapsed_ms,
        "finish_reason": (stream_meta or {}).get("finish_reason"),
        "usage": usage,
        "answer_chars": len(answer or ""),
        "error": error,
    }]
    if error or answer is None:
        eprint("[lab] 调用失败（任务 %s）：%s" % (job.get("id"), error))
        return None, messages, None, attempts, calls_used

    lean_result = None
    if should_check_lean(args, job):
        blocks = extract_lean_blocks(answer)
        if blocks:
            print("  （--check-lean：仅诊断用途；explain_error 不要求通过编译）")
            lean_result = check_with_lean(blocks[-1], args.lean_env)
        else:
            lean_result = {"checked": False, "ok": None,
                           "error": "回答里没有 lean 代码块，无法校验"}
    return answer, messages, lean_result, attempts, calls_used


def evaluate_job(job, analysis, lean_result, attempts):
    """根据分析结果、Lean 校验结果给任务结论（verdict + 说明）。"""
    notes = []
    ok = bool(analysis.get("ok"))
    if not ok:
        notes.append("提示词约束检查未通过")
    expect_code = MODE_EXPECT_CODE.get(job.get("mode"), True)
    if expect_code and not (analysis.get("lean_blocks") or 0):
        ok = False
        notes.append("该功能期望给出 Lean 代码块，但回答里没有")
    finish_reason = (attempts[-1] or {}).get("finish_reason") if attempts else None
    if finish_reason == "length":
        ok = False
        notes.append("回答被 max_tokens 截断（finish_reason=length）")

    if job.get("mode") == "fill_mechanical":
        # 协议 §15.2：fill 必须通过 Lean 校验
        if lean_result is None:
            if job.get("task_check_lean"):
                ok = False
                notes.append("fill_mechanical 必须完成 Lean 校验，但本次没有执行")
        elif not lean_result.get("checked"):
            ok = False
            notes.append("Lean 校验未执行：%s" % lean_result.get("error"))
        elif not lean_result.get("ok"):
            ok = False
            notes.append("3 次编译尝试内未通过：该洞按协议不属于机械步骤，"
                         "应回退为原始 sorry（lab 只报告不回退）")
    else:
        # 协议 §15.3：explain 不要求编译通过，只记录诊断结果
        if lean_result is not None and lean_result.get("checked") and not lean_result.get("ok"):
            notes.append("（参考）explain_error 不要求编译通过；诊断性编译有 error，不计入结论")
    return ok, notes


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])

    if args.list_modes:
        list_modes()
        return 0
    if args.list_tasks:
        list_tasks()
        return 0

    jobs, _tasks = select_jobs(args)
    out_dir = Path(args.out_dir).expanduser()

    # --dry-run：只拼提示词，不调用 API
    if args.dry_run:
        print("[lab] dry-run：只拼装提示词，不调用 API。输出目录：%s" % out_dir)
        for index, job in enumerate(jobs, 1):
            messages, info = build_messages(
                job["mode"], job.get("text", ""), job.get("context", ""))
            print_run_header(index, len(jobs), job)
            print("  系统提示词：%s（%d 字符）"
                  % (info["system_prompt"],
                     len(read_text(info["system_prompt"]) or "")))
            print("  功能提示词：%s（%d 字符）"
                  % (info["mode_prompt"], len(read_text(info["mode_prompt"]) or "")))
            for message in messages:
                print("  --- message[%s] %d 字符 ---"
                      % (message["role"], len(message["content"])))
                if args.print_prompt or args.dry_run:
                    print(message["content"])
        return 0

    api_key = load_api_key(args.key_file)
    if not api_key:
        eprint("[lab] 没有找到 API Key：请检查 %s 里的 Deepseek_api，或设置环境变量 DEEPSEEK_API_KEY"
               % args.key_file)
        return 2
    print("[lab] 模型：%s  Base：%s  Key：%s  思考模式：%s  输出目录：%s"
          % (args.model, args.base_url, mask_key(api_key), args.thinking, out_dir))
    print("[lab] 本次最多真实调用 %d 次（每次 max_tokens=%d）；fill_mechanical 最多 %d 次编译尝试"
          % (args.max_calls, args.max_tokens, MAX_FILL_ATTEMPTS))
    out_dir.mkdir(parents=True, exist_ok=True)

    records = []
    calls_used = 0
    overall_ok = True

    for index, job in enumerate(jobs, 1):
        print_run_header(index, len(jobs), job)
        if calls_used >= args.max_calls:
            eprint("[lab] 已达到本次调用上限 %d，停止后续任务。"
                   "如需继续可另起进程（注意总预算）" % args.max_calls)
            overall_ok = False
            break

        started = time.time()
        if job["mode"] == "fill_mechanical" and should_check_lean(args, job):
            answer, messages, lean_result, attempts, calls_used = run_fill_job(
                args, api_key, job, calls_used)
        elif job["mode"] == "fill_mechanical":
            answer, messages, lean_result, attempts, calls_used = run_single_job(
                args, api_key, job, calls_used)
        else:
            answer, messages, lean_result, attempts, calls_used = run_single_job(
                args, api_key, job, calls_used)

        job_elapsed_ms = int((time.time() - started) * 1000)
        if answer is None:
            overall_ok = False
            records.append({
                "task": job.get("id"), "mode": job.get("mode"),
                "verdict": False, "lean": lean_result, "calls": len(attempts),
            })
            continue

        if job["mode"] == "fill_mechanical":
            analysis = analyze_fill(answer, job.get("context", ""))
        else:
            analysis = analyze_explain(answer)

        verdict, notes = evaluate_job(job, analysis, lean_result, attempts)

        last_attempt = attempts[-1] if attempts else {}
        meta = {
            "lab_version": LAB_VERSION,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "task": job.get("id"),
            "title": job.get("title"),
            "mode": job.get("mode"),
            "model": args.model,
            "base_url": args.base_url,
            "temperature": args.temperature,
            "max_tokens": args.max_tokens,
            "thinking": args.thinking,
            "finish_reason": last_attempt.get("finish_reason"),
            "reasoning_chars": 0,
            "elapsed_ms": job_elapsed_ms,
            "usage": last_attempt.get("usage"),
            "attempts": attempts,
            "verdict": verdict,
            "verdict_notes": notes,
            "calls_used": calls_used,
            "answer_chars": len(answer),
        }
        save_run(out_dir, job, answer, messages, analysis, lean_result, meta)
        print_run_summary(analysis, lean_result, meta)
        overall_ok = overall_ok and verdict
        records.append({
            "task": job.get("id"),
            "mode": job.get("mode"),
            "verdict": verdict,
            "lean": lean_result,
            "calls": len(attempts),
        })

    print_summary_table(records, calls_used)
    print("")
    print("[lab] 本次真实 API 调用 %d 次；结果目录：%s" % (calls_used, out_dir))
    passed = sum(1 for record in records if record.get("verdict"))
    print("[lab] 通过 %d/%d 个任务；总体：%s"
          % (passed, len(records), "PASS" if overall_ok else "FAIL"))
    return 0 if overall_ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        eprint("\n[lab] 已中断")
        sys.exit(130)
