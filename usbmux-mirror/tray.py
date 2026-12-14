"""Sistem tepsisi (pystray) desteği — iPhone USB Yansıtıcı arka plan modu.

pystray/Pillow kurulu değilse modül sessizce devre dışı kalır (create_tray_icon None döner),
böylece uygulama tarayıcı modunda çalışmaya devam eder.
"""
from __future__ import annotations

import contextlib
import logging
import threading
from typing import Any, Callable, Optional

log = logging.getLogger("usbmux_mirror.tray")

try:
    import pystray
    from PIL import Image, ImageDraw

    _PYSTRAY_AVAILABLE = True
except Exception as _imp_err:  # pragma: no cover
    pystray = None  # type: ignore
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    _PYSTRAY_AVAILABLE = False
    log.info("pystray/Pillow bulunamadı; sistem tepsisi devre dışı: %s", _imp_err)


def tray_available() -> bool:
    """pystray + Pillow kullanılamabilir mi?"""
    return _PYSTRAY_AVAILABLE


def _make_icon_image() -> Any:
    """Tepside gösterilecek sade telefon biçimli 64x64 ikon üretir."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Telefon gövdesi
    draw.rounded_rectangle([18, 4, 46, 60], radius=9, fill=(28, 30, 36, 255), outline=(150, 160, 175, 255), width=2)
    # Ekran
    draw.rounded_rectangle([22, 12, 42, 50], radius=3, fill=(64, 128, 192, 255))
    # Hoparlör çizgisi
    draw.line([28, 8, 36, 8], fill=(160, 160, 168, 255), width=2)
    # Anahtar düğmesi
    draw.ellipse([29, 53, 35, 59], outline=(160, 160, 168, 255), width=2)
    return img


def create_tray_icon(
    *,
    open_ui: Callable[[], None],
    exit_app: Callable[[], None],
    get_status: Callable[[], str],
) -> Optional[Any]:
    """Tepsi simgesini ayrı thread'de başlatır. pystray yoksa None döner."""
    if not _PYSTRAY_AVAILABLE:
        log.warning("pystray mevcut değil; sistem tepsisi simgesi oluşturulamadı.")
        return None

    def _on_open(icon: Any, item: Any) -> None:
        with contextlib.suppress(Exception):
            open_ui()

    def _on_exit(icon: Any, item: Any) -> None:
        with contextlib.suppress(Exception):
            exit_app()

    def _status_text(item: Any) -> str:
        with contextlib.suppress(Exception):
            return f"Durum: {get_status()}"
        return "Durum: -"

    menu = pystray.Menu(
        pystray.MenuItem("iPhone USB Yansıtıcı", None, enabled=False),
        pystray.MenuItem(_status_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Arayüzü Aç", _on_open, default=True),
        pystray.MenuItem("Çıkış", _on_exit),
    )

    icon = pystray.Icon("iPhoneUsbmuxMirror", _make_icon_image(), "iPhone USB Yansıtıcı", menu)
    icon.run_detached()
    log.info("Sistem tepsisi simgesi başlatıldı.")
    return icon


def stop_tray_icon(icon: Optional[Any]) -> None:
    """Tepsi simgesini kapatır ve daemon olmayan thread'in bitmesini guarantees."""
    if icon is None:
        return
    with contextlib.suppress(Exception):
        icon.visible = False
    with contextlib.suppress(Exception):
        icon.stop()
    thread = getattr(icon, "_thread", None)
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
    log.info("Sistem tepsisi simgesi kapatıldı.")