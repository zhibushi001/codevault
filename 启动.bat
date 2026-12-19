@echo off
chcp 65001 >nul
title CodeVault - 多平台仓库管理
cd /d "%~dp0"

echo.
echo   CodeVault 启动中...
echo   浏览器会自动打开；若没弹出，请手动访问 http://127.0.0.1:8765/
echo   关闭本窗口即停止服务
echo.

python server.py
if errorlevel 1 (
  echo.
  echo   [错误] 未能启动 Python 服务。
  echo   请确认已安装 Python 并在 PATH 中，或改用 py server.py
  echo.
  py server.py
)
pause
