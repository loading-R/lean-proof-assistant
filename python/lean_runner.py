#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地 Lean 校验模块。

对应 PROTOCOL.md §8：
- 环境探测顺序：请求参数 lean_env_path → 环境变量 `LEAN_COACH_ENV` →
  `<project-root>/lean-env` → `~/mathematics_in_lean` → `~/.elan/toolchains/*/bin/lean`
  （最后一种只能校验无 Mathlib 的代码，结果 env 记作 `(core)`）；
- 有 lake 环境时在环境目录执行 `lake env lean --json <tmp>`；
  `lake` 优先从 PATH 找，找不到用 `~/.elan/bin/lake`；
- 默认超时 180s，临时文件固定名 `LeanCoachCheck.lean`，用后删除；
- 解析 `--json` 的每行输出：severity / pos.line / pos.column / caption / data；
- **坐标换算**：Lean 的 `pos.line` 是 1 基、`pos.column` 是 0 基；
  输出给 VS Code 用 `line = pos.line - 1`、`column = pos.column`；
- `ok = 没有 error`（sorry 只是 warning，不算失败）。

只依赖标准库，兼容 Python 3.9+。
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_TIMEOUT_S = 180
TMP_FILENAME = "LeanCoachCheck.lean"
LAKEFILE_NAMES = ("lakefile.toml", "lakefile.lean")
ENV_VAR_NAME = "LEAN_COACH_ENV"
DEFAULT_MATHLIB_ENV = os.path.join(os.path.expanduser("~"), "mathematics_in_lean")
CORE_ENV_NAME = "(core)"

_ELAN_DIR = os.path.join(os.path.expanduser("~"), ".elan")
_ELAN_TOOLCHAINS = os.path.join(_ELAN_DIR, "toolchains")


