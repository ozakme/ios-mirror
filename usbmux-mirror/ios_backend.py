"""iTunes usbmuxd (127.0.0.1:27015) tabanlı, libusb0/UsbDk ve Admin gerektirmeyen iOS yansıtma backend'i."""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass, asdict
from datetime import datetime
import io
import json
import logging
import os
from pathlib import Path
import platform
import plistlib
import posixpath
import socket
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Awaitable, Callable, Optional
import zipfile

import requests
import urllib3

import pymobiledevice3.remote.tunnel_service as _tunnel_service
_tunnel_service.USE_USERSPACE_TUNNEL = True
import pymobiledevice3.restore.tss as _tss_mod

from pymobiledevice3.dtx_service_provider import DtxServiceProvider
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    ConnectionFailedToUsbmuxdError,
    ConnectionTerminatedError,
    CoreDeviceError,
    DeveloperModeIsNotEnabledError,
    DeviceNotFoundError,
    GetProhibitedError,
    InvalidServiceError,
    MuxException,
    NotPairedError,
    PasswordRequiredError,
    TSSError,
    UserspaceTunnelUnavailableError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote import userspace_tunnel
from pymobiledevice3.remote.core_device.display_service import DisplayService
from pymobiledevice3.remote.core_device.hid_service import (
    DIGITIZER_SURFACE_MAIN_TOUCHSCREEN,
    TOUCHSCREEN_STATE_CONTACT,
    TOUCHSCREEN_STATE_RELEASE,
    UniversalHIDServiceService,
    build_touchscreen_report,
)
from pymobiledevice3.remote.core_device.pasteboard_service import (
    POLICY_MATCH_SOURCE,
    PasteboardService,
    snapshot_text,
)
from pymobiledevice3.remote.xpc_message import XpcUInt64Type
from pymobiledevice3.services.afc import AfcService
from pymobiledevice3.services.house_arrest import HouseArrestService
from pymobiledevice3.services.installation_proxy import InstallationProxyService
from pymobiledevice3.services.mobile_image_mounter import (
    DeveloperDiskImageMounter,
    PersonalizedImageMounter,
    auto_mount,
)
from pymobiledevice3.services.os_trace import OsTraceService
from pymobiledevice3.services.screenshot import ScreenshotService
from pymobiledevice3.services.syslog import SyslogService
from pymobiledevice3.usbmux import list_devices

log = logging.getLogger("usbmux_mirror.backend")


def _install_corporate_tss_patch() -> None:
    """Apple TSS imzalama isteğini önce HTTPS üzerinden dener ve proxy/HTML yanıtlarında IndexError çökmesini önler."""
    with contextlib.suppress(Exception):
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    async def _corporate_tss_send_receive(self) -> _tss_mod.TSSResponse:
        headers = {
            "Cache-Control": "no-cache",
            "Content-type": 'text/xml; charset="utf-8"',
            "User-Agent": "InetURL/1.0",
        }
        payload = plistlib.dumps(self._request)
        urls = [
            "https://gs.apple.com/TSS/controller?action=2",
            "http://gs.apple.com/TSS/controller?action=2",
        ]
        last_detail = "yanıt alınamadı"
        for url in urls:
            try:
                resp = await asyncio.to_thread(
                    requests.post,
                    url,
                    headers=headers,
                    data=payload,
                    verify=False,
                    timeout=15,
                )
            except Exception as req_err:
                last_detail = f"{url} -> {type(req_err).__name__}: {req_err}"
                log.warning("Apple TSS isteği başarısız (%s): %s", url, req_err)
                continue

            content = resp.content or b""
            if b"MESSAGE=" not in content:
                snippet = content[:160].decode("utf-8", errors="replace").replace("\n", " ")
                last_detail = f"{url} -> HTTP {resp.status_code} ({snippet})"
                log.warning("Apple TSS beklenmeyen yanıt döndü (%s HTTP %s)", url, resp.status_code)
                continue

            message = content.split(b"MESSAGE=", 1)[1].split(b"&", 1)[0].decode("utf-8", errors="replace")
            if message != "SUCCESS":
                raise TSSError(f"Apple TSS reddetti: {message}")
            if b"REQUEST_STRING=" not in content:
                raise TSSError("Apple TSS yanıtında imza bileti (REQUEST_STRING) eksik.")
            return _tss_mod.TSSResponse(plistlib.loads(content.split(b"REQUEST_STRING=", 1)[1]))

        raise TSSError(
            f"Apple doğrulama sunucusuna (gs.apple.com) ulaşılamadı ({last_detail}). "
            "Şirket ağı/VPN bu adresi engelliyor olabilir; telefonun geliştirici imajını ilk kez "
            "şirket dışı ağda veya kişisel Hotspot'ta bağlayıp doğrulayabilirsiniz."
        )

    _tss_mod.TSSRequest.send_receive = _corporate_tss_send_receive


_install_corporate_tss_patch()

USBMUX_HOST = "127.0.0.1"
USBMUX_PORT = 27015
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
UTF8_BOM = b"\xef\xbb\xbf"
ALM_MAX_BYTES = 2_750_000
MAX_LOG_ENTRIES = 25_000
CRASH_COPY_SERVICE = "com.apple.crashreportcopymobile"
CRASH_MOVER_SERVICE = "com.apple.crashreportmover"
CRASH_EXTENSIONS = (".ips", ".crash", ".synced", ".log")
SHAKE_LOG_EXTENSIONS = (".txt", ".log")
TEXT_LIKE_EXTENSIONS = (
    ".log", ".txt", ".json", ".har", ".csv", ".xml", ".html", ".htm",
    ".md", ".ips", ".crash", ".plist",
)
SKIP_WALK_DIRS = {
    ".Trash", "Snapshots", "SplashBoard", "WebsiteData",
    "com.apple.nsurlsessiond", "Cookies", "HTTPStorages",
    "WebKit", "com.apple.WebKit", "Preferences",
    "Saved Application State", "CrashReporter",
}


class _DtServiceHub(DtxServiceProvider):
    SERVICE_NAME = "com.apple.instruments.dtservicehub"
    RSD_SERVICE_NAME = SERVICE_NAME


class _GuardedUniversalHIDService(UniversalHIDServiceService):
    """Ensure HID request IDs stay odd so iOS dtuhidd does not crash."""

    def __init__(self, rsd):
        super().__init__(rsd)
        self._hid_send_lock = asyncio.Lock()

    async def send_report(self, service_id: int, report: bytes) -> None:
        async with self._hid_send_lock:
            request_id = getattr(self, "_next_hid_request_id", None)
            if request_id is None:
                request_id = self.service.next_message_id[1] | 1
            self._next_hid_request_id = request_id + 2
            self.service.next_message_id[1] = request_id
            await self.service.send_request(
                {
                    "featureIdentifier": "com.apple.coredevice.feature.remote.universalhidservice",
                    "messageType": "Request",
                    "payload": {"send": {"_0": report, "_1": XpcUInt64Type(service_id)}},
                }
            )
            self.service.next_message_id[1] = self._next_hid_request_id


