#!/usr/bin/env bash
set -euo pipefail

# Idempotent installer for antigravity-feishu-notifier.
# Works whether run from a standalone git clone or directly inside ~/.gemini/config/plugins/feishu-notifier.

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET_DIR="${ANTIGRAVITY_PLUGIN_DIR:-$HOME/.gemini/config/plugins/feishu-notifier}"

echo "[1/4] 准备插件目录：$TARGET_DIR"
mkdir -p "$TARGET_DIR"

SRC_REAL="$(cd "$SRC_DIR" && pwd -P)"
TGT_REAL="$(cd "$TARGET_DIR" && pwd -P)"

if [ "$SRC_REAL" != "$TGT_REAL" ]; then
  rsync -a \
    --exclude='.git' \
    --exclude='.venv' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.DS_Store' \
    --exclude='docs' \
    "$SRC_DIR/" "$TARGET_DIR/"
fi

echo "[2/4] 选择兼容的 Python 解释器（优先 Python 3.11 / 3.12 / 3.13）"
PICKED_PY=""
for cand in \
  /opt/homebrew/bin/python3.11 \
  /opt/homebrew/bin/python3.12 \
  /opt/homebrew/bin/python3.13 \
  /usr/local/bin/python3.11 \
  /usr/local/bin/python3.12 \
  /usr/local/bin/python3.13 \
  python3.11 \
  python3.12 \
  python3.13 \
  python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    PICKED_PY="$(command -v "$cand")"
    break
  fi
done

if [ -z "$PICKED_PY" ]; then
  echo "错误：未找到 Python 3（需要 Python 3.11+）。" >&2
  exit 1
fi
echo "      使用解释器：$PICKED_PY"

VENV_DIR="$TARGET_DIR/sidecars/feishu-daemon/.venv"
REQ_FILE="$TARGET_DIR/sidecars/feishu-daemon/requirements.txt"

echo "[3/4] 创建插件专属虚拟环境并安装飞书官方 SDK (lark-oapi)"
if command -v uv >/dev/null 2>&1; then
  uv venv --python "$PICKED_PY" "$VENV_DIR"
  uv pip install --python "$VENV_DIR/bin/python" -r "$REQ_FILE"
else
  "$PICKED_PY" -m venv "$VENV_DIR"
  "$VENV_DIR/bin/python" -m pip install --upgrade pip
  "$VENV_DIR/bin/python" -m pip install -r "$REQ_FILE"
fi

chmod +x \
  "$TARGET_DIR/scripts/hook_dispatch.py" \
  "$TARGET_DIR/scripts/ctl.py" \
  "$TARGET_DIR/sidecars/feishu-daemon/run.sh" \
  "$TARGET_DIR/sidecars/feishu-daemon/daemon.py"

echo "[4/4] 执行健康检查与本地单元测试"
python3 -B "$TARGET_DIR/scripts/ctl.py" doctor
"$VENV_DIR/bin/python" -B "$TARGET_DIR/tests/test_feishu_notifier.py"

echo ""
echo "安装完成！下一步请人工完成飞书凭证配置与绑定："
echo "1. 在 Antigravity 打开插件页 customization://feishu-notifier（如未显示请重启一次 Antigravity App）。"
echo "2. 填入 FEISHU_APP_ID 与 FEISHU_APP_SECRET 并启用插件。"
echo "3. 运行 python3 -B $TARGET_DIR/scripts/ctl.py status --show-bind-code 获取 6 位绑定码，并在飞书私聊机器人发送 /bind 验证码。"
