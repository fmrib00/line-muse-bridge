@echo off
rem Double-click to install or upgrade the LINE <-> Muse bridge.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\install.ps1"
echo.
pause
