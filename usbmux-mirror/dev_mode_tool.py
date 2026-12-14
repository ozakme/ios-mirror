"""Bağımsız Türkçe iPhone Geliştirici Modu Açıcı (iTunes usbmuxd tabanlı)."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import traceback
from typing import Any, Optional

from pymobiledevice3.exceptions import (
    ConnectionFailedToUsbmuxdError,
    ConnectionTerminatedError,
    DeviceNotFoundError,
    GetProhibitedError,
    MuxException,
    NotPairedError,
    PasswordRequiredError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.usbmux import list_devices

USBMUX_HOST = "127.0.0.1"
USBMUX_PORT = 27015


def check_usbmux_port(timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((USBMUX_HOST, USBMUX_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _translate_error(error: Exception) -> str:
    if isinstance(error, ConnectionFailedToUsbmuxdError):
        return (
            "iTunes Apple Mobile Device Service (127.0.0.1:27015) bulunamadı. "
            "Bilgisayarda iTunes'un kurulu ve çalışır olduğundan emin olun."
        )
    if isinstance(error, (NotPairedError, GetProhibitedError)):
        return "Telefon henüz bu bilgisayara güvenmiyor. iPhone kilidini açıp 'Bu Bilgisayara Güven' deyin."
    if isinstance(error, PasswordRequiredError):
        return "iPhone kilitli. Telefonun ekran kilidini açıp tekrar deneyin."
    if isinstance(error, DeviceNotFoundError):
        return "iPhone bulunamadı. USB kablosunu kontrol edin veya Wi-Fi yansıtmada telefonun aynı ağda olduğunu doğrulayın; yenileyin."
    if isinstance(error, (ConnectionTerminatedError, MuxException, ConnectionError)):
        return "iPhone bağlantısı kesildi. USB kablosunu kontrol edin veya Wi-Fi ağ bağlantısını doğrulayıp tekrar deneyin."
    return f"İşlem başarısız oldu ({type(error).__name__}): {error}"


async def _close_lockdown(lockdown) -> None:
    if lockdown is None:
        return
    with contextlib.suppress(Exception):
        await asyncio.wait_for(lockdown.close(), timeout=2.0)


async def scan_devices_async() -> dict[str, Any]:
    if not await asyncio.to_thread(check_usbmux_port):
        return {
            "usbmuxReady": False,
            "devices": [],
            "error": "iTunes USB Servisi (127.0.0.1:27015) erişilemiyor.",
        }
    try:
        raw_devices = await asyncio.wait_for(list_devices(), timeout=4.0)
    except Exception as err:
        return {"usbmuxReady": False, "devices": [], "error": _translate_error(err)}

    results: list[dict[str, Any]] = []
    # Aynı iPhone hem USB hem Wi-Fi'da görünebilir: seri numarasına göre grupla, USB'yi tercih et.
    grouped: dict[str, tuple[str, set[str]]] = {}
    for dev in raw_devices:
        ctype = str(getattr(dev, "connection_type", "") or "")
        dserial = str(getattr(dev, "serial", "") or "")
        if ctype not in ("USB", "Network") or not dserial:
            continue
        key = dserial.replace("-", "").lower()
        grouped.setdefault(key, (dserial, set()))[1].add(ctype)

    for serial, conn_types in grouped.values():
        conn_type = "USB" if "USB" in conn_types else "Network"

        entry: dict[str, Any] = {
            "udid": serial,
            "name": f"iPhone ({serial[:8]}...)",
            "connectionType": "wifi" if conn_type == "Network" else "usb",
            "version": "",
            "developerMode": None,
            "error": None,
        }
        lockdown = None
        try:
            lockdown = await asyncio.wait_for(
                create_using_usbmux(serial=serial, connection_type=conn_type, autopair=False),
                timeout=6.0 if conn_type == "Network" else 4.0,
            )
            vals = getattr(lockdown, "all_values", {}) or {}
            entry["udid"] = str(vals.get("UniqueDeviceID") or serial)
            entry["name"] = str(vals.get("DeviceName") or entry["name"])
            entry["version"] = str(vals.get("ProductVersion") or "")
            dev_mode: Optional[bool] = vals.get("DeveloperModeStatus")
            if dev_mode is None and hasattr(lockdown, "get_developer_mode_status"):
                with contextlib.suppress(Exception):
                    dev_mode = await asyncio.wait_for(lockdown.get_developer_mode_status(), timeout=3.0)
            entry["developerMode"] = bool(dev_mode) if dev_mode is not None else None
        except Exception as err:
            entry["error"] = _translate_error(err)
        finally:
            await _close_lockdown(lockdown)
        results.append(entry)

    return {"usbmuxReady": True, "devices": results, "error": None}


async def reveal_dev_mode_async(udid: str) -> dict[str, Any]:
    if not udid.strip():
        return {"ok": False, "message": "Lütfen önce bir iPhone seçin."}
    lockdown = None
    service = None
    try:
        lockdown = await asyncio.wait_for(
            create_using_usbmux(serial=udid.strip(), autopair=True),
            timeout=8.0,
        )
        if hasattr(lockdown, "get_developer_mode_status"):
            with contextlib.suppress(Exception):
                if await asyncio.wait_for(lockdown.get_developer_mode_status(), timeout=3.0) is True:
                    return {
                        "ok": True,
                        "message": "Bu iPhone'da Geliştirici Modu zaten açık! Doğrudan ekran yansıtmaya geçebilirsiniz.",
                    }
        service = await asyncio.wait_for(
            lockdown.start_lockdown_service("com.apple.amfi.lockdown"),
            timeout=6.0,
        )
        resp = await asyncio.wait_for(service.send_recv_plist({"action": 0}), timeout=6.0)
        if not isinstance(resp, dict) or resp.get("success") is not True:
            return {"ok": False, "message": f"iPhone isteği onaylamadı: {resp}"}
        return {
            "ok": True,
            "message": (
                "Geliştirici Modu seçeneği telefonda görünür hale getirildi! "
                "Şimdi iPhone'da Ayarlar uygulamasını arka plandan yukarı kaydırarak tamamen kapatın "
                "ve yeniden açın -> Gizlilik ve Güvenlik -> en altta 'Geliştirici Modu'nu açın."
            ),
        }
    except Exception as err:
        return {"ok": False, "message": _translate_error(err)}
    finally:
        if service is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(service.close(), timeout=2.0)
        await _close_lockdown(lockdown)


def run_gui(smoke_test: bool = False) -> None:
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("iPhone Geliştirici Modu Açıcı")
    root.geometry("560x450")
    root.minsize(520, 420)
    root.configure(bg="#0b0f17")

    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground="#192233", background="#192233", foreground="#eef3fb")

    devices_cache: list[dict[str, Any]] = []
    busy = False

    def set_status(text: str, color: str = "#98a6be") -> None:
        status_label.configure(text=text, fg=color)

    header = tk.Frame(root, bg="#131a26", padx=16, pady=12, highlightthickness=1, highlightbackground="#263248")
    header.pack(fill="x", padx=14, pady=(14, 10))

    tk.Label(
        header,
        text="iPhone Geliştirici Modu Açıcı",
        font=("Segoe UI", 14, "bold"),
        bg="#131a26",
        fg="#eef3fb",
    ).pack(anchor="w")

    itunes_label = tk.Label(
        header,
        text="iTunes USB Servisi kontrol ediliyor...",
        font=("Segoe UI", 10),
        bg="#131a26",
        fg="#98a6be",
    )
    itunes_label.pack(anchor="w", pady=(4, 0))

    card = tk.Frame(root, bg="#131a26", padx=16, pady=14, highlightthickness=1, highlightbackground="#263248")
    card.pack(fill="x", padx=14, pady=6)

    tk.Label(
        card,
        text="Bağlı iPhone Seçimi:",
        font=("Segoe UI", 10, "bold"),
        bg="#131a26",
        fg="#eef3fb",
    ).pack(anchor="w")

    row = tk.Frame(card, bg="#131a26")
    row.pack(fill="x", pady=(6, 12))

    device_var = tk.StringVar()
    combo = ttk.Combobox(row, textvariable=device_var, state="readonly", font=("Segoe UI", 10))
    combo.pack(side="left", fill="x", expand=True, padx=(0, 8))

    refresh_btn = tk.Button(
        row,
        text="Yenile",
        font=("Segoe UI", 10, "bold"),
        bg="#192233",
        fg="#eef3fb",
        activebackground="#25324a",
        activeforeground="#ffffff",
        relief="flat",
        padx=14,
        pady=5,
        cursor="hand2",
    )
    refresh_btn.pack(side="right")

    reveal_btn = tk.Button(
        card,
        text="Geliştirici Modunu Telefonda Göster",
        font=("Segoe UI", 11, "bold"),
        bg="#d97706",
        fg="#ffffff",
        activebackground="#b45309",
        activeforeground="#ffffff",
        disabledforeground="#cbd5e1",
        relief="flat",
        pady=10,
        cursor="hand2",
    )
    reveal_btn.pack(fill="x")

    status_label = tk.Label(
        card,
        text="Bağlı iPhone bekleniyor (USB veya Wi-Fi)...",
        font=("Segoe UI", 10),
        bg="#131a26",
        fg="#98a6be",
        wraplength=490,
        justify="left",
    )
    status_label.pack(anchor="w", pady=(10, 0))

    guide = tk.Frame(root, bg="#131a26", padx=16, pady=12, highlightthickness=1, highlightbackground="#263248")
    guide.pack(fill="both", expand=True, padx=14, pady=(6, 14))

    tk.Label(
        guide,
        text="Adım Adım Kullanım",
        font=("Segoe UI", 10, "bold"),
        bg="#131a26",
        fg="#eef3fb",
    ).pack(anchor="w", pady=(0, 6))

    steps_text = (
        "1. iPhone kilidini açın ve çıkarsa 'Bu Bilgisayara Güven' onayını verin.\n"
        "2. Yukarıdaki 'Geliştirici Modunu Telefonda Göster' butonuna basın.\n"
        "3. Telefonda Ayarlar uygulamasını arka plandan yukarı kaydırarak tamamen\n"
        "   kapatıp yeniden açın -> Gizlilik ve Güvenlik -> en altta Geliştirici Modu.\n"
        "4. Geliştirici Modu'nu açın, telefon yeniden başlayınca onaylayıp şifre girin."
    )
    tk.Label(
        guide,
        text=steps_text,
        font=("Segoe UI", 10),
        bg="#131a26",
        fg="#cbd5e1",
        justify="left",
    ).pack(anchor="w")

    def apply_scan_result(data: dict[str, Any]) -> None:
        nonlocal busy, devices_cache
        busy = False
        refresh_btn.configure(state="normal")

        if data.get("usbmuxReady"):
            itunes_label.configure(text="● iTunes USB Servisi (127.0.0.1:27015) Hazır", fg="#6ee7b7")
        else:
            itunes_label.configure(text="● iTunes USB Servisi Bulunamadı", fg="#fca5a5")

        devices_cache = data.get("devices") or []
        if not devices_cache:
            combo["values"] = ["Bağlı iPhone bulunamadı"]
            combo.current(0)
            reveal_btn.configure(state="disabled")
            set_status(data.get("error") or "Bağlı iPhone bulunamadı (USB veya Wi-Fi).", "#fcd34d")
            return

        labels: list[str] = []
        for d in devices_cache:
            ver = f"iOS {d['version']}" if d.get("version") else "iOS"
            if d.get("developerMode") is True:
                dm = "Geliştirici Modu: Açık"
            elif d.get("developerMode") is False:
                dm = "Geliştirici Modu: Kapalı"
            elif d.get("error"):
                dm = "Onay/Kilit Bekliyor"
            else:
                dm = "Durum Okunamadı"
            conn = " [Wi-Fi]" if d.get("connectionType") == "wifi" else ""
            labels.append(f"{d['name']} ({ver}){conn} — {dm}")

        combo["values"] = labels
        combo.current(0)
        reveal_btn.configure(state="normal")
        first = devices_cache[0]
        if first.get("error"):
            set_status(first["error"], "#fcd34d")
        elif first.get("developerMode") is True:
            set_status("Bu telefonda Geliştirici Modu zaten açık.", "#6ee7b7")
        else:
            set_status("Hazır. Butona basarak telefondaki Geliştirici Modu menüsünü görünür yapabilirsiniz.", "#93c5fd")

    def start_refresh() -> None:
        nonlocal busy
        if busy:
            return
        busy = True
        refresh_btn.configure(state="disabled")
        reveal_btn.configure(state="disabled")
        set_status("Bağlı cihazlar taranıyor...", "#93c5fd")

        def worker() -> None:
            data = asyncio.run(scan_devices_async())
            root.after(0, lambda: apply_scan_result(data))

        threading.Thread(target=worker, daemon=True).start()

    def apply_reveal_result(res: dict[str, Any]) -> None:
        nonlocal busy
        busy = False
        refresh_btn.configure(state="normal")
        reveal_btn.configure(state="normal")
        if res.get("ok"):
            set_status(res["message"], "#6ee7b7")
        else:
            set_status(res["message"], "#fca5a5")

    def on_reveal() -> None:
        nonlocal busy
        if busy or not devices_cache:
            return
        idx = combo.current()
        if idx < 0 or idx >= len(devices_cache):
            return
        udid = devices_cache[idx]["udid"]
        busy = True
        refresh_btn.configure(state="disabled")
        reveal_btn.configure(state="disabled")
        set_status("Telefona Geliştirici Modu gösterme komutu gönderiliyor...", "#93c5fd")

        def worker() -> None:
            res = asyncio.run(reveal_dev_mode_async(udid))
            root.after(0, lambda: apply_reveal_result(res))

        threading.Thread(target=worker, daemon=True).start()

    refresh_btn.configure(command=start_refresh)
    reveal_btn.configure(command=on_reveal)
    if smoke_test:
        root.after(200, root.destroy)
    else:
        root.after(100, start_refresh)
    root.mainloop()


def _show_fatal_error(err: Exception) -> None:
    details = traceback.format_exc()
    log_path = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "iPhoneUsbmuxMirror" / "devmode.log"
    with contextlib.suppress(Exception):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(details, encoding="utf-8")
    msg = (
        f"Geliştirici Modu Açıcı başlatılamadı ({type(err).__name__}): {err}\n\n"
        f"Ayrıntı: {log_path}"
    )
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            ctypes.windll.user32.MessageBoxW(0, msg, "iPhone Geliştirici Modu Açıcı — Hata", 0x10)
    else:
        print(msg, file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description="iPhone Geliştirici Modu Açıcı")
    parser.add_argument("--check", action="store_true", help="Arayüz açmadan usbmuxd ve cihaz taramasını test et")
    parser.add_argument("--smoke-gui", action="store_true", help="Arayüz penceresini test edip kapat")
    args = parser.parse_args()
    if args.check:
        data = asyncio.run(scan_devices_async())
        print(data)
        sys.exit(0)
    try:
        run_gui(smoke_test=bool(args.smoke_gui))
    except Exception as err:
        _show_fatal_error(err)
        sys.exit(1)


if __name__ == "__main__":
    main()
