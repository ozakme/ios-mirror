$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$appDir = Split-Path -Parent $PSScriptRoot
$rootDir = Split-Path -Parent $appDir
$pythonExe = Join-Path $appDir ".venv\Scripts\python.exe"
$pythonwExe = Join-Path $appDir ".venv\Scripts\pythonw.exe"
$serverPy = Join-Path $appDir "server.py"
$portableExe = Join-Path $rootDir "Paylasim\iPhoneUsbmuxMirror.exe"

$sacEnforced = $false
try {
    $ci = Get-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy" -Name "VerifiedAndReputablePolicyState" -ErrorAction SilentlyContinue
    if ($ci -and $ci.VerifiedAndReputablePolicyState -eq 1) {
        $sacEnforced = $true
    }
} catch {
    $sacEnforced = $false
}

$venvWorks = $false
if ((Test-Path $pythonExe) -and (Test-Path $serverPy)) {
    try {
        & $pythonExe -c "import sys" *> $null
        if ($LASTEXITCODE -eq 0) {
            $venvWorks = $true
        }
    } catch {
        $venvWorks = $false
    }
}

$exeExists = Test-Path $portableExe

$launchMode = $null
if ((-not $sacEnforced) -and $exeExists) {
    $launchMode = "exe"
} elseif ($venvWorks) {
    $launchMode = "venv"
} elseif ($exeExists) {
    $launchMode = "exe"
}

if (-not $launchMode) {
    Write-Host "[HATA] Çalıştırılabilir uygulama bulunamadı." -ForegroundColor Red
    Write-Host "Lütfen 'iPhoneUsbmuxMirror.exe' dosyasının aynı klasörde olduğundan emin olun." -ForegroundColor Yellow
    exit 1
}

$cliMode = $false
foreach ($arg in $args) {
    if ($arg -in @("--help", "-h", "--no-browser", "--keep-alive", "--tray")) {
        $cliMode = $true
        break
    }
}

$trayMode = $args -contains "--tray"

if ($cliMode) {
    if ($trayMode) {
        # Tray modu: blokelayan konsol açmamak için ayrı süreç olarak başlat.
        # exe zaten --noconsole; venv'de pythonw (konsolsuz) tercih edilir.
        # Tüm argümanları (ör. --port) koru.
        $passArgs = @($args)
        if ($launchMode -eq "exe") {
            Start-Process -FilePath $portableExe -ArgumentList $passArgs -WorkingDirectory (Split-Path -Parent $portableExe)
        } elseif (Test-Path $pythonwExe) {
            Start-Process -FilePath $pythonwExe -ArgumentList (@("`"$serverPy`"") + $passArgs) -WorkingDirectory $appDir
        } else {
            Start-Process -FilePath $pythonExe -ArgumentList (@("`"$serverPy`"") + $passArgs) -WorkingDirectory $appDir -WindowStyle Hidden
        }
        exit 0
    }
    Push-Location $appDir
    try {
        if ($launchMode -eq "exe") {
            & $portableExe @args
        } else {
            & $pythonExe $serverPy @args
        }
    } finally {
        Pop-Location
    }
    exit $LASTEXITCODE
}

if ($launchMode -eq "exe") {
    try {
        Start-Process -FilePath $portableExe -WorkingDirectory (Split-Path -Parent $portableExe)
        exit 0
    } catch {
        Write-Host "[UYARI] iPhoneUsbmuxMirror.exe Windows/kurumsal güvenlik ilkesi tarafından engellendi: $($_.Exception.Message)" -ForegroundColor Yellow
        if (-not $venvWorks) {
            $logHint = Join-Path $env:LOCALAPPDATA "iPhoneUsbmuxMirror\app.log"
            Write-Host "Bu bilgisayarda imzasız .exe dosyası Windows Akıllı Uygulama Denetimi veya şirket ilkesi tarafından engellendi." -ForegroundColor Red
            Write-Host "Yerel Python (.venv) ortamı bulunamadığı için başlatılamadı. Günlük: $logHint" -ForegroundColor Yellow
            exit 1
        }
        Write-Host "Yerel Python (.venv) ortamına geçiliyor..." -ForegroundColor Cyan
    }
}

if (Test-Path $pythonwExe) {
    Start-Process -FilePath $pythonwExe -ArgumentList @("`"$serverPy`"") -WorkingDirectory $appDir
} else {
    Start-Process -FilePath $pythonExe -ArgumentList @("`"$serverPy`"") -WorkingDirectory $appDir -WindowStyle Hidden
}