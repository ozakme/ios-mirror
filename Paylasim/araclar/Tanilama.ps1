param(
    [switch]$SkipExeProbe
)

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$baseDir = Split-Path -Parent $PSScriptRoot
$stamp = Get-Date -Format "yyyy-MM-dd_HH-mm-ss"
$reportName = "tani-raporu-$stamp.txt"
$reportPath = Join-Path $baseDir $reportName
$mirrorExe = Join-Path $baseDir "iPhoneYansitici\iPhoneYansitici.exe"
$internalDir = Join-Path $baseDir "iPhoneYansitici\_internal"
$localLogDir = Join-Path $env:LOCALAPPDATA "iPhoneUsbmuxMirror"
$appLog = Join-Path $localLogDir "app.log"
$devLog = Join-Path $localLogDir "devmode.log"

$lines = New-Object System.Collections.Generic.List[string]
function Add-Line([string]$text = "") {
    $lines.Add($text)
}

Add-Line "=== iPhone USB Yansitici - Bagimsiz Sistem ve Baglanti Tani Raporu ==="
Add-Line ("Tarih: " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))
Add-Line ("Klasor: " + $baseDir)
Add-Line ("Bilgisayar / Kullanici: " + $env:COMPUTERNAME + " / " + $env:USERNAME)
Add-Line ("PowerShell Surumu: " + $PSVersionTable.PSVersion.ToString())
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    Add-Line ("Isletim Sistemi: " + $os.Caption + " (" + $os.Version + ", " + $os.OSArchitecture + ")")
} catch {
    Add-Line ("Isletim Sistemi: " + [System.Environment]::OSVersion.VersionString)
}

# TEMP yazma testi
$tempOk = $false
try {
    $probeFile = Join-Path $env:TEMP ("mirror_temp_test_" + [guid]::NewGuid().ToString("N") + ".tmp")
    [System.IO.File]::WriteAllText($probeFile, "ok")
    Remove-Item -Path $probeFile -Force -ErrorAction SilentlyContinue
    $tempOk = $true
} catch {
    $tempOk = $false
}
Add-Line ("TEMP Klasoru ($env:TEMP): " + $(if ($tempOk) { "Yazilabilir" } else { "YAZILAMIYOR (Tek dosya EXE acilamaz!)" }))

# Akilli Uygulama Denetimi
$sacVal = $null
try {
    $ci = Get-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy" -Name "VerifiedAndReputablePolicyState" -ErrorAction SilentlyContinue
    if ($null -ne $ci) { $sacVal = [int]$ci.VerifiedAndReputablePolicyState }
} catch {}
$sacText = switch ($sacVal) {
    1 { "ACIK (1) - Imzasiz .exe dosyalarini engeller (Hata 4551)" }
    2 { "Degerlendirme (2)" }
    0 { "Kapali (0)" }
    Default { "Okunamadi ($sacVal)" }
}
Add-Line ("Akilli Uygulama Denetimi (SAC): " + $sacText)

# Mark of the Web (salt okunur kontrol)
Add-Line ""
Add-Line "--- EXE Dosya ve Paket Kontrolu (Zone.Identifier) ---"
if (Test-Path $mirrorExe) {
    $item = Get-Item $mirrorExe
    $mb = [math]::Round($item.Length / 1MB, 2)
    $hasMotw = $false
    try {
        $zi = Get-Content -Path $mirrorExe -Stream "Zone.Identifier" -ErrorAction SilentlyContinue
        if ($zi) { $hasMotw = $true }
    } catch {}
    $internalOk = Test-Path $internalDir
    Add-Line ("- iPhoneYansitici.exe : Mevcut ($mb MB) | Zone.Identifier: " + $(if ($hasMotw) { "VAR (Ozellikler -> Engellemeyi Kaldir gerekebilir)" } else { "Yok" }) + " | _internal paket: " + $(if ($internalOk) { "Mevcut" } else { "KAYIP!" }))
} else {
    Add-Line "- iPhoneYansitici\iPhoneYansitici.exe : BULUNAMADI"
}

