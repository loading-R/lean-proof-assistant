#!/usr/bin/env bash
# ============================================================================
# 重新生成 docs/ui-mockups/*.png（1400×900）
#
# 依赖：macOS 自带 Google Chrome（无需 node / playwright）。
# 用法：
#   bash docs/ui-mockups/src/render.sh            # 渲染全部 8 张
#   bash docs/ui-mockups/src/render.sh A-copilot-minimal E1-diagnostic-card
# 可通过环境变量 CHROME 指定 Chrome 路径。
# ============================================================================
set -euo pipefail
cd "$(dirname "$0")"

CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
OUT_DIR="$(cd .. && pwd)"
PROFILE_DIR="$(mktemp -d)"
trap 'rm -rf "$PROFILE_DIR"' EXIT

ALL=(
  "A-copilot-minimal"
  "B-cursor-inline"
  "C-task-flow"
  "D-current-slim"
  "E1-diagnostic-card"
  "E2-auto-explain"
  "E3-auto-intent"
  "E4-editor-inline"
)

if [ "$#" -gt 0 ]; then
  PAGES=("$@")
else
  PAGES=("${ALL[@]}")
fi

for name in "${PAGES[@]}"; do
  html="$(pwd)/${name}.html"
  png="${OUT_DIR}/${name}.png"
  if [ ! -f "$html" ]; then
    echo "missing: $html" >&2
    exit 1
  fi
  "$CHROME" \
    --headless=new \
    --disable-gpu \
    --hide-scrollbars \
    --force-device-scale-factor=1 \
    --user-data-dir="$PROFILE_DIR" \
    --window-size=1400,900 \
    --screenshot="$png" \
    "file://${html}" >/dev/null 2>&1
  echo "rendered $(basename "$png")"
done
