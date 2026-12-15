$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$appDir = $PSScriptRoot
$rootDir = Split-Path -Parent $appDir
$pythonExe = Join-Path $appDir ".venv\Scripts\python.exe"
$ddiDir = Join-Path $appDir "ddi\Xcode_iOS_DDI_Personalized"
$webDir = Join-Path $appDir "web"
$entryPy = Join-Path $appDir "app_main.py"
$versionFile = Join-Path $appDir "version_info.txt"
$iconFile = Join-Path $appDir "app.ico"

if (-not (Test-Path $pythonExe)) {
    Write-Error "Python sanal ortami bulunamadi: $pythonExe"
    exit 1
}

Write-Host "=== iPhoneYansitici Tek Paket (--onedir, UPX kapali) Derleme ===" -ForegroundColor Cyan

# Dis ortamdan (orn. IDE / sandbox) PYTHONPATH veya sitecustomize sizmasini kesin olarak engelle:
$env:PYTHONPATH = ""
$env:PYTHONHOME = ""
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Remove-Item Env:PYTHONHOME -ErrorAction SilentlyContinue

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
    "--console",
    "--onedir",
    "--noupx",
    "--name", "iPhoneYansitici",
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
    "pycrashreport", "pyiosbackup", "pykdebugparser", "gpxpy",
    "tkinter", "_tkinter", "dev_mode_tool",
    "webview", "pywebview", "clr", "clr_loader", "pythonnet",
    "pytun_pmd3", "usb", "PIL", "pystray",
    "sitecustomize", "usercustomize"
)
foreach ($mod in $excludes) {
    $pyInstallerArgs += @("--exclude-module", $mod)
}

$pyInstallerArgs += @(
    "--hidden-import", "server",
    "--collect-submodules", "pymobiledevice3",
    "--collect-submodules", "ifaddr",
    "--collect-data", "pymobiledevice3",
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

# Post-build prune (%TEMP% icinde, OneDrive kilidinden etkilenmeden):
$internalDir = Join-Path $builtDir "_internal"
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

    $excludeDistPattern = "^(jedi|ipython|ipython_pygments_lexers|av|fastapi|uvicorn|starlette|matplotlib|scipy|numpy|asgiwebdav|pycrashreport|pyiosbackup|pykdebugparser|gpxpy|pywebview|clr_loader|pythonnet|pytun_pmd3|pyusb|xonsh|asgiref|asgimiddlewarestaticfile|parso|traitlets|matplotlib_inline|stack_data|executing|pure_eval|asttokens)-"
    Get-ChildItem -Path $internalDir -Directory -Filter "*.dist-info" -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -match $excludeDistPattern
    } | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    $libusbFile = Join-Path $internalDir "libusb0.dll"
    if (Test-Path $libusbFile) { Remove-Item -Path $libusbFile -Force -ErrorAction SilentlyContinue }

    # Eksik/karantinaya alinan DLL veya PYD tespiti icin BOM'suz UTF-8 manifest.txt uret:
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $manifestLines = Get-ChildItem -Path $internalDir -Recurse -File -Include "*.dll","*.pyd" | ForEach-Object {
        $_.FullName.Substring($builtDir.Length + 1)
    } | Sort-Object
    [System.IO.File]::WriteAllLines((Join-Path $internalDir "manifest.txt"), [string[]]$manifestLines, $utf8NoBom)
}

New-Item -ItemType Directory -Force -Path $finalDir | Out-Null
$null = robocopy $builtDir $finalDir /MIR /R:3 /W:1 /NFL /NDL /NJH /NJS
if ($LASTEXITCODE -ge 8) {
    Write-Error "Paylasim\iPhoneYansitici guncellenemedi (uygulama aciksa kapatip tekrar deneyin). Robocopy kod: $LASTEXITCODE"
    exit 1
}

# Eski .bat / araclar kalabaligini temizle
foreach ($oldItem in @("iPhone-Yansitici.bat", "Gelistirici-Modu.bat", "Tanilama.bat", "araclar")) {
    $oldPath = Join-Path $shareDir $oldItem
    if (Test-Path $oldPath) {
        Remove-Item -Path $oldPath -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$diagBat = Get-Content -Raw (Join-Path $shareDir "Baslat-Tanilama.bat") -ErrorAction SilentlyContinue
if (-not $diagBat) {
    Write-Error "Baslat-Tanilama.bat bulunamadi!"
    exit 1
}
[System.IO.File]::WriteAllText((Join-Path $shareDir "Baslat-Tanilama.bat"), $diagBat, (New-Object System.Text.UTF8Encoding($false)))

$totalBytes = (Get-ChildItem -Path $finalDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
$exeItem = Get-Item (Join-Path $finalDir "iPhoneYansitici.exe")
Write-Host ("[OK] Tek klasor uygulamasi hazir: {0} (EXE: {1:N2} MB, Toplam: {2:N2} MB)" -f $finalDir, ($exeItem.Length / 1MB), ($totalBytes / 1MB)) -ForegroundColor Green
