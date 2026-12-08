@echo off
rem 后台启动 SteamPY 价格监控（无控制台窗口）
rem 需要先在本文件同目录准备好 config.yaml
cd /d "%~dp0"
start "" pythonw.exe -m steampy_watch run
