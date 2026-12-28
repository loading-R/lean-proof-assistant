#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提示词加载与占位符渲染（v0.9：三功能 + 语言选择 + v0.5 提示词追加）。

对应 PROTOCOL.md §15.4 / §17.3 / §20.3 / §21.3：
- 每次 chat 请求都重新读盘（用户改提示词立即生效，不做缓存）；
- 中文（默认，language="zh-CN"）：`prompts/system_prompt.md` + 三个顶层模式文件
  `prompts/{fill_mechanical,explain_error,mathlib_lookup}.md`；
- 英文（language="en"，含 en-US / english 等别名）：从 `prompts/en/` 读取
  `prompts/en/system_prompt.md` 与 `prompts/en/<mode>.md`；英文文件缺失或不可读时
  **回退到对应的中文文件**并记 warning（不中断请求）；若中文回退也不可用则抛
  `PromptError`；`{{mode_label}}` / 模式消息前缀使用英文标签
  （Fill Mechanical Steps / Explain Lean Error / Look Up Theorems）；
- 只支持占位符：`{{mode_label}}`、`{{mode_id}}`、`{{today}}`；
  未知占位符原样保留（不再有 `{{coach_level}}` / `{{coach_policy}}`）；
- 支持自定义系统提示词路径（chat options.system_prompt_path），读不到时
  回退默认文件并向 stderr 记 warning（英文模式下回退英文默认，再回退中文）；
  自定义内容仍完整替换通用系统提示词；
- v0.5 提示词追加（chat options.prompt_append，协议 §17.3）：
    `general` → 追加到系统提示词末尾（system_prompt_path 完整替换时也追加）；
    `fill_mechanical` / `explain_error` → 追加到对应模式提示词末尾；
    v0.8 未新增 mathlib_lookup 追加键（协议 §17.3 仍为三段；该模式追加为空）；
    英文模式使用英文小标题；
  缺省 / 非字符串 / 空串忽略，未知键忽略，单段上限 20000 字符（超出截断并
  stderr 警告）；追加文本用清晰标题分隔，**不覆盖/不删除内置规则**，
  空追加时输出与之前版本完全一致；
- 缺文件时抛 `PromptError`，错误信息里带明确路径（默认中文；英文模式英文）。

