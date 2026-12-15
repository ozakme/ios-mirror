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
echo Calisma dizini: %BASE%
echo.

echo [1/7] Klasor ve ZIP cikarma kontrolu...
if not exist "%INTERNAL%\python312.dll" (
    echo   [HATA] "%INTERNAL%\python312.dll" bulunamadi!
    echo   Sebep: ZIP dosyasini klasore cikarmadan dogrudan ZIP icinden tiklamis
    echo          veya eksik cikarmis olabilirsiniz.
    echo   Cozum: ZIP dosyasina sag tiklayip Tumunu Cikart yaptiktan sonra tekrar deneyin.
    echo.
    pause
    exit /b 1
)
echo   [OK] _internal\python312.dll mevcut.

echo [2/7] Ana EXE dosyasi kontrolu...
if not exist "%EXE%" (
    echo   [HATA] "%EXE%" bulunamadi!
    echo   Sebep: Antivirus veya kurumsal EDR ana EXE dosyasini karantinaya almis ya da silmis.
    echo   Cozum: Windows Guvenligi / kurumsal antivirus karantina gecmisini kontrol edin
    echo          veya BT ekibinden klasor/dosya icin istisna [allowlist] talep edin.
    echo.
    pause
    exit /b 1
)
echo   [OK] iPhoneYansitici.exe mevcut.

echo [3/7] Alt kutuphane [.dll / .pyd] eksik veya karantina kontrolu...
set "MISSING_COUNT=0"
if exist "%MANIFEST%" (
    for /f "usebackq delims=" %%R in ("%MANIFEST%") do (
        if not exist "%APPDIR%\%%R" (
            echo   [EKSIK / KARANTINA] %%R
            set /a MISSING_COUNT+=1
        )
    )
    if !MISSING_COUNT! gtr 0 (
        echo   [HATA] Toplam !MISSING_COUNT! alt dosya eksik [buyuk olasilikla antivirus karantinaya aldi].
        echo.
        pause
        exit /b 1
    ) else (
        echo   [OK] Tum .dll ve .pyd alt dosyalari eksiksiz yerinde.
    )
) else (
    echo   [BILGI] manifest.txt bulunamadi, bu adim atlandi.
)

echo [4/7] Internetten indirme damgasi [SmartScreen / Zone.Identifier] kontrolu...
findstr /r "." "%EXE%:Zone.Identifier" >nul 2>&1
if not errorlevel 1 (
    echo   [UYARI] EXE uzerinde internetten indirildi [Zone.Identifier] isareti var.
    echo          Kurumsal PC'de SmartScreen veya Smart App Control buna takilabilir.
    echo          Acilmazsa indirdiginiz .zip dosyasina sag tik -^> Ozellikler -^>
    echo          Engellemeyi Kaldir [Unblock] secip ZIP'i yeniden cikarin.
) else (
    echo   [OK] Zone.Identifier engeli gorunmuyor.
)

echo [5/7] Gecici klasor [TEMP] ve port kontrolu...
echo test > "%TEMP%\iphone_yansitici_write_test.tmp" 2>nul
if exist "%TEMP%\iphone_yansitici_write_test.tmp" (
    del /q "%TEMP%\iphone_yansitici_write_test.tmp" >nul 2>&1
    echo   [OK] TEMP klasoru yazilabilir: %TEMP%
) else (
    echo   [UYARI] TEMP klasorune yazilamadi: %TEMP%
)
netstat -an | findstr "127.0.0.1:27015" >nul 2>&1
if not errorlevel 1 (
    echo   [OK] Apple Mobile Device [iTunes usbmuxd] port 27015 dinliyor.
) else (
    echo   [BILGI] Port 27015 su an dinlemiyor [iTunes kurulu degilse sadece Wi-Fi eslestirme calisir].
)
netstat -an | findstr "127.0.0.1:18765" >nul 2>&1
if not errorlevel 1 (
    echo   [BILGI] Port 18765 zaten kullanimda [acik kalan eski bir ornek olabilir; otomatik baska port secilir].
)

