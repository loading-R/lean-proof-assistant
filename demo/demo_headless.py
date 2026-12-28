#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Lean 证明助手 —— 无 VS Code 一键演示脚本（v0.3，root 维护）。

直接拉起 python/server.py（与 VS Code 插件相同的 JSONL 协议），
读取 demo/tasks.json 里的任务逐个发送给助手：
  - fill_mechanical：补充机械步骤（后端会真实 Lean 校验，最多 3 次尝试）；
  - explain_error：解释 Lean 报错（不要求编译，不自动校验）。
把回答保存成 Markdown/Lean 文件，并写入 demo/output/。

用法：
    python3 demo/demo_headless.py                 # 跑全部任务
    python3 demo/demo_headless.py --list          # 列出任务
    python3 demo/demo_headless.py --task fill-basic --verbose
    python3 demo/demo_headless.py --model deepseek-v4-pro --max-tokens 16384

依赖：Python 3.9+；DeepSeek key 由后端自动从 project/.env 读取。
"""
import argparse
import datetime
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER = PROJECT_ROOT / "python" / "server.py"
TASKS_FILE = PROJECT_ROOT / "demo" / "tasks.json"
OUTPUT_DIR = PROJECT_ROOT / "demo" / "output"

MODE_LABELS = {
    "fill_mechanical": "补充机械步骤",
    "explain_error": "解释 Lean 报错",
    "mathlib_lookup": "定理名称查询",
}

# 当 demo/tasks.json 不可用时的兜底任务（v0.3：只有两个功能）
FALLBACK_TASKS = {
    "tasks": [
        {
            "id": "fill-linear",
            "title": "补充机械步骤：线性不等式",
            "mode": "fill_mechanical",
            "text": (
                "这个文件里有两个机械小洞（TODO 标记），请补全；不要改其他内容，"
                "给我完整修改后的文件。"
            ),
            "context": (
                "import Mathlib\n\n"
                "example (a b : ℝ) (ha : a ≥ 1) (hb : b ≥ 2) : 2 * a + 3 * b ≥ 8 := by\n"
                "  have h1 : 2 * a ≥ 2 := by\n"
                "    -- TODO: 机械洞\n"
                "    sorry\n"
                "  have h2 : 3 * b ≥ 6 := by\n"
                "    -- TODO: 机械洞\n"
                "    sorry\n"
                "  linarith\n"
            ),
            "check_lean": True,
        },
        {
            "id": "explain-type-mismatch",
            "title": "解释报错：严格/非严格不等式类型不匹配",
            "mode": "explain_error",
            "text": (
                "Lean 在这里报类型不匹配：`exact hx` 无法把 `x > 0` 当成 `x ≥ 0` 用。"
                "请解释原因（缺什么条件/条件顺序），给出修改；仍需证明的部分用 have ... := by sorry 写。"
                "不用保证编译通过，也不要直接给出这个目标的完整证明。"
            ),
            "context": (
                "import Mathlib\n\n"
                "example (x : ℝ) (hx : x > 0) : x ≥ 0 := by\n"
                "  exact hx\n"
            ),
            "check_lean": False,
        },
    ]
}


class BackendClient:
    """server.py 的最简 JSONL 客户端（演示脚本用）。"""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER), "--project-root", str(PROJECT_ROOT)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1, cwd=str(PROJECT_ROOT),
        )
        self._q = None

    def send(self, obj):
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def recv(self, timeout=600):
        import queue as _queue

        if self._q is None:
            self._q = _queue.Queue()

            def _reader():
                assert self.proc.stdout is not None
                for line in self.proc.stdout:
                    line = line.strip()
                    if line:
                        try:
                            self._q.put(json.loads(line))
                        except json.JSONDecodeError:
                            pass

            threading.Thread(target=_reader, daemon=True).start()
        try:
            return self._q.get(timeout=timeout)
        except _queue.Empty:
            raise TimeoutError("等待后端响应超时")

    def request_chat(self, payload, verbose=False):
        """发一次 chat，收集事件直到 done/error。"""
        req_id = f"demo-{int(time.time() * 1000)}"
        self.send({"id": req_id, "type": "chat", "payload": payload})
        text_parts = []
        statuses = []
        started = time.time()
        while True:
            msg = self.recv(timeout=900)
            if msg.get("id") != req_id:
                continue
            if msg.get("type") == "event":
                event = msg.get("event")
                if event == "delta":
                    text_parts.append(msg.get("text", ""))
                    if verbose:
                        sys.stdout.write(msg.get("text", ""))
                        sys.stdout.flush()
                elif event == "status":
                    statuses.append(msg.get("text", ""))
                    print(f"    · {msg.get('text')}")
                elif event == "done":
                    return {
                        "ok": True, "text": msg.get("text") or "".join(text_parts),
                        "lean": msg.get("lean", {}), "usage": msg.get("usage", {}),
                        "elapsed_ms": int((time.time() - started) * 1000),
                        "statuses": statuses,
                    }
            elif msg.get("type") == "error":
                return {"ok": False, "error": msg.get("message"),
                        "text": "".join(text_parts), "lean": {}, "elapsed_ms": 0,
                        "statuses": statuses}

    def close(self):
        try:
            self.send({"id": "shutdown", "type": "shutdown", "payload": {}})
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def extract_lean_blocks(text):
    """从 Markdown 回答中提取 ```lean 代码块。"""
    return re.findall(r"```(?:lean4|lean)\s*\n(.*?)```", text, re.S)


def pick_latest_lean(text):
    blocks = extract_lean_blocks(text)
    return blocks[-1].strip() if blocks else ""


def load_tasks():
    if TASKS_FILE.exists():
        try:
            data = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("tasks"):
                return data
        except Exception as exc:  # noqa: BLE001
            print(f"! 读取 tasks.json 失败：{exc}，改用兜底任务")
    else:
        print(f"! 还没有 {TASKS_FILE}，使用内置兜底任务")
    return FALLBACK_TASKS


def fmt_duration(ms):
    return f"{ms / 1000:.1f}s"


def run_task(client, task, args):
    task_id = task.get("id", "task")
    mode = task.get("mode", "fill_mechanical")
    title = task.get("title", task_id)
    mode_label = MODE_LABELS.get(mode, mode)
    print(f"\n▶ 任务 {task_id}｜{title}")
    print(f"  功能={mode_label}（{mode}）")

    payload = {
        "mode": mode,
        "text": task.get("text", ""),
        "context": {
            "file_name": task.get("file_name", "Demo.lean"),
            "language_id": "lean4",
            "selection": "",
            "file_content": task.get("context", ""),
        },
        "options": {
            "provider": args.provider,
            "model": args.model,
            "max_tokens": args.max_tokens,
            "temperature": 0.2,
        },
    }
    result = client.request_chat(payload, verbose=args.verbose)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    record = {
        "id": task_id, "title": title, "mode": mode,
        "ok": result.get("ok", False),
        "elapsed_ms": result.get("elapsed_ms", 0),
        "lean": result.get("lean", {}),
        "usage": result.get("usage", {}),
        "error": result.get("error", ""),
    }
    if not result.get("ok"):
        print(f"  ✗ 失败：{result.get('error')}")
        record["outputs"] = []
        return record

    text = result["text"]
    lean_code = pick_latest_lean(text)
    md_path = OUTPUT_DIR / f"{task_id}.md"
    lean_path = OUTPUT_DIR / f"{task_id}.lean"
    md_parts = [
        f"# {title}",
        "",
        f"- 任务 id：`{task_id}`",
        f"- 功能：{mode_label}（`{mode}`）",
        f"- 平台：`{args.provider}`",
        f"- 模型：`{args.model}`",
        f"- 耗时：{fmt_duration(record['elapsed_ms'])}",
        "",
        "## 用户请求",
        "",
        "```text",
        task.get("text", ""),
        "```",
        "",
    ]
    if task.get("context"):
        md_parts += ["## 用户提供的 Lean 上下文", "", "```lean", task["context"], "```", ""]
    lean = result.get("lean") or {}
    if lean.get("checked"):
        md_parts += [
            "## Lean 校验",
            "",
            f"- 环境：`{lean.get('env')}`",
            f"- 最终通过：{lean.get('final_ok')}",
            f"- 校验目标：{lean.get('check_target')}（代码块 #{lean.get('block_index')}）",
            f"- 是否截断：{lean.get('truncated')}",
        ]
        mech = lean.get("mechanical") or {}
        if mech:
            md_parts.append(
                f"- 机械步骤：attempts={mech.get('attempts')}，"
                f"已补 {len(mech.get('filled') or [])} 处，"
                f"回退 {len(mech.get('reverted') or [])} 处，fallback={mech.get('fallback')}"
            )
        rounds = lean.get("rounds") or []
        for i, rnd in enumerate(rounds, 1):
            errors = rnd.get("errors") or []
            md_parts.append(f"- 第 {i} 次尝试：{'通过' if rnd.get('ok') else f'{len(errors)} 个错误'}")
            for err in errors[:3]:
                md_parts.append(f"  - `{err.get('line')}:{err.get('column')}` {err.get('message')}")
        md_parts.append("")
    elif lean.get("checked") is False:
        md_parts += ["## Lean 校验", "", "- 该功能不要求 Lean 编译（解释报错模式跳过自动校验）", ""]
    md_parts += ["## 助手回答", "", text, ""]
    md_path.write_text("\n".join(md_parts), encoding="utf-8")
    outputs = [str(md_path.relative_to(PROJECT_ROOT))]
    if lean_code:
        lean_path.write_text(lean_code + "\n", encoding="utf-8")
        outputs.append(str(lean_path.relative_to(PROJECT_ROOT)))
    record["outputs"] = outputs
    record["mechanical"] = lean.get("mechanical") or {}
    print(f"  ✓ 已保存：{', '.join(outputs)}")
    if lean.get("checked"):
        print(f"  · Lean 校验：{'通过' if lean.get('final_ok') else '未通过'}"
              f"（{lean.get('env')}，{len(lean.get('rounds') or [])} 次尝试）")
        mech = lean.get("mechanical") or {}
        if mech:
            print(f"  · 机械步骤：已补 {len(mech.get('filled') or [])} 处，"
                  f"回退 {len(mech.get('reverted') or [])} 处，fallback={mech.get('fallback')}")
    preview = re.sub(r"\s+", " ", text)[:260]
    print(f"  预览：{preview}{'…' if len(text) > 260 else ''}")
    return record