def log(message):
    """stderr 人读日志（协议要求日志走 stderr，前缀 [python]）。"""
    sys.stderr.write("[python] " + str(message) + "\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# 环境 / 可执行文件探测
# ---------------------------------------------------------------------------


def _is_lake_dir(path):
    """判断目录是否是 lake 工程（含 lakefile.toml 或 lakefile.lean）。"""
    if not path:
        return False
    try:
        if not os.path.isdir(path):
            return False
    except OSError:
        return False
    return any(os.path.isfile(os.path.join(path, name)) for name in LAKEFILE_NAMES)


def _toolchain_lean_bins():
    """返回 ~/.elan/toolchains/*/bin/lean 的候选列表（按名称排序）。"""
    pattern = os.path.join(_ELAN_TOOLCHAINS, "*", "bin", "lean")
    candidates = [path for path in glob.glob(pattern) if os.path.isfile(path)]
    return sorted(candidates)


def _toolchain_lake_bins():
    """返回 ~/.elan/toolchains/*/bin/lake 的候选列表。"""
    pattern = os.path.join(_ELAN_TOOLCHAINS, "*", "bin", "lake")
    candidates = [path for path in glob.glob(pattern) if os.path.isfile(path)]
    return sorted(candidates)


def find_lake():
    """解析 lake 可执行文件：PATH → ~/.elan/bin/lake → elan toolchain 内 lake。"""
    found = shutil.which("lake")
    if found:
        return found
    elan_lake = os.path.join(_ELAN_DIR, "bin", "lake")
    if os.path.isfile(elan_lake):
        return elan_lake
    candidates = _toolchain_lake_bins()
    if candidates:
        return candidates[0]
    return None


def find_core_lean():
    """解析不带 lake 的 lean 可执行文件：elan toolchain → PATH。"""
    candidates = _toolchain_lean_bins()
    if candidates:
        return candidates[0]
    found = shutil.which("lean")
    if found:
        return found
    return None


def _read_toolchain_file(env_dir):
    """读 lake 工程里的 lean-toolchain 文件（不存在返回空串）。"""
    path = os.path.join(env_dir or "", "lean-toolchain")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fp:
            return fp.read().strip()
    except OSError:
        return ""


def _version_of(lean_bin, timeout=10):
    """执行 `lean --version` 解析出 `leanprover/lean4:vX.Y.Z`（尽力而为）。"""
    if not lean_bin:
        return ""
    try:
        completed = subprocess.run(
            [lean_bin, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (completed.stdout or b"").decode("utf-8", errors="replace")
    marker = "version "
    index = text.find(marker)
    if index >= 0:
        version = text[index + len(marker):].split(",")[0].split()[0].strip()
        if version:
            return "leanprover/lean4:v" + version
    return ""


def _detect_toolchain(env_dir, lean_bin=None):
    """探测 toolchain：lake 工程读 lean-toolchain，否则问 lean --version。"""
    from_file = _read_toolchain_file(env_dir)
    if from_file:
        return from_file
    return _version_of(lean_bin) or ""


def is_mathlib_env(env):
    """判断环境里是否有 Mathlib（决定是否自动补 `import Mathlib`）。"""
    if not env:
        return False
    if env.get("kind") == "core":
        return False
    path = env.get("path") or ""
    if not path or path == CORE_ENV_NAME:
        return False
    # 1) 已构建的 Mathlib 包目录
    for sub in (
        os.path.join(path, ".lake", "packages", "mathlib"),
        os.path.join(path, "mathlib"),
        os.path.join(path, ".lake", "build", "lib", "lean", "Mathlib"),
    ):
        if os.path.isdir(sub):
            return True
    # 2) lakefile / lake-manifest 里提到 mathlib
    for name in LAKEFILE_NAMES + ("lake-manifest.json",):
        candidate = os.path.join(path, name)
        if not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, "r", encoding="utf-8", errors="replace") as fp:
                content = fp.read().lower()
        except OSError:
            continue
        if "mathlib" in content:
            return True
    # 3) 目录名兜底
    return "mathematics_in_lean" in os.path.basename(path).lower()


def _lake_env_dict(path, source):
    """构造 lake 环境描述字典。"""
    lake_bin = find_lake()
    lean_bin = ""
    candidates = _toolchain_lean_bins()
    if candidates:
        lean_bin = candidates[0]
    env = {
        "kind": "lake",
        "path": os.path.abspath(path),
        "lake": lake_bin,
        "lean": lean_bin,
        "toolchain": _detect_toolchain(path, lean_bin),
        "source": source,
    }
    env["is_mathlib"] = is_mathlib_env(env)
    return env


def _core_env_dict(source="core"):
    """构造 core（无 lake 工程）环境描述字典。"""
    lean_bin = find_core_lean()
    if not lean_bin:
        return {
            "kind": None,
            "path": "",
            "lake": None,
            "lean": None,
            "toolchain": "",
            "source": source,
            "is_mathlib": False,
        }
    return {
        "kind": "core",
        "path": CORE_ENV_NAME,
        "lake": None,
        "lean": lean_bin,
        "toolchain": _version_of(lean_bin) or "(unknown)",
        "source": source,
        "is_mathlib": False,
    }


def find_env(project_root=None, override=""):
    """按协议 §8 的顺序探测 Lean 环境。

    返回字典：`{"kind": "lake"|"core"|None, "path", "lake", "lean",
    "toolchain", "source", "is_mathlib"}`；找不到任何 Lean 时 kind 为 None。
    """
    # 1) 请求/设置里显式指定的路径
    explicit = (override or "").strip()
    if explicit:
        explicit_path = os.path.abspath(os.path.expanduser(explicit))
        if _is_lake_dir(explicit_path):
            return _lake_env_dict(explicit_path, "request")
        log("忽略无效的 lean_env_path（不是 lake 工程）：{path}".format(path=explicit_path))

    # 2) 环境变量 LEAN_COACH_ENV
    from_env_var = os.environ.get(ENV_VAR_NAME, "").strip()
    if from_env_var:
        env_path = os.path.abspath(os.path.expanduser(from_env_var))
        if _is_lake_dir(env_path):
            return _lake_env_dict(env_path, "env")
        log("忽略无效的 {var}（不是 lake 工程）：{path}".format(var=ENV_VAR_NAME, path=env_path))

    # 3) <project-root>/lean-env
    if project_root:
        project_env = os.path.join(os.path.abspath(project_root), "lean-env")
        if _is_lake_dir(project_env):
            return _lake_env_dict(project_env, "project")

    # 4) ~/mathematics_in_lean
    if _is_lake_dir(DEFAULT_MATHLIB_ENV):
        return _lake_env_dict(DEFAULT_MATHLIB_ENV, "default")

    # 5) 只有 bare lean（无 Mathlib）
    return _core_env_dict()


def describe_env(env):
    """环境描述的中文短文本（用于 status / 日志）。"""
    if not env or env.get("kind") is None:
        return "未找到 Lean 环境"
    if env.get("kind") == "core":
        return "Lean 核心（无 Mathlib）"
    return "{path}（{toolchain}）".format(
        path=env.get("path", ""), toolchain=env.get("toolchain", "")
    )


# ---------------------------------------------------------------------------
# --json 输出解析
# ---------------------------------------------------------------------------


def _text_of_field(value):
    """把 caption / data 字段转成可读文本（支持字符串、数组、字典）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            text = _text_of_field(item)
            if text:
                parts.append(text)
        return "\n".join(parts)
    if isinstance(value, dict):
        for key in ("message", "data", "caption", "text"):
            if key in value:
                text = _text_of_field(value.get(key))
                if text:
                    return text
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return str(value).strip()


def parse_lean_json_line(line):
    """解析一行 Lean `--json` 输出。

    返回 `{"line","column","severity","message"}`（line 已转 0 基，column 已 0 基）
    或 None（不是有效的消息行）。
    """
    text = (line or "").strip()
    if not text or not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    severity = str(payload.get("severity") or "").strip().lower()
    if severity == "information":
        severity = "info"
    if severity not in ("error", "warning", "info"):
        return None

    pos = payload.get("pos")
    if not isinstance(pos, dict):
        pos = {}
    try:
        line_number = int(pos.get("line") or 0)
    except (TypeError, ValueError):
        line_number = 0
    try:
        column_number = int(pos.get("column") or 0)
    except (TypeError, ValueError):
        column_number = 0

    caption = _text_of_field(payload.get("caption"))
    data = _text_of_field(payload.get("data"))
    if caption and data and data not in caption:
        message = caption + "\n" + data
    else:
        message = caption or data
    if not message:
        message = "Lean 检查发现问题（未提供详细信息）"

    return {
        "line": max(line_number - 1, 0),
        "column": max(column_number, 0),
        "severity": severity,
        "message": message,
    }


def parse_lean_output(stdout, stderr=""):
    """解析 Lean 的 stdout（--json 行），返回 `(errors, warnings)`。"""
    errors = []
    warnings = []
    for line in (stdout or "").splitlines():
        item = parse_lean_json_line(line)
        if item is None:
            continue
        if item["severity"] == "error":
            errors.append(item)
        elif item["severity"] == "warning":
            warnings.append(item)
        # info 级别忽略（协议结果里只有 errors / warnings）
    return errors, warnings


def _stderr_tail(stderr, limit=1200):
    """取 stderr 末尾若干字符，用于把 lake / lean 的崩溃信息反馈给用户。"""
    text = (stderr or "").strip()
    if len(text) <= limit:
        return text
    return "……（截断）\n" + text[-limit:]


# ---------------------------------------------------------------------------
# 实际执行校验
# ---------------------------------------------------------------------------


def _build_command(env, tmp_path):
    """根据环境构造执行命令。"""
    lake_bin = env.get("lake")
    lean_bin = env.get("lean")
    if env.get("kind") == "lake" and lake_bin:
        return [lake_bin, "env", "lean", "--json", tmp_path], env.get("path") or None
    if lean_bin:
        return [lean_bin, "--json", tmp_path], env.get("path") or None
    return None, None


def _subprocess_env(env):
    """为子进程准备环境变量：保证 PATH 里能找到 lake / lean。"""
    child_env = dict(os.environ)
    extra_paths = []
    for binary in (env.get("lake"), env.get("lean")):
        if binary:
            extra_paths.append(os.path.dirname(binary))
    elan_bin = os.path.join(_ELAN_DIR, "bin")
    if os.path.isdir(elan_bin):
        extra_paths.append(elan_bin)
    current = child_env.get("PATH", "")
    seen = []
    for path in extra_paths:
        if path and path not in seen:
            seen.append(path)
    child_env["PATH"] = os.pathsep.join(seen + ([current] if current else []))
    child_env.setdefault("LEAN_ABORT_ON_PANIC", "1")
    return child_env


def _empty_result(env, checked, duration_ms=0, exit_code=-1):
    """构造 check_code 的基础结果字典。"""
    return {
        "checked": bool(checked),
        "ok": False,
        "env": (env or {}).get("path", "") if checked else "",
        "toolchain": (env or {}).get("toolchain", ""),
        "errors": [],
        "warnings": [],
        "duration_ms": int(duration_ms),
        "exit_code": int(exit_code),
    }


def _error_item(message):
    """构造一条通用的 error 项（行号 0，便于 VS Code 展示）。"""
    return {"line": 0, "column": 0, "severity": "error", "message": message}


def check_code(code, project_root=None, env=None, timeout_s=None, cancel_event=None):
    """用本地 Lean 校验一段代码，返回协议 §4.4 规定的结果字典。

    参数：
    - `code`：Lean 源码（agent 已按需补好 `import Mathlib`）；
    - `project_root`：用于探测 `<root>/lean-env`；
    - `env`：已探测的环境字典（为空则内部调用 `find_env`）；
    - `timeout_s`：超时秒数（默认 180）；
    - `cancel_event`：`threading.Event`，取消时杀死子进程并返回 cancelled 结果。

    结果字段：checked / ok / env / toolchain / errors / warnings /
    duration_ms / exit_code（取消时额外含 `cancelled: True`）。
    """
    started = time.monotonic()
    if env is None:
        env = find_env(project_root)
    if not env or env.get("kind") is None:
        result = _empty_result(
            env, checked=False, duration_ms=(time.monotonic() - started) * 1000
        )
        result["env"] = ""
        result["errors"] = [
            _error_item(
                "未找到 Lean 环境：请安装 Lean / Mathlib，或在设置里填写 leanEnvPath"
                "（需要包含 lakefile.toml 或 lakefile.lean 的目录）"
            )
        ]
        return result

    command, cwd = _build_command(env, "")
    if not command:
        result = _empty_result(env, checked=False)
        result["errors"] = [_error_item("未找到可用的 lean 可执行文件，请检查 Lean 安装")]
        return result

    try:
        timeout_value = float(timeout_s) if timeout_s else float(DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout_value = float(DEFAULT_TIMEOUT_S)
    if timeout_value <= 0:
        timeout_value = float(DEFAULT_TIMEOUT_S)

    temp_dir = None
    process = None
    try:
        temp_dir = tempfile.mkdtemp(prefix="lean_coach_")
        tmp_path = os.path.join(temp_dir, TMP_FILENAME)
        with open(tmp_path, "w", encoding="utf-8") as fp:
            fp.write(code or "")
        command, cwd = _build_command(env, tmp_path) or (None, None)
        if not command:
            result = _empty_result(env, checked=False)
            result["errors"] = [_error_item("未找到可用的 lean 可执行文件，请检查 Lean 安装")]
            return result

        try:
            process = subprocess.Popen(
                command,
                cwd=cwd if (cwd and os.path.isdir(cwd)) else temp_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_subprocess_env(env),
            )
        except OSError as exc:
            result = _empty_result(
                env, checked=False, duration_ms=(time.monotonic() - started) * 1000
            )
            result["errors"] = [
                _error_item("无法启动 Lean（{cmd}）：{err}".format(cmd=command[0], err=exc))
            ]
            return result

        deadline = time.monotonic() + timeout_value
        while True:
            if cancel_event is not None and cancel_event.is_set():
                _terminate(process)
                process.communicate()
                result = _empty_result(
                    env, checked=True, duration_ms=(time.monotonic() - started) * 1000
                )
                result["cancelled"] = True
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate(process)
                process.communicate()
                result = _empty_result(
                    env, checked=True, duration_ms=(time.monotonic() - started) * 1000
                )
                result["errors"] = [
                    _error_item(
                        "Lean 校验超时（超过 {secs:.0f} 秒），已终止；"
                        "可以增大超时时间或简化代码后重试".format(secs=timeout_value)
                    )
                ]
                result["exit_code"] = -9
                return result
            try:
                stdout_bytes, stderr_bytes = process.communicate(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue

        stdout_text = (stdout_bytes or b"").decode("utf-8", errors="replace")
        stderr_text = (stderr_bytes or b"").decode("utf-8", errors="replace")
        duration_ms = (time.monotonic() - started) * 1000
        exit_code = process.returncode if process is not None else -1
        errors, warnings = parse_lean_output(stdout_text, stderr_text)

        # Lean 非 0 退出但没有任何可解析的 JSON：把 stderr 尾巴作为错误反馈
        if exit_code not in (0, None) and not errors:
            tail = _stderr_tail(stderr_text)
            message = "Lean 校验失败（退出码 {code}）".format(code=exit_code)
            if tail:
                message += "：" + tail
            errors.append(_error_item(message))

        result = {
            "checked": True,
            "ok": len(errors) == 0,
            "env": env.get("path", ""),
            "toolchain": env.get("toolchain", ""),
            "errors": errors,
            "warnings": warnings,
            "duration_ms": int(duration_ms),
            "exit_code": int(exit_code if exit_code is not None else -1),
        }
        return result
    finally:
        if process is not None and process.poll() is None:
            _terminate(process)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _terminate(process):
    """尽力终止子进程（先 terminate，再 kill）。"""
    try:
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
    except OSError:
        pass