def check_usbmux_port(timeout: float = 0.5) -> bool:
    """127.0.0.1:27015 (iTunes Apple Mobile Device Service) erişilebilir mi kontrol eder."""
    try:
        with socket.create_connection((USBMUX_HOST, USBMUX_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _udid_matches(left: str, right: str) -> bool:
    return left.replace("-", "").lower() == right.replace("-", "").lower()


def _parse_major_version(version: Optional[str]) -> int:
    if not version:
        return 0
    try:
        return int(str(version).split(".", 1)[0])
    except ValueError:
        return 0


def parse_png_dimensions(data: bytes) -> tuple[int, int]:
    """Pillow gerektirmeden PNG IHDR chunk içinden genişlik/yükseklik okur."""
    if len(data) < 24 or not data.startswith(PNG_SIGNATURE):
        return 0, 0
    if data[12:16] != b"IHDR":
        return 0, 0
    width, height = struct.unpack_from(">II", data, 16)
    return int(width), int(height)


def _find_local_personalized_ddi_dir() -> Optional[Path]:
    """Çalışma alanındaki veya PyInstaller paketi içindeki yerel DDI klasörünü bulur."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "ddi" / "Xcode_iOS_DDI_Personalized")
        candidates.append(Path(meipass) / "Xcode_iOS_DDI_Personalized")
    base_dir = Path(__file__).resolve().parent
    candidates.append(base_dir / "ddi" / "Xcode_iOS_DDI_Personalized")
    for candidate in candidates:
        if (
            (candidate / "Image.dmg").is_file()
            and (candidate / "Image.trustcache").is_file()
            and (candidate / "BuildManifest.plist").is_file()
        ):
            return candidate
    return None


def _translate_device_error(error: Exception) -> tuple[str, str]:
    """İstisnaları anlaşılır Türkçe durum kodu ve açıklamaya çevirir."""
    if isinstance(error, ConnectionFailedToUsbmuxdError):
        return (
            "usbmux_yok",
            "iTunes Apple Mobile Device Service (127.0.0.1:27015) bulunamadı. iTunes'un kurulu ve servisin çalışır olduğundan emin olun.",
        )
    if isinstance(error, (NotPairedError, GetProhibitedError)):
        return (
            "guven_gerekli",
            "Telefon henüz bu bilgisayara güvenmiyor. iPhone kilidini açıp 'Bu Bilgisayara Güven' seçeneğine dokunun.",
        )
    if isinstance(error, PasswordRequiredError):
        return (
            "kilitli",
            "iPhone kilitli. Telefonun ekran kilidini açıp tekrar deneyin.",
        )
    if isinstance(error, DeveloperModeIsNotEnabledError):
        return (
            "gelistirici_modu_kapali",
            "iPhone'da Geliştirici Modu kapalı. Yukarıdaki 'Geliştirici Modunu Telefonda Göster' butonunu kullanıp Ayarlar -> Gizlilik ve Güvenlik altından açın.",
        )
    if isinstance(error, DeviceNotFoundError):
        return (
            "cihaz_yok",
            "Seçili iPhone USB üzerinden bulunamadı. Kabloyu kontrol edip cihazları yenileyin.",
        )
    if isinstance(error, (ConnectionTerminatedError, MuxException, ConnectionError)):
        return (
            "baglanti_koptu",
            "iPhone USB bağlantısı kesildi. Kabloyu çıkarıp tekrar takın.",
        )
    if isinstance(error, asyncio.IncompleteReadError):
        return (
            "baglanti_kapandi",
            "iPhone servisi bağlantıyı kapattı (telefon kilitli olabilir veya servis isteği sonlandırdı). Telefonun kilidini açıp tekrar deneyin.",
        )
    if isinstance(error, TSSError):
        return ("tss_hatasi", str(error))
    if isinstance(error, UserspaceTunnelUnavailableError):
        return (
            "tunnel_yok",
            "Bu iPhone'daki iOS sürümünde USB üzerinden CoreDevice tüneli kullanılamıyor. "
            "Apple iOS 17.0–17.3 sürümlerinde kablolu tünel desteği sunmaz (Wi-Fi Bonjour gerektirir); "
            "USB yansıtma için cihazı iOS 17.4 veya üzeri bir sürüme güncellemeniz gerekir.",
        )
    return ("hata", f"İşlem başarısız oldu ({type(error).__name__}): {error}")


async def _close_lockdown(lockdown) -> None:
    if lockdown is None:
        return
    with contextlib.suppress(Exception):
        await asyncio.wait_for(lockdown.close(), timeout=2.0)


_auto_revealed_udids: set[str] = set()


async def _send_amfi_reveal_on_lockdown(lockdown) -> bool:
    """Açık lockdown oturumu üzerinden AMFI action=0 gönderir."""
    service = None
    try:
        service = await asyncio.wait_for(
            lockdown.start_lockdown_service("com.apple.amfi.lockdown"),
            timeout=5.0,
        )
        response = await asyncio.wait_for(service.send_recv_plist({"action": 0}), timeout=5.0)
        return isinstance(response, dict) and response.get("success") is True
    finally:
        if service is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(service.close(), timeout=2.0)


_diag_cache_lock: Optional[asyncio.Lock] = None
_diag_cache_at: float = 0.0
_diag_cache_result: Optional[dict[str, Any]] = None


def _get_devmode_log_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "iPhoneUsbmuxMirror" / "devmode.log"


def diagnose_windows_usb_sync() -> dict[str, Any]:
    """Windows üzerinde iTunes/Apple USB sürücüsü, servisi ve PnP cihazlarını admin izni olmadan inceler."""
    usbmux_open = check_usbmux_port(timeout=0.5)
    result: dict[str, Any] = {
        "usbmuxPortOpen": usbmux_open,
        "smartAppControl": None,
        "services": [],
        "processes": [],
        "usbaapl64Installed": False,
        "appleUsbDriverDetail": "Yok",
        "appleMobileDevices": [],
        "probeError": None,
    }
    if sys.platform != "win32":
        return result

    ps_script = r"""
$ErrorActionPreference = 'SilentlyContinue'
$sac = $null
try {
    $ci = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -Name 'VerifiedAndReputablePolicyState'
    if ($null -ne $ci) { $sac = [int]$ci.VerifiedAndReputablePolicyState }
} catch {}

$svcs = @(Get-Service -Name '*Apple*','*iTunes*' | ForEach-Object {
    [ordered]@{ Name = $_.Name; DisplayName = $_.DisplayName; Status = [string]$_.Status; StartType = [string]$_.StartType }
})

$procs = @(Get-Process -Name 'AppleMobileDevice*','iTunes*','AppleDevices*' | ForEach-Object {
    [ordered]@{ Name = $_.ProcessName; Id = [int]$_.Id }
})

$drvDetails = @()
if (Test-Path "$env:WINDIR\System32\drivers\usbaapl64.sys") {
    $drvDetails += 'usbaapl64.sys'
}
foreach ($drv in @(Get-CimInstance Win32_SystemDriver -Filter "Name='USBAAPL64' OR Name='AppleLowerFilter' OR Name='AppleKmdfFilter'")) {
    if ($drv.Name -and ($drvDetails -notcontains $drv.Name)) {
        $drvDetails += [string]$drv.Name
    }
}
$repoRoot = Join-Path $env:WINDIR 'System32\DriverStore\FileRepository'
foreach ($dir in @(Get-ChildItem $repoRoot -Directory | Where-Object { $_.Name -match '^(appleusb\.inf_|usbaapl)' })) {
    $tag = if ($dir.Name -match '^appleusb') { 'AppleUSB.inf' } else { 'usbaapl64.inf' }
    if ($drvDetails -notcontains $tag) {
        $drvDetails += $tag
    }
}
$driverExists = ($drvDetails.Count -gt 0)
$driverDetailText = if ($driverExists) { ($drvDetails -join ' / ') } else { 'Yok' }

$pnpAll = @(Get-CimInstance Win32_PnPEntity -Filter "PNPDeviceID LIKE '%VID_05AC%'")
$devs = @()
foreach ($d in $pnpAll) {
    $id = [string]$d.PNPDeviceID
    $cls = [string]$d.PNPClass
    $nm = [string]$d.Name
    if (($id -match 'PID_12') -or ($cls -eq 'WPD') -or ($nm -match 'iPhone|iPad|Apple Mobile Device')) {
        $devs += [ordered]@{
            Name = $nm
            PNPClass = $cls
            Status = [string]$d.Status
            ConfigManagerErrorCode = $d.ConfigManagerErrorCode
            Service = [string]$d.Service
            PNPDeviceID = $id
        }
    }
}

[ordered]@{
    smartAppControl = $sac
    services = $svcs
    processes = $procs
    usbaapl64Installed = [bool]$driverExists
    appleUsbDriverDetail = $driverDetailText
    appleMobileDevices = $devs
} | ConvertTo-Json -Depth 4 -Compress
"""
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6.0,
            creationflags=creation_flags,
        )
        stdout = (proc.stdout or "").strip()
        if stdout:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                result.update(parsed)
        elif proc.stderr:
            result["probeError"] = proc.stderr.strip()[:300]
    except Exception as err:
        result["probeError"] = f"{type(err).__name__}: {err}"
    return result


def _evaluate_diagnostic_findings(
    win_diag: dict[str, Any],
    raw_usbmux_devices: list[dict[str, str]],
) -> tuple[list[dict[str, str]], str]:
    findings: list[dict[str, str]] = []
    usbmux_open = bool(win_diag.get("usbmuxPortOpen"))
    services = win_diag.get("services") or []
    usbaapl64 = bool(win_diag.get("usbaapl64Installed"))
    devs = win_diag.get("appleMobileDevices") or []

    usb_mux = [d for d in raw_usbmux_devices if d.get("connectionType") == "USB"]
    net_mux = [d for d in raw_usbmux_devices if d.get("connectionType") != "USB"]
    wpd_devs = [
        d for d in devs
        if (d.get("PNPClass") or "").upper() == "WPD"
        or "WUDFRD" in (d.get("Service") or "").upper()
        or "WUDFWPD" in (d.get("Service") or "").upper()
    ]
    usbaapl_devs = [
        d for d in devs
        if any(tok in (d.get("Service") or "").upper() for tok in ("USBAAPL", "WINUSB", "USBCCGP"))
        or "Apple Mobile Device" in (d.get("Name") or "")
    ]
    broken_devs = [d for d in devs if (d.get("ConfigManagerErrorCode") or 0) not in (0, None)]

    amds = next((s for s in services if "Apple Mobile Device" in (s.get("Name") or "") or "Apple Mobile Device" in (s.get("DisplayName") or "")), None)

    if not usbmux_open:
        if amds and str(amds.get("Status", "")).lower() != "running":
            findings.append({
                "severity": "err",
                "code": "amds_stopped",
                "title": f"Apple Mobile Device Service durmuş (Durum: {amds.get('Status')}).",
                "solution": "Windows Hizmetler (services.msc) üzerinden 'Apple Mobile Device Service' hizmetini başlatın veya bilgisayarı yeniden başlatın.",
            })
        elif not usbaapl64 and not services:
            findings.append({
                "severity": "err",
                "code": "itunes_missing",
                "title": "iTunes / Apple Mobile Device Service ve Apple USB sürücüsü (AppleUSB.inf / usbaapl64.sys) bulunamadı.",
                "solution": "Bu bilgisayara Apple'dan klasik masaüstü iTunes'u (Microsoft Store'daki Apple Devices yerine masaüstü iTunes önerilir) kurun.",
            })
        else:
            findings.append({
                "severity": "err",
                "code": "usbmux_closed",
                "title": "iTunes usbmuxd portu (127.0.0.1:27015) yanıt vermiyor.",
                "solution": "iTunes'u kapatıp yeniden açın veya 'Apple Mobile Device Service' hizmetini yeniden başlatın.",
            })

    if devs and not usbaapl_devs and (wpd_devs or not usbaapl64):
        findings.append({
            "severity": "err",
            "code": "wpd_only_no_usbaapl",
            "title": "Windows iPhone'u yalnızca 'Taşınabilir Aygıt (MTP/WPD)' olarak görüyor; Apple USB sürücüsü (AppleUSB.inf / usbaapl64.sys) eksik.",
            "solution": (
                "1) Şirkette Windows Update kapalıysa Apple Mobile Device Support çalışsa bile Windows 'AppleUSB.inf' (Apple Inc. - USBDevice) sürücüsünü indiremez.\n"
                "2) Yazılım Merkezi'nden klasik masaüstü iTunes'u onarın veya IT'ye 'AppleUSB.inf' / 'usbaapl64.sys' sürücüsünü çevrimdışı kurdurun.\n"
                "3) Farklı bir USB portu / orijinal kablo deneyip iPhone kilidini açın ve 'Bu Bilgisayara Güven' deyin."
            ),
        })

    if broken_devs:
        err_list = ", ".join(f"{d.get('Name')} (Kod {d.get('ConfigManagerErrorCode')})" for d in broken_devs[:3])
        findings.append({
            "severity": "warn",
            "code": "pnp_error",
            "title": f"Windows USB aygıtında sürücü hatası bildiriyor: {err_list}",
            "solution": "Aygıt Yöneticisi'nde sarı ünlemli Apple aygıtını kaldırıp kabloyu çıkarıp tekrar takın veya iTunes'u onarın.",
        })

    if usbmux_open and devs and not usb_mux:
        findings.append({
            "severity": "warn",
            "code": "usbmux_sees_zero_usb",
            "title": "iTunes servisi (27015) açık ve Windows telefonda Apple USB aygıtı görüyor ancak usbmuxd henüz USB cihaz bildirmiyor.",
            "solution": (
                "1) iPhone ekran kilidini açın; 'Bu Bilgisayara Güven' uyarısı geldiyse 'Güven' deyin (gelmiyorsa Ayarlar -> Genel -> Aktar veya iPhone'u Sıfırla -> Konum ve Gizliliği Sıfırla yapıp kabloyu yeniden takın).\n"
                "2) Şirket PC'sinde USB veri portu kısıtı varsa farklı USB portuna takın; sadece şarj kablosu değil veri destekli kablo kullanın.\n"
                "3) iTunes'u açıp telefonun iTunes içinde görünüp görünmediğini kontrol edin."
            ),
        })

    if net_mux and not usb_mux:
        findings.append({
            "severity": "info",
            "code": "network_only",
            "title": f"usbmuxd yalnızca Wi-Fi ağ cihazı görüyor ({len(net_mux)} adet), USB bağlantısı yok.",
            "solution": "Kablolu USB yansıtma için veri destekli Lightning/USB-C kablo takın ve iPhone kilidini açın.",
        })

    if not devs and not usb_mux and usbmux_open:
        findings.append({
            "severity": "info",
            "code": "no_apple_usb",
            "title": "Windows şu anda USB üzerinde hiçbir Apple mobil aygıtı (VID_05AC) görmüyor.",
            "solution": "USB kablosunu ve portu kontrol edin; iPhone ekran kilidini açıp kabloyu çıkarıp tekrar takın.",
        })

    if usb_mux:
        findings.append({
            "severity": "ok",
            "code": "usb_ready",
            "title": f"usbmuxd üzerinden {len(usb_mux)} USB iPhone algılandı ve hazır.",
            "solution": "Yukarıdaki listeden cihazı seçip 'Yansıtmayı Başlat' butonuna basabilirsiniz.",
        })

    primary_hint = ""
    for item in findings:
        if item["severity"] in ("err", "warn"):
            primary_hint = f"{item['title']}\n\nÇözüm:\n{item['solution']}"
            break
    if not primary_hint and findings:
        primary_hint = f"{findings[0]['title']} — {findings[0]['solution']}"
    return findings, primary_hint


async def run_full_diagnostics(session_snapshot: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Windows USB/sürücü durumu ve usbmuxd cihazlarını inceleyip Türkçe tanı sonucu döndürür."""
    win_diag = await asyncio.to_thread(diagnose_windows_usb_sync)
    raw_usbmux_devices: list[dict[str, str]] = []
    usbmux_error: Optional[str] = None
    if win_diag.get("usbmuxPortOpen"):
        try:
            raw = await asyncio.wait_for(list_devices(), timeout=4.0)
            for dev in raw:
                raw_usbmux_devices.append({
                    "serial": str(getattr(dev, "serial", "") or ""),
                    "connectionType": str(getattr(dev, "connection_type", "") or ""),
                })
        except Exception as err:
            usbmux_error = f"{type(err).__name__}: {err}"

    findings, primary_hint = _evaluate_diagnostic_findings(win_diag, raw_usbmux_devices)
    log.info(
        "Bağlantı tanılandı: port27015=%s, win_devs=%d, usbmux_raw=%d, usbaapl64=%s, bulgu=%s",
        win_diag.get("usbmuxPortOpen"),
        len(win_diag.get("appleMobileDevices") or []),
        len(raw_usbmux_devices),
        win_diag.get("usbaapl64Installed"),
        ",".join(f["code"] for f in findings),
    )
    return {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "python": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
        "usbmuxPortOpen": bool(win_diag.get("usbmuxPortOpen")),
        "usbmuxError": usbmux_error,
        "rawUsbmuxDevices": raw_usbmux_devices,
        "windows": win_diag,
        "findings": findings,
        "primaryHint": primary_hint,
        "session": session_snapshot or {},
    }


def _read_log_tail_lines(path: Path, max_lines: int = 250) -> list[str]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max_lines:]
    except Exception:
        return []


def build_diagnostics_report_txt(diag: dict[str, Any]) -> tuple[str, str, bytes]:
    """Tanı sonucunu ve app.log kuyruğunu UTF-8 BOM + CRLF .txt raporu olarak oluşturur."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    win = diag.get("windows") or {}
    sac_val = win.get("smartAppControl")
    sac_label = {1: "Açık (1)", 2: "Değerlendirme (2)", 0: "Kapalı (0)"}.get(sac_val, f"Bilinmiyor ({sac_val})")

    lines = [
        "=== iPhone USB Yansıtıcı — Bağlantı ve Sistem Tanı Raporu ===",
        f"Tarih: {diag.get('timestamp')}",
        f"İşletim Sistemi: {diag.get('os')}",
        f"Çalışma Modu: {'EXE (Paketli)' if diag.get('frozen') else 'Python'} | Python {diag.get('python')}",
        f"Akıllı Uygulama Denetimi (SAC): {sac_label}",
        f"iTunes usbmuxd Portu (127.0.0.1:27015): {'AÇIK' if diag.get('usbmuxPortOpen') else 'KAPALI'}",
        f"Apple USB Sürücüsü (AppleUSB.inf / usbaapl64.sys): {'EVET (' + str(win.get('appleUsbDriverDetail') or 'Kurulu') + ')' if win.get('usbaapl64Installed') else 'HAYIR'}",
        "",
        "--- Tespitler ve Öneriler ---",
    ]
    for f in diag.get("findings") or []:
        lines.append(f"[{f.get('severity', '').upper()}] {f.get('title')}")
        lines.append(f"  Çözüm: {f.get('solution')}")
    if win.get("probeError"):
        lines.append(f"[UYARI] Windows sorgu uyarısı: {win.get('probeError')}")
    if diag.get("usbmuxError"):
        lines.append(f"[UYARI] usbmuxd hatası: {diag.get('usbmuxError')}")

    lines.append("")
    lines.append("--- Apple Hizmetleri (Windows) ---")
    svcs = win.get("services") or []
    if svcs:
        for s in svcs:
            lines.append(f"- {s.get('Name')} ({s.get('DisplayName')}): {s.get('Status')} / {s.get('StartType')}")
    else:
        lines.append("(Hiçbir Apple/iTunes Windows hizmeti bulunamadı)")

    lines.append("")
    lines.append("--- Çalışan Apple Süreçleri ---")
    procs = win.get("processes") or []
    if procs:
        for p in procs:
            lines.append(f"- {p.get('Name')} (PID: {p.get('Id')})")
    else:
        lines.append("(Çalışan Apple/iTunes süreci yok)")

    lines.append("")
    lines.append("--- Windows USB / Taşınabilir Aygıtlar (VID_05AC) ---")
    wdevs = win.get("appleMobileDevices") or []
    if wdevs:
        for d in wdevs:
            lines.append(
                f"- Ad={d.get('Name')} | Sınıf={d.get('PNPClass')} | Sürücü={d.get('Service') or '-'} "
                f"| Durum={d.get('Status')} (HataKodu={d.get('ConfigManagerErrorCode')}) | ID={d.get('PNPDeviceID')}"
            )
    else:
        lines.append("(Windows VID_05AC mobil/WPD aygıtı görmüyor)")

    lines.append("")
    lines.append("--- usbmuxd Ham Cihaz Listesi ---")
    raw_mux = diag.get("rawUsbmuxDevices") or []
    if raw_mux:
        for m in raw_mux:
            lines.append(f"- {m.get('serial')} ({m.get('connectionType')})")
    else:
        lines.append("(usbmuxd sıfır cihaz döndürdü)")

    app_tail = _read_log_tail_lines(_get_pc_app_log_path(), max_lines=250)
    lines.append("")
    lines.append(f"--- app.log Son {len(app_tail)} Satır ---")
    lines.extend(app_tail if app_tail else ["(app.log bulunamadı veya boş)"])

    dev_tail = _read_log_tail_lines(_get_devmode_log_path(), max_lines=100)
    if dev_tail:
        lines.append("")
        lines.append(f"--- devmode.log Son {len(dev_tail)} Satır ---")
        lines.extend(dev_tail)

    payload = _ensure_windows_utf8_txt("\n".join(lines).encode("utf-8", errors="replace"))
    return f"tani-raporu-{stamp}.txt", "text/plain; charset=utf-8", payload


async def _get_cached_zero_device_hint() -> str:
    """0 USB cihaz bulunduğunda en fazla 8 saniyede bir Windows USB tanısı çalıştırıp kısa ipucu döndürür."""
    global _diag_cache_lock, _diag_cache_at, _diag_cache_result
    if _diag_cache_lock is None:
        _diag_cache_lock = asyncio.Lock()
    async with _diag_cache_lock:
        now = time.monotonic()
        if _diag_cache_result is not None and (now - _diag_cache_at) < 8.0:
            return str(_diag_cache_result.get("primaryHint") or "")
        diag = await run_full_diagnostics()
        _diag_cache_at = now
        _diag_cache_result = diag
        return str(diag.get("primaryHint") or "")


async def list_usb_devices(auto_reveal: bool = True) -> dict[str, Any]:
    """USB üzerinden bağlı Apple cihazlarını iTunes usbmuxd aracılığıyla listeler."""
    usbmux_ready = await asyncio.to_thread(check_usbmux_port)
    if not usbmux_ready:
        hint = await _get_cached_zero_device_hint()
        return {
            "usbmuxReady": False,
            "devices": [],
            "error": "iTunes usbmuxd portu (27015) erişilemiyor.",
            "diagnosticHint": hint,
        }

    devices_info: list[dict[str, Any]] = []
    try:
        raw_devices = await asyncio.wait_for(list_devices(), timeout=4.0)
    except Exception as error:
        code, message = _translate_device_error(error)
        hint = await _get_cached_zero_device_hint()
        return {"usbmuxReady": code != "usbmux_yok", "devices": [], "error": message, "diagnosticHint": hint}

    seen_serials: set[str] = set()
    for dev in raw_devices:
        if getattr(dev, "connection_type", "") != "USB":
            continue
        serial = str(getattr(dev, "serial", "") or "")
        if not serial or serial.lower() in seen_serials:
            continue
        seen_serials.add(serial.lower())

        entry: dict[str, Any] = {
            "udid": serial,
            "name": f"iPhone ({serial[:8]}...)",
            "productType": "",
            "productVersion": "",
            "developerMode": None,
            "developerModeRevealed": False,
            "status": "hazir",
            "statusMessage": "Bağlı",
        }
        lockdown = None
        try:
            lockdown = await asyncio.wait_for(
                create_using_usbmux(serial=serial, connection_type="USB", autopair=False),
                timeout=4.0,
            )
            vals = getattr(lockdown, "all_values", {}) or {}
            entry["udid"] = str(vals.get("UniqueDeviceID") or serial)
            entry["name"] = str(vals.get("DeviceName") or entry["name"])
            entry["productType"] = str(vals.get("ProductType") or "")
            entry["productVersion"] = str(vals.get("ProductVersion") or "")

            dev_mode: Optional[bool] = vals.get("DeveloperModeStatus")
            if dev_mode is None and hasattr(lockdown, "get_developer_mode_status"):
                with contextlib.suppress(Exception):
                    dev_mode = await asyncio.wait_for(lockdown.get_developer_mode_status(), timeout=3.0)
            entry["developerMode"] = bool(dev_mode) if dev_mode is not None else None
            udid_key = entry["udid"].lower()
            if entry["developerMode"] is False:
                if auto_reveal and udid_key not in _auto_revealed_udids:
                    try:
                        if await _send_amfi_reveal_on_lockdown(lockdown):
                            _auto_revealed_udids.add(udid_key)
                    except Exception as reveal_err:
                        log.info("Otomatik Geliştirici Modu gösterme atlandı (%s): %s", udid_key[:8], reveal_err)
                entry["developerModeRevealed"] = udid_key in _auto_revealed_udids
                entry["status"] = "gelistirici_modu_kapali"
                if entry["developerModeRevealed"]:
                    entry["statusMessage"] = "Geliştirici Modu menüsü telefonda açıldı — Ayarlar'ı kapatıp yeniden açın"
                else:
                    entry["statusMessage"] = "Geliştirici Modu kapalı"
            elif entry["developerMode"] is True:
                entry["developerModeRevealed"] = False
                entry["status"] = "hazir"
                entry["statusMessage"] = "Yansıtmaya hazır"
            else:
                entry["developerModeRevealed"] = False
                entry["status"] = "hazir"
                entry["statusMessage"] = "Bağlı (Geliştirici Modu durumu okunamadı)"
        except Exception as error:
            code, message = _translate_device_error(error)
            entry["status"] = code
            entry["statusMessage"] = message
        finally:
            await _close_lockdown(lockdown)

        devices_info.append(entry)

    diagnostic_hint = ""
    if not devices_info:
        raw_summary = [(str(getattr(d, "serial", ""))[:8], str(getattr(d, "connection_type", ""))) for d in raw_devices]
        log.info("USB cihaz bulunamadı (ham usbmuxd=%s)", raw_summary)
        diagnostic_hint = await _get_cached_zero_device_hint()

    return {"usbmuxReady": True, "devices": devices_info, "error": None, "diagnosticHint": diagnostic_hint}


async def reveal_developer_mode(udid: str) -> dict[str, Any]:
    """Apple AMFI action=0 isteğiyle iPhone Ayarlar'da gizli Geliştirici Modu anahtarını görünür kılar."""
    if not udid or not udid.strip():
        return {"ok": False, "code": "cihaz_secilmedi", "message": "Önce bir iPhone seçin."}

    lockdown = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
            timeout=8.0,
        )
        # Önce cihaz zaten Developer Mode açık mı kontrol et
        already_enabled: Optional[bool] = None
        if hasattr(lockdown, "get_developer_mode_status"):
            with contextlib.suppress(Exception):
                already_enabled = await asyncio.wait_for(lockdown.get_developer_mode_status(), timeout=3.0)
        if already_enabled is True:
            return {
                "ok": True,
                "alreadyEnabled": True,
                "message": "Bu iPhone'da Geliştirici Modu zaten açık! Doğrudan 'Yansıtmayı Başlat' butonuna basabilirsiniz.",
            }

        ok = await _send_amfi_reveal_on_lockdown(lockdown)
        if not ok:
            return {
                "ok": False,
                "code": "amfi_reddedildi",
                "message": "iPhone Geliştirici Modu gösterme isteğini onaylamadı.",
            }
        resolved_udid = str((getattr(lockdown, "all_values", {}) or {}).get("UniqueDeviceID") or udid).strip().lower()
        _auto_revealed_udids.add(resolved_udid)
        _auto_revealed_udids.add(udid.strip().lower())
        return {
            "ok": True,
            "alreadyEnabled": False,
            "message": (
                "Telefonda Geliştirici Modu seçeneği görünür hale getirildi! "
                "Ayarlar uygulamasını arka plandan yukarı kaydırarak tamamen kapatıp tekrar açın; "
                "Ayarlar -> Gizlilik ve Güvenlik en altında 'Geliştirici Modu' görünecektir."
            ),
        }
    except Exception as error:
        code, message = _translate_device_error(error)
        return {"ok": False, "code": code, "message": message}
    finally:
        await _close_lockdown(lockdown)


