#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lean LSP 常驻客户端：通过 `$/lean/plainGoal` 获取当前目标状态（infoview 数据源）。

对应 PROTOCOL.md §13.2（`lsp_goals` 请求/结果）与 §13.3（chat 上下文里的 goals）：

- 每个 Lean 环境（lake 工程）保持一个**常驻** LSP 子进程：
  启动命令 `[lake, "env", "lean", "--server"]`，cwd = 环境目录，PATH 前加
  `~/.elan/bin`；`lake` 优先 `shutil.which`，找不到用 `~/.elan/bin/lake`
  （复用 lean_runner.find_lake / find_env）；若没有 lake 工程但有 bare lean，
  退化为 `[lean, "--server"]`（core，无 Mathlib）；
- LSP 帧编解码见 `encode_frame` / `read_frame_bytes`（`Content-Length` 头）；
  独立 reader 线程接收消息，用请求 id 表 + 锁做请求/响应配对；
  server→client 请求（client/registerCapability、workspace/configuration、
  各种 `*/refresh`、workspace/workspaceFolders 等）自动应答，notification 忽略/记录；
- `get_goals(...)`：确保 LSP 启动/初始化（首次最多等 60–120s）→ 文件 `didOpen`
  （首次）或 `didChange`（全文 + 版本号）→ 发 `$/lean/plainGoal`；
  结果为 null 时每 250–500ms 轮询重试直到 deadline；进程退出自动重启一次；
- 超时/启动失败/协议错误全部转成 `{ok:false, checked:..., error:<中文>}`，
  **不向调用方抛异常**；`close_all()` 供 server shutdown / EOF 清理；
- 同一 env 的请求用客户端锁串行化，不打断 LSP 消息顺序；空闲超过 10 分钟自动回收。