只依赖标准库与项目内模块（modes / i18n），兼容 Python 3.9+。
"""

import datetime
import os
import re
import sys

import i18n
import modes

DEFAULT_SYSTEM_FILE = "system_prompt.md"

# 英文提示词子目录（`prompts/en/`，协议 §21.3）
ENGLISH_PROMPTS_SUBDIR = "en"

# 协议 §15.4 只保留的三个占位符
KNOWN_PLACEHOLDERS = ("mode_label", "mode_id", "today")

# v0.5（协议 §17.3）：提示词追加。
# 三段追加文本互不影响：general → 系统提示词末尾；fill_mechanical /
# explain_error → 对应模式提示词末尾。缺省 / 非字符串 / 空串忽略，单段上限
# 20000 字符（超出截断并写 stderr 警告），不覆盖/不删除内置规则。
# v0.8：协议 §20 未新增 mathlib_lookup 追加键（PROMPT_DESIGN 同步说明）；
# load_prompts 用 appends.get(mode_id, "") 读第三模式 → 空串，不报错。
PROMPT_APPEND_MAX_CHARS = 20000
PROMPT_APPEND_KEYS = ("general", "fill_mechanical", "explain_error")
PROMPT_APPEND_HEADING = "## 用户附加要求（追加于内置提示词之后，仍然有效）"
# v0.9（协议 §21.3）：英文模式使用英文追加标题（默认中文标题保持不变）
PROMPT_APPEND_HEADING_EN = (
    "## User-Added Requirements (appended after the built-in prompt; still in effect)"
)
# 协议 §17.3 的 chat options 是 snake_case；同时容忍 VS Code 设置里的
# camelCase 写法（fillMechanical / explainError）作为兼容别名，规范键优先。
PROMPT_APPEND_ALIASES = {
    "fillMechanical": "fill_mechanical",
    "explainError": "explain_error",
}

# 形如 {{name}} / {{ name }} 的占位符
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class PromptError(Exception):
    """提示词文件缺失/不可读，错误信息可直接返回给用户（默认中文 + 路径）。"""


def log_warning(message):
    """把警告写到 stderr（协议要求人类可读日志走 stderr，前缀 [python]）。"""
    sys.stderr.write("[python] 警告：" + str(message) + "\n")
    sys.stderr.flush()


def resolve_prompts_dir(project_root, prompts_dir=""):
    """解析提示词基础目录：显式参数优先，否则 `<project-root>/prompts`。"""
    if prompts_dir and str(prompts_dir).strip():
        return os.path.abspath(str(prompts_dir).strip())
    return os.path.abspath(os.path.join(project_root, "prompts"))


def prompts_dir_for_language(project_root, prompts_dir="", language="zh-CN"):
    """按语言解析实际读取的提示词目录。

    zh-CN（默认）→ 基础目录；en → 基础目录下的 `en/` 子目录（协议 §21.3）。
    """
    base = resolve_prompts_dir(project_root, prompts_dir)
    if i18n.is_english(language):
        return os.path.join(base, ENGLISH_PROMPTS_SUBDIR)
    return base


def system_prompt_path(project_root, prompts_dir="", language="zh-CN"):
    """默认系统提示词文件绝对路径（按语言；zh 行为与 v0.8 一致）。"""
    return os.path.join(
        prompts_dir_for_language(project_root, prompts_dir, language),
        DEFAULT_SYSTEM_FILE,
    )


def mode_prompt_path(project_root, prompts_dir, mode, language="zh-CN"):
    """指定模式的提示词文件绝对路径（顶层文件，如 fill_mechanical.md）。"""
    mode_id = modes.normalize_mode(mode)
    return os.path.join(
        prompts_dir_for_language(project_root, prompts_dir, language),
        mode_id + ".md",
    )


def missing_prompt_files(project_root, prompts_dir="", language="zh-CN"):
    """检查协议要求的全部提示词文件（按 language），返回缺失文件绝对路径列表。

    - zh-CN（默认）：4 个中文文件（system + 3 模式），与 v0.8 一致；
    - en：4 个英文文件（`prompts/en/` 下）；注意 `--check` 的全局 `prompts_ok`
      仍按默认中文检查（英文缺失时请求会自动回退中文并 warning，不会崩）。
    """
    lang = i18n.normalize_language(language)
    missing = []
    default_system = system_prompt_path(project_root, prompts_dir, lang)
    if not os.path.isfile(default_system):
        missing.append(default_system)
    for mode_id in modes.MODE_ORDER:
        path = mode_prompt_path(project_root, prompts_dir, mode_id, lang)
        if not os.path.isfile(path):
            missing.append(path)
    return missing


def _read_text(path):
    """读取 UTF-8 文本（兼容 BOM）；失败抛 OSError。"""
    with open(path, "r", encoding="utf-8-sig") as fp:
        return fp.read()


def render_template(template, variables):
    """替换 `{{name}}` 占位符；未知占位符保持原样（协议 §15.4）。"""
    if not template:
        return ""

    def replace(match):
        name = match.group(1)
        if name in variables and variables[name] is not None:
            return str(variables[name])
        return match.group(0)  # 未知占位符原样保留

    return _PLACEHOLDER_RE.sub(replace, template)


def build_variables(mode, today=None, language="zh-CN"):
    """构造提示词模板变量：只含 {{mode_label}} / {{mode_id}} / {{today}}。

    v0.9：`{{mode_label}}` 按 language 取中文或英文标签（默认中文）。
    """
    mode_id = modes.normalize_mode(mode)
    day = today or datetime.date.today().isoformat()
    return {
        "mode_label": modes.mode_label(mode_id, language=language),
        "mode_id": mode_id,
        "today": day,
    }


# ---------------------------------------------------------------------------
# v0.5：提示词追加（协议 §17.3）
# ---------------------------------------------------------------------------


def _sanitize_append_text(key, value):
    """规范化单段追加文本（纯函数 + 超长时 stderr 警告）。

    只接受字符串；非字符串 / 空串 / 纯空白视为未提供（返回空串）；
    超过 `PROMPT_APPEND_MAX_CHARS` 时截断并写 stderr `[python]` 警告。
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    if len(text) > PROMPT_APPEND_MAX_CHARS:
        log_warning(
            "提示词追加（{key}）超过 {limit} 字符上限（实际 {size} 字符），已截断".format(
                key=key, limit=PROMPT_APPEND_MAX_CHARS, size=len(text)
            )
        )
        text = text[:PROMPT_APPEND_MAX_CHARS]
    return text