async def ensure_ddi_mounted(
    lockdown,
    on_status: Optional[Callable[[str], Awaitable[None]]] = None,
) -> None:
    """Seçili iPhone'a Developer Disk Image (DDI) bağlı değilse yerel paketten veya otomatik olarak bağlar."""
    async def notify(text: str) -> None:
        if on_status is not None:
            await on_status(text)

    product_version = str((getattr(lockdown, "all_values", {}) or {}).get("ProductVersion") or "")
    major = _parse_major_version(product_version)

    # Önce zaten bağlı mı kontrol et
    if major >= 17 or major == 0:
        try:
            async with PersonalizedImageMounter(lockdown=lockdown) as mounter:
                if await asyncio.wait_for(mounter.is_image_mounted(PersonalizedImageMounter.IMAGE_TYPE), timeout=8.0):
                    return
        except DeveloperModeIsNotEnabledError:
            raise
        except Exception:
            pass

        local_ddi = _find_local_personalized_ddi_dir()
        if local_ddi is not None:
            await notify("Geliştirici imajı (DDI) hazırlanıyor ve Apple doğrulaması yapılıyor...")
            try:
                async with PersonalizedImageMounter(lockdown=lockdown) as mounter:
                    await asyncio.wait_for(
                        mounter.mount(
                            local_ddi / "Image.dmg",
                            local_ddi / "BuildManifest.plist",
                            local_ddi / "Image.trustcache",
                        ),
                        timeout=60.0,
                    )
                return
            except AlreadyMountedError:
                return
            except (DeveloperModeIsNotEnabledError, PasswordRequiredError, NotPairedError, GetProhibitedError, TSSError):
                raise
            except Exception as local_err:
                log.warning("Yerel DDI mount başarısız, auto_mount deneniyor: %s", local_err)
    else:
        try:
            async with DeveloperDiskImageMounter(lockdown=lockdown) as mounter:
                if await asyncio.wait_for(mounter.is_image_mounted("Developer"), timeout=8.0):
                    return
        except Exception:
            pass

    await notify("Geliştirici imajı (DDI) hazırlanıyor...")
    try:
        await asyncio.wait_for(auto_mount(lockdown), timeout=90.0)
    except AlreadyMountedError:
        return


@dataclass
class MirrorStats:
    state: str = "idle"
    udid: str = ""
    deviceName: str = ""
    productVersion: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    latencyMs: float = 0.0
    frames: int = 0
    touchAvailable: bool = False
    touchMessage: str = "Henüz bağlanmadı"
    clipboardAvailable: bool = False
    maxFps: int = 0
    statusText: str = "Bekleniyor"
    error: Optional[str] = None


