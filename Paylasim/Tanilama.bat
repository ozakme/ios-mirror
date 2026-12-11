@echo off
chcp 65001 >nul
if not exist "%~dp0araclar\Tanilama.ps1" (
  echo [HATA] araclar\Tanilama.ps1 bulunamadi.
  echo Lutfen ZIP dosyasinin tamamini bir klasore cikarin, sadece .bat dosyasini kopyalamayin.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0araclar\Tanilama.ps1" %*
pause
