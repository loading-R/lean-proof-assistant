#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek（OpenAI 兼容）客户端 —— **v0.3 兼容封装**。

v0.4 起多平台客户端实现在 `llm_client.py`（OpenAI 兼容 + Anthropic Messages 两种
协议）。本模块保留 v0.3 的函数名与参数顺序，内部固定 `provider="deepseek"` 转发，
方便旧脚本/旧测试平滑过渡；新代码请直接使用 `llm_client`。

兼容的旧 API：
- `stream_chat(api_key, base_url, model, messages, ...)`；
- `complete_chat(api_key, base_url, model, messages, ...)`；
- `list_models(api_key, base_url) -> [{id, name}]`（失败抛 `DeepSeekError`）；
- `fallback_models() -> [{id, name}]`；
- `DeepSeekError` / `RequestCancelled` / `parse_sse_line` 等。

只依赖标准库与项目内模块，兼容 Python 3.9+。
"""

import config
import llm_client
from llm_client import (  # noqa: F401 —— 兼容导出
    ANTHROPIC_VERSION,
    CONNECT_TIMEOUT,
    DEFAULT_MAX_TOKENS,
    DEFAULT_TEMPERATURE,
    DEFAULT_THINKING,
    LLMError,
    MAX_RETRIES,
    READ_TIMEOUT,
    THINKING_AUTO,
    THINKING_DISABLED,
    DeepSeekError,
    RequestCancelled,
    display_name,
    normalize_thinking,
    parse_sse_line,
)

# 兼容旧名：默认平台
DEFAULT_BASE_URL = config.DEFAULT_BASE_URL
DEFAULT_MODEL = config.DEFAULT_MODEL


def stream_chat(api_key, base_url, model, messages, temperature=DEFAULT_TEMPERATURE,
                max_tokens=DEFAULT_MAX_TOKENS, cancel_event=None,
                thinking=DEFAULT_THINKING):
    """v0.3 兼容：固定 DeepSeek 平台的流式对话（实现见 llm_client.stream_chat）。"""
    for chunk in llm_client.stream_chat(
        api_key,
        base_url,
        model,
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
        cancel_event=cancel_event,
        thinking=thinking,
        provider="deepseek",
    ):
        yield chunk


def complete_chat(api_key, base_url, model, messages, temperature=DEFAULT_TEMPERATURE,
                  max_tokens=DEFAULT_MAX_TOKENS, cancel_event=None,
                  thinking=DEFAULT_THINKING):
    """v0.3 兼容：固定 DeepSeek 平台的非流式对话。"""
    return llm_client.complete_chat(
        api_key,
        base_url,
        model,
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
        cancel_event=cancel_event,
        thinking=thinking,
        provider="deepseek",
    )


def list_models(api_key, base_url):
    """v0.3 兼容：返回 `[{id,name}]`；失败抛 `DeepSeekError`（由调用方决定回退）。"""
    return llm_client.list_models_api(api_key, base_url, provider="deepseek")


def fallback_models():
    """v0.3 兼容：DeepSeek 内置模型列表（副本）。"""
    return [dict(item) for item in config.FALLBACK_MODELS]


# ---------------------------------------------------------------------------
# 低层 seam 透传（旧测试/脚本可能直接引用；新代码请用 llm_client）
# ---------------------------------------------------------------------------


def _build_body(model, messages, temperature, max_tokens, stream,
                thinking=DEFAULT_THINKING):
    """v0.3 兼容：构造 DeepSeek 请求体。"""
    return llm_client._build_body(  # noqa: SLF001
        model, messages, temperature, max_tokens, stream,
        thinking=thinking, provider="deepseek",
    )


def _error_from_http(status, raw_body):
    """v0.3 兼容：HTTP 错误 → 中文 DeepSeekError。"""
    return llm_client._error_from_http(  # noqa: SLF001
        status, raw_body, provider="deepseek"
    )
