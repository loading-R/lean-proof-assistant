#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM 平台注册表（v0.4 / v0.6，对应 PROTOCOL.md §16.1、§18.2）。

设计约定：
- **Python 是唯一数据源**：扩展 / Webview 通过 `providers` 请求拿平台清单与内置
  模型预设，前端不要硬编码平台名/默认 Base URL。
- 本模块必须保持“零项目内依赖”（只依赖标准库），以免出现
  `providers -> config -> providers` 之类的循环 import。
- 只依赖标准库，兼容 Python 3.9+。

每个平台条目的字段：
    id                 平台 id（协议值，唯一，小写）
    label              UI 显示名
    protocol           客户端协议："openai"（OpenAI 兼容）| "anthropic"（Messages API）
                       | "codex"（本机 Codex CLI / ChatGPT 订阅，v0.6）
    default_base_url   默认 Base URL（custom 为空，必须由用户填写）
    requires_base_url  Base URL 是否必填（custom=True）
    requires_key       是否需要 API Key（v0.6：codex 订阅平台为 False，其余为 True）
    models             fallback 模型预设，[{"id": ..., "name": ...}]，可为空列表
    env                该平台 API Key 的环境变量名（按顺序查找）
    env_base_url       该平台 Base URL 的环境变量名（按顺序查找）
    aliases            .env 中识别“平台名”的别名（小写，用于 Key / Base URL 匹配）
    display            给用户看的平台提示（Webview 设置区展示）