def main():
    parser = argparse.ArgumentParser(description="Lean 证明助手 headless 演示（v0.3）")
    parser.add_argument("--task", action="append", default=[], help="只跑指定任务 id（可多次指定）")
    parser.add_argument("--list", action="store_true", help="列出任务后退出")
    parser.add_argument("--provider", default="deepseek",
                        choices=["deepseek", "openai", "anthropic", "gemini", "custom"],
                        help="LLM 平台（默认 deepseek）")
    parser.add_argument("--model", default="deepseek-flash", help="模型 id（需与平台匹配）")
    parser.add_argument("--max-tokens", type=int, default=16384, help="单次生成最大 token")
    parser.add_argument("--verbose", action="store_true", help="实时打印模型流式输出")
    args = parser.parse_args()

    if not SERVER.exists():
        print(f"错误：找不到 {SERVER}，Python 后端尚未实现。")
        return 1

    tasks_data = load_tasks()
    tasks = tasks_data.get("tasks", [])
    if args.list:
        for task in tasks:
            print(f"- {task.get('id')}｜{task.get('mode')}｜{task.get('title')}")
        return 0
    if args.task:
        wanted = set(args.task)
        tasks = [t for t in tasks if t.get("id") in wanted]
        if not tasks:
            print(f"错误：没有匹配的任务 {sorted(wanted)}")
            return 1

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    print("=" * 68)
    print("Lean 证明助手 · headless demo（v0.9）")
    print(f"平台：{args.provider}｜模型：{args.model}｜任务数：{len(tasks)}")
    print(f"输出目录：{OUTPUT_DIR.relative_to(PROJECT_ROOT)}")
    print("=" * 68)

    started = time.time()
    client = BackendClient()
    records = []
    try:
        client.send({"id": "demo-ping", "type": "ping", "payload": {}})
        ping = client.recv(timeout=30)
        if ping.get("type") != "result" or not ping.get("result", {}).get("ok"):
            print(f"错误：后端 ping 失败：{ping}")
            return 1
        print(f"后端版本 {ping['result'].get('version')}，Python {ping['result'].get('python')}")

        for task in tasks:
            try:
                records.append(run_task(client, task, args))
            except Exception as exc:  # noqa: BLE001
                print(f"  ✗ 任务 {task.get('id')} 异常：{type(exc).__name__}: {exc}")
                records.append({"id": task.get("id"), "ok": False, "error": str(exc)})
    finally:
        client.close()

    summary = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "provider": args.provider,
        "model": args.model,
        "total_elapsed_ms": int((time.time() - started) * 1000),
        "tasks": records,
    }
    (OUTPUT_DIR / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 68)
    print("汇总")
    for rec in records:
        status = "✓" if rec.get("ok") else "✗"
        lean = rec.get("lean") or {}
        lean_text = "未校验"
        if lean.get("checked"):
            lean_text = "Lean✓" if lean.get("final_ok") else "Lean✗"
        mode_label = MODE_LABELS.get(rec.get("mode"), rec.get("mode") or "")
        print(f"  {status} {str(rec.get('id')):<24} {mode_label:<8} {lean_text:<8} "
              f"{fmt_duration(rec.get('elapsed_ms', 0))}")
    print(f"总耗时 {fmt_duration(summary['total_elapsed_ms'])}，"
          f"输出见 {OUTPUT_DIR.relative_to(PROJECT_ROOT)}/")
    print("=" * 68)
    return 0 if all(rec.get("ok") for rec in records) else 1


if __name__ == "__main__":
    sys.exit(main())
