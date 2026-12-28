#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mathlib 定理名查证（v0.8，PROTOCOL.md §20.1）。

两条查证通道：

1. **本地 Lean `#check`（权威）**：生成临时 `.lean`（`import Mathlib` + 每个名字
   一行 `#check @<name>`），在 Lean 工程目录运行 `lake env lean --json <tmp>`，
   解析 JSONL：
   - `severity=information` 的 `data`（`name : type`）→ found + 完整 type；
   - `severity=error` / `Unknown constant` / `Unknown identifier` → missing；
   - 也兼容 stderr / 非 JSON 的纯文本行（不依赖 `--json` 输出格式）。
   超时 / 无 Lean 环境 / 无 Mathlib → `local_verified=false` + 可读错误，不抛异常。
2. **Loogle（外部 Mathlib 声明查询接口）**：
   `GET https://loogle.lean-lang.org/json?q=<urlencoded>`；
   可用环境变量 `LEAN_COACH_LOOGLE_URL` 覆盖（自建镜像 / 测试）；
   超时约 12s；解析 `{count, header, hits:[{name,type,module,doc}], error, suggestions}`；
   网络失败 / 超时 / 非 JSON → `ok=false` + 可读错误，不抛异常。

`lookup()` 合并两条通道（PROTOCOL §20.1 / §20.2）：

- 本地 `#check` 成功 → `verified`（`source:"local"`，`verified:true`，type 用本地；
  若 Loogle 有同名命中则补上 `module` / `doc`）；
- 本地判否（missing）的名字 → `missing`（`{name, reason}`）；
- 本地判否但 Loogle 有同名命中 → 仍进 `missing`，对应 `related` 条目带
  `local_missing:true`；
- Loogle 命中且不在 `verified` 里 → `related`（`source:"loogle"`，`verified:false`），
  按 Loogle 命中顺序去重；
- `verified` 按输入 names 顺序；`related` 按 Loogle 顺序；结果按 name 去重；
- `local_verified` / `loogle_ok` 汇总；`errors` 聚合可读错误；`ok` 仅在参数
  结构性非法（类型/数量/长度）时为 false；任何通道失败都只降级不抛异常。

`suggest_for_names()` 用于 fill_mechanical 的未知名修复：对每个 missing 名生成
Loogle 查询（原名 / 末段 / 下划线片段 / 引号末段），合并 related（≤8）。
`suggest_queries_for_names()` 只生成查询字符串（供 `lookup(queries=...)` 复用）。

本地验证结果有进程内短缓存（`OrderedDict` LRU，key = 环境 path/toolchain + names，
TTL 300s，最多 64 条）；`clear_verify_cache()` 供测试清空。

只依赖标准库，兼容 Python 3.9+。
"""

import copy
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

import i18n
import lean_runner

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_LOOGLE_URL = "https://loogle.lean-lang.org/json"
LOOGLE_URL_ENV = "LEAN_COACH_LOOGLE_URL"
LOOGLE_TIMEOUT_S = 12
LOCAL_TIMEOUT_S = 60

MAX_NAMES = 10
MAX_QUERIES = 6
MAX_QUERY_CHARS = 300
MAX_NAME_CHARS = 300

# 本地验证缓存（进程内 LRU + TTL）
VERIFY_CACHE_MAX = 64
VERIFY_CACHE_TTL_S = 300.0

# 名字：可带 `@` 前缀；主体只允许 [A-Za-z_][\w'.]*（\w 含数字/下划线；允许点与撇号）
_NAME_RE = re.compile(r"^[A-Za-z_][\w'.]*$")
_MAX_NAME_LEN = MAX_NAME_CHARS

# Lean `#check` 输出里 "name : type" 的分隔（只切第一处 " : "）
_TYPE_SEP = " : "

# 未知名错误（Lean 4.30 实测格式 + 常见变体）
_UNKNOWN_NAME_PATTERNS = (
    re.compile(r"Unknown\s+constant\s+`([^`]+)`", re.IGNORECASE),
    re.compile(r"Unknown\s+identifier\s+`([^`]+)`", re.IGNORECASE),
    re.compile(r"unknown\s+constant\s+'([^']+)'", re.IGNORECASE),
    re.compile(r"unknown\s+identifier\s+'([^']+)'", re.IGNORECASE),
    re.compile(r"unknown\s+namespace\s+`([^`]+)`", re.IGNORECASE),
    re.compile(r"unknown\s+namespace\s+'([^']+)'", re.IGNORECASE),
)

_VERIFY_CACHE = OrderedDict()
_VERIFY_CACHE_LOCK = threading.Lock()


def log(message):
    """stderr 人读日志（协议要求日志走 stderr，前缀 [python]）。"""
    try:
        sys.stderr.write("[python] " + str(message) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------------------
# 名字校验 / 请求参数校验
# ---------------------------------------------------------------------------


def normalize_name(raw):
    """规范化为无 `@` 前缀的定理名；非法返回 None。

    - 允许 `@` 前缀（Lean `#check @name` 写法），返回时去掉；
    - 主体须匹配 `[A-Za-z_][\\w'.]*` 且 ≤300 字符；
    - 非字符串 / 空串 → None。
    """
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    if name.startswith("@"):
        name = name[1:]
    if not name or len(name) > _MAX_NAME_LEN:
        return None
    if not _NAME_RE.match(name):
        return None
    return name


def _validate_lookup_args(names, queries, language="zh-CN"):
    """校验 lookup 请求参数：类型 / 数量 / 长度。

    返回 `{"names": [...], "queries": [...], "errors": [...]}`；
    `errors` 非空表示参数非法（`lookup` 返回 `ok:false`）。
    名字的**语法**不在此处判死：交给 `verify_names` 过滤并报告（非法名进 missing）。
    v0.9：`language=en` 时错误文案为英文（默认中文不变）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    errors = []
    clean_names = []
    clean_queries = []

    if names is None:
        names = []
    if isinstance(names, (str, bytes)) or not isinstance(names, (list, tuple)):
        errors.append(tr("names 必须是字符串数组", "names must be an array of strings"))
    else:
        if len(names) > MAX_NAMES:
            errors.append(tr(
                "names 最多 {max} 个（当前 {count} 个）".format(
                    max=MAX_NAMES, count=len(names)),
                "names allows at most {max} item(s) (got {count})".format(
                    max=MAX_NAMES, count=len(names)),
            ))
        for index, item in enumerate(names):
            if not isinstance(item, str):
                errors.append(tr(
                    "names 第 {i} 项必须是字符串".format(i=index + 1),
                    "names item {i} must be a string".format(i=index + 1),
                ))
                continue
            text = item.strip()
            if not text:
                errors.append(tr(
                    "names 第 {i} 项不能为空字符串".format(i=index + 1),
                    "names item {i} must not be an empty string".format(i=index + 1),
                ))
                continue
            if len(text) > MAX_NAME_CHARS:
                errors.append(tr(
                    "names 第 {i} 项超过 {max} 字符".format(
                        i=index + 1, max=MAX_NAME_CHARS),
                    "names item {i} exceeds {max} characters".format(
                        i=index + 1, max=MAX_NAME_CHARS),
                ))
                continue
            clean_names.append(text)

    if queries is None:
        queries = []
    if isinstance(queries, (str, bytes)) or not isinstance(queries, (list, tuple)):
        errors.append(tr("queries 必须是字符串数组", "queries must be an array of strings"))
    else:
        if len(queries) > MAX_QUERIES:
            errors.append(tr(
                "queries 最多 {max} 条（当前 {count} 条）".format(
                    max=MAX_QUERIES, count=len(queries)),
                "queries allows at most {max} item(s) (got {count})".format(
                    max=MAX_QUERIES, count=len(queries)),
            ))
        for index, item in enumerate(queries):
            if not isinstance(item, str):
                errors.append(tr(
                    "queries 第 {i} 项必须是字符串".format(i=index + 1),
                    "queries item {i} must be a string".format(i=index + 1),
                ))
                continue
            text = item.strip()
            if not text:
                errors.append(tr(
                    "queries 第 {i} 项不能为空字符串".format(i=index + 1),
                    "queries item {i} must not be an empty string".format(i=index + 1),
                ))
                continue
            if len(text) > MAX_QUERY_CHARS:
                errors.append(tr(
                    "queries 第 {i} 条超过 {max} 字符".format(
                        i=index + 1, max=MAX_QUERY_CHARS),
                    "queries item {i} exceeds {max} characters".format(
                        i=index + 1, max=MAX_QUERY_CHARS),
                ))
                continue
            clean_queries.append(text)

    return {"names": clean_names, "queries": clean_queries, "errors": errors}