class MirrorSession:
    """Tek bir aktif iPhone USB yansıtma ve kontrol oturumunu yönetir."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._max_fps: int = 0
        self._stats = MirrorStats(maxFps=self._max_fps)
        self._frame_listeners: set[Callable[[bytes], None]] = set()
        self._status_listeners: set[Callable[[dict[str, Any]], Awaitable[None]]] = set()
        self._hid: Optional[_GuardedUniversalHIDService] = None
        self._rsd: Any = None
        self._clipboard_lock = asyncio.Lock()
        self._touch_service_id: int = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
        self._touch_lock = asyncio.Lock()
        self._last_frame_bytes: Optional[bytes] = None

    def set_max_fps(self, fps: int) -> int:
        clamped = max(0, min(30, int(fps)))
        self._max_fps = clamped
        self._stats.maxFps = clamped
        return clamped

    def snapshot(self) -> dict[str, Any]:
        return asdict(self._stats)

    def last_frame(self) -> Optional[bytes]:
        return self._last_frame_bytes

    def add_listeners(
        self,
        on_frame: Callable[[bytes], None],
        on_status: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._frame_listeners.add(on_frame)
        self._status_listeners.add(on_status)

    def remove_listeners(
        self,
        on_frame: Callable[[bytes], None],
        on_status: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._frame_listeners.discard(on_frame)
        self._status_listeners.discard(on_status)

    async def _broadcast_status(self) -> None:
        payload = self.snapshot()
        for listener in list(self._status_listeners):
            with contextlib.suppress(Exception):
                await listener(payload)

    def _broadcast_frame(self, png_bytes: bytes) -> None:
        self._last_frame_bytes = png_bytes
        for listener in list(self._frame_listeners):
            with contextlib.suppress(Exception):
                listener(png_bytes)

    async def _set_status(self, **kwargs: Any) -> None:
        for k, v in kwargs.items():
            setattr(self._stats, k, v)
        await self._broadcast_status()

    async def start(self, udid: str) -> dict[str, Any]:
        async with self._lock:
            if self._task is not None and not self._task.done():
                if self._stats.udid == udid and self._stats.state in ("starting", "running"):
                    return self.snapshot()
                await self._stop_unlocked()

            self._stop_event = asyncio.Event()
            self._last_frame_bytes = None
            self._stats = MirrorStats(
                state="starting",
                udid=udid,
                maxFps=self._max_fps,
                statusText="iPhone'a iTunes USB (usbmuxd) üzerinden bağlanılıyor...",
                touchMessage="Kontrol kanalı hazırlanıyor...",
            )
            await self._broadcast_status()
            self._task = asyncio.create_task(self._run_session(udid))
            return self.snapshot()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_unlocked()
            return self.snapshot()

    async def _stop_unlocked(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=6.0)
        self._hid = None
        self._rsd = None
        self._last_frame_bytes = None
        if self._stats.state != "error":
            self._stats.state = "idle"
            self._stats.statusText = "Yansıtma durduruldu"
        self._stats.fps = 0.0
        await self._broadcast_status()

    async def send_touch(self, action: str, nx: float, ny: float) -> bool:
        hid = self._hid
        if hid is None or not self._stats.touchAvailable:
            return False
        if action not in ("down", "move", "up"):
            return False
        x = max(0, min(65535, int(round(max(0.0, min(1.0, float(nx))) * 65535))))
        y = max(0, min(65535, int(round(max(0.0, min(1.0, float(ny))) * 65535))))
        state = TOUCHSCREEN_STATE_RELEASE if action == "up" else TOUCHSCREEN_STATE_CONTACT
        try:
            async with self._touch_lock:
                report = build_touchscreen_report(state, x, y)
                await asyncio.wait_for(hid.send_report(self._touch_service_id, report), timeout=2.0)
            return True
        except Exception as err:
            log.warning("USB dokunma gönderilemedi: %s", err)
            await self._set_status(
                touchAvailable=False,
                touchMessage="USB dokunma oturumu kapandı; ekran yansıtma devam ediyor.",
            )
            return False

    async def paste_text(self, text: str) -> dict[str, Any]:
        rsd = self._rsd
        if rsd is None or not self._stats.clipboardAvailable or self._stats.state != "running":
            return {"ok": False, "message": "USB pano erişimi bu oturumda etkin değil."}
        try:
            async with self._clipboard_lock:
                async with PasteboardService(rsd) as pb:
                    await asyncio.wait_for(pb.set_text(text), timeout=5.0)
            return {"ok": True, "message": "Metin iPhone panosuna kopyalandı."}
        except Exception as err:
            return {"ok": False, "message": f"Pano gönderilemedi: {err}"}

    def active_udid(self) -> str:
        return self._stats.udid if self._stats.state == "running" else ""

    def active_rsd(self) -> Any:
        return self._rsd if self._stats.state == "running" else None

    async def get_clipboard_text(self) -> Optional[str]:
        rsd = self._rsd
        if rsd is None or self._stats.state != "running":
            return None
        async with self._clipboard_lock:
            return await _pull_text_from_rsd(rsd)

    async def _try_enable_usb_controls(self, rsd, product_version: str) -> list[Any]:
        """Mümkünse iOS 17.4+ USB HID dokunma ve pano servislerini açar; başarısız olursa yansıtmayı durdurmaz."""
        owned_resources: list[Any] = []

        # Pano servisini yokla; açık tutmak yerine her işlemde taze kanal açacağız (idle EOF önlemek için)
        try:
            async with asyncio.timeout(4.0):
                async with PasteboardService(rsd):
                    pass
            await self._set_status(clipboardAvailable=True)
        except Exception as err:
            log.info("PasteboardService açılamadı (isteğe bağlı): %s", err)

        # HID dokunma (DisplayService medya yetkilendirmesi gerektirir; iOS < 27'de 9021 verebilir)
        display = None
        stream_session_id = None
        try:
            from pymobiledevice3.remote.core_device.screen_stream import open_media_receiver

            display = DisplayService(rsd)
            await asyncio.wait_for(display.__aenter__(), timeout=5.0)
            owned_resources.append(("service", display))

            transport, receiver_ip = open_media_receiver(display, (1024 * 1024,))
            owned_resources.append(("socket", transport))
            stream_session_id = uuid.uuid4()
            sender_ip = rsd.service.address[0]
            await asyncio.wait_for(
                display.start_video_stream(
                    receiver_ip=receiver_ip,
                    receiver_port=transport.port,
                    sender_ip=sender_ip,
                    display_id=1,
                    client_session_id=stream_session_id,
                    allow_rtcp_fb=True,
                    ltrp_enabled=False,
                    fec_enabled=False,
                ),
                timeout=6.0,
            )
            owned_resources.append(("display_stop", (display, stream_session_id)))

            async def _drain_auth_rtp() -> None:
                while not self._stop_event.is_set():
                    with contextlib.suppress(Exception):
                        data = await asyncio.wait_for(transport.recv(), timeout=1.0)
                        if not data:
                            break

            drain_task = asyncio.create_task(_drain_auth_rtp())
            owned_resources.append(("task", drain_task))

            hid = _GuardedUniversalHIDService(rsd)
            await asyncio.wait_for(hid.__aenter__(), timeout=5.0)
            owned_resources.append(("service", hid))
            self._hid = hid
            self._touch_service_id = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            await self._set_status(
                touchAvailable=True,
                touchMessage="USB Dokunma Etkin (Fare ile ekrana tıklayıp sürükleyebilirsiniz)",
            )
        except CoreDeviceError as err:
            detail = str(err)
            if "9021" in detail:
                msg = (
                    f"USB dokunma bu iOS sürümünde ({product_version or 'mevcut'}) desteklenmiyor; "
                    "ekran yansıtma sorunsuz devam ediyor. Fare/klavye için Bluetooth AssistiveTouch kullanabilirsiniz."
                )
            else:
                msg = "USB dokunma başlatılamadı; ekran yansıtma devam ediyor."
            await self._set_status(touchAvailable=False, touchMessage=msg)
        except Exception as err:
            log.info("USB HID dokunma devre dışı (yansıtma devam ediyor): %s", err)
            await self._set_status(
                touchAvailable=False,
                touchMessage="USB dokunma bu cihaz/sürümde kullanılamıyor; ekran yansıtma devam ediyor.",
            )

        return owned_resources

    async def _run_session(self, udid: str) -> None:
        lockdown = None
        tunnel: Optional[userspace_tunnel.UserspaceRsdTunnel] = None
        rsd = None
        hub = None
        screenshot_svc = None
        legacy_screenshot = None
        extra_resources: list[Any] = []
        stage = "USB bağlantısı"

        try:
            if not await asyncio.to_thread(check_usbmux_port):
                raise ConnectionFailedToUsbmuxdError()

            stage = "Cihaz eşleştirme"
            lockdown = await asyncio.wait_for(
                create_using_usbmux(serial=udid, connection_type="USB", autopair=True),
                timeout=8.0,
            )
            vals = getattr(lockdown, "all_values", {}) or {}
            device_name = str(vals.get("DeviceName") or udid)
            product_version = str(vals.get("ProductVersion") or "")
            major = _parse_major_version(product_version)

            stage = "Geliştirici Modu kontrolü"
            await self._set_status(
                deviceName=device_name,
                productVersion=product_version,
                statusText="Geliştirici Modu ve DDI kontrol ediliyor...",
            )

            # Açıkça DeveloperModeStatus kontrolü (mümkünse mount öncesi net mesaj vermek için)
            if hasattr(lockdown, "get_developer_mode_status"):
                try:
                    dev_enabled = await asyncio.wait_for(lockdown.get_developer_mode_status(), timeout=4.0)
                    if dev_enabled is False:
                        raise DeveloperModeIsNotEnabledError()
                except DeveloperModeIsNotEnabledError:
                    raise
                except Exception:
                    pass

            stage = "Geliştirici imajı (DDI) doğrulama"
            await ensure_ddi_mounted(
                lockdown,
                on_status=lambda msg: self._set_status(statusText=msg),
            )

            if major >= 17 or major == 0:
                stage = "USB tüneli kurulumu"
                await self._set_status(statusText="USB userspace tüneli (Admin gerekmez) kuruluyor...")
                # iOS 17+ CoreDevice tüneli kurmadan önce lockdown bağlantısını kapatıyoruz;
                # UserspaceRsdTunnel kendi bağlantısını yönetir ve kapanışta serbest bırakır.
                await _close_lockdown(lockdown)
                lockdown = None

                tunnel = userspace_tunnel.UserspaceRsdTunnel(serial=udid, autopair=True)
                rsd = await asyncio.wait_for(tunnel.aopen(), timeout=20.0)
                self._rsd = rsd

                stage = "Ekran yakalama servisi"
                await self._set_status(statusText="Ekran yakalama servisi başlatılıyor...")
                hub = _DtServiceHub(rsd)
                await asyncio.wait_for(hub.__aenter__(), timeout=12.0)
                channel = await asyncio.wait_for(
                    hub.dtx.open_channel("com.apple.instruments.server.services.screenshot"),
                    timeout=10.0,
                )

                # İsteğe bağlı USB dokunma/pano servislerini aç (fail-safe)
                extra_resources = await self._try_enable_usb_controls(rsd, product_version)

                stage = "Ekran yakalama"
                await self._set_status(
                    state="running",
                    statusText="USB üzerinden canlı ekran yansıtılıyor",
                    error=None,
                )

                frame_window_start = time.monotonic()
                frame_window_count = 0
                total_frames = 0
                last_sent_frame: Optional[bytes] = None
                last_status_at = frame_window_start

                while not self._stop_event.is_set():
                    t0 = time.perf_counter()
                    raw = await asyncio.wait_for(channel.invoke("takeScreenshot"), timeout=6.0)
                    data = raw if isinstance(raw, bytes) else bytes(raw)
                    if not data.startswith(PNG_SIGNATURE):
                        raise ValueError("Cihazdan geçersiz ekran görüntüsü verisi geldi.")
                    latency_ms = (time.perf_counter() - t0) * 1000.0

                    changed = (
                        last_sent_frame is None
                        or len(data) != len(last_sent_frame)
                        or data != last_sent_frame
                    )
                    if changed:
                        w, h = parse_png_dimensions(data)
                        self._stats.width = w or self._stats.width
                        self._stats.height = h or self._stats.height
                        total_frames += 1
                        frame_window_count += 1
                        last_sent_frame = data
                        self._broadcast_frame(data)

                    now = time.monotonic()
                    elapsed = now - frame_window_start
                    fps = self._stats.fps
                    if elapsed >= 0.8:
                        fps = frame_window_count / elapsed
                        frame_window_start = now
                        frame_window_count = 0

                    self._stats.latencyMs = round(latency_ms, 1)
                    self._stats.fps = round(fps, 1)
                    self._stats.frames = total_frames
                    self._stats.maxFps = self._max_fps

                    if (changed and total_frames == 1) or (now - last_status_at >= 0.8):
                        last_status_at = now
                        await self._broadcast_status()

                    if self._max_fps > 0:
                        remaining = (1.0 / self._max_fps) - (time.perf_counter() - t0)
                        if remaining > 0.002:
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(self._stop_event.wait(), timeout=remaining)
            else:
                # iOS <= 16 yedek yolu (ScreenshotService)
                await self._set_status(statusText="iOS 16 ve altı ekran yakalama servisi açılıyor...")
                legacy_screenshot = ScreenshotService(lockdown=lockdown)
                await asyncio.wait_for(legacy_screenshot.__aenter__(), timeout=10.0)
                await self._set_status(
                    state="running",
                    touchAvailable=False,
                    touchMessage="USB dokunma yalnızca iOS 17+ cihazlarda desteklenir; fare için Bluetooth AssistiveTouch kullanabilirsiniz.",
                    statusText="USB üzerinden canlı ekran yansıtılıyor",
                    error=None,
                )
                frame_window_start = time.monotonic()
                frame_window_count = 0
                total_frames = 0
                last_sent_frame = None
                last_status_at = frame_window_start
                while not self._stop_event.is_set():
                    t0 = time.perf_counter()
                    raw = await asyncio.wait_for(legacy_screenshot.take_screenshot(), timeout=6.0)
                    data = raw if isinstance(raw, bytes) else bytes(raw)
                    if not data.startswith(PNG_SIGNATURE):
                        raise ValueError("Cihazdan geçersiz ekran görüntüsü verisi geldi.")
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    changed = (
                        last_sent_frame is None
                        or len(data) != len(last_sent_frame)
                        or data != last_sent_frame
                    )
                    if changed:
                        w, h = parse_png_dimensions(data)
                        self._stats.width = w or self._stats.width
                        self._stats.height = h or self._stats.height
                        total_frames += 1
                        frame_window_count += 1
                        last_sent_frame = data
                        self._broadcast_frame(data)
                    now = time.monotonic()
                    elapsed = now - frame_window_start
                    fps = self._stats.fps
                    if elapsed >= 0.8:
                        fps = frame_window_count / elapsed
                        frame_window_start = now
                        frame_window_count = 0
                    self._stats.latencyMs = round(latency_ms, 1)
                    self._stats.fps = round(fps, 1)
                    self._stats.frames = total_frames
                    self._stats.maxFps = self._max_fps
                    if (changed and total_frames == 1) or (now - last_status_at >= 0.8):
                        last_status_at = now
                        await self._broadcast_status()
                    if self._max_fps > 0:
                        remaining = (1.0 / self._max_fps) - (time.perf_counter() - t0)
                        if remaining > 0.002:
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(self._stop_event.wait(), timeout=remaining)

        except asyncio.CancelledError:
            raise
        except Exception as error:
            code, message = _translate_device_error(error)
            if code == "hata":
                message = f"[{stage}] {message}"
            log.exception("Yansıtma oturumu hata ile sonlandı (aşama=%s): %s", stage, error)
            await self._set_status(
                state="error",
                fps=0.0,
                statusText="Yansıtma durdu",
                error=message,
            )
        finally:
            self._hid = None
            self._rsd = None
            self._last_frame_bytes = None
            for kind, obj in reversed(extra_resources):
                if kind == "display_stop":
                    disp, sid = obj
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            disp.invoke(
                                "com.apple.coredevice.feature.stopmediastream",
                                {"stopAll": True},
                                action_identifier="com.apple.coredevice.action.mediastreamstop",
                            ),
                            timeout=2.0,
                        )
                elif kind == "task":
                    obj.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.wait_for(obj, timeout=1.5)
                elif kind == "service":
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(obj.__aexit__(None, None, None), timeout=2.0)
                elif kind == "socket":
                    with contextlib.suppress(Exception):
                        obj.close()
            if hub is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(hub.__aexit__(None, None, None), timeout=3.0)
            if legacy_screenshot is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(legacy_screenshot.__aexit__(None, None, None), timeout=2.0)
            if tunnel is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(tunnel.aclose(), timeout=4.0)
            elif rsd is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(rsd.__aexit__(None, None, None), timeout=3.0)
            await _close_lockdown(lockdown)


def _get_pc_app_log_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "iPhoneUsbmuxMirror" / "app.log"


def _read_pc_app_log_tail(max_bytes: int = 250_000) -> bytes:
    path = _get_pc_app_log_path()
    if not path.is_file():
        return b""
    try:
        data = path.read_bytes()
        if len(data) <= max_bytes:
            return data
        note = "[... eski PC uygulama logları ALM 3 MB sınırı nedeniyle kırpıldı ...]\n".encode("utf-8")
        return note + data[-max(0, max_bytes - len(note)) :]
    except Exception:
        return b""


def _infer_syslog_level(line: str) -> str:
    low = line.lower()
    if "<fault>" in low or "fault:" in low:
        return "FAULT"
    if "<error>" in low or "error:" in low or "exception" in low or "crash" in low:
        return "ERROR"
    if "<debug>" in low:
        return "DEBUG"
    if "<info>" in low:
        return "INFO"
    return "NOTICE"


def _format_os_trace_entry(entry: Any) -> tuple[str, str]:
    ts = entry.timestamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    lvl = getattr(entry.level, "name", str(entry.level)).upper()
    proc = posixpath.basename(entry.filename or entry.image_name or "") or f"pid:{entry.pid}"
    sub = ""
    if entry.label and (entry.label.subsystem or entry.label.category):
        sub = f" ({entry.label.subsystem}:{entry.label.category})"
    msg = (entry.message or "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", " \\n ")
    return lvl, f"{ts} [{lvl}] {proc}[{entry.pid}]{sub}: {msg}"


class DeviceLogManager:
    """iPhone canlı cihaz loglarını (OsTrace / Syslog) toplar ve ALM < 3 MB uyumlu dışa aktarır."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._entries: deque[tuple[str, str]] = deque(maxlen=MAX_LOG_ENTRIES)
        self.running: bool = False
        self.udid: str = ""
        self.device_name: str = ""
        self.source: str = ""
        self.started_at: str = ""
        self.total_captured: int = 0
        self.error: Optional[str] = None

    async def start(self, udid: str) -> dict[str, Any]:
        udid = udid.strip()
        if not udid:
            self.error = "Önce bir iPhone seçin."
            return self.status()

        async with self._lock:
            if self._task is not None and not self._task.done():
                if _udid_matches(self.udid, udid) and self.running:
                    return self.status()
                await self._stop_unlocked()

            self._stop_event = asyncio.Event()
            self.running = True
            self.udid = udid
            self.source = ""
            self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.error = None
            self._task = asyncio.create_task(self._collect_loop(udid))
            return self.status()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_unlocked()
            return self.status()

    async def _stop_unlocked(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=4.0)
        self.running = False

    def clear(self) -> dict[str, Any]:
        self._entries.clear()
        self.total_captured = 0
        self.error = None
        return self.status()

    async def _collect_loop(self, udid: str) -> None:
        lockdown = None
        try:
            if not await asyncio.to_thread(check_usbmux_port):
                raise ConnectionFailedToUsbmuxdError()

            lockdown = await asyncio.wait_for(
                create_using_usbmux(serial=udid, connection_type="USB", autopair=True),
                timeout=8.0,
            )
            vals = getattr(lockdown, "all_values", {}) or {}
            self.device_name = str(vals.get("DeviceName") or udid)

            yielded_any = False
            try:
                async with OsTraceService(lockdown) as trace:
                    self.source = "os_trace"
                    async for entry in trace.syslog():
                        if self._stop_event.is_set():
                            break
                        yielded_any = True
                        self._entries.append(_format_os_trace_entry(entry))
                        self.total_captured += 1
                return
            except asyncio.CancelledError:
                raise
            except Exception as os_err:
                if self._stop_event.is_set():
                    return
                if yielded_any:
                    raise
                log.info("OsTraceService akışı başarısız, SyslogService yedek deneniyor: %s", os_err)

            async with SyslogService(lockdown) as syslog_svc:
                self.source = "syslog"
                async for raw_line in syslog_svc.watch():
                    if self._stop_event.is_set():
                        break
                    text = (
                        raw_line.decode("utf-8", errors="replace")
                        if isinstance(raw_line, (bytes, bytearray))
                        else str(raw_line)
                    ).rstrip("\r\n")
                    if not text:
                        continue
                    self._entries.append((_infer_syslog_level(text), text))
                    self.total_captured += 1

        except asyncio.CancelledError:
            raise
        except Exception as err:
            _, msg = _translate_device_error(err)
            self.error = msg
            log.warning("Cihaz log akışı durdu (%s): %s", udid[:8], err)
        finally:
            self.running = False
            await _close_lockdown(lockdown)

    def _filter_entries(self, filter_text: str = "", level: str = "all") -> list[str]:
        level_key = (level or "all").strip().lower()
        terms = [t.strip().lower() for t in (filter_text or "").split(",") if t.strip()]
        allowed_levels: Optional[set[str]] = None
        if level_key == "error":
            allowed_levels = {"ERROR", "FAULT"}
        elif level_key == "notice":
            allowed_levels = {"NOTICE", "USER_ACTION", "ERROR", "FAULT"}

        matched: list[str] = []
        for lvl, line in list(self._entries):
            if allowed_levels is not None and lvl not in allowed_levels:
                continue
            if terms and not any(term in line.lower() for term in terms):
                continue
            matched.append(line)
        return matched

    def status(self, filter_text: str = "", level: str = "all", tail: int = 80) -> dict[str, Any]:
        matched = self._filter_entries(filter_text=filter_text, level=level)
        safe_tail = min(max(int(tail), 1), 300)
        return {
            "running": self.running,
            "udid": self.udid,
            "deviceName": self.device_name,
            "source": self.source,
            "startedAt": self.started_at,
            "totalCaptured": self.total_captured,
            "bufferedCount": len(self._entries),
            "matchedCount": len(matched),
            "error": self.error,
            "recentLines": matched[-safe_tail:],
        }

    def _build_header(
        self,
        filter_text: str,
        level: str,
        total_matched: int,
        included_count: int,
        trimmed: bool,
    ) -> str:
        level_label = {
            "all": "Tümü",
            "notice": "Önemli (Notice + Hata)",
            "error": "Sadece Hata / Fault",
        }.get((level or "all").lower(), level or "Tümü")
        device_label = self.device_name or self.udid or "Bilinmeyen Cihaz"
        lines = [
            "=== iPhone USB Yansıtıcı — Cihaz Log Raporu ===",
            f"Oluşturulma: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"Cihaz: {device_label} ({self.udid or '-'})",
            f"Kaynak: {self.source or 'henüz başlatılmadı'} | Seviye: {level_label} | Filtre: {filter_text or '(yok)'}",
            f"Eşleşen Satır: {total_matched} | Pakete Alınan En Yeni Satır: {included_count}",
        ]
        if trimmed:
            lines.append("Not: Dosya boyutu sınırını aşmamak için en eski satırlar kırpıldı; en güncel kayıtlar korundu.")
        if total_matched == 0:
            lines.append("Not: Henüz kayıtlı iPhone logu yok veya seçili filtreyle eşleşen satır bulunamadı.")
        lines.append("=" * 60)
        lines.append("")
        return "\n".join(lines)

    def export_alm(
        self,
        filter_text: str = "",
        level: str = "all",
        fmt: str = "zip",
        include_pc_log: bool = False,
    ) -> tuple[str, str, bytes, dict[str, Any]]:
        matched = self._filter_entries(filter_text=filter_text, level=level)
        total_matched = len(matched)
        fmt_key = "txt" if (fmt or "zip").strip().lower() == "txt" else "zip"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        pc_log_bytes = _read_pc_app_log_tail() if include_pc_log else b""

        if fmt_key == "txt":
            max_header = _ensure_windows_utf8_txt(
                self._build_header(filter_text, level, total_matched, total_matched, True).encode("utf-8")
            )
            pc_section = b""
            if pc_log_bytes:
                pc_prefix = "\r\n\r\n=== PC Uygulama Logu (app.log) ===\r\n".encode("utf-8")
                max_pc = min(len(pc_log_bytes), 250_000)
                pc_norm = _ensure_windows_utf8_txt(pc_log_bytes[-max_pc:])[len(UTF8_BOM) :]
                pc_section = pc_prefix + pc_norm
            budget = max(4096, ALM_MAX_BYTES - len(max_header) - len(pc_section) - 128)

            kept_rev: list[bytes] = []
            used = 0
            for line in reversed(matched):
                encoded = (line + "\r\n").encode("utf-8", errors="replace")
                if used + len(encoded) > budget:
                    break
                kept_rev.append(encoded)
                used += len(encoded)

            kept_count = len(kept_rev)
            trimmed = kept_count < total_matched
            header_bytes = self._build_header(filter_text, level, total_matched, kept_count, trimmed).encode("utf-8")
            body = _ensure_windows_utf8_txt(header_bytes + b"".join(reversed(kept_rev)) + pc_section)
            if len(body) > ALM_MAX_BYTES:
                tail_text = body[len(UTF8_BOM) : ALM_MAX_BYTES].decode("utf-8", errors="ignore")
                body = UTF8_BOM + tail_text.encode("utf-8")

            meta = {
                "sizeBytes": len(body),
                "includedLines": kept_count,
                "totalMatched": total_matched,
                "trimmed": trimmed,
            }
            return f"iphone-log-{stamp}.txt", "text/plain; charset=utf-8", body, meta

        def build_zip(keep_count: int, trimmed: bool, include_pc: bool) -> bytes:
            subset = matched[-keep_count:] if keep_count > 0 else []
            header_text = self._build_header(filter_text, level, total_matched, len(subset), trimmed)
            txt_payload = header_text + ("\n".join(subset) + "\n" if subset else "")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
                zf.writestr("iphone-log.txt", _ensure_windows_utf8_txt(txt_payload.encode("utf-8", errors="replace")))
                if include_pc and pc_log_bytes:
                    zf.writestr("pc-app.log", _ensure_windows_utf8_txt(pc_log_bytes))
            return buf.getvalue()

        kept_count = total_matched
        trimmed = False
        zip_bytes = build_zip(kept_count, trimmed=False, include_pc=bool(pc_log_bytes))

        if len(zip_bytes) > ALM_MAX_BYTES and total_matched > 0:
            trimmed = True
            lo, hi = 0, total_matched
            best_count = 0
            best_bytes = build_zip(0, trimmed=True, include_pc=bool(pc_log_bytes))
            while lo <= hi:
                mid = (lo + hi) // 2
                candidate = build_zip(mid, trimmed=True, include_pc=bool(pc_log_bytes))
                if len(candidate) <= ALM_MAX_BYTES:
                    best_count = mid
                    best_bytes = candidate
                    lo = mid + 1
                else:
                    hi = mid - 1
            kept_count = best_count
            zip_bytes = best_bytes

        if len(zip_bytes) > ALM_MAX_BYTES:
            # Aşırı nadir durumda pc-app.log dahil edilmeden tekrar oluştur
            zip_bytes = build_zip(0, trimmed=True, include_pc=False)
            kept_count = 0

        meta = {
            "sizeBytes": len(zip_bytes),
            "includedLines": kept_count,
            "totalMatched": total_matched,
            "trimmed": trimmed,
        }
        return f"iphone-log-{stamp}.zip", "application/zip", zip_bytes, meta


