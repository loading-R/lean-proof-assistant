#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 project/ 目录打包成可安装的 VS Code 扩展包（.vsix）。

本脚本不依赖 npm / vsce，只用标准库按 VSIX(OPC) 格式手工构造 zip：
    extension.vsixmanifest   —— 扩展清单
    [Content_Types].xml      —— OPC 内容类型声明
    extension/...            —— 扩展实际文件

用法：
    python3 scripts/package_vsix.py                 # 输出到 project/lean-proof-coach-<version>.vsix
    python3 scripts/package_vsix.py --out /tmp/x.vsix
    python3 scripts/package_vsix.py --no-verify     # 跳过本地安装验证
    python3 scripts/package_vsix.py --verify        # 用隔离的扩展目录试装一次（推荐）
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.sax.saxutils as saxutils
import zipfile
from pathlib import Path

# project/ 根目录：本脚本位于 project/scripts/ 下
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 这些顶层条目不进入 vsix（用户配置/开发资料/产物）
EXCLUDE_TOP = {
    ".env", ".git", ".gitignore", ".vscodeignore", ".DS_Store",
    "demo", "tests", "scripts", "docs", "node_modules", ".vscode",
}

# 任意层级出现的目录/文件后缀也排除
EXCLUDE_DIR_NAMES = {"__pycache__", ".pytest_cache", ".mypy_cache"}
EXCLUDE_SUFFIX = {".pyc", ".pyo", ".vsix", ".log"}


def is_excluded(rel: Path) -> bool:
    """判断一个相对路径是否应被排除。"""
    if rel.parts and rel.parts[0] in EXCLUDE_TOP:
        return True
    # 后端自带的开发期单测不需要打进 vsix（用户用不到，还会增大体积）
    if len(rel.parts) >= 2 and rel.parts[0] == "python" and rel.parts[1] == "tests":
        return True
    if any(part in EXCLUDE_DIR_NAMES for part in rel.parts):
        return True
    if rel.suffix.lower() in EXCLUDE_SUFFIX:
        return True
    if rel.name == ".DS_Store":
        return True
    return False


def collect_files() -> list:
    """收集需要打进 vsix 的文件，返回 [(绝对路径, 相对路径)]，按路径排序保证可复现。"""
    items = []
    for path in sorted(PROJECT_ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(PROJECT_ROOT)
        if is_excluded(rel):
            continue
        items.append((path, rel))
    return items


def build_manifest(pkg: dict) -> str:
    """根据 package.json 生成 extension.vsixmanifest（VSIX 2.0 清单）。"""
    version = pkg.get("version", "0.9.0")
    name = pkg.get("name", "lean-proof-coach")
    publisher = pkg.get("publisher", "local-dev")
    display_name = pkg.get("displayName", name)
    description = pkg.get("description", "")
    categories = ",".join(pkg.get("categories", ["Other"]))
    keywords = ",".join(pkg.get("keywords", []))
    engine = pkg.get("engines", {}).get("vscode", "^1.85.0")

    def esc(text: str) -> str:
        return saxutils.escape(str(text))

    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<PackageManifest Version="2.0.0" '
        'xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" '
        'xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">\n'
        "  <Metadata>\n"
        f'    <Identity Language="en-US" Id="{esc(name)}" Version="{esc(version)}" Publisher="{esc(publisher)}" />\n'
        f"    <DisplayName>{esc(display_name)}</DisplayName>\n"
        f'    <Description xml:space="preserve">{esc(description)}</Description>\n'
        f"    <Tags>{esc(keywords)}</Tags>\n"
        f"    <Categories>{esc(categories)}</Categories>\n"
        "    <GalleryFlags>Public</GalleryFlags>\n"
        "    <Properties>\n"
        f'      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{esc(engine)}" />\n'
        '      <Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value="" />\n'
        '      <Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value="" />\n'
        '      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace" />\n'
        '      <Property Id="Microsoft.VisualStudio.Code.LocalizedLanguages" Value="" />\n'
        '      <Property Id="Microsoft.VisualStudio.Code.ExecutesCode" Value="true" />\n'
        "    </Properties>\n"
        "  </Metadata>\n"
        "  <Installation>\n"
        '    <InstallationTarget Id="Microsoft.VisualStudio.Code" />\n'
        "  </Installation>\n"
        "  <Dependencies/>\n"
        "  <Assets>\n"
        '    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />\n'
        "  </Assets>\n"
        "</PackageManifest>\n"
    )