# ---------------------------------------------------------------------------
# 本地 Lean #check
# ---------------------------------------------------------------------------


def _build_check_source(names):
    """生成 `import Mathlib` + 每名一行 `#check @name` 的临时文件内容。

    第 1 行是 import，之后第 i 个名字在第 i+2 行（1 基）；Lean `pos.line` 也是
    1 基，因此 `index = pos.line - 2`。
    """
    lines = ["import Mathlib"]
    for name in names:
        lines.append("#check @{name}".format(name=name))
    return "\n".join(lines) + "\n"


def _message_text(payload):
    """取 Lean JSON 消息的 data 文本（兼容字符串 / 列表 / 字典）。"""
    try:
        return lean_runner._text_of_field(payload.get("data"))
    except Exception:  # noqa: BLE001 —— 解析失败按空处理，不影响其它行
        data = payload.get("data")
        return data if isinstance(data, str) else ""


def _split_check_result(text):
    """把 `#check` 的 information data 切成 `(name, type)`；不是该格式返回 None。"""
    value = (text or "").strip()
    if not value or _TYPE_SEP not in value:
        return None
    head, _sep, tail = value.partition(_TYPE_SEP)
    name = head.strip()
    if name.startswith("@"):
        name = name[1:]
    if not name or len(name) > MAX_NAME_CHARS:
        return None
    return name, tail.strip()


def _unknown_names_in_text(text):
    """从一段 Lean 错误文本里抽出未知名字（按出现顺序、去重）。"""
    found = []
    for pattern in _UNKNOWN_NAME_PATTERNS:
        for match in pattern.finditer(text or ""):
            name = (match.group(1) or "").strip()
            if name and name not in found:
                found.append(name)
    return found


def _index_from_line(pos, count):
    """按 `pos.line`（1 基）映射到 names 下标；越界返回 None。"""
    if not isinstance(pos, dict):
        return None
    try:
        line = int(pos.get("line"))
    except (TypeError, ValueError):
        return None
    index = line - 2  # 第 0 行 = import Mathlib；第 1 行 = names[0] 的 #check
    if 0 <= index < count:
        return index
    return None


def _short_text(text, limit=400):
    """压缩空白并截断一段错误文本。"""
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[:limit] + "…"


