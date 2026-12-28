#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex CLI 客户端（v0.6，对应 PROTOCOL.md §18.2）。

通过本机 Codex CLI 的 **ChatGPT 登录（订阅额度）** 调用模型，不消耗 OpenAI API Key：
- 可执行文件解析优先级：请求 `codex_path` → 环境变量 `CODEX_CLI_PATH` →
  macOS 内置路径 `/Applications/ChatGPT.app/.../codex` → PATH 中的 `codex`；
- 调用前先运行 `codex login status` 快速预检；未登录（非零 / 含 not logged in）直接
  报中文登录提示，不进入 `codex exec` 的 ~20s 重试；
- 执行 `codex exec --json --skip-git-repo-check --ephemeral --color never
  --sandbox read-only --ignore-user-config -C <project_root> [-m <model>] -`，
  prompt 从 stdin 传入；子进程 env 移除 `OPENAI_API_KEY` / `CODEX_API_KEY` /
  `OPENAI_BASE_URL`（避免误用 API Key 计费），保留 `CODEX_HOME`；
- prompt 由 messages 中的 system（含 promptAppend）与对话历史、当前 user 拼成
  清晰文本（带角色标记与“直接回答、不要修改文件”提醒）；
- 解析 stdout JSONL：`thread.started` / `turn.started` 忽略；
  `item.updated` / `item.completed` 中 `item.type == "agent_message"` 取 `item.text`
  （有 `phase` 时仅 `final_answer` 计入；无 phase 全计入；同一 item 的累计文本转增量
  delta）；兼容 `item.type == "message"` 的 `content[].text`；
  `turn.completed` → finish_reason=stop + usage 映射；
  `turn.failed` / `error` → 中文错误（登录相关时附登录提示）；无文本 → 中文错误；
- 取消（`cancel_event`）与超时都会终止子进程。

对外 API：
- `resolve_codex_path(explicit="", env=None)`：解析 CLI 路径，返回 `(path, source)`；
- `check_login_status(codex_path, env=None, timeout_s=None, cancel_event=None)`；
- `build_codex_prompt(messages)`、`build_exec_args(codex_path, model, project_root)`；
- `CodexEventParser`：JSONL 事件 → 增量 delta / usage（纯逻辑，便于单测）；
- `stream_chat(...)`：逐段 yield `{"delta": str}`，结束 yield
  `{"usage": {...}, "finish_reason": "stop"}`；
- `complete_chat(...)`：非流式封装，返回 `{"text", "usage", "finish_reason"}`。

错误统一抛 `CodexError`（中文 message + 协议 code：auth / network / api /
bad_request）；取消抛 `CodexCancelled`。`llm_client` 负责把它们映射为
`LLMError` / `RequestCancelled`，agent 无需感知 Codex 细节。

