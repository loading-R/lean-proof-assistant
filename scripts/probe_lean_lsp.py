#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Lean LSP 探测脚本（开发/排查用，不属于插件运行时）。

用途：不启动 VS Code，直接验证能否用 Python 连上本地 Lean LSP、
用 `$/lean/plainGoal` 拿到目标状态（infoview 数据来源）。

用法：
    python3 scripts/probe_lean_lsp.py
    python3 scripts/probe_lean_lsp.py --env /path/to/lake/project --file /tmp/X.lean --line 4 --character 2

输出：初始化耗时、plainGoal 的 goals/rendered 原始 JSON。
只读本地 Lean 工程，临时文件写 /tmp，不修改任何项目文件。
"""

import json, os, subprocess, sys, threading, time, queue, pathlib

ENV_DIR = os.environ.get("LEAN_COACH_ENV", os.path.expanduser("~/mathematics_in_lean"))
FILE = "/tmp/LeanCoachProbe.lean"
CODE = "import Mathlib\n\nexample (a b : ℕ) (h : a = b) : b = a := by\n  trace_state\n  sorry\n"
pathlib.Path(FILE).write_text(CODE, encoding="utf-8")
uri = pathlib.Path(FILE).as_uri(); root_uri = pathlib.Path(ENV_DIR).as_uri()

env = dict(os.environ); env["PATH"] = os.path.expanduser("~/.elan/bin") + ":" + env.get("PATH", "")
proc = subprocess.Popen(["lake", "env", "lean", "--server"], cwd=ENV_DIR,
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

write_lock = threading.Lock()
def send_raw(obj):
    body = json.dumps(obj).encode()
    with write_lock:
        proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        proc.stdin.flush()

out_q = queue.Queue()
def reader():
    f = proc.stdout
    while True:
        header = b""
        while not header.endswith(b"\r\n\r\n"):
            ch = f.read(1)
            if not ch: return
            header += ch
        length = 0
        for line in header.decode().split("\r\n"):
            if line.lower().startswith("content-length:"):
                length = int(line.split(":")[1].strip())
        body = f.read(length)
        try: out_q.put(json.loads(body.decode("utf-8")))
        except Exception as e: out_q.put({"_parse_error": str(e)})
threading.Thread(target=reader, daemon=True).start()
err_lines = []
threading.Thread(target=lambda: [err_lines.append(l.decode(errors="replace").rstrip()) for l in proc.stderr], daemon=True).start()

_id = [0]
def next_id():
    _id[0] += 1; return _id[0]

def request(method, params, timeout=90):
    rid = next_id(); send_raw({"jsonrpc":"2.0","id":rid,"method":method,"params":params})
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = out_q.get(timeout=max(0.1, deadline-time.time()))
        # server → client request: 回 null
        if "method" in msg and "id" in msg:
            send_raw({"jsonrpc":"2.0","id":msg["id"],"result":None})
            continue
        if "method" in msg:  # notification
            if msg["method"] == "textDocument/publishDiagnostics": pass
            continue
        if msg.get("id") == rid:
            return msg
    return None

t0=time.time()
init = request("initialize", {"processId": os.getpid(), "rootUri": root_uri,
    "capabilities": {"textDocument": {"hover": {}}},
    "workspaceFolders": [{"uri": root_uri, "name": "mil"}]}, timeout=180)
print("init ok:", bool(init), "elapsed", round(time.time()-t0,1))
send_raw({"jsonrpc":"2.0","method":"initialized","params":{}})
send_raw({"jsonrpc":"2.0","method":"textDocument/didOpen","params":{"textDocument":{
    "uri":uri,"languageId":"lean4","version":1,"text":CODE}}})
# 等 fileProgress 结束
time.sleep(2)
for attempt in range(20):
    resp = request("$/lean/plainGoal", {"textDocument":{"uri":uri},"position":{"line":4,"character":2}}, timeout=10)
    print("attempt", attempt, "=>", json.dumps(resp, ensure_ascii=False)[:1500] if resp else None)
    if resp and resp.get("result"): break
    time.sleep(1)
# 也试 hover 看是否能拿到目标
hover = request("textDocument/hover", {"textDocument":{"uri":uri},"position":{"line":4,"character":2}}, timeout=10)
print("hover =>", json.dumps(hover, ensure_ascii=False)[:800] if hover else None)
try:
    send_raw({"jsonrpc":"2.0","id":next_id(),"method":"shutdown","params":None})
    send_raw({"jsonrpc":"2.0","method":"exit","params":None}); proc.wait(timeout=5)
except Exception: proc.kill()
print("stderr:", err_lines[-5:])
