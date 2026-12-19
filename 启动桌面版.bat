@echo off
chcp 65001 >nul
cd /d "%~dp0"
title CodeVault 桌面版
echo 正在启动 CodeVault 桌面版，请稍候...
pythonw "桌面版.py"
if errorlevel 1 (
    echo.
    echo 启动失败，请查看 desktop_error.log
    pause
)
