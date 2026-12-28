@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %ERRORLEVEL%==0 (set PY=py) else (set PY=python)
echo === CLI goc: doi @username o dong duoi roi chay lai neu can ===
echo   -p all        : ca TikFollowers + TikFames
echo   -s auto       : @username/link ho so -> Follow, link/ID video -> View
echo   --solver chromium : tren Windows tu mo Chrome/Chromium/Edge (khong can Xvfb)
%PY% tiktok_auto_boost.py --solver chromium -p all -s auto -u @username_cua_ban -w 1
pause
