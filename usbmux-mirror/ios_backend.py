"""iTunes usbmuxd (127.0.0.1:27015) tabanlı, libusb0/UsbDk ve Admin gerektirmeyen iOS yansıtma backend'i."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass, asdict
from datetime import datetime
import io
import ipaddress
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

try:
    import ifaddr as _ifaddr
except Exception:
    _ifaddr = None

try:
    from PIL import Image as _PilImage
except Exception:
    _PilImage = None

import requests
import urllib3

import pymobiledevice3.remote.tunnel_service as _tunnel_service
_tunnel_service.USE_USERSPACE_TUNNEL = True


def _install_srptools_compat_patch() -> None:
    """pymobiledevice3 11.3.1 ile srptools 1.x arasındaki SRPServerSession imza/kanıt uyumsuzluğunu giderir."""
    base_cls = getattr(_tunnel_service, "SRPServerSession", None)
    if base_cls is None or getattr(base_cls, "_usbmux_mirror_compat", False):
        return

    class _CompatSRPServerSession(base_cls):  # type: ignore[misc, valid-type]
        _usbmux_mirror_compat = True

        def __init__(
            self,
            srp_context: Any,
            password_verifier: Any = "",
            private: Any = "",
        ) -> None:
            super().__init__(srp_context, password_verifier=password_verifier, private=private)

        def verify_proof(self, key_proof: Any, *, base64: bool = False) -> bool:
            if super().verify_proof(key_proof, base64=base64):
                return True
            if isinstance(key_proof, bytes):
                try:
                    return super().verify_proof(key_proof.decode("ascii"), base64=base64)
                except Exception:
                    return False
            return False

    _tunnel_service.SRPServerSession = _CompatSRPServerSession


_install_srptools_compat_patch()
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
from pymobiledevice3 import bonjour as _bonjour
from pymobiledevice3.lockdown import create_using_tcp, create_using_usbmux
from pymobiledevice3.osu.os_utils import get_os_utils as _get_os_utils
from pymobiledevice3.pair_records import (
    create_pairing_records_cache_folder,
    get_preferred_pair_record,
    iter_remote_pair_records,
)
from pymobiledevice3.remote import userspace_tunnel
from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
from pymobiledevice3.remote.core_device.display_service import DisplayService
from pymobiledevice3.remote.core_device.screen_stream import (
    _HEVC_NAL_PPS,
    _HEVC_NAL_SPS,
    _HEVC_NAL_VPS,
    _is_key_nal,
    depacketize_hevc,
    hevc_codec_string_from_sps,
    hevc_decoder_configuration_record,
    open_media_receiver,
)
from pymobiledevice3.remote.core_device.hid_service import (
    DIGITIZER_SURFACE_MAIN_TOUCHSCREEN,
    HID_BUTTON_STATE_DOWN,
    HID_BUTTON_STATE_UP,
    IndigoHIDService,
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


def _udid_key(value: str) -> str:
    return (value or "").replace("-", "").lower()


def _group_mux_devices(raw_devices: list[Any]) -> list[tuple[str, set[str]]]:
    """usbmuxd listesini seri numarasına göre gruplar: aynı iPhone hem USB hem Wi-Fi (Network) görünebilir."""
    grouped: dict[str, tuple[str, set[str]]] = {}
    order: list[str] = []
    for dev in raw_devices:
        conn_type = str(getattr(dev, "connection_type", "") or "")
        if conn_type not in ("USB", "Network"):
            continue
        serial = str(getattr(dev, "serial", "") or "")
        if not serial:
            continue
        key = _udid_key(serial)
        if key not in grouped:
            grouped[key] = (serial, set())
            order.append(key)
        grouped[key][1].add(conn_type)
    return [grouped[k] for k in order]


async def resolve_connection_type(udid: str) -> Optional[str]:
    """Seçili iPhone için en iyi taşıyıcıyı döndürür: USB varsa 'USB', yoksa 'Network' (Wi-Fi), hiçbiri yoksa None."""
    try:
        raw = await asyncio.wait_for(list_devices(), timeout=4.0)
    except Exception:
        return None
    found: Optional[str] = None
    for dev in raw:
        if not _udid_matches(str(getattr(dev, "serial", "") or ""), udid):
            continue
        conn_type = str(getattr(dev, "connection_type", "") or "")
        if conn_type == "USB":
            return "USB"
        if conn_type == "Network":
            found = "Network"
    return found


_wifi_enabled_udids: set[str] = set()


async def _ensure_wifi_connections_enabled(lockdown, udid_key: str) -> Optional[bool]:
    """USB ile bağlı ve eşleşmiş iPhone'da 'Wi-Fi üzerinden bağlantı' (EnableWifiConnections) ayarını açar.

    Bu ayar kapalıyken iTunes servisi telefonu kablo çıkınca Wi-Fi üzerinden göremez.
    """
    if udid_key in _wifi_enabled_udids:
        return True
    try:
        enabled = await asyncio.wait_for(lockdown.get_enable_wifi_connections(), timeout=3.0)
        if not enabled:
            await asyncio.wait_for(lockdown.set_enable_wifi_connections(True), timeout=3.0)
            log.info("iPhone'da Wi-Fi bağlantısı açıldı (%s)", udid_key[:8])
        _wifi_enabled_udids.add(udid_key)
        return True
    except Exception as err:
        log.info("Wi-Fi bağlantı ayarı okunamadı/açılamadı (%s): %s", udid_key[:8], err)
        return None


_wifi_tcp_hosts: dict[str, str] = {}
_wifi_ip_to_udid: dict[str, str] = {}
_wifi_hosts_loaded: bool = False
_last_subnet_scan_at: float = 0.0
_SUBNET_SCAN_COOLDOWN: float = 12.0


def _get_wifi_hosts_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "iPhoneUsbmuxMirror" / "wifi_hosts.json"


def _load_wifi_hosts_once() -> None:
    global _wifi_hosts_loaded
    if _wifi_hosts_loaded:
        return
    _wifi_hosts_loaded = True
    path = _get_wifi_hosts_path()
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        for k, val in raw.items():
            if not isinstance(val, dict):
                continue
            udid = str(val.get("udid") or "").strip()
            ip = str(val.get("ip") or "").strip()
            if udid and ip:
                _wifi_tcp_hosts[_udid_key(udid) or str(k)] = ip
                _wifi_ip_to_udid[ip] = udid
    except Exception:
        pass


def _save_wifi_host(udid: str, ip: str) -> None:
    ukey = _udid_key(udid)
    if not ukey or not ip:
        return
    changed = _wifi_tcp_hosts.get(ukey) != ip or _wifi_ip_to_udid.get(ip) != udid
    _wifi_tcp_hosts[ukey] = ip
    _wifi_ip_to_udid[ip] = udid
    if not changed:
        return
    try:
        path = _get_wifi_hosts_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, dict[str, str]] = {}
        if path.is_file():
            with contextlib.suppress(Exception):
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
        existing[ukey] = {"udid": udid, "ip": ip}
        path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


async def _scan_local_lockdown_ips(timeout: float = 0.45) -> list[str]:
    """mDNS yanıt vermediğinde yerel /24 IPv4 alt ağlarında açık 62078 (lockdownd) portlarını hızlıca tarar."""
    if _ifaddr is None:
        return []
    try:
        adapters = await asyncio.to_thread(_ifaddr.get_adapters)
    except Exception:
        return []

    local_ips: set[str] = set()
    subnets: list[ipaddress.IPv4Network] = []
    seen_nets: set[str] = set()
    for ad in adapters:
        for ip_info in getattr(ad, "ips", []) or []:
            if not getattr(ip_info, "is_IPv4", False):
                continue
            ip_str = str(getattr(ip_info, "ip", "") or "")
            if not ip_str or ip_str.startswith("127.") or ip_str.startswith("169.254."):
                continue
            local_ips.add(ip_str)
            try:
                net = ipaddress.IPv4Network(f"{ip_str}/24", strict=False)
            except ValueError:
                continue
            net_key = str(net)
            if net_key not in seen_nets:
                seen_nets.add(net_key)
                subnets.append(net)

    if not subnets:
        return []

    candidate_hosts: list[str] = []
    for net in subnets[:2]:
        for host in net.hosts():
            h = str(host)
            if h not in local_ips:
                candidate_hosts.append(h)

    sem = asyncio.Semaphore(128)

    async def _probe_port(host_ip: str) -> Optional[str]:
        async with sem:
            writer = None
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host_ip, 62078),
                    timeout=timeout,
                )
                return host_ip
            except Exception:
                return None
            finally:
                if writer is not None:
                    with contextlib.suppress(Exception):
                        writer.close()
                        await asyncio.wait_for(writer.wait_closed(), timeout=0.3)

    results = await asyncio.gather(*(_probe_port(h) for h in candidate_hosts), return_exceptions=True)
    return [r for r in results if isinstance(r, str)]


def _iter_local_pair_records() -> list[tuple[str, dict[str, Any]]]:
    """Bilgisayarda kayıtlı iTunes / pymobiledevice3 eşleştirme kayıtlarını döndürür."""
    folders: list[Path] = []
    with contextlib.suppress(Exception):
        folders.append(Path(_get_os_utils().pair_record_path))
    with contextlib.suppress(Exception):
        folders.append(create_pairing_records_cache_folder(None))

    records: list[tuple[str, dict[str, Any]]] = []
    seen_keys: set[str] = set()
    for folder in folders:
        if not folder.is_dir():
            continue
        for plist_path in folder.glob("*.plist"):
            stem = plist_path.stem
            if stem.lower() == "systemconfiguration" or stem.lower().startswith("remote_"):
                continue
            key = _udid_key(stem)
            if not key or key in seen_keys:
                continue
            try:
                data = plistlib.loads(plist_path.read_bytes())
            except Exception:
                continue
            if not isinstance(data, dict) or not data.get("HostID"):
                continue
            if not (data.get("DeviceCertificate") or data.get("HostPrivateKey")):
                continue
            seen_keys.add(key)
            records.append((stem, data))
    return records


async def _find_pair_record(udid: str) -> Optional[dict[str, Any]]:
    cache = create_pairing_records_cache_folder(None)
    with contextlib.suppress(Exception):
        rec = await get_preferred_pair_record(udid, cache)
        if isinstance(rec, dict):
            return rec
    target_key = _udid_key(udid)
    for stem, data in await asyncio.to_thread(_iter_local_pair_records):
        if _udid_key(stem) == target_key:
            return data
    return None


def _pick_preferred_mobdev2_ips(addresses: list[Any]) -> list[str]:
    """mDNS adreslerini önceliklendirir: önce IPv4, sonra küresel IPv6, en son link-local IPv6."""
    ipv4s: list[str] = []
    ipv6_global: list[str] = []
    ipv6_link: list[str] = []
    seen: set[str] = set()
    for addr in addresses or []:
        ip_str = str(getattr(addr, "ip", "") or "").strip()
        if not ip_str:
            continue
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if ip_obj.is_loopback:
            continue
        if isinstance(ip_obj, ipaddress.IPv4Address):
            if ip_obj.is_link_local:
                continue
            if ip_str not in seen:
                seen.add(ip_str)
                ipv4s.append(ip_str)
        else:
            if ip_obj.is_link_local:
                full = str(getattr(addr, "full_ip", ip_str) or ip_str)
                if full not in seen:
                    seen.add(full)
                    ipv6_link.append(full)
            elif ip_str not in seen:
                seen.add(ip_str)
                ipv6_global.append(ip_str)
    return ipv4s + ipv6_global + ipv6_link


def _extract_instance_mac(instance_name: str) -> str:
    if "@" not in (instance_name or ""):
        return ""
    return instance_name.split("@", 1)[0].strip().lower()


async def _browse_mobdev2_safe(timeout: float = 1.5) -> list[Any]:
    try:
        return await asyncio.wait_for(_bonjour.browse_mobdev2(timeout=timeout), timeout=timeout + 2.0)
    except Exception as err:
        log.debug("Bonjour mobdev2 taraması başarısız: %s", err)
        return []


async def _discover_wifi_tcp_devices(
    skip_udid_keys: Optional[set[str]] = None,
    browse_timeout: float = 1.5,
    auto_reveal: bool = False,
    instances: Optional[list[Any]] = None,
    allow_subnet_scan: bool = True,
    force_subnet_scan: bool = False,
) -> list[dict[str, Any]]:
    """3 kademeli Wi-Fi keşfi (Önbellek IP -> Bonjour mDNS -> Hızlı /24 port 62078 taraması).

    Yalnızca bu bilgisayardaki yerel eşleştirme kaydıyla doğrulanan iPhone'ları döndürür.
    """
    global _last_subnet_scan_at
    _load_wifi_hosts_once()
    local_records = await asyncio.to_thread(_iter_local_pair_records)
    if not local_records:
        return []

    skip_keys = skip_udid_keys or set()
    all_record_keys = {_udid_key(u) for u, _ in local_records}
    found: list[dict[str, Any]] = []
    seen_udids: set[str] = set()
    probed_ips: set[str] = set()

    def _remaining_keys() -> set[str]:
        return all_record_keys - skip_keys - seen_udids

    async def _probe_candidate_ip(
        ip: str,
        inst_mac: str = "",
        host_label: str = "",
    ) -> Optional[dict[str, Any]]:
        if not ip or ip in probed_ips:
            return None
        probed_ips.add(ip)

        cached_udid = _wifi_ip_to_udid.get(ip)
        if cached_udid and _udid_key(cached_udid) in skip_keys:
            _save_wifi_host(cached_udid, ip)
            return {
                "udid": cached_udid,
                "ip": ip,
                "host": host_label,
                "skippedProbe": True,
            }

        ordered_records = list(local_records)
        if inst_mac:
            ordered_records.sort(
                key=lambda item: (
                    0
                    if cached_udid and _udid_key(item[0]) == _udid_key(cached_udid)
                    else 1
                    if str(item[1].get("WiFiMACAddress") or "").strip().lower() == inst_mac
                    else 2
                )
            )
        elif cached_udid:
            ordered_records.sort(
                key=lambda item: 0 if _udid_key(item[0]) == _udid_key(cached_udid) else 1
            )

        for cand_udid, cand_pr in ordered_records:
            lc = None
            try:
                lc = await asyncio.wait_for(
                    create_using_tcp(
                        ip,
                        identifier=cand_udid,
                        pair_record=cand_pr,
                        autopair=False,
                    ),
                    timeout=3.5,
                )
                if not getattr(lc, "paired", False):
                    continue
                vals = getattr(lc, "all_values", {}) or {}
                real_udid = str(vals.get("UniqueDeviceID") or cand_udid)
                real_key = _udid_key(real_udid)
                _save_wifi_host(real_udid, ip)

                dev_mode: Optional[bool] = vals.get("DeveloperModeStatus")
                if dev_mode is None and hasattr(lc, "get_developer_mode_status"):
                    with contextlib.suppress(Exception):
                        dev_mode = await asyncio.wait_for(lc.get_developer_mode_status(), timeout=3.0)

                revealed = real_key in _auto_revealed_udids
                if dev_mode is False and auto_reveal and real_key not in _auto_revealed_udids:
                    try:
                        if await _send_amfi_reveal_on_lockdown(lc):
                            _auto_revealed_udids.add(real_key)
                            revealed = True
                    except Exception as rev_err:
                        log.info("Wi-Fi otomatik Geliştirici Modu gösterme atlandı (%s): %s", real_key[:8], rev_err)

                return {
                    "udid": real_udid,
                    "ip": ip,
                    "host": host_label,
                    "name": str(vals.get("DeviceName") or host_label or f"iPhone ({real_udid[:8]}...)"),
                    "productType": str(vals.get("ProductType") or ""),
                    "productVersion": str(vals.get("ProductVersion") or ""),
                    "developerMode": bool(dev_mode) if dev_mode is not None else None,
                    "developerModeRevealed": revealed,
                    "skippedProbe": False,
                }
            except (OSError, asyncio.TimeoutError, TimeoutError):
                return None
            except Exception:
                continue
            finally:
                await _close_lockdown(lc)
        return None

    def _record_match(entry: Optional[dict[str, Any]]) -> None:
        if entry is None:
            return
        ukey = _udid_key(entry["udid"])
        if ukey not in seen_udids:
            seen_udids.add(ukey)
            found.append(entry)

    # Kademe 1: Önbellekteki (wifi_hosts.json) bilinen IP'leri doğrula
    for ukey, saved_ip in list(_wifi_tcp_hosts.items()):
        if not _remaining_keys():
            break
        if ukey in seen_udids:
            continue
        _record_match(await _probe_candidate_ip(saved_ip))

    if not _remaining_keys():
        return found

    # Kademe 2: Bonjour mDNS (_apple-mobdev2._tcp)
    if instances is None:
        instances = await _browse_mobdev2_safe(timeout=browse_timeout)
    for inst in instances or []:
        if not _remaining_keys():
            break
        ips = _pick_preferred_mobdev2_ips(getattr(inst, "addresses", []) or [])
        inst_mac = _extract_instance_mac(str(getattr(inst, "instance", "") or ""))
        host_label = str(getattr(inst, "host", "") or "").rstrip(".")
        for ip in ips[:2]:
            matched = await _probe_candidate_ip(ip, inst_mac=inst_mac, host_label=host_label)
            if matched is not None:
                _record_match(matched)
                break

    if not _remaining_keys():
        return found

    # Kademe 3: mDNS sessizse (ör. ekran kilitli) yerel /24 alt ağında port 62078 taraması
    now = time.monotonic()
    if allow_subnet_scan and (force_subnet_scan or (now - _last_subnet_scan_at) >= _SUBNET_SCAN_COOLDOWN):
        _last_subnet_scan_at = now
        open_ips = await _scan_local_lockdown_ips(timeout=0.45)
        for ip in open_ips:
            if not _remaining_keys():
                break
            _record_match(await _probe_candidate_ip(ip))

    return found


@dataclass
class _DeviceConnection:
    lockdown: Any
    transport: str  # "usb" | "wifi_usbmux" | "wifi_tcp"
    host_ip: Optional[str] = None
    heartbeat_task: Optional[asyncio.Task] = None
    heartbeat_service: Any = None

    @property
    def is_wifi(self) -> bool:
        return self.transport in ("wifi_usbmux", "wifi_tcp")

    @property
    def via_label(self) -> str:
        return "Wi-Fi" if self.is_wifi else "USB"


async def _start_lockdown_heartbeat(lockdown) -> tuple[Any, asyncio.Task]:
    """Wi-Fi lockdown oturumunun iOS tarafından kesilmemesi için heartbeat servisini başlatır."""
    hb_svc = await asyncio.wait_for(
        lockdown.start_lockdown_service("com.apple.mobile.heartbeat"),
        timeout=5.0,
    )

    async def _hb_loop() -> None:
        try:
            while True:
                await hb_svc.recv_plist()
                await hb_svc.send_plist({"Command": "Polo"})
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(hb_svc.close(), timeout=1.5)

    task = asyncio.create_task(_hb_loop())
    return hb_svc, task


async def _close_device_connection(conn: Optional[_DeviceConnection]) -> None:
    if conn is None:
        return
    if conn.heartbeat_task is not None and not conn.heartbeat_task.done():
        conn.heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(conn.heartbeat_task, timeout=1.5)
    if conn.heartbeat_service is not None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(conn.heartbeat_service.close(), timeout=1.5)
    await _close_lockdown(conn.lockdown)


async def _open_device_lockdown(
    udid: str,
    *,
    autopair_usb: bool = True,
    start_heartbeat_for_wifi: bool = True,
    timeout: float = 10.0,
) -> _DeviceConnection:
    """Seçili iPhone'a önce USB, yoksa usbmux Network, o da yoksa Bonjour TCP üzerinden bağlanır."""
    clean_udid = (udid or "").strip()
    if not clean_udid:
        raise ValueError("Önce bir iPhone seçin.")

    usbmux_up = await asyncio.to_thread(check_usbmux_port)
    if usbmux_up:
        mux_conn = await resolve_connection_type(clean_udid)
        if mux_conn == "USB":
            lc = await asyncio.wait_for(
                create_using_usbmux(serial=clean_udid, connection_type="USB", autopair=autopair_usb),
                timeout=min(timeout, 8.0),
            )
            vals = getattr(lc, "all_values", {}) or {}
            await _ensure_wifi_connections_enabled(lc, _udid_key(str(vals.get("UniqueDeviceID") or clean_udid)))
            return _DeviceConnection(lockdown=lc, transport="usb")

        if mux_conn == "Network":
            lc = await asyncio.wait_for(
                create_using_usbmux(serial=clean_udid, connection_type="Network", autopair=False),
                timeout=max(timeout, 10.0),
            )
            try:
                if not getattr(lc, "paired", True):
                    raise NotPairedError()
                hb_svc = None
                hb_task = None
                if start_heartbeat_for_wifi:
                    hb_svc, hb_task = await _start_lockdown_heartbeat(lc)
                return _DeviceConnection(
                    lockdown=lc,
                    transport="wifi_usbmux",
                    heartbeat_service=hb_svc,
                    heartbeat_task=hb_task,
                )
            except BaseException:
                await _close_lockdown(lc)
                raise

    # usbmuxd üzerinde cihaz yoksa (veya Bonjour Service kurulu değilse) doğrudan TCP / mDNS Wi-Fi dene
    _load_wifi_hosts_once()
    ukey = _udid_key(clean_udid)
    pr = await _find_pair_record(clean_udid)
    ip = _wifi_tcp_hosts.get(ukey)

    async def _try_tcp(target_ip: str) -> Optional[_DeviceConnection]:
        if pr is None:
            raise NotPairedError()
        lc = await asyncio.wait_for(
            create_using_tcp(
                target_ip,
                identifier=clean_udid,
                pair_record=pr,
                autopair=False,
                keep_alive=True,
            ),
            timeout=max(timeout, 10.0),
        )
        try:
            if not getattr(lc, "paired", False):
                raise NotPairedError()
            hb_svc = None
            hb_task = None
            if start_heartbeat_for_wifi:
                hb_svc, hb_task = await _start_lockdown_heartbeat(lc)
            return _DeviceConnection(
                lockdown=lc,
                transport="wifi_tcp",
                host_ip=target_ip,
                heartbeat_service=hb_svc,
                heartbeat_task=hb_task,
            )
        except BaseException:
            await _close_lockdown(lc)
            raise

    if ip:
        try:
            conn = await _try_tcp(ip)
            if conn is not None:
                return conn
        except NotPairedError:
            raise
        except Exception:
            _wifi_tcp_hosts.pop(ukey, None)

    discovered = await _discover_wifi_tcp_devices(browse_timeout=1.5, force_subnet_scan=True)
    for item in discovered:
        if _udid_key(item["udid"]) == ukey:
            fresh_ip = item["ip"]
            conn = await _try_tcp(fresh_ip)
            if conn is not None:
                return conn

    if not usbmux_up:
        raise ConnectionFailedToUsbmuxdError()
    raise DeviceNotFoundError(clean_udid)


