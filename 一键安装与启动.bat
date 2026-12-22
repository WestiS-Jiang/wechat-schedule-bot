@echo off
chcp 65001 >nul
title 微信自动排班助手 · 一键安装与启动
cd /d "%~dp0"

set "PY_CMD="
if exist ".venv\Scripts\python.exe" (
    set "PY_CMD=.venv\Scripts\python.exe"
) else (
    where python >nul 2>nul
    if %errorlevel%==0 (
        set "PY_CMD=python"
    ) else (
        where py >nul 2>nul
        if %errorlevel%==0 (
            set "PY_CMD=py"
        ) else (
            echo ❌ 未检测到 Python，请先安装 Python 3.11（https://www.python.org/downloads/）。
            pause
            exit /b 1
        )
    )
)

"%PY_CMD%" bootstrap.py --launch --port 8780
pause
