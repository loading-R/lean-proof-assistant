#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单次 chat 会话编排（agent，v0.8：Mathlib 查证工具循环 + 第三模式 + 多平台）。

对应 PROTOCOL.md §15 / §16 / §17.3 / §18 的功能流程（v0.5 功能行为不变，
v0.6 新增选区优先上下文与 Codex 订阅平台）：
0. `options.provider`（缺省 deepseek）决定用哪个 LLM 平台；api_key / base_url
   按该平台解析（config.resolve_api_key / resolve_base_url），客户端按平台协议
   选择 OpenAI 兼容或 Anthropic Messages（llm_client）；
0.1 `options.prompt_append = {general, fill_mechanical, explain_error}`：加载内置
   提示词后把 general 追加到系统提示词末尾、对应模式追加文本追加到该模式提示词
   末尾（prompts.load_prompts 处理；不覆盖内置规则）；
0.2 v0.6（协议 §18.1）：上下文自动携带且选区优先——`context.selection_only=true`
    时 `build_user_message` 只渲染选区段落（带文件名/1 基行号/“未选中内容未发送”
    说明），不渲染 `file_content`；`full_file_content` 仅用于本地 Lean 校验/回填，
    绝不进入 prompt；`prepare_check_code` 与 fill 的 `original_content` 优先
    `full_file_content`，否则 `file_content`；旧 `useContext` 字段忽略；
0.3 v0.6（协议 §18.2）：`provider="codex"` 不需要 API Key / Base URL，走本机
    Codex CLI 的 ChatGPT 订阅登录（`codex_client`，经 llm_client 统一转发）；
    `options.codex_path` 为 CLI 路径；`models` 由服务端返回 fallback `default`；
0.4 v0.8（协议 §20）：三个模式都接入 `mathlib-query` 查证块工具循环——模型在某轮输出
     ```mathlib-query 围栏块（names → 本地 `#check`；queries → Loogle）时，流式过滤该块、
     调 `mathlib_lookup.lookup` 查证，并把结果回填为后续 user 消息继续生成；每次生成最多
     2 轮查证（最多 3 次模型调用）。fill 编译失败含未知定理名时自动查证并把
     【定理名查证结果】附到修复 prompt（仍 3 次编译尝试上限）。新增 `mathlib_lookup` 模式
     （不跑 Lean 校验，done.lean.checked=false）。
1. 解析配置、按请求热加载提示词（每种功能一个顶层提示词文件）；
2. 组装 messages：system（系统提示词）→ system（功能提示词）→ history → user（上下文块）；
   上下文块里的【当前文件】带**带行号的整份文件内容**（有长度上限），
   没有选区时模型也能看见文件；
3. 流式生成并逐块转发 delta；
4. 按模式决定后续行为（后端强制，不受旧客户端选项影响）：
   - `fill_mechanical`（补充机械步骤）：固定 **3 次编译尝试**（首轮生成 + 至多 2 轮
     按真实 Lean 报错修复）；通过后逐洞做机械性判定（单个洞新增 > 10 行 → 回退该声明为
     原始 sorry 版本），回退后重新校验；3 次仍不通过则整体回退为原始文件并说明，
     不得把未通过编译的代码作为最终结果。最终输出尽量给**完整修改后的文件**。
   - `explain_error`（解释 Lean 报错）：**不要求编译、不自动跑 Lean 校验**
     （即使客户端传了 auto_lean_check=true），只生成解释回答，不改写用户代码；
     done.lean.checked=false。
5. 发送 done（带 lean / usage / elapsed_ms / cancelled；done.policy 为兼容字段恒为空对象）。

所有异常都转成协议规定的 error 事件；单个请求失败绝不影响进程。
只依赖标准库与项目内模块，兼容 Python 3.9+。
"""

import json
import os
import re
import sys
import time

import config
import i18n
import lean_runner
import lean_utils
import llm_client
import mathlib_lookup
import mechanical
import modes
import prompts
import providers

# chat options 默认值（协议 §4.3 / §16.2 / §17.3；v0.3 删除 coach_level /
# auto_lean_check / max_lean_rounds —— 行为由功能固定，旧客户端传了也忽略）
DEFAULT_OPTIONS = {
    "provider": providers.DEFAULT_PROVIDER,
    "model": "",
    "api_key": "",
    "base_url": "",
    # v0.6（协议 §18.2）：Codex CLI 路径（空 = 自动探测；见 codex_client）
    "codex_path": "",
    "temperature": 0.3,
    "lean_env_path": "",
    "system_prompt_path": "",
    # v0.5（协议 §17.3）：三段提示词追加，缺省为空（模板见 prompts.normalize_prompt_append）
    "prompt_append": {},
    "max_history_turns": 8,
    "max_tokens": 16384,
    # v0.9（协议 §21.3）：界面/提示词/用户可见消息语言（zh-CN 默认；en = English）
    "language": i18n.DEFAULT_LANGUAGE,
    # 思考开关：默认关闭。deepseek-flash / deepseek-v4-pro 会先流式输出
    # reasoning_content 且 reasoning token 占 max_tokens，长提示 + 小 max_tokens 时
    # 正文可能为空，因此默认 disabled；"auto" 表示交给模型自己决定。
    "thinking": "disabled",
}

# 多轮回答之间的分隔符（协议 §6：`\n\n---\n\n`）
ROUND_SEPARATOR = "\n\n---\n\n"

# 【当前目标状态（Lean LSP）】段落的长度限制（防止超长 infoview 内容撑爆提示词）
GOALS_MAX_ITEM_CHARS = 2000
GOALS_MAX_ITEMS = 8
GOALS_MAX_TOTAL_CHARS = 12000

# 【当前文件】段落的长度限制（v0.2.1：真正把整份文件交给模型，但有硬上限）
# 超过上限时：没有选区 → 保留开头 500 行 + 末尾 500 行；
# 有选区 → 优先保留选区前后各 100 行；中间省略的行数会写明。
FILE_MAX_LINES = 1500
FILE_MAX_CHARS = 60000
FILE_HEAD_LINES = 500
FILE_TAIL_LINES = 500
FILE_SELECTION_CONTEXT_LINES = 100
FILE_LINE_NUMBER_MIN_WIDTH = 4

# Lean 校验的默认超时（协议 §8）
LEAN_TIMEOUT_S = 180

# v0.3 fill_mechanical 的固定行为（协议 §15.2）：首轮生成 + 至多 2 轮按真实
# Lean 报错修复 = 3 次编译尝试；单洞新增证明超过 10 行即非机械。
# 这两个值不受客户端选项影响（旧客户端的 auto_lean_check / max_lean_rounds 忽略）。
MAX_FILL_ATTEMPTS = 3
MAX_MECHANICAL_HOLE_LINES = 10

# 输出截断 / 修复轮输出预算（v0.2.1 真实 API 回归修复）：
# 首轮 max_tokens 较小时（如 4000），长文件回答会被 max_tokens 截断
# （finish_reason=length，常见症状是文档注释 `/-- …` 未闭合）；
# 修复轮把输出预算提升到 max(16384, 当前*2)、上限 32768，避免“越修越截断”。
REPAIR_MIN_MAX_TOKENS = 16384
REPAIR_MAX_TOKENS_CEILING = 32768
# 修复 prompt 判定“大文件”的阈值（超过时要求先给完整代码块、解释放最后/省略）
LARGE_CODE_CHARS = 4000
LARGE_CODE_LINES = 80


def log(message):
    """stderr 人读日志（协议要求日志走 stderr，前缀 [python]）。"""
    sys.stderr.write("[python] " + str(message) + "\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# 参数规范化
# ---------------------------------------------------------------------------


def _to_int(value, default, minimum=None, maximum=None):
    """宽松整数转换 + 范围裁剪。"""
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    if minimum is not None and number < minimum:
        number = minimum
    if maximum is not None and number > maximum:
        number = maximum
    return number


def _to_float(value, default, minimum=None, maximum=None):
    """宽松浮点转换 + 范围裁剪。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if minimum is not None and number < minimum:
        number = minimum
    if maximum is not None and number > maximum:
        number = maximum
    return number


def _prompt_append_option(raw):
    """取 options 里的提示词追加配置（协议 §17.3）。

    规范键为 `prompt_append`（snake_case）；兼容 VS Code 设置里的 camelCase
    `promptAppend` 作为别名。返回原始 dict（规范化/截断交给 prompts）。
    """
    value = raw.get("prompt_append")
    if isinstance(value, dict):
        return value
    alias = raw.get("promptAppend")
    if isinstance(alias, dict):
        return alias
    return {}


def normalize_options(raw_options):
    """把请求里的 options 规范化为内部配置字典（缺省值见协议 §4.3）。

    v0.3：不再有 `coach_level` / `auto_lean_check` / `max_lean_rounds` 配置项。
    旧客户端传这些字段时**忽略**（不报错），行为按模式固定：
    fill_mechanical 必须 3 次编译尝试；explain_error 不自动校验。

    v0.5（协议 §17.3）：`prompt_append` 规范化为固定三段字符串（缺省/非字符串/
    空串忽略，未知键忽略，单段超长截断并 stderr 警告）。

    v0.9（协议 §21.3）：`language` 规范化为 zh-CN / en（缺省 zh-CN；别名见 i18n）。
    """
    raw = raw_options if isinstance(raw_options, dict) else {}
    return {
        "provider": providers.normalize_provider(raw.get("provider")),
        "model": str(raw.get("model") or "").strip(),
        "api_key": str(raw.get("api_key") or "").strip(),
        "base_url": str(raw.get("base_url") or "").strip(),
        # v0.6：Codex CLI 路径；兼容 camelCase 别名 codexPath
        "codex_path": str(raw.get("codex_path") or raw.get("codexPath") or "").strip(),
        "temperature": _to_float(
            raw.get("temperature", DEFAULT_OPTIONS["temperature"]), 0.3, 0.0, 2.0
        ),
        "lean_env_path": str(raw.get("lean_env_path") or "").strip(),
        "system_prompt_path": str(raw.get("system_prompt_path") or "").strip(),
        "prompt_append": prompts.normalize_prompt_append(_prompt_append_option(raw)),
        "max_history_turns": _to_int(
            raw.get("max_history_turns", DEFAULT_OPTIONS["max_history_turns"]), 8, 0, 100
        ),
        "max_tokens": _to_int(
            raw.get("max_tokens", DEFAULT_OPTIONS["max_tokens"]), 16384, 16, 65536
        ),
        "thinking": llm_client.normalize_thinking(
            raw.get("thinking", DEFAULT_OPTIONS["thinking"])
        ),
        # v0.9（协议 §21.3）：language 缺省 zh-CN；en / en-US / english → en；
        # 其他值（含未知 / None）→ zh-CN。
        "language": i18n.normalize_language(
            raw.get("language", DEFAULT_OPTIONS["language"])
        ),
    }


# ---------------------------------------------------------------------------
# messages 组装
# ---------------------------------------------------------------------------


def _strip_outer_code_fence(text):
    """去掉最外层 ```lean / ``` 围栏，返回纯文本（rendered 自带围栏时用）。"""
    text = str(text or "").replace("\r\n", "\n").strip()
    if not text.startswith("```"):
        return text
    lines = text.split("\n")
    if not lines or not lines[0].strip().startswith("```"):
        return text
    lines = lines[1:]
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip("\n")


def _truncate_text(text, limit, note=None, language="zh-CN"):
    """按字符数截断文本（limit<=0 表示不截断）。

    v0.9：`note` 缺省按 language 取中文/英文截断说明（默认中文与 v0.8 一致）。
    """
    text = str(text or "")
    if limit <= 0 or len(text) <= limit:
        return text
    if note is None:
        note = i18n.tr(language, "\n…（已截断）", "\n… (truncated)")
    return text[:limit] + note


def format_goals_context(goals, language="zh-CN"):
    """把 chat context 里的 goals 渲染成 user 消息里的【当前目标状态】段落。

    协议 §13.3：放在【Lean 诊断】之后、【用户请求】之前；内容优先用
    `rendered`（去掉外层 ```lean 围栏），否则用 `goals` 数组拼接；
    goals 缺失 / 为空 / 格式不对时返回空串（调用方直接忽略）；
    每个目标最多 2000 字，整体再做一次保险截断。
    v0.9：`language=en` 时块标题/截断说明为英文（【Current Goal State (Lean LSP)】）。
    """
    if not isinstance(goals, dict):
        return ""
    rendered = goals.get("rendered")
    items = goals.get("goals")
    text = ""
    if isinstance(rendered, str) and rendered.strip():
        text = _strip_outer_code_fence(rendered)
    if not text.strip() and isinstance(items, list):
        parts = []
        for item in items[:GOALS_MAX_ITEMS]:
            item_text = "" if item is None else str(item).strip()
            if not item_text:
                continue
            parts.append(_truncate_text(
                item_text, GOALS_MAX_ITEM_CHARS, language=language))
        text = "\n\n".join(parts)
    text = text.strip()
    if not text:
        return ""
    text = _truncate_text(text, GOALS_MAX_TOTAL_CHARS, language=language)
    heading = i18n.tr(
        language, "【当前目标状态（Lean LSP）】", "【Current Goal State (Lean LSP)】")
    return heading + "\n```lean\n" + text + "\n```"


# ---------------------------------------------------------------------------
# 【当前文件】带行号全文渲染（v0.2.1）
# ---------------------------------------------------------------------------


def _split_file_lines(content):
    """把文件内容切成行列表（去掉末尾换行带来的空行，保留文件内空行）。"""
    text = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _find_selection_line_range(lines, selection, cursor_line=0):
    """在上下文文件里定位选区所在的行范围（0 基，含两端；找不到返回 None）。

    优先级：选区整体原文匹配 → 选区第一行匹配 → 光标行兜底。
    定位结果只用于“优先保留选区附近内容”的截断策略，定位不准也不影响正确性。
    """
    if not lines:
        return None
    selection = str(selection or "")
    if not selection.strip():
        return None
    joined = "\n".join(lines)
    probe = selection.strip("\r\n")
    for candidate in (probe, selection):
        if not candidate:
            continue
        index = joined.find(candidate)
        if index < 0:
            continue
        start = joined[:index].count("\n")
        end = start + candidate.count("\n")
        if 0 <= start < len(lines):
            return (start, min(end, len(lines) - 1))

    # 退而求其次：用选区第一行非空行定位
    selection_lines = [line.strip() for line in probe.split("\n")]
    first_line = next((line for line in selection_lines if line), "")
    if first_line:
        for index, line in enumerate(lines):
            if line.strip() == first_line:
                end = min(index + max(1, len(selection_lines)) - 1, len(lines) - 1)
                return (index, end)

    # 最后兜底：光标行（扩展传 1 基；兼容 0 基的 0 值表示“无光标”）
    try:
        cursor = int(cursor_line or 0)
    except (TypeError, ValueError):
        cursor = 0
    if 0 < cursor <= len(lines):
        return (cursor - 1, cursor - 1)
    return None


def _head_tail_segments(total):
    """文件超长且无法用选区定位时的行区间：开头 500 行 + 末尾 500 行。"""
    if total <= FILE_HEAD_LINES + FILE_TAIL_LINES:
        return [(0, total)]
    return [(0, FILE_HEAD_LINES), (total - FILE_TAIL_LINES, total)]


def _number_width(total):
    """行号列宽（至少 4，保证 `   1| ` 这样的观感，且大文件能对齐）。"""
    return max(FILE_LINE_NUMBER_MIN_WIDTH, len(str(max(1, total))))


def _range_note(prefix, start, end, width, language="zh-CN"):
    """生成“省略若干行”的说明行（start/end 为 1 基，含两端）。"""
    if start > end:
        return ""
    count = end - start + 1
    if i18n.is_english(language):
        if start == end:
            where = "line {}".format(start)
        else:
            where = "lines {}–{}".format(start, end)
        note = "… ({prefix}: omitted {count} line(s) at {where}) …".format(
            prefix=prefix, count=count, where=where
        )
    else:
        if start == end:
            where = "第 {} 行".format(start)
        else:
            where = "第 {}–{} 行".format(start, end)
        note = "……（{prefix}省略 {count} 行：{where}）……".format(
            prefix=prefix, count=count, where=where
        )
    return " " * width + "| " + note


def _render_numbered_body(lines, segments, language="zh-CN"):
    """按行区间把文件渲染成带行号的文本（被省略处插入说明行）。"""
    width = _number_width(len(lines))
    en = i18n.is_english(language)
    output = []
    previous_end = 0
    for start, end in segments:
        start = max(0, int(start))
        end = min(len(lines), int(end))
        if end <= start:
            continue
        if start > previous_end:
            if en:
                prefix = "beginning" if previous_end == 0 else "middle"
            else:
                prefix = "前面" if previous_end == 0 else "中间"
            output.append(_range_note(
                prefix, previous_end + 1, start, width, language=language))
        for index in range(start, end):
            output.append(
                "{number:>{width}}| {line}".format(
                    number=index + 1, width=width, line=lines[index]
                )
            )
        previous_end = end
    if previous_end < len(lines):
        if en:
            prefix = "end" if segments else "middle"
        else:
            prefix = "后面" if segments else "中间"
        output.append(_range_note(
            prefix, previous_end + 1, len(lines), width, language=language))
    return "\n".join(output)


def _included_chars(lines, segments):
    """统计当前保留内容的原始字符数（不含行号前缀，用于 60000 字符上限）。"""
    total = 0
    for start, end in segments:
        start = max(0, int(start))
        end = min(len(lines), int(end))
        for index in range(start, end):
            total += len(lines[index]) + 1
    return total