_remote_pairing_hosts: dict[str, tuple[str, str, int]] = {}
_remote_pairing_names: dict[str, str] = {}


def _get_active_mdns_interfaces() -> tuple[list[str], list[tuple[int, str]]]:
    """Yalnızca aktif (169.254.x.x APIPA olmayan) ağ arayüzlerinin IPv4 listesini ve IPv6 (ifindex, ip) çiftlerini döndürür."""
    ipv4_list: list[str] = []
    v6_ifaces: list[tuple[int, str]] = []
    if _ifaddr is not None:
        with contextlib.suppress(Exception):
            for adapter in _ifaddr.get_adapters():
                adapter_v4: list[str] = []
                adapter_v6: list[tuple[int, str]] = []
                for ip in adapter.ips:
                    if isinstance(ip.ip, str):
                        addr = ip.ip.strip()
                        if (
                            not addr
                            or addr.startswith("127.")
                            or addr == "0.0.0.0"
                            or addr.startswith("169.254.")
                        ):
                            continue
                        if addr not in adapter_v4:
                            adapter_v4.append(addr)
                    elif isinstance(ip.ip, tuple) and ip.ip:
                        addr = str(ip.ip[0]).strip().split("%", 1)[0]
                        scope_id = int(ip.ip[2]) if len(ip.ip) >= 3 and ip.ip[2] else 0
                        lowered = addr.lower()
                        if not addr or lowered in ("::1", "::"):
                            continue
                        if lowered.startswith("fe80:") and scope_id <= 0:
                            continue
                        pair = (scope_id, addr)
                        if pair not in adapter_v6:
                            adapter_v6.append(pair)
                if adapter_v4:
                    for v4 in adapter_v4:
                        if v4 not in ipv4_list:
                            ipv4_list.append(v4)
                    # Aynı aktif bağdaştırıcının link-local IPv6 adresini öncelikli ekle
                    adapter_v6.sort(key=lambda item: (0 if item[1].lower().startswith("fe80:") else 1))
                    for pair in adapter_v6:
                        if pair not in v6_ifaces:
                            v6_ifaces.append(pair)
    if not ipv4_list:
        with contextlib.suppress(OSError):
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.connect(("8.8.8.8", 80))
                local_ip = probe.getsockname()[0]
                if local_ip and not local_ip.startswith(("127.", "169.254.")) and local_ip != "0.0.0.0":
                    ipv4_list.append(local_ip)
            finally:
                probe.close()
    return ipv4_list, v6_ifaces


def _get_routable_mdns_addresses() -> list[tuple[int, str]]:
    """mDNS A/AAAA kayıtları için yalnızca aktif bağdaştırıcıların yönlendirilebilir IP adreslerini döndürür."""
    ipv4_list, v6_ifaces = _get_active_mdns_interfaces()
    result: list[tuple[int, str]] = [(socket.AF_INET, ip) for ip in ipv4_list]
    for _ifindex, v6 in v6_ifaces:
        if not v6.lower().startswith("fe80:") and (socket.AF_INET6, v6) not in result:
            result.append((socket.AF_INET6, v6))
    return result


def _install_windows_bonjour_patches() -> None:
    """Windows çoklu ağ bağdaştırıcısında APIPA / WinError 1231 / tek-soket mDNS sorunlarını giderir."""
    if sys.platform != "win32":
        return

    _bonjour._local_addresses = _get_routable_mdns_addresses

    async def _win_bind_ipv4(queue: asyncio.Queue[tuple[bytes, Any]]) -> tuple[Any, socket.socket]:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", _bonjour.MDNS_PORT))
        with contextlib.suppress(OSError):
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        ipv4s, _ = _get_active_mdns_interfaces()
        joined = False
        for ip in ipv4s:
            with contextlib.suppress(OSError):
                mreq = socket.inet_aton(_bonjour.MDNS_MCAST_V4) + socket.inet_aton(ip)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                joined = True
        if not joined:
            with contextlib.suppress(OSError):
                mreq = socket.inet_aton(_bonjour.MDNS_MCAST_V4) + socket.inet_aton("0.0.0.0")
                s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _bonjour._DatagramProtocol(queue),
            sock=s,
        )
        return transport, s

    async def _win_bind_ipv6(queue: asyncio.Queue[tuple[bytes, Any]]) -> tuple[Any, socket.socket]:
        _, v6_ifaces = _get_active_mdns_interfaces()
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("::", _bonjour.MDNS_PORT))
        with contextlib.suppress(OSError):
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
        grp = socket.inet_pton(socket.AF_INET6, _bonjour.MDNS_MCAST_V6)
        joined_ifaces: set[int] = set()
        for ifindex, _ip in v6_ifaces:
            if ifindex > 0 and ifindex not in joined_ifaces:
                with contextlib.suppress(OSError):
                    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, grp + struct.pack("@I", ifindex))
                    joined_ifaces.add(ifindex)
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _bonjour._DatagramProtocol(queue),
            sock=s,
        )
        return transport, s

    async def _win_open_mdns_sockets() -> tuple[
        list[tuple[asyncio.DatagramTransport, socket.socket]],
        asyncio.Queue[tuple[bytes, Any]],
    ]:
        queue: asyncio.Queue[tuple[bytes, Any]] = asyncio.Queue()
        transports: list[tuple[asyncio.DatagramTransport, socket.socket]] = []
        with contextlib.suppress(OSError):
            t4, s4 = await _win_bind_ipv4(queue)
            transports.append((t4, s4))
        _, v6_ifaces = _get_active_mdns_interfaces()
        if any(ifindex > 0 for ifindex, _ in v6_ifaces):
            with contextlib.suppress(OSError):
                t6, s6 = await _win_bind_ipv6(queue)
                transports.append((t6, s6))
        if not transports:
            raise RuntimeError("Failed to open mDNS sockets (UDP/5353)")
        return transports, queue

    async def _win_send_query_all(
        transports: list[tuple[asyncio.DatagramTransport, socket.socket]],
        pkt: bytes,
    ) -> None:
        # Yanıtların geri dönebilmesi için geçici soket değil, halihazırda 5353'e bağlı soket üzerinden
        # senkron sock.sendto kullan (Proactor overlapped [WinError 1231] ve kapalı port sorununu önler).
        ipv4s, v6_ifaces = _get_active_mdns_interfaces()
        v6_ids = list(dict.fromkeys(ifindex for ifindex, _ip in v6_ifaces if ifindex > 0))
        for _transport, sock in transports:
            if sock.family == socket.AF_INET:
                if ipv4s:
                    for ip in ipv4s:
                        with contextlib.suppress(OSError):
                            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                            sock.sendto(pkt, (_bonjour.MDNS_MCAST_V4, _bonjour.MDNS_PORT))
                else:
                    with contextlib.suppress(OSError):
                        sock.sendto(pkt, (_bonjour.MDNS_MCAST_V4, _bonjour.MDNS_PORT))
            elif sock.family == socket.AF_INET6:
                for ifindex in v6_ids:
                    with contextlib.suppress(OSError):
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, ifindex)
                        sock.sendto(pkt, (_bonjour.MDNS_MCAST_V6, _bonjour.MDNS_PORT, 0, ifindex))

    _bonjour._bind_ipv4 = _win_bind_ipv4
    _bonjour._open_mdns_sockets = _win_open_mdns_sockets
    _bonjour._send_query_all = _win_send_query_all


_install_windows_bonjour_patches()


def _parse_mdns_questions_with_class(data: bytes) -> list[tuple[str, int, int]]:
    if len(data) < 12:
        return []
    _, _, qd, _, _, _ = struct.unpack("!HHHHHH", data[:12])
    off = 12
    questions: list[tuple[str, int, int]] = []
    for _ in range(qd):
        try:
            name, off = _bonjour.decode_name(data, off)
        except Exception:
            break
        if off + 4 > len(data):
            break
        qtype, qclass = struct.unpack("!HH", data[off : off + 4])
        off += 4
        questions.append((name, qtype, qclass))
    return questions


