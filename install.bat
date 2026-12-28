@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Cai dat TikTok Auto Boost (Windows) ===
where py >nul 2>nul
if %ERRORLEVEL%==0 (
  set PY=py
) else (
  set PY=python
)
%PY% --version
if %ERRORLEVEL% neq 0 (
  echo Loi: chua cai Python. Tai Python 3.11-3.13 64-bit tu https://www.python.org/downloads/
  echo Nho tich chon "Add python.exe to PATH" khi cai.
  pause
  exit /b 1
)
%PY% -m pip install --upgrade pip
%PY% -m pip install -r requirements.txt
if %ERRORLEVEL% neq 0 (
  echo Loi: cai thu vien that bai. Kiem tra mang va thu lai.
  pause
  exit /b 1
)
if not exist config.json (
  copy config.example.json config.json >nul
  echo Da tao config.json tu config.example.json - hay mo file nay va dien token bot + admin id.
)
echo.
echo Cai dat xong. Buoc tiep theo:
echo  1. Mo config.json, dien telegram_bot_token va admin_ids.
echo  2. Chay run_bot.bat de mo Telegram bot.
echo     (Neu chua biet admin id: chay bot, nhan /whoami cho bot, bot se bao ID.)
echo.
pause