def _shrink_segments(lines, segments):
    """字符超限时收缩一行；无法再收缩返回 None。

    单段（整文件/选区窗口）从两端交替收缩，尽量保住中间内容；
    多段（开头+末尾）从较长那段的内侧收缩，保住文件首尾。
    """
    current = [[int(start), int(end)] for start, end in segments if int(end) > int(start)]
    if not current:
        return None
    if len(current) == 1:
        start, end = current[0]
        if end - start <= 1:
            return None
        if (start + end) % 2 == 0:
            current[0][0] = start + 1
        else:
            current[0][1] = end - 1
        return [(item[0], item[1]) for item in current]
    first_segment = current[0]
    last_segment = current[-1]
    if (first_segment[1] - first_segment[0]) >= (last_segment[1] - last_segment[0]):
        first_segment[1] -= 1
    else:
        last_segment[0] += 1
    return [(item[0], item[1]) for item in current if item[1] > item[0]]


def format_file_context(file_name, file_content, selection="", cursor_line=0,
                        language="zh-CN"):
    """渲染【当前文件】段落：带行号全文 + 长度上限 + 截断说明。

    v0.9：`language=en` 时标题与说明为英文（【Current File】）。

    - 内容在上限内（默认 1500 行 / 60000 字符）：给全文；
    - 超限且有选区：保留选区前后各 100 行；
    - 超限且无选区（或选区定位失败）：保留开头 500 行 + 末尾 500 行；
    - 行号从 1 开始，`N| ` 前缀只用于定位，正文语义不变。
    """
    name = str(file_name or "").strip()
    lines = _split_file_lines(file_content)
    if not name or not lines:
        return ""
    total = len(lines)
    selection_range = _find_selection_line_range(lines, selection, cursor_line)
    raw_chars = sum(len(line) + 1 for line in lines)

    if total <= FILE_MAX_LINES and raw_chars <= FILE_MAX_CHARS:
        segments = [(0, total)]
    elif selection_range is not None:
        start = max(0, selection_range[0] - FILE_SELECTION_CONTEXT_LINES)
        end = min(total, selection_range[1] + 1 + FILE_SELECTION_CONTEXT_LINES)
        if 0 < end - start <= FILE_MAX_LINES:
            segments = [(start, end)]
        else:
            segments = _head_tail_segments(total)
    else:
        segments = _head_tail_segments(total)

    while _included_chars(lines, segments) > FILE_MAX_CHARS:
        shrunk = _shrink_segments(lines, segments)
        if shrunk is None:
            break
        segments = shrunk

    body = _render_numbered_body(lines, segments, language=language)
    if _included_chars(lines, segments) > FILE_MAX_CHARS:
        # 行级收缩到极限仍超长（典型：某一行本身就有几万字符）：退化为字符截断
        note = i18n.tr(
            language,
            "\n……（内容过长已截断）",
            "\n… (content too long; truncated)",
        )
        body = _truncate_text(body, FILE_MAX_CHARS + 2000, note=note)
    if i18n.is_english(language):
        header = (
            "【Current File】{name} ({total} lines; the line-number prefix `12| ` "
            "is only for locating; do not include line numbers when outputting code)"
        ).format(name=name, total=total)
    else:
        header = (
            "【当前文件】{name}（共 {total} 行；行号前缀 `12| ` 仅用于定位，"
            "输出代码时不要带行号）".format(name=name, total=total)
        )
    return header + "\n```lean\n" + body + "\n```"


# ---------------------------------------------------------------------------
# 上下文：选区优先（v0.6，协议 §18.1）
# ---------------------------------------------------------------------------

SELECTION_ONLY_NOTE = "用户只选中了这部分，未选中内容未发送"
SELECTION_ONLY_NOTE_EN = "the user selected only this part; unselected content was not sent"


def _coerce_line_number(value):
    """把行号（1 基）宽松转成正整数；非法 / <=0 返回 0。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _coerce_bool(value):
    """把 JSON 布尔 / 字符串布尔宽松转成 bool（"false"/"0" 不会被当成 True）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _selection_line_range(context, selection):
    """确定选区在文件中的 1 基起止行（供选区段落标题使用）。

    优先级：`context.selection_start_line` / `selection_end_line` → 在 `file_content`
    或 `full_file_content` 中定位选区 → `cursor_line` 兜底。
    这里只把**行号**用于展示，`full_file_content` 的内容本身绝不进入 prompt。
    """
    start = _coerce_line_number(context.get("selection_start_line"))
    end = _coerce_line_number(context.get("selection_end_line"))
    if start:
        if not end:
            lines = str(selection or "").rstrip("\n").split("\n") if selection else []
            end = start + max(0, len(lines) - 1)
        if end < start:
            start, end = end, start
        return start, end
    for key in ("file_content", "full_file_content"):
        content = context.get(key)
        if isinstance(content, str) and content.strip():
            lines = _split_file_lines(content)
            found = _find_selection_line_range(
                lines, selection, context.get("cursor_line", 0)
            )
            if found is not None:
                return found[0] + 1, found[1] + 1
    cursor = _coerce_line_number(context.get("cursor_line"))
    if cursor:
        return cursor, cursor
    return 0, 0