class _WindowsMDNSResponder:
    """Windows çoklu ağ arayüzünde tek-soket IPv4 + aktif IPv6 mDNS yayıncısı (APIPA sızdırmaz, QU destekli)."""

    TTL = 120
    HOST_TTL = 120
    SD_ENUM = "_services._dns-sd._udp.local."

    def __init__(
        self,
        service_type: str,
        instance_name: str,
        port: int,
        properties: dict[str, str],
        hostname: Optional[str] = None,
    ) -> None:
        self.service_type = service_type if service_type.endswith(".") else service_type + "."
        self.instance_name = instance_name
        self.instance_fqdn = f"{instance_name}.{self.service_type}"
        self.port = int(port)
        self.properties = dict(properties)
        raw_host = hostname or f"{instance_name.split('.')[0]}.local."
        self.hostname = raw_host if raw_host.endswith(".") else raw_host + "."
        ipv4s, v6_ifaces = _get_active_mdns_interfaces()
        self.ipv4_addresses = ipv4s
        self.v6_ifaces = v6_ifaces
        self.ipv6_addresses: list[str] = list(dict.fromkeys(ip for _ifindex, ip in v6_ifaces))
        self.v6_ifindexes: list[int] = list(dict.fromkeys(ifindex for ifindex, _ip in v6_ifaces if ifindex > 0))
        self._sock4: Optional[socket.socket] = None
        self._sock6: Optional[socket.socket] = None
        self._serve_tasks: list[asyncio.Task[None]] = []
        self._announce_task: Optional[asyncio.Task[None]] = None
        self._seen_peers: set[str] = set()
        self._logged_queries: set[tuple[str, str]] = set()

    def _address_records(self, ttl: Optional[int] = None) -> list[bytes]:
        effective_ttl = self.HOST_TTL if ttl is None else ttl
        records: list[bytes] = []
        for ip in self.ipv4_addresses:
            with contextlib.suppress(OSError):
                records.append(
                    _bonjour._build_rr(
                        self.hostname,
                        _bonjour.QTYPE_A,
                        socket.inet_pton(socket.AF_INET, ip),
                        effective_ttl,
                        cache_flush=True,
                    )
                )
        for ip6 in self.ipv6_addresses:
            with contextlib.suppress(OSError):
                records.append(
                    _bonjour._build_rr(
                        self.hostname,
                        _bonjour.QTYPE_AAAA,
                        socket.inet_pton(socket.AF_INET6, ip6),
                        effective_ttl,
                        cache_flush=True,
                    )
                )
        return records

    def _all_records(self, ttl: Optional[int] = None, include_sd_enum: bool = False) -> tuple[list[bytes], list[bytes]]:
        effective_ttl = self.TTL if ttl is None else ttl
        ptr = _bonjour._build_rr(
            self.service_type,
            _bonjour.QTYPE_PTR,
            _bonjour.encode_name(self.instance_fqdn),
            effective_ttl,
            cache_flush=False,
        )
        srv = _bonjour._build_rr(
            self.instance_fqdn,
            _bonjour.QTYPE_SRV,
            _bonjour._encode_srv(0, 0, self.port, self.hostname),
            effective_ttl,
            cache_flush=True,
        )
        txt = _bonjour._build_rr(
            self.instance_fqdn,
            _bonjour.QTYPE_TXT,
            _bonjour._encode_txt(self.properties),
            effective_ttl,
            cache_flush=True,
        )
        answers = [ptr, srv, txt]
        if include_sd_enum:
            sd_ptr = _bonjour._build_rr(
                self.SD_ENUM,
                _bonjour.QTYPE_PTR,
                _bonjour.encode_name(self.service_type),
                effective_ttl,
                cache_flush=False,
            )
            answers.insert(0, sd_ptr)
        additionals = self._address_records(ttl=effective_ttl) if effective_ttl else []
        return answers, additionals

    @staticmethod
    def _build_message(answers: list[bytes], additionals: list[bytes]) -> bytes:
        header = struct.pack("!HHHHHH", 0, 0x8400, 0, len(answers), 0, len(additionals))
        return header + b"".join(answers) + b"".join(additionals)

    def _send_multicast(self, packet: bytes) -> None:
        if self._sock4 is not None:
            dest4 = (_bonjour.MDNS_MCAST_V4, _bonjour.MDNS_PORT)
            if self.ipv4_addresses:
                for ip in self.ipv4_addresses:
                    with contextlib.suppress(OSError):
                        self._sock4.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                        self._sock4.sendto(packet, dest4)
            else:
                with contextlib.suppress(OSError):
                    self._sock4.sendto(packet, dest4)
        if self._sock6 is not None and self.v6_ifindexes:
            for ifindex in self.v6_ifindexes:
                with contextlib.suppress(OSError):
                    self._sock6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, ifindex)
                    self._sock6.sendto(packet, (_bonjour.MDNS_MCAST_V6, _bonjour.MDNS_PORT, 0, ifindex))

    def _send_unicast(self, packet: bytes, peer_addr: Any, sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.sendto(packet, peer_addr)

    def _announce(self, ttl: Optional[int] = None) -> None:
        answers, additionals = self._all_records(ttl=ttl)
        self._send_multicast(self._build_message(answers, additionals))

    def _matches(self, name: str, qtype: int) -> tuple[bool, bool]:
        clean = (name if name.endswith(".") else name + ".").lower()
        if clean == self.SD_ENUM.lower() and qtype in (_bonjour.QTYPE_PTR, 255):
            return True, True
        if clean == self.service_type.lower() and qtype in (_bonjour.QTYPE_PTR, 255):
            return True, False
        if clean == self.instance_fqdn.lower() and qtype in (_bonjour.QTYPE_SRV, _bonjour.QTYPE_TXT, 255):
            return True, False
        if clean == self.hostname.lower() and qtype in (_bonjour.QTYPE_A, _bonjour.QTYPE_AAAA, 255):
            return True, False
        return False, False

    async def _serve_sock(self, sock: socket.socket, is_v6: bool) -> None:
        loop = asyncio.get_running_loop()
        local_ips = set(self.ipv4_addresses) | set(self.ipv6_addresses) | {"127.0.0.1", "::1"}
        while True:
            try:
                data, pkt_addr = await loop.sock_recvfrom(sock, 4096)
            except asyncio.CancelledError:
                return
            except OSError:
                await asyncio.sleep(0.05)
                continue
            if len(data) < 12:
                continue
            flags = struct.unpack("!H", data[2:4])[0]
            if flags & 0x8000:
                continue
            questions = _parse_mdns_questions_with_class(data)
            if not questions:
                continue
            peer_ip = str(pkt_addr[0]).split("%", 1)[0] if isinstance(pkt_addr, tuple) and pkt_addr else "?"
            if peer_ip not in local_ips and len(self._logged_queries) < 15:
                for qname, _qt, _qc in questions[:2]:
                    key = (peer_ip, qname.lower())
                    if key not in self._logged_queries:
                        self._logged_queries.add(key)
                        log.info("mDNS sorgusu (%s): %s -> %s", "IPv6" if is_v6 else "IPv4", pkt_addr, qname)

            matched = False
            include_sd = False
            wants_unicast = isinstance(pkt_addr, tuple) and len(pkt_addr) >= 2 and int(pkt_addr[1]) != _bonjour.MDNS_PORT
            for name, qtype, qclass in questions:
                hit, is_sd = self._matches(name, qtype)
                if hit:
                    matched = True
                    if is_sd:
                        include_sd = True
                    if qclass & 0x8000:
                        wants_unicast = True
            if matched:
                if peer_ip not in local_ips and peer_ip not in self._seen_peers:
                    self._seen_peers.add(peer_ip)
                    log.info("RemotePairing mDNS sorgusu yanıtlandı (%s): %s", "IPv6" if is_v6 else "IPv4", pkt_addr)
                answers, additionals = self._all_records(include_sd_enum=include_sd)
                msg = self._build_message(answers, additionals)
                if wants_unicast:
                    self._send_unicast(msg, pkt_addr, sock)
                self._send_multicast(msg)

    async def _announce_loop(self) -> None:
        try:
            for delay in (0.0, 0.3, 1.0):
                if delay > 0:
                    await asyncio.sleep(delay)
                self._announce()
            while True:
                await asyncio.sleep(2.5)
                self._announce()
        except asyncio.CancelledError:
            return

    async def __aenter__(self) -> "_WindowsMDNSResponder":
        s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s4.bind(("0.0.0.0", _bonjour.MDNS_PORT))
        with contextlib.suppress(OSError):
            s4.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        with contextlib.suppress(OSError):
            s4.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        for ip in self.ipv4_addresses:
            with contextlib.suppress(OSError):
                mreq = socket.inet_aton(_bonjour.MDNS_MCAST_V4) + socket.inet_aton(ip)
                s4.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s4.setblocking(False)
        self._sock4 = s4
        self._serve_tasks.append(asyncio.create_task(self._serve_sock(s4, False)))

        if self.v6_ifindexes:
            with contextlib.suppress(OSError):
                s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s6.bind(("::", _bonjour.MDNS_PORT))
                with contextlib.suppress(OSError):
                    s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
                with contextlib.suppress(OSError):
                    s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_LOOP, 1)
                grp = socket.inet_pton(socket.AF_INET6, _bonjour.MDNS_MCAST_V6)
                for ifindex in self.v6_ifindexes:
                    with contextlib.suppress(OSError):
                        s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, grp + struct.pack("@I", ifindex))
                s6.setblocking(False)
                self._sock6 = s6
                self._serve_tasks.append(asyncio.create_task(self._serve_sock(s6, True)))

        self._announce_task = asyncio.create_task(self._announce_loop())
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        tasks = list(self._serve_tasks)
        if self._announce_task is not None:
            tasks.append(self._announce_task)
        for t in tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._serve_tasks.clear()
        self._announce_task = None
        with contextlib.suppress(Exception):
            self._announce(ttl=0)
        for s in (self._sock4, self._sock6):
            if s is not None:
                with contextlib.suppress(OSError):
                    s.close()
        self._sock4 = None
        self._sock6 = None


async def _serve_pairable_host_safe(
    host_info: Any,
    *,
    port: int = 0,
    pin_callback: Optional[Callable[[str], Any]] = None,
    timeout: Optional[float] = 180.0,
    on_advertising: Optional[Callable[[int, list[str]], None]] = None,
) -> Any:
    """Windows çoklu ağ arayüzünde çift yığın (IPv4 + aktif IPv6) güvenli mDNS ile RemotePairing yayınını sunar."""
    if sys.platform != "win32":
        return await _tunnel_service.serve_pairable_host(
            host_info, port=port, pin_callback=pin_callback, timeout=timeout
        )

    paired: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if paired.done():
            writer.close()
            return
        peer = writer.get_extra_info("peername")
        log.info("RemotePairing cihaz bağlandı: %s", peer)
        host = _tunnel_service.PairableHost(reader, writer, host_info)
        try:
            peer_device = await host.accept(pin_callback)
            record_path = host.save_pair_record()
            if not paired.done():
                paired.set_result(_tunnel_service.PairableHostResult(peer_device=peer_device, record_path=record_path))
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                log.debug("RemotePairing boş TCP yoklaması kapatıldı (%s)", peer)
            else:
                log.warning("RemotePairing bağlantı kesildi (%s): %r", peer, exc)
                if not paired.done():
                    paired.set_exception(exc)
        except Exception as exc:
            log.warning("RemotePairing eşleşme hatası (%s): %r", peer, exc)
            if not paired.done():
                paired.set_exception(exc)
        finally:
            with contextlib.suppress(Exception):
                await host.close()

    server4 = await asyncio.start_server(handle, host="0.0.0.0", port=port)
    bound_port = int(server4.sockets[0].getsockname()[1])
    server6 = None
    with contextlib.suppress(OSError):
        server6 = await asyncio.start_server(handle, host="::", port=bound_port)

    txt = host_info.mdns_txt_records()
    responder = _WindowsMDNSResponder(
        _tunnel_service.REMOTEPAIRING_PAIRABLE_HOST_SERVICE_NAME,
        host_info.identifier,
        bound_port,
        txt,
    )
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(server4)
        if server6 is not None:
            await stack.enter_async_context(server6)
        await stack.enter_async_context(responder)
        log.info(
            "RemotePairing mDNS yayını başladı: name=%r id=%s port=%d ipv4=%s ipv6=%s tcp6=%s",
            host_info.name,
            host_info.identifier,
            bound_port,
            responder.ipv4_addresses,
            responder.ipv6_addresses,
            server6 is not None,
        )
        if on_advertising is not None:
            with contextlib.suppress(Exception):
                on_advertising(bound_port, list(responder.ipv4_addresses))
        if timeout is not None:
            return await asyncio.wait_for(asyncio.shield(paired), timeout)
        return await paired


def list_remote_pairing_records() -> list[dict[str, Any]]:
    """Bilgisayardaki Wi-Fi RemotePairing (~/.pymobiledevice3/remote_*) kayıtlarını listeler."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    with contextlib.suppress(Exception):
        for p in iter_remote_pair_records():
            if not p.is_file():
                continue
            name = p.name
            if not name.startswith("remote_"):
                continue
            ident = name[len("remote_") :].rsplit(".", 1)[0]
            key = _udid_key(ident)
            if not ident or key in seen:
                continue
            seen.add(key)
            mtime_str = "-"
            with contextlib.suppress(Exception):
                mtime_str = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            items.append({"udid": ident, "path": str(p), "mtime": mtime_str})
    return items


def delete_remote_pairing_record(udid: str) -> dict[str, Any]:
    """Seçili RemotePairing eşleştirme kaydını siler."""
    target_key = _udid_key(udid)
    if not target_key:
        return {"ok": False, "message": "Geçersiz cihaz kimliği."}
    removed = 0
    with contextlib.suppress(Exception):
        for p in iter_remote_pair_records():
            ident = p.name[len("remote_") :].rsplit(".", 1)[0] if p.name.startswith("remote_") else ""
            if _udid_key(ident) == target_key:
                p.unlink(missing_ok=True)
                removed += 1
    _remote_pairing_hosts.pop(target_key, None)
    if removed == 0:
        return {"ok": False, "message": "Silinecek RemotePairing kaydı bulunamadı."}
    return {"ok": True, "message": "RemotePairing eşleştirme kaydı silindi.", "records": list_remote_pairing_records()}


class RemotePairingManager:
    """iOS 17+ cihazlarla USB/iTunes olmadan Wi-Fi üzerinden 6 haneli PIN ile RemotePairing eşleştirmesi yapar."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._state: dict[str, Any] = {
            "state": "idle",
            "hostName": platform.node() or "Windows PC",
            "pin": None,
            "udid": None,
            "deviceName": None,
            "recordPath": None,
            "port": None,
            "advertisedIps": [],
            "message": "Wi-Fi ile kablosuz eşleştirme başlatılmadı.",
            "error": None,
        }

    def status(self) -> dict[str, Any]:
        snap = dict(self._state)
        snap["records"] = list_remote_pairing_records()
        return snap

    async def start(self, host_name: str = "", fresh: bool = False, timeout: float = 180.0) -> dict[str, Any]:
        async with self._lock:
            await self._stop_unlocked()
            clean_name = (host_name or "").strip() or platform.node() or "Windows PC"
            self._state = {
                "state": "advertising",
                "hostName": clean_name,
                "pin": None,
                "udid": None,
                "deviceName": None,
                "recordPath": None,
                "port": None,
                "advertisedIps": [],
                "message": (
                    f"Ağda '{clean_name}' adıyla yayın yapılıyor. iPhone'da Ayarlar -> Gizlilik ve Güvenlik -> "
                    "Geliştirici Modu (veya Ayarlar -> Geliştirici -> Eşlenmiş Bilgisayarlar) ekranını açıp bu bilgisayarı seçin."
                ),
                "error": None,
            }
            self._task = asyncio.create_task(self._run_pair_host(clean_name, fresh=fresh, timeout=timeout))
            return self.status()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_unlocked()
            self._state.update({
                "state": "idle",
                "pin": None,
                "port": None,
                "advertisedIps": [],
                "message": "Wi-Fi eşleştirme yayını durduruldu.",
                "error": None,
            })
            return self.status()

    async def _stop_unlocked(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=3.0)

    async def _run_pair_host(self, host_name: str, *, fresh: bool, timeout: float) -> None:
        try:
            if fresh:
                host_info = _tunnel_service.PairableHostInfo(
                    name=host_name,
                    model="Mac17,7",
                    identifier=str(uuid.uuid4()).upper(),
                )
            else:
                host_info = _tunnel_service.PairableHostInfo(name=host_name, model="Mac17,7")

            def _on_pin(pin: str) -> None:
                self._state.update({
                    "state": "pin_ready",
                    "pin": str(pin),
                    "message": "iPhone ekranındaki kutuya bu 6 haneli kodu girin.",
                    "error": None,
                })

            def _on_advertising(bound_port: int, ips: list[str]) -> None:
                ip_text = ", ".join(f"{ip}:{bound_port}" for ip in ips) if ips else f"port {bound_port}"
                self._state.update({
                    "port": bound_port,
                    "advertisedIps": ips,
                    "message": (
                        f"Ağda '{host_name}' ({ip_text}) adıyla yayın yapılıyor. iPhone'da Ayarlar -> "
                        "Gizlilik ve Güvenlik -> Geliştirici Modu (veya Ayarlar -> Geliştirici -> Eşlenmiş Bilgisayarlar) "
                        "ekranını açıp bu bilgisayarı seçin."
                    ),
                })

            result = await _serve_pairable_host_safe(
                host_info,
                port=0,
                pin_callback=_on_pin,
                timeout=timeout,
                on_advertising=_on_advertising,
            )
            udid = str(result.peer_device.udid)
            dev_name = str(result.peer_device.name)
            if udid and dev_name:
                _remote_pairing_names[_udid_key(udid)] = dev_name
            self._state.update({
                "state": "paired",
                "pin": None,
                "udid": udid,
                "deviceName": dev_name,
                "recordPath": str(result.record_path),
                "message": f"'{dev_name}' ile Wi-Fi RemotePairing eşleştirmesi tamamlandı!",
                "error": None,
            })
            log.info("RemotePairing tamamlandı: %s (%s)", dev_name, udid)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self._state.update({
                "state": "error",
                "pin": None,
                "message": "Eşleştirme zaman aşımına uğradı.",
                "error": (
                    "Süre doldu (iPhone bağlanmadı). Telefonda Ayarlar -> Gizlilik ve Güvenlik -> Geliştirici Modu "
                    "(veya Geliştirici -> Eşlenmiş Bilgisayarlar) ekranının açık olduğundan ve Windows Güvenlik "
                    "Duvarı'nın yerel ağa izin verdiğinden emin olun."
                ),
            })
        except OSError as err:
            self._state.update({
                "state": "error",
                "pin": None,
                "message": "Ağ yayını başlatılamadı.",
                "error": f"mDNS / ağ soketi açılamadı ({err}). Windows Güvenlik Duvarı veya port 5353 kısıtlı olabilir.",
            })
        except Exception as err:
            log.exception("RemotePairing hatası: %s", err)
            self._state.update({
                "state": "error",
                "pin": None,
                "message": "Wi-Fi eşleştirme başarısız oldu.",
                "error": f"Eşleştirme başarısız ({type(err).__name__}): {err}",
            })


