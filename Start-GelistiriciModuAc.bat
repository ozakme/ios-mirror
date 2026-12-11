@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0usbmux-mirror\scripts\Start-GelistiriciModuAc.ps1" %*
if errorlevel 1 pause