只依赖标准库，兼容 Python 3.9+。
"""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# macOS 上 ChatGPT.app 内置的 Codex CLI（协议 §18.2 的默认探测路径）
MACOS_BUNDLED_CODEX_PATH = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
    "CodexCLI.app/Contents/MacOS/codex"
)
CODEX_CLI_PATH_ENV = "CODEX_CLI_PATH"

# 单次 exec 的整体超时（秒）；超时终止子进程。测试可传 timeout_s 覆盖。
CODEX_TIMEOUT_S = 600
# `codex login status` 预检超时（真实未登录约 0.05s 返回；不要等 exec 的 ~20s 重试）
LOGIN_STATUS_TIMEOUT_S = 10
# 收到 turn.completed 后等待进程收尾的最长时间（秒）
DRAIN_AFTER_COMPLETED_S = 5.0
# 轮询取消/超时的间隔（秒）
POLL_INTERVAL_S = 0.05
# stderr 保留上限（字符，保留末尾；用于错误信息，避免刷屏）
STDERR_LIMIT = 4000
# 错误详情里展示的 stderr / 消息片段上限
ERROR_DETAIL_LIMIT = 800

# 子进程必须移除的环境变量（避免误用 API Key 计费）；`CODEX_HOME` 必须保留
ENV_BLOCKLIST = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")

# 登录提示（协议 §18.2 规定文案；预检未登录时原样使用）
LOGIN_HINT = (
    "请运行命令「Lean 证明助手：登录 Codex（订阅）」或在终端执行 `codex login`"
    "（选择 Sign in with ChatGPT，使用订阅额度，无需 API Key）。"
)
LOGIN_REQUIRED_MESSAGE = "Codex CLI 未登录：" + LOGIN_HINT

MISSING_CLI_MESSAGE = (
    "未找到 Codex CLI：请在 VS Code 设置中填写 leanProofCoach.codexPath，"
    "或设置环境变量 CODEX_CLI_PATH，或安装 Codex CLI（macOS 的 ChatGPT.app 自带）。"
)

# 给 Codex 的固定提醒：只回答、不改文件（--sandbox read-only 是硬约束，这里再声明）
PROMPT_REMINDER = (
    "请直接回答用户请求，不要修改、创建或删除任何文件；不要执行与回答无关的命令。"
    "最终只输出给用户的回答正文（可使用 ```lean 代码块），不要输出工具调用过程。"
)

# 判断错误是否与登录/鉴权相关（用于在 turn.failed / error / 非零退出时附登录提示）
_AUTH_ERROR_RE = re.compile(
    r"not logged in|not logged|not authenticated|login required|please log ?in|"
    r"\blog ?in\b|\bsign ?in\b|unauthorized|authentication|invalid_grant|"
    r"refresh token|access token|token (?:expired|invalid)|missing bearer|"
    r"api[ _-]?key|401|403|chatgpt account",
    re.IGNORECASE,
)


class CodexError(Exception):
    """Codex CLI 调用失败；`message` 为中文可读文案，`code` 与协议错误码对齐。"""

    def __init__(self, message, code="api", status=None, retryable=False):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.retryable = retryable


class CodexCancelled(Exception):
    """取消信号：llm_client 会把它转换成 `RequestCancelled`。"""


def log(message):
    """stderr 人读日志（协议要求日志走 stderr，前缀 `[python] `）。"""
    try:
        sys.stderr.write("[python] " + str(message) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------------------
# CLI 路径解析 / 环境清理
# ---------------------------------------------------------------------------


def _is_executable_file(path):
    """路径是否是存在且可执行的普通文件。"""
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _candidate_executable(candidate, path_env):
    """把一个候选（绝对/相对路径或命令名）解析成可执行文件路径；无效返回空串。"""
    text = str(candidate or "").strip()
    if not text:
        return ""
    expanded = os.path.expanduser(text)
    has_separator = os.path.sep in expanded or (
        os.path.altsep is not None and os.path.altsep in expanded
    )
    if has_separator:
        return expanded if _is_executable_file(expanded) else ""
    if _is_executable_file(expanded):
        return expanded
    # 纯命令名（例如用户把 codexPath 填成 "codex"）：按 PATH 查找
    if not path_env:
        return ""
    return shutil.which(expanded, path=path_env) or ""


def resolve_codex_path(explicit="", env=None):
    """按协议 §18.2 的优先级解析 Codex CLI 路径。

    顺序：请求 `codex_path` → 环境变量 `CODEX_CLI_PATH` → macOS 内置路径 →
    PATH 中的 `codex`。返回 `(路径, 来源说明)`；全部找不到返回 `("", "")`。
    高优先级候选无效（不存在/不可执行）时继续尝试下一个候选。
    """
    environ = os.environ if env is None else env
    path_env = str(environ.get("PATH") or "")
    candidates = []
    explicit_text = str(explicit or "").strip()
    if explicit_text:
        candidates.append(("codex_path", explicit_text))
    env_path = str(environ.get(CODEX_CLI_PATH_ENV) or "").strip()
    if env_path:
        candidates.append((CODEX_CLI_PATH_ENV, env_path))
    candidates.append(("macOS 内置路径", MACOS_BUNDLED_CODEX_PATH))
    for source, candidate in candidates:
        resolved = _candidate_executable(candidate, path_env)
        if resolved:
            return resolved, source
    which_path = shutil.which("codex", path=path_env) if path_env else None
    if which_path and _is_executable_file(which_path):
        return which_path, "PATH"
    return "", ""


def _missing_cli_error(explicit="", env=None):
    """缺 CLI 时的中文错误（提示设置 codexPath / CODEX_CLI_PATH 或安装 Codex CLI）。"""
    environ = os.environ if env is None else env
    checked = []
    explicit_text = str(explicit or "").strip()
    if explicit_text:
        checked.append("leanProofCoach.codexPath={path}".format(path=explicit_text))
    env_text = str(environ.get(CODEX_CLI_PATH_ENV) or "").strip()
    if env_text:
        checked.append("CODEX_CLI_PATH={path}".format(path=env_text))
    if checked:
        return CodexError(
            "未找到 Codex CLI（已检查 {checked}，但路径不可用）：请在 VS Code 设置中检查 "
            "leanProofCoach.codexPath / 环境变量 CODEX_CLI_PATH，或安装 Codex CLI"
            "（macOS 的 ChatGPT.app 自带）。".format(checked="、".join(checked)),
            code="bad_request",
        )
    return CodexError(MISSING_CLI_MESSAGE, code="bad_request")


def require_codex_path(explicit="", env=None):
    """解析并返回可执行的 Codex CLI 路径；找不到抛中文 `CodexError`。"""
    path, _source = resolve_codex_path(explicit, env=env)
    if path:
        return path
    raise _missing_cli_error(explicit, env=env)


def sanitize_env(env=None):
    """构造子进程环境：移除 API Key 相关变量，保留 `CODEX_HOME` 等其余变量。"""
    source = dict(os.environ if env is None else env)
    blocked = set(ENV_BLOCKLIST)
    for key in list(source.keys()):
        if str(key).upper() in blocked:
            source.pop(key, None)
    return source


# ---------------------------------------------------------------------------
# prompt 拼接 / 命令行参数 / usage 映射
# ---------------------------------------------------------------------------


def _content_to_text(content):
    """把消息 content（字符串 / 数组）统一成文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts)