# Tarayicilar
Add-Line ""
Add-Line "--- Tarayici Kontrolu ---"
$browserCandidates = @(
    (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
    (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe"),
    (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe"),
    (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
)
$foundBrowser = $false
foreach ($bc in $browserCandidates) {
    if ($bc -and (Test-Path $bc)) {
        Add-Line ("- Bulundu: " + $bc)
        $foundBrowser = $true
    }
}
if (-not $foundBrowser) {
    Add-Line "- Edge veya Chrome standart yollarda bulunamadi."
}

# iTunes / Apple servisleri, surucu ve 27015 portu
Add-Line ""
Add-Line "--- iTunes / Apple USB Surucusu ve Port 27015 ---"
$portOpen = $false
try {
    $client = New-Object System.Net.Sockets.TcpClient
    $iar = $client.BeginConnect("127.0.0.1", 27015, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne(600, $false)) {
        $client.EndConnect($iar)
        $portOpen = $true
    }
    $client.Close()
} catch {
    $portOpen = $false
}
Add-Line ("127.0.0.1:27015 (usbmuxd): " + $(if ($portOpen) { "ACIK" } else { "KAPALI" }))

$drvDetails = New-Object System.Collections.Generic.List[string]
if (Test-Path (Join-Path $env:WINDIR "System32\drivers\usbaapl64.sys")) {
    $drvDetails.Add("usbaapl64.sys")
}
try {
    foreach ($drv in @(Get-CimInstance Win32_SystemDriver -Filter "Name='USBAAPL64' OR Name='AppleLowerFilter' OR Name='AppleKmdfFilter'" -ErrorAction SilentlyContinue)) {
        if ($drv.Name -and (-not $drvDetails.Contains([string]$drv.Name))) {
            $drvDetails.Add([string]$drv.Name)
        }
    }
} catch {}
try {
    $repoRoot = Join-Path $env:WINDIR "System32\DriverStore\FileRepository"
    foreach ($dir in @(Get-ChildItem $repoRoot -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match "^(appleusb\.inf_|usbaapl)" })) {
        $tag = if ($dir.Name -match "^appleusb") { "AppleUSB.inf" } else { "usbaapl64.inf" }
        if (-not $drvDetails.Contains($tag)) {
            $drvDetails.Add($tag)
        }
    }
} catch {}
$drvExists = ($drvDetails.Count -gt 0)
$drvSummary = if ($drvExists) { "Kurulu (" + ($drvDetails -join " / ") + ")" } else { "BULUNAMADI (iPhone yalnizca Tasinabilir Aygit olarak gorunur!)" }
Add-Line ("Apple USB Surucusu (AppleUSB.inf / usbaapl64.sys): " + $drvSummary)

$svcs = @(Get-Service -Name "*Apple*","*iTunes*" -ErrorAction SilentlyContinue)
if ($svcs.Count -gt 0) {
    foreach ($s in $svcs) {
        Add-Line ("- Hizmet: $($s.Name) ($($s.DisplayName)) -> $($s.Status) / $($s.StartType)")
    }
} else {
    Add-Line "- Hicbir Apple/iTunes Windows hizmeti bulunamadi."
}

$procs = @(Get-Process -Name "AppleMobileDevice*","iTunes*","AppleDevices*" -ErrorAction SilentlyContinue)
if ($procs.Count -gt 0) {
    foreach ($p in $procs) {
        Add-Line ("- Surec: $($p.ProcessName) (PID: $($p.Id))")
    }
} else {
    Add-Line "- Calisan Apple/iTunes sureci yok."
}

# USB / Tasinabilir Aygitlar
Add-Line ""
Add-Line "--- Windows Apple USB / Tasinabilir Aygitlari (VID_05AC) ---"
$mobileDevs = @()
try {
    $pnpAll = @(Get-CimInstance Win32_PnPEntity -Filter "PNPDeviceID LIKE '%VID_05AC%'" -ErrorAction SilentlyContinue)
    foreach ($d in $pnpAll) {
        $id = [string]$d.PNPDeviceID
        $cls = [string]$d.PNPClass
        $nm = [string]$d.Name
        if (($id -match "PID_12") -or ($cls -eq "WPD") -or ($nm -match "iPhone|iPad|Apple Mobile Device")) {
            $mobileDevs += $d
            Add-Line ("- Ad=$nm | Sinif=$cls | Surucu=$($d.Service) | Durum=$($d.Status) (HataKodu=$($d.ConfigManagerErrorCode)) | ID=$id")
        }
    }
} catch {}
if ($mobileDevs.Count -eq 0) {
    Add-Line "(Windows uzerinde bagli Apple mobil/WPD aygiti gorunmuyor)"
}

# EXE Baslatma Denemesi
Add-Line ""
Add-Line "--- iPhoneYansitici.exe Baslatma Denemesi ---"
$probeSummary = "Atlandi"
if ($SkipExeProbe) {
    $probeSummary = "Atlandi (-SkipExeProbe)"
    Add-Line $probeSummary
} elseif (-not (Test-Path $mirrorExe)) {
    $probeSummary = "iPhoneYansitici\iPhoneYansitici.exe dosyasi bulunamadi."
    Add-Line $probeSummary
} else {
    try {
        $p = Start-Process -FilePath $mirrorExe -ArgumentList @("--no-browser", "--port", "18799") -WorkingDirectory (Split-Path $mirrorExe) -PassThru -ErrorAction Stop
        Start-Sleep -Milliseconds 4000
        if ($p.HasExited) {
            $code = $p.ExitCode
            $probeSummary = "Surec 4 sn icinde kapandi (Cikis Kodu: $code)."
            Add-Line $probeSummary
        } else {
            $probeSummary = "BASARILI: Arka plan sunucusu acildi (PID: $($p.Id)) - pencere sorunsuz calisabilir durumda."
            Add-Line $probeSummary
            try { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } catch {}
        }
    } catch {
        $win32 = $_.Exception.NativeErrorCode
        $probeSummary = "ENGELLENDI / BASARISIZ: $($_.Exception.Message) (Win32 Hata Kodu: $win32)"
        Add-Line $probeSummary
    }
}

# Mevcut app.log / devmode.log kuyrugu
Add-Line ""
Add-Line "--- app.log Son 150 Satir ($appLog) ---"
if (Test-Path $appLog) {
    foreach ($l in (Get-Content -Path $appLog -Tail 150 -Encoding UTF8 -ErrorAction SilentlyContinue)) {
        Add-Line $l
    }
} else {
    Add-Line "(app.log henuz olusmamis - EXE hic Python asamasina gecememis olabilir)"
}

if (Test-Path $devLog) {
    Add-Line ""
    Add-Line "--- devmode.log Son 80 Satir ($devLog) ---"
    foreach ($l in (Get-Content -Path $devLog -Tail 80 -Encoding UTF8 -ErrorAction SilentlyContinue)) {
        Add-Line $l
    }
}

$content = [string]::Join("`r`n", $lines) + "`r`n"
try {
    [System.IO.File]::WriteAllText($reportPath, $content, [System.Text.UTF8Encoding]::new($true))
} catch {
    $reportPath = Join-Path $env:TEMP $reportName
    [System.IO.File]::WriteAllText($reportPath, $content, [System.Text.UTF8Encoding]::new($true))
}

Write-Host ""
Write-Host "=== iPhone USB Yansitici - Tanilama Ozeti ===" -ForegroundColor Cyan
Write-Host ("Akilli Uygulama Denetimi (SAC): " + $sacText)
Write-Host ("Port 27015 (usbmuxd): " + $(if ($portOpen) { "ACIK" } else { "KAPALI" }))
Write-Host ("Apple USB Surucusu: " + $drvSummary)
Write-Host ("Windows Apple USB/WPD Aygiti: " + $mobileDevs.Count + " adet")
Write-Host ("EXE Denemesi: " + $probeSummary)
Write-Host ""
Write-Host ("Ayrintili rapor kaydedildi: " + $reportPath) -ForegroundColor Green
Write-Host "Sorun devam ederse bu raporu paylasabilirsiniz." -ForegroundColor Yellow
