#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多平台 LLM 客户端（v0.4 / v0.6，对应 PROTOCOL.md §16.3、§18.2）。

支持三种协议，按 `providers.provider_protocol(provider)` 自动选择：
- **openai**（deepseek / openai / gemini / custom）：`POST {base}/chat/completions`，
  `Authorization: Bearer <key>`，SSE 解析 `choices[0].delta.content`；
  DeepSeek 额外带 `{"thinking": {"type": "disabled"}}`（其它平台不带）；
  OpenAI 推理模型（`o*` / `gpt-5*`）优先用 `max_completion_tokens` 并省略
  `temperature`，遇到 400 参数类错误回退 `max_tokens` 重试一次；
- **anthropic**（anthropic）：`POST {base}/v1/messages`，`x-api-key` +
  `anthropic-version: 2023-06-01`，messages 里的所有 system 合并到顶层 `system`；
  SSE 解析 `message_start` / `content_block_delta` / `message_delta` / `message_stop`。
- **codex**（v0.6，codex）：不走 HTTP/API Key，转交 `codex_client` 调用本机
  Codex CLI 的 ChatGPT 订阅登录（`codex exec --json`），把 JSONL 事件转成同样的
  delta / usage 块；`codex_client.CodexError` / `CodexCancelled` 在这里统一映射为
  `LLMError` / `RequestCancelled`，agent 无需感知 Codex 细节。

对外 API（v0.3 的 `deepseek_client` 兼容封装仍保留在 deepseek_client.py）：
- `stream_chat(api_key, base_url, model, messages, ..., provider="deepseek")`：
  逐块 yield `{"delta": str}`，结束 yield `{"usage": {...}, "finish_reason": str}`；
- `complete_chat(...)`：非流式，返回 `{"text", "usage", "finish_reason"}`；
- `list_models(provider, api_key, base_url)`：返回
  `{"provider", "models", "source", "base_url", "warning"}`，失败/没有 Key 时回退
  该平台内置模型预设（source="fallback"，不抛异常）；
- `list_models_api(api_key, base_url, provider="deepseek")`：真正请求 /models，
  失败抛 `LLMError`（server/测试内部用）。

错误统一为中文 `LLMError`（code 取 auth / network / api / bad_request），
5xx / 429 / 网络错误最多重试 2 次（指数退避 1s/2s）；支持 `threading.Event`
取消（抛 `RequestCancelled`）；日志里 key 只以脱敏形式出现。

