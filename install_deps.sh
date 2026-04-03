#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

PY_CMD=""
if command -v python3 >/dev/null 2>&1; then
  PY_CMD="python3"
elif command -v python >/dev/null 2>&1; then
  PY_CMD="python"
fi

if [[ -z "$PY_CMD" ]]; then
  echo "未检测到 Python，请先安装 Python 3。"
  read -r -p "按回车退出..." _
  exit 1
fi

if [[ ! -f requirements.txt ]]; then
  echo "未找到 requirements.txt，无法继续。"
  read -r -p "按回车退出..." _
  exit 1
fi

echo "使用解释器：$PY_CMD"
echo "[1/3] 升级 pip..."
"$PY_CMD" -m pip install --upgrade pip

echo "[2/3] 安装项目依赖..."
"$PY_CMD" -m pip install -r requirements.txt

echo "[3/3] 依赖安装完成。"
echo "可运行：./start.sh"
read -r -p "按回车退出..." _