def build_codex_prompt(messages):
    """把协议 messages（system 若干条 + 历史 + 当前 user）拼成 `codex exec` 的 stdin。

    - 所有 `system` 消息（系统提示词、模式提示词，含 v0.5 promptAppend 追加内容）
      按顺序放进【系统指令】段；
    - 最后一条 user 之前的 user/assistant 作为【对话历史】（带【历史用户】/【历史助手】
      角色标记），最后一条 user 作为【当前用户请求】；
    - 首尾都有“直接回答、不要修改文件”的提醒（配合 --sandbox read-only）。
    """
    systems = []
    dialogue = []  # [(role, content)]
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip().lower()
        if role not in ("system", "user", "assistant"):
            continue
        raw_content = message.get("content")
        if isinstance(raw_content, list):
            content = _content_to_text(raw_content)
        elif raw_content is None:
            content = ""
        else:
            content = str(raw_content)
        if role == "system":
            if content.strip():
                systems.append(content.strip())
        elif content.strip():
            dialogue.append((role, content.rstrip("\n")))

    current_index = -1
    for index in range(len(dialogue) - 1, -1, -1):
        if dialogue[index][0] == "user":
            current_index = index
            break
    if current_index >= 0:
        history = dialogue[:current_index]
        current = dialogue[current_index:]
    else:
        history = dialogue
        current = []

    lines = ["【重要提醒】" + PROMPT_REMINDER, ""]
    if systems:
        if len(systems) == 1:
            lines += ["【系统指令】", systems[0], ""]
        else:
            for index, text in enumerate(systems, 1):
                lines += ["【系统指令 {n}】".format(n=index), text, ""]
    if history:
        lines += ["【对话历史】", ""]
        for role, content in history:
            lines.append("【历史用户】" if role == "user" else "【历史助手】")
            lines += [content, ""]
    lines += ["【当前用户请求】", ""]
    if current:
        for role, content in current:
            if role == "user":
                lines += ["【用户】", content, ""]
            else:
                lines += ["【助手】", content, ""]
    else:
        lines += ["（无）", ""]
    lines.append("请直接回答上面的用户请求，不要修改任何文件。")
    return "\n".join(lines).rstrip() + "\n"


