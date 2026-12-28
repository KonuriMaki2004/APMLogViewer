@echo off
setlocal
chcp 65001 >nul 2>nul
set "PYTHONUTF8=1"
"%~dp0apmlog-cli.exe" %*
exit /b %ERRORLEVEL%
