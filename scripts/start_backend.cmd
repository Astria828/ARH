@echo off
setlocal
cd /d "%~dp0.."
echo 此脚本仅用于开发时单独启动后端。日常请使用项目根目录 start.cmd
call "%~dp0..\start.cmd" -BackendOnly %*
exit /b %ERRORLEVEL%