echo [6/7] EXE ic bilesen on testi [--self-test] calistiriliyor...
"%EXE%" --self-test
set "ST_CODE=%ERRORLEVEL%"
if not "%ST_CODE%"=="0" (
    echo.
    echo ==============================================================
    echo   [HATA] EXE ON TESTTE DURDU! Windows Cikis Kodu: %ST_CODE%
    echo ==============================================================
    if "%ST_CODE%"=="-1073741790" (
        echo   Anlami: 0xC0000022 [STATUS_ACCESS_DENIED] - Windows bu dizinde EXE/DLL calistirma iznini reddetti.
        echo           1. Dosya NTFS calistirma [RX] izinleri kontrol ediliyor:
        icacls "%EXE%"
        icacls "%INTERNAL%\python312.dll"
        echo           2. Not: Su an calistirdiginiz klasor: %BASE%
        echo              Eger calisan eski versiyon farkli bir klasordeyse [orn. Masaustu],
        echo              Downloads klasorunde calistirma kisiti olup olmadigini karsilastirin.
    )
    if "%ST_CODE%"=="3221225506" (
        echo   Anlami: 0xC0000022 [STATUS_ACCESS_DENIED] - Windows EXE/DLL calistirma iznini reddetti.
        icacls "%EXE%"
    )
    if "%ST_CODE%"=="5" (
        echo   Anlami: Erisim Engellendi [WinError 5]. Kurumsal AppLocker / WDAC / Antivirus
        echo           imzasiz EXE calistirilmasini engelliyor.
    )
    if "%ST_CODE%"=="-1073741515" (
        echo   Anlami: 0xC0000135 [STATUS_DLL_NOT_FOUND] - Sistemde temel Windows/VC++ DLL eksik.
    )
    if "%ST_CODE%"=="3221225781" (
        echo   Anlami: 0xC0000135 [STATUS_DLL_NOT_FOUND] - Sistemde temel Windows/VC++ DLL eksik.
    )
    if "%ST_CODE%"=="-1073741502" (
        echo   Anlami: 0xC0000142 [DLL_INIT_FAILED] - Kurumsal EDR / Smart App Control bir DLL yuklemesini kesti.
    )
    if "%ST_CODE%"=="3221225794" (
        echo   Anlami: 0xC0000142 [DLL_INIT_FAILED] - Kurumsal EDR / Smart App Control bir DLL yuklemesini kesti.
    )
    if "%ST_CODE%"=="1260" (
        echo   Anlami: ERROR_ACCESS_DISABLED_BY_POLICY - Grup ilkesi [AppLocker/SRP] bu dizinden EXE acilmasini engelliyor.
    )
    if "%ST_CODE%"=="4551" (
        echo   Anlami: Windows Smart App Control [Akilli Uygulama Denetimi] imzasiz uygulamayi engelledi.
    )
    if exist "%TEMP%\iphone_yansitici_crash.log" (
        echo.
        echo --- Python Hata Raporu [%TEMP%\iphone_yansitici_crash.log] ---
        type "%TEMP%\iphone_yansitici_crash.log"
    )
    echo.
    pause
    exit /b %ST_CODE%
)

echo.
echo [7/7] On test basarili! Sunucu ve tarayici baslatiliyor...
echo       [Tarayici otomatik acilmazsa asagida yazan http://127.0.0.1:... adresini Edge'e yapistirin]
echo       [Kapatmak icin tarayici sekmesini veya bu pencereyi kapatabilirsiniz]
echo.
cd /d "%APPDIR%"
"%EXE%" %*
set "RUN_CODE=%ERRORLEVEL%"
echo.
echo [BILGI] Uygulama kapandi [Cikis kodu: %RUN_CODE%].
if not "%RUN_CODE%"=="0" (
    if exist "%TEMP%\iphone_yansitici_crash.log" (
        echo --- Son Hata Raporu ---
        type "%TEMP%\iphone_yansitici_crash.log"
    )
    if exist "%LOCALAPPDATA%\iPhoneUsbmuxMirror\app.log" (
        echo --- Uygulama Gunlugu [%LOCALAPPDATA%\iPhoneUsbmuxMirror\app.log] ---
        type "%LOCALAPPDATA%\iPhoneUsbmuxMirror\app.log"
    )
)
pause
exit /b %RUN_CODE%
