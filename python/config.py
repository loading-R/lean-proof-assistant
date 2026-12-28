#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置读取模块（v0.4 / v0.6：多平台 Key / Base URL 解析）。

职责：
- 容错解析 `<project-root>/.env`（允许 `KEY = value` 空格、引号、注释、末尾没有换行）；
- 按 PROTOCOL.md §16.1 / §16.2 解析 API Key / Base URL / 默认模型：
  - Key 优先级：请求 key → 该平台环境变量 → .env 中匹配“平台名/别名 + api/key”的键
    → 全局 `LEAN_COACH_API_KEY`；
  - Base URL 优先级：请求 base → 该平台 Base URL 环境变量 → .env 匹配 → 平台默认值
    （custom 没有默认值，空时抛中文 `ConfigError`）；
  - 旧 `.env` 的 `Deepseek_api = sk-...` 继续只用于 DeepSeek；
  - v0.6（协议 §18.2）：Codex 订阅平台（protocol=codex）使用本机 Codex CLI 的
    ChatGPT 登录，**不需要 API Key / Base URL**：解析结果恒为空串，不读取 .env，
    避免误用 API Key 计费；
- 提供 key 脱敏函数，日志中绝不打印完整 key。

只依赖标准库 + 项目内 providers 注册表，兼容 Python 3.9+。
"""

import os
import re

import providers

# 协议规定的默认值（见 PROTOCOL.md §4.3 / §16.1）
DEFAULT_PROVIDER = providers.DEFAULT_PROVIDER
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
ENV_FILE_NAME = ".env"

# API 失败时 models 请求使用的 DeepSeek 内置模型列表（v0.3 兼容；新代码用 providers）
FALLBACK_MODELS = [
    {"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash"},
    {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro"},
]

# .env 中“通用”Key 键名（没有平台前缀时兜底，如 `API_KEY = sk-...`；只作 DeepSeek 兼容）
_GENERIC_API_KEY_PATTERN = re.compile(r"(?i)^\s*(api[_-]?key|key)\s*$")
# .env 中“通用”Base URL 键名（`BASE_URL = ...`，只作 DeepSeek 兼容）
_GENERIC_BASE_URL_PATTERN = re.compile(r"(?i)^\s*(base[_-]?url|url|endpoint)\s*$")

# 键名中包含这些词才算“api/key”类配置（.env 平台匹配用）
_KEY_WORDS = re.compile(r"(?i)(api|key|token)")
# 键名中包含这些词才算“base/url”类配置
_BASE_WORDS = re.compile(r"(?i)(base|url|endpoint|host)")


class ConfigError(Exception):
    """配置错误（中文可读文案，调用方转成 error 事件 / fallback warning）。"""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _strip_inline_comment(value):
    """去掉值后面的行内注释（` # 注释`），但不破坏引号内内容。

    例如：`abc # 说明` -> `abc`；`"a # b"` -> `a # b`。
    """
    quote = None
    for i, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and i > 0 and value[i - 1] in (" ", "\t"):
            return value[:i].rstrip()
    return value


def _unquote(value):
    """去掉成对的单/双引号；不成对时原样返回。"""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        # 仅处理最常见的转义，避免过度解读
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\n", "\n")
        return inner
    return value


def parse_env_text(text):
    """把 .env 文本解析成字典（键保留原样，值已去空格/引号/行内注释）。

    - 支持 `export KEY=value`；
    - 支持 `KEY = value`（等号两边空格）；
    - 忽略空行与整行 `#` 注释；
    - 容忍 BOM 与 CRLF；
    - 键重复时以最后一次为准。
    """
    result = {}
    if not text:
        return result
    if text.startswith("\ufeff"):
        text = text[1:]
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = _strip_inline_comment(value.strip())
        value = _unquote(value.strip())
        result[key] = value
    return result


def load_env_file(path):
    """读取 .env 文件并解析；文件不存在或读取失败时返回空字典。"""
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return parse_env_text(fp.read())
    except (OSError, UnicodeDecodeError):
        return {}


def _load_project_env(project_root):
    """读取 project_root 下的 .env（解析失败时返回空字典）。"""
    try:
        root = os.path.abspath(str(project_root or ""))
    except (TypeError, ValueError):
        return {}
    return load_env_file(os.path.join(root, ENV_FILE_NAME))


def _match_env_value(env_dict, pattern):
    """在解析后的 .env 字典里按正则找第一个非空值（大小写不敏感）。"""
    for key, value in env_dict.items():
        if value and pattern.search(key):
            return value
    return ""


def _match_provider_env(env_dict, provider_id, kind="key"):
    """.env 中按“平台别名 + api/key（或 base/url）”匹配值。

    `kind` 取 `"key"` 或 `"base"`。先找“键名包含平台别名且包含 api/key
    （或 base/url）”的键；DeepSeek 再兜底通用键名（`API_KEY = ...` /
    `BASE_URL = ...`），保证 v0.3 用户的 `.env` 继续可用，同时不会把
    `OPENAI_API_KEY` 误判给 DeepSeek。
    """
    is_key = kind != "base"
    value_pattern = _KEY_WORDS if is_key else _BASE_WORDS
    aliases = providers.provider_aliases(provider_id) or [provider_id]
    for key, value in env_dict.items():
        if not value:
            continue
        lowered = key.lower()
        if not any(alias and alias in lowered for alias in aliases):
            continue
        if value_pattern.search(key):
            return value
    if provider_id == "deepseek":
        # v0.3 兼容：旧 .env 只有通用键名（`API_KEY = sk-...` / `BASE_URL = ...`）时兜底。
        # 注意不再用旧的正则 `api[_-]?key` 做子串匹配：多平台共享一个 .env 时，
        # 那样会把 `OPENAI_API_KEY` 误判成 DeepSeek 的 key。
        generic_pattern = (
            _GENERIC_API_KEY_PATTERN if is_key else _GENERIC_BASE_URL_PATTERN
        )
        generic = _match_env_value(env_dict, generic_pattern)
        if generic:
            return generic
    return ""


def mask_key(key):
    """把 key 脱敏成 `sk-ef5...` 形式，仅用于日志/调试输出。"""
    key = (key or "").strip()
    if not key:
        return ""
    if len(key) <= 6:
        return "***"
    return key[:6] + "..."


# ---------------------------------------------------------------------------
# API Key
# ---------------------------------------------------------------------------


def _provider_key_from_env(provider_id):
    """按平台环境变量顺序取第一个非空 Key。"""
    for name in providers.provider_env_names(provider_id):
        value = os.environ.get(name, "").strip()
        if value:
            return value, name
    return "", ""


def _global_key_from_env(env_dict):
    """全局兜底 `LEAN_COACH_API_KEY`（环境变量优先，其次 .env）。"""
    value = os.environ.get(providers.GLOBAL_API_KEY_ENV, "").strip()
    if value:
        return value
    return str(env_dict.get(providers.GLOBAL_API_KEY_ENV) or "").strip()


def resolve_api_key(project_root, explicit="", provider=DEFAULT_PROVIDER):
    """按 provider 解析 API Key，返回去掉首尾空白的 key；没有时返回空字符串。

    优先级（PROTOCOL.md §16.1）：
    1. 请求里的 `api_key`；
    2. 该平台环境变量（如 `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` /
       `GEMINI_API_KEY` / `GOOGLE_API_KEY`）；
    3. `<project-root>/.env` 中匹配“平台名或别名 + api/key”的键；
    4. 全局 `LEAN_COACH_API_KEY`（环境变量或 .env）。

    v0.6：Codex 订阅平台不使用 API Key（请求/环境变量/.env 里的一律忽略，返回空串）。
    """
    provider_id = providers.normalize_provider(provider)
    if not providers.requires_api_key(provider_id):
        return ""
    if explicit and str(explicit).strip():
        return str(explicit).strip()

    env_value, _name = _provider_key_from_env(provider_id)
    if env_value:
        return env_value

    env_dict = _load_project_env(project_root)
    dotenv_value = _match_provider_env(env_dict, provider_id, "key").strip()
    if dotenv_value:
        return dotenv_value

    return _global_key_from_env(env_dict)


def api_key_source(project_root, explicit="", provider=DEFAULT_PROVIDER):
    """返回 key 的来源说明，仅用于 --check / 日志调试（不输出 key 本身）。

    取值：`request` / `env` / `dotenv` / `global` / `none`。
    """
    provider_id = providers.normalize_provider(provider)
    if not providers.requires_api_key(provider_id):
        return "none"
    if explicit and str(explicit).strip():
        return "request"
    env_value, _name = _provider_key_from_env(provider_id)
    if env_value:
        return "env"
    env_dict = _load_project_env(project_root)
    if _match_provider_env(env_dict, provider_id, "key").strip():
        return "dotenv"
    if _global_key_from_env(env_dict):
        return "global"
    return "none"


# ---------------------------------------------------------------------------
# Base URL
# ---------------------------------------------------------------------------


def resolve_base_url(project_root, explicit="", provider=DEFAULT_PROVIDER):
    """按 provider 解析 Base URL，返回去掉末尾斜杠的地址。

    优先级：请求 base → 该平台 Base URL 环境变量 → .env 匹配 → 平台默认值。
    custom 平台没有默认值：为空时抛中文 `ConfigError`（PROTOCOL.md §16.1）。

    v0.6：Codex 订阅平台没有 Base URL（走本机 CLI），恒返回空串、不抛错。
    """
    provider_id = providers.normalize_provider(provider)
    if providers.provider_protocol(provider_id) == providers.PROTOCOL_CODEX:
        return ""
    base = str(explicit or "").strip()

    if not base:
        for name in providers.provider_base_url_env_names(provider_id):
            value = os.environ.get(name, "").strip()
            if value:
                base = value
                break

    if not base:
        env_dict = _load_project_env(project_root)
        base = _match_provider_env(env_dict, provider_id, "base").strip()

    if not base:
        entry = providers.get_provider(provider_id) or {}
        base = str(entry.get("default_base_url") or "").strip()

    if not base:
        if providers.requires_base_url(provider_id):
            raise ConfigError(
                "自定义平台必须填写 Base URL：请在设置中填写 OpenAI 兼容服务的地址"
                "（如 https://api.example.com/v1）。"
            )
        raise ConfigError("Base URL 为空，请检查设置。")

    return base.rstrip("/")


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------


def resolve_model(requested="", provider=DEFAULT_PROVIDER):
    """解析模型名：请求显式给出则用它；否则用平台默认模型。

    - deepseek：默认 `deepseek-flash`（v0.3 行为不变）；
    - 其它平台：默认该平台 fallback 预设的第一个模型（custom 没有预设时为空串，
      由 agent 层提示用户先选择模型）。
    - codex（v0.6）：默认 `default`（CLI 自动选择模型；`agent`/客户端不传 `-m`）。
    """
    if requested and str(requested).strip():
        return str(requested).strip()
    provider_id = providers.normalize_provider(provider)
    if provider_id == DEFAULT_PROVIDER:
        return DEFAULT_MODEL
    return providers.provider_default_model(provider_id)
