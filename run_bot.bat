@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %ERRORLEVEL%==0 (set PY=py) else (set PY=python)
echo Dang chay Telegram bot... (Ctrl+C de dung)
%PY% telegram_bot.py
echo.
echo Bot da dung.
pause