async def _trigger_crash_mover(lockdown) -> None:
    """Bekleyen çökme raporlarını kopyalama alanına taşıması için Apple crashreportmover servisini tetikler."""
    with contextlib.suppress(Exception):
        svc = await asyncio.wait_for(lockdown.start_lockdown_service(CRASH_MOVER_SERVICE), timeout=2.5)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(svc.recvall(4), timeout=1.5)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(svc.close(), timeout=1.5)


async def _scan_crash_directory(afc: AfcService, base_dir: str, out: list[dict[str, Any]]) -> None:
    try:
        names = await asyncio.wait_for(afc.listdir(base_dir), timeout=8.0)
    except Exception:
        return

    for name in names:
        if not name or name.startswith("."):
            continue
        low = name.lower()
        if low.endswith((".tar.gz", ".tgz", ".tmp")):
            continue
        if not low.endswith(CRASH_EXTENSIONS):
            continue
        full_path = posixpath.join(base_dir, name)
        try:
            info = await asyncio.wait_for(afc.stat(full_path), timeout=4.0)
        except Exception:
            continue
        if info.get("st_ifmt") != "S_IFREG":
            continue
        mtime = info.get("st_mtime")
        mtime_ts = mtime.timestamp() if isinstance(mtime, datetime) else 0.0
        mtime_str = mtime.strftime("%Y-%m-%d %H:%M:%S") if isinstance(mtime, datetime) else "-"
        out.append(
            {
                "path": full_path,
                "name": name,
                "size": int(info.get("st_size") or 0),
                "mtime": mtime_str,
                "mtimeTs": mtime_ts,
            }
        )


