@echo off
title Market Watch (Hangqing Jiance) Launcher
setlocal enabledelayedexpansion
cd /d "%~dp0"

REM ----------------------------------------------------------------------------
REM Resolve a *runnable* Python interpreter from the project venv.
REM We do NOT trust `if exist` alone: a junction/reparse point can report the
REM file as present while CreateProcess still fails to load it (the exact
REM "不是内部或外部命令" symptom). So we actually test-run the candidate
REM interpreter with `--version` and only accept it if it returns rc==0.
REM ----------------------------------------------------------------------------
set "VENV_PY="

for %%P in ("%~dp0.venv\Scripts\python.exe" "%~dp0..\.venv\Scripts\python.exe") do (
    if not defined VENV_PY (
        if exist "%%~P" (
            "%%~P" --version >nul 2>&1
            if !errorlevel! == 0 set "VENV_PY=%%~P"
        )
    )
)

REM Fallback 1: system `python` on PATH
if not defined VENV_PY (
    where python >nul 2>&1
    if !errorlevel! == 0 (
        python --version >nul 2>&1
        if !errorlevel! == 0 set "VENV_PY=python"
    )
)

REM Fallback 2: Windows `py` launcher
if not defined VENV_PY (
    where py >nul 2>&1
    if !errorlevel! == 0 (
        py --version >nul 2>&1
        if !errorlevel! == 0 set "VENV_PY=py"
    )
)

if not defined VENV_PY (
    echo [ERROR] 未找到可用的 Python 解释器。
    echo   期望路径: %~dp0.venv\Scripts\python.exe
    echo   请确认虚拟环境存在且未损坏；若使用 junction，请确认其目标目录可访问。
    echo   也可手动在终端执行:  py -3 "%~dp0launcher.py"
    pause
    exit /b 1
)

"%VENV_PY%" "%~dp0launcher.py"
REM 2026-10-04: [3] 静默启动完成后 launcher 以退出码 10 结束 ——
REM 此时跳过 pause，让本窗口自动关闭（前台只留面板窗口 + 托盘）。
if "%errorlevel%"=="10" goto :eof
pause
