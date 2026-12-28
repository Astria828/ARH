@echo off
setlocal
echo 此脚本仅用于开发时单独启动 Vite。日常请使用项目根目录 start.cmd
call "%~dp0..\start.cmd" -UiOnly %*
exit /b %ERRORLEVEL%
