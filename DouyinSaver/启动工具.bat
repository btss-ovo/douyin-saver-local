@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title 抖存 - 本地视频保存工具

if not exist "runtime\python.exe" (
  echo.
  echo 启动失败：找不到 runtime\python.exe
  echo 请确认整个 DouyinSaver 文件夹完整，不要单独移动这个启动文件。
  echo.
  pause
  exit /b 1
)

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONNOUSERSITE=1"

"runtime\python.exe" "app.py"
if errorlevel 1 (
  echo.
  echo 工具意外退出，请把上面的提示保留下来用于排查。
  pause
)
endlocal