def _parse_check_output(stdout, stderr, names, language="zh-CN"):
    """解析 `lake env lean --json` 的输出（也兼容 stderr / 纯文本）。

    返回 `{"results": [{name, found, type, error}], "errors": [...],
    "local_verified": bool}`；`results` 与 `names` 一一对应、顺序一致。
    v0.9：`language=en` 时错误文案为英文（默认中文不变）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    results = [
        {"name": name, "found": False, "type": "", "error": ""} for name in names
    ]
    name_to_index = {name: index for index, name in enumerate(names)}
    errors = []
    info_count = 0
    json_count = 0
    attributed = set()

    def _attribute_error(index, text):
        if index is None:
            return False
        entry = results[index]
        if entry["found"]:
            return True
        if not entry["error"]:
            entry["error"] = _short_text(text) or tr("Lean #check 报错", "Lean #check error")
        attributed.add(index)
        return True

    def _handle_json(payload):
        nonlocal info_count, json_count
        json_count += 1
        severity = str(payload.get("severity") or "").strip().lower()
        text = _message_text(payload).strip()
        caption = ""
        if not text:
            try:
                caption = lean_runner._text_of_field(payload.get("caption")).strip()
            except Exception:  # noqa: BLE001
                caption = ""
            text = caption
        pos = payload.get("pos") if isinstance(payload.get("pos"), dict) else {}
        if severity == "information":
            info_count += 1
            parsed = _split_check_result(text)
            if parsed is None:
                return
            got_name, got_type = parsed
            index = name_to_index.get(got_name)
            if index is None:
                index = _index_from_line(pos, len(names))
            if index is not None and not results[index]["found"]:
                entry = results[index]
                entry["found"] = True
                entry["type"] = got_type
                entry["error"] = ""
                attributed.add(index)
        elif severity == "error":
            unknown = _unknown_names_in_text(text)
            index = None
            for got_name in unknown:
                if got_name in name_to_index:
                    index = name_to_index[got_name]
                    break
            if index is None:
                index = _index_from_line(pos, len(names))
            if not _attribute_error(index, text):
                errors.append(tr(
                    "本地 Lean #check 报错：{msg}".format(
                        msg=_short_text(text) or "（无详细信息）"),
                    "Local Lean #check error: {msg}".format(
                        msg=_short_text(text) or "(no details)"),
                ))

    # 1) stdout 的 JSONL（--json 输出）
    plain_lines = []
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except (ValueError, TypeError):
                plain_lines.append(line)
                continue
            if isinstance(payload, dict):
                _handle_json(payload)
                continue
            plain_lines.append(line)
        else:
            plain_lines.append(line)

    # 2) 纯文本兜底：stdout 里非 JSON 的行 + stderr（可能来自包装脚本 / 旧版 lean）
    for line in plain_lines + (stderr or "").splitlines():
        text = line.strip()
        if not text:
            continue
        info_match = re.match(r"^@?([A-Za-z_][\w'.]*)\s+:\s+(.+)$", text)
        if info_match and info_match.group(1) in name_to_index:
            index = name_to_index[info_match.group(1)]
            entry = results[index]
            if not entry["found"]:
                entry["found"] = True
                entry["type"] = info_match.group(2).strip()
                entry["error"] = ""
                attributed.add(index)
                info_count += 1
            continue
        unknown = _unknown_names_in_text(text)
        matched = False
        for got_name in unknown:
            if got_name in name_to_index:
                matched = _attribute_error(name_to_index[got_name], text) or matched
        if not matched and unknown and json_count == 0:
            errors.append(tr(
                "本地 Lean #check 报错：{msg}".format(msg=_short_text(text)),
                "Local Lean #check error: {msg}".format(msg=_short_text(text)),
            ))

    for entry in results:
        if not entry["found"] and not entry["error"]:
            entry["error"] = tr(
                "本地 Mathlib 未找到该名字（Lean 未返回 #check 结果）",
                "Name not found in local Mathlib (Lean returned no #check result)",
            )

    local_verified = bool(info_count > 0 or attributed)
    if not local_verified:
        if not errors and (stderr or "").strip():
            errors.append(tr(
                "本地 Lean #check 失败：{tail}".format(
                    tail=_short_text(stderr, limit=600)),
                "Local Lean #check failed: {tail}".format(
                    tail=_short_text(stderr, limit=600)),
            ))
        if not errors:
            errors.append(tr(
                "本地 Lean #check 未返回可解析的验证结果（请确认该环境含 Mathlib 且 lean 支持 --json）",
                "Local Lean #check returned no parseable verification results "
                "(make sure the environment has Mathlib and lean supports --json)",
            ))
    return {"results": results, "errors": errors, "local_verified": local_verified}


def _run_lean_check(env, source, timeout_s, language="zh-CN"):
    """在 Lean 工程目录运行 `lake env lean --json <tmp>`（独立的临时文件）。

    返回 `{"ok_run": bool, "stdout", "stderr", "exit_code", "error"}`；
    超时 / 启动失败 / 非零退出都不抛异常（非零退出仍可能带可解析 JSON）。
    超时时杀死整个子进程组，避免 `lake` 的子进程 `lean` 残留。
    v0.9：`language=en` 时错误文案为英文（默认中文不变）。
    """
    temp_dir = None
    process = None
    try:
        temp_dir = tempfile.mkdtemp(prefix="lean_coach_lookup_")
        tmp_path = os.path.join(temp_dir, "MathlibLookupCheck.lean")
        with open(tmp_path, "w", encoding="utf-8") as fp:
            fp.write(source)
        try:
            command, cwd = lean_runner._build_command(env, tmp_path)
        except Exception as exc:  # noqa: BLE001
            return {"ok_run": False, "stdout": "", "stderr": "", "exit_code": -1,
                    "error": i18n.tr(
                        language,
                        "构造 Lean 命令失败：{err}".format(err=exc),
                        "Failed to build the Lean command: {err}".format(err=exc),
                    )}
        if not command:
            return {"ok_run": False, "stdout": "", "stderr": "", "exit_code": -1,
                    "error": i18n.tr(
                        language,
                        "未找到可用的 lean 可执行文件",
                        "No usable lean executable found",
                    )}
        run_cwd = cwd if (cwd and os.path.isdir(cwd)) else temp_dir
        try:
            child_env = lean_runner._subprocess_env(env)
        except Exception:  # noqa: BLE001
            child_env = dict(os.environ)
        try:
            process = subprocess.Popen(
                command,
                cwd=run_cwd,
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return {"ok_run": False, "stdout": "", "stderr": "", "exit_code": -1,
                    "error": i18n.tr(
                        language,
                        "无法启动本地 Lean（{cmd}）：{err}".format(
                            cmd=command[0], err=exc),
                        "Failed to start local Lean ({cmd}): {err}".format(
                            cmd=command[0], err=exc),
                    )}
        try:
            stdout_bytes, stderr_bytes = process.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_process_group(process)
            try:
                stdout_bytes, stderr_bytes = process.communicate(timeout=3)
            except Exception:  # noqa: BLE001
                stdout_bytes, stderr_bytes = b"", b""
            return {
                "ok_run": False,
                "stdout": (stdout_bytes or b"").decode("utf-8", errors="replace"),
                "stderr": (stderr_bytes or b"").decode("utf-8", errors="replace"),
                "exit_code": -9,
                "error": i18n.tr(
                    language,
                    "本地 Lean #check 超时（超过 {secs:g} 秒），已终止".format(
                        secs=float(timeout_s)),
                    "Local Lean #check timed out (over {secs:g}s); terminated".format(
                        secs=float(timeout_s)),
                ),
            }
        stdout = (stdout_bytes or b"").decode("utf-8", errors="replace")
        stderr = (stderr_bytes or b"").decode("utf-8", errors="replace")
        exit_code = process.returncode if process.returncode is not None else -1
        return {"ok_run": True, "stdout": stdout, "stderr": stderr,
                "exit_code": int(exit_code), "error": ""}
    finally:
        if process is not None and process.poll() is None:
            _kill_process_group(process)
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _kill_process_group(process):
    """尽力杀掉子进程及其进程组（超时清理用）。"""
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(process.pid), 9)
        else:
            process.kill()
    except OSError:
        try:
            process.kill()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 本地验证缓存
# ---------------------------------------------------------------------------


def clear_verify_cache():
    """清空本地验证缓存（测试用）。"""
    with _VERIFY_CACHE_LOCK:
        _VERIFY_CACHE.clear()


def _cache_get(key):
    now = time.monotonic()
    with _VERIFY_CACHE_LOCK:
        item = _VERIFY_CACHE.get(key)
        if item is None:
            return None
        stored_at, value = item
        if now - stored_at > VERIFY_CACHE_TTL_S:
            _VERIFY_CACHE.pop(key, None)
            return None
        _VERIFY_CACHE.move_to_end(key)
        return copy.deepcopy(value)


def _cache_put(key, value):
    with _VERIFY_CACHE_LOCK:
        _VERIFY_CACHE[key] = (time.monotonic(), copy.deepcopy(value))
        _VERIFY_CACHE.move_to_end(key)
        while len(_VERIFY_CACHE) > VERIFY_CACHE_MAX:
            _VERIFY_CACHE.popitem(last=False)


def _verify_cache_key(env, ordered_names, language="zh-CN"):
    # v0.9：错误文案随语言变化，缓存 key 带上语言，避免中英结果串味
    return (
        str((env or {}).get("path") or ""),
        str((env or {}).get("toolchain") or ""),
        tuple(ordered_names),
        i18n.normalize_language(language),
    )


def _mark_unverified(results, valid_names, message):
    """把有效名字的 result 标为未验证（保留 found/type 原值不动）。"""
    valid = set(valid_names)
    for entry in results:
        if entry["name"] in valid and not entry["found"]:
            entry["error"] = message


def _coerce_timeout(timeout, default=LOCAL_TIMEOUT_S):
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        return float(default)
    if value <= 0:
        return float(default)
    return value


def verify_names(names, project_root=None, lean_env_path="", timeout=LOCAL_TIMEOUT_S,
                 language="zh-CN"):
    """本地 `#check` 验证一组 Mathlib 名字（PROTOCOL §20.1）。

    v0.9：`language=en` 时错误/说明文案为英文（默认中文不变）。

    参数：
    - `names`：名字列表（也接受单个字符串）；可带 `@` 前缀；非法名字被过滤并
      记录到 `errors`，在 `results` 里对应 `found:false` + `error`；
    - `project_root`：用于探测 `<root>/lean-env`；
    - `lean_env_path`：显式 Lean 工程路径（含 lakefile 的 Mathlib 工程）；
    - `timeout`：子进程超时秒数（默认 60）。

    返回：
    ```
    {"local_verified": bool,
     "results": [{"name","found","type","error"}],   # 与输入（去重后）同名顺序
     "errors": [可读错误]}
    ```
    任何失败（无环境 / 无 Mathlib / 超时 / 启动失败）都不抛异常，只返回
    `local_verified=false` 与错误说明。成功结果短期缓存（key=环境+names+language）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    result = {"local_verified": False, "results": [], "errors": []}
    errors = result["errors"]
    if isinstance(names, str):
        names = [names]
    if names is None:
        names = []
    if not isinstance(names, (list, tuple)):
        errors.append(tr("names 必须是字符串数组", "names must be an array of strings"))
        return result

    ordered = []  # [(canonical or None, display, valid, reason)]
    seen_valid = set()
    for index, raw in enumerate(names):
        if index >= MAX_NAMES:
            errors.append(tr(
                "names 最多 {max} 个（收到 {count} 个），只验证前 {max} 个".format(
                    max=MAX_NAMES, count=len(names)),
                "names allows at most {max} item(s) (got {count}); only the first "
                "{max} will be verified".format(max=MAX_NAMES, count=len(names)),
            ))
            break
        if not isinstance(raw, str):
            errors.append(tr(
                "已忽略非法定理名（第 {i} 个不是字符串）：{value!r}".format(
                    i=index + 1, value=raw),
                "Ignored an invalid theorem name (item {i} is not a string): "
                "{value!r}".format(i=index + 1, value=raw),
            ))
            ordered.append((None, str(raw), False, tr(
                "非法定理名：不是字符串", "invalid theorem name: not a string")))
            continue
        display = raw.strip()
        canonical = normalize_name(display)
        if canonical is None:
            errors.append(tr(
                "已忽略非法定理名：{name}（只允许 [A-Za-z_][\\w'.]*，可带 @ 前缀，≤{max_len} 字符）".format(
                    name=display or "(空)", max_len=MAX_NAME_CHARS),
                "Ignored an invalid theorem name: {name} (only [A-Za-z_][\\w'.]* "
                "is allowed, with an optional @ prefix, ≤{max_len} characters)".format(
                    name=display or "(empty)", max_len=MAX_NAME_CHARS),
            ))
            ordered.append((None, display, False, tr(
                "非法定理名：只允许字母、数字、下划线、点、撇号（可带 @ 前缀）",
                "invalid theorem name: only letters, digits, underscore, dot and "
                "apostrophe are allowed (with an optional @ prefix)")))
            continue
        if canonical in seen_valid:
            continue
        seen_valid.add(canonical)
        ordered.append((canonical, canonical, True, ""))

    results = result["results"]
    index_by_name = {}
    for canonical, display, valid, reason in ordered:
        entry = {"name": canonical if valid else display, "found": False,
                 "type": "", "error": reason}
        if valid:
            index_by_name[canonical] = len(results)
        results.append(entry)

    valid_names = [item[0] for item in ordered if item[2]]
    if not valid_names:
        return result

    # 1) 环境探测
    env = None
    env_error = ""
    try:
        env = lean_runner.find_env(project_root, lean_env_path or "")
    except Exception as exc:  # noqa: BLE001 —— 探测失败按“没有环境”处理
        env_error = tr(
            "Lean 环境探测失败：{err}".format(err=exc),
            "Lean environment detection failed: {err}".format(err=exc),
        )
    if not env or env.get("kind") is None:
        message = env_error or tr(
            "未找到可用的 Lean 环境，无法本地 #check 验证",
            "No usable Lean environment found; cannot run local #check verification",
        )
        _mark_unverified(results, valid_names, message)
        errors.append(message)
        return result
    if env.get("kind") != "lake" or not env.get("is_mathlib") or not env.get("lake"):
        message = tr(
            "当前 Lean 环境没有可用的 Mathlib（需要含 Mathlib 的 lake 工程），"
            "无法本地 #check 验证",
            "The current Lean environment has no usable Mathlib (a lake project "
            "with Mathlib is required); cannot run local #check verification",
        )
        _mark_unverified(results, valid_names, message)
        errors.append(message)
        return result

    # 2) 缓存（key = 环境 path/toolchain + 名字集合 + language；含非法名字的展示顺序）
    cache_key = _verify_cache_key(
        env, [item[0] if item[2] else "!" + item[1] for item in ordered], lang)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    # 3) 运行 #check 并解析
    timeout_value = _coerce_timeout(timeout, LOCAL_TIMEOUT_S)
    source = _build_check_source(valid_names)
    try:
        if lang == i18n.ENGLISH_LANGUAGE:
            run = _run_lean_check(env, source, timeout_value, language=lang)
        else:
            run = _run_lean_check(env, source, timeout_value)
    except Exception as exc:  # noqa: BLE001 —— 绝不因本地验证异常打断上层流程
        run = {"ok_run": False, "stdout": "", "stderr": "", "exit_code": -1,
               "error": tr(
                   "本地 Lean #check 执行异常：{err}".format(err=exc),
                   "Local Lean #check execution error: {err}".format(err=exc),
               )}
    if not run.get("ok_run"):
        message = run.get("error") or tr(
            "本地 Lean #check 执行失败", "Local Lean #check execution failed")
        _mark_unverified(results, valid_names, message)
        errors.append(message)
        return result

    parsed = _parse_check_output(
        run.get("stdout") or "", run.get("stderr") or "", valid_names, language=lang)
    parsed_by_name = {item["name"]: item for item in parsed["results"]}
    for name in valid_names:
        entry = results[index_by_name[name]]
        item = parsed_by_name.get(name)
        if item is None:
            continue
        entry["found"] = bool(item["found"])
        entry["type"] = item["type"] if item["found"] else ""
        entry["error"] = "" if item["found"] else (item["error"] or "")
    errors.extend(parsed.get("errors") or [])
    result["local_verified"] = bool(parsed.get("local_verified"))

    if result["local_verified"]:
        _cache_put(cache_key, result)
    else:
        _mark_unverified(results, valid_names, tr(
            "本地 Lean #check 未完成验证",
            "Local Lean #check did not complete verification",
        ))
    return result


