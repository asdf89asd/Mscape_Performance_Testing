@echo off
chcp 65001 >nul
cd /d "%~dp0"
python build_and_deploy.py --build-all
echo.
pause