只依赖标准库 + 项目内 providers，兼容 Python 3.9+。
"""

import http.client
import json
import re
import socket
import ssl
import time
from urllib.parse import urlsplit

import codex_client
import providers

# 超时与重试参数（协议 §5 / §16.3）
CONNECT_TIMEOUT = 20
READ_TIMEOUT = 300
MAX_RETRIES = 2
RETRY_DELAY = 1.0  # 首次退避秒数；测试可把它改成 0 加速

DEFAULT_TEMPERATURE = 0.3
DEFAULT_MAX_TOKENS = 8192

# 思考（reasoning）开关：deepseek-flash / deepseek-v4-pro 默认会先流式输出
# `delta.reasoning_content`，且 reasoning token 计入 max_tokens；长系统提示词下
# 小 max_tokens 可能被思考耗尽导致正文为空。默认关闭思考（仅 DeepSeek 发送该字段）。
THINKING_DISABLED = "disabled"
THINKING_AUTO = "auto"
DEFAULT_THINKING = THINKING_DISABLED

DEFAULT_PROVIDER = providers.DEFAULT_PROVIDER
ANTHROPIC_VERSION = "2023-06-01"
CLIENT_USER_AGENT = "lean-proof-coach/0.9.0"

# 各协议的端点后缀（相对 Base URL）
_CHAT_PATH = {
    providers.PROTOCOL_OPENAI: "/chat/completions",
    providers.PROTOCOL_ANTHROPIC: "/v1/messages",
}
_MODELS_PATH = {
    providers.PROTOCOL_OPENAI: "/models",
    providers.PROTOCOL_ANTHROPIC: "/v1/models",
}

# Anthropic stop_reason → 协议 finish_reason（agent 用 length 判断截断）
_ANTHROPIC_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
}

# 已知模型的展示名（注册表里的 fallback 预设）
_MODEL_DISPLAY_NAMES = providers.model_display_names()


class LLMError(Exception):
    """调用 LLM 平台失败；`code` 与协议错误码对齐，`message` 为中文可读文案。"""

    def __init__(self, message, code="api", status=None, retryable=False):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.retryable = retryable


# v0.3 兼容：旧代码 / 旧测试里的 DeepSeekError 现在就是多平台错误
DeepSeekError = LLMError


class RequestCancelled(Exception):
    """内部取消信号：agent 捕获后发送 done(cancelled=true)。"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def log(message):
    """stderr 日志（协议要求人类可读日志走 stderr，前缀 [python]）。"""
    import sys

    try:
        sys.stderr.write("[python] " + str(message) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _provider_id(provider):
    """规范化平台 id（未知/空 → deepseek）。"""
    return providers.normalize_provider(provider)


def _provider_label(provider):
    """平台显示名（中文错误文案用）。"""
    return providers.provider_label(_provider_id(provider))


def _provider_protocol(provider):
    """平台协议：openai / anthropic。"""
    return providers.provider_protocol(_provider_id(provider))


# ---------------------------------------------------------------------------
# HTTP 传输层（函数级 seam，单测可 monkeypatch）
# ---------------------------------------------------------------------------


def _build_target(base_url, path):
    """把 base_url + path 解析成 (scheme, host, port, full_path)。"""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise LLMError("Base URL 为空，请检查设置", code="bad_request")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise LLMError(
            "Base URL 格式不正确：{url}（应形如 https://api.deepseek.com）".format(url=base),
            code="bad_request",
        )
    full_path = (parts.path or "").rstrip("/") + path
    if parts.query:
        full_path += "?" + parts.query
    return parts.scheme, parts.hostname, parts.port, full_path


def _connect(scheme, host, port, timeout):
    """按 scheme 建立 HTTP(S) 连接。"""
    if scheme == "https":
        return http.client.HTTPSConnection(host, port or 443, timeout=timeout)
    return http.client.HTTPConnection(host, port or 80, timeout=timeout)


def _headers(api_key, provider=DEFAULT_PROVIDER, accept=None):
    """构造请求头（key 只出现在鉴权头里，不写日志）。

    - OpenAI 兼容：`Authorization: Bearer <key>`；
    - Anthropic：`x-api-key: <key>` + `anthropic-version: 2023-06-01`。
    """
    pid = _provider_id(provider)
    headers = {
        "Content-Type": "application/json",
        "Accept": accept or "text/event-stream, application/json",
        "User-Agent": CLIENT_USER_AGENT,
    }
    if _provider_protocol(pid) == providers.PROTOCOL_ANTHROPIC:
        headers["x-api-key"] = api_key or ""
        headers["anthropic-version"] = ANTHROPIC_VERSION
    else:
        headers["Authorization"] = "Bearer " + (api_key or "")
    return headers


def _error_detail(raw_body):
    """从错误响应体里尽量提取可读的 error.message。"""
    detail = ""
    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            detail = str(error.get("message") or "").strip()
        elif isinstance(error, str):
            detail = error.strip()
        if not detail and isinstance(payload, dict):
            detail = str(payload.get("message") or "").strip()
    except (ValueError, UnicodeDecodeError, AttributeError):
        detail = ""
    return detail


def _error_from_http(status, raw_body, provider=DEFAULT_PROVIDER):
    """把非 200 的 HTTP 响应转换成中文 LLMError（带平台名）。"""
    detail = _error_detail(raw_body)
    label = _provider_label(provider)
    suffix = "（{label} HTTP {status}{detail}）".format(
        label=label, status=status, detail="：" + detail if detail else ""
    )
    if status in (401, 403):
        return LLMError(
            "API Key 无效或无权限，请在面板中重新填写" + suffix,
            code="auth",
            status=status,
        )
    if status == 429:
        return LLMError(
            "请求过于频繁，请稍后重试" + suffix,
            code="api",
            status=status,
            retryable=True,
        )
    if 500 <= status < 600:
        return LLMError(
            "{label} 服务暂时不可用，请稍后重试".format(label=label) + suffix,
            code="api",
            status=status,
            retryable=True,
        )
    if 400 <= status < 500:
        return LLMError("请求参数有误" + suffix, code="bad_request", status=status)
    return LLMError("调用 {label} 失败".format(label=label) + suffix, code="api", status=status)


def _read_timeout_on_response(response, read_timeout):
    """尽量把已建立连接的 socket 读超时改成 read_timeout（连接超时由建连阶段控制）。"""
    try:
        response.fp.raw._sock.settimeout(read_timeout)
    except (AttributeError, OSError, ValueError):
        pass


class _StreamResponse:
    """流式响应的轻量封装；`lines` 为已解码的文本行迭代器。"""

    def __init__(self, lines, close_func):
        self.lines = lines
        self.close_func = close_func

    def close(self):
        if self.close_func is not None:
            try:
                self.close_func()
            except (OSError, http.client.HTTPException):
                pass


def _open_stream_request(base_url, api_key, body_bytes, provider=DEFAULT_PROVIDER,
                         connect_timeout=CONNECT_TIMEOUT, read_timeout=READ_TIMEOUT):
    """真实实现：按平台协议发起流式 POST 请求，返回 `_StreamResponse`。

    单测会替换本函数（不要直接发真实网络请求）。
    """
    pid = _provider_id(provider)
    protocol = _provider_protocol(pid)
    label = _provider_label(pid)
    scheme, host, port, path = _build_target(base_url, _CHAT_PATH[protocol])
    connection = _connect(scheme, host, port, connect_timeout)
    try:
        connection.request(
            "POST", path, body=body_bytes, headers=_headers(api_key, pid)
        )
        response = connection.getresponse()
        if response.status != 200:
            raw = response.read()
            connection.close()
            raise _error_from_http(response.status, raw, pid)
        _read_timeout_on_response(response, read_timeout)

        def line_iterator():
            try:
                for raw_line in response:
                    yield raw_line.decode("utf-8", errors="replace")
            finally:
                try:
                    connection.close()
                except (OSError, http.client.HTTPException):
                    pass

        return _StreamResponse(line_iterator(), connection.close)
    except LLMError:
        raise
    except socket.timeout as exc:
        connection.close()
        raise LLMError(
            "连接 {label} 超时（{secs} 秒）：{err}".format(
                label=label, secs=connect_timeout, err=exc
            ),
            code="network",
            retryable=True,
        )
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        try:
            connection.close()
        except (OSError, http.client.HTTPException):
            pass
        raise LLMError(
            "无法连接 {label}（{url}）：{err}".format(label=label, url=base_url, err=exc),
            code="network",
            retryable=True,
        )


def _request_json(method, base_url, api_key, body_bytes=None, provider=DEFAULT_PROVIDER,
                  path="", connect_timeout=CONNECT_TIMEOUT,
                  read_timeout=READ_TIMEOUT):
    """发起一个普通（非流式）HTTP 请求并解析 JSON 响应；单测会替换本函数。"""
    pid = _provider_id(provider)
    protocol = _provider_protocol(pid)
    label = _provider_label(pid)
    if not path:
        path = _MODELS_PATH[protocol] if method == "GET" else _CHAT_PATH[protocol]
    scheme, host, port, full_path = _build_target(base_url, path)
    accept = "application/json" if method == "GET" else "text/event-stream, application/json"
    connection = _connect(scheme, host, port, connect_timeout)
    try:
        connection.request(
            method, full_path, body=body_bytes,
            headers=_headers(api_key, pid, accept=accept),
        )
        response = connection.getresponse()
        _read_timeout_on_response(response, read_timeout)
        raw = response.read()
        status = response.status
        connection.close()
        if status != 200:
            raise _error_from_http(status, raw, pid)
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise LLMError(
                "{label} 返回的内容不是合法 JSON：{err}".format(label=label, err=exc),
                code="api",
            )
    except LLMError:
        raise
    except socket.timeout as exc:
        try:
            connection.close()
        except (OSError, http.client.HTTPException):
            pass
        raise LLMError(
            "读取 {label} 响应超时（{secs} 秒）：{err}".format(
                label=label, secs=read_timeout, err=exc
            ),
            code="network",
            retryable=True,
        )
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        try:
            connection.close()
        except (OSError, http.client.HTTPException):
            pass
        raise LLMError(
            "无法连接 {label}（{url}）：{err}".format(label=label, url=base_url, err=exc),
            code="network",
            retryable=True,
        )


# ---------------------------------------------------------------------------
# 取消与重试
# ---------------------------------------------------------------------------


def _is_cancelled(cancel_event):
    return cancel_event is not None and cancel_event.is_set()


def _raise_if_cancelled(cancel_event):
    if _is_cancelled(cancel_event):
        raise RequestCancelled()


def _sleep_with_cancel(seconds, cancel_event):
    """退避等待；等待期间若被取消则立即抛 RequestCancelled。"""
    if seconds <= 0:
        _raise_if_cancelled(cancel_event)
        return
    if cancel_event is not None:
        if cancel_event.wait(seconds):
            raise RequestCancelled()
    else:
        time.sleep(seconds)


def _retry_open(open_func, cancel_event, max_retries=MAX_RETRIES):
    """对“建立连接”阶段做重试：只重试标记 retryable 的错误（5xx / 网络）。"""
    delay = RETRY_DELAY
    attempt = 0
    while True:
        _raise_if_cancelled(cancel_event)
        try:
            return open_func()
        except LLMError as exc:
            if not exc.retryable or attempt >= max_retries:
                raise
            log("请求失败（{msg}），{delay:.0f}s 后重试（第 {n} 次）".format(
                msg=exc.message, delay=delay, n=attempt + 1))
            _sleep_with_cancel(delay, cancel_event)
            delay *= 2
            attempt += 1


# ---------------------------------------------------------------------------
# SSE 解析（两种协议共用：只取 `data:` 行，`[DONE]` 结束）
# ---------------------------------------------------------------------------

_DONE_PAYLOAD = "[DONE]"


def parse_sse_line(line):
    """解析一行 SSE。

    返回 `(done, chunk)`：
    - 空行 / `:` 注释 / 非 `data:` 行 / JSON 解析失败 → `(False, None)`；
    - `data: [DONE]` → `(True, None)`；
    - `data: {...}` → `(False, dict)`。
    """
    if line is None:
        return False, None
    text = line.strip()
    if not text or text.startswith(":"):
        return False, None
    if not text.startswith("data:"):
        return False, None
    payload = text[len("data:"):].strip()
    if not payload:
        return False, None
    if payload == _DONE_PAYLOAD:
        return True, None
    try:
        chunk = json.loads(payload)
    except (ValueError, TypeError):
        return False, None
    if not isinstance(chunk, dict):
        return False, None
    return False, chunk


def _empty_usage():
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "reasoning_tokens": 0,
    }


