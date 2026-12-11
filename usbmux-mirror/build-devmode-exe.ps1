$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$appDir = $PSScriptRoot
$rootDir = Split-Path -Parent $appDir
$pythonExe = Join-Path $appDir ".venv\Scripts\python.exe"
$scriptPy = Join-Path $appDir "dev_mode_tool.py"

if (-not (Test-Path $pythonExe)) {
    Write-Error "Python sanal ortamı bulunamadı: $pythonExe"
    exit 1
}

Write-Host "=== GelistiriciModuAc.exe Derleme (Bağımsız Türkçe Araç) ===" -ForegroundColor Cyan

$null = & $pythonExe -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller 6.21.0 kuruluyor..." -ForegroundColor Yellow
    & $pythonExe -m pip install pyinstaller==6.21.0
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$workDir = Join-Path $env:TEMP "GelistiriciModuAc-build"
$tempDistDir = Join-Path $env:TEMP "GelistiriciModuAc-dist"

$pyInstallerArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--noconsole",
    "--onefile",
    "--name", "GelistiriciModuAc"
)

$excludes = @(
    "pytun_pmd3", "pmd_pytcp", "qh3", "wsproto", "ipsw_parser", "pyimg4",
    "developer_disk_image", "av", "PIL", "IPython", "xonsh", "jedi",
    "fastapi", "uvicorn", "starlette", "matplotlib", "scipy", "numpy",
    "asgiwebdav", "pycrashreport", "pyiosbackup", "pykdebugparser", "gpxpy"
)
foreach ($mod in $excludes) {
    $pyInstallerArgs += @("--exclude-module", $mod)
}

$pyInstallerArgs += @(
    "--collect-submodules", "pymobiledevice3.usbmux",
    "--collect-submodules", "pymobiledevice3.lockdown",
    "--collect-binaries", "sslpsk_pmd3",
    "--recursive-copy-metadata", "pymobiledevice3",
    "--recursive-copy-metadata", "requests",
    "--copy-metadata", "tqdm",
    "--copy-metadata", "pygments",
    "--copy-metadata", "prompt_toolkit",
    "--distpath", $tempDistDir,
    "--workpath", $workDir,
    "--specpath", $appDir,
    $scriptPy
)

Push-Location $appDir
try {
    & $pythonExe @pyInstallerArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}

$builtExe = Join-Path $tempDistDir "GelistiriciModuAc.exe"
$shareDir = Join-Path $rootDir "Paylasim"
New-Item -ItemType Directory -Force -Path $shareDir | Out-Null
$finalExe = Join-Path $shareDir "GelistiriciModuAc.exe"
Copy-Item -Path $builtExe -Destination $finalExe -Force

$exeItem = Get-Item $finalExe
Write-Host ("`n[OK] GelistiriciModuAc.exe hazır: {0} ({1:N2} MB)" -f $exeItem.FullName, ($exeItem.Length / 1MB)) -ForegroundColor Green