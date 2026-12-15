@echo off
setlocal EnableExtensions
chcp 65001 >nul
title iPhone USB Yansitici

set "ROOT=%~dp0"
set "APP=%ROOT%usbmux-mirror"
set "VENV_PY=%APP%\.venv\Scripts\python.exe"
set "REQ_FILE=%APP%\requirements-browser.txt"

if not exist "%APP%\server.py" (
    echo [HATA] "%APP%\server.py" bulunamadi. Klasor yapisini kontrol edin.
    pause
    exit /b 1
)

if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import wsproto, pymobiledevice3" >nul 2>&1
    if not errorlevel 1 goto sunucu_baslat
)

echo.
echo [BILGI] Hazir Python ortami bulunamadi veya bu bilgisayara yeniden kurulmasi gerekiyor.
set "PY_CMD="

py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
    goto venv_olustur
)

python -c "import sys" >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
    goto venv_olustur
)

echo.
echo [HATA] Python 3.10+ bulunamadi.
echo Lutfen bu bilgisayara Python 3.10 veya uzeri kurup tekrar deneyin.
pause
exit /b 1

:venv_olustur
echo [BILGI] Sanal ortam (.venv) hazirlaniyor...
if exist "%APP%\.venv" rmdir /s /q "%APP%\.venv"

%PY_CMD% -m venv "%APP%\.venv"
if errorlevel 1 (
    echo.
    echo [HATA] Sanal ortam (.venv) olusturulamadi.
    pause
    exit /b 1
)

echo [BILGI] Gerekli paketler kuruluyor (yalnizca ilk seferde yapilir)...
"%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 (
    echo.
    echo [HATA] Gerekli paketler kurulurken hata olustu.
    echo Sirket aginda proxy/sertifika engeli varsa BT ekibinizden pip erisimi isteyebilirsiniz.
    pause
    exit /b 1
)

"%VENV_PY%" -c "import wsproto, pymobiledevice3" >nul 2>&1
if errorlevel 1 (
    echo.
    echo [HATA] Paketler kuruldu ancak dogrulanamadi.
    pause
    exit /b 1
)

:sunucu_baslat
echo.
echo [BILGI] iPhone USB Yansitici tarayici modunda baslatiliyor...
echo [BILGI] Tarayici penceresi kapandiginda sunucu otomatik olarak kapanir.
echo.
cd /d "%APP%"
"%VENV_PY%" "%APP%\server.py" --browser %*
if errorlevel 1 (
    echo.
    echo [HATA] Sunucu beklenmedik bir hatayla durdu.
    pause
    exit /b 1
)
exit /b 0
