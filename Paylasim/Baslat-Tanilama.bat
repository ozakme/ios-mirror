@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
title iPhone USB Yansitici - Tanilama ve Baslatma

set "BASE=%~dp0"
set "APPDIR=%BASE%iPhoneYansitici"
set "EXE=%APPDIR%\iPhoneYansitici.exe"
set "INTERNAL=%APPDIR%\_internal"
set "MANIFEST=%INTERNAL%\manifest.txt"

echo ==============================================================
echo   iPhone USB Yansitici - Adim Adim Acilis Tanilama Araci
echo ==============================================================
echo Calisma dizini: !BASE!
echo.

echo [1/7] Klasor ve ZIP cikarma kontrolu...
if not exist "%INTERNAL%\python312.dll" goto :err_missing_internal
echo   [OK] _internal\python312.dll mevcut.

echo [2/7] Ana EXE dosyasi kontrolu...
if not exist "%EXE%" goto :err_missing_exe
echo   [OK] iPhoneYansitici.exe mevcut.

echo [3/7] Alt kutuphane [.dll / .pyd] eksik veya karantina kontrolu...
set "MISSING_COUNT=0"
if not exist "%MANIFEST%" goto :skip_manifest
for /f "usebackq delims=" %%R in ("%MANIFEST%") do (
    if not exist "%APPDIR%\%%R" (
        echo   [EKSIK / KARANTINA] %%R
        set /a MISSING_COUNT+=1
    )
)
if !MISSING_COUNT! gtr 0 goto :err_missing_dlls
echo   [OK] Tum .dll ve .pyd alt dosyalari eksiksiz yerinde.
goto :step4

:skip_manifest
echo   [BILGI] manifest.txt bulunamadi, bu adim atlandi.

:step4
echo [4/7] Internetten indirme damgasi [SmartScreen / Zone.Identifier] kontrolu...
findstr /r "." "%EXE%:Zone.Identifier" >nul 2>&1
if not errorlevel 1 goto :warn_motw
echo   [OK] Zone.Identifier engeli gorunmuyor.
goto :step5

:warn_motw
echo   [UYARI] EXE uzerinde internetten indirildi [Zone.Identifier] isareti var.
echo          Takilirsa ZIP dosyasina sag tik -^> Ozellikler -^> Engellemeyi Kaldir secip tekrar cikarin.

:step5
echo [5/7] Gecici klasor [TEMP] ve port kontrolu...
echo test > "%TEMP%\iphone_yansitici_write_test.tmp" 2>nul
if not exist "%TEMP%\iphone_yansitici_write_test.tmp" goto :warn_temp
del /q "%TEMP%\iphone_yansitici_write_test.tmp" >nul 2>&1
echo   [OK] TEMP klasoru yazilabilir: !TEMP!
goto :check_ports

:warn_temp
echo   [UYARI] TEMP klasorune yazilamadi: !TEMP!

:check_ports
netstat -an | findstr "127.0.0.1:27015" >nul 2>&1
if not errorlevel 1 echo   [OK] Apple Mobile Device [iTunes usbmuxd] port 27015 dinliyor.
if errorlevel 1 echo   [BILGI] Port 27015 su an dinlemiyor [iTunes kurulu degilse sadece Wi-Fi eslestirme calisir].

echo [6/7] EXE ic bilesen on testi [--self-test] calistiriliyor...
"%EXE%" --self-test
set "ST_CODE=%ERRORLEVEL%"
if not "%ST_CODE%"=="0" goto :err_selftest

echo.
echo [7/7] On test basarili - Sunucu ve Edge uygulama penceresi baslatiliyor...
echo       [Pencere otomatik acilmazsa asagida yazan http://127.0.0.1:... adresini Edge'e yapistirin]
echo       [Kapatmak icin tarayici penceresini veya bu konsolu kapatabilirsiniz]
echo.
cd /d "%APPDIR%"
"%EXE%" %*
set "RUN_CODE=%ERRORLEVEL%"
echo.
echo [BILGI] Uygulama kapandi [Cikis kodu: !RUN_CODE!].
if not "!RUN_CODE!"=="0" goto :show_logs
pause
exit /b 0

:show_logs
if exist "%TEMP%\iphone_yansitici_crash.log" type "%TEMP%\iphone_yansitici_crash.log"
if exist "%LOCALAPPDATA%\iPhoneUsbmuxMirror\app.log" type "%LOCALAPPDATA%\iPhoneUsbmuxMirror\app.log"
pause
exit /b !RUN_CODE!

:err_missing_internal
echo   [HATA] _internal\python312.dll bulunamadi.
echo   Lutfen ZIP dosyasina sag tiklayip Tumunu Cikart yaptiktan sonra tekrar deneyin.
echo.
pause
exit /b 1

:err_missing_exe
echo   [HATA] iPhoneYansitici.exe bulunamadi [antivirus karantinaya almis olabilir].
echo.
pause
exit /b 1

:err_missing_dlls
echo   [HATA] Toplam !MISSING_COUNT! alt dosya eksik [buyuk olasilikla antivirus karantinaya aldi].
echo.
pause
exit /b 1

:err_selftest
echo.
echo ==============================================================
echo   [HATA] EXE ON TESTTE DURDU - Windows Cikis Kodu: !ST_CODE!
echo ==============================================================
if "!ST_CODE!"=="-1073741790" echo   Anlami: 0xC0000022 [STATUS_ACCESS_DENIED] - Dosya/klasor calistirma izni reddedildi.
if "!ST_CODE!"=="-1073741790" icacls "%EXE%"
if "!ST_CODE!"=="-1073741790" icacls "%INTERNAL%\python312.dll"
if "!ST_CODE!"=="3221225506" echo   Anlami: 0xC0000022 [STATUS_ACCESS_DENIED] - Dosya/klasor calistirma izni reddedildi.
if "!ST_CODE!"=="5" echo   Anlami: Erisim Engellendi [WinError 5] - Kurumsal politika veya antivirus engeli.
if "!ST_CODE!"=="-1073741515" echo   Anlami: 0xC0000135 [STATUS_DLL_NOT_FOUND] - Sistemde temel Windows/VC++ DLL eksik.
if "!ST_CODE!"=="-1073741502" echo   Anlami: 0xC0000142 [DLL_INIT_FAILED] - DLL baslatma engellendi.
if "!ST_CODE!"=="1260" echo   Anlami: Grup ilkesi [AppLocker/SRP] bu dizinden EXE acilmasini engelliyor.
if "!ST_CODE!"=="4551" echo   Anlami: Windows Smart App Control imzasiz uygulamayi engelledi.
if exist "%TEMP%\iphone_yansitici_crash.log" type "%TEMP%\iphone_yansitici_crash.log"
echo.
pause
exit /b !ST_CODE!