def build_exec_args(codex_path, model="", project_root=""):
    """构造 `codex exec` 参数（协议 §18.2 固定顺序）。

    模型为空或 `default` 时不传 `-m`（由 Codex CLI 自动选择）；其他值传 `-m <model>`。
    末尾的 `-` 表示 prompt 从 stdin 读取。
    """
    args = [
        str(codex_path),
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--ephemeral",
        "--color",
        "never",
        "--sandbox",
        "read-only",
        "--ignore-user-config",
        "-C",
        str(project_root or os.getcwd()),
    ]
    model_name = str(model or "").strip()
    if model_name and model_name.lower() != "default":
        args += ["-m", model_name]
    args.append("-")
    return args


def map_codex_usage(raw):
    """把 `turn.completed.usage` 映射成协议 usage（prompt/completion/total/reasoning）。

    Codex 字段：input_tokens / cached_input_tokens / output_tokens /
    reasoning_output_tokens（cached 已包含在 input 内，不重复计入）。
    """
    if not isinstance(raw, dict):
        return {}

    def _int(key):
        try:
            return int(raw.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    input_tokens = _int("input_tokens")
    output_tokens = _int("output_tokens")
    total_tokens = _int("total_tokens")
    if not total_tokens:
        total_tokens = input_tokens + output_tokens
    return {
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": total_tokens,
        "reasoning_tokens": _int("reasoning_output_tokens"),
    }


def _shorten(text, limit=ERROR_DETAIL_LIMIT):
    """压缩空白并按字符数截断错误详情（保留可读信息，避免刷屏）。"""
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if limit > 0 and len(compact) > limit:
        return compact[:limit] + "…（已截断）"
    return compact


def _detail_suffix(detail):
    """错误信息里的“详细信息”后缀（无详情时返回空串）。"""
    short = _shorten(detail)
    if not short:
        return ""
    return "（详细信息：{detail}）".format(detail=short)


def _looks_like_login_error(text):
    """错误文本是否与登录/鉴权相关（用于附登录提示）。"""
    return bool(_AUTH_ERROR_RE.search(str(text or "")))


def _format_seconds(value):
    """把秒数格式化为可读文本（整数不带小数点）。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return "{:.1f}".format(number)


def format_codex_error(detail="", code="api", prefix="Codex 执行失败"):
    """把错误详情转成中文 `CodexError`；登录相关时改用登录提示（code=auth）。"""
    detail = str(detail or "").strip()
    if detail and _looks_like_login_error(detail):
        return CodexError(
            "Codex CLI 登录状态无效或已过期：" + LOGIN_HINT + _detail_suffix(detail),
            code="auth",
        )
    if detail:
        message = prefix + _detail_suffix(detail)
    else:
        message = prefix + "（Codex CLI 未返回错误详情）"
    return CodexError(message, code=code)


def _timeout_error(timeout_s):
    """exec 整体超时的中文错误。"""
    return CodexError(
        "Codex CLI 调用超时（{sec} 秒），已终止子进程。可以尝试减少上下文、"
        "换用更快的模型或稍后重试。".format(sec=_format_seconds(timeout_s)),
        code="network",
    )


# ---------------------------------------------------------------------------
# JSONL 事件解析（纯逻辑，便于单测）
# ---------------------------------------------------------------------------


def extract_item_text(item, item_type):
    """从 Codex item 提取完整文本；不适用或无文本时返回 None。

    - `agent_message`：优先 `item.text`，兼容 `item.content[]`；
    - `message`：取 `content[].text`（兼容字符串内容）；若带非 assistant 的 role
      则忽略（避免把用户消息当回答）。
    """
    if not isinstance(item, dict):
        return None
    if item_type == "agent_message":
        text = item.get("text")
        if isinstance(text, str) and text:
            return text
        content = item.get("content")
        if isinstance(content, (list, str)):
            content_text = _content_to_text(content)
            if content_text:
                return content_text
        return text if isinstance(text, str) else None
    if item_type == "message":
        role = item.get("role")
        if (
            isinstance(role, str)
            and role.strip()
            and role.strip().lower() not in ("assistant", "agent", "model")
        ):
            return None
        content_text = _content_to_text(item.get("content"))
        if content_text:
            return content_text
        text = item.get("text")
        return text if isinstance(text, str) else None
    return None


def _extract_error_detail(event):
    """从 turn.failed / error 事件提取可读错误详情。"""
    if not isinstance(event, dict):
        return ""
    error = event.get("error")
    if isinstance(error, dict):
        for key in ("message", "detail", "additional_details", "reason", "code"):
            value = error.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        try:
            return json.dumps(error, ensure_ascii=False)
        except (TypeError, ValueError):
            return ""
    if isinstance(error, str) and error.strip():
        return error.strip()
    for key in ("message", "detail", "reason"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


class CodexEventParser:
    """把 `codex exec --json` 的事件流解析成增量 delta、usage 与完成状态。

    关键规则（协议 §18.2）：
    - `thread.started` / `turn.started` 忽略；
    - `item.updated` / `item.completed`：仅 `agent_message`（兼容 `message`）取文本；
      若 item 带 `phase`，只有 `final_answer` 计入；无 `phase` 全部计入；
      同一 item（按 id）的累计文本转换成增量 delta（已发送的内容不会重复）；
    - `turn.completed`：记录 usage，标记完成；
    - `turn.failed` / `error`：抛中文 `CodexError`（登录相关时附登录提示）。
    """

    def __init__(self):
        self.usage = {}
        self.saw_completed = False
        self.text = ""
        self._items = {}

    def feed(self, event):
        """喂入一个已解析的 JSON 事件，返回本次新增的 delta 列表。"""
        if not isinstance(event, dict):
            return []
        event_type = str(event.get("type") or "").strip().lower()
        if event_type in ("thread.started", "turn.started"):
            return []
        if event_type in ("item.updated", "item.completed"):
            return self._feed_item(event, completed=(event_type == "item.completed"))
        if event_type == "turn.completed":
            self.saw_completed = True
            self.usage = map_codex_usage(event.get("usage"))
            return []
        if event_type == "turn.failed":
            raise format_codex_error(
                _extract_error_detail(event), code="api", prefix="Codex 执行失败"
            )
        if event_type == "error":
            raise format_codex_error(
                _extract_error_detail(event), code="api", prefix="Codex 返回错误"
            )
        # 未知事件（未来新增类型等）忽略，保持前向兼容
        return []

    def _feed_item(self, event, completed):
        """处理 item.updated / item.completed；返回增量 delta 列表。"""
        item = event.get("item")
        if not isinstance(item, dict):
            return []
        item_type = str(item.get("type") or "").strip().lower()
        if item_type not in ("agent_message", "message"):
            return []
        text = extract_item_text(item, item_type)
        if text is None:
            return []
        phase = str(item.get("phase") or "").strip().lower()
        if phase and phase != "final_answer":
            # commentary / partial_answer 等非最终内容不计入回答
            return []
        raw_id = item.get("id")
        item_id = str(raw_id).strip() if raw_id not in (None, "") else ""
        if item_id:
            key = "{type}:{id}".format(type=item_type, id=item_id)
        else:
            key = "anon:{type}:{phase}".format(type=item_type, phase=phase)
        state = self._items.get(key)
        # 无 id 的匿名 item 在 completed 后若再有新事件，视为新的 item
        if state is None or (not item_id and state["completed"]):
            state = {"emitted": "", "completed": False}
            self._items[key] = state
        if completed:
            state["completed"] = True
        emitted = state["emitted"]
        if text.startswith(emitted):
            delta = text[len(emitted):]
            if not delta:
                return []
            state["emitted"] = text
            self.text += delta
            return [delta]
        if not emitted.startswith(text):
            # 累计文本出现回退/改写（协议外）：已流出的内容无法撤回，保持已发送文本
            log("Codex 增量文本不连续，已忽略该片段（长度 {old} → {new}）".format(
                old=len(emitted), new=len(text)))
        return []


def _parse_json_line(line):
    """解析一行 JSON；非法/非对象返回 None（容忍 CLI 的杂散输出）。"""
    text = str(line or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# 子进程工具
# ---------------------------------------------------------------------------


def _stop_process(proc, grace_s=1.0):
    """终止子进程并关闭管道（幂等，任何异常都吞掉）。"""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=grace_s)
                except subprocess.TimeoutExpired:
                    pass
    except OSError:
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream is not None:
                stream.close()
        except (OSError, ValueError):
            pass


def _stdout_reader(stream, out_queue):
    """后台线程：逐行读 stdout 放入队列，结束时放 EOF 哨兵。"""
    try:
        if stream is not None:
            for line in iter(stream.readline, ""):
                out_queue.put(("line", line))
    except (OSError, ValueError):
        pass
    finally:
        out_queue.put(("eof", None))


def _stderr_reader(stream, buffer, lock):
    """后台线程：收集 stderr（只保留末尾 STDERR_LIMIT 字符，供错误信息使用）。"""
    try:
        if stream is None:
            return
        for line in iter(stream.readline, ""):
            text = line.rstrip("\r\n")
            with lock:
                buffer.append(text)
                total = sum(len(item) + 1 for item in buffer)
                while total > STDERR_LIMIT and len(buffer) > 1:
                    total -= len(buffer[0]) + 1
                    buffer.pop(0)
    except (OSError, ValueError):
        pass


def _stdin_writer(proc, prompt_text):
    """后台线程：把 prompt 写入子进程 stdin 并关闭（避免大 prompt 阻塞）。"""
    try:
        if proc.stdin is not None:
            proc.stdin.write(prompt_text)
            proc.stdin.flush()
            proc.stdin.close()
    except (BrokenPipeError, OSError, ValueError):
        pass


def _stderr_text(buffer, lock):
    """取出收集到的 stderr 文本。"""
    with lock:
        return "\n".join(buffer).strip()


def _wait_for_exit(proc, deadline=None, cancel_event=None, timeout_s=None):
    """等待子进程退出，期间响应取消与超时；超时抛 `CodexError(network)`。"""
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            raise CodexCancelled()
        if deadline is not None and time.monotonic() >= deadline:
            raise _timeout_error(timeout_s if timeout_s is not None else 0)
        time.sleep(POLL_INTERVAL_S)


# ---------------------------------------------------------------------------
# 登录状态预检
# ---------------------------------------------------------------------------


def check_login_status(codex_path, env=None, timeout_s=None, cancel_event=None):
    """运行 `codex login status` 快速预检；未登录抛中文登录错误（code=auth）。

    协议 §18.2：非零退出或输出含 `not logged in` 即视为未登录，直接失败，
    不进入 `codex exec`（避免 ~20s 重试后才报 401）。
    返回状态输出文本（成功时，便于日志/调试）。
    """
    environ = os.environ if env is None else env
    limit = LOGIN_STATUS_TIMEOUT_S if timeout_s is None else float(timeout_s)
    args = [str(codex_path), "login", "status"]
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=sanitize_env(environ),
        )
    except FileNotFoundError:
        raise _missing_cli_error(env=environ)
    except OSError as exc:
        raise CodexError(
            "无法启动 Codex CLI（{path}）：{err}".format(path=codex_path, err=exc),
            code="bad_request",
        )

    deadline = time.monotonic() + max(0.0, limit)
    stdout = ""
    stderr = ""
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise CodexCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CodexError(
                    "检查 Codex CLI 登录状态超时（{sec} 秒），已终止子进程。"
                    "请稍后重试，或运行 `codex login` 重新登录。".format(
                        sec=_format_seconds(limit)
                    ),
                    code="network",
                )
            try:
                # 3.9 POSIX：TimeoutExpired 后重试 communicate 不会丢失已输出内容
                stdout, stderr = proc.communicate(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        _stop_process(proc)

    output = ((stdout or "") + "\n" + (stderr or "")).strip()
    if proc.returncode != 0 or "not logged in" in output.lower():
        log("Codex CLI 未登录（login status 退出码 {code}）：{out}".format(
            code=proc.returncode, out=_shorten(output, 300) or "无输出"))
        raise CodexError(LOGIN_REQUIRED_MESSAGE, code="auth")
    return output


# ---------------------------------------------------------------------------
# 执行与流式事件解析
# ---------------------------------------------------------------------------


def stream_chat(messages, model="", codex_path="", project_root="", env=None,
                cancel_event=None, timeout_s=None):
    """执行 `codex exec --json` 并逐段 yield 事件（生成器）。

    - 先解析 CLI 路径并运行 `codex login status` 预检；
    - yield `{"delta": str}`；正常结束时 yield `{"usage": {...}, "finish_reason": "stop"}`；
    - 失败抛 `CodexError`（中文）；被取消抛 `CodexCancelled`；
    - 超时/取消/异常都会终止子进程并关闭管道。
    """
    environ = os.environ if env is None else env
    path, source = resolve_codex_path(codex_path, env=environ)
    if not path:
        raise _missing_cli_error(codex_path, env=environ)
    total_timeout = CODEX_TIMEOUT_S if timeout_s is None else float(timeout_s)
    if cancel_event is not None and cancel_event.is_set():
        raise CodexCancelled()

    # ① 快速预检登录状态：未登录直接失败（不进入 exec 的 ~20s 重试）；
    #    预检也计入整体超时（timeout_s 很小时不会在预检上多等）。
    login_timeout = LOGIN_STATUS_TIMEOUT_S
    if total_timeout > 0:
        login_timeout = min(LOGIN_STATUS_TIMEOUT_S, total_timeout)
    check_login_status(
        path, env=environ, timeout_s=login_timeout, cancel_event=cancel_event
    )

    # ② 组装 prompt / 参数 / 子进程环境
    prompt_text = build_codex_prompt(messages)
    args = build_exec_args(path, model=model, project_root=project_root)
    child_env = sanitize_env(environ)
    cwd = None
    if project_root:
        candidate_cwd = str(project_root)
        if os.path.isdir(candidate_cwd):
            cwd = candidate_cwd
    log("调用 Codex CLI：path={path}（来源 {source}）model={model} timeout={timeout}s".format(
        path=path, source=source, model=str(model or "").strip() or "default",
        timeout=_format_seconds(total_timeout),
    ))
    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=child_env,
            cwd=cwd,
        )
    except FileNotFoundError:
        raise _missing_cli_error(codex_path, env=environ)
    except OSError as exc:
        raise CodexError(
            "无法启动 Codex CLI（{path}）：{err}".format(path=path, err=exc),
            code="bad_request",
        )

    out_queue = queue.Queue()
    stderr_buffer = []
    stderr_lock = threading.Lock()
    stdout_thread = threading.Thread(
        target=_stdout_reader, args=(proc.stdout, out_queue), daemon=True,
        name="codex-stdout",
    )
    stderr_thread = threading.Thread(
        target=_stderr_reader, args=(proc.stderr, stderr_buffer, stderr_lock),
        daemon=True, name="codex-stderr",
    )
    stdin_thread = threading.Thread(
        target=_stdin_writer, args=(proc, prompt_text), daemon=True,
        name="codex-stdin",
    )
    stdout_thread.start()
    stderr_thread.start()
    stdin_thread.start()

    parser = CodexEventParser()
    raw_output = []  # 非 JSON 输出（兜底错误详情用）
    started = time.monotonic()
    deadline = started + total_timeout if total_timeout > 0 else None
    drain_deadline = None
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise CodexCancelled()
            now = time.monotonic()
            if parser.saw_completed:
                # 已收到 turn.completed：给进程一点收尾时间，之后不再等
                if drain_deadline is None:
                    drain_deadline = now + DRAIN_AFTER_COMPLETED_S
                if now > drain_deadline:
                    break
            elif deadline is not None and now > deadline:
                raise _timeout_error(total_timeout)
            try:
                kind, payload = out_queue.get(timeout=POLL_INTERVAL_S)
            except queue.Empty:
                if not stdout_thread.is_alive() and out_queue.empty():
                    break
                continue
            if kind == "eof":
                break
            line = str(payload or "").strip()
            if not line:
                continue
            event = _parse_json_line(line)
            if event is None:
                # 非 JSON 行：忽略但保留少量片段，用于退出码错误时的详情
                raw_output.append(line)
                if len(raw_output) > 10:
                    raw_output.pop(0)
                continue
            for delta in parser.feed(event):
                yield {"delta": delta}

        # ③ 等待进程退出并判定结果
        if parser.saw_completed:
            try:
                _wait_for_exit(
                    proc, deadline=time.monotonic() + DRAIN_AFTER_COMPLETED_S,
                    cancel_event=cancel_event,
                    timeout_s=DRAIN_AFTER_COMPLETED_S,
                )
            except CodexError:
                # 已收到 turn.completed：进程收尾超时不再报错，finally 会终止它
                log("Codex CLI 已返回 turn.completed，但进程未及时退出，将强制终止")
        else:
            _wait_for_exit(
                proc, deadline=deadline, cancel_event=cancel_event,
                timeout_s=total_timeout,
            )
        stderr_thread.join(timeout=1.0)
        stderr_text = _stderr_text(stderr_buffer, stderr_lock)
        returncode = proc.returncode
        raw_text = "\n".join(raw_output[-5:])

        if not parser.saw_completed and returncode not in (0, None):
            detail = stderr_text or raw_text or ""
            raise format_codex_error(
                detail,
                code="api",
                prefix="Codex CLI 执行失败（退出码 {code}）".format(code=returncode),
            )

        if not parser.text:
            detail = stderr_text or raw_text or ""
            if detail and _looks_like_login_error(detail):
                raise format_codex_error(
                    detail, code="api",
                    prefix="Codex CLI 没有返回任何正文内容",
                )
            raise CodexError(
                "Codex CLI 没有返回任何正文内容（没有收到 agent_message 文本）。"
                "请重试，或检查 Codex 登录状态与所选模型。" + _detail_suffix(detail),
                code="api",
            )

        if not parser.saw_completed:
            # 协议外兼容：个别版本可能只输出 item.completed 就退出（没有 turn.completed）
            log("Codex CLI 未返回 turn.completed，但已收到正文，按完成处理")

        yield {
            "usage": parser.usage or {},
            "finish_reason": "stop",
        }
    finally:
        _stop_process(proc)
        for thread in (stdin_thread, stdout_thread, stderr_thread):
            try:
                thread.join(timeout=1.0)
            except RuntimeError:
                pass


def complete_chat(messages, model="", codex_path="", project_root="", env=None,
                  cancel_event=None, timeout_s=None):
    """非流式封装：收集 stream_chat 的 deltas，返回 `{text, usage, finish_reason}`。"""
    parts = []
    usage = {}
    finish_reason = "stop"
    for chunk in stream_chat(
        messages=messages,
        model=model,
        codex_path=codex_path,
        project_root=project_root,
        env=env,
        cancel_event=cancel_event,
        timeout_s=timeout_s,
    ):
        if "delta" in chunk:
            parts.append(chunk.get("delta") or "")
        else:
            usage = chunk.get("usage") or usage
            finish_reason = chunk.get("finish_reason") or finish_reason
    return {
        "text": "".join(parts),
        "usage": usage,
        "finish_reason": finish_reason,
    }