async def list_crash_reports(udid: str, limit: int = 40) -> dict[str, Any]:
    """iPhone üzerindeki çökme (.ips / .crash) raporlarını iTunes usbmuxd üzerinden listeler."""
    if not udid or not udid.strip():
        return {"ok": False, "reports": [], "error": "Önce bir iPhone seçin."}
    if not await asyncio.to_thread(check_usbmux_port):
        return {
            "ok": False,
            "reports": [],
            "error": "iTunes Apple Mobile Device Service (127.0.0.1:27015) bulunamadı.",
        }

    lockdown = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
            timeout=8.0,
        )
        await _trigger_crash_mover(lockdown)
        reports: list[dict[str, Any]] = []
        async with AfcService(lockdown, service_name=CRASH_COPY_SERVICE) as afc:
            await _scan_crash_directory(afc, "/", reports)
            await _scan_crash_directory(afc, "/Retired", reports)

        reports.sort(key=lambda item: item["mtimeTs"], reverse=True)
        trimmed_reports = [
            {"path": r["path"], "name": r["name"], "size": r["size"], "mtime": r["mtime"]}
            for r in reports[: max(1, min(int(limit), 100))]
        ]
        return {"ok": True, "reports": trimmed_reports, "error": None}
    except Exception as err:
        _, message = _translate_device_error(err)
        return {"ok": False, "reports": [], "error": message}
    finally:
        await _close_lockdown(lockdown)


def _truncate_crash_bytes_for_zip(raw: bytes, max_zip_bytes: int, archive_name: str, summary_text: str) -> bytes:
    """Tek bir dosya ZIP içinde bile boyut sınırını aşarsa baş+son kısmını koruyarak kısaltır."""
    marker = "\n\n... [Dosya boyutu sınırı için orta bölüm kısaltıldı] ...\n\n".encode("utf-8")

    def build_with(half_bytes: int) -> bytes:
        snippet = raw[:half_bytes] + marker + raw[-half_bytes:] if half_bytes > 0 else marker
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zf.writestr("OZET.txt", summary_text.encode("utf-8"))
            zf.writestr(archive_name, snippet)
        return buf.getvalue()

    lo, hi = 0, len(raw) // 2
    best = build_with(0)
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = build_with(mid)
        if len(candidate) <= max_zip_bytes:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


async def export_crash_reports_alm(udid: str, report_path: str = "") -> tuple[str, str, bytes, dict[str, Any]]:
    """Seçili veya en yeni çökme raporlarını ALM < 3 MB uyumlu ZIP arşivi olarak indirir."""
    if not udid or not udid.strip():
        raise ValueError("Önce bir iPhone seçin.")
    if not await asyncio.to_thread(check_usbmux_port):
        raise ConnectionFailedToUsbmuxdError()

    clean_req = (report_path or "").strip()
    if clean_req:
        if not clean_req.startswith("/"):
            clean_req = "/" + clean_req
        parts = [p for p in clean_req.split("/") if p]
        if any(p in (".", "..") for p in parts):
            raise ValueError("Geçersiz çökme raporu yolu.")
        clean_req = "/" + "/".join(parts)

    lockdown = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
            timeout=8.0,
        )
        vals = getattr(lockdown, "all_values", {}) or {}
        device_name = str(vals.get("DeviceName") or udid)
        await _trigger_crash_mover(lockdown)

        downloaded: list[tuple[str, bytes, str]] = []
        async with AfcService(lockdown, service_name=CRASH_COPY_SERVICE) as afc:
            if clean_req:
                info = await asyncio.wait_for(afc.stat(clean_req), timeout=4.0)
                if int(info.get("st_size") or 0) > 25 * 1024 * 1024:
                    raise ValueError("Seçilen dosya çok büyük (> 25 MB).")
                raw = await asyncio.wait_for(afc.get_file_contents(clean_req), timeout=20.0)
                mtime = info.get("st_mtime")
                mtime_str = mtime.strftime("%Y-%m-%d %H:%M:%S") if isinstance(mtime, datetime) else "-"
                downloaded.append((posixpath.basename(clean_req), raw, mtime_str))
            else:
                candidates: list[dict[str, Any]] = []
                await _scan_crash_directory(afc, "/", candidates)
                await _scan_crash_directory(afc, "/Retired", candidates)
                candidates.sort(key=lambda item: item["mtimeTs"], reverse=True)
                for cand in candidates[:12]:
                    if cand["size"] > 25 * 1024 * 1024:
                        continue
                    try:
                        raw = await asyncio.wait_for(afc.get_file_contents(cand["path"]), timeout=15.0)
                        downloaded.append((cand["name"], raw, cand["mtime"]))
                    except Exception as read_err:
                        log.info("Çökme raporu okunamadı (%s): %s", cand["path"], read_err)

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        if not downloaded:
            empty_note = (
                "=== iPhone USB Yansıtıcı — Çökme Raporu Özeti ===\n"
                f"Tarih: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"Cihaz: {device_name} ({udid})\n\n"
                "Cihazda yeni .ips / .crash raporu bulunamadı.\n"
            )
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
                zf.writestr("OZET.txt", empty_note.encode("utf-8"))
            zip_bytes = buf.getvalue()
            return (
                f"iphone-crash-{stamp}.zip",
                "application/zip",
                zip_bytes,
                {"sizeBytes": len(zip_bytes), "includedCount": 0, "trimmed": False},
            )

        included_items: list[tuple[str, bytes, str]] = []
        trimmed = False

        def pack_items(items: list[tuple[str, bytes, str]], was_trimmed: bool) -> bytes:
            lines = [
                "=== iPhone USB Yansıtıcı — Çökme Raporları ===",
                f"Oluşturulma: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"Cihaz: {device_name} ({udid})",
                f"Dahil Edilen Rapor Sayısı: {len(items)}",
            ]
            if was_trimmed:
                lines.append("Not: Dosya boyutu sınırı nedeniyle yalnızca sığan en yeni raporlar dahil edildi.")
            lines.append("")
            for fname, data, mtime_str in items:
                lines.append(f"- {fname} ({len(data)} bayt, {mtime_str})")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
                zf.writestr("OZET.txt", "\n".join(lines).encode("utf-8"))
                used_names: set[str] = {"OZET.txt"}
                for idx, (fname, data, _) in enumerate(items, start=1):
                    safe_name = fname
                    if safe_name in used_names:
                        safe_name = f"{idx}_{fname}"
                    used_names.add(safe_name)
                    zf.writestr(safe_name, data)
            return buf.getvalue()

        for item in downloaded:
            trial = included_items + [item]
            trial_zip = pack_items(trial, was_trimmed=(len(trial) < len(downloaded)))
            if len(trial_zip) <= ALM_MAX_BYTES:
                included_items = trial
            else:
                trimmed = True
                break

        if not included_items:
            trimmed = True
            first_name, first_raw, first_mtime = downloaded[0]
            summary = (
                "=== iPhone USB Yansıtıcı — Çökme Raporları ===\n"
                f"Tarih: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"Cihaz: {device_name} ({udid})\n"
                f"Not: {first_name} ({first_mtime}) tek başına boyut sınırını aştığı için baş ve son kısımları korunarak kısaltıldı.\n"
            )
            zip_bytes = _truncate_crash_bytes_for_zip(first_raw, ALM_MAX_BYTES, first_name, summary)
            included_count = 1
        else:
            if len(included_items) < len(downloaded):
                trimmed = True
            zip_bytes = pack_items(included_items, was_trimmed=trimmed)
            included_count = len(included_items)

        return (
            f"iphone-crash-{stamp}.zip",
            "application/zip",
            zip_bytes,
            {"sizeBytes": len(zip_bytes), "includedCount": included_count, "trimmed": trimmed},
        )
    finally:
        await _close_lockdown(lockdown)


def _guess_content_type(filename: str) -> str:
    low = filename.lower()
    if low.endswith((".txt", ".log", ".ips", ".crash", ".md", ".rtf")):
        return "text/plain; charset=utf-8"
    if low.endswith((".json", ".har")):
        return "application/json; charset=utf-8"
    if low.endswith(".zip"):
        return "application/zip"
    if low.endswith((".xml", ".plist")):
        return "application/xml; charset=utf-8"
    if low.endswith((".html", ".htm")):
        return "text/html; charset=utf-8"
    if low.endswith(".csv"):
        return "text/csv; charset=utf-8"
    if low.endswith(".pdf"):
        return "application/pdf"
    return "application/octet-stream"


