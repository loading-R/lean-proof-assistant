#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后端语言规范化与最小文案翻译（v0.9，PROTOCOL.md §21.3）。

- 默认语言 zh-CN（简体中文）；支持 en（English）；
- `normalize_language`：`zh-CN` / `zh` / `zh-Hans` 等 → `zh-CN`；
  `en` / `en-US` / `english` 等 → `en`；其他值（含 None / 空串 / 未知）→ `zh-CN`；
- `tr(language, zh, en)`：language=en（含别名）返回英文，否则返回中文；
  默认中文文案逐字节不变（v0.8 回归）；
- 本模块只做语言选择与纯文本选择，不依赖任何项目内模块，只依赖标准库，
  兼容 Python 3.9+。
"""

DEFAULT_LANGUAGE = "zh-CN"
ENGLISH_LANGUAGE = "en"
SUPPORTED_LANGUAGES = (DEFAULT_LANGUAGE, ENGLISH_LANGUAGE)

# 常见中文别名（小写、下划线统一成连字符后比较）
_ZH_ALIASES = {
    "zh", "zh-cn", "zh-hans", "zh-hans-cn", "chinese", "中文",
}
# 常见英文别名；此外 en-* / en_*（如 en-US / en-GB）也归一到 en
_EN_ALIASES = {
    "en", "en-us", "en-gb", "english",
}


def normalize_language(value):
    """把请求/设置里的语言值规范化为 `zh-CN` 或 `en`（未知值默认 zh-CN）。

    协议 §21.3：接受 `zh-CN` / `zh` / `zh-Hans` → `zh-CN`；
    `en` / `en-US` / `english` → `en`；其他默认 `zh-CN`。
    """
    if value is None:
        return DEFAULT_LANGUAGE
    text = str(value).strip().lower().replace("_", "-")
    if not text:
        return DEFAULT_LANGUAGE
    if text in _ZH_ALIASES:
        return DEFAULT_LANGUAGE
    if text in _EN_ALIASES or text.startswith("en-"):
        return ENGLISH_LANGUAGE
    return DEFAULT_LANGUAGE


def is_english(language):
    """是否为英文（接受别名，如 en-US / english）。"""
    return normalize_language(language) == ENGLISH_LANGUAGE


def tr(language, zh, en):
    """按语言选择文案：英文模式返回 en，其余（默认中文）返回 zh。"""
    return en if is_english(language) else zh