def format_selection_context(file_name, selection, start_line=0, end_line=0,
                             language="zh-CN"):
    """渲染 v0.6 选区模式的【选中的代码】段落（协议 §18.1 格式）。

    v0.9：`language=en` 时标题与说明为英文（【Selected Code】）。

    示例：
    ```
    【选中的代码】（文件 X.lean，第 12–18 行；用户只选中了这部分，未选中内容未发送）
    ```lean
    ...
    ```
    ```
    没有文件名 / 行号时省略对应片段；没有选区返回空串。
    """
    code = str(selection or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if not code.strip():
        return ""
    name = str(file_name or "").strip()
    start = _coerce_line_number(start_line)
    end = _coerce_line_number(end_line)
    if start and not end:
        end = start
    if start and end and end < start:
        start, end = end, start
    en = i18n.is_english(language)
    where = []
    if name:
        where.append(("file {name}" if en else "文件 {name}").format(name=name))
    range_text = ""
    if start and end:
        if start == end:
            range_text = ("line {start}" if en else "第 {start} 行").format(start=start)
        else:
            range_text = (
                "lines {start}–{end}" if en else "第 {start}–{end} 行"
            ).format(start=start, end=end)
    elif start:
        range_text = (
            "from line {start}" if en else "第 {start} 行起"
        ).format(start=start)
    if range_text:
        where.append(range_text)
    if en:
        head = ", ".join(where)
        note = SELECTION_ONLY_NOTE_EN
        detail = "; ".join([head, note]) if head else note
        return "【Selected Code】({detail})\n```lean\n{code}\n```".format(
            detail=detail, code=code
        )
    head = "，".join(where)
    detail = "；".join([head, SELECTION_ONLY_NOTE]) if head else SELECTION_ONLY_NOTE
    return "【选中的代码】（{detail}）\n```lean\n{code}\n```".format(
        detail=detail, code=code
    )


def _context_original_content(context):
    """取本地 Lean 校验 / 拼装 / 回填用的整份文件内容（v0.6，协议 §18.1）。

    优先 `full_file_content`（选区模式下扩展附带整份文件），否则 `file_content`。
    只在本地使用，**绝不进入发给模型的 prompt**（build_user_message 永不读它）。
    """
    context = context if isinstance(context, dict) else {}
    full = context.get("full_file_content")
    if isinstance(full, str) and full.strip():
        return full
    file_content = context.get("file_content")
    return file_content if isinstance(file_content, str) else ""


def build_user_message(user_text, context, language="zh-CN"):
    """按协议 §6 / §18.1 组装 user 上下文块；没有上下文的段落省略。

    v0.9（协议 §21.3）：`language=en` 时五个上下文块标题与说明为英文：
    【Current File】/【Selected Code】/【Lean Diagnostics】/
    【Current Goal State (Lean LSP)】/【User Request】；默认中文与 v0.8 一致。

    v0.2.1 起【当前文件】段落会带上**带行号的整份文件内容**（有长度上限），
    这样模型即使没有选区也能看到文件、回答“补全第 61–79 行”这类请求；
    格式：
    ```
    【当前文件】Foo.lean（共 42 行；行号前缀 `12| ` 仅用于定位，输出代码时不要带行号）
    ```lean
       1| import Mathlib
       2|
      42| theorem ...
    ```
    【选中的代码】
    ```lean
    ...
    ```
    【Lean 诊断】
    - 3:2 error: ...
    【当前目标状态（Lean LSP）】
    ```lean
    a b : ℕ
    h : a = b
    ⊢ b = a
    ```
    【用户请求】
    <text>
    ```
    当没有任何上下文时，直接返回用户原文（避免无意义的标题）。
    段落顺序：当前文件 → 选区 → Lean 诊断 → 当前目标状态 → 用户请求。

    v0.6（协议 §18.1）：
    - `context.selection_only == True` 且选区非空：**只渲染选区段落**（文件/1 基行号/
      “用户只选中了这部分，未选中内容未发送”说明），不渲染【当前文件】，
      也绝不渲染 `file_content` / `full_file_content`；
    - 否则保持 v0.5 行为（带行号全文 + 选区段落）；
    - `full_file_content` 在任何模式下都不进入 prompt（仅本地校验/回填用）；
    - Lean 诊断与目标状态属于独立上下文，仍按原顺序保留（解释报错需要）。
    - 旧 `useContext` / `use_context` 字段一律忽略（上下文总是自动携带）。
    """
    context = context if isinstance(context, dict) else {}
    en = i18n.is_english(language)
    sections = []

    file_name = str(context.get("file_name") or "").strip()
    if not file_name and context.get("file_path"):
        file_name = os.path.basename(str(context["file_path"]))
    selection = str(context.get("selection") or "")
    cursor_line = context.get("cursor_line", 0)
    selection_only = _coerce_bool(context.get("selection_only"))

    if selection_only:
        # v0.6 选区模式：只渲染选区（不读 file_content / full_file_content）
        if selection.strip():
            start_line, end_line = _selection_line_range(context, selection)
            selection_section = format_selection_context(
                file_name, selection, start_line, end_line, language=language
            )
            if selection_section:
                sections.append(selection_section)
    else:
        # v0.5 行为：当前文件（带行号全文）→ 选中的代码
        file_content = context.get("file_content") or ""
        if file_content and file_name:
            file_section = format_file_context(
                file_name, file_content, selection=selection, cursor_line=cursor_line,
                language=language,
            )
            if file_section:
                sections.append(file_section)
        if selection.strip():
            sections.append(
                i18n.tr(
                    language,
                    "【选中的代码】\n```lean\n{code}\n```",
                    "【Selected Code】\n```lean\n{code}\n```",
                ).format(code=selection.rstrip("\n"))
            )

    diagnostics = context.get("diagnostics")
    if isinstance(diagnostics, list) and diagnostics:
        lines = []
        for item in diagnostics[:30]:
            if not isinstance(item, dict):
                continue
            line_no = item.get("line", 0)
            column = item.get("column", 0)
            severity = item.get("severity") or "error"
            message = str(item.get("message") or "").replace("\n", " ").strip()
            lines.append("- {line}:{column} {severity}: {message}".format(
                line=line_no, column=column, severity=severity, message=message))
        if lines:
            sections.append(
                i18n.tr(language, "【Lean 诊断】", "【Lean Diagnostics】")
                + "\n" + "\n".join(lines)
            )

    # 协议 §13.3：当前目标状态（Lean LSP）放在【Lean 诊断】之后、【用户请求】之前；
    # goals 缺失/为空/格式不对时 format_goals_context 返回空串，自动忽略。
    goals_section = format_goals_context(context.get("goals"), language=language)
    if goals_section:
        sections.append(goals_section)

    if not sections:
        return str(user_text)
    sections.append(
        i18n.tr(language, "【用户请求】", "【User Request】") + "\n" + str(user_text)
    )
    return "\n".join(sections)


def build_messages(prompt_data, history, user_text, context, max_history_turns,
                   language="zh-CN"):
    """构造发送给 DeepSeek 的 messages 列表（协议 §6 第 2 步）。"""
    messages = [
        {"role": "system", "content": prompt_data["system"]},
        {"role": "system", "content": prompt_data["mode"]},
    ]
    if isinstance(history, list) and history:
        trimmed = []
        for item in history:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if role not in ("user", "assistant"):
                continue
            if not isinstance(content, str) or not content.strip():
                continue
            trimmed.append({"role": role, "content": content})
        limit = max(0, int(max_history_turns)) * 2
        if limit:
            trimmed = trimmed[-limit:]
        else:
            trimmed = []
        messages.extend(trimmed)
    messages.append({
        "role": "user",
        "content": build_user_message(user_text, context, language=language),
    })
    return messages


# ---------------------------------------------------------------------------
# Lean 校验对象选择 + 代码拼装（v0.2.1）
#
# 旧实现只取回答里最后一个 ```lean 代码块，补 `import Mathlib` 后单独校验。
# 助手对“补全/修改当前文件”类请求往往只回一个同名定理片段，单独校验必然
# unknown identifier，反馈给模型的报错也不反映“应用后”的真实结果。
# 现在：
# - 代码块有顶格 import 且与当前文件行相似度高 → 视为整文件，直接校验；
# - 代码块含与当前文件同名的顶层声明 → 把原文件中该声明替换成片段，拼成
#   完整文件再校验（check_target=spliced），并把报错行号映射回原文件；
# - 片段无匹配 / 无上下文文件 → 保持原策略只补 import（check_target=import-only）。
# ---------------------------------------------------------------------------

CHECK_TARGET_FULL_FILE = "full-file"
CHECK_TARGET_SPLICED = "spliced"
CHECK_TARGET_IMPORT_ONLY = "import-only"

# 回答代码块与上下文文件的行级相似度阈值（协议 v0.2.1：≥0.5 视为整文件）
FULL_FILE_SIMILARITY_THRESHOLD = 0.5


def _prepend_mathlib_import(code, line_map=None):
    """没有 import 行且使用 Mathlib 环境时，在最前面补 `import Mathlib`。

    返回 `(新代码, 新 line_map, 是否补了 import)`；line_map 会同步前移，
    保证报错行号仍能映射回原文件。
    """
    stripped = code.lstrip("\n")
    removed_lines = len(code) - len(stripped)  # 被 lstrip 掉的空行数
    new_code = "import Mathlib\n\n" + stripped
    if line_map is not None:
        new_map = list(line_map)
        if removed_lines > 0:
            new_map = new_map[removed_lines:]
        line_map = [None, None] + new_map
    return new_code, line_map, True


def _select_check_target(blocks, context_content):
    """在回答的所有 lean 代码块里挑一个最该交给 Lean 校验的（纯函数）。

    `blocks` 是 `lean_utils.extract_lean_blocks` 的结果。返回字典：
    `{block, target, code, line_map, import_added, decl_names, fragment, orig_ranges}`；
    不在这里补 import，由 `prepare_check_code` 统一处理。
    """
    context_content = str(context_content or "")
    has_context = bool(context_content.strip())
    context_declarations = (
        lean_utils.parse_declarations(context_content) if has_context else []
    )

    full_file_candidates = []  # (相似度, 代码块)
    spliced_candidates = []  # (匹配声明数, 相似度, 代码块, 拼接结果)
    for block in blocks:
        code = block["code"]
        has_import = lean_utils.has_top_level_import(code)
        similarity = (
            lean_utils.line_similarity(code, context_content) if has_context else 0.0
        )
        # 1) 整文件：顶格 import + （无上下文，或与当前文件足够相似）
        if has_import and (not has_context or similarity >= FULL_FILE_SIMILARITY_THRESHOLD):
            full_file_candidates.append((similarity, block))
            continue
        # 2) 片段：含与当前文件同名的顶层声明 → 拼进当前文件
        if context_declarations:
            spliced = lean_utils.splice_declarations(context_content, code)
            if spliced:
                spliced_candidates.append(
                    (len(spliced["names"]), similarity, block, spliced)
                )
                continue
        # 3) 其它块留作兜底（最终取最后一个）

    if full_file_candidates:
        full_file_candidates.sort(key=lambda item: (item[0], item[1]["index"]))
        similarity, block = full_file_candidates[-1]
        return {
            "block": block,
            "target": CHECK_TARGET_FULL_FILE,
            "code": block["code"],
            "line_map": None,
            "import_added": False,
            "decl_names": [],
            "fragment": block["code"],
            "orig_ranges": [],
            "similarity": similarity,
        }

    if spliced_candidates:
        spliced_candidates.sort(key=lambda item: (item[0], item[1], item[2]["index"]))
        _count, similarity, block, spliced = spliced_candidates[-1]
        return {
            "block": block,
            "target": CHECK_TARGET_SPLICED,
            "code": spliced["code"],
            "line_map": list(spliced["line_map"]),
            "import_added": False,
            "decl_names": list(spliced["names"]),
            "fragment": block["code"],
            "orig_ranges": list(spliced.get("ranges") or []),
            "similarity": similarity,
        }

    # 3) 兜底：取最后一个代码块（旧行为），只补 import 单独校验
    block = blocks[-1]
    return {
        "block": block,
        "target": CHECK_TARGET_IMPORT_ONLY,
        "code": block["code"],
        "line_map": None,
        "import_added": False,
        "decl_names": [],
        "fragment": block["code"],
        "orig_ranges": [],
        "similarity": 0.0,
    }


def prepare_check_code(answer_text, context, is_mathlib=False):
    """把回答整理成真正要交给 Lean 校验的代码（纯函数，便于单测）。

    参数：
    - `answer_text`：模型本轮完整回答（可能含多个 ```lean 代码块）；
    - `context`：chat 请求的 context 字典（v0.6：拼装用整份文件内容优先取
      `full_file_content`，否则 `file_content`；选区模式下仍可整文件校验）；
    - `is_mathlib`：当前 Lean 环境是否有 Mathlib（决定是否补 `import Mathlib`）。

    返回字典（回答里没有 lean 代码块时返回 None）：
    `{code, target, block_index, block, import_added, decl_names, line_map,
      fragment, orig_ranges, similarity}`，其中
    - `target` ∈ `full-file` / `spliced` / `import-only`；
    - `block_index` 是选中的代码块在回答里的序号（0 基）；
    - `line_map` 仅 spliced 有：校验代码的每一行（0 基）→ 原文件行号（0 基），
      新增行记 None；用于把真实报错映射回原文件行号；
    - `fragment` 是模型给的原始片段（修复轮展示用）。
    """
    blocks = lean_utils.extract_lean_blocks(answer_text)
    if not blocks:
        return None
    context = context if isinstance(context, dict) else {}
    context_content = _context_original_content(context)
    prepared = _select_check_target(blocks, context_content)

    code = prepared["code"]
    line_map = prepared["line_map"]
    import_added = False
    if is_mathlib and not lean_utils.has_import(code):
        code, line_map, import_added = _prepend_mathlib_import(code, line_map)

    return {
        "code": code,
        "target": prepared["target"],
        "block_index": int(prepared["block"]["index"]),
        "block": prepared["block"]["code"],
        "import_added": bool(import_added),
        "decl_names": list(prepared["decl_names"]),
        "line_map": line_map,
        "fragment": prepared["fragment"],
        "orig_ranges": list(prepared["orig_ranges"]),
        "similarity": prepared["similarity"],
    }


def _format_lean_error_lines(errors, line_map=None, language="zh-CN"):
    """把 Lean 报错列表格式化成文本（默认中文；language=en 英文）；spliced 时映射回原文件行号。"""
    en = i18n.is_english(language)
    if not errors:
        return i18n.tr(
            language,
            "（Lean 未返回具体错误信息）",
            "(Lean returned no specific error details)",
        )
    lines = []
    for item in errors:
        try:
            line_index = int(item.get("line", 0))
        except (TypeError, ValueError):
            line_index = 0
        try:
            column = int(item.get("column", 0)) + 1
        except (TypeError, ValueError):
            column = 1
        severity = str(item.get("severity") or "error")
        message = str(item.get("message") or "").strip().replace("\n", " ")

        checked_line = line_index + 1
        original_line = None
        if isinstance(line_map, (list, tuple)) and 0 <= line_index < len(line_map):
            candidate = line_map[line_index]
            if candidate is not None:
                try:
                    original_line = int(candidate) + 1
                except (TypeError, ValueError):
                    original_line = None
        if en:
            if original_line is not None and original_line != checked_line:
                where = "original file line {orig} (checked code line {checked})".format(
                    orig=original_line, checked=checked_line
                )
            elif original_line is not None:
                where = "original file line {orig}".format(orig=original_line)
            else:
                where = "checked code line {checked}".format(checked=checked_line)
            lines.append(
                "- {where}, column {column} [{severity}] {message}".format(
                    where=where, column=column, severity=severity, message=message
                )
            )
        else:
            if original_line is not None and original_line != checked_line:
                where = "原文件第 {orig} 行（校验代码第 {checked} 行）".format(
                    orig=original_line, checked=checked_line
                )
            elif original_line is not None:
                where = "原文件第 {orig} 行".format(orig=original_line)
            else:
                where = "校验代码第 {checked} 行".format(checked=checked_line)
            lines.append(
                "- {where}第 {column} 列 [{severity}] {message}".format(
                    where=where, column=column, severity=severity, message=message
                )
            )
    return "\n".join(lines)


def detect_output_truncation(text, finish_reason="", language="zh-CN"):
    """检测一轮模型输出是否被 max_tokens 截断（纯函数）。

    v0.9：`language=en` 时 reasons 为英文（默认中文不变）。

    三个信号（命中任意一个即视为截断）：
    - `finish_reason == "length"`（API 明确表示输出被 max_tokens 截断）；
    - Markdown 里有未闭合的 ``` 代码围栏（回答写到代码块中间就停了）；
    - Lean 代码块里有未闭合的 `/- ... -/` 注释（长文件常在文档注释处被截断）。

    返回 `{"truncated": bool, "reasons": [...], "finish_reason": str}`。
    """
    en = i18n.is_english(language)
    reasons = []
    reason_text = str(finish_reason or "").strip().lower()
    if reason_text == "length":
        reasons.append(
            "finish_reason=length (hit max_tokens)" if en
            else "finish_reason=length（达到 max_tokens）"
        )
    text = str(text or "")
    if lean_utils.has_unclosed_code_fence(text):
        reasons.append("unclosed ``` code fence" if en else "未闭合的 ``` 代码围栏")
    for block in lean_utils.extract_lean_blocks(text):
        if lean_utils.has_unclosed_block_comment(block["code"]):
            reasons.append(
                "unclosed /- … -/ comment" if en else "未闭合的 /- … -/ 注释")
            break
    return {
        "truncated": bool(reasons),
        "reasons": reasons,
        "finish_reason": str(finish_reason or ""),
    }


def truncation_reason_text(truncation, language="zh-CN"):
    """把 detect_output_truncation 的结果转成原因文本（没有截断返回空串）。"""
    if not isinstance(truncation, dict) or not truncation.get("truncated"):
        return ""
    reasons = truncation.get("reasons") or [
        i18n.tr(language, "输出不完整", "incomplete output")
    ]
    return i18n.tr(language, "、", ", ").join(reasons)


def _mark_truncated(lean_info, truncation):
    """把某一轮的截断信息累加进 done.lean（truncated / truncation / finish_reason）。"""
    if not isinstance(truncation, dict) or not truncation.get("truncated"):
        return
    lean_info["truncated"] = True
    existing = lean_info.get("truncation")
    existing = existing if isinstance(existing, dict) else {}
    reasons = list(existing.get("reasons") or [])
    for reason in truncation.get("reasons") or []:
        if reason not in reasons:
            reasons.append(reason)
    finish_reason = (
        truncation.get("finish_reason") or existing.get("finish_reason") or ""
    )
    lean_info["truncation"] = {
        "truncated": True,
        "reasons": reasons,
        "finish_reason": finish_reason,
    }
    if finish_reason:
        lean_info["finish_reason"] = finish_reason


def next_repair_max_tokens(current_max_tokens):
    """修复轮输出预算：max(16384, 当前*2)，上限 32768。"""
    try:
        current = int(current_max_tokens or 0)
    except (TypeError, ValueError):
        current = 0
    return min(REPAIR_MAX_TOKENS_CEILING, max(REPAIR_MIN_MAX_TOKENS, current * 2))


def _is_large_lean_code(code):
    """修复 prompt 是否要按“大文件”要求“先给完整代码块、解释放最后/省略”。"""
    text = str(code or "")
    return (
        len(text) >= LARGE_CODE_CHARS
        or text.count("\n") + 1 >= LARGE_CODE_LINES
    )


def _build_lean_no_code_prompt(truncation=None, language="zh-CN"):
    """修复轮里模型只回了说明文字、没有代码块时的更强重试 prompt。

    真实 API 回归：首轮被截断后，模型第 2 轮只回“上一版在 /-- 13. 被截断，
    下面补全…”的文字、没有任何代码块；此时绝不能回退去校验旧代码块，
    而是用本 prompt 要求它只输出完整代码块并提高输出预算重试。
    v0.9：`language=en` 时 prompt 为英文（默认中文不变）。
    """
    reasons = truncation_reason_text(truncation, language=language)
    if i18n.is_english(language):
        if reasons:
            opening = (
                "Your previous output was **truncated or incomplete** ({reasons}), "
                "and it did not include a complete verifiable Lean code block.".format(
                    reasons=reasons)
            )
        else:
            opening = (
                "Your previous answer contained **no Lean code block** (only "
                "explanatory text), so Lean verification cannot continue."
            )
        return (
            opening
            + "\n\nPlease follow these rules strictly this time:\n"
            "1. **Output only one complete ```lean code block**, placed at the very "
            "beginning of the answer; it must contain the full file from the first "
            "`import` line to the final `end`;\n"
            "2. Do not write placeholders such as \"omitted here\", \"the rest is "
            "unchanged\", or \"same as above\", and do not use ellipses; the code "
            "block must be closed;\n"
            "3. Omit the explanation, or keep it to at most two sentences after the "
            "code block;\n"
            "4. For larger files, prefer less explanation over an incomplete code block."
        )
    if reasons:
        opening = (
            "你上一轮的输出**被截断或不完整**（{reasons}），"
            "而且没有给出可校验的完整 Lean 代码块。".format(reasons=reasons)
        )
    else:
        opening = (
            "你上一轮的回答里**没有 Lean 代码块**（只有中文说明），"
            "无法继续用 Lean 校验。"
        )
    return (
        opening
        + "\n\n请这次严格遵守：\n"
        "1. **只输出一个完整的 ```lean 代码块**，放在回答最前面；"
        "里面是从第一行 `import` 到文件末尾 `end` 的完整文件；\n"
        "2. 不要写“这里省略”“其余不变”“同上”之类的占位内容，不要用省略号，代码块必须闭合；\n"
        "3. 中文解释省略，或只用两句话写在代码块之后；\n"
        "4. 文件较大时宁可少解释，也要把完整代码块一次输出完整。"
    )


def _build_lean_fix_prompt(errors, code, target=CHECK_TARGET_IMPORT_ONLY,
                          line_map=None, decl_names=None, fragment="",
                          truncated=None, language="zh-CN"):
    """Lean 校验失败后追加的 user 指令（只修复报错）。

    v0.9：`language=en` 时 prompt 为英文（默认中文不变）。

    v0.2.1：按校验对象类型把要求写清楚——
    - spliced：要“该定理/声明的完整代码块”，不要只给局部 have；
    - full-file：要完整文件；
    - 若上一轮输出被截断（`truncated`），要求**先只给完整代码块**并提醒不要沿用
      被截断的内容；大文件同样要求“先代码块、解释放最后/省略”。
    并把 spliced 的真实报错行号尽量换算回原文件位置，避免误导。
    """
    en = i18n.is_english(language)
    detail = _format_lean_error_lines(errors, line_map, language=language)
    names = [str(name) for name in (decl_names or []) if str(name).strip()]
    if en:
        name_text = ", ".join("`{name}`".format(name=name) for name in names)
        if target == CHECK_TARGET_SPLICED:
            target_hint = (
                "This check ran on the **full file** after splicing the answer "
                "fragment into the current file"
                + (" (replaced declaration(s): {names})".format(names=name_text)
                   if name_text else "")
                + ". When fixing, give the **complete code block** for that "
                "declaration (or the whole file), from the declaration keyword "
                "(theorem / lemma / def etc.) through the end of the proof; do not "
                "give only a local `have` or a few separate tactics.\n\n"
            )
        elif target == CHECK_TARGET_FULL_FILE:
            target_hint = (
                "This check ran on the **full file**. When fixing, give the **full "
                "fixed file** code block (it must include a top-level `import` "
                "line), not just a fragment.\n\n"
            )
        else:
            target_hint = (
                "This check ran on the **standalone code fragment** in the answer "
                "(it was not spliced into the current file). When fixing, give "
                "the complete fixed Lean code block (```lean ... ``` fenced).\n\n"
            )
    else:
        if target == CHECK_TARGET_SPLICED:
            name_text = "、".join("`{name}`".format(name=name) for name in names)
            target_hint = (
                "本次校验的是把回答片段拼进当前文件后的**完整文件**"
                + ("（被替换的声明：{names}）".format(names=name_text) if name_text else "")
                + "。修复时请给出该声明（或整个文件）的**完整代码块**，"
                "从 theorem / lemma / def 等声明关键字一直写到证明结束，"
                "不要只给局部 have 或单独几条 tactic。\n\n"
            )
        elif target == CHECK_TARGET_FULL_FILE:
            target_hint = (
                "本次校验的是**完整文件**。修复时请给出修复后的**完整文件**代码块"
                "（必须包含顶格的 `import` 行），不要只给片段。\n\n"
            )
        else:
            target_hint = (
                "本次校验的是回答里的**独立代码片段**（没有拼进当前文件）。"
                "修复时请给出修复后的完整 Lean 代码块（```lean ... ``` 围栏）。\n\n"
            )

    truncation_text = truncation_reason_text(truncated, language=language)
    truncation_hint = ""
    if truncation_text:
        if en:
            truncation_hint = (
                "Note: the previous output was truncated ({reasons}); the "
                "truncated code is incomplete, so do not build on its ending.\n\n".format(
                    reasons=truncation_text)
            )
        else:
            truncation_hint = (
                "注意：上一次输出被截断（{reasons}），被截断的代码不完整，"
                "不要沿用它的结尾。\n\n".format(reasons=truncation_text)
            )

    large_hint = ""
    if truncation_text or _is_large_lean_code(code):
        if en:
            large_hint = (
                "This change involves a large file: **first output only one "
                "complete ```lean code block** (from the first `import` line to "
                "the final `end`, without omitting anything in between or using "
                "ellipses); omit the explanation or put it after the code block "
                "(at most two sentences).\n\n"
            )
        else:
            large_hint = (
                "这次修改涉及较大的文件：请**先只输出一个完整的 ```lean 代码块**"
                "（从第一行 `import` 到文件末尾 `end`，不能省略任何中间内容、不要用省略号），"
                "中文解释省略或放到代码块之后（最多两句）。\n\n"
            )

    display_code = (fragment if (target == CHECK_TARGET_SPLICED and fragment) else code) or ""
    if en:
        code_label = (
            "Original checked code" if not truncation_text
            else "Original checked code (incomplete; for reference only)"
        )
        return (
            "The Lean code block in the answer above failed local Lean verification "
            "with these errors:\n\n"
            + detail
            + "\n\n" + target_hint
            + truncation_hint
            + large_hint
            + "Fix only the problems involved in these errors and keep everything "
            "else unchanged; briefly explain in English what you changed, and give "
            "the complete fixed Lean code block (```lean ... ``` fenced)."
            + "\n\n" + code_label + ":\n```lean\n"
            + display_code.strip()
            + "\n```"
        )
    code_label = "原始被校验的代码" if not truncation_text else "原始被校验的代码（不完整，仅参考）"
    return (
        "上面回答里的 Lean 代码块经本地 Lean 校验失败，报错如下：\n\n"
        + detail
        + "\n\n" + target_hint
        + truncation_hint
        + large_hint
        + "请只修复这些报错涉及的问题，保持其余内容不变；"
        "用中文简短说明改了什么，并给出修复后的完整 Lean 代码块（```lean ... ``` 围栏）。"
        + "\n\n" + code_label + "：\n```lean\n"
        + display_code.strip()
        + "\n```"
    )


# ---------------------------------------------------------------------------
# v0.8：mathlib-query 查证块（解析 / 剥离 / 流式过滤 / 结果格式 / 工具循环）
# ---------------------------------------------------------------------------

# 每次生成（首轮或 fill 修复轮）最多 2 轮查证 → 最多 3 次模型调用（§20.2）
MAX_MATHLIB_QUERY_ROUNDS = 2
MAX_QUERY_NAMES = 10
MAX_QUERY_QUERIES = 6
MAX_QUERY_ITEM_CHARS = 300

# 独立围栏块：行首可选空白 + 3 个以上反引号 + 可选空白 + mathlib-query/mathlib_query
# （大小写不敏感）+ 可选空白 + 换行。普通 ```lean / ```json 块不会命中。
_MATHLIB_QUERY_OPEN_RE = re.compile(
    r"(?im)^[ \t]*(`{3,})[ \t]*(?:mathlib-query|mathlib_query)[ \t]*\r?\n"
)


def _mathlib_query_close_re(fence_len):
    """与开围栏同字符、长度 ≥ 开围栏的闭围栏行（整行只有围栏与空白）。"""
    return re.compile(r"(?m)^[ \t]*`{" + str(int(fence_len)) + r",}[ \t]*\r?$")


def _find_mathlib_query_blocks(text):
    """找出所有 mathlib-query 围栏块（含未闭合的尾部块）。

    返回 `[{"start","end","body","closed"}]`，`end` 含闭围栏及其后的一个换行。
    """
    value = "" if text is None else str(text)
    blocks = []
    pos = 0
    while True:
        match = _MATHLIB_QUERY_OPEN_RE.search(value, pos)
        if match is None:
            break
        fence_len = len(match.group(1))
        close = _mathlib_query_close_re(fence_len).search(value, match.end())
        if close is not None:
            end = close.end()
            if value.startswith("\r\n", end):
                end += 2
            elif value.startswith("\n", end):
                end += 1
            blocks.append({
                "start": match.start(),
                "end": end,
                "body": value[match.end():close.start()],
                "closed": True,
            })
            pos = end
        else:
            blocks.append({
                "start": match.start(),
                "end": len(value),
                "body": value[match.end():],
                "closed": False,
            })
            break
    return blocks


def strip_mathlib_query_blocks(text):
    """去掉全部 mathlib-query / mathlib_query 围栏块（含未闭合的尾部块）。

    没有查证块时**原样返回**（与输入逐字符相同，保证普通文本 / lean 代码块流式
    输出不受影响）；有查证块时按块删除（含闭围栏后的一个换行符），不额外压缩
    空白（前缀稳定，便于流式逐段 emit）。
    """
    value = "" if text is None else str(text)
    blocks = _find_mathlib_query_blocks(value)
    if not blocks:
        return value
    pieces = []
    last = 0
    for block in blocks:
        pieces.append(value[last:block["start"]])
        last = block["end"]
    pieces.append(value[last:])
    return "".join(pieces)


def _query_holdback_start(text):
    """返回 raw 末尾「还可能长成 mathlib-query 开围栏」的起点（安全前缀边界）。

    流式时只 emit raw[:安全边界] 对应的 clean 文本：若最后一行尚未写完、仍可能
    成为 ```mathlib-query 开围栏（如 ```、```math、```mathlib-query 等），就先把
    这行扣住；下一段 delta 到来后再判断。最终 flush 时不再扣留。
    """
    value = "" if text is None else str(text)
    if not value:
        return 0
    line_start = value.rfind("\n") + 1
    line = value[line_start:]
    stripped = line.lstrip(" \t")
    if stripped == "":
        return line_start
    if not stripped.startswith("`"):
        return len(value)
    count = 0
    while count < len(stripped) and stripped[count] == "`":
        count += 1
    rest = stripped[count:]
    if count < 3:
        return line_start if rest == "" else len(value)
    after = rest.lstrip(" \t")
    if after == "":
        return line_start
    lowered = after.lower()
    for marker in ("mathlib-query", "mathlib_query"):
        if marker.startswith(lowered):
            return line_start
        if lowered.startswith(marker) and after[len(marker):].strip(" \t") == "":
            return line_start
    return len(value)


class MathlibQueryStreamFilter:
    """流式可见文本过滤器：按累计 raw 计算 clean 文本，只 emit 新增可见 delta。

    查证块（含跨 delta、未闭合尾部）不会流给前端；普通文本与 ```lean 等代码块
    照常流（无查证块时与原 `_stream_into` 逐 delta 完全一致）。
    """

    def __init__(self):
        self.raw = ""
        self.emitted = ""

    def feed(self, delta):
        """喂入一个 delta，返回本次可安全展示的新增可见文本（可能为空）。"""
        if not delta:
            return ""
        self.raw += str(delta)
        safe_len = _query_holdback_start(self.raw)
        safe_clean = strip_mathlib_query_blocks(self.raw[:safe_len])
        return self._advance(safe_clean)

    def flush(self):
        """流结束：释放被扣留的尾部文本（若它最终只是普通文本）。"""
        return self._advance(strip_mathlib_query_blocks(self.raw))

    def clean_text(self):
        return strip_mathlib_query_blocks(self.raw)

    def _advance(self, clean):
        if clean == self.emitted:
            return ""
        if clean.startswith(self.emitted):
            new_text = clean[len(self.emitted):]
            self.emitted = clean
            return new_text
        # 防御：安全前缀理论上不会收缩。万一发生，只追加不重发、不回退。
        new_text = clean[len(self.emitted):] if len(clean) > len(self.emitted) else ""
        self.emitted = clean
        return new_text


def _validate_mathlib_query_payload(payload, index=1, language="zh-CN"):
    """校验单个 mathlib-query 块的 JSON payload；返回 (names, queries, errors)。

    v0.9：`language=en` 时错误文案为英文（默认中文不变）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    errors = []
    prefix = tr(
        "第 {i} 个 mathlib-query 块：".format(i=index),
        "mathlib-query block {i}: ".format(i=index),
    )
    if not isinstance(payload, dict):
        return [], [], [
            prefix + tr(
                "必须是 JSON 对象，形如 "
                "{\"names\": [\"Even.add\"], \"queries\": [\"Even _ → Even _ → Even (_ + _)\"]}",
                "must be a JSON object like "
                "{\"names\": [\"Even.add\"], \"queries\": [\"Even _ → Even _ → Even (_ + _)\"]}",
            )
        ]
    raw_names = payload.get("names", [])
    raw_queries = payload.get("queries", [])
    if raw_names is None:
        raw_names = []
    if raw_queries is None:
        raw_queries = []
    names = []
    queries = []

    if not isinstance(raw_names, list):
        errors.append(prefix + tr(
            "names 必须是字符串数组（最多 {max} 个）".format(max=MAX_QUERY_NAMES),
            "names must be an array of strings (at most {max})".format(
                max=MAX_QUERY_NAMES),
        ))
    else:
        if len(raw_names) > MAX_QUERY_NAMES:
            errors.append(prefix + tr(
                "names 最多 {max} 个（当前 {n} 个）".format(
                    max=MAX_QUERY_NAMES, n=len(raw_names)),
                "names allows at most {max} item(s) (got {n})".format(
                    max=MAX_QUERY_NAMES, n=len(raw_names)),
            ))
        for position, item in enumerate(raw_names):
            if not isinstance(item, str):
                errors.append(prefix + tr(
                    "names 第 {i} 项必须是字符串".format(i=position + 1),
                    "names item {i} must be a string".format(i=position + 1),
                ))
                continue
            text = item.strip()
            if not text:
                errors.append(prefix + tr(
                    "names 第 {i} 项不能为空字符串".format(i=position + 1),
                    "names item {i} must not be an empty string".format(i=position + 1),
                ))
                continue
            if len(text) > MAX_QUERY_ITEM_CHARS:
                errors.append(prefix + tr(
                    "names 第 {i} 项超过 {max} 字符".format(
                        i=position + 1, max=MAX_QUERY_ITEM_CHARS),
                    "names item {i} exceeds {max} characters".format(
                        i=position + 1, max=MAX_QUERY_ITEM_CHARS),
                ))
                continue
            if mathlib_lookup.normalize_name(text) is None:
                errors.append(prefix + tr(
                    "names 第 {i} 项 `{name}` 不是合法的 Lean 常量名"
                    "（只允许 [A-Za-z_][\\w'.]*，可带 @ 前缀）".format(
                        i=position + 1, name=text[:80]),
                    "names item {i} `{name}` is not a valid Lean constant name "
                    "(only [A-Za-z_][\\w'.]* is allowed, with an optional @ "
                    "prefix)".format(i=position + 1, name=text[:80]),
                ))
                continue
            if text not in names:
                names.append(text)

    if not isinstance(raw_queries, list):
        errors.append(prefix + tr(
            "queries 必须是字符串数组（最多 {max} 条）".format(max=MAX_QUERY_QUERIES),
            "queries must be an array of strings (at most {max})".format(
                max=MAX_QUERY_QUERIES),
        ))
    else:
        if len(raw_queries) > MAX_QUERY_QUERIES:
            errors.append(prefix + tr(
                "queries 最多 {max} 条（当前 {n} 条）".format(
                    max=MAX_QUERY_QUERIES, n=len(raw_queries)),
                "queries allows at most {max} item(s) (got {n})".format(
                    max=MAX_QUERY_QUERIES, n=len(raw_queries)),
            ))
        for position, item in enumerate(raw_queries):
            if not isinstance(item, str):
                errors.append(prefix + tr(
                    "queries 第 {i} 条必须是字符串".format(i=position + 1),
                    "queries item {i} must be a string".format(i=position + 1),
                ))
                continue
            text = item.strip()
            if not text:
                errors.append(prefix + tr(
                    "queries 第 {i} 条不能为空字符串".format(i=position + 1),
                    "queries item {i} must not be an empty string".format(i=position + 1),
                ))
                continue
            if len(text) > MAX_QUERY_ITEM_CHARS:
                errors.append(prefix + tr(
                    "queries 第 {i} 条超过 {max} 字符".format(
                        i=position + 1, max=MAX_QUERY_ITEM_CHARS),
                    "queries item {i} exceeds {max} characters".format(
                        i=position + 1, max=MAX_QUERY_ITEM_CHARS),
                ))
                continue
            if text not in queries:
                queries.append(text)

    if not errors and not names and not queries:
        errors.append(prefix + tr(
            "至少要提供 names 或 queries 之一（不能都为空数组）",
            "at least one of names or queries must be provided (they cannot both "
            "be empty arrays)",
        ))
    return names, queries, errors


def extract_mathlib_queries(text, language="zh-CN"):
    """提取 ```mathlib-query / ```mathlib_query 围栏块（纯函数，§20.2）。

    v0.9：`language=en` 时 errors 为英文（默认中文不变）。

    返回：
    ```
    {"queries": [{"names": [...], "queries": [...]}, ...],   # 仅合法块
     "clean_text": 去掉全部查证块（含未闭合尾部块）后的文本,
     "blocks": [{"index","raw","body","closed","valid","errors","names","queries"}],
     "errors": [格式错误说明，可回填给模型重试],
     "has_query_blocks": bool}
    ```
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    value = "" if text is None else str(text)
    raw_blocks = _find_mathlib_query_blocks(value)
    clean_text = strip_mathlib_query_blocks(value)
    blocks = []
    queries = []
    errors = []
    for index, block in enumerate(raw_blocks, start=1):
        block_errors = []
        names = []
        block_queries = []
        body = block["body"].strip()
        if not block["closed"]:
            block_errors.append(tr(
                "第 {i} 个 mathlib-query 块没有闭合的 ``` 围栏".format(i=index),
                "mathlib-query block {i} is not closed with a ``` fence".format(i=index),
            ))
        if not body:
            block_errors.append(tr(
                "第 {i} 个 mathlib-query 块内容为空，需要 JSON（形如 "
                "{{\"names\": [\"Even.add\"], \"queries\": [\"Even _ → ...\"]}}）".format(
                    i=index),
                "mathlib-query block {i} is empty; it needs JSON (like "
                "{{\"names\": [\"Even.add\"], \"queries\": [\"Even _ → ...\"]}})".format(
                    i=index),
            ))
        else:
            try:
                payload = json.loads(body)
            except (ValueError, TypeError) as exc:
                payload = None
                first_line = str(exc).splitlines()[0] if str(exc) else tr(
                    "JSON 解析失败", "JSON parse failed")
                block_errors.append(tr(
                    "第 {i} 个 mathlib-query 块 JSON 解析失败：{err}；需要严格 JSON"
                    "（形如 {{\"names\": [\"Even.add\"], \"queries\": [\"Even _ → ...\"]}}）".format(
                        i=index, err=first_line[:200]),
                    "mathlib-query block {i} has invalid JSON: {err}; strict JSON is "
                    "required (like {{\"names\": [\"Even.add\"], \"queries\": "
                    "[\"Even _ → ...\"]}})".format(i=index, err=first_line[:200]),
                ))
            if payload is not None:
                names, block_queries, payload_errors = _validate_mathlib_query_payload(
                    payload, index, language=lang)
                block_errors.extend(payload_errors)
        valid = not block_errors
        blocks.append({
            "index": index,
            "raw": value[block["start"]:block["end"]],
            "body": block["body"],
            "closed": bool(block["closed"]),
            "valid": valid,
            "errors": block_errors,
            "names": names,
            "queries": block_queries,
        })
        errors.extend(block_errors)
        if valid:
            queries.append({"names": names, "queries": block_queries})
    return {
        "queries": queries,
        "clean_text": clean_text,
        "blocks": blocks,
        "errors": errors,
        "has_query_blocks": bool(blocks),
    }


def _merge_query_payloads(blocks):
    """合并多个合法块的 names / queries（按出现顺序去重）。"""
    names = []
    queries = []
    for block in blocks or []:
        for name in block.get("names") or []:
            if name not in names:
                names.append(name)
        for query in block.get("queries") or []:
            if query not in queries:
                queries.append(query)
    return names, queries


def _summarize_lookup_result(result):
    """查证结果的紧凑摘要（挂到 done.lean / meta，不塞大段 type/doc）。"""
    result = result if isinstance(result, dict) else {}

    def _names(items):
        return [
            str(item.get("name"))
            for item in (items or [])
            if isinstance(item, dict) and item.get("name")
        ]

    return {
        "verified": _names(result.get("verified")),
        "missing": _names(result.get("missing")),
        "related": _names(result.get("related")),
        "local_verified": bool(result.get("local_verified")),
        "loogle_ok": bool(result.get("loogle_ok")),
        "errors": [str(item) for item in (result.get("errors") or [])][:10],
    }


def _format_lookup_sections(result, language="zh-CN"):
    """把 lookup 结果渲染成 §20.2 的两段（本地 #check / Loogle 检索）文本行。

    v0.9：`language=en` 时标题/说明为英文（默认中文不变）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    result = result if isinstance(result, dict) else {}
    lines = []
    verified = [item for item in (result.get("verified") or []) if isinstance(item, dict)]
    missing = [item for item in (result.get("missing") or []) if isinstance(item, dict)]
    related = [item for item in (result.get("related") or []) if isinstance(item, dict)]
    local_verified = bool(result.get("local_verified"))

    lines.append(tr(
        "一、本地 Lean #check（本机 Mathlib 权威）",
        "1. Local Lean #check (authoritative for this machine's Mathlib)",
    ))
    if not local_verified and not verified:
        reason = ""
        for err in result.get("errors") or []:
            text = str(err)
            if ("Loogle" not in text) and (
                "Lean" in text or "本地" in text or "Mathlib" in text
                or "local" in text.lower()
            ):
                reason = text
                break
        if reason:
            lines.append(tr(
                "- ⚠️ 本地 Lean #check 未执行：{reason}",
                "- ⚠️ Local Lean #check was not run: {reason}",
            ).format(reason=reason))
        else:
            lines.append(tr(
                "- ⚠️ 本地 Lean #check 未执行（本机 Lean/Mathlib 环境不可用）",
                "- ⚠️ Local Lean #check was not run (local Lean/Mathlib "
                "environment unavailable)",
            ))
        unverified = [str(name) for name in (result.get("unverified") or [])
                      if str(name).strip()]
        if unverified:
            lines.append(tr(
                "- 以下名字未本地核实（仅可作 Loogle 候选）：",
                "- Names not verified locally (Loogle candidates only): ",
            ) + tr("、", ", ").join(
                "`{name}`".format(name=name) for name in unverified))
        for item in missing:
            lines.append(tr(
                "- ❌ `{name}` : {reason}",
                "- ❌ `{name}` : {reason}",
            ).format(
                name=item.get("name") or "",
                reason=item.get("reason") or tr("非法定理名", "invalid theorem name")))
    else:
        if not verified and not missing:
            lines.append(tr(
                "- （本轮没有提交待本地 #check 的定理名）",
                "- (No theorem names were submitted for local #check in this round.)",
            ))
        for item in verified:
            name = item.get("name") or ""
            typ = item.get("type") or tr("（无类型）", "(no type)")
            module = item.get("module") or ""
            suffix = tr(
                " — 模块：{module}", " — module: {module}").format(module=module) if module else ""
            lines.append(tr(
                "- ✅ `{name}` : {typ}{suffix}",
                "- ✅ `{name}` : {typ}{suffix}",
            ).format(name=name, typ=typ, suffix=suffix))
        for item in missing:
            lines.append(tr(
                "- ❌ `{name}` : {reason}",
                "- ❌ `{name}` : {reason}",
            ).format(
                name=item.get("name") or "",
                reason=item.get("reason") or tr(
                    "本地 Mathlib 未找到该名字", "name not found in local Mathlib")))

    lines.append(tr(
        "二、Loogle 检索（外部查询接口；本地 #check 未核实者仅作候选）",
        "2. Loogle search (external query API; names not verified by local "
        "#check are candidates only)",
    ))
    if related:
        shown = related[:12]
        for item in shown:
            name = item.get("name") or ""
            typ = item.get("type") or tr("（无类型）", "(no type)")
            module = item.get("module") or tr("模块未知", "module unknown")
            suffix = tr(
                "（本地 #check 判否，不可用）",
                " (rejected by local #check; unusable)",
            ) if item.get("local_missing") else ""
            lines.append(tr(
                "- `{name}` — 类型：{typ} — 模块：{module}{suffix}",
                "- `{name}` — type: {typ} — module: {module}{suffix}",
            ).format(
                name=name, typ=typ, module=module, suffix=suffix))
        if len(related) > len(shown):
            lines.append(tr(
                "- ……（仅显示前 {shown} 条，共 {total} 条 Loogle 候选；可缩小查询范围）",
                "- … (showing the first {shown} of {total} Loogle candidates; "
                "narrow your query if needed)",
            ).format(shown=len(shown), total=len(related)))
    else:
        lines.append(tr("- （无 Loogle 命中）", "- (No Loogle hits.)"))

    errors = [str(item) for item in (result.get("errors") or []) if str(item).strip()]
    if errors:
        lines.append(tr(
            "补充信息（查证过程提示/错误）：",
            "Additional information (lookup notes/errors):",
        ))
        for err in errors[:8]:
            lines.append("- " + err)
    suggestions = [str(item) for item in (result.get("suggestions") or [])
                   if str(item).strip()]
    if suggestions:
        lines.append(tr(
            "- Loogle 建议的关键词：", "- Suggested Loogle keywords: "
        ) + tr("、", ", ").join(suggestions[:8]))
    return lines


def format_lookup_result_message(result, round_index=1, remaining_rounds=0,
                                 language="zh-CN"):
    """生成回填给模型的查证结果 user 消息（§20.2 格式 + 继续指示）。

    v0.9：`language=en` 时消息为英文（默认中文不变）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    lines = [tr(
        "【Mathlib 查证结果（第 {n} 轮）】",
        "【Mathlib Verification Results (Round {n})】",
    ).format(n=int(round_index))]
    lines.extend(_format_lookup_sections(result, language=lang))
    lines.append(tr(
        "说明：类型以本地 #check 为准；只使用已核实/Loogle 命中且本地未判否的名字；"
        "可再发一次 mathlib-query，或直接继续。",
        "Note: types follow local #check; only use names that are verified "
        "locally or are Loogle hits not rejected locally; you may send one more "
        "mathlib-query, or continue directly.",
    ))
    lines.append(tr(
        "请基于以上查证结果继续完成用户的原始请求（查证块只是过程，不要复述给用户）："
        "只使用本地已核实（✅）或 Loogle 命中且本地未判否的名字，类型以本地 #check 为准，"
        "不得编造名字或类型。",
        "Based on the verification results above, continue and complete the "
        "user's original request (verification blocks are only an intermediate "
        "step; do not repeat them to the user): only use names locally verified "
        "(✅) or Loogle hits not rejected locally; types follow local #check; do "
        "not fabricate names or types.",
    ))
    if remaining_rounds > 0:
        lines.append(tr(
            "若仍需查证，可再发一个 ```mathlib-query 块（该轮不要同时输出最终代码/结论）；"
            "否则直接给出最终回答。本轮之后最多还能查证 {k} 轮。",
            "If further verification is still needed, send another "
            "```mathlib-query block (do not output final code/conclusions in the "
            "same round); otherwise give the final answer directly. At most {k} "
            "verification round(s) remain after this one.",
        ).format(k=int(remaining_rounds)))
    else:
        lines.append(tr(
            "查证轮数已用完：请不要再发 mathlib-query 块，直接基于以上结果给出最终回答。",
            "Verification rounds are exhausted: do not send any more "
            "mathlib-query blocks; give the final answer directly based on the "
            "results above.",
        ))
    return "\n".join(lines)


def format_name_repair_section(result, unknown_names=None, language="zh-CN"):
    """fill_mechanical 未知名修复：【定理名查证结果】段（沿用 ✅/❌ 两段格式）。

    v0.9：`language=en` 时该段为英文（默认中文不变）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    result = result if isinstance(result, dict) else {}
    names = []
    for raw in unknown_names or []:
        text = str(raw).strip()
        if text and text not in names:
            names.append(text)
    lines = [tr("【定理名查证结果】", "【Theorem Name Verification Results】")]
    if names:
        lines.append(tr(
            "上一轮 Lean 报错中的未知名字：",
            "Unknown names in the previous Lean errors: ",
        ) + tr("、", ", ").join(
            "`{name}`".format(name=name) for name in names
        ) + tr(
            "。后端已自动查证（本地 #check + Loogle 片段建议），结果如下：",
            ". The backend looked them up automatically (local #check + Loogle "
            "fragment suggestions); results:",
        ))
    verified = [item for item in (result.get("verified") or []) if isinstance(item, dict)]
    related = [item for item in (result.get("related") or []) if isinstance(item, dict)]
    if not verified and not related:
        lines.append(tr(
            "未找到相近候选，请换更通用 tactic 或保留 sorry（不要凭记忆编造定理名）。",
            "No close candidates found; switch to a more general tactic or keep "
            "`sorry` (do not fabricate theorem names from memory).",
        ))
        errors = [str(item) for item in (result.get("errors") or []) if str(item).strip()]
        if errors:
            lines.append(tr(
                "（查证提示：" + "；".join(errors[:3]) + "）",
                "(lookup notes: " + "; ".join(errors[:3]) + ")",
            ))
        return "\n".join(lines)
    lines.extend(_format_lookup_sections(result, language=lang))
    lines.append(tr(
        "说明：类型以本地 #check 为准；请改用上面已核实（✅）或 Loogle 命中且本地未判否的名字，"
        "不要继续使用报错中的未知名字；查不到就保留 `sorry` 并写 `-- TODO: 待查证`，"
        "或换更通用 tactic。若仍不确定，可在本轮修复生成中再发 mathlib-query 查证。",
        "Note: types follow local #check; switch to the names verified (✅) above "
        "or Loogle hits not rejected locally, and stop using the unknown names "
        "from the error; if nothing is found, keep `sorry` and write "
        "`-- TODO: needs verification`, or switch to a more general tactic. If "
        "still unsure, you may send another mathlib-query during this fix "
        "generation.",
    ))
    return "\n".join(lines)


def extract_unknown_names(errors):
    """从 Lean errors 中提取未知名字（unknown identifier / constant / namespace / 字段）。

    支持带点名字；`errors` 可以是 errors 列表（dict 或 str）或单个字符串。
    按出现顺序去重返回。
    """
    texts = []
    if isinstance(errors, str):
        texts = [errors]
    elif isinstance(errors, (list, tuple)):
        for item in errors:
            if isinstance(item, dict):
                for key in ("message", "data", "caption", "error"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        texts.append(value)
            elif isinstance(item, str):
                texts.append(item)
    names = []
    for text in texts:
        for pattern in _UNKNOWN_NAME_PATTERNS:
            for match in pattern.finditer(text):
                canonical = mathlib_lookup.normalize_name(match.group(1) or "")
                if canonical and canonical not in names:
                    names.append(canonical)
    return names


# fill 未知名修复用的错误文本模式（与 mathlib_lookup 的解析保持同样的名字规则）
_UNKNOWN_NAME_PATTERNS = (
    re.compile(r"unknown\s+(?:constant|identifier|namespace)\s*[`'\"]([^`'\"]+)[`'\"]",
               re.IGNORECASE),
    re.compile(r"unknown\s+(?:constant|identifier|namespace)\s+([A-Za-z_][\w'.]*)",
               re.IGNORECASE),
    re.compile(
        r"(?:the\s+)?environment\s+does\s+not\s+contain\s*[`'\"]([^`'\"]+)[`'\"]",
        re.IGNORECASE),
    re.compile(
        r"invalid\s+field(?:\s+notation)?[^\n]*?[`'\"]([A-Za-z_][\w'.]*)[`'\"]",
        re.IGNORECASE),
)


def lookup_unknown_names(errors_or_names, project_root="", lean_env_path="",
                         timeout=60, loogle_timeout=12, language="zh-CN"):
    """fill 未知名修复：提取名字 → 自动 Loogle 片段查询 → 调 `mathlib_lookup.lookup`。

    v0.9：`language=en` 时把语言透传给查证接口（错误/missing 说明为英文）。

    参数可为 errors 列表（自动提取未知名字）或名字列表。
    返回 `{"names": [...], "queries": [...], "result": <lookup 结果>}`；
    没有可查的名字时返回 None。
    """
    names = []
    if errors_or_names and isinstance(errors_or_names, (list, tuple)) and isinstance(
            errors_or_names[0], dict):
        names = extract_unknown_names(errors_or_names)
    elif isinstance(errors_or_names, str):
        names = extract_unknown_names([errors_or_names])
    elif isinstance(errors_or_names, (list, tuple)):
        for item in errors_or_names:
            if isinstance(item, dict):
                for name in extract_unknown_names([item]):
                    if name not in names:
                        names.append(name)
            elif isinstance(item, str):
                canonical = mathlib_lookup.normalize_name(item)
                if canonical and canonical not in names:
                    names.append(canonical)
    if not names:
        return None
    names = names[:mathlib_lookup.MAX_NAMES]
    queries = mathlib_lookup.suggest_queries_for_names(names)[:mathlib_lookup.MAX_QUERIES]
    lookup_kwargs = {
        "names": names,
        "queries": queries,
        "project_root": project_root,
        "lean_env_path": lean_env_path,
        "timeout": timeout,
        "loogle_timeout": loogle_timeout,
    }
    if i18n.is_english(language):
        lookup_kwargs["language"] = i18n.normalize_language(language)
    result = mathlib_lookup.lookup(**lookup_kwargs)
    return {"names": names, "queries": queries, "result": result}


def generate_with_mathlib_queries(messages, options, api_key, base_url, emit,
                                  cancel_event, usage, meta,
                                  project_root="",
                                  max_query_rounds=MAX_MATHLIB_QUERY_ROUNDS):
    """v0.8 工具循环：流式生成 → 检测 mathlib-query 块 → 查证 → 回填 → 继续生成。

    - 每次生成最多 `max_query_rounds` 轮查证（默认 2 → 最多 3 次模型调用）；
    - 流式过滤 query 块：delta / done.text 都不含查证块（含未闭合的尾部块）；
    - 每轮：emit status → `mathlib_lookup.lookup(names, queries)` → 追加
      `assistant(raw 本轮输出)` + `user(查证结果 + 继续指示)` 到 `messages`
      （原地追加；调用方之后可继续用这些 messages 做 fill 修复轮上下文）；
    - 返回 dict：
      `{"text","finish_reason","cancelled","error","error_code",
        "query_rounds","lookups"}`；
      `text` 是最终轮的 clean 文本（不含 query 块）；`finish_reason` 取最终轮；
      `meta["finish_reason"]` 同步为最终轮；`meta["query_rounds"]` /
      `meta["mathlib_lookups"]` 记录查证摘要；`usage` 跨轮直接累加；
    - `RequestCancelled` 在内部捕获 → 返回 `cancelled=True` 与已可见文本；
      `LLMError` 原样上抛，由 `run_chat` / `_generate_fill_round` 处理。
    """
    messages = messages if isinstance(messages, list) else []
    meta = meta if isinstance(meta, dict) else {}
    lang = i18n.normalize_language((options or {}).get("language", "zh-CN"))

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    lookups = []
    query_rounds = 0
    visible_rounds = []
    last_finish_reason = ""

    def _finish(text, finish_reason, cancelled=False, error="", error_code=""):
        meta["finish_reason"] = finish_reason
        meta["query_rounds"] = query_rounds
        meta["mathlib_lookups"] = lookups
        return {
            "text": text,
            "finish_reason": finish_reason,
            "cancelled": bool(cancelled),
            "error": error,
            "error_code": error_code,
            "query_rounds": query_rounds,
            "lookups": lookups,
        }

    while True:
        round_meta = {}
        parts = []
        try:
            _stream_into(
                parts, messages, options, api_key, base_url, emit, cancel_event, usage,
                meta=round_meta, project_root=project_root, filter_mathlib=True,
            )
        except llm_client.RequestCancelled:
            raw = "".join(parts)
            last_finish_reason = round_meta.get("finish_reason", last_finish_reason)
            text = "".join(visible_rounds) + strip_mathlib_query_blocks(raw)
            return _finish(text, last_finish_reason, cancelled=True)

        raw = "".join(parts)
        finish_reason = round_meta.get("finish_reason", "")
        last_finish_reason = finish_reason
        parsed = extract_mathlib_queries(raw, language=lang)
        clean_text = parsed["clean_text"]

        if not parsed["has_query_blocks"]:
            return _finish(clean_text, finish_reason)

        # 有查证块：轮数已用完 → 剥离后用剩余文本；为空则报错（模型只发了查证请求）
        if query_rounds >= max_query_rounds:
            if clean_text.strip():
                return _finish(clean_text, finish_reason)
            return _finish(
                "", finish_reason, error=tr(
                    "模型只发了 mathlib-query 查证请求，没有给出最终回答"
                    "（已用完 {max} 轮查证）；请重试，或直接描述你要找的定理。".format(
                        max=max_query_rounds),
                    "The model only sent mathlib-query verification requests and "
                    "gave no final answer (all {max} verification round(s) were "
                    "used); please retry, or describe the theorem you are looking "
                    "for directly.".format(max=max_query_rounds),
                ),
                error_code="api")

        query_rounds += 1
        valid_blocks = [block for block in parsed["blocks"] if block.get("valid")]
        format_errors = list(parsed["errors"])
        names, queries = _merge_query_payloads(valid_blocks)

        if len(names) > mathlib_lookup.MAX_NAMES:
            format_errors.append(tr(
                "本轮 mathlib-query 块合计 names 超过 {max} 个，仅查证前 {max} 个".format(
                    max=mathlib_lookup.MAX_NAMES),
                "Across mathlib-query blocks in this round, names exceeded {max}; "
                "only the first {max} were verified".format(
                    max=mathlib_lookup.MAX_NAMES),
            ))
            names = names[:mathlib_lookup.MAX_NAMES]
        if len(queries) > mathlib_lookup.MAX_QUERIES:
            format_errors.append(tr(
                "本轮 mathlib-query 块合计 queries 超过 {max} 条，仅查证前 {max} 条".format(
                    max=mathlib_lookup.MAX_QUERIES),
                "Across mathlib-query blocks in this round, queries exceeded "
                "{max}; only the first {max} were verified".format(
                    max=mathlib_lookup.MAX_QUERIES),
            ))
            queries = queries[:mathlib_lookup.MAX_QUERIES]

        feedback_parts = []
        lookup_result = None
        remaining = max(0, max_query_rounds - query_rounds)
        if names or queries:
            emit({"event": "status",
                  "text": tr(
                      "正在查证 Mathlib 定理名（本地 #check + Loogle）…",
                      "Looking up Mathlib theorem names (local #check + Loogle)…",
                  )})
            try:
                lookup_kwargs = {
                    "names": names,
                    "queries": queries,
                    "project_root": project_root,
                    "lean_env_path": (options or {}).get("lean_env_path", ""),
                }
                if lang == i18n.ENGLISH_LANGUAGE:
                    lookup_kwargs["language"] = lang
                lookup_result = mathlib_lookup.lookup(**lookup_kwargs)
            except Exception as exc:  # noqa: BLE001 —— 查证失败也要让模型能继续
                log("Mathlib 查证异常：{err}".format(err=exc))
                lookup_result = {
                    "ok": False,
                    "verified": [],
                    "missing": [],
                    "related": [],
                    "errors": [tr(
                        "Mathlib 查证异常：{err}".format(err=exc),
                        "Mathlib lookup error: {err}".format(err=exc),
                    )],
                    "local_verified": False,
                    "loogle_ok": False,
                }
            summary = _summarize_lookup_result(lookup_result)
            summary.update({
                "round": query_rounds,
                "names": list(names),
                "queries": list(queries),
            })
            lookups.append(summary)
            feedback_parts.append(format_lookup_result_message(
                lookup_result, round_index=query_rounds, remaining_rounds=remaining,
                language=lang))

        if format_errors:
            feedback_parts.append(
                tr(
                    "【mathlib-query 块格式错误（第 {n} 轮）】\n",
                    "【mathlib-query block format error (round {n})】\n",
                ).format(n=query_rounds)
                + "\n".join("- " + err for err in format_errors))
            if lookup_result is None:
                emit({"event": "status",
                      "text": tr(
                          "mathlib-query 查证块格式有误，正在请模型修正…",
                          "The mathlib-query block has a format error; asking the "
                          "model to fix it…",
                      )})
                feedback_parts.append(tr(
                    "请修正上面的格式问题后重新输出一个 mathlib-query 块"
                    "（本轮之后最多还能查证 {k} 轮）；若不需要再查证，请直接给出最终回答。",
                    "Please fix the format problems above and output a new "
                    "mathlib-query block (at most {k} verification round(s) remain "
                    "after this one); if no further verification is needed, give "
                    "the final answer directly.",
                ).format(k=remaining))
            else:
                feedback_parts.append(tr(
                    "请忽略格式有误的部分；若上面的查证结果已足够，请直接给出最终回答，"
                    "否则再发一个格式正确的 mathlib-query 块（最多还能查证 {k} 轮）。",
                    "Please ignore the malformed part; if the verification results "
                    "above are sufficient, give the final answer directly; "
                    "otherwise send another correctly formatted mathlib-query block "
                    "(at most {k} more verification round(s)).",
                ).format(k=remaining))

        feedback = "\n\n".join(feedback_parts)
        messages.append({"role": "assistant", "content": raw})
        messages.append({"role": "user", "content": feedback})
        visible_rounds.append(clean_text)


# ---------------------------------------------------------------------------
# 流式生成 / 用量累计
# ---------------------------------------------------------------------------


def _merge_usage(total, extra):
    """把一次调用的 usage 累加进总计。"""
    if not isinstance(extra, dict):
        return
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens"):
        try:
            total[key] = int(total.get(key, 0)) + int(extra.get(key) or 0)
        except (TypeError, ValueError):
            continue


def _finalize_usage(usage):
    """保证 total_tokens 至少等于 prompt + completion。"""
    if not usage.get("total_tokens"):
        usage["total_tokens"] = int(usage.get("prompt_tokens", 0)) + int(
            usage.get("completion_tokens", 0)
        )
    return usage


def _stream_into(parts, messages, options, api_key, base_url, emit, cancel_event, usage,
                 meta=None, project_root="", filter_mathlib=False):
    """流式生成并逐块发送 delta，文本追加到 parts。

    `meta` 非空时写入本轮 `finish_reason`（`length` 表示输出被 max_tokens 截断）；
    返回值也是本轮的 finish_reason。

    v0.6：把 `options.codex_path` 与 `project_root` 透传给 llm_client（仅
    provider=codex 时使用，用于定位 CLI 与 `-C <project_root>`；其他平台忽略）。

    v0.8（协议 §20.2）：`filter_mathlib=True` 时给 emit 套上
    `MathlibQueryStreamFilter`——按当前累计 raw 计算 clean 可见文本，只 emit 新增
    可见 delta（mathlib-query 查证块 / 跨 delta / 未闭合尾部块不流给前端；普通
    文本与 ```lean 代码块照常流）。流结束时 flush 被扣留的尾部文本。`parts` 始终
    保存 raw 原文（供检测查证块）。
    """
    finish_reason = ""
    provider_id = options.get("provider") or providers.DEFAULT_PROVIDER
    stream_filter = MathlibQueryStreamFilter() if filter_mathlib else None
    for chunk in llm_client.stream_chat(
        api_key=api_key,
        base_url=base_url,
        model=options["model"],
        messages=messages,
        temperature=options["temperature"],
        max_tokens=options["max_tokens"],
        cancel_event=cancel_event,
        thinking=options["thinking"],
        provider=provider_id,
        codex_path=options.get("codex_path", ""),
        project_root=project_root,
    ):
        if "usage" in chunk:
            _merge_usage(usage, chunk.get("usage"))
            finish_reason = chunk.get("finish_reason") or finish_reason
            continue
        reason = chunk.get("finish_reason")
        if isinstance(reason, str) and reason:
            finish_reason = reason
        delta = chunk.get("delta") or ""
        if not delta:
            continue
        parts.append(delta)
        if stream_filter is None:
            emit({"event": "delta", "text": delta})
            continue
        visible = stream_filter.feed(delta)
        if visible:
            emit({"event": "delta", "text": visible})
    if stream_filter is not None:
        tail = stream_filter.flush()
        if tail:
            emit({"event": "delta", "text": tail})
    if meta is not None:
        meta["finish_reason"] = finish_reason
    return finish_reason


# ---------------------------------------------------------------------------
# done 事件 / 元数据
# ---------------------------------------------------------------------------


def _base_lean():
    """done.lean 的 v0.2.1 基础字段（v0.3 再按模式追加 mode / mechanical 等）。"""
    return {
        "checked": False,
        "env": "",
        "final_ok": False,
        "truncated": False,
        "rounds": [],
    }


def _emit_done(emit, text, lean_info, usage, started, cancelled=False, extra=None):
    """发送 done 事件（cancelled 时同样走这里）。

    v0.3 起 `policy`（教练策略）不再使用；协议允许省略（§15.5），这里仍输出
    空对象 `{}` 仅为兼容旧客户端/旧测试，扩展与 Webview 必须容忍其缺失。

    v0.4：`extra` 可带 `provider` / `model` 元数据（协议 §16.2，扩展据此显示
    实际使用的平台与模型）。
    """
    event = {
        "event": "done",
        "text": text,
        "policy": {},
        "lean": lean_info,
        "usage": _finalize_usage(usage),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "cancelled": bool(cancelled),
    }
    if isinstance(extra, dict):
        for key, value in extra.items():
            event.setdefault(key, value)
    emit(event)


def _record_lean_round(lean_info, check, import_added, check_target="", block_index=-1,
                       decl_names=None, truncated=False, finish_reason="",
                       max_tokens=None, extra=None):
    """把一轮 Lean 校验结果记入 done.lean.rounds。

    v0.2.1 追加 `check_target`（full-file / spliced / import-only）与
    `block_index`（选中的回答代码块序号）；spliced 时还记录被替换的声明名。
    v0.3 增加 `extra`：例如 `{"mechanical_revert": true}` 表示这轮校验的是
    “回退非机械声明后的文件”，`{"original_file_fallback": true}` 表示这轮校验的
    是整体回退后的原始文件；另记录 `truncated` / `finish_reason` / `max_tokens`。
    """
    entry = {
        "ok": bool(check.get("ok")),
        "errors": list(check.get("errors") or []),
        "warnings": list(check.get("warnings") or []),
        "duration_ms": int(check.get("duration_ms") or 0),
        "import_added": bool(import_added),
        "check_target": str(check_target or ""),
        "block_index": int(block_index),
        "truncated": bool(truncated),
        "finish_reason": str(finish_reason or ""),
    }
    if max_tokens:
        entry["max_tokens"] = int(max_tokens)
    if decl_names:
        entry["decl_names"] = list(decl_names)
    if isinstance(extra, dict):
        entry.update(extra)
    lean_info["rounds"].append(entry)
    return entry


def _record_generation_round(lean_info, truncation, finish_reason="", max_tokens=None,
                             language="zh-CN"):
    """记录“只生成了文字、没有可用 Lean 代码块”的一轮（不算 Lean 校验轮）。

    真实 API 回归：首轮被截断后，修复轮模型可能只回说明文字。此轮无法
    `check_code`，但必须记录到 done.lean.rounds 里（truncated/finish_reason），
    并明确“不回退旧代码块”。v0.9：language=en 时错误说明为英文。
    """
    reasons = truncation_reason_text(truncation, language=language)
    if i18n.is_english(language):
        message = "This round's answer contained no verifiable Lean code block"
        if reasons:
            message += " (output may be truncated: {reasons})".format(reasons=reasons)
    else:
        message = "本轮回答没有可校验的 Lean 代码块"
        if reasons:
            message += "（输出可能被截断：{reasons}）".format(reasons=reasons)
    entry = {
        "ok": False,
        "errors": [
            {"line": 0, "column": 0, "severity": "error", "message": message}
        ],
        "warnings": [],
        "duration_ms": 0,
        "import_added": False,
        "check_target": "",
        "block_index": -1,
        "truncated": bool(isinstance(truncation, dict) and truncation.get("truncated")),
        "finish_reason": str(finish_reason or ""),
        "generation_only": True,
    }
    if max_tokens:
        entry["max_tokens"] = int(max_tokens)
    lean_info["rounds"].append(entry)
    return entry


def explain_lean_info(answer_text, finish_reason="", language="zh-CN"):
    """explain_error 模式的 done.lean：不要求编译、不自动校验（协议 §15.3）。

    `checked` 恒为 false（即使客户端传 auto_lean_check=true 也不运行 Lean）；
    仍如实记录输出是否被 max_tokens 截断。
    v0.9：language=en 时 note / 截断原因 / 无代码块说明为英文。
    """
    lean_info = _base_lean()
    lean_info["mode"] = modes.EXPLAIN_ERROR
    lean_info["note"] = i18n.tr(
        language,
        "解释报错模式不要求 Lean 编译，未运行自动 Lean 校验（checked=false）",
        "The error-explanation mode does not require Lean compilation; automatic "
        "Lean checking was not run (checked=false)",
    )
    truncation = detect_output_truncation(answer_text, finish_reason, language=language)
    _mark_truncated(lean_info, truncation)
    return lean_info


def mathlib_lookup_lean_info(answer_text, finish_reason="", language="zh-CN"):
    """mathlib_lookup 模式的 done.lean：不要求编译、不自动校验（协议 §20.3）。

    与 explain_error 一样 `checked=false`；仍如实记录输出是否被 max_tokens 截断。
    v0.9：language=en 时 note / 截断原因 / 无代码块说明为英文。
    """
    lean_info = _base_lean()
    lean_info["mode"] = modes.MATHLIB_LOOKUP
    lean_info["note"] = i18n.tr(
        language,
        "定理名称查询模式不要求 Lean 编译，未运行自动 Lean 校验（checked=false）",
        "The theorem lookup mode does not require Lean compilation; automatic "
        "Lean checking was not run (checked=false)",
    )
    truncation = detect_output_truncation(answer_text, finish_reason, language=language)
    _mark_truncated(lean_info, truncation)
    return lean_info


def _attach_query_meta(lean_info, meta):
    """把工具循环的查证元数据（query_rounds / mathlib_lookups）挂到 done.lean。"""
    if not isinstance(lean_info, dict) or not isinstance(meta, dict):
        return lean_info
    if meta.get("query_rounds"):
        lean_info["query_rounds"] = int(meta.get("query_rounds") or 0)
    lookups = meta.get("mathlib_lookups") or []
    cleaned = [dict(item) for item in lookups if isinstance(item, dict)]
    if cleaned:
        lean_info["mathlib_lookups"] = cleaned
    return lean_info


def _record_query_meta(lean_info, meta, generation="", attempt=None):
    """把一次生成（首轮 / fill 修复轮）的查证摘要累加进 done.lean。"""
    if not isinstance(lean_info, dict) or not isinstance(meta, dict):
        return
    lookups = [item for item in (meta.get("mathlib_lookups") or []) if isinstance(item, dict)]
    query_rounds = int(meta.get("query_rounds") or 0)
    if not lookups and not query_rounds:
        return
    bucket = lean_info.setdefault("mathlib_lookups", [])
    for item in lookups:
        entry = dict(item)
        if generation:
            entry.setdefault("generation", generation)
        if attempt is not None:
            entry.setdefault("attempt", attempt)
        bucket.append(entry)
    lean_info["query_rounds"] = int(lean_info.get("query_rounds") or 0) + query_rounds


# ---------------------------------------------------------------------------
# 最终回答文本重建（fill_mechanical：尽量给完整修改后的文件）
# ---------------------------------------------------------------------------

# 匹配 Markdown 的 ```lean 代码块（含未闭合到文末），用于从回答里剥离代码块
_LEAN_FENCE_BLOCK_RE = re.compile(
    r"(?is)^[ \t]*```[ \t]*lean[0-9]?[ \t]*\r?\n.*?(?:^[ \t]*```[ \t]*$|\Z)",
    re.MULTILINE,
)


def _text_without_lean_blocks(text):
    """去掉回答里的 ```lean 代码块与围栏，返回纯说明文字（用于重建最终回答）。"""
    stripped = _LEAN_FENCE_BLOCK_RE.sub("\n", str(text or ""))
    lines = [line.rstrip() for line in stripped.split("\n")]
    return "\n".join(lines).strip()


def _format_decl_names(items, limit=6, language="zh-CN"):
    """把声明名列表格式化成 `a`、`b`…（过多时省略；v0.9 支持英文连接符）。"""
    names = []
    for item in items or []:
        name = str(item.get("name") if isinstance(item, dict) else item or "").strip()
        if name:
            names.append("`{name}`".format(name=name))
    if i18n.is_english(language):
        if len(names) > limit:
            return ", ".join(names[:limit]) + " and {n} more".format(
                n=len(names) - limit)
        return ", ".join(names)
    if len(names) > limit:
        return "、".join(names[:limit]) + " 等 {n} 个".format(n=len(names))
    return "、".join(names)


def _build_fill_success_text(latest_text, evaluation, mechanical_info, language="zh-CN"):
    """fill_mechanical 成功时的最终回答：说明 + **完整修改后的文件**代码块。

    真实需求（协议 §15.2 第 6 条）：输出建议给完整修改后的文件，便于「应用修改」
    按最小 diff 写回。所以这里不沿用模型片段，而是用 Lean 校验通过的完整文件
    （已按 10 行规则回退非机械声明）重新拼一个完整代码块。
    v0.9：`language=en` 时说明为英文（默认中文不变）。
    """
    en = i18n.is_english(language)
    explanation = _text_without_lean_blocks(latest_text)
    filled = list(mechanical_info.get("filled") or [])
    reverted = list(mechanical_info.get("reverted") or [])
    bits = []
    if en:
        if filled:
            holes = sum(int(item.get("holes") or 0) for item in filled)
            lines = sum(int(item.get("added_lines") or 0) for item in filled)
            bits.append(
                "Filled {holes} mechanical step(s) ({decls} declaration(s), "
                "{lines} proof line(s) added)".format(
                    holes=holes, decls=len(filled), lines=lines)
            )
        if reverted:
            bits.append(
                "{count} declaration(s) are not mechanical steps (a hole exceeded "
                "{max_lines} lines) and were reverted to the original sorry: "
                "{names}".format(
                    count=len(reverted), max_lines=MAX_MECHANICAL_HOLE_LINES,
                    names=_format_decl_names(reverted, language=language))
            )
        if not filled and not reverted:
            bits.append(
                "No new mechanical completion was added (compilation passed; "
                "existing `sorry` kept)")
        note = str(mechanical_info.get("note") or "").strip()
        if note:
            bits.append(note)
        summary = (
            "> " + "; ".join(bits)
            + ". The complete modified file is below (ready to apply):"
        )
    else:
        if filled:
            holes = sum(int(item.get("holes") or 0) for item in filled)
            lines = sum(int(item.get("added_lines") or 0) for item in filled)
            bits.append(
                "已补全 {holes} 处机械步骤（{decls} 个声明，共新增 {lines} 行证明）".format(
                    holes=holes, decls=len(filled), lines=lines)
            )
        if reverted:
            bits.append(
                "{count} 个声明不属于机械步骤（单洞超过 {max_lines} 行），已回退为原始 sorry：{names}".format(
                    count=len(reverted), max_lines=MAX_MECHANICAL_HOLE_LINES,
                    names=_format_decl_names(reverted, language=language))
            )
        if not filled and not reverted:
            bits.append("没有新增机械补全（编译通过，原有 `sorry` 保留）")
        note = str(mechanical_info.get("note") or "").strip()
        if note:
            bits.append(note)
        summary = "> " + "；".join(bits) + "。完整修改后的文件如下（可直接应用修改）："
    code = str(evaluation.get("final_code") or "").rstrip("\n")
    parts = []
    if explanation:
        parts.append(explanation)
    parts.append(summary)
    parts.append("```lean\n" + code + "\n```")
    return "\n\n".join(parts)


def _build_fill_fallback_text(reason, original_content, language="zh-CN"):
    """fill_mechanical 失败时的最终回答：原始文件 + 说明（不输出坏代码）。"""
    if i18n.is_english(language):
        text = (
            "> Could not get a mechanical completion that passes Lean verification "
            "within {attempts} compilation attempts ({reason}); these holes are not "
            "mechanical steps that can be filled safely. Everything has been "
            "reverted to the original file with the original `sorry` kept, and "
            "code that fails to compile is not output.\n\n"
            "The original file content is below (unchanged):".format(
                attempts=MAX_FILL_ATTEMPTS, reason=reason)
        )
    else:
        text = (
            "> 未在 {attempts} 次编译尝试内得到通过 Lean 校验的机械补全（{reason}），"
            "这些洞不属于可安全补全的机械步骤。已全部回退为原始文件、保留原来的 `sorry`，"
            "不输出未通过编译的代码。\n\n"
            "原始文件内容如下（未改动）：".format(attempts=MAX_FILL_ATTEMPTS, reason=reason)
        )
    code = str(original_content or "").rstrip("\n")
    return text + "\n\n```lean\n" + code + "\n```"


# ---------------------------------------------------------------------------
# fill_mechanical：3 次编译尝试 + 逐洞 10 行机械判定（协议 §15.2）
# ---------------------------------------------------------------------------


def _fill_attempt_status_text(attempt, prepared, language="zh-CN"):
    """fill_mechanical 每一轮校验前的 status 文案（v0.9 支持英文）。"""
    target = prepared.get("target")
    if i18n.is_english(language):
        if target == CHECK_TARGET_SPLICED:
            where = "the answer fragment spliced into the current file"
        elif target == CHECK_TARGET_FULL_FILE:
            where = "the full modified file"
        else:
            where = "the code in the answer"
        return (
            "Compile attempt {attempt}/{max_attempts}: verifying {where} with "
            "Lean…".format(attempt=attempt, max_attempts=MAX_FILL_ATTEMPTS, where=where)
        )
    if target == CHECK_TARGET_SPLICED:
        where = "已把回答片段拼进当前文件"
    elif target == CHECK_TARGET_FULL_FILE:
        where = "完整修改后的文件"
    else:
        where = "回答里的代码"
    return "第 {attempt}/{max_attempts} 次编译尝试：正在用 Lean 校验{where}…".format(
        attempt=attempt, max_attempts=MAX_FILL_ATTEMPTS, where=where)


def _build_fill_no_code_prompt(truncation, has_original_file, language="zh-CN"):
    """fill_mechanical 回答没有可用 Lean 代码块时的重试 prompt。

    v0.9：`language=en` 时 prompt 为英文（默认中文不变）。
    """
    reasons = truncation_reason_text(truncation, language=language)
    if i18n.is_english(language):
        if reasons:
            opening = (
                "Your previous output was **truncated or incomplete** ({reasons}), "
                "and it did not include a verifiable Lean code block.".format(
                    reasons=reasons)
            )
        else:
            opening = (
                "Your previous answer contained **no Lean code block** (only "
                "explanatory text), so local Lean cannot verify it."
            )
        if has_original_file:
            target = (
                "This time, **output only one complete ```lean code block** "
                "containing the **full modified content of the current file** "
                "(from the first `import` line to the final `end`, keeping all "
                "unmodified parts), and inside that same code block fill the "
                "mechanical holes while keeping non-mechanical holes as `sorry` "
                "+ `-- TODO:` comments."
            )
        else:
            target = (
                "This time, **output only one complete ```lean code block** at the "
                "very beginning of the answer."
            )
        return (
            opening
            + "\n\n"
            + target
            + "\n\nRequirements:\n"
            "1. Do not write placeholders such as \"omitted here\", \"the rest is "
            "unchanged\", or \"same as above\", and do not use ellipses;\n"
            "2. Keep the proof for each hole ≤ 10 lines and fill only mechanical "
            "steps; for holes needing a longer proof, keep `sorry` and add `-- TODO:`;\n"
            "3. Omit the explanation, or keep it to at most two sentences after the "
            "code block."
        )
    if reasons:
        opening = (
            "你上一轮的输出**被截断或不完整**（{reasons}），"
            "而且没有给出可校验的 Lean 代码块。".format(reasons=reasons)
        )
    else:
        opening = (
            "你上一轮的回答里**没有 Lean 代码块**（只有中文说明），"
            "本地 Lean 无法校验。"
        )
    if has_original_file:
        target = (
            "请这次**只输出一个完整的 ```lean 代码块**，里面是**当前文件修改后的完整内容**"
            "（从第一行 `import` 到文件末尾 `end`，保留所有未修改部分），"
            "并在同一个代码块里把机械洞补全、非机械洞保留 `sorry` + `-- TODO:` 注释。"
        )
    else:
        target = "请这次**只输出一个完整的 ```lean 代码块**并放在回答最前面。"
    return (
        opening
        + "\n\n"
        + target
        + "\n\n要求：\n"
        "1. 不要写“这里省略”“其余不变”“同上”之类的占位内容，不要用省略号；\n"
        "2. 每个洞的证明尽量 ≤ 10 行，只做机械步骤；需要更长证明的洞请保留 `sorry` 并加 `-- TODO:`；\n"
        "3. 中文解释省略，或只用两句话写在代码块之后。"
    )


def _build_fill_fix_prompt(errors, prepared, truncation, name_repair_section="",
                           language="zh-CN"):
    """fill_mechanical 编译失败后的修复 prompt（在通用修复 prompt 上追加机械约束）。

    v0.8：`name_repair_section` 为未知名修复的【定理名查证结果】文本（本地 #check
    + Loogle 自动建议），非空时附在 prompt 末尾。
    v0.9：`language=en` 时 prompt 为英文（默认中文不变）。
    """
    prompt = _build_lean_fix_prompt(
        errors,
        prepared["code"],
        target=prepared["target"],
        line_map=prepared["line_map"],
        decl_names=prepared["decl_names"],
        fragment=prepared["fragment"],
        truncated=truncation,
        language=language,
    )
    if i18n.is_english(language):
        prompt = prompt + (
            "\n\nThis is the automatic fix round for fill_mechanical (Fill "
            "Mechanical Steps); additionally follow:\n"
            "1. Lean errors usually come from the completion; fix only the places "
            "involved in the errors and keep everything else unchanged;\n"
            "2. Only fill **mechanical steps** (proof for a single hole ≤ "
            "{max_lines} lines); if a hole needs a longer proof, change it back to "
            "`sorry` with an `-- TODO:` comment explaining why, and do not force a "
            "long proof that fails to compile;\n"
            "3. The final answer must still give the complete modified file (or "
            "the complete code block for that declaration) so it can be verified.".format(
                max_lines=MAX_MECHANICAL_HOLE_LINES)
        )
    else:
        prompt = prompt + (
            "\n\n本次是 fill_mechanical（补充机械步骤）的自动修复轮，请额外遵守：\n"
            "1. Lean 报错通常来自补全内容；请只修复报错涉及的地方，其余内容保持不变；\n"
            "2. 只补**机械步骤**（单个洞的证明 ≤ {max_lines} 行）；若某个洞需要更长的证明，"
            "请把它改回 `sorry` 并加 `-- TODO:` 注释说明，不要强行补一个编译不过的长证明；\n"
            "3. 最终仍需给出完整修改后的文件（或该声明的完整代码块），便于校验。".format(
                max_lines=MAX_MECHANICAL_HOLE_LINES)
        )
    section = str(name_repair_section or "").strip()
    if section:
        prompt = prompt + "\n\n" + section
    return prompt


def _generate_fill_round(previous_text, messages, prompt, options, api_key, base_url,
                         emit, cancel_event, usage, max_tokens, project_root="",
                         query_meta=None):
    """fill_mechanical 的修复/重试生成轮（流式 + mathlib-query 工具循环）。

    返回 `(本轮文本, finish_reason, 状态)`，状态 ∈ `ok` / `cancelled` / `error`。
    v0.8：生成走 `generate_with_mathlib_queries`（每次生成最多 2 轮查证，不占用、
    也不增加 3 次编译尝试）；`query_meta`（可选 dict）回填工具循环元数据。
    """
    repair_options = dict(options)
    repair_options["max_tokens"] = int(max_tokens)
    lang = i18n.normalize_language(repair_options.get("language", "zh-CN"))
    meta = {}
    repair_messages = messages + [
        {"role": "assistant", "content": str(previous_text or "")},
        {"role": "user", "content": prompt},
    ]
    emit({"event": "delta", "text": ROUND_SEPARATOR})
    try:
        result = generate_with_mathlib_queries(
            repair_messages, repair_options, api_key, base_url, emit, cancel_event,
            usage, meta, project_root=project_root,
        )
    except llm_client.RequestCancelled:
        return "", meta.get("finish_reason", ""), "cancelled"
    except llm_client.LLMError as exc:
        log("Lean 修复轮请求失败：{msg}".format(msg=exc.message))
        emit(
            {
                "event": "status",
                "text": i18n.tr(
                    lang,
                    "修复轮请求失败（{msg}），停止自动尝试".format(msg=exc.message),
                    "Repair round request failed ({msg}); stopping automatic "
                    "attempts".format(msg=exc.message),
                ),
            }
        )
        return "", meta.get("finish_reason", ""), "error"
    if isinstance(query_meta, dict):
        query_meta.update(meta)
    if result.get("cancelled"):
        return result.get("text", ""), result.get("finish_reason", ""), "cancelled"
    if result.get("error"):
        emit({"event": "status", "text": result["error"]})
        return result.get("text", ""), result.get("finish_reason", ""), "error"
    return result.get("text", ""), result.get("finish_reason", ""), "ok"


def _run_fill_mechanical(first_text, messages, options, api_key, base_url, emit,
                         cancel_event, usage, project_root, context=None,
                         first_finish_reason="", first_meta=None, language="zh-CN"):
    """fill_mechanical 主流程：固定 3 次编译尝试 + 逐洞机械判定 + 失败整体回退。

    返回 done.lean 字典；`_final_text` 是最终展示文本（调用方 pop 后使用），
    `_cancelled` 表示是否被用户取消。任何情况下不抛异常（API 异常已在本函数或
    run_chat 上游转成 error/status）。

    v0.8：首轮与每个修复轮的生成都走 mathlib-query 工具循环（每次生成最多 2 轮
    查证；不占用、不增加 3 次编译尝试）。编译失败若含未知定理名，自动查证并把
    【定理名查证结果】附到下一轮修复 prompt；`first_meta` 是首轮生成的工具循环
    元数据（finish_reason / query_rounds / mathlib_lookups）。
    """
    lang = i18n.normalize_language(language)
    if lang == i18n.DEFAULT_LANGUAGE and options.get("language"):
        lang = i18n.normalize_language(options.get("language"))

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    lean_info = _base_lean()
    lean_info["mode"] = modes.FILL_MECHANICAL
    mechanical_info = {
        "attempts": 0,
        "filled": [],
        "reverted": [],
        "fallback": False,
        "note": "",
    }
    lean_info["mechanical"] = mechanical_info
    lean_info["_final_text"] = first_text
    # v0.8：首轮生成（工具循环）的查证摘要挂到 done.lean
    _record_query_meta(lean_info, first_meta, generation="initial")

    context = context if isinstance(context, dict) else {}
    # v0.6（协议 §18.1）：选区模式下 file_content 为空，整份文件在 full_file_content；
    # 本地校验 / 机械判定 / 回退都用整份文件（优先 full_file_content）。
    original_content = _context_original_content(context)
    attempt_text = first_text
    finish_reason = str(first_finish_reason or "")
    truncation = detect_output_truncation(attempt_text, finish_reason, language=lang)
    _mark_truncated(lean_info, truncation)
    current_max_tokens = int(options["max_tokens"])

    def _cancelled():
        if cancel_event is not None and cancel_event.is_set():
            lean_info["_cancelled"] = True
            lean_info["_final_text"] = attempt_text
            return True
        return False

    # 1) Lean 环境探测：没有环境时无法验证机械性，直接整体回退为原始文件
    try:
        env = lean_runner.find_env(project_root, options["lean_env_path"])
    except Exception as exc:  # noqa: BLE001 —— 探测失败按“没有环境”处理
        log("Lean 环境探测失败：{err}".format(err=exc))
        env = None
    if not env or env.get("kind") is None:
        emit({"event": "status", "text": tr(
            "未找到 Lean 环境，无法验证补全是否属于机械步骤",
            "Lean environment not found; cannot verify whether the completion is "
            "mechanical",
        )})
        return _fallback_to_original(
            lean_info, mechanical_info, original_content, emit, options, project_root,
            None,
            tr(
                "未找到 Lean 环境，无法验证是否属于机械步骤",
                "Lean environment not found; cannot verify whether the completion "
                "is mechanical",
            ),
            cancel_event, language=lang,
        )

    is_mathlib = bool(env.get("is_mathlib"))
    last_prepared = None
    success = False

    # 2) 固定 3 次编译尝试：首轮生成 + 至多 2 轮按真实 Lean 报错修复
    for attempt in range(1, MAX_FILL_ATTEMPTS + 1):
        if _cancelled():
            return lean_info
        mechanical_info["attempts"] = attempt

        prepared = prepare_check_code(attempt_text, context, is_mathlib=is_mathlib)
        usable = prepared is not None
        if usable and original_content.strip() and prepared["target"] == CHECK_TARGET_IMPORT_ONLY:
            # 有当前文件，但回答没对应到其中任何声明：不能算“补全了用户的洞”
            usable = False
            emit(
                {
                    "event": "status",
                    "text": tr(
                        "回答没有对应到当前文件里的声明，要求模型重新输出当前文件的完整修改后文件…",
                        "The answer did not match any declaration in the current "
                        "file; asking the model to output the full modified file "
                        "again…",
                    ),
                }
            )

        if not usable:
            # 本轮没有可校验代码块：记为 generation_only 轮，不产生假的 Lean 校验轮
            _record_generation_round(
                lean_info, truncation, finish_reason, current_max_tokens,
                language=lang,
            )
            if attempt >= MAX_FILL_ATTEMPTS:
                break
            current_max_tokens = next_repair_max_tokens(current_max_tokens)
            emit(
                {
                    "event": "status",
                    "text": tr(
                        "最新一轮回答没有可校验的 Lean 代码块（第 {attempt}/{max} 次尝试）；"
                        "已提高输出预算到 {tokens} tokens，正在重试…".format(
                            attempt=attempt, max=MAX_FILL_ATTEMPTS,
                            tokens=current_max_tokens),
                        "The latest answer has no verifiable Lean code block "
                        "(attempt {attempt}/{max}); raising the output budget to "
                        "{tokens} tokens and retrying…".format(
                            attempt=attempt, max=MAX_FILL_ATTEMPTS,
                            tokens=current_max_tokens),
                    ),
                }
            )
            prompt = _build_fill_no_code_prompt(
                truncation, has_original_file=bool(original_content.strip()),
                language=lang,
            )
            round_query_meta = {}
            new_text, finish_reason, gen_status = _generate_fill_round(
                attempt_text, messages, prompt, options, api_key, base_url, emit,
                cancel_event, usage, current_max_tokens, project_root=project_root,
                query_meta=round_query_meta,
            )
            _record_query_meta(lean_info, round_query_meta, generation="repair",
                               attempt=attempt + 1)
            if gen_status == "cancelled":
                lean_info["_cancelled"] = True
                lean_info["_final_text"] = attempt_text + ROUND_SEPARATOR + new_text
                return lean_info
            if gen_status == "error":
                break
            if not new_text.strip():
                emit({"event": "status", "text": tr(
                    "修复回答为空，停止自动尝试",
                    "The repair answer was empty; stopping automatic attempts",
                )})
                break
            attempt_text = new_text
            truncation = detect_output_truncation(
                attempt_text, finish_reason, language=lang)
            _mark_truncated(lean_info, truncation)
            continue

        # ---- 本轮用 Lean 真实编译校验 ----
        emit({"event": "status", "text": _fill_attempt_status_text(
            attempt, prepared, language=lang)})
        check = lean_runner.check_code(
            prepared["code"],
            project_root=project_root,
            env=env,
            timeout_s=LEAN_TIMEOUT_S,
            cancel_event=cancel_event,
        )
        if _cancelled():
            return lean_info
        lean_info["checked"] = bool(check.get("checked"))
        lean_info["env"] = check.get("env") or env.get("path", "")
        lean_info["toolchain"] = check.get("toolchain") or env.get("toolchain", "")
        lean_info["check_target"] = prepared["target"]
        lean_info["block_index"] = prepared["block_index"]
        _record_lean_round(
            lean_info, check, prepared["import_added"], prepared["target"],
            prepared["block_index"], prepared["decl_names"],
            truncated=truncation["truncated"], finish_reason=finish_reason,
            max_tokens=current_max_tokens,
        )
        lean_info["final_ok"] = bool(check.get("ok"))
        last_prepared = prepared
        if check.get("ok"):
            success = True
            break
        if attempt >= MAX_FILL_ATTEMPTS:
            break

        # ---- 未通过：按真实 Lean 报错修复后重试（提高输出预算）----
        current_max_tokens = next_repair_max_tokens(current_max_tokens)
        errors = check.get("errors") or []
        emit(
            {
                "event": "status",
                "text": tr(
                    "Lean 报错 {count} 个，正在让模型修复…（第 {next}/{max} 次尝试，"
                    "输出预算 {tokens} tokens）".format(
                        count=len(errors), next=attempt + 1, max=MAX_FILL_ATTEMPTS,
                        tokens=current_max_tokens),
                    "Lean reported {count} error(s); asking the model to fix "
                    "them… (attempt {next}/{max}, output budget {tokens} tokens)".format(
                        count=len(errors), next=attempt + 1, max=MAX_FILL_ATTEMPTS,
                        tokens=current_max_tokens),
                ),
            }
        )
        # ---- v0.8：从 Lean 报错中提取未知定理名 → 自动查证 → 附加到修复 prompt ----
        name_repair_section = ""
        unknown_names = extract_unknown_names(errors)
        name_repair_result = {}
        if unknown_names:
            emit(
                {
                    "event": "status",
                    "text": tr(
                        "检测到未知定理名 {names}，正在查证 Mathlib 定理名"
                        "（本地 #check + Loogle）…".format(
                            names="、".join(
                                "`{n}`".format(n=n) for n in unknown_names[:3])),
                        "Detected unknown theorem name(s) {names}; looking them up "
                        "in Mathlib (local #check + Loogle)…".format(
                            names=", ".join(
                                "`{n}`".format(n=n) for n in unknown_names[:3])),
                    ),
                }
            )
            try:
                name_repair = lookup_unknown_names(
                    unknown_names,
                    project_root=project_root,
                    lean_env_path=options.get("lean_env_path", ""),
                    language=lang,
                )
            except Exception as exc:  # noqa: BLE001 —— 查证失败不影响修复轮
                log("未知定理名查证异常：{err}".format(err=exc))
                name_repair = None
            if name_repair is not None:
                name_repair_result = name_repair.get("result") or {}
                repair_entry = {
                    "attempt": attempt,
                    "names": list(unknown_names),
                    "queries": list(name_repair.get("queries") or []),
                }
                repair_entry.update(_summarize_lookup_result(name_repair_result))
                lean_info.setdefault("name_repair", []).append(repair_entry)
            name_repair_section = format_name_repair_section(
                name_repair_result, unknown_names, language=lang)
        prompt = _build_fill_fix_prompt(
            errors, prepared, truncation, name_repair_section=name_repair_section,
            language=lang)
        round_query_meta = {}
        new_text, finish_reason, gen_status = _generate_fill_round(
            attempt_text, messages, prompt, options, api_key, base_url, emit,
            cancel_event, usage, current_max_tokens, project_root=project_root,
            query_meta=round_query_meta,
        )
        _record_query_meta(lean_info, round_query_meta, generation="repair",
                           attempt=attempt + 1)
        if gen_status == "cancelled":
            lean_info["_cancelled"] = True
            lean_info["_final_text"] = attempt_text + ROUND_SEPARATOR + new_text
            return lean_info
        if gen_status == "error":
            break
        if not new_text.strip():
            emit({"event": "status", "text": tr(
                "修复回答为空，停止自动尝试",
                "The repair answer was empty; stopping automatic attempts",
            )})
            break
        attempt_text = new_text
        truncation = detect_output_truncation(
            attempt_text, finish_reason, language=lang)
        _mark_truncated(lean_info, truncation)

    # 3) 3 次尝试结束：成功 → 逐洞机械判定；失败 → 整体回退为原始文件
    if success and last_prepared is not None:
        return _finish_fill_success(
            lean_info, mechanical_info, last_prepared, attempt_text, original_content,
            env, options, project_root, emit, cancel_event, is_mathlib, language=lang,
        )
    reason = tr(
        "3 次编译尝试内仍未通过 Lean 校验",
        "Lean verification still did not pass within 3 compilation attempts",
    )
    last_round = (lean_info.get("rounds") or [{}])[-1]
    if last_round.get("generation_only"):
        reason = tr(
            "模型没有在 3 次尝试内给出可校验的 Lean 代码块",
            "The model did not provide a verifiable Lean code block within 3 attempts",
        )
    elif truncation.get("truncated"):
        reason = tr(
            "模型输出被截断（{reasons}）且 3 次尝试内未通过 Lean 校验".format(
                reasons=truncation_reason_text(truncation, language=lang)),
            "The model output was truncated ({reasons}) and did not pass Lean "
            "verification within 3 attempts".format(
                reasons=truncation_reason_text(truncation, language=lang)),
        )
    elif lean_info.get("checked") and not lean_info.get("final_ok"):
        reason = tr(
            "3 次编译尝试内仍有 Lean error",
            "Lean errors remain after 3 compilation attempts",
        )
    emit({"event": "status", "text": tr(
        "自动补全未通过：{reason}，正在整体回退为原始文件…".format(reason=reason),
        "Automatic completion did not pass: {reason}; reverting to the original "
        "file…".format(reason=reason),
    )})
    return _fallback_to_original(
        lean_info, mechanical_info, original_content, emit, options, project_root,
        env, reason, cancel_event, language=lang,
    )


def _finish_fill_success(lean_info, mechanical_info, prepared, latest_text,
                         original_content, env, options, project_root, emit,
                         cancel_event, is_mathlib, language="zh-CN"):
    """fill_mechanical 编译通过后的收尾：逐洞 10 行判定 + 必要回退 + 重建最终文本。

    v0.9：`language=en` 时机械判定说明、状态文案与最终回答说明为英文。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    final_code = prepared["code"]
    evaluation = {
        "filled": [],
        "reverted": [],
        "final_code": final_code,
        "holes_filled": 0,
        "revert_count": 0,
        "unrecoverable": False,
        "note": "",
    }
    if original_content.strip():
        evaluation = mechanical.analyze_mechanical_completion(
            original_content, final_code, max_added_lines=MAX_MECHANICAL_HOLE_LINES,
            language=lang,
        )
        if evaluation.get("unrecoverable"):
            emit({"event": "status", "text": tr(
                "无法逐洞判定机械性，整体回退为原始文件…",
                "Cannot determine mechanical status hole by hole; reverting to "
                "the original file…",
            )})
            return _fallback_to_original(
                lean_info, mechanical_info, original_content, emit, options,
                project_root, env,
                str(evaluation.get("note") or tr(
                    "无法逐洞判定机械性",
                    "Cannot determine mechanical status hole by hole",
                )),
                cancel_event, language=lang,
            )

    if not original_content.strip():
        evaluation["note"] = tr(
            "没有当前文件内容，无法逐洞判定机械性（按编译结果返回）",
            "No current file content; cannot judge mechanicality hole by hole "
            "(returning the compile result)",
        )

    mechanical_info["filled"] = list(evaluation.get("filled") or [])
    mechanical_info["reverted"] = list(evaluation.get("reverted") or [])
    mechanical_info["note"] = str(evaluation.get("note") or "")
    final_code = str(evaluation.get("final_code") or final_code)

    if evaluation.get("revert_count"):
        # 协议 §15.2 第 3 条：回退该声明为原始 sorry 后需要重新跑一次 Lean 校验
        emit(
            {
                "event": "status",
                "text": tr(
                    "检测到 {count} 个声明不属于机械步骤（单洞超过 {max_lines} 行），"
                    "已回退为原始 sorry，正在重新用 Lean 校验…".format(
                        count=int(evaluation.get("revert_count") or 0),
                        max_lines=MAX_MECHANICAL_HOLE_LINES),
                    "Detected {count} declaration(s) that are not mechanical steps "
                    "(a hole exceeded {max_lines} lines); reverted them to the "
                    "original sorry and re-checking with Lean…".format(
                        count=int(evaluation.get("revert_count") or 0),
                        max_lines=MAX_MECHANICAL_HOLE_LINES),
                ),
            }
        )
        check = lean_runner.check_code(
            final_code,
            project_root=project_root,
            env=env,
            timeout_s=LEAN_TIMEOUT_S,
            cancel_event=cancel_event,
        )
        if cancel_event is not None and cancel_event.is_set():
            lean_info["_cancelled"] = True
            lean_info["_final_text"] = latest_text
            return lean_info
        lean_info["checked"] = bool(check.get("checked"))
        lean_info["check_target"] = CHECK_TARGET_FULL_FILE
        lean_info["block_index"] = -1
        _record_lean_round(
            lean_info, check, False, CHECK_TARGET_FULL_FILE, -1, None,
            truncated=False, finish_reason="",
            extra={"mechanical_revert": True},
        )
        lean_info["final_ok"] = bool(check.get("ok"))
        if not check.get("ok"):
            errors = check.get("errors") or []
            reason = tr(
                "回退非机械声明后重新校验仍未通过（{count} 个 error）".format(
                    count=len(errors)),
                "Re-check still failed after reverting non-mechanical declarations "
                "({count} error(s))".format(count=len(errors)),
            )
            emit({"event": "status", "text": reason + tr(
                "，整体回退为原始文件…", "; reverting to the original file…")})
            return _fallback_to_original(
                lean_info, mechanical_info, original_content, emit, options,
                project_root, env, reason, cancel_event, language=lang,
            )
        emit({"event": "status", "text": tr(
            "回退后 Lean 校验通过（只允许 sorry warning）",
            "Lean check passed after reverting (only sorry warnings allowed)",
        )})
    else:
        lean_info["final_ok"] = True

    final_text = _build_fill_success_text(
        latest_text, evaluation, mechanical_info, language=lang)
    lean_info["_final_text"] = final_text
    if not lean_info.get("toolchain"):
        lean_info.pop("toolchain", None)
    return lean_info


def _fallback_to_original(lean_info, mechanical_info, original_content, emit, options,
                          project_root, env, reason, cancel_event, language="zh-CN"):
    """fill_mechanical 失败兜底：整体回退为原始文件，并重新校验原文件状态。

    协议 §15.2 第 2 条：3 次仍失败 → 全部回退为原始 `sorry` 文件并说明，
    不得输出不通过编译的代码。这里会给原始文件重新跑一次 Lean 校验
    （只有 warning 时 final_ok=true），确保 done.lean.checked 真实。
    v0.9：`language=en` 时 note / 状态 / 最终回答为英文（默认中文不变）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    mechanical_info["fallback"] = True
    mechanical_info["note"] = tr(
        "{reason}；已整体回退为原始文件（保留原 sorry）".format(reason=reason),
        "{reason}; reverted entirely to the original file (original sorry kept)".format(
            reason=reason),
    )
    lean_info["mechanical"] = mechanical_info
    lean_info["fallback_reason"] = str(reason)
    original = str(original_content or "")
    if not original.strip():
        lean_info["checked"] = False
        lean_info["final_ok"] = False
        lean_info["_final_text"] = tr(
            "> {reason}，且当前没有可供回退的原始文件内容；"
            "为避免输出未通过编译的代码，本次不提供代码结果。".format(reason=reason),
            "> {reason}, and there is no original file content to fall back to; to "
            "avoid outputting code that fails to compile, no code result is "
            "provided this time.".format(reason=reason),
        )
        return lean_info

    emit({"event": "status", "text": tr(
        "已整体回退为原始文件，正在用 Lean 确认原文件状态…",
        "Reverted entirely to the original file; checking the original file's "
        "status with Lean…",
    )})
    if env is not None and env.get("kind") is not None:
        check = lean_runner.check_code(
            original,
            project_root=project_root,
            env=env,
            timeout_s=LEAN_TIMEOUT_S,
            cancel_event=cancel_event,
        )
        lean_info["checked"] = bool(check.get("checked"))
        lean_info["env"] = check.get("env") or env.get("path", "")
        lean_info["toolchain"] = check.get("toolchain") or env.get("toolchain", "")
        lean_info["check_target"] = CHECK_TARGET_FULL_FILE
        lean_info["block_index"] = -1
        _record_lean_round(
            lean_info, check, False, CHECK_TARGET_FULL_FILE, -1, None,
            truncated=False, finish_reason="",
            extra={"original_file_fallback": True},
        )
        lean_info["final_ok"] = bool(check.get("ok"))
        if not check.get("ok"):
            errors = check.get("errors") or []
            mechanical_info["note"] += tr(
                "；原始文件本身也未通过 Lean 校验（{count} 个 error）".format(
                    count=len(errors)),
                "; the original file itself also failed Lean verification ({count} "
                "error(s))".format(count=len(errors)),
            )
    else:
        lean_info["checked"] = False
        lean_info["final_ok"] = False
        mechanical_info["note"] += tr(
            "；未找到 Lean 环境，无法确认原始文件的编译状态",
            "; Lean environment not found; cannot confirm the original file's "
            "compilation status",
        )

    lean_info["_final_text"] = _build_fill_fallback_text(
        reason, original, language=lang)
    if not lean_info.get("toolchain"):
        lean_info.pop("toolchain", None)
    return lean_info


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _config_error_message(message, language):
    """把 config.ConfigError 的中文文案在英文模式下映射为英文（默认中文原样）。"""
    text = str(message or "")
    if not i18n.is_english(language):
        return text
    if "自定义平台必须填写 Base URL" in text:
        return (
            "A custom provider requires a Base URL: enter the OpenAI-compatible "
            "endpoint in Settings (e.g. https://api.example.com/v1)."
        )
    if "Base URL 为空" in text:
        return "Base URL is empty; please check your settings."
    return text


def run_chat(payload, emit, cancel_event, project_root, prompts_dir=""):
    """处理一次 chat 请求（v0.8：三个功能 + mathlib-query 工具循环 + 多平台）。

    参数：
    - `payload`：协议 §4.3 的 payload（mode / text / history / context / options）；
    - `emit`：事件输出回调，接收 `{"event": ...}` 字典（server 负责补 id/type）；
    - `cancel_event`：`threading.Event`，由 server 在收到 cancel 时置位；
    - `project_root` / `prompts_dir`：项目根目录与提示词目录。

    v0.5（协议 §17.3）：`options.prompt_append` 的三段附加规则在加载内置提示词后
    追加到系统提示词 / 对应模式提示词末尾（见 prompts.load_prompts），空追加时
    行为与 v0.4 完全一致；done 不新增字段。

    v0.6：
    - 上下文选区优先（协议 §18.1）：由 build_user_message 处理；`full_file_content`
      仅用于本地校验/回填；旧 `useContext` 字段忽略；
    - Codex 订阅平台（协议 §18.2）：provider=codex 不解析/不要求 API Key 与
      Base URL，`options.codex_path` 与 `project_root` 透传给 llm_client；
      model 缺省为 `default`（CLI 自动选择）；done 带 provider/model。

    v0.8（协议 §20）：
    - 首轮生成走 `generate_with_mathlib_queries` 工具循环（mathlib-query 块 →
      本地 #check + Loogle → 回填结果 → 继续生成；每次生成最多 2 轮查证）；
    - `mathlib_lookup`（定理名称查询）模式：工具循环后直接 done，不跑 Lean 校验，
      done.lean.checked=false，带 provider/model；
    - fill_mechanical：首轮/每个修复轮都走工具循环；编译失败含未知定理名时自动
      查证并把【定理名查证结果】附到修复 prompt（仍 3 次编译尝试上限）；
    - explain_error：工具循环后直接 done（不跑 Lean）；
    - `done.lean` 可带 `query_rounds` / `mathlib_lookups`（查证摘要）等可选字段。

    v0.9（协议 §21.3）：
    - `options.language`（默认 zh-CN；en / en-US / english → en）：en 时从
      `prompts/en/` 加载英文提示词（缺失回退中文并 warning）、使用英文标签、
      英文用户可见/模型可见说明文本；start / done 带 `language`；
    - 默认 zh-CN 的文案与 v0.8 逐字节一致（仅新增语言分支/字段）。

    本函数不抛异常：所有失败都转成协议规定的 error 事件。
    """
    started = time.monotonic()
    payload = payload if isinstance(payload, dict) else {}
    mode_id = modes.normalize_mode(payload.get("mode"))
    user_text = payload.get("text")
    if user_text is None:
        user_text = ""
    user_text = str(user_text)
    usage = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "reasoning_tokens": 0,
    }

    options = normalize_options(payload.get("options"))
    language = options["language"]

    def tr(zh, en):
        return i18n.tr(language, zh, en)

    if not user_text.strip():
        emit({"event": "error", "message": tr(
            "用户输入为空，请输入问题或 Lean 代码。",
            "The input is empty. Please enter a question or Lean code.",
        ), "code": "bad_request"})
        return

    provider_id = options["provider"]

    # 1) 提示词（每次请求热加载；每种功能一个顶层提示词文件；en → prompts/en/）
    try:
        prompt_data = prompts.load_prompts(
            project_root=project_root,
            prompts_dir=prompts_dir,
            mode=mode_id,
            system_prompt_path_custom=options["system_prompt_path"],
            prompt_append=options["prompt_append"],
            language=language,
        )
    except prompts.PromptError as exc:
        emit({"event": "error", "message": str(exc), "code": "prompt"})
        return
    for warning in prompt_data.get("warnings") or []:
        log(warning)

    # 2) 按平台解析 API Key / Base URL / 模型（协议 §16.1 / §16.2 / §18.2）
    if providers.is_codex(provider_id):
        # v0.6 Codex 订阅平台：走本机 Codex CLI 的 ChatGPT 登录，**不需要 API Key /
        # Base URL**，也不读取 .env / 环境变量里的任何 Key（避免误用 API 计费）。
        api_key = ""
        base_url = ""
    else:
        try:
            api_key = config.resolve_api_key(
                project_root, options["api_key"], provider_id
            )
            base_url = config.resolve_base_url(
                project_root, options["base_url"], provider_id
            )
        except config.ConfigError as exc:
            emit({"event": "error", "message": _config_error_message(
                exc.message, language), "code": "bad_request"})
            return
        if not api_key:
            provider_label = providers.provider_label(provider_id)
            env_names = " / ".join(
                providers.provider_env_names(provider_id)
            ) or providers.GLOBAL_API_KEY_ENV
            emit(
                {
                    "event": "error",
                    "message": tr(
                        "未配置 {label} API Key：请在面板中填写，或在 .env / 环境变量 {env} 中配置。".format(
                            label=provider_label, env=env_names),
                        "No {label} API key is configured. Enter it in Settings, or "
                        "configure {env} in .env / environment variables.".format(
                            label=provider_label, env=env_names),
                    ),
                    "code": "auth",
                }
            )
            return
    options["model"] = config.resolve_model(options["model"], provider_id)
    if not options["model"]:
        emit(
            {
                "event": "error",
                "message": tr(
                    "未选择模型：请先在模型下拉框中选择 {label} 的模型。".format(
                        label=providers.provider_label(provider_id)),
                    "No model is selected. Please choose a {label} model in the "
                    "model dropdown first.".format(
                        label=providers.provider_label(provider_id)),
                ),
                "code": "bad_request",
            }
        )
        return
    done_meta = {
        "provider": provider_id,
        "model": options["model"],
        "language": language,
    }

    messages = build_messages(
        prompt_data, payload.get("history"), user_text, payload.get("context"),
        options["max_history_turns"], language=language,
    )

    emit(
        {
            "event": "start",
            "mode": mode_id,
            "model": options["model"],
            "provider": provider_id,
            "language": language,
        }
    )
    if cancel_event is not None and cancel_event.is_set():
        _emit_done(emit, "", _base_lean(), usage, started, cancelled=True, extra=done_meta)
        return

    # 3) 首轮生成：v0.8 工具循环（mathlib-query → 查证 → 回填 → 继续生成）
    generation_meta = {}
    try:
        tool_result = generate_with_mathlib_queries(
            messages, options, api_key, base_url, emit, cancel_event, usage,
            generation_meta, project_root=project_root,
        )
    except llm_client.RequestCancelled:
        _emit_done(emit, "", _base_lean(), usage, started, cancelled=True, extra=done_meta)
        return
    except llm_client.LLMError as exc:
        log("生成失败：{msg}".format(msg=exc.message))
        emit({"event": "error", "message": exc.message, "code": exc.code})
        return

    final_text = tool_result.get("text") or ""
    if tool_result.get("cancelled"):
        _emit_done(emit, final_text, _attach_query_meta(_base_lean(), generation_meta),
                   usage, started, cancelled=True, extra=done_meta)
        return
    if tool_result.get("error"):
        log("工具循环结束但未得到最终回答：{msg}".format(msg=tool_result["error"]))
        emit({"event": "error", "message": tool_result["error"],
              "code": tool_result.get("error_code") or "api"})
        return

    if not final_text.strip() and options["thinking"] != "disabled":
        # 推理型模型在 max_tokens 较小、思考过程较长时可能只产生 reasoning_content，
        # 正文为空：自动关闭思考重试一次（协议外的防御性处理，不影响正常路径）。
        log("模型正文为空（可能被 reasoning token 耗尽），关闭思考模式重试一次")
        emit(
            {
                "event": "status",
                "text": tr(
                    "模型只返回了思考内容（正文为空），正在关闭思考模式重试…",
                    "The model returned only reasoning content (empty answer); "
                    "retrying with thinking disabled…",
                ),
            }
        )
        retry_options = dict(options)
        retry_options["thinking"] = "disabled"
        retry_meta = {}
        retry_result = None
        try:
            retry_result = generate_with_mathlib_queries(
                messages, retry_options, api_key, base_url, emit, cancel_event, usage,
                retry_meta, project_root=project_root,
            )
        except llm_client.RequestCancelled:
            _emit_done(emit, "", _base_lean(), usage, started,
                       cancelled=True, extra=done_meta)
            return
        except llm_client.LLMError as exc:
            log("关闭思考重试失败：{msg}".format(msg=exc.message))
        if retry_result is not None:
            if retry_result.get("cancelled"):
                _emit_done(emit, retry_result.get("text") or "", _base_lean(), usage,
                           started, cancelled=True, extra=done_meta)
                return
            if retry_result.get("error"):
                emit({"event": "error", "message": retry_result["error"],
                      "code": retry_result.get("error_code") or "api"})
                return
            final_text = retry_result.get("text") or ""
            generation_meta = retry_meta
    if not final_text.strip():
        log("模型未返回正文内容（可能是 max_tokens 上限耗尽）")
        emit(
            {
                "event": "error",
                "message": tr(
                    "模型没有返回正文内容（可能触发了 max_tokens 上限或请求被截断），"
                    "请重试，或在设置中调大 max_tokens。",
                    "The model returned no answer text (it may have hit the "
                    "max_tokens limit or the request was truncated). Please retry, "
                    "or increase max_tokens in Settings.",
                ),
                "code": "api",
            }
        )
        return

    if cancel_event is not None and cancel_event.is_set():
        _emit_done(emit, final_text, _attach_query_meta(_base_lean(), generation_meta),
                   usage, started, cancelled=True, extra=done_meta)
        return

    # 4) 按模式分流：explain / mathlib_lookup 不校验；fill 强制 3 次编译尝试
    if mode_id == modes.EXPLAIN_ERROR:
        lean_info = explain_lean_info(
            final_text, generation_meta.get("finish_reason", ""), language=language)
        _attach_query_meta(lean_info, generation_meta)
        _emit_done(emit, final_text, lean_info, usage, started, cancelled=False, extra=done_meta)
        return

    if mode_id == modes.MATHLIB_LOOKUP:
        # v0.8（协议 §20.3）：定理名称查询不跑 Lean 校验，done.lean.checked=false
        lean_info = mathlib_lookup_lean_info(
            final_text, generation_meta.get("finish_reason", ""), language=language)
        _attach_query_meta(lean_info, generation_meta)
        _emit_done(emit, final_text, lean_info, usage, started, cancelled=False, extra=done_meta)
        return

    lean_info = _run_fill_mechanical(
        final_text,
        messages,
        options,
        api_key,
        base_url,
        emit,
        cancel_event,
        usage,
        project_root,
        context=payload.get("context"),
        first_finish_reason=generation_meta.get("finish_reason", ""),
        first_meta=generation_meta,
        language=language,
    )
    final_text = lean_info.pop("_final_text", final_text)
    cancelled = bool(lean_info.pop("_cancelled", False))
    _emit_done(emit, final_text, lean_info, usage, started, cancelled=cancelled, extra=done_meta)
