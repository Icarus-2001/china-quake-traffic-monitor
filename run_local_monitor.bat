@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 中国地震道路通行自动追踪（本机测试版 M>=5.5）
python -u -m app.main daemon
pause
