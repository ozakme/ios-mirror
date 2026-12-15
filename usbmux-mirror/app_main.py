"""Tek giriş noktası: iPhone USB Yansıtıcı (Tanılama destekli konsol + tarayıcı başlatıcı)."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import sys
import tempfile
import traceback
import types


def _install_userspace_pytun_stub() -> None:
    """Uygulama %100 userspace TCP tüneli (pmd_pytcp) kullanır; kernel wintun.dll yüklenmesini engeller."""
    if "pytun_pmd3" in sys.modules:
        return

    mod = types.ModuleType("pytun_pmd3")
    exc_mod = types.ModuleType("pytun_pmd3.exceptions")

    class PyWinTunException(RuntimeError):
        pass

    class TunTapDevice:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise PyWinTunException("Kernel Wintun devre dışı; yalnızca userspace tünel (pmd_pytcp) kullanılır.")

    exc_mod.PyWinTunException = PyWinTunException  # type: ignore[attr-defined]
    mod.TunTapDevice = TunTapDevice  # type: ignore[attr-defined]
    mod.exceptions = exc_mod  # type: ignore[attr-defined]
    sys.modules["pytun_pmd3"] = mod
    sys.modules["pytun_pmd3.exceptions"] = exc_mod


def _diag_log_path() -> Path:
    return Path(tempfile.gettempdir()) / "iphone_yansitici_startup.log"


def _emit(msg: str) -> None:
    if sys.stdout is not None:
        try:
            print(msg, flush=True)
        except Exception:
            pass
    try:
        with _diag_log_path().open("a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def _run_self_test() -> int:
    _emit("[SELF-TEST 1/4] Python calisma zamani: " + sys.version.split()[0])
    _install_userspace_pytun_stub()
    _emit("[SELF-TEST 2/4] Sunucu ve iOS modulleri yukleniyor...")
    import server

    html_path = server._web_index_path()
    if not html_path.is_file():
        _emit(f"[SELF-TEST HATA] Arayuz dosyasi bulunamadi: {html_path}")
        return 3
    _emit(f"[SELF-TEST 3/4] Arayuz dosyasi tamam ({html_path.stat().st_size} bayt)")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    _emit(f"[SELF-TEST 4/4] Yerel 127.0.0.1 soket testi basarili (ornek port: {port})")
    _emit("[SELF-TEST OK] Tum ic bilesenler sorunsuz calisiyor.")
    return 0


def main() -> None:
    try:
        try:
            _diag_log_path().write_text("", encoding="utf-8")
        except OSError:
            pass

        _emit("[BASLAT 1/3] Python calisma zamani hazir (" + sys.version.split()[0] + ")")
        _install_userspace_pytun_stub()

        if "--self-test" in sys.argv[1:]:
            sys.exit(_run_self_test())

        _emit("[BASLAT 2/3] Sunucu modulleri yukleniyor...")
        import server

        _emit("[BASLAT 3/3] Yerel sunucu ve tarayici baslatiliyor...")
        server.main()
    except SystemExit:
        raise
    except BaseException as err:
        tb = traceback.format_exc()
        crash_file = Path(tempfile.gettempdir()) / "iphone_yansitici_crash.log"
        try:
            crash_file.write_text(tb, encoding="utf-8")
        except OSError:
            pass
        _emit(f"\n[KRITIK HATA] {type(err).__name__}: {err}")
        _emit(tb)
        _emit(f"[BILGI] Hata raporu kaydedildi: {crash_file}")
        sys.exit(2)


if __name__ == "__main__":
    main()
