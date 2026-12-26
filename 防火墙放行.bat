@echo off
chcp 65001 >nul
title 啾快传 · 防火墙放行

net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo 需要管理员权限：请右键点击本文件，选择「以管理员身份运行」。
  echo.
  pause
  exit /b 1
)

echo 正在为「啾快传」放行 TCP 8654 端口...
netsh advfirewall firewall delete rule name="啾快传 8654 (TCP)" >nul 2>&1
netsh advfirewall firewall add rule name="啾快传 8654 (TCP)" dir=in action=allow protocol=TCP localport=8654 profile=any >nul
if errorlevel 1 (
  echo 添加防火墙规则失败，请确认 Windows 防火墙服务正常运行。
) else (
  echo 已完成：TCP 8654 端口已放行，同一局域网内的手机和其它电脑可以访问啾快传。
  echo 如果改过端口，请把本文件里的 8654 改成实际端口后再运行一次。
)
echo.
pause