def _read_remote_pairing_record_meta(udid_key: str) -> dict[str, Any]:
    """~/.pymobiledevice3/remote_<udid>.plist dosyasından peer_name / peer_model bilgisini okur."""
    with contextlib.suppress(Exception):
        for rp in iter_remote_pair_records():
            if not rp.is_file() or not rp.name.startswith("remote_"):
                continue
            ident = rp.name[len("remote_") :].rsplit(".", 1)[0]
            if _udid_key(ident) == udid_key:
                rec = plistlib.loads(rp.read_bytes())
                if isinstance(rec, dict):
                    return rec
    return {}


async def _discover_remote_pairing_devices(
    skip_udid_keys: Optional[set[str]] = None,
    timeout: float = 1.5,
) -> list[dict[str, Any]]:
    """~/.pymobiledevice3/remote_* kaydı bulunan ve Wi-Fi'da RemotePairing ile erişilebilir cihazları bulur."""
    paired_ids = list(_tunnel_service.iter_remote_paired_identifiers())
    if not paired_ids:
        return []
    skip_keys = skip_udid_keys or set()

    answers: list[Any] = []
    try:
        answers = await asyncio.wait_for(_bonjour.browse_remotepairing(timeout=timeout), timeout=timeout + 2.0)
    except Exception as err:
        log.debug("RemotePairing Bonjour taraması atlandı: %s", err)

    _, v6_ifaces = _get_active_mdns_interfaces()
    default_ifindex = next((idx for idx, _ in v6_ifaces if idx > 0), 0)

    candidates: list[tuple[str, int]] = []
    seen_hp: set[tuple[str, int]] = set()
    for ans in answers:
        port = int(getattr(ans, "port", 0) or 0)
        if not port:
            continue
        v4_hosts: list[str] = []
        v6_hosts: list[str] = []
        for addr in getattr(ans, "addresses", []) or []:
            ip = str(getattr(addr, "ip", "") or "").split("%", 1)[0].strip()
            if not ip:
                continue
            if "." in ip:
                if not ip.startswith(("127.", "169.254.")) and ip not in v4_hosts:
                    v4_hosts.append(ip)
            else:
                low = ip.lower()
                if low in ("::1", "::"):
                    continue
                if low.startswith("fe80:") and default_ifindex > 0:
                    scoped = f"{ip}%{default_ifindex}"
                    if scoped not in v6_hosts:
                        v6_hosts.append(scoped)
                elif not low.startswith("fe80:") and ip not in v6_hosts:
                    v6_hosts.append(ip)
        for host in (v4_hosts if v4_hosts else v6_hosts):
            if (host, port) not in seen_hp:
                seen_hp.add((host, port))
                candidates.append((host, port))

    found: list[dict[str, Any]] = []
    seen_udids: set[str] = set()

    async def _probe_pair(ident: str, host: str, port: int) -> bool:
        ukey = _udid_key(ident)
        if ukey in seen_udids:
            return True
        svc = None
        try:
            svc = await asyncio.wait_for(
                _tunnel_service.create_core_device_tunnel_service_using_remotepairing(
                    ident, host, port, autopair=False
                ),
                timeout=3.5,
            )
        except Exception:
            return False
        finally:
            if svc is not None:
                with contextlib.suppress(Exception):
                    await svc.close()

        _remote_pairing_hosts[ukey] = (ident, host, port)
        seen_udids.add(ukey)
        meta = _read_remote_pairing_record_meta(ukey)
        display_name = _remote_pairing_names.get(ukey) or str(meta.get("peer_name") or "").strip()
        if display_name:
            _remote_pairing_names[ukey] = display_name
        product_type = str(meta.get("peer_model") or "").strip()
        found.append({
            "udid": ident,
            "ip": host,
            "port": port,
            "name": display_name or f"iPhone ({ident[:8]}...)",
            "productType": product_type,
            "alreadyListed": ukey in skip_keys,
        })
        return True

    for host, port in candidates:
        for ident in paired_ids:
            if _udid_key(ident) in seen_udids:
                continue
            await _probe_pair(ident, host, port)

    if not found and _remote_pairing_hosts:
        for ident, host, port in list(_remote_pairing_hosts.values()):
            await _probe_pair(ident, host, port)

    return found


async def _find_remote_pairing_target(udid: str) -> Optional[tuple[str, str, int]]:
    ukey = _udid_key(udid)
    cached = _remote_pairing_hosts.get(ukey)
    if cached is not None:
        return cached
    await _discover_remote_pairing_devices(timeout=2.0)
    return _remote_pairing_hosts.get(ukey)


class _RemotePairingUserspaceTunnel:
    """USB/iTunes olmadan RemotePairing (Wi-Fi) üzerinden no-root userspace RSD tüneli kurar."""

    def __init__(self, identifier: str, hostname: str, port: int) -> None:
        self._identifier = identifier
        self._hostname = hostname
        self._port = port
        self.rsd: Optional[RemoteServiceDiscoveryService] = None
        self.tun: Optional[userspace_tunnel.UserspaceTun] = None
        self._exit_stack: Optional[contextlib.AsyncExitStack] = None
        self._transport_watcher: Optional[asyncio.Task[None]] = None

    async def aopen(self) -> RemoteServiceDiscoveryService:
        if self.rsd is not None:
            return self.rsd
        async with userspace_tunnel._lifecycle_lock():
            if userspace_tunnel._active_tunnel is not None:
                raise RuntimeError("Zaten aktif bir userspace tüneli var.")
            _tunnel_service.USE_USERSPACE_TUNNEL = True
            stack = contextlib.AsyncExitStack()
            try:
                provider = await _tunnel_service.create_core_device_tunnel_service_using_remotepairing(
                    self._identifier, self._hostname, self._port, autopair=False
                )
                stack.push_async_callback(provider.close)
                tunnel_result = await stack.enter_async_context(provider.start_tcp_tunnel())
                self.tun = tunnel_result.client.tun
                self.tun.set_peer(tunnel_result.address)
                dial_plane = await stack.enter_async_context(
                    userspace_tunnel.UserspaceDialPlane(self.tun, tunnel_result.address)
                )
                rsd = RemoteServiceDiscoveryService(
                    (tunnel_result.address, tunnel_result.port),
                    open_connection=dial_plane.dial,
                    auxiliary_metadata=tunnel_result.auxiliary_metadata,
                )
                stack.push_async_callback(rsd.close)
                await rsd.connect()
            except BaseException:
                await stack.aclose()
                _tunnel_service.USE_USERSPACE_TUNNEL = False
                self.tun = None
                raise

            self._exit_stack = stack
            self.rsd = rsd
            userspace_tunnel._active_tunnel = self  # type: ignore[assignment]
            userspace_tunnel.USERSPACE_ACTIVE = True
            self._transport_watcher = asyncio.create_task(self._watch_transport_closed(tunnel_result.client))
            return rsd

    async def _watch_transport_closed(self, client: Any) -> None:
        with contextlib.suppress(Exception):
            await client.wait_closed()
        if self._exit_stack is None:
            return
        with contextlib.suppress(Exception):
            await self.aclose()

    async def aclose(self) -> None:
        async with userspace_tunnel._lifecycle_lock():
            if self._exit_stack is None:
                return
            stack, self._exit_stack = self._exit_stack, None
            watcher, self._transport_watcher = self._transport_watcher, None
            if watcher is not None and watcher is not asyncio.current_task():
                watcher.cancel()
            self.rsd = None
            self.tun = None
            if userspace_tunnel._active_tunnel is self:
                userspace_tunnel._active_tunnel = None
                userspace_tunnel.USERSPACE_ACTIVE = False
                _tunnel_service.USE_USERSPACE_TUNNEL = False
            await stack.aclose()


