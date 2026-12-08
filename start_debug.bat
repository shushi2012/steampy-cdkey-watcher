@echo off
rem 前台启动（能看到日志输出，适合第一次调试）
cd /d "%~dp0"
python -m steampy_watch run
pause
