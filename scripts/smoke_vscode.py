#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VS Code 真实冒烟测试（root 维护）。

用"扩展开发宿主"方式启动一个隔离的 VS Code 窗口：
  - 独立 --user-data-dir / --extensions-dir，不污染用户配置；
  - 通过 --extensionDevelopmentPath 加载本项目扩展；
  - 设置环境变量 LEAN_COACH_SELFTEST，让扩展激活后自动完成
    「启动 Python 后端 → ping → 打开侧边栏 Webview → 收到 webview ready
      → 用 Lean LSP 请求当前目标状态（v0.2）→ 写结果 → 退出」。

注意：在 macOS 上启动 GUI 窗口需要访问 ~/Library 下的 VS Code 日志/缓存目录，
因此本脚本适合在有图形界面、且允许启动 VS Code 的普通终端里运行；
如果在受限沙箱中运行，可能拿不到 selftest 结果（会输出诊断信息）。

用法：
    python3 scripts/smoke_vscode.py
    python3 scripts/smoke_vscode.py --keep-dir   # 保留临时目录便于排查
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CODE_CLI = shutil.which("code") or "/usr/local/bin/code"


def kill_smoke_window(user_dir: Path) -> None:
    """兜底：按 --user-data-dir 精确结束本次冒烟启动的 VS Code 进程。"""
    try:
        subprocess.run(
            ["pkill", "-f", "--user-data-dir", str(user_dir)],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="VS Code 扩展真实冒烟测试")
    parser.add_argument("--keep-dir", action="store_true", help="保留临时目录便于排查")
    parser.add_argument("--timeout", type=int, default=240,
                        help="等待自检结果的秒数（首次 Lean LSP 需要加载 Mathlib，默认 240s）")
    parser.add_argument("--allow-no-goals", action="store_true",
                        help="允许 goals 自检失败/缺失（例如机器上没有 Lean 环境时）")
    args = parser.parse_args()

    if not Path(CODE_CLI).exists():
        print(f"错误：找不到 VS Code 命令行 {CODE_CLI}")
        return 1
    if not (PROJECT_ROOT / "extension.js").exists():
        print("错误：扩展文件还不存在，无法冒烟。")
        return 1

    tmp_root = Path(tempfile.mkdtemp(prefix="lean_coach_smoke_"))
    user_dir = tmp_root / "user"
    ext_dir = tmp_root / "extensions"
    ws_dir = tmp_root / "workspace"
    selftest_file = tmp_root / "selftest.json"
    log_file = tmp_root / "vscode.log"
    for d in (user_dir, ext_dir, ws_dir):
        d.mkdir(parents=True, exist_ok=True)
    # 打开一个 Lean 文件作为窗口入口（onStartupFinished 也会保证激活）
    sample = ws_dir / "Smoke.lean"
    sample.write_text("import Mathlib\n\nexample : (1 : Nat) = 1 := by rfl\n", encoding="utf-8")

    env = dict(os.environ)
    env["LEAN_COACH_SELFTEST"] = str(selftest_file)
    env["PATH"] = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + env.get("PATH", "")

    cmd = [
        str(CODE_CLI), "--new-window",
        "--user-data-dir", str(user_dir),
        "--extensions-dir", str(ext_dir),
        "--disable-extensions",
        "--extensionDevelopmentPath", str(PROJECT_ROOT),
        "--skip-welcome",
        str(sample),
    ]
    print("启动 VS Code 测试窗口（自检完成后会自动关闭）…")
    print("命令：", " ".join(cmd))
    started = time.time()

    # 用日志文件接住 CLI/VS Code 输出：不要用 PIPE，否则 GUI 子进程持有管道会挂住父进程
    with open(log_file, "w", encoding="utf-8") as log_fp:
        proc = subprocess.Popen(cmd, env=env, stdout=log_fp, stderr=subprocess.STDOUT)

    # 轮询自检结果文件
    data = {}
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        if selftest_file.exists():
            try:
                data = json.loads(selftest_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                data = {}
            break
        if proc.poll() is not None and selftest_file.exists():
            break
        time.sleep(1)

    # 等窗口自行退出，最多 15s；否则按 user-data-dir 精确清理
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        print("VS Code 没有自行退出，正在精确关闭本次测试窗口…")
        kill_smoke_window(user_dir)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    elapsed = time.time() - started
    print(f"测试窗口生命周期：{elapsed:.1f}s")
    if log_file.exists():
        tail = log_file.read_text(encoding="utf-8", errors="replace").strip()[-2500:]
        if tail:
            print("---- VS Code 日志（末尾）----")
            print(tail)
            print("---------------------------")

    ok = bool(data)
    print("冒烟结果：", json.dumps(data, ensure_ascii=False, indent=2))
    backend_ok = bool(data.get("backend", {}).get("ok"))
    webview_ok = bool(data.get("webviewReady"))
    goals = data.get("goals") or {}
    goals_checked = bool(goals.get("checked"))
    goals_ok = goals_checked and bool(goals.get("ok")) and bool(goals.get("renderedHasTurnstile"))
    if args.allow_no_goals:
        goals_pass = True
    else:
        goals_pass = goals_ok
    passed = ok and bool(data.get("activated")) and backend_ok and webview_ok and goals_pass
    if passed:
        print("✓ VS Code 冒烟通过：扩展激活、Python 后端 ping、Webview ready 全部正常。")
        if goals_ok:
            print(
                "  LSP 目标状态：Lean LSP ok（{} 个目标，env={}，耗时 {}ms）".format(
                    goals.get("goalsCount", "?"), goals.get("env") or "?", goals.get("elapsedMs", "?")
                )
            )
        elif args.allow_no_goals:
            print("  LSP 目标状态：未通过/缺失（--allow-no-goals 已放宽）：", goals.get("error") or "无 goals 字段")
    else:
        print("✗ VS Code 冒烟未通过。")
        if data.get("error"):
            print("  扩展自检错误：", data["error"])
        if not goals_ok and not args.allow_no_goals:
            print("  目标状态自检未通过：", goals.get("error") or f"goals={goals!r}")
        if not data:
            print("  没有收到自检结果文件，可能是 GUI 启动受环境限制，或扩展激活失败。")

    if args.keep_dir:
        print(f"临时目录保留在：{tmp_root}")
    else:
        shutil.rmtree(tmp_root, ignore_errors=True)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
