$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$appDir = $PSScriptRoot
$rootDir = Split-Path -Parent $appDir
$pythonExe = Join-Path $appDir ".venv\Scripts\python.exe"
$ddiDir = Join-Path $appDir "ddi\Xcode_iOS_DDI_Personalized"
$webDir = Join-Path $appDir "web"
$entryPy = Join-Path $appDir "app_main.py"
$versionFile = Join-Path $appDir "version_info.txt"

if (-not (Test-Path $pythonExe)) {
    Write-Error "Python sanal ortami bulunamadi: $pythonExe"
    exit 1
}

Write-Host "=== iPhoneYansitici Tek Paket (--onedir, UPX kapali) Derleme ===" -ForegroundColor Cyan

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
    "--onedir",
    "--noupx",
    "--name", "iPhoneYansitici",
    "--version-file", $versionFile,
    "--paths", $appDir,
    "--add-data", "$webDir;web"
)

if (Test-Path $ddiDir) {
    $pyInstallerArgs += @("--add-data", "$ddiDir;ddi\Xcode_iOS_DDI_Personalized")
} else {
    Write-Host "[BILGI] Yerel DDI klasoru bulunamadi ($ddiDir); calisma zamaninda otomatik indirilecektir." -ForegroundColor Yellow
}

$workDir = Join-Path $env:TEMP "iPhoneYansitici-build"
$tempDistDir = Join-Path $env:TEMP "iPhoneYansitici-dist"

$excludes = @(
    "IPython", "jedi", "av", "fastapi", "uvicorn", "starlette",
    "matplotlib", "scipy", "numpy", "asgiwebdav",
    "pycrashreport", "pyiosbackup", "pykdebugparser", "gpxpy"
)
foreach ($mod in $excludes) {
    $pyInstallerArgs += @("--exclude-module", $mod)
}

$pyInstallerArgs += @(
    "--hidden-import", "dev_mode_tool",
    "--hidden-import", "server",
    "--hidden-import", "tkinter",
    "--hidden-import", "tkinter.ttk",
    "--hidden-import", "pystray._win32",
    "--hidden-import", "PIL.Image",
    "--hidden-import", "PIL.ImageDraw",
    "--collect-submodules", "pymobiledevice3",
    "--collect-submodules", "ifaddr",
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
    "--copy-metadata", "tqdm",
    "--copy-metadata", "pygments",
    "--copy-metadata", "prompt_toolkit",
    "--distpath", $tempDistDir,
    "--workpath", $workDir,
    "--specpath", $appDir,
    $entryPy
)

Push-Location $appDir
try {
    & $pythonExe @pyInstallerArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}

$builtDir = Join-Path $tempDistDir "iPhoneYansitici"
if (-not (Test-Path $builtDir)) {
    Write-Error "Derlenen klasor bulunamadi: $builtDir"
    exit 1
}

$shareDir = Join-Path $rootDir "Paylasim"
New-Item -ItemType Directory -Force -Path $shareDir | Out-Null
$finalDir = Join-Path $shareDir "iPhoneYansitici"
if (Test-Path $finalDir) {
    Remove-Item -Path $finalDir -Recurse -Force
}
Copy-Item -Path $builtDir -Destination $finalDir -Recurse -Force

# Post-build prune: kullanilmayan PIL codec/font .pyd, Tcl/Tk locale/tzdata, __pycache__ ve exclude edilmis .dist-info temizligi
$internalDir = Join-Path $finalDir "_internal"
if (Test-Path $internalDir) {
    $pilDir = Join-Path $internalDir "PIL"
    if (Test-Path $pilDir) {
        Get-ChildItem -Path $pilDir -Filter "*.pyd" -File -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -match "^(_avif|_imagingft|_webp|_imagingcms|_imagingtk)"
        } | Remove-Item -Force -ErrorAction SilentlyContinue
    }

    $pruneDirs = @(
        (Join-Path $internalDir "_tcl_data\tzdata"),
        (Join-Path $internalDir "_tcl_data\msgs"),
        (Join-Path $internalDir "_tk_data\msgs")
    )
    foreach ($d in $pruneDirs) {
        if (Test-Path $d) { Remove-Item -Path $d -Recurse -Force -ErrorAction SilentlyContinue }
    }

    Get-ChildItem -Path $internalDir -Directory -Recurse -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    $excludeDistPattern = "^(jedi|ipython|ipython_pygments_lexers|av|fastapi|uvicorn|starlette|matplotlib|scipy|numpy|asgiwebdav|pycrashreport|pyiosbackup|pykdebugparser|gpxpy|xonsh|asgiref|asgimiddlewarestaticfile|parso|traitlets|matplotlib_inline|stack_data|executing|pure_eval|asttokens)-"
    Get-ChildItem -Path $internalDir -Directory -Filter "*.dist-info" -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -match $excludeDistPattern
    } | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
}

$mirrorBat = @"
@echo off
cd /d "%~dp0iPhoneYansitici"
if not exist "iPhoneYansitici.exe" (
  echo [HATA] iPhoneYansitici klasoru bulunamadi. ZIP'in tamamini cikarin.
  pause
  exit /b 1
)
start "" "iPhoneYansitici.exe" %*
"@
Set-Content -Path (Join-Path $shareDir "iPhone-Yansitici.bat") -Value $mirrorBat -Encoding ASCII

$devBat = @"
@echo off
cd /d "%~dp0iPhoneYansitici"
if not exist "iPhoneYansitici.exe" (
  echo [HATA] iPhoneYansitici klasoru bulunamadi. ZIP'in tamamini cikarin.
  pause
  exit /b 1
)
start "" "iPhoneYansitici.exe" --devmode %*
"@
Set-Content -Path (Join-Path $shareDir "Gelistirici-Modu.bat") -Value $devBat -Encoding ASCII

$totalBytes = (Get-ChildItem -Path $finalDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
$exeItem = Get-Item (Join-Path $finalDir "iPhoneYansitici.exe")
Write-Host ("[OK] Tek klasor uygulamasi hazir: {0} (EXE: {1:N2} MB, Toplam: {2:N2} MB)" -f $finalDir, ($exeItem.Length / 1MB), ($totalBytes / 1MB)) -ForegroundColor Green
