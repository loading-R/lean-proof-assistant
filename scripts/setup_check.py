#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Lean 证明助手 —— 环境自检脚本。

检查：Python 版本、项目文件、.env 中的 DeepSeek key、Python 后端自检、
Lean/Mathlib 环境、提示词文件、VS Code 与扩展文件。
加 --live 时会真实请求一次 DeepSeek /models，验证 API Key 是否可用。

用法：
    python3 scripts/setup_check.py
    python3 scripts/setup_check.py --live
"""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_SERVER = PROJECT_ROOT / "python" / "server.py"
ENV_FILE = PROJECT_ROOT / ".env"

OK = "✓"
BAD = "✗"
WARN = "!"


def read_api_key() -> str:
    """从环境变量或 .env 读取 DeepSeek API Key（.env 里变量名是 Deepseek_api）。"""
    if os.environ.get("DEEPSEEK_API_KEY"):
        return os.environ["DEEPSEEK_API_KEY"].strip()
    if not ENV_FILE.exists():
        return ""
    text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip().strip("\"'")
        value = value.strip().strip("\"'")
        if re.search(r"(?i)(deepseek.*(api|key)|api[_-]?key)", name) or "deepseek" in name.lower():
            if value:
                return value
    return ""


def mask_key(key: str) -> str:
    """只显示 key 的前 6 位和后 4 位，用于安全展示。"""
    if not key:
        return "(未配置)"
    if len(key) <= 12:
        return key[:3] + "…"
    return f"{key[:6]}…{key[-4:]}"


def run(cmd, timeout=180, env=None):
    """执行命令并返回 (returncode, stdout+stderr)。"""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            cwd=str(PROJECT_ROOT), env=env,
        )
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except FileNotFoundError:
        return 127, f"命令不存在：{cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "执行超时"


def check_python() -> bool:
    """检查 Python 版本（后端要求 3.9+）。"""
    version = platform.python_version()
    ok = sys.version_info >= (3, 9)
    print(f"{OK if ok else BAD} Python {version}（要求 3.9+）→ {sys.executable}")
    return ok


def check_files() -> bool:
    """检查扩展与后端的关键文件是否齐全。"""
    required = [
        "package.json", "extension.js", "media/chat.js", "media/chat.css",
        "python/server.py",
        "prompts/system_prompt.md",
        "prompts/fill_mechanical.md",
        "prompts/explain_error.md",
        "prompts/mathlib_lookup.md",
        "prompts/en/system_prompt.md",
        "prompts/en/fill_mechanical.md",
        "prompts/en/explain_error.md",
        "prompts/en/mathlib_lookup.md",
    ]
    all_ok = True
    for rel in required:
        exists = (PROJECT_ROOT / rel).exists()
        all_ok = all_ok and exists
        print(f"{OK if exists else BAD} 文件 {rel}")
    return all_ok


def check_api_key() -> bool:
    """检查 .env 中是否有 API Key。"""
    key = read_api_key()
    ok = bool(key)
    print(f"{OK if ok else BAD} DeepSeek API Key：{mask_key(key)}（来源：环境变量或 .env）")
    if ok and ENV_FILE.exists():
        raw = ENV_FILE.read_text(encoding="utf-8", errors="replace").strip()
        print(f"  .env 原始内容长度 {len(raw)} 字节；变量名应形如 Deepseek_api = sk-...")
    return ok


def check_server() -> bool:
    """调用 Python 后端的 --check 模式，验证后端与 Lean 环境探测。"""
    if not PYTHON_SERVER.exists():
        print(f"{BAD} 找不到 {PYTHON_SERVER}，跳过后端自检")
        return False
    rc, out = run([sys.executable, str(PYTHON_SERVER), "--check"], timeout=120)
    if rc != 0:
        print(f"{BAD} 后端 --check 失败（rc={rc}）：{out[:800]}")
        return False
    try:
        data = json.loads(out.splitlines()[-1])
    except Exception:
        print(f"{BAD} 后端 --check 输出不是合法 JSON：{out[:500]}")
        return False
    print(f"{OK} 后端自检：Python {data.get('python')}，提示词齐全={data.get('prompts_ok')}，"
          f"key 可见={data.get('has_api_key')}")
    lean_env = data.get("lean_env") or "(未探测到)"
    lean_ok = bool(data.get("lean_env"))
    print(f"{OK if lean_ok else WARN} Lean 环境：{lean_env}")
    if not lean_ok:
        print("  提示：Lean 校验将退化为 core Lean 或不可用；可在插件设置 leanProofCoach.leanEnvPath 指定 lake 工程目录")
    if not data.get("prompts_ok"):
        print(f"{WARN} 缺失提示词：{data.get('missing_prompts')}")
    return bool(data.get("prompts_ok"))


def check_live_api() -> bool:
    """加 --live 时真实请求 DeepSeek /models，验证 key 是否可用。"""
    key = read_api_key()
    if not key:
        print(f"{BAD} 无法做在线测试：没有 key")
        return False
    req = urllib.request.Request(
        "https://api.deepseek.com/models",
        headers={"Authorization": "Bearer " + key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [m.get("id") for m in data.get("data", [])]
        print(f"{OK} 在线测试通过：HTTP {resp.status}，可用模型 {models}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"{BAD} 在线测试失败：{type(exc).__name__}: {exc}")
        return False


def check_vscode() -> bool:
    """检查 VS Code 命令行与内置 Node（用于语法检查/打包验证）。"""
    code = shutil.which("code") or "/usr/local/bin/code"
    ok = bool(code and Path(code).exists())
    if ok:
        rc, out = run([code, "--version"], timeout=30)
        first = out.splitlines()[0] if out else "?"
        print(f"{OK} VS Code：{first}（{code}）")
        app = Path("/Applications/Visual Studio Code.app/Contents/MacOS/Code")
        print(f"{OK if app.exists() else WARN} 内置 Node 入口：{app}")
    else:
        print(f"{BAD} 找不到 code 命令，无法安装/调试扩展")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Lean 证明助手环境自检")
    parser.add_argument("--live", action="store_true", help="真实请求 DeepSeek /models 验证 key")
    args = parser.parse_args()

    print("=" * 62)
    print("Lean 证明助手 · 环境自检")
    print(f"项目目录：{PROJECT_ROOT}")
    print("=" * 62)

    results = [
        check_python(),
        check_files(),
        check_api_key(),
        check_server(),
        check_vscode(),
    ]
    if args.live:
        results.append(check_live_api())

    print("=" * 62)
    if all(results):
        print(f"{OK} 全部检查通过。")
        return 0
    print(f"{WARN} 有检查项未通过，请看上面的 {BAD} 标记。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