只依赖标准库与项目内 lean_runner，兼容 Python 3.9+。
"""

import collections
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from urllib.parse import quote, unquote, urlparse

import lean_runner

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 首次查询的默认等待时间（要启动 LSP，且首次 import Mathlib 可能较慢）
DEFAULT_FIRST_TIMEOUT_S = 60.0
#: 常驻 LSP 已就绪后的默认等待时间（协议 §13.2：首次 60s、之后 20s）
DEFAULT_WARM_TIMEOUT_S = 20.0
#: LSP initialize 握手超时（`lake env lean --server` 启动 + 初始化）
INIT_TIMEOUT_S = 120.0
#: 单次 $/lean/plainGoal 请求的等待上限；到期未回则继续按轮询间隔重试
SINGLE_REQUEST_TIMEOUT_S = 15.0
#: plainGoal 返回 null 时的轮询间隔（协议建议 250–500ms）
POLL_INTERVAL_S = 0.35
#: 空闲回收：超过 10 分钟没有请求就关闭该环境的 LSP，省内存
IDLE_TIMEOUT_S = 600.0
#: 每个 LSP 进程保留的 stderr 末尾行数（进程异常退出时写进中文错误里）
MAX_STDERR_LINES = 40
#: 单次结果里 stderr 摘要的最大字符数
STDERR_TAIL_CHARS = 1500

LANGUAGE_ID = "lean4"
CLIENT_NAME = "lean-proof-coach"
CLIENT_VERSION = "0.9.0"
#: elan 的 bin 目录（PATH 里必须有它，`lake env` 才能找到工具链）
ELAN_BIN_DIR = os.path.join(os.path.expanduser("~"), ".elan", "bin")
#: core 环境的显示名（与 lean_runner 保持一致）
CORE_ENV_NAME = lean_runner.CORE_ENV_NAME


def log(message):
    """stderr 人读日志（协议要求日志走 stderr，前缀 `[python] `）。"""
    try:
        sys.stderr.write("[python] " + str(message) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class LeanLspError(Exception):
    """Lean LSP 相关错误基类（get_goals 内部捕获并转成中文 error）。"""


class LspProtocolError(LeanLspError):
    """LSP 帧 / JSON 格式错误。"""


class LspStartError(LeanLspError):
    """LSP 子进程无法启动或初始化失败。"""


class LspProcessDied(LeanLspError):
    """查询过程中 LSP 子进程退出（可重启一次再试）。"""


# ---------------------------------------------------------------------------
# LSP 帧编解码（Content-Length 头 + JSON body）
# ---------------------------------------------------------------------------


def encode_frame(message):
    """把一条 JSON-RPC 消息编码成 LSP 帧（bytes，UTF-8 + Content-Length）。"""
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header = "Content-Length: {length}\r\n\r\n".format(length=len(body))
    return header.encode("ascii") + body


def parse_header_length(header_text):
    """从 LSP 帧头文本解析 Content-Length（字节数）。

    帧头形如 `Content-Length: 123\r\n`（可能还有 Content-Type 等其它行），
    缺少或非法时抛 LspProtocolError。
    """
    length = None
    for line in str(header_text or "").split("\r\n"):
        line = line.strip()
        if not line:
            continue
        name, separator, value = line.partition(":")
        if not separator:
            continue
        if name.strip().lower() == "content-length":
            try:
                length = int(value.strip())
            except (TypeError, ValueError):
                raise LspProtocolError(
                    "LSP 帧头 Content-Length 不是整数：{value}".format(value=value.strip())
                )
            break
    if length is None:
        raise LspProtocolError("LSP 帧头缺少 Content-Length")
    if length < 0:
        raise LspProtocolError("LSP 帧头 Content-Length 为负数：{length}".format(length=length))
    return length


def read_frame_bytes(stream):
    """从二进制流读一个 LSP 帧，返回 body 字节；流已结束返回 None。

    参数 `stream` 需要支持 `readline()` 与 `read(n)`（文件对象 / BytesIO 均可）。
    """
    header_lines = []
    while True:
        line = stream.readline()
        if not line:
            return None  # EOF
        if line in (b"\r\n", b"\n"):
            break
        header_lines.append(line.decode("ascii", errors="replace"))
    length = parse_header_length("".join(header_lines))
    body = b""
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            return None  # body 未读满就 EOF
        body += chunk
    return body


def decode_message(body):
    """把 LSP 帧 body 解码成 dict；非法 JSON 抛 LspProtocolError。"""
    try:
        message = json.loads(body.decode("utf-8", errors="replace"))
    except (TypeError, ValueError) as exc:
        raise LspProtocolError("LSP 消息不是合法 JSON：{err}".format(err=exc))
    if not isinstance(message, dict):
        raise LspProtocolError("LSP 消息不是 JSON 对象")
    return message


# ---------------------------------------------------------------------------
# URI / 坐标等纯函数
# ---------------------------------------------------------------------------


def path_to_uri(path):
    """绝对路径 → file URI（百分号编码，与 VS Code 的 uri.toString() 兼容）。"""
    text = str(path or "").strip()
    if not text:
        return ""
    absolute = os.path.abspath(os.path.expanduser(text))
    # safe="/:"：保留路径分隔符，避免把 / 编码成 %2F（: 兼容 Windows 盘符）
    return "file://" + quote(absolute, safe="/:")


def uri_to_path(uri):
    """file URI → 本地路径（用于日志与错误提示；非 file 协议原样返回解码值）。"""
    text = str(uri or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme == "file":
        path = unquote(parsed.path or "")
        # Windows 盘符：/C:/Users → C:/Users
        if len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        return path
    if scheme:
        return unquote(parsed.path or text)
    return unquote(text)


def normalize_uri(file_uri="", file_path=""):
    """归一化文件 URI：优先 `file_uri`，为空则用 `file_path` 生成。

    - `file_uri` 是 `file:` 开头：原样使用（vs 可能已百分号编码）；
    - `file_uri` 看起来是本地路径：转成 file URI；
    - 都为空：返回空串（调用方返回中文错误）。
    """
    uri_text = str(file_uri or "").strip()
    if uri_text:
        if uri_text.lower().startswith("file:"):
            return uri_text
        return path_to_uri(uri_text)
    path_text = str(file_path or "").strip()
    if path_text:
        return path_to_uri(path_text)
    return ""


def normalize_position(line, character):
    """把 line / character 转成非负整数（LSP 坐标 0 基）；非法值当 0。"""

    def _to_index(value):
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            return 0
        return max(number, 0)

    return _to_index(line), _to_index(character)


def normalize_goal_result(result):
    """把 `$/lean/plainGoal` 的 result 规范化为 `{"goals": [...], "rendered": str}`。

    - goals 必须是 list，元素转字符串；rendered 缺失/非字符串时用 goals 拼一份；
    - 非法输入（None / 非 dict）返回空结果，方便调用方容错。
    """
    if not isinstance(result, dict):
        return {"goals": [], "rendered": ""}
    raw_goals = result.get("goals")
    goals = []
    if isinstance(raw_goals, list):
        for item in raw_goals:
            if item is None:
                continue
            text = item if isinstance(item, str) else str(item)
            if text.strip():
                goals.append(text)
    rendered = result.get("rendered")
    rendered = rendered if isinstance(rendered, str) else ""
    if not rendered and goals:
        rendered = "```lean\n" + "\n\n".join(goals) + "\n```"
    return {"goals": goals, "rendered": rendered}


def is_lake_dir(path):
    """判断目录是否是 lake 工程（含 lakefile.toml / lakefile.lean）。"""
    if not path:
        return False
    try:
        if not os.path.isdir(path):
            return False
    except OSError:
        return False
    return any(
        os.path.isfile(os.path.join(path, name)) for name in lean_runner.LAKEFILE_NAMES
    )


def env_key(env):
    """缓存键：同一 kind + 同一环境路径共用一个 LSP 进程。"""
    kind = (env or {}).get("kind") or "none"
    path = (env or {}).get("path") or ""
    return "{kind}:{path}".format(kind=kind, path=path)


def _parse_timeout(timeout_s):
    """解析 timeout_s：非法/非正数返回 None（表示按协议默认策略）。"""
    if timeout_s is None:
        return None
    try:
        value = float(timeout_s)
    except (TypeError, ValueError):
        return None
    if value != value or value <= 0:  # NaN / 非正数
        return None
    return min(value, 600.0)


def _stderr_tail_text(lines):
    """把保留的 stderr 行合成一段短文本（失败时给用户/日志看）。"""
    text = "\n".join([line for line in lines if line])
    if len(text) <= STDERR_TAIL_CHARS:
        return text
    return "……（截断）\n" + text[-STDERR_TAIL_CHARS:]


def _subprocess_env(env):
    """构造 LSP 子进程环境变量：把 lake / lean / elan 的目录放到 PATH 最前面。"""
    child_env = dict(os.environ)
    extra_paths = []
    for binary in ((env or {}).get("lake"), (env or {}).get("lean")):
        if binary:
            directory = os.path.dirname(binary)
            if directory and directory not in extra_paths:
                extra_paths.append(directory)
    if os.path.isdir(ELAN_BIN_DIR) and ELAN_BIN_DIR not in extra_paths:
        extra_paths.append(ELAN_BIN_DIR)
    current = child_env.get("PATH", "")
    child_env["PATH"] = os.pathsep.join(extra_paths + ([current] if current else []))
    child_env.setdefault("PYTHONUNBUFFERED", "1")
    return child_env


# ---------------------------------------------------------------------------
# 常驻 LSP 客户端（每个 env 一个）
# ---------------------------------------------------------------------------


class LeanLspClient:
    """管理一个 `lake env lean --server` 常驻子进程的 LSP 客户端。

    线程安全：`ensure_started` 用 `_start_lock`，`query_goal` 用 `_query_lock`
    （同一 env 的请求串行化）；reader 线程只做消息分发，写操作统一走 `_write_lock`。
    """

    def __init__(self, env):
        self.env = dict(env or {})
        self.key = env_key(self.env)
        self._proc = None
        self._reader = None
        self._stderr_reader = None
        self._write_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._query_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending = {}  # id -> {"event": Event, "msg": dict|None, "error": str|None}
        self._id_lock = threading.Lock()
        self._next_id = 0
        self._opened = {}  # uri -> {"version": int, "text": str}
        self._stderr_tail = collections.deque(maxlen=MAX_STDERR_LINES)
        self._log_messages = collections.deque(maxlen=20)
        self._notification_counts = collections.Counter()
        self._dead = False
        self._death_reason = ""
        self._fatal_error = ""
        self.goal_requests = 0
        self.server_requests = 0
        self.in_use = 0
        self.last_used = time.monotonic()
        self.started_at = 0.0

    # -- 进程生命周期 -------------------------------------------------

    def is_alive(self):
        """LSP 子进程是否仍在运行且未关闭。"""
        proc = self._proc
        if proc is None or self._dead:
            return False
        try:
            return proc.poll() is None
        except OSError:
            return False

    def ensure_started(self, init_timeout_s=INIT_TIMEOUT_S):
        """确保子进程已启动并完成 initialize 握手（可重复调用，线程安全）。"""
        with self._start_lock:
            if self.is_alive():
                return
            if self._fatal_error:
                raise LspStartError(self._fatal_error)
            self._start_process()
            try:
                self._handshake(init_timeout_s)
            except Exception:
                self.close(quiet=True)
                raise

    def _command_and_cwd(self):
        """根据环境构造 LSP 启动命令与工作目录。"""
        kind = self.env.get("kind")
        env_path = self.env.get("path") or ""
        lean_bin = self.env.get("lean")
        lake_bin = self.env.get("lake") or lean_runner.find_lake()
        if kind == "lake" and lake_bin and env_path and os.path.isdir(env_path):
            return [lake_bin, "env", "lean", "--server"], env_path
        if kind == "lake" and lean_bin and env_path:
            # 有 lake 工程但找不到 lake 可执行文件：退化为直接 lean --server
            # （仍可能拿到无 Mathlib 的 core 能力）
            return [lean_bin, "--server"], env_path if os.path.isdir(env_path) else None
        if lean_bin:
            return [lean_bin, "--server"], None
        return None, None

    def _start_process(self):
        """启动子进程 + reader / stderr 线程（不包含 initialize 握手）。"""
        command, cwd = self._command_and_cwd()
        if not command:
            self._fatal_error = (
                "未找到可用的 lake / lean 可执行文件：请安装 Lean（elan）后重试"
            )
            raise LspStartError(self._fatal_error)
        log(
            "启动 Lean LSP：{cmd}（cwd={cwd}）".format(
                cmd=" ".join(command), cwd=cwd or "<继承>"
            )
        )
        self._stderr_tail.clear()
        self._log_messages.clear()
        self._notification_counts.clear()
        self._opened = {}
        self._dead = False
        self._death_reason = ""
        try:
            proc = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_subprocess_env(self.env),
            )
        except OSError as exc:
            self._fatal_error = "启动 Lean LSP 失败（{cmd}）：{err}".format(
                cmd=command[0], err=exc
            )
            raise LspStartError(self._fatal_error)
        self._proc = proc
        self.started_at = time.monotonic()
        self._reader = threading.Thread(
            target=self._reader_loop,
            args=(proc,),
            name="lean-lsp-reader",
            daemon=True,
        )
        self._reader.start()
        self._stderr_reader = threading.Thread(
            target=self._stderr_loop,
            args=(proc,),
            name="lean-lsp-stderr",
            daemon=True,
        )
        self._stderr_reader.start()

    def _handshake(self, init_timeout_s):
        """LSP initialize → initialized 握手。"""
        response = self.request("initialize", self._initialize_params(), init_timeout_s)
        if response is None:
            raise LspStartError(
                "Lean LSP 初始化超时（超过 {secs:.0f} 秒），"
                "请确认 leanEnvPath 指向可用的 lake 工程（首次启动较慢）".format(
                    secs=init_timeout_s
                )
            )
        error = response.get("error")
        if error:
            message = str((error or {}).get("message") or error)
            raise LspStartError("Lean LSP 初始化失败：{msg}".format(msg=message))
        try:
            self._send_notification("initialized", {})
        except LspProcessDied as exc:
            raise LspStartError("Lean LSP 初始化后进程退出：{err}".format(err=exc))
        log("Lean LSP 初始化完成（env={env}）".format(env=self.env.get("path") or ""))

    def _initialize_params(self):
        """构造 initialize 参数（rootUri / workspaceFolders 指向 lake 工程）。"""
        env_path = self.env.get("path") or ""
        root_uri = ""
        workspace_folders = None
        if self.env.get("kind") == "lake" and env_path and os.path.isdir(env_path):
            root_uri = path_to_uri(env_path)
            workspace_folders = [
                {"uri": root_uri, "name": os.path.basename(env_path) or "lean-env"}
            ]
        return {
            "processId": os.getpid(),
            "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
            "locale": "en",
            "rootPath": env_path if root_uri else None,
            "rootUri": root_uri or None,
            "capabilities": {
                "workspace": {
                    "workspaceFolders": True,
                    "configuration": True,
                },
                "textDocument": {
                    "synchronization": {
                        "dynamicRegistration": False,
                        "willSave": False,
                        "willSaveWaitUntil": False,
                        "didSave": False,
                    },
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "publishDiagnostics": {"relatedInformation": False},
                },
                "window": {"workDoneProgress": True},
            },
            "workspaceFolders": workspace_folders,
            "trace": "off",
        }

    def close(self, quiet=False):
        """关闭 LSP 子进程：先发 shutdown / exit，超时则 terminate → kill。"""
        proc = self._proc
        self._proc = None
        self._dead = True
        self._death_reason = self._death_reason or "Lean LSP 已被关闭"
        self._wake_pending(self._death_reason)
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    self._write_raw(
                        encode_frame(
                            {"jsonrpc": "2.0", "id": self._new_request_id(),
                             "method": "shutdown", "params": None}
                        ),
                        proc,
                    )
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline and proc.poll() is None:
                        time.sleep(0.05)
                except (OSError, ValueError, LspProcessDied):
                    pass
                try:
                    if proc.poll() is None:
                        self._write_raw(
                            encode_frame({"jsonrpc": "2.0", "method": "exit", "params": None}),
                            proc,
                        )
                except (OSError, ValueError, LspProcessDied):
                    pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        try:
                            proc.kill()
                        except OSError:
                            pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except (OSError, ValueError):
                    pass
        if not quiet:
            log("Lean LSP 已关闭（env={env}）".format(env=self.env.get("path") or ""))

    def death_reason(self):
        """进程退出原因（含 stderr 末尾），用于中文错误提示。"""
        return self._death_reason or "Lean LSP 进程已退出"

    # -- 底层收发 -----------------------------------------------------

    def _new_request_id(self):
        with self._id_lock:
            self._next_id += 1
            return self._next_id

    def _write_raw(self, data, proc=None):
        """向 LSP 子进程 stdin 写一帧（加锁；失败视为进程已退出）。"""
        target = proc if proc is not None else self._proc
        if target is None or target.stdin is None or target.poll() is not None:
            raise LspProcessDied(self.death_reason())
        try:
            target.stdin.write(data)
            target.stdin.flush()
        except (OSError, ValueError) as exc:
            raise LspProcessDied(
                "向 Lean LSP 发送消息失败：{err}".format(err=exc)
            )

    def _send(self, message):
        """发送一条 JSON-RPC 消息（帧编码 + 写锁）。"""
        with self._write_lock:
            self._write_raw(encode_frame(message))

    def _send_notification(self, method, params):
        """发送一条 notification（无 id）。"""
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params, timeout_s=SINGLE_REQUEST_TIMEOUT_S):
        """发一条 JSON-RPC 请求并等待响应。

        - 正常返回响应 dict（可能含 result 或 error）；
        - 超时返回 None（响应稍后到达会被忽略）；
        - 进程已退出抛 LspProcessDied。
        """
        if not self.is_alive():
            raise LspProcessDied(self.death_reason())
        request_id = self._new_request_id()
        entry = {"event": threading.Event(), "msg": None, "error": None}
        with self._pending_lock:
            self._pending[request_id] = entry
        try:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            )
        except LspProcessDied:
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise
        finished = entry["event"].wait(timeout_s)
        with self._pending_lock:
            self._pending.pop(request_id, None)
        if not finished:
            return None
        if entry["error"]:
            raise LspProcessDied(entry["error"])
        return entry["msg"]

    # -- reader / stderr 线程 -----------------------------------------

    def _reader_loop(self, proc):
        """持续读 LSP 帧，分发 response / server→client request / notification。"""
        stdout = proc.stdout
        try:
            while not self._dead and stdout is not None:
                try:
                    body = read_frame_bytes(stdout)
                except LspProtocolError as exc:
                    log("Lean LSP 帧解析失败：{err}".format(err=exc))
                    break
                except (OSError, ValueError):
                    break
                if body is None:
                    break
                try:
                    message = decode_message(body)
                except LspProtocolError as exc:
                    log("Lean LSP 消息解析失败（已忽略）：{err}".format(err=exc))
                    continue
                try:
                    self._handle_message(message)
                except Exception as exc:  # noqa: BLE001 —— 单条消息异常不能停掉 reader
                    log("处理 Lean LSP 消息时异常（已忽略）：{err}".format(err=exc))
        finally:
            self._mark_dead("Lean LSP 进程已退出", proc)

    def _stderr_loop(self, proc):
        """收集子进程 stderr 末尾若干行（进程异常退出时写进中文错误）。"""
        stderr = proc.stderr
        try:
            if stderr is not None:
                for raw in stderr:
                    text = raw.decode("utf-8", errors="replace").rstrip()
                    if text:
                        self._stderr_tail.append(text)
        except (OSError, ValueError):
            pass

    def _wake_pending(self, reason):
        """唤醒所有等待响应的请求线程（进程退出/关闭时用）。"""
        with self._pending_lock:
            entries = list(self._pending.values())
        for entry in entries:
            entry["error"] = reason
            entry["event"].set()

    def _mark_dead(self, reason, proc):
        """标记进程已退出，并唤醒所有等待中的请求。"""
        if proc is not None and self._proc is not None and proc is not self._proc:
            return  # 旧进程的 reader 迟到，忽略
        if self._dead and self._death_reason:
            return
        self._dead = True
        tail = _stderr_tail_text(self._stderr_tail)
        self._death_reason = reason + ("；stderr：\n" + tail if tail else "")
        self._wake_pending(self._death_reason)

    def _handle_message(self, message):
        """分发一条已解析的 LSP 消息。"""
        has_id = "id" in message
        has_method = "method" in message
        if has_id and has_method:
            # server → client 请求：必须应答，否则 Lean server 可能阻塞
            self._answer_server_request(message)
            return
        if has_method:
            self._handle_notification(message)
            return
        if has_id:
            with self._pending_lock:
                entry = self._pending.get(message.get("id"))
            if entry is None:
                return  # 已经超时/被取消的响应
            entry["msg"] = message
            entry["event"].set()

    def _answer_server_request(self, message):
        """应答 server→client 请求（统一回 null / 空结果）。"""
        method = str(message.get("method") or "")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if method == "workspace/configuration":
            items = params.get("items")
            items = items if isinstance(items, list) else []
            result = [None for _ in items]
        elif method == "workspace/workspaceFolders":
            result = self._workspace_folders()
        else:
            # client/registerCapability、window/workDoneProgress/create、
            # workspace/inlayHint/refresh、workspace/codeLens/refresh 等：
            # 返回 null 即视为成功（协议 §13.2 要求一律回空结果）
            result = None
        try:
            self._send({"jsonrpc": "2.0", "id": message.get("id"), "result": result})
            self.server_requests += 1
        except LspProcessDied:
            pass

    def _workspace_folders(self):
        """应答 workspace/workspaceFolders 请求时返回的工程目录。"""
        env_path = self.env.get("path") or ""
        if self.env.get("kind") == "lake" and env_path and os.path.isdir(env_path):
            return [{"uri": path_to_uri(env_path), "name": os.path.basename(env_path)}]
        return []

    def _handle_notification(self, message):
        """处理 notification：只记录少量信息，不做业务处理。"""
        method = str(message.get("method") or "")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        self._notification_counts[method] += 1
        if method == "window/logMessage":
            text = str(params.get("message") or "").strip()
            if text:
                self._log_messages.append(text)
        # 其余（$/lean/fileProgress、textDocument/publishDiagnostics、$/progress…）
        # 一律忽略：plainGoal 用轮询兜住"还在处理"的情况。

    # -- 文件同步与查询 -----------------------------------------------

    def _ensure_file(self, uri, text):
        """首次 didOpen、内容变化时 didChange（全文 + 版本号）；内容没变则跳过。"""
        current = self._opened.get(uri)
        if current is None:
            version = 1
            self._send_notification(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": uri,
                        "languageId": LANGUAGE_ID,
                        "version": version,
                        "text": text,
                    }
                },
            )
            self._opened[uri] = {"version": version, "text": text}
            return
        if current.get("text") == text:
            return
        version = int(current.get("version") or 1) + 1
        self._send_notification(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}],
            },
        )
        self._opened[uri] = {"version": version, "text": text}

    def query_goal(self, uri, text, line, character, deadline):
        """同步文件后反复请求 `$/lean/plainGoal`，返回归一化结果或 None（超时）。

        同一 env 的请求由 `_query_lock` 串行化；进程退出抛 LspProcessDied。
        """
        with self._query_lock:
            self.ensure_started()
            self._ensure_file(uri, text)
            raw = self._plain_goal_loop(uri, line, character, deadline)
        if raw is None:
            return None
        self.goal_requests += 1
        return normalize_goal_result(raw)

    def _plain_goal_loop(self, uri, line, character, deadline):
        """轮询 $/lean/plainGoal，直到拿到非 null result 或 deadline 到期。"""
        params = {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": character},
        }
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            response = self.request(
                "$/lean/plainGoal",
                params,
                min(remaining, SINGLE_REQUEST_TIMEOUT_S),
            )
            if response is not None:
                error = response.get("error")
                if error:
                    message = str((error or {}).get("message") or error)
                    lowered = message.lower()
                    if "content modified" in lowered or "cancelled" in lowered:
                        # 文件还在处理：稍后重试
                        time.sleep(min(POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
                        continue
                    raise LeanLspError("Lean LSP 返回错误：{msg}".format(msg=message))
                result = response.get("result")
                if result is not None:
                    return result
            # result 为 null：服务器还没处理完（或该位置暂无目标），继续轮询
            sleep_s = min(POLL_INTERVAL_S, max(0.0, deadline - time.monotonic()))
            if sleep_s > 0:
                time.sleep(sleep_s)

    def stats(self):
        """调试用统计信息。"""
        return {
            "env": self.env.get("path") or "",
            "alive": self.is_alive(),
            "goal_requests": self.goal_requests,
            "server_requests": self.server_requests,
            "notifications": dict(self._notification_counts),
        }


# ---------------------------------------------------------------------------
# 客户端注册表（按 env 复用常驻进程）
# ---------------------------------------------------------------------------

_clients = {}
_clients_lock = threading.Lock()


def _reap_idle_clients_locked(now):
    """在持有 _clients_lock 时挑出空闲超时的客户端（调用方负责 close）。"""
    stale = []
    for key, client in list(_clients.items()):
        if client.in_use == 0 and (now - client.last_used) > IDLE_TIMEOUT_S:
            _clients.pop(key, None)
            stale.append(client)
    return stale


@contextlib.contextmanager
def _lease_client(env):
    """借出一个 env 对应的客户端（没有则创建），退出时归还。

    yield `(client, created)`；`created=True` 表示这次新建了客户端
    （用于决定首次查询的默认超时）。
    """
    key = env_key(env)
    created = False
    stale = []
    with _clients_lock:
        stale.extend(_reap_idle_clients_locked(time.monotonic()))
        client = _clients.get(key)
        if client is not None and not client.is_alive():
            _clients.pop(key, None)
            stale.append(client)
            client = None
        if client is None:
            client = LeanLspClient(env)
            _clients[key] = client
            created = True
        client.in_use += 1
    for old in stale:
        old.close(quiet=True)
    try:
        yield client, created
    finally:
        if client is not None:
            with _clients_lock:
                client.in_use = max(0, client.in_use - 1)
                client.last_used = time.monotonic()


def _drop_client(client):
    """从注册表移除并关闭一个客户端（进程退出 / 启动失败时用）。"""
    if client is None:
        return
    with _clients_lock:
        for key, item in list(_clients.items()):
            if item is client:
                _clients.pop(key, None)
    client.close(quiet=True)


def active_client_count():
    """当前常驻的 LSP 客户端数量（测试/诊断用）。"""
    with _clients_lock:
        return len(_clients)


def client_stats():
    """所有常驻客户端的调试统计（测试/诊断用）。"""
    with _clients_lock:
        clients = list(_clients.values())
    return [client.stats() for client in clients]


def close_all():
    """关闭所有常驻 LSP 客户端（server shutdown / EOF 时调用）。"""
    with _clients_lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        try:
            client.close(quiet=True)
        except Exception as exc:  # noqa: BLE001 —— 清理阶段绝不抛异常
            log("关闭 Lean LSP 失败：{err}".format(err=exc))
    if clients:
        log("已关闭 {count} 个 Lean LSP 会话".format(count=len(clients)))


# ---------------------------------------------------------------------------
# 环境解析
# ---------------------------------------------------------------------------


def resolve_env(project_root=None, env_path=""):
    """解析 Lean 环境，返回 `(env, error)`。

    - `env_path` 显式指定但不是 lake 工程：直接返回中文错误（不静默回退，
      避免用户填错路径后看到意外的默认环境）；
    - 其余情况走 lean_runner.find_env（§8 的探测顺序）；
    - 找不到任何 Lean 环境返回中文错误。
    """
    explicit = str(env_path or "").strip()
    if explicit:
        explicit_path = os.path.abspath(os.path.expanduser(explicit))
        if not is_lake_dir(explicit_path):
            return None, (
                "未找到 Lean lake 工程：{path}（目录需包含 lakefile.toml 或 "
                "lakefile.lean）".format(path=explicit_path)
            )
    try:
        env = lean_runner.find_env(project_root, explicit)
    except Exception as exc:  # noqa: BLE001 —— 探测失败也转成中文错误
        return None, "探测 Lean 环境失败：{err}".format(err=exc)
    if not env or env.get("kind") is None:
        return None, (
            "未找到 Lean lake 工程：请安装 Lean / Mathlib，或在设置里填写 "
            "leanEnvPath（需要包含 lakefile.toml 或 lakefile.lean 的目录）"
        )
    return env, ""


# ---------------------------------------------------------------------------
# 对外主函数
# ---------------------------------------------------------------------------


def get_goals(project_root=None, env_path="", file_path="", file_uri="",
              file_content="", line=0, character=0, timeout_s=60):
    """获取 `file_path` 指定位置的目标状态（PROTOCOL §13.2 / §4.4）。

    参数：
    - `project_root`：项目根目录（用于自动探测 `<root>/lean-env`）；
    - `env_path`：显式 Lean 环境路径，空则按 §8 自动探测；
    - `file_path` / `file_uri`：至少给一个；LSP 坐标 line / character 为 0 基；
    - `file_content`：整份文件内容（didOpen / didChange 用，不能为空）；
    - `timeout_s`：等待目标状态的总超时；显式传 `None` 时按协议自动选择
      （首次 60s、常驻后 20s）；默认 60s。

    返回 `{ok, checked, goals, rendered, file_path, line, character, env,
    elapsed_ms, error}`；任何失败都只体现在 `ok=false, error=<中文>`，
    不抛异常。
    """
    started = time.monotonic()
    line, character = normalize_position(line, character)
    uri = normalize_uri(file_uri, file_path)
    text = file_content if isinstance(file_content, str) else ""
    result = {
        "ok": False,
        "checked": False,
        "goals": [],
        "rendered": "",
        "file_path": str(file_path or ""),
        "line": line,
        "character": character,
        "env": "",
        "elapsed_ms": 0,
        "error": "",
    }

    def finish(error=""):
        """填充耗时后返回结果（error 为空表示成功）。"""
        result["error"] = error or ""
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return result

    if not uri:
        return finish("lsp_goals 请求缺少 file_path / file_uri，无法定位 Lean 文件")
    if not text.strip():
        return finish("lsp_goals 请求缺少 file_content（需要传整份文件内容）")

    env, env_error = resolve_env(project_root, env_path)
    if env_error:
        return finish(env_error)
    result["env"] = env.get("path") or ""

    parsed_timeout = _parse_timeout(timeout_s)
    auto_timeout = parsed_timeout is None
    deadline = None
    last_error = ""
    for attempt in (1, 2):
        try:
            with _lease_client(env) as (client, created):
                if deadline is None:
                    if auto_timeout:
                        timeout_value = (
                            DEFAULT_FIRST_TIMEOUT_S if created else DEFAULT_WARM_TIMEOUT_S
                        )
                    else:
                        timeout_value = parsed_timeout
                    deadline = time.monotonic() + timeout_value
                elif time.monotonic() >= deadline:
                    return finish(
                        last_error or "Lean LSP 查询超时，请稍后重试（首次启动可能较慢）"
                    )
                try:
                    client.ensure_started()
                    result["checked"] = True
                    goal = client.query_goal(uri, text, line, character, deadline)
                except LspStartError as exc:
                    _drop_client(client)
                    return finish(str(exc))
                except LspProcessDied as exc:
                    # 进程在启动/查询过程中退出：丢弃后自动重启一次
                    _drop_client(client)
                    if attempt == 1:
                        last_error = (
                            "Lean LSP 进程意外退出（{err}），正在自动重启并重试".format(
                                err=_short_error(exc)
                            )
                        )
                        log(last_error)
                        continue
                    return finish(
                        "Lean LSP 进程再次退出（{err}），请稍后重试".format(
                            err=_short_error(exc)
                        )
                    )
                except LeanLspError as exc:
                    return finish(str(exc))
                if goal is None:
                    return finish(
                        "Lean LSP 正在处理，当前位置暂时没有目标状态，请稍后重试"
                        "（已等待 {secs:.1f} 秒）".format(
                            secs=time.monotonic() - started
                        )
                    )
                result["ok"] = True
                result["checked"] = True
                result["goals"] = list(goal.get("goals") or [])
                result["rendered"] = goal.get("rendered") or ""
                return finish("")
        except Exception as exc:  # noqa: BLE001 —— 兜底：任何异常都转成中文错误
            return finish("Lean LSP 查询异常：{err}".format(err=_short_error(exc)))
    return finish(last_error or "Lean LSP 查询失败，请稍后重试")


def _short_error(exc, limit=500):
    """把异常转成一段可放进中文错误里的短文本。"""
    text = str(exc or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "……"