def _normalize_usage(raw):
    """把 OpenAI 兼容接口返回的 usage 规范成协议字段（缺失记 0）。"""
    usage = _empty_usage()
    if isinstance(raw, dict):
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = raw.get(key)
            try:
                usage[key] = int(value) if value is not None else 0
            except (TypeError, ValueError):
                usage[key] = 0
        details = raw.get("completion_tokens_details")
        if isinstance(details, dict):
            try:
                usage["reasoning_tokens"] = int(details.get("reasoning_tokens") or 0)
            except (TypeError, ValueError):
                usage["reasoning_tokens"] = 0
        try:
            usage["reasoning_tokens"] = max(
                usage["reasoning_tokens"], int(raw.get("reasoning_tokens") or 0)
            )
        except (TypeError, ValueError):
            pass
    if not usage["total_tokens"]:
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return usage


def _anthropic_usage(prompt_tokens=None, completion_tokens=None, base=None):
    """把 Anthropic 的 input_tokens / output_tokens 写进协议 usage（绝对值覆盖）。"""
    usage = _normalize_usage(base)
    if prompt_tokens is not None:
        try:
            usage["prompt_tokens"] = int(prompt_tokens or 0)
        except (TypeError, ValueError):
            pass
    if completion_tokens is not None:
        try:
            usage["completion_tokens"] = int(completion_tokens or 0)
        except (TypeError, ValueError):
            pass
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return usage


