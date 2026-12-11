$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$appDir = $PSScriptRoot
$rootDir = Split-Path -Parent $appDir
$pythonExe = Join-Path $appDir ".venv\Scripts\python.exe"
$ddiDir = Join-Path $appDir "ddi\Xcode_iOS_DDI_Personalized"
$webDir = Join-Path $appDir "web"
$serverPy = Join-Path $appDir "server.py"

if (-not (Test-Path $pythonExe)) {
    Write-Error "Python sanal ortamı bulunamadı: $pythonExe"
    exit 1
}

Write-Host "=== iPhoneUsbmuxMirror.exe Derleme (Tek Dosya Masaüstü Uygulaması) ===" -ForegroundColor Cyan

$null = & $pythonExe -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller 6.21.0 kuruluyor..." -ForegroundColor Yellow
    & $pythonExe -m pip install pyinstaller==6.21.0
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$pyInstallerArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--noconsole",
    "--onefile",
    "--name", "iPhoneUsbmuxMirror",
    "--add-data", "$webDir;web"
)

if (Test-Path $ddiDir) {
    $pyInstallerArgs += @("--add-data", "$ddiDir;ddi\Xcode_iOS_DDI_Personalized")
} else {
    Write-Host "[BİLGİ] Yerel DDI klasörü bulunamadı ($ddiDir); çalışma zamanında otomatik indirilecektir." -ForegroundColor Yellow
}

$workDir = Join-Path $env:TEMP "iPhoneUsbmuxMirror-onefile-build"
$tempDistDir = Join-Path $env:TEMP "iPhoneUsbmuxMirror-onefile-dist"

$excludes = @(
    "IPython", "jedi", "av", "PIL", "fastapi", "uvicorn", "starlette",
    "tkinter", "matplotlib", "scipy", "numpy", "asgiwebdav",
    "pycrashreport", "pyiosbackup", "pykdebugparser", "gpxpy"
)
foreach ($mod in $excludes) {
    $pyInstallerArgs += @("--exclude-module", $mod)
}

$pyInstallerArgs += @(
    "--collect-submodules", "pymobiledevice3",
    "--collect-data", "pymobiledevice3",
    "--collect-all", "pytun_pmd3",
    "--collect-all", "pmd_pytcp",
    "--collect-all", "developer_disk_image",
    "--collect-binaries", "sslpsk_pmd3",
    "--collect-binaries", "qh3",
    "--collect-submodules", "wsproto",
    "--recursive-copy-metadata", "pymobiledevice3",
    "--recursive-copy-metadata", "requests",
    "--recursive-copy-metadata", "httpx",
    "--recursive-copy-metadata", "wsproto",
    "--copy-metadata", "pyimg4",
    "--distpath", $tempDistDir,
    "--workpath", $workDir,
    "--specpath", $appDir,
    $serverPy
)

Push-Location $appDir
try {
    & $pythonExe @pyInstallerArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}

$builtExe = Join-Path $tempDistDir "iPhoneUsbmuxMirror.exe"
$shareDir = Join-Path $rootDir "Paylasim"
New-Item -ItemType Directory -Force -Path $shareDir | Out-Null
$finalExe = Join-Path $shareDir "iPhoneUsbmuxMirror.exe"
Copy-Item -Path $builtExe -Destination $finalExe -Force

$exeItem = Get-Item $finalExe
Write-Host ("`n[OK] Tek dosyalık masaüstü uygulaması hazır: {0} ({1:N2} MB)" -f $exeItem.FullName, ($exeItem.Length / 1MB)) -ForegroundColor Green