class _LockdownUserspaceTunnel:
    """Açık bir Lockdown bağlantısı (Wi-Fi TCP veya usbmux) üzerinden no-root userspace RSD tüneli kurar."""

    def __init__(self, lockdown: Any) -> None:
        self._lockdown = lockdown
        self.rsd: Optional[RemoteServiceDiscoveryService] = None
        self.tun: Optional[userspace_tunnel.UserspaceTun] = None
        self._exit_stack: Optional[contextlib.AsyncExitStack] = None
        self._transport_watcher: Optional[asyncio.Task[None]] = None

    async def aopen(self) -> RemoteServiceDiscoveryService:
        if self.rsd is not None:
            return self.rsd
        async with userspace_tunnel._lifecycle_lock():
            if userspace_tunnel._active_tunnel is not None:
                raise RuntimeError("Zaten aktif bir userspace tüneli var.")
            _tunnel_service.USE_USERSPACE_TUNNEL = True
            stack = contextlib.AsyncExitStack()
            try:
                provider = await _tunnel_service.CoreDeviceTunnelProxy.create(self._lockdown)
                stack.push_async_callback(provider.close)
                tunnel_result = await stack.enter_async_context(provider.start_tcp_tunnel())
                self.tun = tunnel_result.client.tun
                self.tun.set_peer(tunnel_result.address)
                dial_plane = await stack.enter_async_context(
                    userspace_tunnel.UserspaceDialPlane(self.tun, tunnel_result.address)
                )
                rsd = RemoteServiceDiscoveryService(
                    (tunnel_result.address, tunnel_result.port),
                    open_connection=dial_plane.dial,
                    auxiliary_metadata=tunnel_result.auxiliary_metadata,
                )
                stack.push_async_callback(rsd.close)
                await rsd.connect()
            except BaseException:
                await stack.aclose()
                _tunnel_service.USE_USERSPACE_TUNNEL = False
                self.tun = None
                raise

            self._exit_stack = stack
            self.rsd = rsd
            userspace_tunnel._active_tunnel = self  # type: ignore[assignment]
            userspace_tunnel.USERSPACE_ACTIVE = True
            self._transport_watcher = asyncio.create_task(self._watch_transport_closed(tunnel_result.client))
            return rsd

    async def _watch_transport_closed(self, client: Any) -> None:
        with contextlib.suppress(Exception):
            await client.wait_closed()
        if self._exit_stack is None:
            return
        with contextlib.suppress(Exception):
            await self.aclose()

    async def aclose(self) -> None:
        async with userspace_tunnel._lifecycle_lock():
            if self._exit_stack is None:
                return
            stack, self._exit_stack = self._exit_stack, None
            watcher, self._transport_watcher = self._transport_watcher, None
            if watcher is not None and watcher is not asyncio.current_task():
                watcher.cancel()
            self.rsd = None
            self.tun = None
            if userspace_tunnel._active_tunnel is self:
                userspace_tunnel._active_tunnel = None
                userspace_tunnel.USERSPACE_ACTIVE = False
                _tunnel_service.USE_USERSPACE_TUNNEL = False
            await stack.aclose()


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
            "Seçili iPhone bulunamadı. USB kablosunu kontrol edin veya Wi-Fi yansıtmada telefonun aynı ağda olduğunu doğrulayın; cihazları yenileyin.",
        )
    if isinstance(error, (ConnectionTerminatedError, MuxException, ConnectionError)):
        return (
            "baglanti_koptu",
            "iPhone bağlantısı kesildi. USB kablosunu kontrol edin veya Wi-Fi ağ bağlantısını doğrulayıp tekrar deneyin.",
        )
    if isinstance(error, asyncio.IncompleteReadError):
        return (
            "baglanti_kapandi",
            "iPhone servisi bağlantıyı kapattı (telefon kilitli olabilir veya servis isteği sonlandırdı). Telefonun kilidini açıp tekrar deneyin.",
        )
    if isinstance(error, TSSError):
        return ("tss_hatasi", str(error))
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return (
            "zaman_asimi",
            "iPhone zamanında yanıt vermedi. USB ile bağlıysanız kabloyu kontrol edin; Wi-Fi ile bağlıysanız "
            "telefonun kilidini açın ve bilgisayarla aynı ağda olduğundan emin olun.",
        )
    if isinstance(error, UserspaceTunnelUnavailableError):
        return (
            "tunnel_yok",
            "Bu iPhone'da no-root CoreDevice tüneli kurulamadı. iOS 17.0–17.3 cihazlar Wi-Fi tüneli (Bonjour) gerektirir: "
            "telefon ile bilgisayarın aynı Wi-Fi ağında olduğundan emin olun. iOS 17.4+ cihazlar USB ile çalışır. "
            "Daha yeni bir iOS sürümüne güncelleyebilir veya Wi-Fi yansıtmayı deneyebilirsiniz.",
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

    try:
        import ctypes
        import winreg

        # 1. Akıllı Uygulama Denetimi (SAC)
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\CI\Policy",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as ci_key:
                sac_val, _ = winreg.QueryValueEx(ci_key, "VerifiedAndReputablePolicyState")
                result["smartAppControl"] = int(sac_val)
        except Exception:
            result["smartAppControl"] = None

        # 2. TEMP yazılabilirlik ve Zone.Identifier (Mark of the Web) kontrolü
        temp_ok = False
        try:
            fd, tpath = tempfile.mkstemp(prefix="mirror_probe_", suffix=".tmp")
            os.close(fd)
            with contextlib.suppress(OSError):
                os.remove(tpath)
            temp_ok = True
        except Exception:
            temp_ok = False
        result["tempWritable"] = temp_ok
        result["zoneIdentifier"] = (
            os.path.exists(f"{sys.executable}:Zone.Identifier")
            if getattr(sys, "frozen", False)
            else False
        )

        # 3. Apple / iTunes / Bonjour Windows Hizmetleri (salt okunur winreg + SC_MANAGER_CONNECT)
        services: list[dict[str, Any]] = []
        try:
            advapi = ctypes.windll.advapi32
            advapi.OpenSCManagerW.restype = ctypes.c_void_p
            advapi.OpenSCManagerW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
            advapi.OpenServiceW.restype = ctypes.c_void_p
            advapi.OpenServiceW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32]
            advapi.CloseServiceHandle.argtypes = [ctypes.c_void_p]

            class _ServiceStatus(ctypes.Structure):
                _fields_ = [
                    ("dwServiceType", ctypes.c_uint32),
                    ("dwCurrentState", ctypes.c_uint32),
                    ("dwControlsAccepted", ctypes.c_uint32),
                    ("dwWin32ExitCode", ctypes.c_uint32),
                    ("dwServiceSpecificExitCode", ctypes.c_uint32),
                    ("dwCheckPoint", ctypes.c_uint32),
                    ("dwWaitHint", ctypes.c_uint32),
                ]

            advapi.QueryServiceStatus.restype = ctypes.c_int
            advapi.QueryServiceStatus.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ServiceStatus)]
            status_map = {1: "Stopped", 2: "StartPending", 3: "StopPending", 4: "Running"}
            start_map = {0: "Boot", 1: "System", 2: "Automatic", 3: "Manual", 4: "Disabled"}

            scm = advapi.OpenSCManagerW(None, None, 0x0001)  # SC_MANAGER_CONNECT (yönetici gerekmez)
            try:
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SYSTEM\CurrentControlSet\Services",
                    0,
                    winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                ) as svc_root:
                    idx = 0
                    while True:
                        try:
                            name = winreg.EnumKey(svc_root, idx)
                            idx += 1
                        except OSError:
                            break
                        lname = name.lower()
                        if not any(tok in lname for tok in ("apple", "itunes", "bonjour")):
                            continue
                        try:
                            with winreg.OpenKey(svc_root, name, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as sub:
                                try:
                                    disp, _ = winreg.QueryValueEx(sub, "DisplayName")
                                except OSError:
                                    disp = name
                                try:
                                    start_code, _ = winreg.QueryValueEx(sub, "Start")
                                except OSError:
                                    start_code = None
                            state_str = "Unknown"
                            if scm:
                                hsvc = advapi.OpenServiceW(scm, name, 0x0004)  # SERVICE_QUERY_STATUS
                                if hsvc:
                                    try:
                                        st = _ServiceStatus()
                                        if advapi.QueryServiceStatus(hsvc, ctypes.byref(st)):
                                            state_str = status_map.get(st.dwCurrentState, f"State({st.dwCurrentState})")
                                    finally:
                                        advapi.CloseServiceHandle(hsvc)
                            services.append({
                                "Name": name,
                                "DisplayName": str(disp),
                                "Status": state_str,
                                "StartType": start_map.get(start_code, str(start_code or "")),
                            })
                        except Exception:
                            pass
            finally:
                if scm:
                    advapi.CloseServiceHandle(scm)
        except Exception:
            pass
        result["services"] = services
        result["processes"] = []

        # 4. Apple USB Sürücüsü (usbaapl64.sys / AppleUSB.inf)
        drv_details: list[str] = []
        windir = Path(os.environ.get("WINDIR") or r"C:\Windows")
        if (windir / "System32" / "drivers" / "usbaapl64.sys").is_file():
            drv_details.append("usbaapl64.sys")
        for drv_name in ("USBAAPL64", "AppleLowerFilter", "AppleKmdfFilter"):
            try:
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    rf"SYSTEM\CurrentControlSet\Services\{drv_name}",
                    0,
                    winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                ):
                    if drv_name not in drv_details:
                        drv_details.append(drv_name)
            except OSError:
                pass
        repo_root = windir / "System32" / "DriverStore" / "FileRepository"
        if repo_root.is_dir():
            with contextlib.suppress(OSError):
                for entry in repo_root.iterdir():
                    if not entry.is_dir():
                        continue
                    el = entry.name.lower()
                    if el.startswith("appleusb.inf_"):
                        if "AppleUSB.inf" not in drv_details:
                            drv_details.append("AppleUSB.inf")
                    elif el.startswith("usbaapl"):
                        if "usbaapl64.inf" not in drv_details:
                            drv_details.append("usbaapl64.inf")
        result["usbaapl64Installed"] = bool(drv_details)
        result["appleUsbDriverDetail"] = " / ".join(drv_details) if drv_details else "Yok"

        # 5. Kayıtlı Apple USB Cihazları (VID_05AC — salt okunur Enum\USB)
        devs: list[dict[str, Any]] = []
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Enum\USB",
                0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as usb_root:
                u_idx = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(usb_root, u_idx)
                        u_idx += 1
                    except OSError:
                        break
                    if "vid_05ac" not in sub_name.lower():
                        continue
                    try:
                        with winreg.OpenKey(usb_root, sub_name, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as dev_key:
                            i_idx = 0
                            while True:
                                try:
                                    inst_name = winreg.EnumKey(dev_key, i_idx)
                                    i_idx += 1
                                except OSError:
                                    break
                                try:
                                    with winreg.OpenKey(dev_key, inst_name, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as ik:
                                        try:
                                            desc, _ = winreg.QueryValueEx(ik, "DeviceDesc")
                                        except OSError:
                                            desc = ""
                                        try:
                                            cls, _ = winreg.QueryValueEx(ik, "Class")
                                        except OSError:
                                            cls = ""
                                        try:
                                            svc, _ = winreg.QueryValueEx(ik, "Service")
                                        except OSError:
                                            svc = ""
                                    desc_s = str(desc)
                                    if ";" in desc_s:
                                        desc_s = desc_s.rsplit(";", 1)[-1]
                                    cls_s = str(cls)
                                    if (
                                        "pid_12" in sub_name.lower()
                                        or cls_s.upper() == "WPD"
                                        or any(k in desc_s.lower() for k in ("iphone", "ipad", "apple mobile device"))
                                    ):
                                        devs.append({
                                            "Name": desc_s or sub_name,
                                            "PNPClass": cls_s,
                                            "Status": "OK",
                                            "ConfigManagerErrorCode": 0,
                                            "Service": str(svc),
                                            "PNPDeviceID": f"USB\\{sub_name}\\{inst_name}",
                                        })
                                except Exception:
                                    pass
                    except Exception:
                        pass
        except Exception:
            pass
        result["appleMobileDevices"] = devs
    except Exception as err:
        result["probeError"] = f"{type(err).__name__}: {err}"
    return result


def _evaluate_diagnostic_findings(
    win_diag: dict[str, Any],
    raw_usbmux_devices: list[dict[str, str]],
    bonjour_wifi_devices: Optional[list[dict[str, Any]]] = None,
    bonjour_mobdev2_count: int = 0,
) -> tuple[list[dict[str, str]], str]:
    findings: list[dict[str, str]] = []
    usbmux_open = bool(win_diag.get("usbmuxPortOpen"))
    services = win_diag.get("services") or []
    usbaapl64 = bool(win_diag.get("usbaapl64Installed"))
    devs = win_diag.get("appleMobileDevices") or []
    wifi_bonjour = bonjour_wifi_devices or []

    usb_mux = [d for d in raw_usbmux_devices if d.get("connectionType") == "USB"]
    net_mux = [d for d in raw_usbmux_devices if d.get("connectionType") != "USB"]
    has_wifi = bool(net_mux or wifi_bonjour)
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

    if has_wifi and not usb_mux:
        wifi_count = len({ _udid_key(str(w.get("udid") or "")) for w in wifi_bonjour if w.get("udid") } | { _udid_key(str(n.get("serial") or "")) for n in net_mux if n.get("serial") })
        source_note = "usbmuxd" if net_mux else "doğrudan Bonjour mDNS"
        findings.append({
            "severity": "ok",
            "code": "wifi_ready",
            "title": f"Aynı ağda Wi-Fi üzerinden {max(1, wifi_count)} iPhone algılandı ({source_note}).",
            "solution": (
                "Listeden cihazı seçip 'Yansıtmayı Başlat' diyebilirsiniz; bağlantı Wi-Fi üzerinden kurulur. "
                "Daha hızlı ve kararlı görüntü için USB kablosu takabilirsiniz (uygulama otomatik USB'ye geçer)."
            ),
        })

    if not has_wifi and not usb_mux and bonjour_mobdev2_count > 0:
        findings.append({
            "severity": "warn",
            "code": "wifi_unpaired",
            "title": f"Wi-Fi ağında {bonjour_mobdev2_count} Apple cihazı görülüyor ancak bu bilgisayarla eşleşme kaydı doğrulanamadı.",
            "solution": (
                "Telefonu en az bir kez USB kablosuyla bu bilgisayara bağlayıp kilidini açın ve 'Bu Bilgisayara Güven' deyin. "
                "Eşleşme tamamlandıktan sonra kablo çıkarılsa bile Wi-Fi üzerinden çalışacaktır."
            ),
        })

    if not devs and not usb_mux and not has_wifi and bonjour_mobdev2_count == 0 and usbmux_open:
        findings.append({
            "severity": "info",
            "code": "no_device",
            "title": "Ne USB'de ne de Wi-Fi ağında bağlı iPhone bulunamadı.",
            "solution": (
                "USB: Veri destekli kabloyu takıp iPhone kilidini açın ve 'Bu Bilgisayara Güven' deyin.\n"
                "Wi-Fi: Telefonu en az bir kez USB ile bağlayın (uygulama Wi-Fi bağlantısını otomatik açar); "
                "sonra telefon kilidi açıkken bilgisayarla aynı Wi-Fi ağında olun. Şirket/misafir ağları "
                "cihazlar arası trafiği (mDNS/62078) engelliyorsa Wi-Fi bağlantısı çalışmaz."
            ),
        })

    if usb_mux:
        findings.append({
            "severity": "ok",
            "code": "usb_ready",
            "title": f"usbmuxd üzerinden {len(usb_mux)} USB iPhone algılandı ve hazır.",
            "solution": (
                "Yukarıdaki listeden cihazı seçip 'Yansıtmayı Başlat' butonuna basabilirsiniz. "
                "USB bağlıyken telefonda Wi-Fi bağlantısı otomatik açılır; kabloyu çıkarınca aynı ağda Wi-Fi ile devam edebilirsiniz."
            ),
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
    """Windows USB/sürücü durumu, usbmuxd ve Bonjour mDNS Wi-Fi cihazlarını inceleyip Türkçe tanı sonucu döndürür."""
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

    raw_mobdev2 = await _browse_mobdev2_safe(timeout=1.5)
    bonjour_wifi_devices = await _discover_wifi_tcp_devices(
        instances=raw_mobdev2,
        auto_reveal=False,
        allow_subnet_scan=True,
        force_subnet_scan=True,
    )

    findings, primary_hint = _evaluate_diagnostic_findings(
        win_diag,
        raw_usbmux_devices,
        bonjour_wifi_devices=bonjour_wifi_devices,
        bonjour_mobdev2_count=len(raw_mobdev2),
    )
    log.info(
        "Bağlantı tanılandı: port27015=%s, win_devs=%d, usbmux_raw=%d, mobdev2=%d, wifi_tcp=%d, usbaapl64=%s, bulgu=%s",
        win_diag.get("usbmuxPortOpen"),
        len(win_diag.get("appleMobileDevices") or []),
        len(raw_usbmux_devices),
        len(raw_mobdev2),
        len(bonjour_wifi_devices),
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
        "bonjourMobdev2Count": len(raw_mobdev2),
        "bonjourWifiDevices": [
            {"udid": w.get("udid"), "name": w.get("name"), "ip": w.get("ip")}
            for w in bonjour_wifi_devices
        ],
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
        f"TEMP Klasörü Yazılabilir: {'EVET' if win.get('tempWritable', True) else 'HAYIR'} | Zone.Identifier: {'VAR' if win.get('zoneIdentifier') else 'Yok'}",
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

    lines.append("")
    lines.append(f"--- Wi-Fi (Bonjour mDNS) Cihazları (ham={diag.get('bonjourMobdev2Count', 0)}) ---")
    wifi_devs = diag.get("bonjourWifiDevices") or []
    if wifi_devs:
        for w in wifi_devs:
            lines.append(f"- {w.get('name')} | {w.get('udid')} | {w.get('ip')}")
    else:
        lines.append("(Bonjour üzerinden eşleşmiş Wi-Fi cihazı doğrulanamadı)")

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
    """USB (usbmuxd) ve aynı Wi-Fi ağındaki (usbmuxd/Bonjour mDNS) eşleşmiş Apple cihazlarını listeler."""
    usbmux_ready = await asyncio.to_thread(check_usbmux_port)
    raw_devices: list[Any] = []
    usbmux_error_code: Optional[str] = None
    usbmux_error_msg: Optional[str] = None

    if usbmux_ready:
        try:
            raw_devices = await asyncio.wait_for(list_devices(), timeout=4.0)
        except Exception as error:
            usbmux_error_code, usbmux_error_msg = _translate_device_error(error)
            if usbmux_error_code == "usbmux_yok":
                usbmux_ready = False

    devices_info: list[dict[str, Any]] = []
    seen_entries: dict[str, dict[str, Any]] = {}

    for serial, conn_types in _group_mux_devices(raw_devices):
        # Aynı iPhone hem USB hem Wi-Fi'da görünüyorsa USB tercih edilir (daha hızlı/kararlı).
        conn_type = "USB" if "USB" in conn_types else "Network"
        is_wifi = conn_type == "Network"

        entry: dict[str, Any] = {
            "udid": serial,
            "name": f"iPhone ({serial[:8]}...)",
            "connectionType": "wifi" if is_wifi else "usb",
            "usbAvailable": "USB" in conn_types,
            "wifiAvailable": "Network" in conn_types,
            "wifiSyncEnabled": None,
            "productType": "",
            "productVersion": "",
            "developerMode": None,
            "developerModeRevealed": False,
            "status": "hazir",
            "statusMessage": "Wi-Fi üzerinden bağlı" if is_wifi else "USB ile bağlı",
        }
        lockdown = None
        try:
            lockdown = await asyncio.wait_for(
                create_using_usbmux(serial=serial, connection_type=conn_type, autopair=False),
                timeout=6.0 if is_wifi else 4.0,
            )
            vals = getattr(lockdown, "all_values", {}) or {}
            if is_wifi:
                entry["wifiSyncEnabled"] = True
            else:
                # USB'deyken Wi-Fi bağlantısını açık tut ki kablo çıkınca aynı ağda çalışmaya devam etsin.
                entry["wifiSyncEnabled"] = await _ensure_wifi_connections_enabled(
                    lockdown, _udid_key(str(vals.get("UniqueDeviceID") or serial))
                )
            entry["udid"] = str(vals.get("UniqueDeviceID") or serial)
            entry["name"] = str(vals.get("DeviceName") or entry["name"])
            entry["productType"] = str(vals.get("ProductType") or "")
            entry["productVersion"] = str(vals.get("ProductVersion") or "")

            dev_mode: Optional[bool] = vals.get("DeveloperModeStatus")
            if dev_mode is None and hasattr(lockdown, "get_developer_mode_status"):
                with contextlib.suppress(Exception):
                    dev_mode = await asyncio.wait_for(lockdown.get_developer_mode_status(), timeout=3.0)
            entry["developerMode"] = bool(dev_mode) if dev_mode is not None else None
            udid_key = _udid_key(entry["udid"])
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
                entry["statusMessage"] = "Yansıtmaya hazır (Wi-Fi)" if is_wifi else "Yansıtmaya hazır (USB)"
            else:
                entry["developerModeRevealed"] = False
                entry["status"] = "hazir"
                entry["statusMessage"] = "Bağlı (Geliştirici Modu durumu okunamadı)"
        except Exception as error:
            code, message = _translate_device_error(error)
            if is_wifi and code in ("guven_gerekli", "hata"):
                code = "wifi_eslesme_gerekli"
                message = (
                    "Bu iPhone Wi-Fi'da görünüyor ama bu bilgisayarla eşleşmemiş. Telefonu bir kez USB kablosuyla "
                    "bağlayıp 'Bu Bilgisayara Güven' deyin; sonrasında aynı Wi-Fi ağında kablosuz çalışır."
                )
            entry["status"] = code
            entry["statusMessage"] = message
        finally:
            await _close_lockdown(lockdown)

        devices_info.append(entry)
        seen_entries[_udid_key(entry["udid"])] = entry

    # Windows'ta Bonjour Service yoksa veya ağ 'Public' profildeyse usbmuxd Wi-Fi cihazını gizleyebilir;
    # saf Python mDNS (browse_mobdev2) ile doğrudan Wi-Fi üzerinden eşleşmiş cihazları tara.
    wifi_tcp_found = await _discover_wifi_tcp_devices(
        skip_udid_keys=set(seen_entries.keys()),
        browse_timeout=1.5,
        auto_reveal=auto_reveal,
    )
    for witem in wifi_tcp_found:
        wkey = _udid_key(witem["udid"])
        existing = seen_entries.get(wkey)
        if existing is not None:
            existing["wifiAvailable"] = True
            existing["wifiSyncEnabled"] = True
            continue
        if witem.get("skippedProbe"):
            continue

        dev_mode = witem.get("developerMode")
        revealed = bool(witem.get("developerModeRevealed"))
        if dev_mode is False:
            status = "gelistirici_modu_kapali"
            status_msg = (
                "Geliştirici Modu menüsü telefonda açıldı — Ayarlar'ı kapatıp yeniden açın"
                if revealed
                else "Geliştirici Modu kapalı"
            )
        elif dev_mode is True:
            status = "hazir"
            status_msg = "Yansıtmaya hazır (Wi-Fi)"
        else:
            status = "hazir"
            status_msg = "Wi-Fi üzerinden bağlı (Geliştirici Modu durumu okunamadı)"

        w_entry: dict[str, Any] = {
            "udid": witem["udid"],
            "name": witem["name"],
            "connectionType": "wifi",
            "usbAvailable": False,
            "wifiAvailable": True,
            "wifiSyncEnabled": True,
            "productType": witem.get("productType") or "",
            "productVersion": witem.get("productVersion") or "",
            "developerMode": dev_mode,
            "developerModeRevealed": revealed,
            "status": status,
            "statusMessage": status_msg,
        }
        devices_info.append(w_entry)
        seen_entries[wkey] = w_entry

    # RemotePairing (~/.pymobiledevice3/remote_*) ile eşleşmiş cihazları da tara (iTunes/USB sürücüsü gerektirmez)
    rp_found = await _discover_remote_pairing_devices(skip_udid_keys=set(seen_entries.keys()), timeout=1.5)
    for ritem in rp_found:
        rkey = _udid_key(ritem["udid"])
        existing = seen_entries.get(rkey)
        if existing is not None:
            existing["wifiAvailable"] = True
            existing["remotePairingAvailable"] = True
            continue
        rp_entry: dict[str, Any] = {
            "udid": ritem["udid"],
            "name": ritem["name"],
            "connectionType": "wifi",
            "usbAvailable": False,
            "wifiAvailable": True,
            "wifiSyncEnabled": True,
            "remotePairing": True,
            "remotePairingAvailable": True,
            "productType": ritem.get("productType") or "",
            "productVersion": "",
            "developerMode": True,
            "developerModeRevealed": False,
            "status": "hazir",
            "statusMessage": "Yansıtmaya hazır (Wi-Fi RemotePairing)",
        }
        devices_info.append(rp_entry)
        seen_entries[rkey] = rp_entry

    if not devices_info:
        if not usbmux_ready:
            hint = await _get_cached_zero_device_hint()
            return {
                "usbmuxReady": False,
                "devices": [],
                "error": "iTunes usbmuxd portu (27015) erişilemiyor.",
                "diagnosticHint": hint,
            }
        if usbmux_error_msg:
            hint = await _get_cached_zero_device_hint()
            return {"usbmuxReady": True, "devices": [], "error": usbmux_error_msg, "diagnosticHint": hint}
        raw_summary = [(str(getattr(d, "serial", ""))[:8], str(getattr(d, "connection_type", ""))) for d in raw_devices]
        log.info("USB/Wi-Fi cihaz bulunamadı (ham usbmuxd=%s)", raw_summary)
        diagnostic_hint = await _get_cached_zero_device_hint()
        return {"usbmuxReady": True, "devices": [], "error": None, "diagnosticHint": diagnostic_hint}

    return {"usbmuxReady": usbmux_ready, "devices": devices_info, "error": None, "diagnosticHint": ""}


async def reveal_developer_mode(udid: str) -> dict[str, Any]:
    """Apple AMFI action=0 isteğiyle iPhone Ayarlar'da gizli Geliştirici Modu anahtarını görünür kılar."""
    if not udid or not udid.strip():
        return {"ok": False, "code": "cihaz_secilmedi", "message": "Önce bir iPhone seçin."}

    conn: Optional[_DeviceConnection] = None
    try:
        conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
        lockdown = conn.lockdown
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
        resolved_udid = str((getattr(lockdown, "all_values", {}) or {}).get("UniqueDeviceID") or udid)
        _auto_revealed_udids.add(_udid_key(resolved_udid))
        _auto_revealed_udids.add(_udid_key(udid))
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
        await _close_device_connection(conn)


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


def _encode_screenshot_sync(raw_png: bytes, target_height: int) -> tuple[bytes, int, int, str]:
    """PNG ekran görüntüsünü istenen yüksekliğe küçültüp hızlı JPEG olarak kodlar (fallback modu)."""
    orig_w, orig_h = parse_png_dimensions(raw_png)
    if target_height <= 0 or _PilImage is None:
        return raw_png, orig_w, orig_h, "png"
    try:
        with _PilImage.open(io.BytesIO(raw_png)) as im:
            w, h = im.size
            orig_w, orig_h = int(w), int(h)
            if h > target_height > 0:
                new_h = int(target_height)
                new_w = max(1, int(round(w * (new_h / float(h)))))
                im = im.resize((new_w, new_h), _PilImage.Resampling.BILINEAR)
            if im.mode != "RGB":
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=80)
            return buf.getvalue(), orig_w, orig_h, "jpeg"
    except Exception:
        return raw_png, orig_w, orig_h, "png"


def _remove_epb(data: bytes) -> bytes:
    """HEVC RBSP içindeki emulation prevention baytlarını (0x000003) temizler."""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        if i + 2 < n and data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 3:
            out.extend((0, 0))
            i += 3
        else:
            out.append(data[i])
            i += 1
    return bytes(out)


class _BitReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.bit = 0

    def read(self, n: int) -> int:
        val = 0
        for _ in range(n):
            byte = self.data[self.bit >> 3]
            bit = (byte >> (7 - (self.bit & 7))) & 1
            val = (val << 1) | bit
            self.bit += 1
        return val

    def skip(self, n: int) -> None:
        self.bit += n

    def ue(self) -> int:
        zeros = 0
        while self.read(1) == 0:
            zeros += 1
        if zeros == 0:
            return 0
        return (1 << zeros) - 1 + self.read(zeros)


def _parse_hevc_sps_dimensions(sps_nal: bytes) -> tuple[int, int]:
    """HEVC SPS NAL biriminden aktif görüntü boyutunu (genişlik, yükseklik) ayrıştırır."""
    try:
        if len(sps_nal) <= 2:
            return 0, 0
        rbsp = _remove_epb(sps_nal[2:])
        br = _BitReader(rbsp)
        br.skip(4)  # sps_video_parameter_set_id
        max_sub_layers_minus1 = br.read(3)
        br.skip(1)  # sps_temporal_id_nesting_flag
        # profile_tier_level(1, max_sub_layers_minus1)
        br.skip(2 + 1 + 5 + 32 + 48 + 8)
        sub_profile = [br.read(1) for _ in range(max_sub_layers_minus1)]
        sub_level = [br.read(1) for _ in range(max_sub_layers_minus1)]
        if max_sub_layers_minus1 > 0:
            for _ in range(8 - max_sub_layers_minus1):
                br.skip(2)
        for i in range(max_sub_layers_minus1):
            if sub_profile[i]:
                br.skip(88)
            if sub_level[i]:
                br.skip(8)
        br.ue()  # sps_seq_parameter_set_id
        chroma_format_idc = br.ue()
        if chroma_format_idc == 3:
            br.skip(1)  # separate_colour_plane_flag
        width = br.ue()
        height = br.ue()
        if br.read(1):  # conformance_window_flag
            left, right, top, bottom = br.ue(), br.ue(), br.ue(), br.ue()
            sub_w = 2 if chroma_format_idc in (1, 2) else 1
            sub_h = 2 if chroma_format_idc == 1 else 1
            width -= sub_w * (left + right)
            height -= sub_h * (top + bottom)
        return max(0, int(width)), max(0, int(height))
    except Exception:
        return 0, 0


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
    connectionType: str = ""
    streamMode: str = "image"
    videoCodec: Optional[dict[str, Any]] = None
    maxFps: int = 0
    statusText: str = "Bekleniyor"
    error: Optional[str] = None


class MirrorSession:
    """Tek bir aktif iPhone USB / Wi-Fi yansıtma ve kontrol oturumunu yönetir."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._max_fps: int = 0
        self._target_height: int = 720
        self._stats = MirrorStats(maxFps=self._max_fps)
        self._frame_listeners: set[Callable[[bytes], None]] = set()
        self._frame_listener_modes: dict[Callable[[bytes], None], str] = {}
        self._status_listeners: set[Callable[[dict[str, Any]], Awaitable[None]]] = set()
        self._hid: Optional[_GuardedUniversalHIDService] = None
        self._indigo: Optional[IndigoHIDService] = None
        self._indigo_lock = asyncio.Lock()
        self._rsd: Any = None
        self._clipboard_lock = asyncio.Lock()
        self._touch_service_id: int = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
        self._touch_lock = asyncio.Lock()
        self._last_frame_bytes: Optional[bytes] = None
        self._via: str = "USB"
        self._hevc_ready: bool = False
        self._hevc_config: Optional[dict[str, Any]] = None
        self._hevc_last_au_at: float = 0.0
        self._rtcp_transport: Any = None
        self._rtcp_dest: Optional[tuple[str, int]] = None
        self._local_ssrc: int = 0
        self._remote_ssrc: int = 0
        self._rtp_highest_seq: int = 0
        self._rtp_packets_received: int = 0
        self._last_pli_at: float = 0.0
        self._rtp_last_ts: int = 0
        self._rtp_cur_frame_pkts: int = 0
        self._rtp_last_frame_pkts: int = 0
        self._pli_tasks: set[asyncio.Task] = set()

    def set_max_fps(self, fps: int) -> int:
        clamped = max(0, min(60, int(fps)))
        self._max_fps = clamped
        self._stats.maxFps = clamped
        return clamped

    def set_target_height(self, height: int) -> int:
        allowed = (0, 540, 720, 1080)
        val = int(height)
        self._target_height = val if val in allowed else 720
        return self._target_height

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
        self._frame_listener_modes[on_frame] = "image"
        self._status_listeners.add(on_status)

    def remove_listeners(
        self,
        on_frame: Callable[[bytes], None],
        on_status: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._frame_listeners.discard(on_frame)
        self._frame_listener_modes.pop(on_frame, None)
        self._status_listeners.discard(on_status)

    def set_listener_video_mode(self, on_frame: Callable[[bytes], None], mode: str) -> None:
        clean = "hevc" if mode == "hevc" else "image"
        if on_frame in self._frame_listeners:
            self._frame_listener_modes[on_frame] = clean
        if clean == "hevc":
            # Eski (bayat) bir keyframe'i güncel delta karelerin önüne koymak yeşil makro blok
            # bozulmasına yol açar; hemen taze IDR isteği gönderip temiz referansı bekliyoruz.
            self.request_hevc_keyframe(force=True)

    def _any_image_listener(self) -> bool:
        if not self._frame_listeners:
            return True
        return any(self._frame_listener_modes.get(fn, "image") != "hevc" for fn in self._frame_listeners)

    def _any_hevc_listener(self) -> bool:
        return any(self._frame_listener_modes.get(fn, "image") == "hevc" for fn in self._frame_listeners)

    def request_hevc_keyframe(self, force: bool = False) -> bool:
        # Not: art arda gönderilen PLI'ler cihaz kodlayıcısını kilitleyip akışı
        # tamamen durdurabiliyor. Bu yüzden "force" istekleri bile sert bir alt
        # sınıra tabidir; yoksa istemci hata döngüsü PLI fırtınasına dönüşür.
        now = time.monotonic()
        min_interval = 0.25 if force else 0.65
        if (now - self._last_pli_at) < min_interval:
            return False
        transport = self._rtcp_transport
        dest = self._rtcp_dest
        if transport is None or dest is None or not self._local_ssrc or not self._remote_ssrc:
            return False
        self._last_pli_at = now
        pli = self._build_rtcp_pli()
        with contextlib.suppress(Exception):
            t = asyncio.create_task(transport.sendto(pli, *dest))
            self._pli_tasks.add(t)
            t.add_done_callback(self._pli_tasks.discard)
            return True
        return False

    def _build_rtcp_sdes(self, ssrc: int) -> bytes:
        return struct.pack(
            "!BBHI BBBB",
            0x81,
            0xCA,
            2,
            ssrc & 0xFFFFFFFF,
            0x01,
            0x00,
            0x00,
            0x00,
        )

    def _build_rtcp_rr(self) -> bytes:
        rr = struct.pack(
            "!BBHII BBBB IIII",
            0x81,
            0xC9,
            7,
            self._local_ssrc & 0xFFFFFFFF,
            self._remote_ssrc & 0xFFFFFFFF,
            0,
            0,
            0,
            0,
            self._rtp_highest_seq & 0xFFFFFFFF,
            0,
            0,
            0,
        )
        return rr + self._build_rtcp_sdes(self._local_ssrc)

    def _build_rtcp_pli(self) -> bytes:
        return struct.pack(
            "!BBHII",
            0x81,
            0xCE,
            2,
            self._local_ssrc & 0xFFFFFFFF,
            self._remote_ssrc & 0xFFFFFFFF,
        )

    def _build_rctl_packet(self) -> bytes:
        ts = self._rtp_last_ts & 0xFFFFFFFF
        w2 = ((ts >> 8) & 0xFFFF) << 16
        w3 = self._rtp_last_frame_pkts & 0xFFFFFFFF
        arrival_ms = (ts // 24) & 0xFFFF
        w4 = (arrival_ms << 16) | 0
        w5 = ((self._rtp_packets_received & 0xFFFF) << 16) | 0xEA61
        return struct.pack(
            "!BBHI4sI IIII",
            0x80,
            0xCC,
            7,
            self._local_ssrc & 0xFFFFFFFF,
            b"RCTL",
            0x85000004,
            w2,
            w3,
            w4,
            w5,
        )

    def _build_rctl_companion_packet(self) -> bytes:
        return struct.pack(
            "!BBHI I I",
            0x80,
            0xCC,
            3,
            self._local_ssrc & 0xFFFFFFFF,
            5,
            self._rtp_last_ts & 0xFFFFFFFF,
        )

    async def _rctl_feedback_loop(self, transport: Any) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                return
            if self._rtcp_dest is None or self._rtp_packets_received == 0 or not self._local_ssrc:
                continue
            try:
                await transport.sendto(self._build_rctl_packet(), *self._rtcp_dest)
            except Exception:
                return

    async def _rtcp_keepalive_loop(self, transport: Any) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                return
            if self._rtcp_dest is None or self._rtp_packets_received == 0:
                continue
            try:
                await transport.sendto(self._build_rtcp_rr(), *self._rtcp_dest)
            except Exception:
                return

    async def _broadcast_status(self) -> None:
        payload = self.snapshot()
        for listener in list(self._status_listeners):
            with contextlib.suppress(Exception):
                await listener(payload)

    def _broadcast_frame(self, frame_bytes: bytes, kind: str = "image") -> None:
        if kind == "image":
            self._last_frame_bytes = frame_bytes
        for listener in list(self._frame_listeners):
            target_mode = self._frame_listener_modes.get(listener, "image")
            if target_mode == kind:
                with contextlib.suppress(Exception):
                    listener(frame_bytes)

    def _hevc_stream_alive(self, max_age: float = 4.5) -> bool:
        """HEVC akışı son ``max_age`` saniye içinde kare ürettiyse True döner."""
        if not self._hevc_ready or self._hevc_last_au_at <= 0.0:
            return False
        return (time.monotonic() - self._hevc_last_au_at) <= max_age

    def hevc_stream_alive(self) -> bool:
        """Sunucunun anahtar kare isteklerini boşa PLI'ye çevirmemesi için canlılık bilgisi."""
        return self._hevc_stream_alive()

    def _broadcast_fallback_frame(self, frame_bytes: bytes) -> None:
        """HEVC tıkandığında HEVC istemcilerine düşük hızlı PNG/JPEG yedek kare gönderir."""
        for listener in list(self._frame_listeners):
            if self._frame_listener_modes.get(listener, "image") != "hevc":
                continue
            with contextlib.suppress(Exception):
                listener(frame_bytes)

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
                statusText="iPhone'a bağlanılıyor (USB veya Wi-Fi üzerinden)...",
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
        if self._indigo is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._indigo.close(), timeout=1.5)
        self._indigo = None
        self._rsd = None
        self._last_frame_bytes = None
        self._hevc_ready = False
        self._hevc_config = None
        self._hevc_last_au_at = 0.0
        self._rtcp_transport = None
        self._rtcp_dest = None
        if self._stats.state != "error":
            self._stats.state = "idle"
            self._stats.statusText = "Yansıtma durduruldu"
        self._stats.fps = 0.0
        self._stats.videoCodec = None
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
            log.warning("%s dokunma gönderilemedi: %s", self._via, err)
            await self._set_status(
                touchAvailable=False,
                touchMessage=f"{self._via} dokunma oturumu kapandı; ekran yansıtma devam ediyor.",
            )
            return False

    async def press_hardware_button(self, action: str) -> dict[str, Any]:
        """Gerçek iOS donanım tuşu (IndigoHIDService: home / switcher / lock / vol_up / vol_down)."""
        act = (action or "").strip().lower()
        button_map: dict[str, tuple[int, int, float]] = {
            "home": (0x0C, 0x40, 0.05),
            "lock": (0x0C, 0x30, 0.50),
            "vol_up": (0x0C, 0xE9, 0.05),
            "vol_down": (0x0C, 0xEA, 0.05),
        }
        if act != "switcher" and act not in button_map:
            return {"ok": False, "message": f"Bilinmeyen tuş: {action}"}
        rsd = self._rsd
        if rsd is None or self._stats.state != "running":
            return {"ok": False, "message": "Aktif yansıtma oturumu yok."}
        try:
            async with self._indigo_lock:
                if self._indigo is None:
                    indigo = IndigoHIDService(rsd)
                    await asyncio.wait_for(indigo.__aenter__(), timeout=4.0)
                    self._indigo = indigo
                indigo = self._indigo
                if act == "switcher":
                    # Uygulama Değiştirici: IndigoHID üzerinden çift Home basışı (Face ID cihazlarda da çalışır)
                    for i in range(2):
                        await asyncio.wait_for(indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_DOWN), timeout=2.0)
                        await asyncio.sleep(0.05)
                        await asyncio.wait_for(indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_UP), timeout=2.0)
                        if i == 0:
                            await asyncio.sleep(0.08)
                else:
                    usage_page, usage_code, hold_s = button_map[act]
                    await asyncio.wait_for(indigo.send_button(usage_page, usage_code, HID_BUTTON_STATE_DOWN), timeout=2.0)
                    await asyncio.sleep(hold_s)
                    await asyncio.wait_for(indigo.send_button(usage_page, usage_code, HID_BUTTON_STATE_UP), timeout=2.0)
            return {"ok": True, "action": act}
        except Exception as err:
            log.warning("IndigoHID donanım tuşu (%s) gönderilemedi: %s", act, err)
            if self._indigo is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._indigo.close(), timeout=1.0)
                self._indigo = None
            return {"ok": False, "message": f"Donanım tuşu gönderilemedi: {err}"}

    async def paste_text(self, text: str) -> dict[str, Any]:
        rsd = self._rsd
        if rsd is None or not self._stats.clipboardAvailable or self._stats.state != "running":
            return {"ok": False, "message": f"{self._via} pano erişimi bu oturumda etkin değil."}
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

        # HID dokunma + HEVC 60 FPS video akışı (DisplayService medya yetkilendirmesi gerektirir; iOS < 27'de 9021 verebilir)
        display = None
        stream_session_id = None
        try:
            stream_session_id = uuid.uuid4()
            sender_ip = rsd.service.address[0]

            # Xcode Mirror uyumluluğu: aynı client_session_id ile eşlikçi ses oturumu açmak,
            # iOS coredeviced/AVConference medya yöneticisinin video kodlayıcısını ikinci sınıf
            # tekil istemci sayıp hızlı geçişlerde bit hızını kısmasını önler.
            try:
                audio_svc = DisplayService(rsd)
                await asyncio.wait_for(audio_svc.__aenter__(), timeout=4.0)
                owned_resources.append(("service", audio_svc))
                audio_transport, audio_recv_ip = open_media_receiver(audio_svc, (2 * 1024 * 1024, 1 * 1024 * 1024))
                owned_resources.append(("socket", audio_transport))
                aud_ans = await asyncio.wait_for(
                    audio_svc.start_audio_stream(
                        receiver_ip=audio_recv_ip,
                        receiver_port=audio_transport.port,
                        sender_ip=sender_ip,
                        client_session_id=stream_session_id,
                    ),
                    timeout=4.0,
                )
                owned_resources.append(("display_stop", (audio_svc, stream_session_id)))
                aud_cfg = (aud_ans or {}).get("connection", {}).get("streamConfig", {}) if isinstance(aud_ans, dict) else {}
                aud_src_port = int(aud_cfg.get("SourcePort", 0) or 0)
                aud_local_ssrc = int(aud_cfg.get("RemoteSSRC", 0) or 0)
                aud_remote_ssrc = int(aud_cfg.get("LocalSSRC", 0) or 0)
                aud_highest_seq = 0

                async def _audio_drain_loop() -> None:
                    nonlocal aud_highest_seq
                    while not self._stop_event.is_set():
                        try:
                            pkt_a = await asyncio.wait_for(audio_transport.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        except Exception:
                            break
                        if pkt_a and len(pkt_a) >= 12 and not (64 <= (pkt_a[1] & 0x7F) <= 95):
                            seq_a = int.from_bytes(pkt_a[2:4], "big")
                            cyc_a = (aud_highest_seq >> 16) & 0xFFFF
                            last16_a = aud_highest_seq & 0xFFFF
                            if seq_a < last16_a and (last16_a - seq_a) > 0x8000:
                                cyc_a = (cyc_a + 1) & 0xFFFF
                            aud_highest_seq = (cyc_a << 16) | seq_a

                async def _audio_rtcp_loop() -> None:
                    while not self._stop_event.is_set():
                        try:
                            await asyncio.sleep(1.0)
                        except asyncio.CancelledError:
                            return
                        rr_a = struct.pack(
                            "!BBHII BBBB IIII",
                            0x81, 0xC9, 7,
                            aud_local_ssrc & 0xFFFFFFFF,
                            aud_remote_ssrc & 0xFFFFFFFF,
                            0, 0, 0, 0,
                            aud_highest_seq & 0xFFFFFFFF,
                            0, 0, 0,
                        ) + self._build_rtcp_sdes(aud_local_ssrc)
                        try:
                            await audio_transport.sendto(rr_a, sender_ip, aud_src_port)
                        except Exception:
                            return

                owned_resources.append(("task", asyncio.create_task(_audio_drain_loop())))
                if aud_src_port and aud_local_ssrc and aud_remote_ssrc:
                    owned_resources.append(("task", asyncio.create_task(_audio_rtcp_loop())))
            except Exception as aud_err:
                log.debug("Eşlikçi ses oturumu atlandı (isteğe bağlı): %s", aud_err)

            display = DisplayService(rsd)
            await asyncio.wait_for(display.__aenter__(), timeout=5.0)
            owned_resources.append(("service", display))

            transport, receiver_ip = open_media_receiver(display, (8 * 1024 * 1024, 4 * 1024 * 1024))
            owned_resources.append(("socket", transport))
            answer = await asyncio.wait_for(
                display.start_video_stream(
                    receiver_ip=receiver_ip,
                    receiver_port=transport.port,
                    sender_ip=sender_ip,
                    display_id=1,
                    client_session_id=stream_session_id,
                    allow_rtcp_fb=False,
                    ltrp_enabled=False,
                    fec_enabled=True,
                ),
                timeout=6.0,
            )
            owned_resources.append(("display_stop", (display, stream_session_id)))

            stream_cfg = (answer or {}).get("connection", {}).get("streamConfig", {}) if isinstance(answer, dict) else {}
            cfg_w = int(stream_cfg.get("CustomWidth", 0) or 0)
            cfg_h = int(stream_cfg.get("CustomHeight", 0) or 0)
            source_port = int(stream_cfg.get("SourcePort", 0) or 0)
            self._local_ssrc = int(stream_cfg.get("RemoteSSRC", 0) or 0)
            self._remote_ssrc = int(stream_cfg.get("LocalSSRC", 0) or 0)
            self._rtp_highest_seq = 0
            self._rtp_packets_received = 0
            self._rtp_last_ts = 0
            self._rtp_cur_frame_pkts = 0
            self._rtp_last_frame_pkts = 0
            self._rtcp_transport = transport
            self._rtcp_dest = (sender_ip, source_port) if source_port else None
            if self._rtcp_dest is not None and self._local_ssrc and self._remote_ssrc:
                rtcp_task = asyncio.create_task(self._rtcp_keepalive_loop(transport))
                owned_resources.append(("task", rtcp_task))
                # RCTL is intentionally disabled over userspace tunnels: timing jitter
                # triggers iOS AVConference resolution-collapse (29 FPS, top-left shrink
                # with gray padding), so we do not start _rctl_feedback_loop here.

            async def _hevc_rtp_loop() -> None:
                fu_buffer = bytearray()
                current_au: list[bytes] = []
                au_is_key = False
                au_is_cra = False
                au_has_vcl = False
                au_has_rasl = False
                au_first_slice_ok = False
                nals: list[bytes] = []
                last_seq: Optional[int] = None
                cur_au_ts: Optional[int] = None
                au_corrupt = False
                wait_for_idr = True
                reset_next_key = False
                skip_rasl_after_cra = False
                last_param_key: Optional[tuple[bytes, bytes, bytes]] = None
                vps: Optional[bytes] = None
                sps: Optional[bytes] = None
                pps: Optional[bytes] = None
                hevc_win_start = time.monotonic()
                hevc_win_count = 0
                hevc_total = 0
                hevc_last_au_t = hevc_win_start
                hevc_last_status_t = hevc_win_start
                last_stall_pli_t = 0.0
                delta_bytes_win: deque[tuple[float, int]] = deque()
                stats_pkts = 0
                stats_gaps = 0
                stats_dropped_aus = 0
                stats_last_log_t = hevc_win_start

                async def _decoder_refresh_loop() -> None:
                    """Hızlı geçiş sırasında (1 sn'de bir önleyici IDR) ve hareket biter bitmez
                    (0.42 sn durulma sonrası garantili IDR) tam Retina çözünürlüğe geri döndürür."""
                    motion_threshold_bps = 180_000
                    active_interval = 1.0
                    settle_quiet = 0.42
                    heartbeat = 8.0
                    quiet_since: Optional[float] = None
                    motion_active = False
                    motion_started_t = 0.0
                    while not self._stop_event.is_set():
                        try:
                            await asyncio.sleep(0.1)
                        except asyncio.CancelledError:
                            return
                        if not self._hevc_ready or not self._any_hevc_listener():
                            continue
                        now_r = time.monotonic()
                        cutoff_r = now_r - 1.0
                        while delta_bytes_win and delta_bytes_win[0][0] < cutoff_r:
                            delta_bytes_win.popleft()
                        win_bps = sum(sz for _, sz in delta_bytes_win)
                        cur_active = win_bps >= motion_threshold_bps
                        if cur_active and not motion_active:
                            motion_started_t = now_r
                        motion_active = cur_active
                        if cur_active:
                            quiet_since = None
                        elif quiet_since is None:
                            quiet_since = now_r

                        since_pli = now_r - self._last_pli_at
                        if since_pli < 0.65:
                            continue
                        quiet_for = None if quiet_since is None else (now_r - quiet_since)
                        active_due = (
                            cur_active
                            and motion_started_t > 0.0
                            and (now_r - motion_started_t) >= active_interval
                            and since_pli >= active_interval
                        )
                        settled_due = (
                            quiet_since is not None
                            and quiet_for is not None
                            and quiet_for >= settle_quiet
                            and self._last_pli_at < quiet_since
                        )
                        heartbeat_due = quiet_for is not None and since_pli >= heartbeat
                        if active_due or settled_due or heartbeat_due:
                            self.request_hevc_keyframe()

                refresh_task = asyncio.create_task(_decoder_refresh_loop())

                try:
                 while not self._stop_event.is_set():
                    try:
                        data = await asyncio.wait_for(transport.recv(), timeout=0.5)
                    except asyncio.TimeoutError:
                        now_t = time.monotonic()
                        if wait_for_idr:
                            silent_for = now_t - hevc_last_au_t
                            interval = 1.0 if silent_for < 10.0 else 5.0
                            if now_t - last_stall_pli_t >= interval:
                                last_stall_pli_t = now_t
                                self.request_hevc_keyframe()
                        continue
                    except Exception:
                        break
                    if not data or len(data) < 12:
                        continue
                    pt = data[1] & 0x7F
                    if 64 <= pt <= 95:
                        continue
                    marker = (data[1] >> 7) & 1
                    cc = data[0] & 0x0F
                    header_len = 12 + cc * 4
                    if data[0] & 0x10:
                        if header_len + 4 > len(data):
                            continue
                        ext_len = int.from_bytes(data[header_len + 2 : header_len + 4], "big")
                        header_len += 4 + ext_len * 4
                    if header_len >= len(data):
                        continue
                    payload = data[header_len:]

                    seq = int.from_bytes(data[2:4], "big")
                    rtp_ts = int.from_bytes(data[4:8], "big")
                    stats_pkts += 1
                    self._rtp_packets_received += 1
                    self._rtp_last_ts = rtp_ts
                    self._rtp_cur_frame_pkts += 1
                    cur_ext = self._rtp_highest_seq
                    cycles = (cur_ext >> 16) & 0xFFFF
                    last_seq16 = cur_ext & 0xFFFF
                    if seq < last_seq16 and (last_seq16 - seq) > 0x8000:
                        cycles = (cycles + 1) & 0xFFFF
                    new_ext = (cycles << 16) | seq
                    if cur_ext == 0 or ((new_ext - cur_ext) & 0xFFFFFFFF) < 0x80000000:
                        self._rtp_highest_seq = new_ext

                    # Yeni RTP timestamp'e geçildiyse ve önceki AU'nun marker'ı hiç
                    # gelmediyse eski yarım AU'yu çöpe atıp temiz yeni AU başlat.
                    if cur_au_ts is not None and rtp_ts != cur_au_ts and (current_au or fu_buffer or au_corrupt):
                        fu_buffer.clear()
                        current_au.clear()
                        au_is_key = False
                        au_is_cra = False
                        au_has_vcl = False
                        au_has_rasl = False
                        au_first_slice_ok = False
                        au_corrupt = False
                        wait_for_idr = True
                        self.request_hevc_keyframe()

                    if last_seq is None:
                        last_seq = seq
                    else:
                        delta = (seq - last_seq) & 0xFFFF
                        if delta != 1:
                            stats_gaps += 1
                            au_corrupt = True
                            wait_for_idr = True
                            fu_buffer.clear()
                            current_au.clear()
                            au_is_key = False
                            au_is_cra = False
                            au_has_vcl = False
                            au_has_rasl = False
                            au_first_slice_ok = False
                            self.request_hevc_keyframe()
                        if 0 < delta < 0x8000:
                            last_seq = seq

                    cur_au_ts = rtp_ts

                    if len(payload) >= 2:
                        p_nt = (payload[0] >> 1) & 0x3F
                        if p_nt == 49:  # HEVC FU
                            if len(payload) < 3:
                                au_corrupt = True
                                wait_for_idr = True
                                self.request_hevc_keyframe()
                                continue
                            fu_start = bool(payload[2] & 0x80)
                            if not fu_start and not fu_buffer:
                                au_corrupt = True
                                wait_for_idr = True
                                self.request_hevc_keyframe()
                                if marker:
                                    stats_dropped_aus += 1
                                    current_au.clear()
                                    au_is_key = False
                                    au_is_cra = False
                                    au_has_vcl = False
                                    au_has_rasl = False
                                    au_first_slice_ok = False
                                    au_corrupt = False
                                    cur_au_ts = None
                                continue

                    nals.clear()
                    depacketize_hevc(payload, fu_buffer, nals)
                    for nal in nals:
                        if not nal:
                            continue
                        nt = (nal[0] >> 1) & 0x3F
                        if nt == _HEVC_NAL_VPS:
                            vps = nal
                        elif nt == _HEVC_NAL_SPS:
                            sps = nal
                        elif nt == _HEVC_NAL_PPS:
                            pps = nal
                        if _is_key_nal(nt):
                            au_is_key = True
                            if nt == 21:  # CRA_NUT
                                au_is_cra = True
                        if nt in (8, 9):  # RASL_N / RASL_R
                            au_has_rasl = True
                        if nt <= 31:
                            is_first_slice = len(nal) > 2 and bool(nal[2] & 0x80)
                            if not au_has_vcl:
                                if is_first_slice:
                                    au_first_slice_ok = True
                                    au_has_vcl = True
                                else:
                                    # İlk VCL dilimi kayıp: yarım kareyi asla decode etme.
                                    au_corrupt = True
                                    wait_for_idr = True
                                    self.request_hevc_keyframe()
                            elif is_first_slice:
                                # Yeni resim başlıyor ama önceki AU'nun marker biti hiç
                                # gelmediyse (kayıp paket) iki AU'yu birleştirmeyiz.
                                au_corrupt = True
                                wait_for_idr = True
                                fu_buffer.clear()
                                current_au.clear()
                                au_is_key = False
                                au_is_cra = False
                                au_has_rasl = False
                                au_first_slice_ok = False
                                self.request_hevc_keyframe()
                        current_au.append(nal)

                    if vps is not None and sps is not None and pps is not None:
                        param_key = (vps, sps, pps)
                        if param_key != last_param_key:
                            try:
                                codec_str = hevc_codec_string_from_sps(sps)
                                hvcc = hevc_decoder_configuration_record(vps, sps, pps)
                                sw, sh = _parse_hevc_sps_dimensions(sps)
                                if sw <= 0 or sh <= 0:
                                    sw, sh = cfg_w, cfg_h
                                self._hevc_config = {
                                    "codec": codec_str,
                                    "description": base64.b64encode(hvcc).decode("ascii"),
                                    "codedWidth": sw,
                                    "codedHeight": sh,
                                }
                                self._stats.videoCodec = dict(self._hevc_config)
                                last_param_key = param_key
                                reset_next_key = True
                                await self._broadcast_status()
                            except Exception as codec_err:
                                log.info("HEVC codec ayrıştırma hatası: %s", codec_err)

                    if marker:
                        now = time.monotonic()
                        self._rtp_last_frame_pkts = self._rtp_cur_frame_pkts
                        self._rtp_cur_frame_pkts = 0
                        if au_corrupt:
                            stats_dropped_aus += 1
                            wait_for_idr = True
                            fu_buffer.clear()
                            current_au.clear()
                            self.request_hevc_keyframe()
                        elif current_au and au_has_vcl and au_first_slice_ok and self._hevc_config is not None:
                            if wait_for_idr:
                                if au_is_key:
                                    wait_for_idr = False
                                    skip_rasl_after_cra = au_is_cra
                            if not wait_for_idr:
                                # CRA sonrası gelen RASL kareleri kayıp referanslara
                                # baktığı için yeşil/gri blok bozulması yapar; atlıyoruz.
                                if skip_rasl_after_cra and au_has_rasl and not au_is_key:
                                    pass
                                else:
                                    if not au_is_key:
                                        skip_rasl_after_cra = False
                                    out_nals = current_au
                                    if au_is_key and vps is not None and sps is not None and pps is not None:
                                        nal_types = {(n[0] >> 1) & 0x3F for n in current_au if n}
                                        prefix: list[bytes] = []
                                        if _HEVC_NAL_VPS not in nal_types:
                                            prefix.append(vps)
                                        if _HEVC_NAL_SPS not in nal_types:
                                            prefix.append(sps)
                                        if _HEVC_NAL_PPS not in nal_types:
                                            prefix.append(pps)
                                        if prefix:
                                            out_nals = prefix + current_au
                                    au_bytes = b"".join(len(n).to_bytes(4, "big") + n for n in out_nals)
                                    tag = b"\x04" if (au_is_key and reset_next_key) else (b"\x02" if au_is_key else b"\x03")
                                    pkt = tag + au_bytes
                                    if au_is_key:
                                        reset_next_key = False
                                    # IDR beklerken delta göndermiyoruz; bu sayede eksik
                                    # referanslı kareler istemcide mozaik/leke oluşturmaz.
                                    self._hevc_ready = True
                                    self._hevc_last_au_at = now
                                    self._broadcast_frame(pkt, kind="hevc")

                                    # Yalnızca DELTA karelerini hareket penceresine say:
                                    # ~250 KB'lık zorlanmış IDR'ları saymak sahte hareket algısı
                                    # ve kendi kendini tetikleyen PLI fırtınası yaratır.
                                    if not au_is_key:
                                        delta_bytes_win.append((now, len(au_bytes)))
                                    cutoff_t = now - 1.0
                                    while delta_bytes_win and delta_bytes_win[0][0] < cutoff_t:
                                        delta_bytes_win.popleft()

                                    hevc_total += 1
                                    hevc_win_count += 1
                                    au_dt_ms = (now - hevc_last_au_t) * 1000.0
                                    hevc_last_au_t = now
                                    elapsed = now - hevc_win_start
                                    fps = self._stats.fps
                                    if elapsed >= 0.8:
                                        fps = hevc_win_count / elapsed
                                        hevc_win_start = now
                                        hevc_win_count = 0

                                    if not self._any_image_listener() and self._any_hevc_listener():
                                        self._stats.streamMode = "hevc"
                                        self._stats.fps = round(fps, 1)
                                        self._stats.frames = hevc_total
                                        self._stats.latencyMs = round(min(au_dt_ms, 999.0), 1)
                                        if (hevc_total == 1) or (now - hevc_last_status_t >= 0.8):
                                            hevc_last_status_t = now
                                            await self._broadcast_status()
                        if now - stats_last_log_t >= 10.0:
                            if stats_gaps or stats_dropped_aus:
                                log.info(
                                    "HEVC RTP stats (10s): pkts=%d gaps=%d dropped_aus=%d",
                                    stats_pkts,
                                    stats_gaps,
                                    stats_dropped_aus,
                                )
                            stats_pkts = 0
                            stats_gaps = 0
                            stats_dropped_aus = 0
                            stats_last_log_t = now
                        current_au.clear()
                        au_is_key = False
                        au_is_cra = False
                        au_corrupt = False
                        au_has_vcl = False
                        au_has_rasl = False
                        au_first_slice_ok = False
                        cur_au_ts = None
                finally:
                    refresh_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await refresh_task

                if not self._stop_event.is_set():
                    # RTP döngüsü beklenmedik şekilde bittiyse HEVC'i ölü say:
                    # ekran görüntüsü yedeği devreye girsin, istemci donmasın.
                    self._hevc_ready = False
                    self._hevc_last_au_at = 0.0
                    log.warning("HEVC RTP akışı kesildi; PNG/JPEG yedek moduna geçiliyor.")

            drain_task = asyncio.create_task(_hevc_rtp_loop())
            owned_resources.append(("task", drain_task))

            hid = _GuardedUniversalHIDService(rsd)
            await asyncio.wait_for(hid.__aenter__(), timeout=5.0)
            owned_resources.append(("service", hid))
            self._hid = hid
            self._touch_service_id = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            try:
                indigo = IndigoHIDService(rsd)
                await asyncio.wait_for(indigo.__aenter__(), timeout=4.0)
                owned_resources.append(("service", indigo))
                self._indigo = indigo
            except Exception as indigo_err:
                log.debug("IndigoHIDService önceden açılamadı (tuşta tekrar denenecek): %s", indigo_err)
            await self._set_status(
                touchAvailable=True,
                touchMessage=f"{self._via} Dokunma Etkin (Fare ile ekrana tıklayıp sürükleyebilirsiniz)",
            )
        except CoreDeviceError as err:
            detail = str(err)
            if "9021" in detail:
                msg = (
                    f"{self._via} dokunma bu iOS sürümünde ({product_version or 'mevcut'}) desteklenmiyor; "
                    "ekran yansıtma sorunsuz devam ediyor. Fare/klavye için Bluetooth AssistiveTouch kullanabilirsiniz."
                )
            else:
                msg = f"{self._via} dokunma başlatılamadı; ekran yansıtma devam ediyor."
            await self._set_status(touchAvailable=False, touchMessage=msg)
        except Exception as err:
            log.info("%s HID dokunma devre dışı (yansıtma devam ediyor): %s", self._via, err)
            await self._set_status(
                touchAvailable=False,
                touchMessage=f"{self._via} dokunma bu cihaz/sürümde kullanılamıyor; ekran yansıtma devam ediyor.",
            )

        return owned_resources

    async def _run_session(self, udid: str) -> None:
        conn: Optional[_DeviceConnection] = None
        tunnel: Any = None
        rsd = None
        hub = None
        screenshot_svc = None
        legacy_screenshot = None
        extra_resources: list[Any] = []
        stage = "Bağlantı"
        is_wifi = False
        self._hevc_ready = False
        self._hevc_config = None
        self._hevc_last_au_at = 0.0
        self._rtcp_transport = None
        self._rtcp_dest = None

        try:
            await self._set_status(statusText="iPhone bağlantısı aranıyor (USB veya Wi-Fi)...")
            rp_target: Optional[tuple[str, str, int]] = None
            try:
                conn = await _open_device_lockdown(
                    udid,
                    autopair_usb=True,
                    start_heartbeat_for_wifi=True,
                    timeout=12.0,
                )
            except (DeviceNotFoundError, NotPairedError, ConnectionFailedToUsbmuxdError):
                rp_target = await _find_remote_pairing_target(udid)
                if rp_target is None:
                    raise

            if conn is not None:
                lockdown = conn.lockdown
                is_wifi = conn.is_wifi
                self._via = conn.via_label
                await self._set_status(
                    connectionType="wifi" if is_wifi else "usb",
                    statusText=f"iPhone'a {self._via} üzerinden bağlanılıyor...",
                )

                stage = "Cihaz eşleştirme"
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

                frame_timeout = 12.0 if is_wifi else 6.0
                if major >= 17 or major == 0:
                    stage = f"{self._via} tüneli kurulumu"
                    await self._set_status(statusText=f"{self._via} userspace tüneli (Admin gerekmez) kuruluyor...")
                    if conn.transport == "usb":
                        await _close_device_connection(conn)
                        conn = None
                        tunnel = userspace_tunnel.UserspaceRsdTunnel(serial=udid, autopair=True)
                        rsd = await asyncio.wait_for(tunnel.aopen(), timeout=20.0)
                    else:
                        tunnel = _LockdownUserspaceTunnel(lockdown)
                        rsd = await asyncio.wait_for(tunnel.aopen(), timeout=30.0)
                    self._rsd = rsd
            else:
                assert rp_target is not None
                is_wifi = True
                self._via = "Wi-Fi (RemotePairing)"
                frame_timeout = 12.0
                major = 17
                stage = "Wi-Fi RemotePairing tüneli"
                await self._set_status(
                    connectionType="wifi",
                    statusText="Wi-Fi RemotePairing tüneli kuruluyor...",
                )
                tunnel = _RemotePairingUserspaceTunnel(*rp_target)
                rsd = await asyncio.wait_for(tunnel.aopen(), timeout=30.0)
                self._rsd = rsd
                peer_props = (getattr(rsd, "peer_info", {}) or {}).get("Properties", {}) or {}
                meta = _read_remote_pairing_record_meta(_udid_key(udid))
                device_name = str(
                    peer_props.get("DeviceName")
                    or _remote_pairing_names.get(_udid_key(udid))
                    or meta.get("peer_name")
                    or udid
                )
                product_version = str(getattr(rsd, "product_version", "") or peer_props.get("OSVersion") or "")
                major = _parse_major_version(product_version) or 17
                await self._set_status(deviceName=device_name, productVersion=product_version)

            if major >= 17 or major == 0:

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
                    statusText=f"{self._via} üzerinden canlı ekran yansıtılıyor",
                    error=None,
                )

                frame_window_start = time.monotonic()
                frame_window_count = 0
                total_frames = 0
                last_sent_frame: Optional[bytes] = None
                last_status_at = frame_window_start

                while not self._stop_event.is_set():
                    hevc_direct = (
                        total_frames >= 1
                        and self._hevc_stream_alive()
                        and self._any_hevc_listener()
                        and not self._any_image_listener()
                    )
                    if hevc_direct:
                        # HEVC akıyor: pahalı ekran görüntüsü döngüsünü duraklat,
                        # ama akışın canlılığını düzenli aralıklarla kontrol et.
                        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                            await asyncio.wait_for(self._stop_event.wait(), timeout=0.25)
                        continue

                    # HEVC bekleniyor ya da tıkandı: istemci donmuş kalmasın diye
                    # düşük hızlı PNG/JPEG kareleri yedek olarak gönderilir.
                    hevc_fallback = (
                        self._any_hevc_listener()
                        and not self._any_image_listener()
                        and not self._hevc_stream_alive()
                    )
                    if hevc_fallback:
                        ll_age = (
                            time.monotonic() - self._hevc_last_au_at
                            if self._hevc_last_au_at > 0.0
                            else 0.0
                        )
                        # Uzun süre sessiz kalan cihaza PLI yağdırmayız.
                        if ll_age < 10.0:
                            self.request_hevc_keyframe()

                    t0 = time.perf_counter()
                    raw = await asyncio.wait_for(channel.invoke("takeScreenshot"), timeout=frame_timeout)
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
                        encoded, w, h, img_mode = await asyncio.to_thread(
                            _encode_screenshot_sync, data, self._target_height
                        )
                        self._stats.width = w or self._stats.width
                        self._stats.height = h or self._stats.height
                        if not hevc_fallback:
                            self._stats.streamMode = img_mode
                        total_frames += 1
                        frame_window_count += 1
                        last_sent_frame = data
                        self._broadcast_frame(encoded, kind="image")
                        if hevc_fallback:
                            self._broadcast_fallback_frame(encoded)

                    now = time.monotonic()
                    elapsed = now - frame_window_start
                    fps = self._stats.fps
                    if elapsed >= 0.8:
                        fps = frame_window_count / elapsed
                        frame_window_start = now
                        frame_window_count = 0

                    if not (
                        self._hevc_stream_alive()
                        and self._any_hevc_listener()
                        and not self._any_image_listener()
                    ):
                        self._stats.latencyMs = round(latency_ms, 1)
                        self._stats.fps = round(fps, 1)
                        self._stats.frames = total_frames
                        self._stats.maxFps = self._max_fps

                        if (changed and total_frames == 1) or (now - last_status_at >= 0.8):
                            last_status_at = now
                            await self._broadcast_status()

                    if hevc_fallback:
                        target_dt = 0.35 if ll_age < 10.0 else 1.0
                    elif self._max_fps > 0:
                        target_dt = 1.0 / self._max_fps
                    else:
                        target_dt = 0.0
                    remaining = target_dt - (time.perf_counter() - t0)
                    if remaining > 0.002:
                        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                            await asyncio.wait_for(self._stop_event.wait(), timeout=remaining)
            else:
                # iOS <= 16 yedek yolu (ScreenshotService)
                await self._set_status(statusText="iOS 16 ve altı ekran yakalama servisi açılıyor...")
                legacy_screenshot = ScreenshotService(lockdown=lockdown)
                await asyncio.wait_for(legacy_screenshot.__aenter__(), timeout=10.0)
                await self._set_status(
                    state="running",
                    touchAvailable=False,
                    touchMessage="Dokunma kontrolü yalnızca iOS 17+ cihazlarda desteklenir; fare için Bluetooth AssistiveTouch kullanabilirsiniz.",
                    statusText=f"{self._via} üzerinden canlı ekran yansıtılıyor",
                    error=None,
                )
                frame_window_start = time.monotonic()
                frame_window_count = 0
                total_frames = 0
                last_sent_frame = None
                last_status_at = frame_window_start
                while not self._stop_event.is_set():
                    t0 = time.perf_counter()
                    raw = await asyncio.wait_for(legacy_screenshot.take_screenshot(), timeout=frame_timeout)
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
            if is_wifi:
                if code == "tunnel_yok" or (code == "hata" and "tünel" in stage):
                    message = (
                        "Wi-Fi üzerinden iOS 17+ geliştirici tüneli kurulamadı. Telefonun kilidini açık tutup "
                        "bilgisayarla aynı Wi-Fi ağında olduğundan emin olun ve tekrar deneyin. Sorun sürerse "
                        "telefonu USB kablosuyla bağlayın; uygulama otomatik olarak USB'yi kullanır."
                    )
                elif code == "guven_gerekli":
                    message = (
                        "iPhone Wi-Fi üzerinden eşleştirme kabul etmez. Telefonu bir kez USB ile bağlayıp "
                        "'Bu Bilgisayara Güven' deyin; sonra kablosuz çalışır."
                    )
            if code == "hata" and not is_wifi:
                message = f"[{stage}] {message}"
            log.exception("Yansıtma oturumu hata ile sonlandı (aşama=%s, wifi=%s): %s", stage, is_wifi, error)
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
            self._hevc_ready = False
            self._hevc_config = None
            self._hevc_last_au_at = 0.0
            self._rtcp_transport = None
            self._rtcp_dest = None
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
            await _close_device_connection(conn)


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
        conn: Optional[_DeviceConnection] = None
        try:
            conn = await _open_device_lockdown(udid, autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
            lockdown = conn.lockdown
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
            await _close_device_connection(conn)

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
    """iPhone üzerindeki çökme (.ips / .crash) raporlarını USB veya Wi-Fi üzerinden listeler."""
    if not udid or not udid.strip():
        return {"ok": False, "reports": [], "error": "Önce bir iPhone seçin."}

    conn: Optional[_DeviceConnection] = None
    try:
        conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
        lockdown = conn.lockdown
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
        await _close_device_connection(conn)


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

    clean_req = (report_path or "").strip()
    if clean_req:
        if not clean_req.startswith("/"):
            clean_req = "/" + clean_req
        parts = [p for p in clean_req.split("/") if p]
        if any(p in (".", "..") for p in parts):
            raise ValueError("Geçersiz çökme raporu yolu.")
        clean_req = "/" + "/".join(parts)

    conn: Optional[_DeviceConnection] = None
    try:
        conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
        lockdown = conn.lockdown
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
        await _close_device_connection(conn)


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

    conn: Optional[_DeviceConnection] = None
    try:
        conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
        lockdown = conn.lockdown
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
        await _close_device_connection(conn)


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

    conn: Optional[_DeviceConnection] = None
    house_arrest = None
    try:
        conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
        lockdown = conn.lockdown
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
        await _close_device_connection(conn)


async def scan_recent_shake_logs(
    udid: str,
    bundle_id: str = "",
    only_logs: bool = True,
    limit: int = 60,
) -> dict[str, Any]:
    """Paylaşımlı uygulama Documents klasörlerini ve iPhone Downloads alanını tarayıp en yeni log dosyalarını döndürür."""
    if not udid or not udid.strip():
        return {"ok": False, "files": [], "warnings": [], "error": "Önce bir iPhone seçin."}

    conn: Optional[_DeviceConnection] = None
    try:
        conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
        lockdown = conn.lockdown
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
        await _close_device_connection(conn)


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

    clean_path = _sanitize_device_path(file_path)
    src = (source_type or "").strip().lower()
    if src not in ("app", "media"):
        raise ValueError("Geçersiz dosya kaynağı.")

    conn: Optional[_DeviceConnection] = None
    svc = None
    try:
        conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=10.0)
        lockdown = conn.lockdown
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
        await _close_device_connection(conn)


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
    """iPhone panosundaki metni (örn. Shake Log 'Kopyala' çıktısı) USB veya Wi-Fi üzerinden PC'ye çeker."""
    if not udid or not udid.strip():
        return {"ok": False, "message": "Önce bir iPhone seçin."}

    text: Optional[str] = None
    tunnel: Any = None
    conn: Optional[_DeviceConnection] = None
    try:
        if session is not None and _udid_matches(session.active_udid(), udid) and session.active_rsd() is not None:
            text = await session.get_clipboard_text()
        else:
            rp_target: Optional[tuple[str, str, int]] = None
            try:
                conn = await _open_device_lockdown(udid.strip(), autopair_usb=True, start_heartbeat_for_wifi=True, timeout=12.0)
            except (DeviceNotFoundError, NotPairedError, ConnectionFailedToUsbmuxdError):
                rp_target = await _find_remote_pairing_target(udid.strip())
                if rp_target is None:
                    raise

            if conn is not None:
                await ensure_ddi_mounted(conn.lockdown)
                if conn.transport == "usb":
                    await _close_device_connection(conn)
                    conn = None
                    tunnel = userspace_tunnel.UserspaceRsdTunnel(serial=udid.strip(), autopair=True)
                    rsd = await asyncio.wait_for(tunnel.aopen(), timeout=20.0)
                else:
                    tunnel = _LockdownUserspaceTunnel(conn.lockdown)
                    rsd = await asyncio.wait_for(tunnel.aopen(), timeout=30.0)
            else:
                assert rp_target is not None
                tunnel = _RemotePairingUserspaceTunnel(*rp_target)
                rsd = await asyncio.wait_for(tunnel.aopen(), timeout=30.0)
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
        if tunnel is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(tunnel.aclose(), timeout=4.0)
        await _close_device_connection(conn)