def normalize_prompt_append(raw_append):
    """把 `options.prompt_append` 规范化为固定的三段字符串（协议 §17.3）。

    返回 `{"general": str, "fill_mechanical": str, "explain_error": str}`：
    - 非字典（缺省 / None / 其它类型）→ 三段全为空串；
    - 键名未知 → 忽略；camelCase 别名（fillMechanical / explainError）可用，
      规范 snake_case 键优先；
    - 值非字符串 / 空串 / 纯空白 → 忽略（空串）；
    - 单段超长 → 截断到 20000 字符并写 stderr 警告（三段各自独立）。
    """
    normalized = {key: "" for key in PROMPT_APPEND_KEYS}
    if not isinstance(raw_append, dict):
        return normalized
    for key in PROMPT_APPEND_KEYS:
        if key in raw_append:
            normalized[key] = _sanitize_append_text(key, raw_append.get(key))
    for alias, key in PROMPT_APPEND_ALIASES.items():
        # 规范键已出现时以规范键为准（即使它的值是空串，也不被别名顶替）
        if alias in raw_append and key not in raw_append:
            normalized[key] = _sanitize_append_text(key, raw_append.get(alias))
    return normalized


def append_prompt_section(base_text, addition, heading=None):
    """在提示词末尾追加“用户附加要求”块（协议 §17.3）。

    - `addition` 为空 → **原样返回** `base_text`（空追加与 v0.4 输出完全一致）；
    - 否则保留内置提示词全文，用清晰标题分隔后追加用户文本
      （默认中文标题；v0.9 英文模式可传英文 heading）；
    - 追加文本是纯文本，不再做占位符替换（用户写 `{{today}}` 原样保留）。
    """
    base = "" if base_text is None else str(base_text)
    addition = "" if addition is None else str(addition).strip()
    if not addition:
        return base
    title = PROMPT_APPEND_HEADING if heading is None else str(heading)
    block = title + "\n" + addition
    if not base.strip():
        return block + "\n"
    return base.rstrip() + "\n\n" + block + "\n"