def _anthropic_finish_reason(stop_reason):
    """Anthropic stop_reason → 协议 finish_reason（max_tokens → length）。"""
    reason = str(stop_reason or "").strip()
    if not reason:
        return ""
    return _ANTHROPIC_FINISH_REASONS.get(reason, reason)


# ---------------------------------------------------------------------------
# 请求体构造
# ---------------------------------------------------------------------------


def normalize_thinking(value):
    """规范化思考开关：`disabled`（默认，请求体关闭思考）/ `auto`（交给模型）。"""
    text = str(value or "").strip().lower()
    if text in ("auto", "enabled", "enable", "on", "true", "1"):
        return THINKING_AUTO
    return THINKING_DISABLED


def _is_openai_reasoning_model(model):
    """OpenAI 推理模型判断（`o*` / `gpt-5*`）：这类模型不收 temperature，
    且部分端点只接受 `max_completion_tokens`。"""
    name = str(model or "").strip().lower()
    if "/" in name:  # 兼容 "openai/gpt-5" 这类前缀写法
        name = name.rsplit("/", 1)[-1]
    return bool(re.match(r"^(o\d|gpt-5)", name))


def _normalize_openai_messages(messages):
    """规范 OpenAI 兼容 messages（保留 role/content，丢弃非法项）。"""
    normalized = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user").strip().lower() or "user"
        content = message.get("content")
        if content is None:
            content = ""
        normalized.append({"role": role, "content": content})
    return normalized


