@echo off
setlocal
chcp 936 >nul
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
  echo 未检测到 Python，请先安装 Python 并加入 PATH。
  pause
  exit /b 1
)

:menu
cls
echo ============================
echo Weekly Agent
echo ============================
echo 1. 进入对话 Agent（推荐）
echo 2. 快速生成周报（默认配置）
echo 0. 退出
echo.
choice /c 120 /n /m "请输入序号 [1/2/0]："

if errorlevel 3 (
  exit /b 0
)

if errorlevel 2 (
  python main.py --once --config-mode default
  if errorlevel 1 (
    echo 周报生成失败，请查看上方日志。
  )
  echo.
  pause
  goto menu
)

if errorlevel 1 (
  python main.py
  echo.
  pause
  goto menu
)
