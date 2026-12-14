@echo off
cd /d "%~dp0iPhoneYansitici"
if not exist "iPhoneYansitici.exe" (
  echo [HATA] iPhoneYansitici klasoru bulunamadi. ZIP'in tamamini cikarin.
  pause
  exit /b 1
)
start "" "iPhoneYansitici.exe" --devmode %*