def build_content_types(files: list) -> str:
    """生成 [Content_Types].xml：为实际出现的扩展名声明内容类型。"""
    # 常见扩展名的 MIME 映射（未列出的用 application/octet-stream）
    mime_map = {
        "json": "application/json",
        "js": "application/javascript",
        "mjs": "application/javascript",
        "css": "text/css",
        "html": "text/html",
        "md": "text/markdown",
        "svg": "image/svg+xml",
        "png": "image/png",
        "jpg": "image/jpeg",
        "gif": "image/gif",
        "txt": "text/plain",
        "py": "text/plain",
        "toml": "text/plain",
        "lean": "text/plain",
        "xml": "text/xml",
        "vsixmanifest": "text/xml",
    }
    exts = sorted({rel.suffix.lstrip(".").lower() for _, rel in files if rel.suffix})
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '  <Default Extension="vsixmanifest" ContentType="text/xml" />',
    ]
    for ext in exts:
        if ext == "vsixmanifest":
            continue
        mime = mime_map.get(ext, "application/octet-stream")
        lines.append(f'  <Default Extension="{ext}" ContentType="{mime}" />')
    lines.append("</Types>\n")
    return "\n".join(lines)


def write_vsix(vsix_path: Path) -> None:
    """真正写 .vsix zip 文件。"""
    pkg_path = PROJECT_ROOT / "package.json"
    if not pkg_path.exists():
        raise SystemExit("错误：找不到 project/package.json，扩展清单还没有生成。")
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    files = collect_files()
    if not any(rel.name == "extension.js" for _, rel in files):
        raise SystemExit("错误：project/extension.js 不存在，扩展尚未创建。")

    manifest = build_manifest(pkg)
    content_types = build_content_types(files)

    vsix_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(vsix_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # 固定时间戳，便于产物可复现
        def add_bytes(name: str, data: bytes) -> None:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)

        add_bytes("extension.vsixmanifest", manifest.encode("utf-8"))
        add_bytes("[Content_Types].xml", content_types.encode("utf-8"))
        for abs_path, rel in files:
            add_bytes("extension/" + rel.as_posix(), abs_path.read_bytes())

    size_mb = vsix_path.stat().st_size / 1024 / 1024
    print(f"已生成：{vsix_path}（{len(files) + 2} 个文件，{size_mb:.2f} MB）")


def verify_install(vsix_path: Path) -> bool:
    """用隔离的扩展目录试装一次，验证 vsix 是否合法（不污染用户 VS Code）。"""
    code = shutil.which("code") or "/usr/local/bin/code"
    if not Path(code).exists():
        print("跳过安装验证：找不到 code 命令。")
        return True
    tmp_dir = tempfile.mkdtemp(prefix="lean_coach_vsix_")
    ext_dir = Path(tmp_dir) / "extensions"
    ext_dir.mkdir()
    try:
        result = subprocess.run(
            [code, "--extensions-dir", str(ext_dir), "--install-extension", str(vsix_path), "--force"],
            capture_output=True, text=True, timeout=180,
        )
        out = (result.stdout + result.stderr).strip()
        print("安装验证输出：", out[-3000:])
        if result.returncode != 0:
            print("安装验证失败。")
            return False
        installed = list(ext_dir.glob("local-dev.lean-proof-coach-*")) + list(ext_dir.glob("*lean-proof-coach*"))
        if installed:
            print(f"安装验证通过：{installed[0]}")
            return True
        print("安装命令成功，但没在隔离扩展目录里找到扩展文件夹。")
        return False
    except subprocess.TimeoutExpired:
        print("安装验证超时。")
        return False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="打包 Lean 证明助手 VS Code 扩展")
    parser.add_argument("--out", default="", help="输出 .vsix 路径（默认 project/lean-proof-coach-<version>.vsix）")
    parser.add_argument("--verify", action="store_true", default=True, help="打包后试装验证（默认开启）")
    parser.add_argument("--no-verify", dest="verify", action="store_false", help="跳过试装验证")
    args = parser.parse_args()

    pkg = json.loads((PROJECT_ROOT / "package.json").read_text(encoding="utf-8"))
    version = pkg.get("version", "0.9.0")
    out = Path(args.out) if args.out else PROJECT_ROOT / f"lean-proof-coach-{version}.vsix"
    write_vsix(out)
    if args.verify:
        return 0 if verify_install(out) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
