@echo off
chcp 65001 >nul
title 啾快传 · 局域网不限速快传
cd /d "%~dp0"
set "PYTHONUTF8=1"

if exist "%~dp0啾快传.exe" (
  "%~dp0啾快传.exe" %*
  if errorlevel 1 pause
  exit /b
)

where python >nul 2>nul
if errorlevel 1 (
  echo.
  echo 没有找到「啾快传.exe」，也没有检测到 Python。
  echo 请保持程序文件夹完整；或安装 Python 3.9 或更新版本后重试。
  echo.
  pause
  exit /b 1
)

python "%~dp0jiufast.py" --open %*
if errorlevel 1 pause