"""

DEFAULT_PROVIDER = "deepseek"

# 已知的 OpenAI / 自定义平台协议名；协议默认值统一按 "openai" 处理
PROTOCOL_OPENAI = "openai"
PROTOCOL_ANTHROPIC = "anthropic"
# v0.6（协议 §18.2）：Codex 订阅额度走本机 Codex CLI，不是 HTTP API 协议
PROTOCOL_CODEX = "codex"
_PROTOCOLS = (PROTOCOL_OPENAI, PROTOCOL_ANTHROPIC, PROTOCOL_CODEX)

# ---------------------------------------------------------------------------
# 注册表（唯一数据源；顺序即 UI 下拉顺序）
# ---------------------------------------------------------------------------
_PROVIDER_REGISTRY = [
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "protocol": PROTOCOL_OPENAI,
        "default_base_url": "https://api.deepseek.com",
        "requires_base_url": False,
        "models": [
            {"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash"},
            {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro"},
        ],
        "env": ["DEEPSEEK_API_KEY"],
        "env_base_url": ["DEEPSEEK_BASE_URL"],
        "aliases": ["deepseek"],
        "display": "DeepSeek 官方 API（OpenAI 兼容；默认关闭思考模式）",
    },
    {
        "id": "openai",
        "label": "OpenAI (GPT)",
        "protocol": PROTOCOL_OPENAI,
        "default_base_url": "https://api.openai.com/v1",
        "requires_base_url": False,
        "models": [
            {"id": "gpt-4o", "name": "gpt-4o"},
            {"id": "gpt-4o-mini", "name": "gpt-4o-mini"},
            {"id": "gpt-4.1", "name": "gpt-4.1"},
            {"id": "o4-mini", "name": "o4-mini"},
        ],
        "env": ["OPENAI_API_KEY"],
        "env_base_url": ["OPENAI_BASE_URL"],
        "aliases": ["openai", "gpt"],
        "display": "OpenAI 官方 API；推理模型（o* / gpt-5*）自动使用 max_completion_tokens",
    },
    {
        "id": "anthropic",
        "label": "Anthropic (Claude)",
        "protocol": PROTOCOL_ANTHROPIC,
        "default_base_url": "https://api.anthropic.com",
        "requires_base_url": False,
        "models": [
            {"id": "claude-sonnet-4-5", "name": "claude-sonnet-4-5"},
            {"id": "claude-opus-4-1", "name": "claude-opus-4-1"},
            {"id": "claude-haiku-4-5", "name": "claude-haiku-4-5"},
        ],
        "env": ["ANTHROPIC_API_KEY"],
        "env_base_url": ["ANTHROPIC_BASE_URL"],
        "aliases": ["anthropic", "claude"],
        "display": "Anthropic Messages API（x-api-key 鉴权，v1/messages 端点）",
    },
    {
        "id": "gemini",
        "label": "Google Gemini（OpenAI 兼容）",
        "protocol": PROTOCOL_OPENAI,
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "requires_base_url": False,
        "models": [
            {"id": "gemini-2.5-pro", "name": "gemini-2.5-pro"},
            {"id": "gemini-2.5-flash", "name": "gemini-2.5-flash"},
        ],
        "env": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "env_base_url": ["GEMINI_BASE_URL", "GOOGLE_BASE_URL"],
        "aliases": ["gemini", "google"],
        "display": "Google Gemini 的 OpenAI 兼容端点（/v1beta/openai）",
    },
    {
        "id": "custom",
        "label": "自定义（OpenAI 兼容）",
        "protocol": PROTOCOL_OPENAI,
        "default_base_url": "",
        "requires_base_url": True,
        "models": [],
        "env": ["LEAN_COACH_API_KEY"],
        "env_base_url": ["LEAN_COACH_BASE_URL"],
        "aliases": ["custom", "lean_coach", "leancoach"],
        "display": "任意 OpenAI 兼容服务；必须填写 Base URL（如 https://api.example.com/v1）",
    },
    {
        # v0.6（协议 §18.2）：第 6 个平台，使用本机 Codex CLI 的 ChatGPT 登录
        # （订阅额度），不消耗 OpenAI API Key，也没有 Base URL / API Key。
        "id": "codex",
        "label": "Codex（ChatGPT 订阅）",
        "protocol": PROTOCOL_CODEX,
        "default_base_url": "",
        "requires_base_url": False,
        "requires_key": False,
        "models": [
            {"id": "default", "name": "默认（Codex 自动选择）"},
        ],
        "env": [],
        "env_base_url": [],
        "aliases": ["codex", "codex-cli", "codex_cli"],
        "display": "使用本机 Codex CLI 的 ChatGPT 订阅登录（无需 API Key，用量计入 ChatGPT 订阅）",
    },
]

# 别名 → 平台 id（normalize_provider 用；id 本身也接受）
_ALIAS_TO_ID = {}
for _item in _PROVIDER_REGISTRY:
    _ALIAS_TO_ID[_item["id"].lower()] = _item["id"]
    for _alias in _item.get("aliases") or []:
        _ALIAS_TO_ID[str(_alias).strip().lower()] = _item["id"]

# 全局兜底 Key 环境变量 / .env 键名（协议 §16.1 优先级最后一步）
GLOBAL_API_KEY_ENV = "LEAN_COACH_API_KEY"


def _copy_provider(item):
    """深拷贝一个平台条目（避免调用方修改注册表）。"""
    copied = dict(item)
    copied["models"] = [
        {"id": str(model.get("id") or ""), "name": str(model.get("name") or "")}
        for model in item.get("models") or []
        if isinstance(model, dict) and str(model.get("id") or "").strip()
    ]
    for key in ("env", "env_base_url", "aliases"):
        copied[key] = list(item.get(key) or [])
    return copied


def _public_provider(item):
    """面向协议 `providers` 响应的公开条目：models 只给 id 列表（UI 初始下拉用）。

    PROTOCOL.md §16.2 的示例是 `"models": ["deepseek-flash", ...]`；详细展示名
    由 `models` 请求（`provider_default_models`）返回。

    v0.6（协议 §18.2）：追加 `requires_key`（codex 订阅平台为 False，其余为 True），
    UI 据此隐藏/禁用 API Key 输入。
    """
    return {
        "id": item["id"],
        "label": item["label"],
        "protocol": item["protocol"],
        "default_base_url": item["default_base_url"],
        "requires_base_url": bool(item.get("requires_base_url")),
        "requires_key": bool(item.get("requires_key", True)),
        "models": [model["id"] for model in item.get("models") or []],
        "display": item.get("display") or "",
        "env": list(item.get("env") or []),
    }


def list_providers():
    """返回全部平台的公开条目列表（协议 `providers` 响应用）。

    每条：{id, label, protocol, default_base_url, requires_base_url, models:[id],
    display, env}。顺序与 UI 下拉顺序一致。
    """
    return [_public_provider(item) for item in _PROVIDER_REGISTRY]


def get_provider(provider_id):
    """按 id（或别名）取平台完整条目（深拷贝）；未知返回 None。"""
    key = str(provider_id or "").strip().lower()
    resolved = _ALIAS_TO_ID.get(key)
    if not resolved:
        return None
    for item in _PROVIDER_REGISTRY:
        if item["id"] == resolved:
            return _copy_provider(item)
    return None


def normalize_provider(provider_id):
    """规范化平台 id：空 / 未知 / 别名 → 合法 id（未知回退默认 deepseek）。"""
    key = str(provider_id or "").strip().lower()
    return _ALIAS_TO_ID.get(key) or DEFAULT_PROVIDER


def provider_default_models(provider_id):
    """该平台的 fallback 模型预设（[{id,name}] 深拷贝）；custom 为空列表。"""
    item = get_provider(provider_id)
    if not item:
        return []
    return item["models"]


def provider_default_model(provider_id):
    """该平台 fallback 预设里的第一个模型 id；没有则空串。"""
    models = provider_default_models(provider_id)
    return models[0]["id"] if models else ""


def provider_protocol(provider_id):
    """该平台使用的客户端协议：openai / anthropic（字段缺省按 openai）。"""
    item = get_provider(provider_id)
    if not item:
        return PROTOCOL_OPENAI
    protocol = str(item.get("protocol") or PROTOCOL_OPENAI).strip().lower()
    return protocol if protocol in _PROTOCOLS else PROTOCOL_OPENAI


def provider_label(provider_id):
    """平台 UI 显示名（用于中文错误提示）。"""
    item = get_provider(provider_id)
    return item["label"] if item else "DeepSeek"


def provider_env_names(provider_id):
    """该平台 API Key 的环境变量名列表。"""
    item = get_provider(provider_id)
    return list(item.get("env") or []) if item else []


def provider_base_url_env_names(provider_id):
    """该平台 Base URL 的环境变量名列表。"""
    item = get_provider(provider_id)
    return list(item.get("env_base_url") or []) if item else []


def model_display_names():
    """全部平台 fallback 预设的 {模型 id: 展示名} 映射（副本）。

    llm_client 在 /models 只返回 id 时用它补展示名。
    """
    names = {}
    for item in _PROVIDER_REGISTRY:
        for model in item.get("models") or []:
            model_id = str(model.get("id") or "").strip()
            name = str(model.get("name") or "").strip()
            if model_id and name:
                names.setdefault(model_id, name)
    return names


def provider_aliases(provider_id):
    """该平台在 .env 键名中的识别别名（小写）。"""
    item = get_provider(provider_id)
    return list(item.get("aliases") or []) if item else []


def requires_base_url(provider_id):
    """该平台是否必须由用户填写 Base URL（custom=True）。"""
    item = get_provider(provider_id)
    return bool(item.get("requires_base_url")) if item else False


def requires_api_key(provider_id):
    """该平台是否需要 API Key（v0.6：codex 订阅平台为 False，其余为 True）。"""
    item = get_provider(provider_id)
    if not item:
        return True
    return bool(item.get("requires_key", True))


def is_codex(provider_id):
    """该平台是否为 Codex 订阅协议（v0.6，协议 §18.2）。"""
    return provider_protocol(provider_id) == PROTOCOL_CODEX
