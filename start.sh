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

while true; do
  clear
  echo "============================"
  echo "Weekly Agent"
  echo "============================"
  echo "1. 进入对话 Agent（推荐）"
  echo "2. 快速生成周报（默认配置）"
  echo "0. 退出"
  echo
  read -r -p "请输入序号 [1/2/0]：" choice

  case "$choice" in
    1)
      "$PY_CMD" main.py || true
      echo
      read -r -p "按回车返回菜单..." _
      ;;
    2)
      "$PY_CMD" main.py --once --config-mode default || echo "周报生成失败，请查看上方日志。"
      echo
      read -r -p "按回车返回菜单..." _
      ;;
    0)
      exit 0
      ;;
    *)
      echo "输入无效，请输入 1、2 或 0。"
      sleep 1
      ;;
  esac
done