def _sanitize_device_path(file_path: str) -> str:
    clean = (file_path or "").strip()
    if not clean:
        raise ValueError("Dosya yolu boş.")
    if not clean.startswith("/"):
        clean = "/" + clean
    parts = [p for p in clean.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError("Geçersiz dosya yolu.")
    return "/" + "/".join(parts)


def _is_shake_log_candidate(path: str, name: str) -> bool:
    """Sadece .txt ve .log uzantılı dosyaları kabul eder (.html/.plist/.db dosyalarını dışlar)."""
    return (name or "").lower().endswith(SHAKE_LOG_EXTENSIONS)


def _extract_valid_mtime(info: dict[str, Any]) -> Optional[datetime]:
    for key in ("st_mtime", "st_birthtime"):
        val = info.get(key)
        if isinstance(val, datetime) and val.year >= 2001:
            return val
    return None


async def list_installed_apps(udid: str) -> dict[str, Any]:
    """iPhone üzerinde yüklü kullanıcı uygulamalarını (Bundle ID ve Dosya Paylaşımı bilgisiyle) listeler."""
    if not udid or not udid.strip():
        return {"ok": False, "apps": [], "error": "Önce bir iPhone seçin."}
    if not await asyncio.to_thread(check_usbmux_port):
        return {
            "ok": False,
            "apps": [],
            "error": "iTunes Apple Mobile Device Service (127.0.0.1:27015) bulunamadı.",
        }

    lockdown = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
            timeout=8.0,
        )
        async with InstallationProxyService(lockdown) as proxy:
            raw_apps = await asyncio.wait_for(proxy.get_apps(application_type="User"), timeout=15.0)

        apps: list[dict[str, Any]] = []
        for bundle_id, info in (raw_apps or {}).items():
            info_dict = info if isinstance(info, dict) else {}
            name = str(
                info_dict.get("CFBundleDisplayName")
                or info_dict.get("CFBundleName")
                or bundle_id
            )
            version = str(
                info_dict.get("CFBundleShortVersionString")
                or info_dict.get("CFBundleVersion")
                or ""
            )
            file_sharing = bool(
                info_dict.get("UIFileSharingEnabled")
                or info_dict.get("LSSupportsOpeningDocumentsInPlace")
            )
            apps.append(
                {
                    "bundleId": str(bundle_id),
                    "name": name,
                    "version": version,
                    "fileSharing": file_sharing,
                }
            )
        apps.sort(key=lambda a: (not a["fileSharing"], a["name"].lower(), a["bundleId"].lower()))
        return {"ok": True, "apps": apps, "error": None}
    except Exception as err:
        _, message = _translate_device_error(err)
        return {"ok": False, "apps": [], "error": message}
    finally:
        await _close_lockdown(lockdown)


async def _open_house_arrest(lockdown, bundle_id: str) -> tuple[HouseArrestService, str]:
    bid = (bundle_id or "").strip()
    if not bid:
        raise ValueError("Uygulama Bundle ID boş.")
    try:
        svc = await asyncio.wait_for(HouseArrestService.create(lockdown, bid, documents_only=False), timeout=8.0)
        return svc, "container"
    except Exception:
        pass
    try:
        svc = await asyncio.wait_for(HouseArrestService.create(lockdown, bid, documents_only=True), timeout=8.0)
        return svc, "documents"
    except Exception as err:
        raise PermissionError(
            "Bu uygulamanın klasörüne USB erişimi kapalı (App Store / Release derlemesi ve Dosya Paylaşımı kapalı). "
            "Shake Log ekranında 'Kopyala' yapıp 'iPhone Panosundan Al' butonunu veya "
            "'Paylaş -> Dosyalara Kaydet' ardından 'Otomatik Tara'yı kullanabilirsiniz."
        ) from err


async def _walk_afc_files(
    afc: AfcService,
    root_dirs: list[str],
    *,
    max_depth: int = 4,
    max_entries: int = 1200,
    only_logs: bool = True,
) -> list[dict[str, Any]]:
    queue: deque[tuple[str, int]] = deque((r, 0) for r in root_dirs)
    visited: set[str] = set()
    collected: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    inspected = 0

    while queue and inspected < max_entries:
        cur_dir, depth = queue.popleft()
        if cur_dir in visited:
            continue
        visited.add(cur_dir)
        try:
            names = await asyncio.wait_for(afc.listdir(cur_dir), timeout=5.0)
        except Exception:
            continue

        for name in names:
            if inspected >= max_entries:
                break
            if not name or name.startswith("."):
                continue
            full_path = posixpath.join(cur_dir, name)
            if full_path in seen_files:
                continue
            inspected += 1
            try:
                info = await asyncio.wait_for(afc.stat(full_path), timeout=3.0)
            except Exception:
                continue
            ifmt = info.get("st_ifmt")
            if ifmt == "S_IFDIR":
                if depth < max_depth and name not in SKIP_WALK_DIRS:
                    queue.append((full_path, depth + 1))
            elif ifmt == "S_IFREG":
                if only_logs and not _is_shake_log_candidate(full_path, name):
                    continue
                seen_files.add(full_path)
                mtime = _extract_valid_mtime(info)
                mtime_ts = mtime.timestamp() if mtime is not None else 0.0
                mtime_str = mtime.strftime("%Y-%m-%d %H:%M:%S") if mtime is not None else "-"
                mtime_display = mtime.strftime("%d.%m.%Y %H:%M:%S") if mtime is not None else "Tarih yok"
                mtime_stamp = mtime.strftime("%Y-%m-%d_%H-%M-%S") if mtime is not None else ""
                collected.append(
                    {
                        "path": full_path,
                        "name": name,
                        "size": int(info.get("st_size") or 0),
                        "mtime": mtime_str,
                        "mtimeDisplay": mtime_display,
                        "mtimeStamp": mtime_stamp,
                        "mtimeTs": mtime_ts,
                    }
                )

    collected.sort(key=lambda x: x["mtimeTs"], reverse=True)
    return collected


async def list_app_files(
    udid: str,
    bundle_id: str,
    only_logs: bool = True,
    limit: int = 80,
) -> dict[str, Any]:
    """Seçili uygulamanın sandbox/Documents klasöründeki log veya dosyaları listeler."""
    if not udid or not udid.strip():
        return {"ok": False, "files": [], "error": "Önce bir iPhone seçin."}
    if not bundle_id or not bundle_id.strip():
        return {"ok": False, "files": [], "error": "Önce bir uygulama seçin."}
    if not await asyncio.to_thread(check_usbmux_port):
        return {
            "ok": False,
            "files": [],
            "error": "iTunes Apple Mobile Device Service (127.0.0.1:27015) bulunamadı.",
        }

    lockdown = None
    house_arrest = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
            timeout=8.0,
        )
        house_arrest, mode = await _open_house_arrest(lockdown, bundle_id.strip())
        roots = ["/Documents", "/Library/Logs", "/Library/Caches", "/tmp", "/"] if mode == "container" else ["/Documents", "/"]
        raw_files = await _walk_afc_files(house_arrest, roots, max_depth=4, max_entries=1200, only_logs=only_logs)
        files = [
            {
                "sourceType": "app",
                "bundleId": bundle_id.strip(),
                "sourceLabel": bundle_id.strip(),
                "path": f["path"],
                "name": f["name"],
                "size": f["size"],
                "mtime": f["mtime"],
                "mtimeDisplay": f["mtimeDisplay"],
                "mtimeStamp": f["mtimeStamp"],
                "mtimeTs": f["mtimeTs"],
            }
            for f in raw_files[: max(1, min(int(limit), 200))]
        ]
        return {"ok": True, "mode": mode, "bundleId": bundle_id.strip(), "files": files, "error": None}
    except PermissionError as perm_err:
        return {"ok": False, "files": [], "error": str(perm_err)}
    except Exception as err:
        _, message = _translate_device_error(err)
        return {"ok": False, "files": [], "error": message}
    finally:
        if house_arrest is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(house_arrest.close(), timeout=2.0)
        await _close_lockdown(lockdown)


async def scan_recent_shake_logs(
    udid: str,
    bundle_id: str = "",
    only_logs: bool = True,
    limit: int = 60,
) -> dict[str, Any]:
    """Paylaşımlı uygulama Documents klasörlerini ve iPhone Downloads alanını tarayıp en yeni log dosyalarını döndürür."""
    if not udid or not udid.strip():
        return {"ok": False, "files": [], "warnings": [], "error": "Önce bir iPhone seçin."}
    if not await asyncio.to_thread(check_usbmux_port):
        return {
            "ok": False,
            "files": [],
            "warnings": [],
            "error": "iTunes Apple Mobile Device Service (127.0.0.1:27015) bulunamadı.",
        }

    lockdown = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
            timeout=8.0,
        )
        all_files: list[dict[str, Any]] = []
        warnings: list[str] = []
        scanned_bids: set[str] = set()
        req_bid = (bundle_id or "").strip()

        if req_bid:
            scanned_bids.add(req_bid)
            ha = None
            try:
                ha, mode = await _open_house_arrest(lockdown, req_bid)
                roots = ["/Documents", "/Library/Logs", "/Library/Caches", "/tmp", "/"] if mode == "container" else ["/Documents", "/"]
                found = await _walk_afc_files(ha, roots, max_depth=4, max_entries=800, only_logs=only_logs)
                for f in found:
                    f.update({"sourceType": "app", "bundleId": req_bid, "sourceLabel": req_bid})
                    all_files.append(f)
            except Exception as err:
                warnings.append(str(err))
            finally:
                if ha is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(ha.close(), timeout=2.0)

        # Dosya paylaşımı açık kullanıcı uygulamalarının Documents klasörlerini tara
        try:
            async with InstallationProxyService(lockdown) as proxy:
                raw_apps = await asyncio.wait_for(proxy.get_apps(application_type="User"), timeout=12.0)
            sharing_apps: list[tuple[str, str]] = []
            for bid, info in (raw_apps or {}).items():
                if bid in scanned_bids:
                    continue
                d = info if isinstance(info, dict) else {}
                if d.get("UIFileSharingEnabled") or d.get("LSSupportsOpeningDocumentsInPlace"):
                    app_name = str(d.get("CFBundleDisplayName") or d.get("CFBundleName") or bid)
                    sharing_apps.append((str(bid), app_name))
            for bid, app_name in sharing_apps[:15]:
                ha_doc = None
                try:
                    ha_doc = await asyncio.wait_for(HouseArrestService.create(lockdown, bid, documents_only=True), timeout=5.0)
                    found = await _walk_afc_files(ha_doc, ["/Documents", "/"], max_depth=3, max_entries=250, only_logs=only_logs)
                    for f in found:
                        f.update({"sourceType": "app", "bundleId": bid, "sourceLabel": f"{app_name} ({bid})"})
                        all_files.append(f)
                except Exception:
                    pass
                finally:
                    if ha_doc is not None:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(ha_doc.close(), timeout=2.0)
        except Exception as err:
            log.info("Paylaşımlı uygulama taraması atlandı: %s", err)

        # Standart medya/AFC Downloads alanını tara
        try:
            async with AfcService(lockdown) as afc:
                found_media = await _walk_afc_files(
                    afc,
                    ["/Downloads", "/PublicStaging"],
                    max_depth=3,
                    max_entries=250,
                    only_logs=only_logs,
                )
                for f in found_media:
                    f.update({"sourceType": "media", "bundleId": "", "sourceLabel": "iPhone Dosyalar / Downloads"})
                    all_files.append(f)
        except Exception as err:
            log.info("Downloads taraması atlandı: %s", err)

        all_files.sort(key=lambda x: x["mtimeTs"], reverse=True)
        return {
            "ok": True,
            "files": all_files[: max(1, min(int(limit), 200))],
            "warnings": warnings,
            "error": None,
        }
    except Exception as err:
        _, message = _translate_device_error(err)
        return {"ok": False, "files": [], "warnings": [], "error": message}
    finally:
        await _close_lockdown(lockdown)