# ---------------------------------------------------------------------------
# Loogle
# ---------------------------------------------------------------------------


def resolve_loogle_url(base_url=None):
    """Loogle 查询端点：显式参数 → `LEAN_COACH_LOOGLE_URL` → 官方 JSON 端点。"""
    explicit = (base_url or "").strip() if isinstance(base_url, str) else ""
    if explicit:
        return explicit
    env_url = os.environ.get(LOOGLE_URL_ENV, "").strip()
    if env_url:
        return env_url
    return DEFAULT_LOOGLE_URL


def _loogle_failure(query_text, message, kind):
    return {
        "ok": False,
        "query": query_text,
        "count": 0,
        "header": "",
        "hits": [],
        "error": message,
        "suggestions": [],
        "kind": kind,
    }


def loogle_search(query, timeout=LOOGLE_TIMEOUT_S, base_url=None, language="zh-CN"):
    """查询 Loogle（`GET <url>?q=<urlencoded>`）；任何失败都返回 `ok:false`，不抛异常。

    v0.9：`language=en` 时错误文案为英文（默认中文不变）。

    返回：
    ```
    {"ok": bool, "query": str, "count": int, "header": str,
     "hits": [{"name","type","module","doc"}], "error": str,
     "suggestions": [str], "kind": "" | "timeout" | "network" | "http" | "json" | "invalid"}
    ```
    `ok=true` 表示 HTTP/JSON 调用成功（Loogle 对未知名字可能返回 `error` 字段，
    此时 `ok` 仍为 true、`error` 为 Loogle 的可读提示）；`ok=false` 表示传输层失败。
    """
    query_text = "" if query is None else str(query).strip()
    if not query_text:
        return _loogle_failure("", i18n.tr(
            language, "Loogle 查询不能为空", "Loogle query must not be empty"), "invalid")
    if len(query_text) > MAX_QUERY_CHARS:
        return _loogle_failure(
            query_text,
            i18n.tr(
                language,
                "Loogle 查询过长（{n} 字符，上限 {max} 字符）".format(
                    n=len(query_text), max=MAX_QUERY_CHARS),
                "Loogle query is too long ({n} characters; limit {max})".format(
                    n=len(query_text), max=MAX_QUERY_CHARS),
            ),
            "invalid",
        )

    timeout_value = _coerce_timeout(timeout, LOOGLE_TIMEOUT_S)
    endpoint = resolve_loogle_url(base_url)
    separator = "&" if "?" in endpoint else "?"
    url = endpoint + separator + urllib.parse.urlencode({"q": query_text})
    request = urllib.request.Request(
        url,
        headers={
            # HTTP 头只能放 latin-1：User-Agent 用纯 ASCII（中文不能进 header）
            "User-Agent": "LeanProofCoach/0.8 (mathlib-lookup)",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_value) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        http_reason = getattr(exc, "reason", "")
        return _loogle_failure(
            query_text,
            i18n.tr(
                language,
                "Loogle 返回 HTTP {code}：{reason}".format(
                    code=getattr(exc, "code", "?"), reason=http_reason or "请求失败"),
                "Loogle returned HTTP {code}: {reason}".format(
                    code=getattr(exc, "code", "?"), reason=http_reason or "request failed"),
            ),
            "http",
        )
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
            return _loogle_failure(
                query_text,
                i18n.tr(
                    language,
                    "Loogle 查询超时（超过 {secs:g} 秒）".format(secs=timeout_value),
                    "Loogle query timed out (over {secs:g}s)".format(secs=timeout_value),
                ),
                "timeout",
            )
        return _loogle_failure(
            query_text,
            i18n.tr(
                language,
                "Loogle 网络请求失败：{err}".format(err=reason),
                "Loogle network request failed: {err}".format(err=reason),
            ),
            "network")
    except (socket.timeout, TimeoutError):
        return _loogle_failure(
            query_text,
            i18n.tr(
                language,
                "Loogle 查询超时（超过 {secs:g} 秒）".format(secs=timeout_value),
                "Loogle query timed out (over {secs:g}s)".format(secs=timeout_value),
            ),
            "timeout",
        )
    except (OSError, ValueError) as exc:
        return _loogle_failure(
            query_text,
            i18n.tr(
                language,
                "Loogle 网络请求失败：{err}".format(err=exc),
                "Loogle network request failed: {err}".format(err=exc),
            ),
            "network")

    try:
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        payload = json.loads(text)
    except (ValueError, TypeError, UnicodeDecodeError):
        return _loogle_failure(query_text, i18n.tr(
            language,
            "Loogle 返回的不是合法 JSON",
            "Loogle returned invalid JSON",
        ), "json")
    if not isinstance(payload, dict):
        return _loogle_failure(query_text, i18n.tr(
            language,
            "Loogle 返回的 JSON 结构不符合预期",
            "Loogle returned an unexpected JSON structure",
        ), "json")

    hits = []
    raw_hits = payload.get("hits")
    if isinstance(raw_hits, list):
        for item in raw_hits:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            hits.append({
                "name": name,
                "type": str(item.get("type") or "").strip(),
                "module": str(item.get("module") or "").strip(),
                "doc": str(item.get("doc") or "").strip(),
            })

    raw_count = payload.get("count")
    try:
        count = int(raw_count) if raw_count is not None else len(hits)
    except (TypeError, ValueError):
        count = len(hits)
    header = str(payload.get("header") or "")
    error_text = str(payload.get("error") or "")
    suggestions = []
    raw_suggestions = payload.get("suggestions")
    if isinstance(raw_suggestions, list):
        for item in raw_suggestions:
            text = str(item).strip()
            if text and text not in suggestions:
                suggestions.append(text)

    return {
        "ok": True,
        "query": query_text,
        "count": count,
        "header": header,
        "hits": hits,
        "error": error_text,
        "suggestions": suggestions,
        "kind": "",
    }


# ---------------------------------------------------------------------------
# 合并：lookup()
# ---------------------------------------------------------------------------


def _missing_reason(entry, language="zh-CN"):
    """由本地 #check 的 result 生成 missing.reason（v0.9 支持英文文案）。"""
    error = str((entry or {}).get("error") or "").strip()
    if not error:
        return i18n.tr(
            language,
            "本地 Mathlib 未找到该名字",
            "Name not found in local Mathlib",
        )
    lowered = error.lower()
    not_found = ("unknown" in lowered or "未找到" in error or "未返回" in error
                 or "未完成" in error or "未执行" in error or "未进行" in error)
    if i18n.is_english(language):
        not_found = not_found or any(marker in lowered for marker in (
            "not found", "no #check", "did not complete", "not completed",
            "not run", "not executed",
        ))
    if not_found:
        return i18n.tr(
            language,
            "本地 Mathlib 未找到该名字（{err}）".format(err=error),
            "Name not found in local Mathlib ({err})".format(err=error),
        )
    return i18n.tr(
        language,
        "本地 #check 未通过：{err}".format(err=error),
        "Local #check failed: {err}".format(err=error),
    )


def lookup(names=None, queries=None, project_root=None, lean_env_path="",
           timeout=LOCAL_TIMEOUT_S, loogle_timeout=LOOGLE_TIMEOUT_S, base_url=None,
           language="zh-CN"):
    """查证 Mathlib 定理名：本地 `#check` + Loogle 查询合并（PROTOCOL §20.1）。

    v0.9：`language=en` 时 errors/missing.reason 等说明文案为英文（默认中文不变）。

    参数都可缺省；`names` ≤10、`queries` ≤6、每条 ≤300 字符。
    返回：
    ```
    {"ok": bool,
     "verified": [{"name","type","module","doc","source":"local","verified":true}],
     "missing": [{"name","reason"}],
     "related": [{"name","type","module","doc","source":"loogle","verified":false,
                  "local_missing": true?}],
     "errors": [str], "local_verified": bool, "loogle_ok": bool,
     "suggestions": [str], "unverified": [str]?}
    ```
    - `verified` 按输入 names 顺序；`related` 按 Loogle 命中顺序；按 name 去重；
    - 本地判否的名字进 `missing`；若 Loogle 有同名命中，该 related 条目带
      `local_missing:true`（仍不得当已核实使用）；
    - 本地环境不可用时 `local_verified=false`：不把未验证名字算作 missing，而是在
      `unverified` 里列出（Loogle 命中仍可作候选）；
    - 参数类型/数量/长度非法 → `ok:false`（其余错误只降级，`ok` 仍为 true）。
    """
    lang = i18n.normalize_language(language)

    def tr(zh, en):
        return i18n.tr(lang, zh, en)

    validation = _validate_lookup_args(names, queries, language=lang)
    if validation["errors"]:
        return {
            "ok": False,
            "verified": [],
            "missing": [],
            "related": [],
            "errors": list(validation["errors"]),
            "local_verified": False,
            "loogle_ok": False,
        }

    names_clean = validation["names"]
    queries_clean = validation["queries"]
    errors = []

    # 规范/分类输入 names（保持输入顺序，去重）
    valid_names = []
    seen_canon = set()
    clean_sequence = []  # [(kind, value)]，kind ∈ "valid" | "invalid"
    seen_invalid = set()
    for raw in names_clean:
        canonical = normalize_name(raw)
        if canonical is None:
            if raw not in seen_invalid:
                seen_invalid.add(raw)
                clean_sequence.append(("invalid", raw))
            continue
        if canonical in seen_canon:
            continue
        seen_canon.add(canonical)
        valid_names.append(canonical)
        clean_sequence.append(("valid", canonical))
    if seen_invalid:
        errors.append(tr(
            "已忽略非法定理名：{names}（只允许 [A-Za-z_][\\w'.]*，可带 @ 前缀）".format(
                names="、".join("`{name}`".format(name=name) for name in seen_invalid)),
            "Ignored invalid theorem name(s): {names} (only [A-Za-z_][\\w'.]* is "
            "allowed, with an optional @ prefix)".format(
                names=", ".join("`{name}`".format(name=name) for name in seen_invalid)),
        ))

    # 1) 本地 #check
    local = {"local_verified": False, "results": [], "errors": []}
    if valid_names:
        try:
            verify_kwargs = {"lean_env_path": lean_env_path, "timeout": timeout}
            if lang == i18n.ENGLISH_LANGUAGE:
                verify_kwargs["language"] = lang
            local = verify_names(valid_names, project_root, **verify_kwargs)
        except Exception as exc:  # noqa: BLE001 —— 本地验证异常不阻断 Loogle 查询
            log("本地 Mathlib #check 异常：{err}".format(err=exc))
            local = {"local_verified": False, "results": [],
                     "errors": [tr(
                         "本地 #check 验证异常：{err}".format(err=exc),
                         "Local #check verification error: {err}".format(err=exc),
                     )]}
        errors.extend(local.get("errors") or [])
    local_verified = bool(local.get("local_verified"))
    local_by_name = {}
    for item in local.get("results") or []:
        if isinstance(item, dict) and item.get("name") is not None:
            local_by_name[item["name"]] = item

    # 2) Loogle：先显式 queries，再为 names 自动补精确名查询（去重）
    loogle_queries = []
    for query in queries_clean:
        if query not in loogle_queries:
            loogle_queries.append(query)
    for name in valid_names:
        if name not in loogle_queries:
            loogle_queries.append(name)

    hits_order = []
    hits_by_name = {}
    loogle_errors = []
    suggestions = []
    loogle_ok = True
    consecutive_failures = 0
    search_kwargs = {"timeout": loogle_timeout, "base_url": base_url}
    if lang == i18n.ENGLISH_LANGUAGE:
        search_kwargs["language"] = lang
    for index, query in enumerate(loogle_queries):
        response = loogle_search(query, **search_kwargs)
        if not response.get("ok"):
            loogle_ok = False
            message = tr(
                "Loogle 查询「{query}」失败：{err}".format(
                    query=query, err=response.get("error") or "未知错误"),
                "Loogle query \"{query}\" failed: {err}".format(
                    query=query, err=response.get("error") or "unknown error"),
            )
            loogle_errors.append(message)
            errors.append(message)
            consecutive_failures += 1
            # 超时（12s）代价高；或连续失败 → 跳过其余查询（优雅降级）
            if response.get("kind") == "timeout" or consecutive_failures >= 2:
                skipped = len(loogle_queries) - index - 1
                if skipped > 0:
                    errors.append(tr(
                        "Loogle 服务不可用，已跳过其余 {n} 条 Loogle 查询".format(
                            n=skipped),
                        "Loogle service unavailable; skipped the remaining {n} "
                        "Loogle queries".format(n=skipped),
                    ))
                break
            continue
        consecutive_failures = 0
        if response.get("error"):
            message = tr(
                "Loogle 查询「{query}」：{err}".format(
                    query=query, err=response.get("error")),
                "Loogle query \"{query}\": {err}".format(
                    query=query, err=response.get("error")),
            )
            loogle_errors.append(message)
            errors.append(message)
        for item in response.get("suggestions") or []:
            if item and item not in suggestions:
                suggestions.append(item)
        for hit in response.get("hits") or []:
            name = str(hit.get("name") or "").strip()
            if not name:
                continue
            if name in hits_by_name:
                existing = hits_by_name[name]
                for key in ("type", "module", "doc"):
                    if not existing.get(key) and hit.get(key):
                        existing[key] = hit[key]
                continue
            entry = {
                "name": name,
                "type": hit.get("type") or "",
                "module": hit.get("module") or "",
                "doc": hit.get("doc") or "",
            }
            hits_by_name[name] = entry
            hits_order.append(name)

    # 3) 合并去重
    verified = []
    missing = []
    unverified = []
    verified_names = set()
    local_missing_names = set()
    for kind, value in clean_sequence:
        if kind == "invalid":
            missing.append({
                "name": value,
                "reason": tr(
                    "非法定理名：只允许字母、数字、下划线、点、撇号（可带 @ 前缀）",
                    "invalid theorem name: only letters, digits, underscore, dot "
                    "and apostrophe are allowed (with an optional @ prefix)",
                ),
            })
            continue
        name = value
        local_entry = local_by_name.get(name)
        if local_entry is not None and local_entry.get("found"):
            item = {
                "name": name,
                "type": local_entry.get("type") or "",
                "module": "",
                "doc": "",
                "source": "local",
                "verified": True,
            }
            hit = hits_by_name.get(name)
            if hit is not None:
                item["module"] = hit.get("module") or ""
                item["doc"] = hit.get("doc") or ""
            verified.append(item)
            verified_names.add(name)
        elif local_verified:
            local_missing_names.add(name)
            missing.append({
                "name": name,
                "reason": _missing_reason(local_entry, language=lang),
            })
        else:
            # 本地环境不可用 / 未执行验证：不算作“本地判否”，单列 unverified
            unverified.append(name)

    related = []
    for name in hits_order:
        if name in verified_names:
            continue
        hit = hits_by_name[name]
        item = {
            "name": name,
            "type": hit.get("type") or "",
            "module": hit.get("module") or "",
            "doc": hit.get("doc") or "",
            "source": "loogle",
            "verified": False,
        }
        if name in local_missing_names:
            item["local_missing"] = True
        related.append(item)

    result = {
        "ok": True,
        "verified": verified,
        "missing": missing,
        "related": related,
        "errors": errors,
        "local_verified": local_verified,
        "loogle_ok": loogle_ok,
        "suggestions": suggestions,
    }
    if unverified:
        result["unverified"] = unverified
    return result


# ---------------------------------------------------------------------------
# 自动建议（fill_mechanical 未知名修复用）
# ---------------------------------------------------------------------------


def _suggest_queries_for_one(name):
    """单个 missing 名 → Loogle 查询列表：原名 / 末段 / 下划线片段 / 引号末段。"""
    canonical = normalize_name(name)
    base = canonical if canonical is not None else str(name or "").strip()
    if not base:
        return []
    candidates = [base]
    last = base.rsplit(".", 1)[-1] if "." in base else base
    if last and last != base:
        candidates.append(last)
    if "_" in last:
        parts = [part for part in last.split("_") if part]
        if len(parts) >= 3:
            suffix = "_".join(parts[-2:])
            if suffix and suffix != last and len(suffix) >= 3:
                candidates.append('"{suffix}"'.format(suffix=suffix))
    # 引号关键词是“按名字子串”检索：单/双字符（如未知局部变量 `h`）会命中十几万条，
    # 只对 ≥3 字符的末段做引号检索，避免把无关候选灌进修复 prompt。
    if len(last) >= 3:
        candidates.append('"{last}"'.format(last=last))
    output = []
    for query in candidates:
        text = str(query).strip()
        if not text:
            continue
        if len(text) > MAX_QUERY_CHARS:
            text = text[:MAX_QUERY_CHARS]
        if text not in output:
            output.append(text)
    return output


def suggest_queries_for_names(names):
    """为若干 missing 名生成去重后的 Loogle 建议查询（按轮次交错，便于截断到 6 条）。

    每个名字：原名 → 末段（带命名空间时）→ 下划线片段（引号包裹的末两段）→
    引号末段。轮询交错保证多个名字都能先得到「原名 / 末段」查询，再由调用方
    按 `MAX_QUERIES` 截断。空名 / 重复查询被跳过。
    """
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, (list, tuple)):
        return []
    per_name = []
    for raw in names:
        queries = _suggest_queries_for_one(raw)
        if queries:
            per_name.append(queries)
    merged = []
    if not per_name:
        return merged
    width = max(len(queries) for queries in per_name)
    for round_index in range(width):
        for queries in per_name:
            if round_index < len(queries) and queries[round_index] not in merged:
                merged.append(queries[round_index])
    return merged


