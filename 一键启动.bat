@echo off
REM =============================================================================
REM  一键启动（2026-10-04）
REM  拉起：监控 + 图表服务 + 面板 + 看门狗，然后本窗口自动关闭，
REM  之后由**系统托盘**图标常驻（绿=全活 / 黄=部分停 / 红=有崩溃）。
REM
REM  与「行情检测.bat」的关系：后者是**交互菜单**（逐项单独启停 + 管理），
REM  两者都保留、各司其职。本文件只做"全量启动"，不改动那个菜单。
REM
REM  解释器探测逻辑与 行情检测.bat 保持一致（junction 下 `if exist` 不可信，
REM  必须 test-run `--version` 确认 rc==0）。
REM =============================================================================
title 缠论监测 - 一键启动
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "VENV_PY="

for %%P in ("%~dp0.venv\Scripts\python.exe" "%~dp0..\.venv\Scripts\python.exe") do (
    if not defined VENV_PY (
        if exist "%%~P" (
            "%%~P" --version >nul 2>&1
            if !errorlevel! == 0 set "VENV_PY=%%~P"
        )
    )
)

if not defined VENV_PY (
    where python >nul 2>&1
    if !errorlevel! == 0 (
        python --version >nul 2>&1
        if !errorlevel! == 0 set "VENV_PY=python"
    )
)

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
    echo   若使用 junction，请确认其目标目录可访问。
    echo   可手动执行:  py -3 "%~dp0start_all.py"
    pause
    exit /b 1
)

REM -u 关闭输出缓冲，保证启动进度实时可见（崩溃时最后几行也能立刻看到）
"%VENV_PY%" -u "%~dp0start_all.py" %*

REM start_all.py 拉起四进程后即以分离方式派生**独立托盘进程**，本行随即返回；
REM 本窗口随之**自动关闭**，前台只留面板窗口 + 系统托盘图标。
REM 仅当退出码非 0（异常 / 被中断）时停一下，让报错可见。
if not "%errorlevel%"=="0" pause
