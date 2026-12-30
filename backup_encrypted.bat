@echo off
cd /d "%~dp0"
echo 正在确保 py7zr 可用（仅首次需联网安装）...
.venv\Scripts\python.exe -m pip install -q py7zr -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 echo [warn] py7zr 安装失败，请检查网络/代理后重试
.venv\Scripts\python.exe backup_encrypted.py
pause
