#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试用假 Codex CLI（v0.6，配合 test_codex_client.py / test_codex_agent.py）。

只用于单测：模拟 `codex login status` 与 `codex exec --json ...` 的行为，
由环境变量控制，不联网、不消耗任何额度。测试会把本文件复制到临时目录并
chmod +x 后作为 `codex_path` 传给后端（不与真实 Codex CLI 混淆）。

支持的环境变量：
- `FAKE_CODEX_RECORD`     每次调用的记录文件（JSONL，追加）；
- `FAKE_CODEX_LOGIN`      `ok`（默认）| `fail` | `slow:<秒>`（睡完再报未登录）；
- `FAKE_CODEX_EXEC_EVENTS` JSON 数组：exec 时逐行输出的 JSONL 事件；
- `FAKE_CODEX_EXEC_EVENTS_BY_CALL` JSON 数组的数组：按第几次 exec（从 0 起）
  选择事件组（用于多轮修复测试；优先于 `FAKE_CODEX_EXEC_EVENTS`）；
- `FAKE_CODEX_RAW_STDOUT`  JSON 字符串数组：先输出的非 JSON 干扰行；
- `FAKE_CODEX_STDERR`     stderr 文本；
- `FAKE_CODEX_DELAY`      每条事件之间的睡眠秒数；
- `FAKE_CODEX_SLEEP`      输出事件后睡眠秒数（用于取消 / 超时测试）；
- `FAKE_CODEX_EXIT`       exec 退出码（默认 0）。

记录字段：`args`（不含脚本路径）、`stdin`、`env`（关注变量快照）、
`env_keys`（子进程全部环境变量名，用于断言 env 清理）、`cwd`。
"""

import json
import os
import sys
import time

WATCHED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME")


def _record(args, stdin_text=""):
    """把本次调用追加写入 FAKE_CODEX_RECORD（JSONL）。"""
    path = os.environ.get("FAKE_CODEX_RECORD", "")
    if not path:
        return
    record = {
        "args": list(args),
        "stdin": stdin_text,
        "env": {key: os.environ.get(key) for key in WATCHED_ENV},
        "env_keys": sorted(os.environ.keys()),
        "cwd": os.getcwd(),
    }
    try:
        with open(path, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _login_status(args):
    """模拟 `codex login status`。"""
    _record(args)
    mode = os.environ.get("FAKE_CODEX_LOGIN", "ok")
    if mode.startswith("slow:"):
        try:
            time.sleep(float(mode.split(":", 1)[1]))
        except ValueError:
            pass
        sys.stderr.write("Not logged in\n")
        sys.stderr.flush()
        return 1
    if mode == "fail":
        sys.stderr.write("Not logged in\n")
        sys.stderr.flush()
        return 1
    sys.stdout.write("Logged in using ChatGPT\n")
    sys.stdout.flush()
    return 0


def _exec_call_index():
    """统计记录文件里已发生的 exec 调用次数（当前这次还没记录时就是它的序号）。"""
    path = os.environ.get("FAKE_CODEX_RECORD", "")
    if not path:
        return 0
    count = 0
    try:
        with open(path, "r", encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and list(record.get("args") or [])[:1] == ["exec"]:
                    count += 1
    except OSError:
        return 0
    return count


def _exec(args):
    """模拟 `codex exec --json ...`：读 stdin、输出 JSONL 事件、按需睡眠/退出。"""
    stdin_text = ""
    try:
        stdin_text = sys.stdin.read()
    except Exception:  # noqa: BLE001 —— 假 CLI 的任何读 stdin 失败都不应影响测试
        pass
    call_index = _exec_call_index()
    _record(args, stdin_text)

    try:
        raw_lines = json.loads(os.environ.get("FAKE_CODEX_RAW_STDOUT", "[]") or "[]")
    except ValueError:
        raw_lines = []
    for line in raw_lines:
        sys.stdout.write(str(line) + "\n")
        sys.stdout.flush()

    events = None
    by_call = os.environ.get("FAKE_CODEX_EXEC_EVENTS_BY_CALL", "")
    if by_call:
        try:
            groups = json.loads(by_call)
        except ValueError:
            groups = None
        if isinstance(groups, list) and groups:
            events = groups[min(call_index, len(groups) - 1)]
    if events is None:
        try:
            events = json.loads(os.environ.get("FAKE_CODEX_EXEC_EVENTS", "[]") or "[]")
        except ValueError:
            events = []
    try:
        delay = float(os.environ.get("FAKE_CODEX_DELAY", "0") or 0)
    except ValueError:
        delay = 0.0
    for event in events:
        if delay > 0:
            time.sleep(delay)
        sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    stderr_text = os.environ.get("FAKE_CODEX_STDERR", "")
    if stderr_text:
        sys.stderr.write(stderr_text)
        sys.stderr.flush()

    try:
        sleep_s = float(os.environ.get("FAKE_CODEX_SLEEP", "0") or 0)
    except ValueError:
        sleep_s = 0.0
    if sleep_s > 0:
        time.sleep(sleep_s)

    try:
        return int(os.environ.get("FAKE_CODEX_EXIT", "0") or 0)
    except ValueError:
        return 0


def main():
    args = sys.argv[1:]
    if args[:2] == ["login", "status"]:
        return _login_status(args)
    if args[:1] == ["exec"]:
        return _exec(args)
    _record(args)
    sys.stderr.write("fake codex: unsupported args {0}\n".format(args))
    return 2


if __name__ == "__main__":
    sys.exit(main())
