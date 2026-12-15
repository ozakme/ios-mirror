"""Yerel 127.0.0.1 HTTP + WebSocket masaüstü uygulama sunucusu (iTunes usbmuxd iPhone Yansıtıcı)."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import gc
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit
import webbrowser

import wsproto
from wsproto import ConnectionType
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    Pong,
    Request as WsRequest,
    TextMessage,
)

from ios_backend import (
    DeviceLogManager,
    MirrorSession,
    RemotePairingManager,
    _translate_device_error,
    build_diagnostics_report_txt,
    delete_remote_pairing_record,
    download_shake_file_alm,
    export_crash_reports_alm,
    export_text_alm,
    list_app_files,
    list_crash_reports,
    list_installed_apps,
    list_usb_devices,
    preview_shake_file,
    pull_iphone_clipboard,
    reveal_developer_mode,
    run_full_diagnostics,
    scan_recent_shake_logs,
)
from tray import create_tray_icon, stop_tray_icon, tray_available


def _configure_logging() -> logging.Logger:
    handlers: list[logging.Handler] = []
    candidate_dirs = []
    if os.environ.get("LOCALAPPDATA"):
        candidate_dirs.append(Path(os.environ["LOCALAPPDATA"]) / "iPhoneUsbmuxMirror")
    candidate_dirs.append(Path(tempfile.gettempdir()) / "iPhoneUsbmuxMirror")

    for log_dir in candidate_dirs:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_file = log_dir / "app.log"
            handlers.append(
                RotatingFileHandler(log_file, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
            )
            break
        except OSError:
            continue

    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    if not handlers:
        handlers.append(logging.NullHandler())

    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    app_logger = logging.getLogger("usbmux_mirror")
    app_logger.setLevel(logging.INFO)
    return logging.getLogger("usbmux_mirror.server")


log = _configure_logging()


def _web_index_path() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "web" / "index.html"
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parent / "web" / "index.html"


def _open_edge_or_browser(url: str) -> str:
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    la = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    if la:
        candidates.append(Path(la) / "Google" / "Chrome" / "Application" / "chrome.exe")

    for p in candidates:
        try:
            if p.is_file():
                profile_dir = (
                    Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
                    / "iPhoneUsbmuxMirror"
                    / "AppWindowProfile"
                )
                with contextlib.suppress(OSError):
                    profile_dir.mkdir(parents=True, exist_ok=True)
                subprocess.Popen(
                    [
                        str(p),
                        f"--app={url}",
                        f"--user-data-dir={profile_dir}",
                        "--window-size=1180,820",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-extensions",
                        "--disable-sync",
                        "--disable-features=msEdgeSidebarV2,Translate,msEdgeStartupBoost",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return f"app-window ({p.name})"
        except Exception as app_err:
            log.warning("Edge/Chrome --app penceresi açılamadı (%s), varsayılan tarayıcı deneniyor.", app_err)

    try:
        if webbrowser.open(url):
            return "default-browser"
    except Exception as wb_err:
        log.warning("Varsayılan tarayıcı açılamadı: %s", wb_err)
    return "manual"


def _run_native_desktop_window(url: str) -> bool:
    """Windows yerleşik WebView2 (pywebview) ile yerel masaüstü penceresi açar.

    Harici tarayıcı süreci (msedge.exe/chrome.exe) veya PowerShell başlatmaz;
    pencere kapandığında fonksiyon temiz şekilde geri döner.
    """
    try:
        import webview  # type: ignore
    except Exception as err:
        log.warning("pywebview yüklenemedi (%s); yerel masaüstü penceresi kullanılamıyor.", err)
        return False

    storage_dir = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "iPhoneUsbmuxMirror" / "WebView2"
    with contextlib.suppress(OSError):
        storage_dir.mkdir(parents=True, exist_ok=True)

    log.info("Yerel masaüstü penceresi başlatılıyor (WebView2): %s", url)
    global _ACTIVE_WEBVIEW_WINDOW
    _ACTIVE_WEBVIEW_WINDOW = webview.create_window(
        "iPhone USB Yansıtıcı",
        url=url,
        width=1180,
        height=820,
        min_size=(420, 560),
        background_color="#0b1020",
    )
    webview.start(
        gui="edgechromium",
        storage_path=str(storage_dir),
        private_mode=False,
    )
    log.info("Yerel masaüstü penceresi kapatıldı.")
    return True


_shutdown_hard_exit_lock = threading.Lock()
_shutdown_hard_exit_timer: Optional[threading.Timer] = None


def _arm_hard_exit_watchdog(timeout_sec: float = 10.0) -> None:
    """Kapanış başladıktan sonra bloke kalan arka plan thread'i varsa sürecin RAM'de asılı kalmasını önler."""
    global _shutdown_hard_exit_timer

    def _force_exit() -> None:
        with contextlib.suppress(Exception):
            log.warning("Kapanış %.1f sn sınırını aştı; süreç zorla sonlandırılıyor.", timeout_sec)
            logging.shutdown()
        os._exit(0)

    with _shutdown_hard_exit_lock:
        if _shutdown_hard_exit_timer is not None:
            _shutdown_hard_exit_timer.cancel()
        timer = threading.Timer(float(timeout_sec), _force_exit)
        timer.daemon = True
        timer.start()
        _shutdown_hard_exit_timer = timer


def _cancel_hard_exit_watchdog() -> None:
    global _shutdown_hard_exit_timer
    with _shutdown_hard_exit_lock:
        if _shutdown_hard_exit_timer is not None:
            _shutdown_hard_exit_timer.cancel()
            _shutdown_hard_exit_timer = None


class LocalMirrorServer:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18765,
        auto_exit: bool = False,
        no_ws_idle_timeout: float = 15.0,
    ) -> None:
        self.host = host
        self.port = port
        self.auto_exit = auto_exit
        self._no_ws_idle_timeout = float(no_ws_idle_timeout)
        self.session = MirrorSession()
        self.logs = DeviceLogManager()
        self.remote_pairing = RemotePairingManager()
        self.last_clipboard_text: str = ""
        self._server: Optional[asyncio.AbstractServer] = None
        self._ws_clients: int = 0
        self._had_client: bool = False
        self._had_http_client: bool = False
        self._last_ws_activity_at: float = time.monotonic()
        self._shutdown_event = asyncio.Event()
        self._shutdown_delay_task: Optional[asyncio.Task] = None
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._client_tasks: set[asyncio.Task] = set()

    def has_any_client(self) -> bool:
        return bool(self._had_http_client or self._had_client or self._ws_clients > 0)

    def _cancel_shutdown_timer(self) -> None:
        if self._shutdown_delay_task is not None and not self._shutdown_delay_task.done():
            self._shutdown_delay_task.cancel()
        self._shutdown_delay_task = None

    def _schedule_shutdown(self, delay: float, reason: str) -> None:
        self._cancel_shutdown_timer()

        async def _delayed_shutdown() -> None:
            try:
                await asyncio.sleep(delay)
                if self._ws_clients == 0:
                    log.info(reason)
                    self._shutdown_event.set()
            except asyncio.CancelledError:
                pass

        self._shutdown_delay_task = asyncio.create_task(_delayed_shutdown())

    async def start(self) -> int:
        try:
            self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        except OSError:
            if self.port == 0:
                raise
            self._server = await asyncio.start_server(self._handle_client, self.host, 0)
        if self._server.sockets:
            self.port = int(self._server.sockets[0].getsockname()[1])
        log.info("Sunucu başlatıldı: http://%s:%d", self.host, self.port)
        return self.port

    async def wait_until_shutdown(self) -> None:
        await self._shutdown_event.wait()

    async def stop(self) -> None:
        self._cancel_shutdown_timer()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.logs.stop(), timeout=3.0)
        with contextlib.suppress(Exception):
            self.logs.clear()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.remote_pairing.stop(), timeout=3.0)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.session.stop(), timeout=5.0)
        self.last_clipboard_text = ""

        if self._server is not None:
            self._server.close()

        for writer in list(self._active_writers):
            with contextlib.suppress(Exception):
                writer.close()
            with contextlib.suppress(Exception):
                transport = getattr(writer, "transport", None)
                if transport is not None:
                    transport.abort()
        self._active_writers.clear()

        current = asyncio.current_task()
        tasks_to_cancel = [t for t in list(self._client_tasks) if t is not current and not t.done()]
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_cancel, return_exceptions=True),
                    timeout=1.5,
                )
        self._client_tasks.clear()

        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            self._server = None
        gc.collect()

    def _on_ws_connect(self) -> None:
        self._ws_clients += 1
        self._had_client = True
        self._last_ws_activity_at = time.monotonic()
        self._cancel_shutdown_timer()

    def _on_ws_disconnect(self) -> None:
        self._ws_clients = max(0, self._ws_clients - 1)
        self._last_ws_activity_at = time.monotonic()
        if self.auto_exit and self._ws_clients == 0:
            self._schedule_shutdown(3.5, "Uygulama penceresi kapandı; sunucu sonlandırılıyor.")

    async def _send_http(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        content_type: str,
        body: bytes,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        header_lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                header_lines.append(f"{k}: {v}")
        header_lines.append("Connection: close")
        headers = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii", errors="replace")
        writer.write(headers + body)
        await writer.drain()

    async def _send_json(self, writer: asyncio.StreamWriter, payload: Any, status: int = 200) -> None:
        reason = "OK" if status == 200 else "Bad Request" if status == 400 else "Internal Server Error"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._send_http(writer, status, reason, "application/json; charset=utf-8", data)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        self._active_writers.add(writer)
        try:
            try:
                raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            except Exception:
                return

            head_text = raw_head.decode("latin-1", errors="replace")
            lines = head_text.split("\r\n")
            if not lines:
                return
            parts = lines[0].split(" ")
            if len(parts) < 2:
                return
            method = parts[0].upper()
            parsed_url = urlsplit(parts[1])
            target = parsed_url.path
            query = parse_qs(parsed_url.query)

            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if method == "GET" and target == "/ws" and "upgrade" in headers.get("connection", "").lower():
                await self._handle_websocket(raw_head, reader, writer)
                return

            try:
                body = b""
                if "content-length" in headers:
                    try:
                        length = int(headers["content-length"])
                    except ValueError:
                        length = 0
                    if 0 < length <= 2 * 1024 * 1024:
                        body = await asyncio.wait_for(reader.readexactly(length), timeout=10.0)

                if method == "GET" and target == "/":
                    self._had_http_client = True
                    self._cancel_shutdown_timer()
                    html_path = _web_index_path()
                    if not html_path.is_file():
                        await self._send_http(writer, 404, "Not Found", "text/plain; charset=utf-8", b"index.html bulunamadi")
                    else:
                        await self._send_http(
                            writer, 200, "OK", "text/html; charset=utf-8", html_path.read_bytes()
                        )
                elif method == "POST" and target == "/api/window-closed":
                    await self._send_json(writer, {"ok": True})
                    if self.auto_exit:
                        self._schedule_shutdown(1.8, "Uygulama penceresi kapatıldı (beacon); sunucu sonlandırılıyor.")
                elif method == "GET" and target == "/api/devices":
                    data = await list_usb_devices()
                    data["activeSession"] = self.session.snapshot()
                    await self._send_json(writer, data)
                elif method == "POST" and target == "/api/reveal-developer-mode":
                    req = json.loads(body.decode("utf-8") or "{}")
                    result = await reveal_developer_mode(str(req.get("udid") or ""))
                    await self._send_json(writer, result)
                elif method == "POST" and target == "/api/start":
                    req = json.loads(body.decode("utf-8") or "{}")
                    udid = str(req.get("udid") or "").strip()
                    if not udid:
                        await self._send_json(writer, {"ok": False, "message": "Cihaz UDID bilgisi eksik."}, status=400)
                    else:
                        snap = await self.session.start(udid)
                        await self._send_json(writer, {"ok": True, "session": snap})
                elif method == "POST" and target == "/api/stop":
                    snap = await self.session.stop()
                    await self._send_json(writer, {"ok": True, "session": snap})
                elif method == "POST" and target == "/api/window/ontop":
                    req = json.loads(body.decode("utf-8") or "{}")
                    on_top = bool(req.get("onTop", False))
                    win = globals().get("_ACTIVE_WEBVIEW_WINDOW")
                    if win is not None:
                        try:
                            win.on_top = on_top
                        except Exception:
                            pass
                    await self._send_json(writer, {"ok": True, "onTop": on_top})
                elif method == "POST" and target == "/api/window/fit":
                    req = json.loads(body.decode("utf-8") or "{}")
                    w = max(420, min(1920, int(req.get("width", 460))))
                    h = max(560, min(1200, int(req.get("height", 860))))
                    win = globals().get("_ACTIVE_WEBVIEW_WINDOW")
                    if win is not None:
                        try:
                            win.resize(w, h)
                        except Exception:
                            pass
                    await self._send_json(writer, {"ok": True, "width": w, "height": h})
                elif method == "POST" and target == "/api/paste":
                    req = json.loads(body.decode("utf-8") or "{}")
                    result = await self.session.paste_text(str(req.get("text") or ""))
                    await self._send_json(writer, result)
                elif method == "POST" and target == "/api/hardware-button":
                    req = json.loads(body.decode("utf-8") or "{}")
                    result = await self.session.press_hardware_button(str(req.get("action") or ""))
                    await self._send_json(writer, result)
                elif method == "POST" and target == "/api/config":
                    req = json.loads(body.decode("utf-8") or "{}")
                    applied = self.session.set_max_fps(int(req.get("maxFps", 0)))
                    if "targetHeight" in req and req["targetHeight"] is not None:
                        self.session.set_target_height(int(req["targetHeight"]))
                    await self._send_json(writer, {"ok": True, "maxFps": applied, "session": self.session.snapshot()})
                elif method == "GET" and target == "/api/remote-pairing/status":
                    await self._send_json(writer, self.remote_pairing.status())
                elif method == "POST" and target == "/api/remote-pairing/start":
                    req = json.loads(body.decode("utf-8") or "{}")
                    st = await self.remote_pairing.start(
                        host_name=str(req.get("hostName") or ""),
                        fresh=bool(req.get("fresh", False)),
                    )
                    await self._send_json(writer, {"ok": True, "status": st})
                elif method == "POST" and target == "/api/remote-pairing/stop":
                    st = await self.remote_pairing.stop()
                    await self._send_json(writer, {"ok": True, "status": st})
                elif method == "POST" and target == "/api/remote-pairing/delete":
                    req = json.loads(body.decode("utf-8") or "{}")
                    res = delete_remote_pairing_record(str(req.get("udid") or ""))
                    await self._send_json(writer, res)
                elif method == "POST" and target == "/api/logs/start":
                    req = json.loads(body.decode("utf-8") or "{}")
                    udid = str(req.get("udid") or "").strip()
                    if not udid:
                        await self._send_json(writer, {"ok": False, "message": "Önce bir iPhone seçin."}, status=400)
                    else:
                        st = await self.logs.start(udid)
                        await self._send_json(writer, {"ok": not st.get("error"), "status": st})
                elif method == "POST" and target == "/api/logs/stop":
                    st = await self.logs.stop()
                    await self._send_json(writer, {"ok": True, "status": st})
                elif method == "POST" and target == "/api/logs/clear":
                    st = self.logs.clear()
                    await self._send_json(writer, {"ok": True, "status": st})
                elif method == "GET" and target == "/api/logs/status":
                    filter_text = (query.get("filter") or [""])[0]
                    level = (query.get("level") or ["all"])[0]
                    try:
                        tail = int((query.get("tail") or ["80"])[0])
                    except ValueError:
                        tail = 80
                    st = self.logs.status(filter_text=filter_text, level=level, tail=tail)
                    await self._send_json(writer, st)
                elif method == "GET" and target == "/api/logs/download":
                    filter_text = (query.get("filter") or [""])[0]
                    level = (query.get("level") or ["all"])[0]
                    fmt = (query.get("format") or ["txt"])[0]
                    inc_pc_raw = ((query.get("includePcLog") or ["0"])[0]).strip().lower()
                    include_pc = inc_pc_raw in ("1", "true", "yes", "evet")
                    filename, content_type, data, meta = self.logs.export_alm(
                        filter_text=filter_text,
                        level=level,
                        fmt=fmt,
                        include_pc_log=include_pc,
                    )
                    extra = {
                        "Content-Disposition": f'attachment; filename="{filename}"',
                        "X-File-Size-Bytes": str(meta["sizeBytes"]),
                        "X-Included-Lines": str(meta["includedLines"]),
                        "X-Total-Matched": str(meta["totalMatched"]),
                        "X-Trimmed": "1" if meta["trimmed"] else "0",
                    }
                    await self._send_http(writer, 200, "OK", content_type, data, extra_headers=extra)
                elif method == "GET" and target == "/api/crashes":
                    udid = (query.get("udid") or [""])[0].strip()
                    res = await list_crash_reports(udid)
                    await self._send_json(writer, res)
                elif method == "GET" and target == "/api/crashes/download":
                    udid = (query.get("udid") or [""])[0].strip()
                    report_path = (query.get("path") or [""])[0].strip()
                    if not udid:
                        await self._send_json(writer, {"ok": False, "message": "Önce bir iPhone seçin."}, status=400)
                    else:
                        try:
                            filename, content_type, data, meta = await export_crash_reports_alm(udid, report_path)
                            extra = {
                                "Content-Disposition": f'attachment; filename="{filename}"',
                                "X-File-Size-Bytes": str(meta["sizeBytes"]),
                                "X-Included-Count": str(meta["includedCount"]),
                                "X-Trimmed": "1" if meta["trimmed"] else "0",
                            }
                            await self._send_http(writer, 200, "OK", content_type, data, extra_headers=extra)
                        except Exception as crash_err:
                            _, err_msg = _translate_device_error(crash_err)
                            status_code = 400 if isinstance(crash_err, ValueError) else 500
                            await self._send_json(writer, {"ok": False, "message": err_msg}, status=status_code)
                elif method == "GET" and target == "/api/apps":
                    udid = (query.get("udid") or [""])[0].strip()
                    res = await list_installed_apps(udid)
                    await self._send_json(writer, res)
                elif method == "GET" and target == "/api/apps/files":
                    udid = (query.get("udid") or [""])[0].strip()
                    bundle_id = (query.get("bundleId") or [""])[0].strip()
                    only_logs = ((query.get("onlyLogs") or ["1"])[0]).strip().lower() not in ("0", "false", "no", "hayir")
                    res = await list_app_files(udid, bundle_id, only_logs=only_logs)
                    await self._send_json(writer, res)
                elif method == "GET" and target == "/api/shake/scan":
                    udid = (query.get("udid") or [""])[0].strip()
                    bundle_id = (query.get("bundleId") or [""])[0].strip()
                    only_logs = ((query.get("onlyLogs") or ["1"])[0]).strip().lower() not in ("0", "false", "no", "hayir")
                    res = await scan_recent_shake_logs(udid, bundle_id=bundle_id, only_logs=only_logs)
                    await self._send_json(writer, res)
                elif method == "GET" and target == "/api/shake/file/preview":
                    udid = (query.get("udid") or [""])[0].strip()
                    source_type = (query.get("sourceType") or [""])[0].strip()
                    bundle_id = (query.get("bundleId") or [""])[0].strip()
                    file_path = (query.get("path") or [""])[0].strip()
                    res = await preview_shake_file(udid, source_type, file_path, bundle_id=bundle_id)
                    await self._send_json(writer, res)
                elif method == "GET" and target == "/api/shake/file/download":
                    udid = (query.get("udid") or [""])[0].strip()
                    source_type = (query.get("sourceType") or [""])[0].strip()
                    bundle_id = (query.get("bundleId") or [""])[0].strip()
                    file_path = (query.get("path") or [""])[0].strip()
                    prefer_zip = ((query.get("zip") or ["0"])[0]).strip().lower() in ("1", "true", "yes", "evet")
                    try:
                        filename, content_type, data, meta = await download_shake_file_alm(
                            udid, source_type, file_path, bundle_id=bundle_id, prefer_zip=prefer_zip
                        )
                        extra = {
                            "Content-Disposition": f'attachment; filename="{filename}"',
                            "X-File-Size-Bytes": str(meta["sizeBytes"]),
                            "X-Original-Bytes": str(meta["originalBytes"]),
                            "X-Trimmed": "1" if meta["trimmed"] else "0",
                            "X-Compressed": "1" if meta["compressed"] else "0",
                        }
                        await self._send_http(writer, 200, "OK", content_type, data, extra_headers=extra)
                    except Exception as file_err:
                        err_msg = str(file_err) if isinstance(file_err, (ValueError, PermissionError)) else _translate_device_error(file_err)[1]
                        status_code = 400 if isinstance(file_err, (ValueError, PermissionError)) else 500
                        await self._send_json(writer, {"ok": False, "message": err_msg}, status=status_code)
                elif method == "POST" and target == "/api/shake/clipboard/pull":
                    req = json.loads(body.decode("utf-8") or "{}")
                    udid = str(req.get("udid") or "").strip()
                    res = await pull_iphone_clipboard(udid, session=self.session)
                    if res.get("ok") and not res.get("empty"):
                        self.last_clipboard_text = str(res.get("text") or "")
                    safe_res = {k: v for k, v in res.items() if k != "text"}
                    await self._send_json(writer, safe_res)
                elif method == "GET" and target == "/api/shake/clipboard/download":
                    if not self.last_clipboard_text:
                        await self._send_json(
                            writer,
                            {"ok": False, "message": "Önce 'iPhone Panosundan Al' butonuna tıklayın."},
                            status=400,
                        )
                    else:
                        fmt = (query.get("format") or ["txt"])[0]
                        filename, content_type, data, meta = export_text_alm(
                            self.last_clipboard_text, prefix="shake-log-pano", fmt=fmt
                        )
                        extra = {
                            "Content-Disposition": f'attachment; filename="{filename}"',
                            "X-File-Size-Bytes": str(meta["sizeBytes"]),
                            "X-Original-Bytes": str(meta["originalBytes"]),
                            "X-Trimmed": "1" if meta["trimmed"] else "0",
                        }
                        await self._send_http(writer, 200, "OK", content_type, data, extra_headers=extra)
                elif method == "GET" and target == "/api/diagnostics":
                    diag = await run_full_diagnostics(self.session.snapshot())
                    await self._send_json(writer, diag)
                elif method == "GET" and target == "/api/diagnostics/download":
                    diag = await run_full_diagnostics(self.session.snapshot())
                    filename, content_type, data = build_diagnostics_report_txt(diag)
                    extra = {
                        "Content-Disposition": f'attachment; filename="{filename}"',
                        "X-File-Size-Bytes": str(len(data)),
                    }
                    await self._send_http(writer, 200, "OK", content_type, data, extra_headers=extra)
                else:
                    await self._send_http(writer, 404, "Not Found", "text/plain; charset=utf-8", b"Bulunamadi")
            except Exception as err:
                log.exception("HTTP isteği hatası: %s", err)
                with contextlib.suppress(Exception):
                    await self._send_json(writer, {"ok": False, "message": f"Sunucu hatası: {err}"}, status=500)
        finally:
            self._active_writers.discard(writer)
            if task is not None:
                self._client_tasks.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    async def _handle_websocket(
        self,
        raw_head: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        ws = wsproto.WSConnection(ConnectionType.SERVER)
        ws.receive_data(raw_head)
        accepted = False
        for event in ws.events():
            if isinstance(event, WsRequest):
                writer.write(ws.send(AcceptConnection()))
                await writer.drain()
                accepted = True
        if not accepted:
            writer.close()
            return

        sock = writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        self._on_ws_connect()
        out_lock = asyncio.Lock()
        frame_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        status_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=8)
        closed = asyncio.Event()
        client_mode = "image"
        needs_key = False
        force_reset_next = False

        def _drain_frame_queue() -> None:
            while not frame_queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    frame_queue.get_nowait()

        def on_frame(frame_bytes: bytes) -> None:
            nonlocal needs_key, force_reset_next
            if closed.is_set():
                return
            tag = frame_bytes[:1]
            is_hevc = tag in (b"\x02", b"\x03", b"\x04")
            if client_mode == "hevc" and is_hevc:
                is_key = tag in (b"\x02", b"\x04")
                if frame_queue.full():
                    _drain_frame_queue()
                    needs_key = True
                    self.session.request_hevc_keyframe(force=True)
                if needs_key:
                    if not is_key:
                        return
                    needs_key = False
                if is_key and force_reset_next:
                    frame_bytes = b"\x04" + frame_bytes[1:]
                    force_reset_next = False
                with contextlib.suppress(asyncio.QueueFull):
                    frame_queue.put_nowait(frame_bytes)
            elif client_mode == "hevc":
                # HEVC tıkandığında backend'in gönderdiği PNG/JPEG yedek kare.
                # Decoder referansı taşımadığı için needs_key durumunu bozmaz;
                # ancak kuyruk taşarsa bekleyen HEVC anahtar karesi kaybolabilir.
                if frame_queue.full():
                    _drain_frame_queue()
                    needs_key = True
                    if self.session.hevc_stream_alive():
                        self.session.request_hevc_keyframe()
                with contextlib.suppress(asyncio.QueueFull):
                    frame_queue.put_nowait(frame_bytes)
            else:
                _drain_frame_queue()
                with contextlib.suppress(asyncio.QueueFull):
                    frame_queue.put_nowait(frame_bytes)

        async def on_status(status: dict[str, Any]) -> None:
            if closed.is_set():
                return
            if status_queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    status_queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                status_queue.put_nowait(status)

        self.session.add_listeners(on_frame, on_status)

        async def send_ws(event) -> None:
            async with out_lock:
                if closed.is_set():
                    return
                writer.write(ws.send(event))
                await writer.drain()

        async def sender_loop() -> None:
            try:
                await send_ws(TextMessage(data=json.dumps(self.session.snapshot(), ensure_ascii=False)))
                last = self.session.last_frame()
                if last:
                    await send_ws(BytesMessage(data=last))

                async def pump_frames() -> None:
                    while not closed.is_set():
                        png = await frame_queue.get()
                        await send_ws(BytesMessage(data=png))

                async def pump_status() -> None:
                    while not closed.is_set():
                        st = await status_queue.get()
                        await send_ws(TextMessage(data=json.dumps(st, ensure_ascii=False)))

                await asyncio.gather(pump_frames(), pump_status())
            except asyncio.CancelledError:
                raise
            except Exception:
                # Yavaş/ölü istemcide gönderim patlarsa döngüyü kapatıp kaynakları bırak.
                closed.set()

        async def _keyframe_watchdog() -> None:
            """İstemci anahtar kare beklerken cihaz PLI'yi yutarsa görüntü sonsuza
            kadar donmasın: backend'in kendi sınırlayıcısına ek olarak seyrek
            aralıklarla taze IDR isteriz."""
            try:
                while not closed.is_set():
                    await asyncio.sleep(1.0)
                    if closed.is_set():
                        break
                    if client_mode == "hevc" and needs_key and self.session.hevc_stream_alive():
                        self.session.request_hevc_keyframe()
            except asyncio.CancelledError:
                pass

        async def _ping_loop() -> None:
            try:
                while not closed.is_set():
                    await asyncio.sleep(8.0)
                    if closed.is_set():
                        break
                    await send_ws(Ping(payload=b"hb"))
            except asyncio.CancelledError:
                pass
            except Exception:
                closed.set()

        sender_task = asyncio.create_task(sender_loop())
        ping_task = asyncio.create_task(_ping_loop())
        key_task = asyncio.create_task(_keyframe_watchdog())
        try:
            while not closed.is_set():
                try:
                    chunk = await asyncio.wait_for(reader.read(65536), timeout=25.0)
                except asyncio.TimeoutError:
                    log.warning("WebSocket istemcisi 25 sn boyunca yanıt vermedi; bağlantı kapatılıyor.")
                    break
                if not chunk:
                    break
                self._last_ws_activity_at = time.monotonic()
                ws.receive_data(chunk)
                for event in ws.events():
                    if isinstance(event, CloseConnection):
                        with contextlib.suppress(Exception):
                            await send_ws(event.response())
                        closed.set()
                        break
                    elif isinstance(event, Ping):
                        await send_ws(event.response())
                    elif isinstance(event, Pong):
                        pass
                    elif isinstance(event, TextMessage):
                        with contextlib.suppress(Exception):
                            msg = json.loads(event.data)
                            if msg.get("type") == "touch":
                                await self.session.send_touch(
                                    str(msg.get("action") or ""),
                                    float(msg.get("x", 0.0)),
                                    float(msg.get("y", 0.0)),
                                )
                            elif msg.get("type") == "config":
                                self.session.set_max_fps(int(msg.get("maxFps", 0)))
                                if "targetHeight" in msg and msg["targetHeight"] is not None:
                                    self.session.set_target_height(int(msg["targetHeight"]))
                            elif msg.get("type") == "videoMode":
                                mode = "hevc" if msg.get("mode") == "hevc" else "image"
                                if mode == "hevc":
                                    client_mode = "hevc"
                                    needs_key = True
                                    force_reset_next = True
                                    _drain_frame_queue()
                                    self.session.set_listener_video_mode(on_frame, "hevc")
                                elif client_mode != "image":
                                    client_mode = "image"
                                    needs_key = False
                                    _drain_frame_queue()
                                    self.session.set_listener_video_mode(on_frame, "image")
                            elif msg.get("type") == "keyframe":
                                needs_key = True
                                force_reset_next = True
                                _drain_frame_queue()
                                self.session.request_hevc_keyframe(force=True)
        except Exception:
            pass
        finally:
            closed.set()
            self.session.remove_listeners(on_frame, on_status)
            ping_task.cancel()
            sender_task.cancel()
            key_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(ping_task, timeout=1.0)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(sender_task, timeout=1.5)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(key_task, timeout=1.0)
            with contextlib.suppress(Exception):
                writer.close()
            self._on_ws_disconnect()


def _format_tray_status(server: "LocalMirrorServer") -> str:
    """Tepsi menüsünde gösterilecek kısa Türkçe durum metni üretir."""
    snap = server.session.snapshot()
    state = str(snap.get("state") or "idle")
    if state == "running":
        name = str(snap.get("deviceName") or snap.get("udid") or "cihaz")
        fps = snap.get("fps") or 0
        return f"Yansıtılıyor: {name} ({fps} fps)"
    if state == "starting":
        return "Başlatılıyor..."
    if state == "error":
        return f"Hata: {snap.get('error') or 'bilinmeyen hata'}"
    return "Bekleniyor"


async def _main_async(
    port: int,
    open_browser: bool,
    keep_alive: bool,
    tray: bool = False,
    ready_cb: Optional[Any] = None,
) -> None:
    use_tray = bool(tray)
    if use_tray and not tray_available():
        log.warning("Sistem tepsisi modu istendi ancak pystray/Pillow kurulu değil; normal moda düşülüyor.")
        use_tray = False
    effective_browser = open_browser and not use_tray and (ready_cb is None)
    auto_exit = effective_browser and (not keep_alive)
    log.info(
        "Başlatılıyor: python=%s, frozen=%s, meipass=%s, cwd=%s, html=%s",
        sys.version.split()[0],
        bool(getattr(sys, "frozen", False)),
        getattr(sys, "_MEIPASS", None),
        os.getcwd(),
        _web_index_path(),
    )
    server = LocalMirrorServer(
        "127.0.0.1",
        port,
        auto_exit=auto_exit,
        no_ws_idle_timeout=60.0 if effective_browser else 15.0,
    )
    bound_port = await server.start()
    url = f"http://127.0.0.1:{bound_port}/"
    if sys.stdout is not None:
        print(f"iPhone USB Yansıtıcı hazır: {url}", flush=True)

    loop = asyncio.get_running_loop()
    if ready_cb is not None:
        ready_cb(url, lambda: loop.call_soon_threadsafe(server._shutdown_event.set))

    tray_icon: Optional[Any] = None
    if use_tray:
        tray_icon = create_tray_icon(
            open_ui=lambda: webbrowser.open(url),
            exit_app=lambda: loop.call_soon_threadsafe(server._shutdown_event.set),
            get_status=lambda: _format_tray_status(server),
        )

    watchdog_task: Optional[asyncio.Task] = None
    if effective_browser:
        mode = _open_edge_or_browser(url)
        if sys.stdout is not None:
            print(
                f"Tarayıcı açma durumu: {mode} -> {url}\n"
                f"(Pencere otomatik açılmadıysa yukarıdaki adresi kopyalayıp Edge adres çubuğuna yapıştırın.)",
                flush=True,
            )

        async def _idle_watchdog() -> None:
            try:
                if mode.startswith("app-window"):
                    await asyncio.sleep(4.0)
                    if not server.has_any_client() and not server._shutdown_event.is_set():
                        log.warning("Edge --app penceresi 4 sn içinde bağlanmadı; varsayılan tarayıcı sekmesi açılıyor.")
                        with contextlib.suppress(Exception):
                            webbrowser.open(url)
                if auto_exit:
                    while not server._shutdown_event.is_set():
                        await asyncio.sleep(1.0)
                        if server._ws_clients > 0:
                            server._last_ws_activity_at = time.monotonic()
                        elif (time.monotonic() - server._last_ws_activity_at) >= server._no_ws_idle_timeout:
                            log.info("Aktif WebSocket istemcisi kalmadı; sunucu kapatılıyor.")
                            server._shutdown_event.set()
                            break
            except asyncio.CancelledError:
                pass

        watchdog_task = asyncio.create_task(_idle_watchdog())

    try:
        await server.wait_until_shutdown()
    finally:
        stop_tray_icon(tray_icon)
        if auto_exit or use_tray or ready_cb is not None:
            _arm_hard_exit_watchdog(10.0)
        if watchdog_task is not None and not watchdog_task.done():
            watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watchdog_task
        await server.stop()
        log.info("Sunucu tamamen kapatıldı.")


def _show_fatal_error(err: Exception, show_dialog: bool = True) -> None:
    log_path = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "iPhoneUsbmuxMirror" / "app.log"
    with contextlib.suppress(Exception):
        log.exception("Başlatma hatası: %s", err)
    with contextlib.suppress(Exception):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write("\n" + traceback.format_exc())
    msg = (
        f"iPhone USB Yansıtıcı başlatılamadı ({type(err).__name__}): {err}\n\n"
        f"Ayrıntılı günlük: {log_path}"
    )
    if show_dialog and sys.platform == "win32":
        with contextlib.suppress(Exception):
            ctypes.windll.user32.MessageBoxW(0, msg, "iPhone USB Yansıtıcı — Hata", 0x10)
    elif sys.stderr is not None:
        print(msg, file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description="iTunes usbmuxd tabanlı Türkçe iPhone USB Yansıtıcı")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--no-browser", action="store_true", help="Arayüz penceresi açmadan sadece yerel sunucuyu çalıştır")
    parser.add_argument("--browser", action="store_true", help="Varsayılan web tarayıcısında aç (varsayılan mod)")
    parser.add_argument("--native", action="store_true", help="Varsa pywebview yerel masaüstü penceresinde aç")
    parser.add_argument("--keep-alive", action="store_true")
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Sistem tepsisinde arka plan modunda çalış (arayüz tepside 'Arayüzü Aç' ile açılır)",
    )
    args = parser.parse_args()
    use_native_desktop = bool(args.native) and (not args.no_browser) and (not args.browser) and (not args.tray)
    try:
        if use_native_desktop:
            ready_evt = threading.Event()
            holder: dict[str, Any] = {"url": None, "shutdown": None, "error": None}

            def _on_ready(url: str, shutdown_fn: Any) -> None:
                holder["url"] = url
                holder["shutdown"] = shutdown_fn
                ready_evt.set()

            def _server_thread() -> None:
                try:
                    asyncio.run(
                        _main_async(
                            args.port,
                            open_browser=False,
                            keep_alive=True,
                            tray=False,
                            ready_cb=_on_ready,
                        )
                    )
                except Exception as exc:
                    holder["error"] = exc
                    ready_evt.set()

            srv_t = threading.Thread(target=_server_thread, name="MirrorServer", daemon=True)
            srv_t.start()
            if not ready_evt.wait(timeout=15.0):
                raise RuntimeError("Yerel sunucu 15 saniye içinde başlatılamadı.")
            if holder["error"] is not None:
                raise holder["error"]

            try:
                ok = _run_native_desktop_window(str(holder["url"]))
                if not ok:
                    # pywebview yoksa tek seferlik tarayıcıya düş (çift açılış olmaz)
                    webbrowser.open(str(holder["url"]))
                    srv_t.join()
            finally:
                if callable(holder["shutdown"]):
                    holder["shutdown"]()
                srv_t.join(timeout=5.0)
        else:
            asyncio.run(_main_async(args.port, not args.no_browser, args.keep_alive, tray=args.tray))
    except KeyboardInterrupt:
        pass
    except Exception as err:
        _show_fatal_error(err, show_dialog=(not args.no_browser))
        sys.exit(1)
    finally:
        _cancel_hard_exit_watchdog()
        logging.shutdown()


if __name__ == "__main__":
    main()