def suggest_for_names(missing_names, timeout=LOOGLE_TIMEOUT_S, max_related=8,
                      base_url=None, language="zh-CN"):
    """对 missing 名做自动 Loogle 片段查询，返回合并去重后的 related（≤8）。

    v0.9：`language=en` 时错误文案为英文（默认中文不变）。

    生成查询：原名 / 末段 / 下划线片段 / 引号末段（见 `suggest_queries_for_names`）。
    返回 `{"queries": [...], "related": [...], "loogle_ok": bool,
    "errors": [...], "suggestions": [...]}`；`related` 条目为 Loogle 候选
    （`source:"loogle"`、`verified:false`），命中名恰为 missing 名时带
    `local_missing:true`。任何失败只降级（`loogle_ok:false`），不抛异常。
    """
    if isinstance(missing_names, str):
        missing_names = [missing_names]
    if not isinstance(missing_names, (list, tuple)):
        missing_names = []
    canonical_missing = []
    for raw in missing_names:
        name = normalize_name(raw)
        text = name if name is not None else str(raw or "").strip()
        if text and text not in canonical_missing:
            canonical_missing.append(text)

    queries = suggest_queries_for_names(canonical_missing)
    try:
        limit = int(max_related)
    except (TypeError, ValueError):
        limit = 8
    if limit <= 0:
        limit = 8

    related = []
    seen = set()
    errors = []
    suggestions = []
    loogle_ok = True
    consecutive_failures = 0
    missing_set = set(canonical_missing)

    search_kwargs = {"timeout": timeout, "base_url": base_url}
    if i18n.is_english(language):
        search_kwargs["language"] = i18n.normalize_language(language)
    for index, query in enumerate(queries):
        if len(related) >= limit:
            break
        response = loogle_search(query, **search_kwargs)
        if not response.get("ok"):
            loogle_ok = False
            message = i18n.tr(
                language,
                "Loogle 查询「{query}」失败：{err}".format(
                    query=query, err=response.get("error") or "未知错误"),
                "Loogle query \"{query}\" failed: {err}".format(
                    query=query, err=response.get("error") or "unknown error"),
            )
            errors.append(message)
            consecutive_failures += 1
            if response.get("kind") == "timeout" or consecutive_failures >= 2:
                skipped = len(queries) - index - 1
                if skipped > 0:
                    errors.append(i18n.tr(
                        language,
                        "Loogle 服务不可用，已跳过其余 {n} 条查询".format(n=skipped),
                        "Loogle service unavailable; skipped the remaining {n} "
                        "queries".format(n=skipped),
                    ))
                break
            continue
        consecutive_failures = 0
        if response.get("error"):
            errors.append(i18n.tr(
                language,
                "Loogle 查询「{query}」：{err}".format(
                    query=query, err=response.get("error")),
                "Loogle query \"{query}\": {err}".format(
                    query=query, err=response.get("error")),
            ))
        for item in response.get("suggestions") or []:
            if item and item not in suggestions:
                suggestions.append(item)
        for hit in response.get("hits") or []:
            name = str(hit.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            entry = {
                "name": name,
                "type": hit.get("type") or "",
                "module": hit.get("module") or "",
                "doc": hit.get("doc") or "",
                "source": "loogle",
                "verified": False,
            }
            if name in missing_set:
                entry["local_missing"] = True
            related.append(entry)
            if len(related) >= limit:
                break

    return {
        "queries": queries,
        "related": related[:limit],
        "loogle_ok": loogle_ok,
        "errors": errors,
        "suggestions": suggestions,
    }


# ---------------------------------------------------------------------------
# CLI（调试 / 人工核验用：python3 python/mathlib_lookup.py Even.add "Even _ → ..."）
# ---------------------------------------------------------------------------


def main(argv=None):
    """命令行调试入口：`python3 mathlib_lookup.py [--names a,b] [--query q] ...`。"""
    import argparse

    parser = argparse.ArgumentParser(description="Mathlib 定理名查证（本地 #check + Loogle）")
    parser.add_argument("--names", default="", help="逗号分隔的待核实定理名")
    parser.add_argument("--query", action="append", default=[], help="Loogle 查询（可多次）")
    parser.add_argument("--project-root", default="")
    parser.add_argument("--lean-env-path", default="")
    parser.add_argument("--timeout", type=float, default=LOCAL_TIMEOUT_S)
    parser.add_argument("--loogle-timeout", type=float, default=LOOGLE_TIMEOUT_S)
    parser.add_argument("--suggest", default="", help="对逗号分隔的 missing 名生成 Loogle 建议")
    parser.add_argument("--no-local", action="store_true", help="不做本地 #check（只 Loogle）")
    parser.add_argument("--language", default="zh-CN", help="提示/错误文案语言（zh-CN / en）")
    args = parser.parse_args(argv)

    if args.suggest:
        result = suggest_for_names(
            [item.strip() for item in args.suggest.split(",") if item.strip()],
            timeout=args.loogle_timeout,
            language=args.language,
        )
    else:
        names = [item.strip() for item in args.names.split(",") if item.strip()]
        if args.no_local:
            names = []
        result = lookup(
            names=names,
            queries=args.query,
            project_root=args.project_root or None,
            lean_env_path=args.lean_env_path,
            timeout=args.timeout,
            loogle_timeout=args.loogle_timeout,
            language=args.language,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
