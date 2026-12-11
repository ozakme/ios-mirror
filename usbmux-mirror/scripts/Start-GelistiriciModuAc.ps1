$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$appDir = Split-Path -Parent $PSScriptRoot
$rootDir = Split-Path -Parent $appDir
$pythonExe = Join-Path $appDir ".venv\Scripts\python.exe"
$pythonwExe = Join-Path $appDir ".venv\Scripts\pythonw.exe"
$scriptPy = Join-Path $appDir "dev_mode_tool.py"
$portableExe = Join-Path $rootDir "Paylasim\GelistiriciModuAc.exe"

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
if ((Test-Path $pythonExe) -and (Test-Path $scriptPy)) {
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

if ($args -contains "--help" -or $args -contains "-h") {
    Write-Host "iPhone Geliştirici Modu Açıcı Başlatıcı" -ForegroundColor Cyan
    Write-Host "Kullanım: Start-GelistiriciModuAc.bat [--check] [--smoke-gui]"
    exit 0
}

$cliMode = $false
foreach ($arg in $args) {
    if ($arg -in @("--check", "--smoke-gui")) {
        $cliMode = $true
        break
    }
}

$launchMode = $null
if ((-not $sacEnforced) -and $exeExists) {
    $launchMode = "exe"
} elseif ($venvWorks) {
    $launchMode = "venv"
} elseif ($exeExists) {
    $launchMode = "exe"
}

if (-not $launchMode) {
    Write-Host "[HATA] Çalıştırılabilir Geliştirici Modu Aracı bulunamadı." -ForegroundColor Red
    Write-Host "Lütfen 'GelistiriciModuAc.exe' dosyasının aynı klasörde olduğundan emin olun." -ForegroundColor Yellow
    exit 1
}

if ($cliMode) {
    Push-Location $appDir
    try {
        if ($launchMode -eq "exe") {
            & $portableExe @args
        } else {
            & $pythonExe $scriptPy @args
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
        Write-Host "[UYARI] GelistiriciModuAc.exe Windows/kurumsal güvenlik ilkesi tarafından engellendi: $($_.Exception.Message)" -ForegroundColor Yellow
        if (-not $venvWorks) {
            Write-Host "Bu bilgisayarda imzasız .exe engelleniyor ve Python ortamı bulunamadı." -ForegroundColor Red
            exit 1
        }
        Write-Host "Yerel Python (.venv) ortamına geçiliyor..." -ForegroundColor Cyan
    }
}

if (Test-Path $pythonwExe) {
    Start-Process -FilePath $pythonwExe -ArgumentList @("`"$scriptPy`"") -WorkingDirectory $appDir
} else {
    Start-Process -FilePath $pythonExe -ArgumentList @("`"$scriptPy`"") -WorkingDirectory $appDir -WindowStyle Hidden
}