def _ensure_windows_utf8_txt(raw: bytes) -> bytes:
    """Metni Windows Not Defteri'nin UTF-16 LE sanıp Çince göstermemesi için UTF-8 BOM + CRLF olarak kodlar."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    text = text.lstrip("\ufeff")
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    return UTF8_BOM + text.encode("utf-8", errors="replace")


def _pack_file_bytes_for_alm(
    filename: str,
    raw: bytes,
    prefer_zip: bool = False,
) -> tuple[str, str, bytes, dict[str, Any]]:
    """Herhangi bir dosyayı kesinlikle ALM_MAX_BYTES (2.75 MB) altında olacak şekilde paketler."""
    safe_name = posixpath.basename(filename or "shake-log.txt") or "shake-log.txt"
    if safe_name.lower().endswith((".txt", ".log")) and (
        raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" not in raw[:4096]
    ):
        raw = _ensure_windows_utf8_txt(raw)
    orig_size = len(raw)

    if not prefer_zip and orig_size <= ALM_MAX_BYTES:
        return (
            safe_name,
            _guess_content_type(safe_name),
            raw,
            {"sizeBytes": orig_size, "originalBytes": orig_size, "trimmed": False, "compressed": False},
        )

    # Eğer zaten ZIP dosyasıysa ve sınırdan büyükse içindeki dosyaları yeniden sıkıştır/kırp
    if raw.startswith(b"PK\x03\x04"):
        if orig_size <= ALM_MAX_BYTES:
            return (
                safe_name,
                "application/zip",
                raw,
                {"sizeBytes": orig_size, "originalBytes": orig_size, "trimmed": False, "compressed": True},
            )
        try:
            with zipfile.ZipFile(io.BytesIO(raw), "r") as src_zf:
                entries = [info for info in src_zf.infolist() if not info.is_dir()]
                # En küçük / metin üyeleri önce sığdır
                entries.sort(key=lambda inf: (not inf.filename.lower().endswith(TEXT_LIKE_EXTENSIONS), inf.file_size))
                chosen: list[tuple[str, bytes]] = []

                def build_repack(items: list[tuple[str, bytes]]) -> bytes:
                    out = io.BytesIO()
                    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as dst_zf:
                        for nm, dt in items:
                            dst_zf.writestr(nm, dt)
                    return out.getvalue()

                for inf in entries:
                    if inf.file_size > 40 * 1024 * 1024:
                        continue
                    data = src_zf.read(inf.filename)
                    trial = chosen + [(inf.filename, data)]
                    if len(build_repack(trial)) <= ALM_MAX_BYTES:
                        chosen = trial
                if chosen:
                    repacked = build_repack(chosen)
                    return (
                        safe_name,
                        "application/zip",
                        repacked,
                        {
                            "sizeBytes": len(repacked),
                            "originalBytes": orig_size,
                            "trimmed": len(chosen) < len(entries),
                            "compressed": True,
                        },
                    )
                if entries:
                    first_inf = entries[0]
                    first_bytes = src_zf.read(first_inf.filename)
                    summary = (
                        f"=== Arşiv Özeti ===\n"
                        f"Orijinal Arşiv: {safe_name} ({orig_size} bayt)\n"
                        f"Kısaltılan Dosya: {first_inf.filename}\n"
                    )
                    repacked = _truncate_crash_bytes_for_zip(
                        first_bytes, ALM_MAX_BYTES, posixpath.basename(first_inf.filename), summary
                    )
                    return (
                        safe_name,
                        "application/zip",
                        repacked,
                        {"sizeBytes": len(repacked), "originalBytes": orig_size, "trimmed": True, "compressed": True},
                    )
        except Exception:
            pass

    stem, _ = posixpath.splitext(safe_name)
    zip_name = f"{stem}.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr(safe_name, raw)
    zip_bytes = buf.getvalue()
    if len(zip_bytes) <= ALM_MAX_BYTES:
        return (
            zip_name,
            "application/zip",
            zip_bytes,
            {"sizeBytes": len(zip_bytes), "originalBytes": orig_size, "trimmed": False, "compressed": True},
        )

    summary = (
        f"=== Shake Log Paketi ===\n"
        f"Dosya: {safe_name} (Orijinal boyut: {orig_size} bayt)\n"
        f"Not: Dosya boyut sınırını aştığı için baş ve son kısmı korunarak kısaltıldı.\n"
    )
    trimmed_zip = _truncate_crash_bytes_for_zip(raw, ALM_MAX_BYTES, safe_name, summary)
    return (
        zip_name,
        "application/zip",
        trimmed_zip,
        {"sizeBytes": len(trimmed_zip), "originalBytes": orig_size, "trimmed": True, "compressed": True},
    )


def export_text_alm(text: str, prefix: str = "shake-log-pano", fmt: str = "txt") -> tuple[str, str, bytes, dict[str, Any]]:
    """Metin içeriğini tarih-saat damgalı UTF-8 BOM + CRLF .txt (veya istenirse .zip) olarak dışa aktarır."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    fmt_key = "zip" if (fmt or "txt").strip().lower() == "zip" else "txt"
    raw = _ensure_windows_utf8_txt((text or "").encode("utf-8", errors="replace"))

    if fmt_key == "txt":
        if len(raw) <= ALM_MAX_BYTES:
            return (
                f"{prefix}-{stamp}.txt",
                "text/plain; charset=utf-8",
                raw,
                {"sizeBytes": len(raw), "originalBytes": len(raw), "trimmed": False, "compressed": False},
            )
        note = (
            UTF8_BOM
            + "[... Boyut sınırı nedeniyle baş kısım kırpıldı; en güncel son bölüm korundu ...]\r\n\r\n".encode("utf-8")
        )
        keep = max(0, ALM_MAX_BYTES - len(note))
        tail_clean = raw[len(UTF8_BOM) :][-keep:].decode("utf-8", errors="ignore").lstrip("\ufeff").encode("utf-8")
        out = note + tail_clean
        if len(out) > ALM_MAX_BYTES:
            out = UTF8_BOM + out[len(UTF8_BOM) : ALM_MAX_BYTES].decode("utf-8", errors="ignore").encode("utf-8")
        return (
            f"{prefix}-{stamp}.txt",
            "text/plain; charset=utf-8",
            out,
            {"sizeBytes": len(out), "originalBytes": len(raw), "trimmed": True, "compressed": False},
        )

    return _pack_file_bytes_for_alm(f"{prefix}-{stamp}.txt", raw, prefer_zip=True)


async def read_shake_file(
    udid: str,
    source_type: str,
    file_path: str,
    bundle_id: str = "",
) -> tuple[str, bytes, str]:
    """Seçili iPhone uygulama sandbox'ından veya Downloads alanından tek bir dosyayı (ve tarih damgasını) okur."""
    if not udid or not udid.strip():
        raise ValueError("Önce bir iPhone seçin.")
    if not await asyncio.to_thread(check_usbmux_port):
        raise ConnectionFailedToUsbmuxdError()

    clean_path = _sanitize_device_path(file_path)
    src = (source_type or "").strip().lower()
    if src not in ("app", "media"):
        raise ValueError("Geçersiz dosya kaynağı.")

    lockdown = None
    svc = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
            timeout=8.0,
        )
        if src == "app":
            svc, _ = await _open_house_arrest(lockdown, bundle_id)
        else:
            svc = AfcService(lockdown)
            await asyncio.wait_for(svc.__aenter__(), timeout=5.0)

        info = await asyncio.wait_for(svc.stat(clean_path), timeout=4.0)
        if info.get("st_ifmt") != "S_IFREG":
            raise ValueError("Seçilen yol normal bir dosya değil.")
        if int(info.get("st_size") or 0) > 50 * 1024 * 1024:
            raise ValueError("Seçilen dosya çok büyük (> 50 MB).")
        raw = await asyncio.wait_for(svc.get_file_contents(clean_path), timeout=25.0)
        mtime = _extract_valid_mtime(info)
        mtime_stamp = (mtime or datetime.now()).strftime("%Y-%m-%d_%H-%M-%S")
        return posixpath.basename(clean_path), raw, mtime_stamp
    finally:
        if svc is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(svc.close(), timeout=2.0)
        await _close_lockdown(lockdown)


async def preview_shake_file(
    udid: str,
    source_type: str,
    file_path: str,
    bundle_id: str = "",
) -> dict[str, Any]:
    """Seçili Shake Log dosyasının önizlemesini (en fazla 60.000 karakter) döndürür."""
    try:
        name, raw, mtime_stamp = await read_shake_file(udid, source_type, file_path, bundle_id)
        orig_bytes = len(raw)
        max_chars = 60_000
        if raw.startswith(b"PK\x03\x04"):
            lines = [f"ZIP Arşivi: {name} ({orig_bytes} bayt)", "İçindeki dosyalar:"]
            inner_preview = ""
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                infos = [i for i in zf.infolist() if not i.is_dir()]
                for i in infos[:25]:
                    lines.append(f"  - {i.filename} ({i.file_size} bayt)")
                for i in infos:
                    if i.filename.lower().endswith(TEXT_LIKE_EXTENSIONS) and i.file_size <= 10 * 1024 * 1024:
                        inner_raw = zf.read(i.filename)
                        inner_text = inner_raw.decode("utf-8", errors="replace")
                        if len(inner_text) > max_chars:
                            inner_text = "... [uzun dosya sonu gösteriliyor] ...\n" + inner_text[-max_chars:]
                        inner_preview = f"\n--- {i.filename} ---\n{inner_text}"
                        break
            preview_text = "\n".join(lines) + inner_preview
            return {
                "ok": True,
                "name": name,
                "mtimeStamp": mtime_stamp,
                "sizeBytes": orig_bytes,
                "preview": preview_text,
                "truncated": len(preview_text) >= max_chars,
            }

        is_binary = b"\x00" in raw[:4096]
        if is_binary and not name.lower().endswith(TEXT_LIKE_EXTENSIONS):
            return {
                "ok": True,
                "name": name,
                "mtimeStamp": mtime_stamp,
                "sizeBytes": orig_bytes,
                "preview": f"İkili (binary) dosya: {name} ({orig_bytes} bayt). İndir butonuyla bilgisayarınıza kaydedebilirsiniz.",
                "truncated": False,
            }

        text = raw.decode("utf-8", errors="replace")
        truncated = False
        if len(text) > max_chars:
            text = "... [önizleme sınırı: son 60.000 karakter gösteriliyor] ...\n" + text[-max_chars:]
            truncated = True
        return {
            "ok": True,
            "name": name,
            "mtimeStamp": mtime_stamp,
            "sizeBytes": orig_bytes,
            "preview": text,
            "truncated": truncated,
        }
    except Exception as err:
        _, message = _translate_device_error(err)
        return {"ok": False, "error": message}


async def download_shake_file_alm(
    udid: str,
    source_type: str,
    file_path: str,
    bundle_id: str = "",
    prefer_zip: bool = False,
) -> tuple[str, str, bytes, dict[str, Any]]:
    name, raw, mtime_stamp = await read_shake_file(udid, source_type, file_path, bundle_id)
    stamped_name = name
    if mtime_stamp and not (len(name) >= 4 and name[:4].isdigit() and name[:2] in ("19", "20")):
        stamped_name = f"{mtime_stamp}_{name}"
    return _pack_file_bytes_for_alm(stamped_name, raw, prefer_zip=prefer_zip)


async def _pull_text_from_rsd(rsd: Any) -> Optional[str]:
    """Taze bir PasteboardService oturumu açıp metni çeker; EOF durumunda POLICY_MATCH_SOURCE ile bir kez tekrar dener."""
    try:
        async with PasteboardService(rsd) as pb:
            return await asyncio.wait_for(pb.get_text(), timeout=6.0)
    except asyncio.IncompleteReadError as first_eof:
        log.info("PasteboardService.get_text EOF aldı (%s), POLICY_MATCH_SOURCE ile tekrar deneniyor...", first_eof)
        async with PasteboardService(rsd) as pb:
            snap = await asyncio.wait_for(pb.get(data_policy=POLICY_MATCH_SOURCE), timeout=6.0)
            return snapshot_text(snap)


async def pull_iphone_clipboard(udid: str, session: Optional[MirrorSession] = None) -> dict[str, Any]:
    """iPhone panosundaki metni (örn. Shake Log 'Kopyala' çıktısı) USB üzerinden PC'ye çeker."""
    if not udid or not udid.strip():
        return {"ok": False, "message": "Önce bir iPhone seçin."}
    if not await asyncio.to_thread(check_usbmux_port):
        return {"ok": False, "message": "iTunes Apple Mobile Device Service (127.0.0.1:27015) bulunamadı."}

    text: Optional[str] = None
    tunnel: Optional[userspace_tunnel.UserspaceRsdTunnel] = None
    lockdown = None
    try:
        if session is not None and _udid_matches(session.active_udid(), udid) and session.active_rsd() is not None:
            text = await session.get_clipboard_text()
        else:
            lockdown = await asyncio.wait_for(
                create_using_usbmux(serial=udid.strip(), connection_type="USB", autopair=True),
                timeout=8.0,
            )
            await ensure_ddi_mounted(lockdown)
            await _close_lockdown(lockdown)
            lockdown = None

            tunnel = userspace_tunnel.UserspaceRsdTunnel(serial=udid.strip(), autopair=True)
            rsd = await asyncio.wait_for(tunnel.aopen(), timeout=20.0)
            text = await _pull_text_from_rsd(rsd)

        if not text:
            return {
                "ok": True,
                "empty": True,
                "text": "",
                "preview": "",
                "charCount": 0,
                "byteCount": 0,
                "truncatedPreview": False,
                "message": "iPhone panosu şu an boş veya metin içermiyor. Shake Log ekranında 'Kopyala' dedikten sonra tekrar deneyin.",
            }

        byte_count = len(text.encode("utf-8", errors="replace"))
        return {
            "ok": True,
            "empty": False,
            "text": text,
            "preview": text[:60_000],
            "charCount": len(text),
            "byteCount": byte_count,
            "truncatedPreview": len(text) > 60_000,
            "message": f"iPhone panosundan Shake Log alındı ({len(text):,} karakter).".replace(",", "."),
        }
    except asyncio.IncompleteReadError as eof_err:
        log.warning("iPhone pano okuma IncompleteReadError (%s): %s", udid[:8], eof_err)
        return {
            "ok": False,
            "message": (
                "iPhone pano servisi bağlantıyı kapattı (telefon kilitli olabilir veya bu iOS sürümünde/cihazda "
                "USB pano okuma kısıtlı olabilir). Telefonun kilidini açıp tekrar deneyin; yine olmazsa Shake ekranında "
                "'Paylaş -> Dosyalara Kaydet' deyip aşağıdaki 'Log Dosyalarını Tara' bölümünden .txt dosyasını alabilirsiniz."
            ),
        }
    except Exception as err:
        log.warning("iPhone pano okuma hatası (%s): %s", udid[:8], err)
        _, message = _translate_device_error(err)
        return {"ok": False, "message": message}
    finally:
        await _close_lockdown(lockdown)
        if tunnel is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(tunnel.aclose(), timeout=4.0)