def _content_to_text(content):
    """把多段 content（list）拼成纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return str(content or "")


def _split_anthropic_messages(messages):
    """把 messages 拆成 (system 文本, user/assistant 消息列表)。

    PROTOCOL.md §16.3：messages 里的所有 `system` 合并为顶层 `system`，多个用
    `\\n\\n` 连接；其余保留 user/assistant（Anthropic 要求角色交替，连续同角色
    合并，内容不丢）。
    """
    system_parts = []
    converted = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip().lower()
        content = message.get("content")
        if content is None:
            content = ""
        if role == "system":
            text = _content_to_text(content)
            if text.strip():
                system_parts.append(text)
            continue
        if role not in ("user", "assistant"):
            role = "user"
        if not isinstance(content, (str, list)):
            content = str(content)
        if converted and converted[-1]["role"] == role:
            previous = converted[-1]["content"]
            if isinstance(previous, str) and isinstance(content, str):
                converted[-1]["content"] = previous + "\n\n" + content
            else:
                converted.append({"role": role, "content": content})
            continue
        converted.append({"role": role, "content": content})
    return "\n\n".join(system_parts), converted


def _build_anthropic_body(model, messages, temperature, max_tokens, stream):
    """构造 Anthropic Messages 请求体（system 顶层合并）。"""
    system_text, converted = _split_anthropic_messages(messages)
    body = {
        "model": model,
        "max_tokens": int(max_tokens) if max_tokens else DEFAULT_MAX_TOKENS,
        "messages": converted,
        "stream": bool(stream),
    }
    if system_text:
        body["system"] = system_text
    if temperature is not None:
        body["temperature"] = float(temperature)
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _build_body(model, messages, temperature, max_tokens, stream,
                thinking=DEFAULT_THINKING, provider=DEFAULT_PROVIDER,
                reasoning_params=False, fallback_standard=False):
    """构造请求体（按平台协议分派，方便单测直接检查 JSON 字段）。

    - OpenAI 兼容：`{model, messages, stream, temperature, max_tokens}`；
      `provider == "deepseek"` 且 thinking=disabled 时额外带
      `{"thinking": {"type": "disabled"}}`（其它平台不带该字段）；
    - `reasoning_params=True`（OpenAI 推理模型）：改用 `max_completion_tokens`
      并省略 `temperature`；`fallback_standard=True` 时回退到标准参数（400 重试用）；
    - Anthropic：见 `_build_anthropic_body`。
    """
    pid = _provider_id(provider)
    if _provider_protocol(pid) == providers.PROTOCOL_ANTHROPIC:
        return _build_anthropic_body(model, messages, temperature, max_tokens, stream)

    body = {
        "model": model,
        "messages": _normalize_openai_messages(messages),
        "stream": bool(stream),
    }
    tokens = int(max_tokens) if max_tokens else DEFAULT_MAX_TOKENS
    if reasoning_params and not fallback_standard:
        body["max_completion_tokens"] = tokens
        # 推理模型不接受 temperature，省略
    else:
        body["temperature"] = (
            float(temperature) if temperature is not None else DEFAULT_TEMPERATURE
        )
        body["max_tokens"] = tokens
    if pid == "deepseek" and normalize_thinking(thinking) == THINKING_DISABLED:
        body["thinking"] = {"type": "disabled"}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _validate_args(api_key, provider=DEFAULT_PROVIDER, base_url=""):
    """校验 Key / Base URL（中文错误，带平台名与环境变量名）。"""
    pid = _provider_id(provider)
    if providers.requires_base_url(pid) and not (base_url or "").strip():
        raise LLMError(
            "自定义平台必须填写 Base URL：请在设置中填写 OpenAI 兼容服务的地址"
            "（如 https://api.example.com/v1）。",
            code="bad_request",
        )
    if not (api_key or "").strip():
        label = _provider_label(pid)
        env_names = " / ".join(providers.provider_env_names(pid)) or providers.GLOBAL_API_KEY_ENV
        raise LLMError(
            "未配置 {label} API Key：请在面板中填写，或在 .env / 环境变量 {env} 中配置".format(
                label=label, env=env_names
            ),
            code="auth",
        )
    if not (base_url or "").strip():
        raise LLMError("Base URL 为空，请检查设置", code="bad_request")


# ---------------------------------------------------------------------------
# 流式响应解析
# ---------------------------------------------------------------------------


def _close_quietly(response):
    if response is not None:
        response.close()


def _stream_openai_response(response, cancel_event, provider=DEFAULT_PROVIDER):
    """解析 OpenAI 兼容 SSE 流：逐块 yield delta，最后 yield usage/finish_reason。"""
    label = _provider_label(provider)
    usage = _empty_usage()
    reasoning_chars = 0
    finish_reason = ""
    try:
        for line in response.lines:
            _raise_if_cancelled(cancel_event)
            done, chunk = parse_sse_line(line)
            if done:
                break
            if chunk is None:
                continue
            if isinstance(chunk.get("usage"), dict):
                usage = _normalize_usage(chunk.get("usage"))
            choices = chunk.get("choices")
            if not isinstance(choices, list):
                continue
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                reason = choice.get("finish_reason")
                if isinstance(reason, str) and reason.strip():
                    finish_reason = reason.strip()
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue
                reasoning = delta.get("reasoning_content")
                if isinstance(reasoning, str) and reasoning:
                    reasoning_chars += len(reasoning)
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield {"delta": content}
    except RequestCancelled:
        raise
    except socket.timeout as exc:
        raise LLMError(
            "读取 {label} 流式响应超时（{secs} 秒）：{err}".format(
                label=label, secs=READ_TIMEOUT, err=exc
            ),
            code="network",
        )
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise LLMError(
            "{label} 流式响应中断：{err}".format(label=label, err=exc), code="network"
        )
    finally:
        _close_quietly(response)
    _raise_if_cancelled(cancel_event)
    if reasoning_chars and not usage.get("reasoning_tokens"):
        # 只能拿到字符数时按 4 字符 ≈ 1 token 粗略折算，仅作统计提示（≥1）
        usage["reasoning_tokens"] = max(1, reasoning_chars // 4)
    yield {"usage": usage, "finish_reason": finish_reason}


def _stream_anthropic_response(response, cancel_event):
    """解析 Anthropic Messages SSE 流。

    事件：`message_start`（input_tokens）、`content_block_delta`（delta.text）、
    `message_delta`（stop_reason / output_tokens）、`message_stop`、`ping`、`error`。
    """
    usage = _empty_usage()
    finish_reason = ""
    try:
        for line in response.lines:
            _raise_if_cancelled(cancel_event)
            done, chunk = parse_sse_line(line)
            if done:
                break
            if chunk is None:
                continue
            event_type = str(chunk.get("type") or "").strip()
            if event_type == "message_start":
                message = chunk.get("message")
                raw_usage = message.get("usage") if isinstance(message, dict) else None
                if isinstance(raw_usage, dict):
                    usage = _anthropic_usage(
                        prompt_tokens=raw_usage.get("input_tokens"),
                        completion_tokens=raw_usage.get("output_tokens"),
                        base=usage,
                    )
            elif event_type == "content_block_delta":
                delta = chunk.get("delta")
                if not isinstance(delta, dict):
                    continue
                if str(delta.get("type") or "") == "text_delta":
                    text = delta.get("text")
                    if isinstance(text, str) and text:
                        yield {"delta": text}
                # thinking_delta / input_json_delta 不算正文
            elif event_type == "message_delta":
                delta = chunk.get("delta")
                if isinstance(delta, dict):
                    reason = delta.get("stop_reason")
                    if reason:
                        finish_reason = _anthropic_finish_reason(reason)
                raw_usage = chunk.get("usage")
                if isinstance(raw_usage, dict):
                    usage = _anthropic_usage(
                        prompt_tokens=raw_usage.get("input_tokens"),
                        completion_tokens=raw_usage.get("output_tokens"),
                        base=usage,
                    )
            elif event_type == "message_stop":
                break
            elif event_type == "error":
                detail = ""
                error = chunk.get("error")
                if isinstance(error, dict):
                    detail = str(error.get("message") or "").strip()
                raise LLMError(
                    "Anthropic 流式返回错误：{detail}".format(
                        detail=detail or "未知错误"
                    ),
                    code="api",
                )
            # ping / content_block_start / content_block_stop 等忽略
    except RequestCancelled:
        raise
    except socket.timeout as exc:
        raise LLMError(
            "读取 Anthropic 流式响应超时（{secs} 秒）：{err}".format(
                secs=READ_TIMEOUT, err=exc
            ),
            code="network",
        )
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise LLMError("Anthropic 流式响应中断：{err}".format(err=exc), code="network")
    finally:
        _close_quietly(response)
    _raise_if_cancelled(cancel_event)
    yield {"usage": usage, "finish_reason": finish_reason}


# ---------------------------------------------------------------------------
# 公开 API：对话
# ---------------------------------------------------------------------------


def _codex_stream(messages, model="", codex_path="", project_root="",
                  cancel_event=None, timeout_s=None):
    """Codex 协议：把 `codex_client.stream_chat` 的异常映射成统一异常后逐块转发。

    - `CodexCancelled` → `RequestCancelled`（agent 发 done(cancelled=true)）；
    - `CodexError` → `LLMError`（保留中文 message 与协议 code）。
    """
    try:
        for chunk in codex_client.stream_chat(
            messages=messages,
            model=model,
            codex_path=codex_path,
            project_root=project_root,
            cancel_event=cancel_event,
            timeout_s=timeout_s,
        ):
            yield chunk
    except codex_client.CodexCancelled:
        raise RequestCancelled()
    except codex_client.CodexError as exc:
        raise LLMError(
            exc.message, code=exc.code, status=exc.status, retryable=exc.retryable
        )


def stream_chat(api_key, base_url, model, messages, temperature=DEFAULT_TEMPERATURE,
                max_tokens=DEFAULT_MAX_TOKENS, cancel_event=None,
                thinking=DEFAULT_THINKING, provider=DEFAULT_PROVIDER,
                codex_path="", project_root="", timeout_s=None):
    """流式对话：逐块 yield `{"delta": str}`，最后 yield `{"usage", "finish_reason"}`。

    - `provider` 决定协议（openai / anthropic / codex）；
    - DeepSeek 默认在请求体里关闭思考，避免 reasoning token 吃掉 max_tokens；
    - OpenAI 推理模型（o* / gpt-5*）自动改用 `max_completion_tokens` 且省略
      temperature；若 400 参数错误，回退标准参数重试一次；
    - `finish_reason="length"` 表示输出被 max_tokens 截断；
    - 取消时抛 `RequestCancelled`（调用方负责发送 done 事件）。
    - v0.6：`provider="codex"` 时忽略 api_key/base_url，走本机 Codex CLI；
      `codex_path` 为请求级 CLI 路径（空则自动探测），`project_root` 传给 `-C`。
    """
    pid = _provider_id(provider)
    if _provider_protocol(pid) == providers.PROTOCOL_CODEX:
        yield from _codex_stream(
            messages=messages,
            model=model,
            codex_path=codex_path,
            project_root=project_root,
            cancel_event=cancel_event,
            timeout_s=timeout_s,
        )
        return
    protocol = _provider_protocol(pid)
    _validate_args(api_key, pid, base_url)

    if protocol == providers.PROTOCOL_ANTHROPIC:
        body_bytes = _build_body(
            model, messages, temperature, max_tokens, True,
            thinking=thinking, provider=pid,
        )
        response = _retry_open(
            lambda: _open_stream_request(base_url, api_key, body_bytes, provider=pid),
            cancel_event,
        )
        yield from _stream_anthropic_response(response, cancel_event)
        return

    reasoning_params = pid == "openai" and _is_openai_reasoning_model(model)
    body_bytes = _build_body(
        model, messages, temperature, max_tokens, True,
        thinking=thinking, provider=pid, reasoning_params=reasoning_params,
    )
    try:
        response = _retry_open(
            lambda: _open_stream_request(base_url, api_key, body_bytes, provider=pid),
            cancel_event,
        )
    except LLMError as exc:
        if reasoning_params and exc.status == 400:
            log("推理模型参数不被接受（{msg}），回退 max_tokens 重试一次".format(msg=exc.message))
            body_bytes = _build_body(
                model, messages, temperature, max_tokens, True,
                thinking=thinking, provider=pid, fallback_standard=True,
            )
            response = _retry_open(
                lambda: _open_stream_request(base_url, api_key, body_bytes, provider=pid),
                cancel_event,
            )
        else:
            raise
    yield from _stream_openai_response(response, cancel_event, pid)


def _post_json(base_url, api_key, body_bytes, provider=DEFAULT_PROVIDER):
    """真实实现：普通 POST 并解析 JSON；单测会替换。"""
    return _request_json(
        "POST", base_url, api_key, body_bytes=body_bytes, provider=provider
    )


def _get_json(base_url, api_key, provider=DEFAULT_PROVIDER, path=""):
    """真实实现：GET 模型列表并解析 JSON；单测会替换。"""
    return _request_json("GET", base_url, api_key, provider=provider, path=path)


def _parse_models_payload(payload, provider=DEFAULT_PROVIDER):
    """解析 OpenAI 兼容 / Anthropic 的模型列表响应，返回 [{id,name}]。"""
    pid = _provider_id(provider)
    protocol = _provider_protocol(pid)
    data = payload.get("data") if isinstance(payload, dict) else None
    models = []
    seen = set()
    if not isinstance(data, list):
        return models
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        name = ""
        if protocol == providers.PROTOCOL_ANTHROPIC:
            name = str(item.get("display_name") or item.get("name") or "").strip()
        else:
            name = str(item.get("name") or "").strip()
        models.append({"id": model_id, "name": name or display_name(model_id)})
    return models


def list_models_api(api_key, base_url, provider=DEFAULT_PROVIDER):
    """真正请求平台 /models，返回 `[{id,name}]`；失败抛 LLMError（中文）。

    OpenAI 兼容：`GET {base}/models`（Bearer）；
    Anthropic：`GET {base}/v1/models`（x-api-key + anthropic-version）。
    """
    pid = _provider_id(provider)
    if _provider_protocol(pid) == providers.PROTOCOL_CODEX:
        raise LLMError(
            "Codex 订阅平台使用本机 Codex CLI 的 ChatGPT 登录，不通过 API 拉取模型列表。",
            code="bad_request",
        )
    _validate_args(api_key, pid, base_url)
    path = _MODELS_PATH[_provider_protocol(pid)]
    payload = _get_json(base_url, api_key, provider=pid, path=path)
    return _parse_models_payload(payload, pid)


def complete_chat(api_key, base_url, model, messages, temperature=DEFAULT_TEMPERATURE,
                  max_tokens=DEFAULT_MAX_TOKENS, cancel_event=None,
                  thinking=DEFAULT_THINKING, provider=DEFAULT_PROVIDER,
                  codex_path="", project_root="", timeout_s=None):
    """非流式一次性对话（供内部重试 / 短回答使用）。

    返回 `{"text": str, "usage": {...}, "finish_reason": str}`；
    `finish_reason="length"` 表示输出被 max_tokens 截断。取消时抛 `RequestCancelled`。
    v0.6：`provider="codex"` 时走本机 Codex CLI（`codex_client.complete_chat`）。
    """
    pid = _provider_id(provider)
    if _provider_protocol(pid) == providers.PROTOCOL_CODEX:
        try:
            return codex_client.complete_chat(
                messages=messages,
                model=model,
                codex_path=codex_path,
                project_root=project_root,
                cancel_event=cancel_event,
                timeout_s=timeout_s,
            )
        except codex_client.CodexCancelled:
            raise RequestCancelled()
        except codex_client.CodexError as exc:
            raise LLMError(
                exc.message, code=exc.code, status=exc.status, retryable=exc.retryable
            )
    protocol = _provider_protocol(pid)
    _validate_args(api_key, pid, base_url)

    if protocol == providers.PROTOCOL_ANTHROPIC:
        body_bytes = _build_body(
            model, messages, temperature, max_tokens, False,
            thinking=thinking, provider=pid,
        )
        payload = _retry_open(
            lambda: _post_json(base_url, api_key, body_bytes, provider=pid),
            cancel_event,
        )
        _raise_if_cancelled(cancel_event)
        texts = []
        content = payload.get("content") if isinstance(payload, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        texts.append(text)
        raw_usage = payload.get("usage") if isinstance(payload, dict) else None
        usage = _empty_usage()
        if isinstance(raw_usage, dict):
            usage = _anthropic_usage(
                prompt_tokens=raw_usage.get("input_tokens"),
                completion_tokens=raw_usage.get("output_tokens"),
                base=usage,
            )
        stop_reason = payload.get("stop_reason") if isinstance(payload, dict) else ""
        return {
            "text": "".join(texts),
            "usage": usage,
            "finish_reason": _anthropic_finish_reason(stop_reason),
        }

    reasoning_params = pid == "openai" and _is_openai_reasoning_model(model)
    body_bytes = _build_body(
        model, messages, temperature, max_tokens, False,
        thinking=thinking, provider=pid, reasoning_params=reasoning_params,
    )
    try:
        payload = _retry_open(
            lambda: _post_json(base_url, api_key, body_bytes, provider=pid),
            cancel_event,
        )
    except LLMError as exc:
        if reasoning_params and exc.status == 400:
            log("推理模型参数不被接受（{msg}），回退 max_tokens 重试一次".format(msg=exc.message))
            body_bytes = _build_body(
                model, messages, temperature, max_tokens, False,
                thinking=thinking, provider=pid, fallback_standard=True,
            )
            payload = _retry_open(
                lambda: _post_json(base_url, api_key, body_bytes, provider=pid),
                cancel_event,
            )
        else:
            raise
    _raise_if_cancelled(cancel_event)

    text = ""
    finish_reason = ""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if isinstance(choices, list) and choices:
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else None
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            text = message["content"]
        reason = choice.get("finish_reason")
        if isinstance(reason, str):
            finish_reason = reason.strip()
    return {
        "text": text,
        "usage": _normalize_usage(
            payload.get("usage") if isinstance(payload, dict) else None
        ),
        "finish_reason": finish_reason,
    }


# ---------------------------------------------------------------------------
# 公开 API：模型列表（失败回退预设，不抛异常）
# ---------------------------------------------------------------------------


def display_name(model_id):
    """模型 id → 展示名（未知模型直接返回 id）。"""
    model_id = (model_id or "").strip()
    return _MODEL_DISPLAY_NAMES.get(model_id, model_id)


def fallback_models(provider=DEFAULT_PROVIDER):
    """该平台的内置模型预设（副本，外部修改不影响注册表）。"""
    return providers.provider_default_models(provider)


def models_fallback_result(provider=DEFAULT_PROVIDER, base_url="", warning=""):
    """构造 models 请求的 fallback 结果（协议 §16.2）。"""
    pid = _provider_id(provider)
    return {
        "provider": pid,
        "models": fallback_models(pid),
        "source": "fallback",
        "base_url": str(base_url or "").strip().rstrip("/"),
        "warning": str(warning or ""),
    }


def list_models(provider=DEFAULT_PROVIDER, api_key="", base_url=""):
    """拉取模型列表（协议 §16.2），失败/无 Key 时回退内置预设而不是抛错。

    返回 `{"provider", "models": [{id,name}], "source": "api|fallback",
    "base_url", "warning"}`。

    v0.6：Codex 订阅平台不联网，直接返回 fallback `default` 模型（无 warning）。
    """
    pid = _provider_id(provider)
    label = _provider_label(pid)
    base = str(base_url or "").strip().rstrip("/")

    if _provider_protocol(pid) == providers.PROTOCOL_CODEX:
        return models_fallback_result(pid, "", "")

    if providers.requires_base_url(pid) and not base:
        return models_fallback_result(
            pid, base,
            "自定义平台必须填写 Base URL：请在设置中填写 OpenAI 兼容服务的地址"
            "（如 https://api.example.com/v1）。",
        )

    if not (api_key or "").strip():
        env_names = " / ".join(providers.provider_env_names(pid)) or providers.GLOBAL_API_KEY_ENV
        return models_fallback_result(
            pid, base,
            "未配置 {label} API Key（环境变量 {env}），使用内置模型列表".format(
                label=label, env=env_names
            ),
        )

    try:
        models = list_models_api(api_key, base, pid)
    except LLMError as exc:
        log("拉取 {label} 模型列表失败：{msg}，使用内置模型列表".format(
            label=label, msg=exc.message))
        return models_fallback_result(
            pid, base,
            "拉取 {label} 模型列表失败：{msg}；已使用内置模型列表".format(
                label=label, msg=exc.message
            ),
        )

    if not models:
        return models_fallback_result(
            pid, base,
            "{label} 未返回任何模型，使用内置模型列表".format(label=label),
        )

    return {
        "provider": pid,
        "models": models,
        "source": "api",
        "base_url": base,
        "warning": "",
    }