def load_prompts(project_root, prompts_dir="", mode=modes.DEFAULT_MODE,
                 system_prompt_path_custom="", prompt_append=None,
                 language="zh-CN"):
    """加载并渲染本次请求所需的提示词（每次调用都重新读盘）。

    `language`：默认 zh-CN；en 时从 `prompts/en/` 读 system + 模式文件，
    缺失的英文文件回退到对应中文文件并 warning（协议 §21.3）。

    `prompt_append` 为协议 §17.3 的 `options.prompt_append`（可为 None）：
    `general` 追加到系统提示词末尾（自定义 system_prompt_path 完整替换时也追加），
    `fill_mechanical` / `explain_error` 追加到对应模式提示词末尾；空追加不改变文本。

    返回：
    ```
    {
      "system": "渲染后的系统提示词（+ general 追加块）",
      "language": "zh-CN" | "en",
      "mode": "带“当前模式：...”/“Current mode: ...”前缀的渲染后功能提示词（+ 对应模式追加块）",
      "system_path": 实际使用的系统提示词路径,
      "mode_path": 实际使用的功能提示词路径,
      "warnings": [警告文本],
      "variables": 模板变量,
      "prompt_append": 规范化后的三段追加文本,
    }
    ```
    系统提示词文件缺失时抛 PromptError（带路径）；功能提示词缺失时同样抛 PromptError。
    英文文件缺失但中文回退可用时不抛错，只在 warnings 里记回退说明。
    """
    lang = i18n.normalize_language(language)
    en_mode = lang == i18n.ENGLISH_LANGUAGE
    zh_dir = resolve_prompts_dir(project_root, prompts_dir)
    target_dir = prompts_dir_for_language(project_root, prompts_dir, lang)
    mode_id = modes.normalize_mode(mode)
    variables = build_variables(mode_id, language=lang)
    warnings = []

    def _warn(message):
        warnings.append(message)
        log_warning(message)

    default_system = os.path.join(target_dir, DEFAULT_SYSTEM_FILE)
    used_system = default_system
    system_template = None
    custom = (system_prompt_path_custom or "").strip()
    if custom:
        custom_abs = os.path.abspath(os.path.expanduser(custom))
        try:
            system_template = _read_text(custom_abs)
            used_system = custom_abs
        except (OSError, UnicodeDecodeError) as exc:
            warning = i18n.tr(
                lang,
                "自定义系统提示词无法读取（{path}：{err}），已回退默认提示词".format(
                    path=custom_abs, err=exc
                ),
                "Custom system prompt could not be read ({path}: {err}); "
                "falling back to the default prompt".format(path=custom_abs, err=exc),
            )
            _warn(warning)
    if system_template is None:
        try:
            system_template = _read_text(default_system)
            used_system = default_system
        except (OSError, UnicodeDecodeError) as exc:
            if en_mode:
                zh_system = os.path.join(zh_dir, DEFAULT_SYSTEM_FILE)
                try:
                    system_template = _read_text(zh_system)
                    used_system = zh_system
                except (OSError, UnicodeDecodeError) as zh_exc:
                    raise PromptError(
                        "System prompt file is missing or unreadable: {path} ({err}); "
                        "the Chinese fallback is also unavailable: {zh_path} ({zh_err})".format(
                            path=default_system, err=exc,
                            zh_path=zh_system, zh_err=zh_exc,
                        )
                    )
                else:
                    _warn(
                        "English system prompt is missing or unreadable ({path}: {err}); "
                        "falling back to the Chinese prompt ({zh_path})".format(
                            path=default_system, err=exc, zh_path=zh_system
                        )
                    )
            else:
                raise PromptError(
                    "系统提示词文件缺失或不可读：{path}（{err}）".format(
                        path=default_system, err=exc
                    )
                )

    mode_filename = modes.mode_prompt_filename(mode_id)
    mode_path = os.path.join(target_dir, mode_filename)
    used_mode_path = mode_path
    try:
        mode_template = _read_text(mode_path)
    except (OSError, UnicodeDecodeError) as exc:
        if en_mode:
            zh_mode_path = os.path.join(zh_dir, mode_filename)
            try:
                mode_template = _read_text(zh_mode_path)
                used_mode_path = zh_mode_path
            except (OSError, UnicodeDecodeError) as zh_exc:
                raise PromptError(
                    "Mode prompt file is missing or unreadable: {path} "
                    "(mode={mode}, {err}); the Chinese fallback is also unavailable: "
                    "{zh_path} ({zh_err})".format(
                        path=mode_path, mode=mode_id, err=exc,
                        zh_path=zh_mode_path, zh_err=zh_exc,
                    )
                )
            else:
                _warn(
                    "English mode prompt is missing or unreadable ({path}: {err}); "
                    "falling back to the Chinese prompt ({zh_path})".format(
                        path=mode_path, err=exc, zh_path=zh_mode_path
                    )
                )
        else:
            raise PromptError(
                "功能提示词文件缺失或不可读：{path}（mode={mode}，{err}）".format(
                    path=mode_path, mode=mode_id, err=exc
                )
            )

    system_text = render_template(system_template, variables)
    mode_text = render_template(mode_template, variables)
    # 沿用协议 §6 的第二条 system 消息前缀，便于模型与日志定位；英文模式用英文前缀
    mode_label = modes.mode_label(mode_id, language=lang)
    if en_mode:
        mode_prefix = "Current mode: {label} ({mode})".format(
            label=mode_label, mode=mode_id
        )
    else:
        mode_prefix = "当前模式：{label}（{mode}）".format(
            label=mode_label, mode=mode_id
        )
    mode_message = mode_prefix + "\n\n" + mode_text.strip() + "\n"

    # v0.5（协议 §17.3）：用户附加要求追加在内置（或自定义替换后的）系统提示词
    # 与对应模式提示词末尾；空追加时文本与之前版本完全一致。
    appends = normalize_prompt_append(prompt_append)
    append_heading = PROMPT_APPEND_HEADING_EN if en_mode else PROMPT_APPEND_HEADING
    system_text = append_prompt_section(
        system_text, appends["general"], heading=append_heading
    )
    mode_message = append_prompt_section(
        mode_message, appends.get(mode_id, ""), heading=append_heading
    )

    return {
        "system": system_text,
        "language": lang,
        "mode": mode_message,
        "system_path": used_system,
        "mode_path": used_mode_path,
        "warnings": warnings,
        "variables": variables,
        "prompt_append": appends,
    }
