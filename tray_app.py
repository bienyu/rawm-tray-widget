#!/usr/bin/env python3
"""RAWm Mouse Battery Tray - ikon area tray Windows untuk baterai mouse RAWm.

- Poll data baterai ASLI ke mouse RAWm tiap 30 menit (bisa diubah --interval).
- Sebelum poll, aplikasi mengecek apakah perangkat RAWm sedang dipegang proses
  lain (mis. tab RAWm HUB / widget di Chrome/Edge yang memakai WebHID). Jika
  sedang dipakai, poll DITUNDA dan dicek ulang tiap 60 detik tanpa mengirim
  report HID apa pun sampai perangkat bebas.
- Tray menampilkan persen baterai berwarna, status charging, tooltip, menu
  Refresh sekarang, dan opsi Mulai dengan Windows.

Jalankan dari source:   pythonw tray_app.py
Atau lewat exe:         dist\\RAWM.Mouse.Battery.exe
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import logging.handlers
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw, ImageFont
from pystray import Icon, Menu, MenuItem

import win_utils
from rawm_mouse import (
    BatteryInfo,
    RawmBusy,
    RawmDeviceNotFound,
    RawmError,
    RawmNoAnswer,
    read_battery,
)

APP_NAME = "RAWm Mouse Battery"
APP_VERSION = "1.0.0"
ICON_NAME = "rawm_mouse_battery"

DEFAULT_INTERVAL_MIN = 30.0
DEFAULT_BUSY_RETRY_SEC = 60.0
DEFAULT_ERROR_RETRY_MIN = 5.0
DEFAULT_TIMEOUT_SEC = 3.0
LOW_BATTERY_NOTIFY = 20

# Warna & ambang mengikuti widget web: >=40 hijau, >=30 kuning, <30 merah.
LEVEL_COLORS = ((40, "#22c55e"), (30, "#f59e0b"), (-1, "#ef4444"))
UNKNOWN_COLOR = "#94a3b8"
CHARGING_COLOR = "#38bdf8"
BOLT_COLOR = "#fde047"
BOLT_POINTS = [(58, 2), (47, 18), (53, 18), (48, 33), (61, 13), (54, 13)]

LOG = logging.getLogger("tray_app")
TrayNotifier = Callable[[str, str], None]


def default_log_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "RAWmTray")


def default_log_path() -> str:
    return os.path.join(default_log_dir(), "tray.log")


# ---------------------------------------------------------------------------
# Ikon tray
# ---------------------------------------------------------------------------
def _font(size: int):
    candidates = []
    windir = os.environ.get("WINDIR") or r"C:\Windows"
    for name in ("arialbd.ttf", "segoeuib.ttf", "arial.ttf"):
        candidates.append(os.path.join(windir, "Fonts", name))
    candidates.extend(["DejaVuSans-Bold.ttf", "Arial Bold.ttf"])
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow lama
        return ImageFont.load_default()


def level_color(percent: Optional[int], charging: bool = False) -> str:
    if charging:
        return CHARGING_COLOR
    if percent is None:
        return UNKNOWN_COLOR
    for floor, color in LEVEL_COLORS:
        if percent >= floor:
            return color
    return LEVEL_COLORS[-1][1]


def make_icon(percent: Optional[int] = None, charging: bool = False) -> Image.Image:
    """Render ikon 64x64: angka persen besar, berwarna, plus petir saat charging."""
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    text = "?" if percent is None else str(int(percent))
    color = level_color(percent, charging)
    stroke = 2

    size = 58 if len(text) <= 2 else 38
    font = _font(size)
    while True:
        font = _font(size)
        left, top, right, bottom = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
        width, height = right - left, bottom - top
        if (width <= 62 and height <= 62) or size <= 8:
            break
        size -= 2

    x = (64 - width) / 2 - left
    y = (64 - height) / 2 - top
    draw.text(
        (x, y),
        text,
        font=font,
        fill=color,
        stroke_width=stroke,
        stroke_fill=(0, 0, 0, 220),
    )
    if charging:
        draw.polygon(BOLT_POINTS, fill=BOLT_COLOR, outline=(0, 0, 0, 220))
    return image


# ---------------------------------------------------------------------------
# State & monitor
# ---------------------------------------------------------------------------
@dataclass
class TrayState:
    info: Optional[BatteryInfo] = None
    updated_at: Optional[float] = None
    busy: bool = False
    error: Optional[str] = None
    next_poll_at: float = 0.0
    last_attempt_at: Optional[float] = None
    poll_count: int = 0


def _fmt_time(epoch: Optional[float], fmt: str = "%H:%M") -> str:
    if not epoch:
        return "-"
    return datetime.fromtimestamp(epoch).strftime(fmt)


def _clean_message(text: str) -> str:
    # Hindari karakter yang bermasalah di tooltip/menu/log konsol Windows.
    return text.replace("—", "-").replace("…", "...").strip()


class TrayMonitor:
    """Logika poll + state tray; tidak bergantung pada pystray saat diuji."""

    def __init__(
        self,
        interval_sec: float = DEFAULT_INTERVAL_MIN * 60.0,
        busy_retry_sec: float = DEFAULT_BUSY_RETRY_SEC,
        error_retry_sec: float = DEFAULT_ERROR_RETRY_MIN * 60.0,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        debug: bool = False,
        clock: Callable[[], float] = time.time,
        reader: Callable[..., BatteryInfo] = read_battery,
        notifier: Optional[TrayNotifier] = None,
    ) -> None:
        self.interval_sec = float(interval_sec)
        self.busy_retry_sec = float(busy_retry_sec)
        self.error_retry_sec = float(error_retry_sec)
        self.timeout = float(timeout)
        self.debug = bool(debug)
        self._clock = clock
        self._reader = reader
        self._notifier = notifier
        self.state = TrayState(next_poll_at=self._clock())
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._manual_pending = False
        self._low_notified = False
        self._icon: Optional[Icon] = None
        self._icontitle_last: Optional[str] = None

    # ----- notifikasi & ikon -------------------------------------------------
    def _notify(self, title: str, message: str) -> None:
        if self._notifier is not None:
            try:
                self._notifier(title, message)
            except Exception:
                LOG.debug("notifier gagal", exc_info=True)
            return
        icon = self._icon
        if icon is None:
            return
        try:
            icon.notify(message, title)
        except Exception:
            LOG.debug("notify gagal", exc_info=True)

    def _apply_icon(self) -> None:
        icon = self._icon
        if icon is None:
            return
        info = self.state.info
        try:
            icon.icon = make_icon(info.battery if info else None, info.charging if info else False)
            icon.title = self.tooltip()
        except Exception:
            LOG.debug("Gagal memperbarui ikon tray", exc_info=True)

    def refresh_menu(self) -> None:
        """Bangun ulang menu dengan teks status terbaru.

        Dipanggil dari thread UI (lihat install_menu_refresh_hook) agar HMENU
        tidak dibongkar-pasang saat sedang ditampilkan TrackPopupMenuEx.
        """
        icon = self._icon
        if icon is None:
            return
        try:
            icon.update_menu()
        except Exception:
            LOG.debug("Gagal memperbarui menu tray", exc_info=True)

    # ----- teks UI ------------------------------------------------------------
    def status_line(self) -> str:
        info = self.state.info
        if info is None:
            return "Baterai: belum ada data"
        charging = "mengisi daya" if info.charging else "tidak mengisi"
        return f"Baterai: {info.battery}% ({charging})"

    def detail_line(self) -> str:
        st = self.state
        if st.busy:
            return "Ditunda: perangkat dipakai WebHID / aplikasi lain"
        if st.error:
            return f"Gagal: {_clean_message(st.error)}"
        if st.info is not None:
            if st.updated_at:
                return f"Diperbarui: {_fmt_time(st.updated_at, '%H:%M:%S')}"
            return ""
        if st.last_attempt_at:
            return f"Menunggu data... (cek terakhir {_fmt_time(st.last_attempt_at, '%H:%M:%S')})"
        return "Mencari data baterai..."

    def next_line(self) -> str:
        st = self.state
        if st.busy:
            return f"Cek bebas WebHID berikutnya: {_fmt_time(st.next_poll_at, '%H:%M:%S')}"
        if st.next_poll_at:
            return f"Poll berikutnya: {_fmt_time(st.next_poll_at, '%H:%M')}"
        return "Poll berikutnya: -"

    def tooltip(self) -> str:
        st = self.state
        info = st.info
        if info is not None:
            text = f"RAWm {info.name}: {info.battery}% ({'mengisi' if info.charging else 'tidak mengisi'})"
            if st.updated_at:
                text += f" - diperbarui {_fmt_time(st.updated_at, '%H:%M')}"
        else:
            text = "RAWm Mouse: belum ada data"
        if st.busy:
            text += " - DITUNDA: perangkat dipakai WebHID/aplikasi lain"
        elif st.error:
            text += f" - {_clean_message(st.error)}"
        if st.busy:
            text += f" - cek lagi {_fmt_time(st.next_poll_at, '%H:%M')}"
        elif st.next_poll_at:
            text += f" - poll {_fmt_time(st.next_poll_at, '%H:%M')}"
        return text[:127]  # batas tooltip Windows

    # ----- poll ---------------------------------------------------------------
    def _poll_once(self) -> None:
        manual = self._manual_pending
        self._manual_pending = False
        started = self._clock()
        st = self.state
        st.last_attempt_at = started
        st.poll_count += 1

        try:
            info = self._reader(timeout=self.timeout, debug=self.debug)
        except RawmBusy as exc:
            st.busy = True
            st.error = None
            st.next_poll_at = started + self.busy_retry_sec
            LOG.info("Poll ditunda: %s", exc)
            if manual:
                self._notify(
                    "RAWm - poll ditunda",
                    "Perangkat RAWm sedang dipakai WebHID / aplikasi lain. Tidak ada query yang dikirim.",
                )
        except RawmNoAnswer as exc:
            st.busy = False
            st.error = _clean_message(str(exc))
            st.next_poll_at = started + self.error_retry_sec
            LOG.warning("Mouse tidak menjawab: %s", exc)
            if manual:
                self._notify("RAWm - tidak ada jawaban", _clean_message(str(exc)))
        except RawmDeviceNotFound as exc:
            st.busy = False
            st.error = _clean_message(str(exc))
            st.next_poll_at = started + self.error_retry_sec
            LOG.warning("Perangkat tidak ditemukan: %s", exc)
            if manual:
                self._notify("RAWm - perangkat tidak ditemukan", _clean_message(str(exc)))
        except Exception as exc:  # jangan sampai thread poll mati
            st.busy = False
            st.error = _clean_message(str(exc)) or exc.__class__.__name__
            st.next_poll_at = started + self.error_retry_sec
            LOG.exception("Kesalahan tak terduga saat poll")
            if manual:
                self._notify("RAWm - gagal membaca baterai", _clean_message(str(exc)))
        else:
            st.info = info
            st.updated_at = self._clock()
            st.busy = False
            st.error = None
            st.next_poll_at = started + self.interval_sec
            LOG.info(
                "Terbaca: %s %d%% (%s)%s; poll berikutnya %s",
                info.name,
                info.battery,
                "mengisi" if info.charging else "tidak mengisi",
                " via receiver" if info.via_receiver else "",
                _fmt_time(st.next_poll_at, "%H:%M:%S"),
            )
            if manual:
                self._notify(
                    "RAWm Battery",
                    f"{info.name}: {info.battery}% ({'mengisi daya' if info.charging else 'tidak mengisi'})",
                )
            if (
                info.battery < LOW_BATTERY_NOTIFY
                and not info.charging
                and not self._low_notified
            ):
                self._low_notified = True
                self._notify(
                    "RAWm - baterai lemah",
                    f"{info.name} tersisa {info.battery}% - segera isi daya.",
                )

        # Jika "Refresh sekarang" ditekan saat poll sedang berjalan, jangan
        # hilangkan permintaannya: jadwalkan poll ulang segera.
        if self._manual_pending:
            st.next_poll_at = self._clock()
        self._apply_icon()

    def run_worker(self, icon: Icon) -> None:
        self._icon = icon
        self._apply_icon()
        while not self._stop_event.is_set():
            now = self._clock()
            next_at = self.state.next_poll_at
            if now >= next_at:
                self._poll_once()
                continue
            wait = min(max(next_at - now, 0.05), 1.0)
            self._wake_event.wait(wait)
            self._wake_event.clear()

    # ----- aksi menu ----------------------------------------------------------
    def request_refresh(self, icon: Any = None, item: Any = None) -> None:
        self._manual_pending = True
        self.state.next_poll_at = self._clock()
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()


# ---------------------------------------------------------------------------
# Menu tray
# ---------------------------------------------------------------------------
_WM_RBUTTONUP = 0x0205


def install_menu_refresh_hook(icon: Any, monitor: "TrayMonitor") -> bool:
    """Segarkan teks menu tepat sebelum popup muncul, di thread UI pystray.

    Backend win32 pystray membangun HMENU saat update_menu() dan menampilkan
    HMENU tersimpan saat klik kanan. Memanggil update_menu() dari thread worker
    saat menu sedang terbuka berisiko karena HMENU dihancurkan saat masih
    dipakai TrackPopupMenuEx. Karena itu penyegaran dilakukan dengan membungkus
    _on_notify milik icon: sebelum klik kanan diteruskan (yang memunculkan
    menu), menu dibangun ulang di thread UI. Return True bila hook terpasang.
    """
    original = getattr(icon, "_on_notify", None)
    if original is None or not callable(original):
        return False

    def hooked(wparam: Any, lparam: Any) -> Any:
        if lparam == _WM_RBUTTONUP:
            monitor.refresh_menu()
        return original(wparam, lparam)

    attached = False
    # pystray win32 menyimpan bound method _on_notify di _message_handlers
    # saat __init__, jadi entri dict itu yang harus diganti agar hook dipanggil
    # oleh message loop UI.
    handlers = getattr(icon, "_message_handlers", None)
    if isinstance(handlers, dict):
        for key, value in list(handlers.items()):
            if value == original:
                handlers[key] = hooked
                attached = True
    try:
        icon._on_notify = hooked
        attached = True
    except Exception:
        LOG.debug("Tidak bisa mengganti atribut _on_notify", exc_info=True)
    return attached


def build_menu(monitor: TrayMonitor, version: str = APP_VERSION) -> Menu:
    def on_toggle_autostart(icon: Icon, item: Any) -> None:
        try:
            enabled = win_utils.toggle_autostart()
        except OSError as exc:
            monitor._notify("RAWm - gagal mengubah autostart", str(exc))
            return
        if enabled:
            monitor._notify(
                "RAWm Mouse Battery",
                "Akan mulai otomatis saat login Windows (mulai dengan Windows aktif).",
            )
        else:
            monitor._notify(
                "RAWm Mouse Battery",
                "Tidak lagi mulai otomatis saat login Windows.",
            )
        try:
            icon.update_menu()
        except Exception:
            pass

    def on_exit(icon: Icon, item: Any) -> None:
        monitor.stop()
        icon.stop()

    return Menu(
        MenuItem(lambda item: monitor.status_line(), None, enabled=False),
        MenuItem(lambda item: monitor.detail_line(), None, enabled=False),
        MenuItem(lambda item: monitor.next_line(), None, enabled=False),
        Menu.SEPARATOR,
        MenuItem("Refresh sekarang", monitor.request_refresh, default=True),
        Menu.SEPARATOR,
        MenuItem(
            "Mulai dengan Windows",
            on_toggle_autostart,
            checked=lambda item: win_utils.is_autostart_enabled(),
        ),
        Menu.SEPARATOR,
        MenuItem(f"v{version} - tidak resmi (protokol RAWm HUB)", None, enabled=False),
        MenuItem("Keluar", on_exit),
    )


# ---------------------------------------------------------------------------
# Logging & entrypoint
# ---------------------------------------------------------------------------
def setup_logging(debug: bool = False, console: bool = False) -> str:
    log_dir = default_log_dir()
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        log_dir = os.path.join(os.path.expanduser("~"), ".rawm_tray")
        os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "tray.log")

    handlers: list = []
    try:
        file_handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=256 * 1024, backupCount=1, encoding="utf-8"
        )
        handlers.append(file_handler)
    except OSError:
        pass
    show_console = console or bool(getattr(sys.stderr, "isatty", lambda: False)())
    if show_console and sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    if not handlers:
        handlers.append(logging.NullHandler())

    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    return log_path


def _show_error_box(message: str) -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
    except Exception:
        pass


def _parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="RAWM.Mouse.Battery",
        description="Ikon tray baterai mouse RAWm (WebHID-aware, poll tiap 30 menit).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_MIN,
        metavar="MENIT",
        help="interval poll data baterai dalam menit (default: 30)",
    )
    parser.add_argument(
        "--busy-retry",
        type=float,
        default=DEFAULT_BUSY_RETRY_SEC,
        metavar="DETIK",
        help="interval cek ketersediaan saat perangkat dipakai WebHID/aplikasi lain (default: 60)",
    )
    parser.add_argument(
        "--error-retry",
        type=float,
        default=DEFAULT_ERROR_RETRY_MIN,
        metavar="MENIT",
        help="interval coba lagi setelah mouse tidak menjawab/tidak ditemukan (default: 5)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        metavar="DETIK",
        help="batas tunggu jawaban query HID (default: 3)",
    )
    parser.add_argument("--debug", action="store_true", help="log debug (termasuk report HID mentah)")
    parser.add_argument("--console", action="store_true", help="tampilkan log ke konsol juga")
    args = parser.parse_args(argv)
    for name in ("interval", "busy_retry", "error_retry", "timeout"):
        if getattr(args, name) <= 0:
            parser.error(f"--{name.replace('_', '-')} harus lebih dari 0")
    return args


def create_tray(
    interval_min: float = DEFAULT_INTERVAL_MIN,
    busy_retry_sec: float = DEFAULT_BUSY_RETRY_SEC,
    error_retry_min: float = DEFAULT_ERROR_RETRY_MIN,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    debug: bool = False,
) -> tuple:
    monitor = TrayMonitor(
        interval_sec=interval_min * 60.0,
        busy_retry_sec=busy_retry_sec,
        error_retry_sec=error_retry_min * 60.0,
        timeout=timeout,
        debug=debug,
    )
    icon = Icon(ICON_NAME, make_icon(), APP_NAME, build_menu(monitor))
    install_menu_refresh_hook(icon, monitor)
    return icon, monitor


def main(argv: Optional[list] = None) -> int:
    args = _parse_args(argv)
    log_path = setup_logging(debug=args.debug, console=args.console)

    if not win_utils.acquire_single_instance():
        LOG.info("RAWm Mouse Battery Tray sudah berjalan - instance ini keluar.")
        return 0

    LOG.info(
        "Mulai %s v%s (interval %.1f menit, busy-retry %.0f dtk, error-retry %.1f menit, log %s)",
        APP_NAME,
        APP_VERSION,
        args.interval,
        args.busy_retry,
        args.error_retry,
        log_path,
    )

    icon = None
    monitor = None
    try:
        icon, monitor = create_tray(
            interval_min=args.interval,
            busy_retry_sec=args.busy_retry,
            error_retry_min=args.error_retry,
            timeout=args.timeout,
            debug=args.debug,
        )

        def setup(tray_icon: Icon) -> None:
            tray_icon.visible = True
            worker = threading.Thread(
                target=monitor.run_worker,
                args=(tray_icon,),
                name="rawm-battery-worker",
                daemon=True,
            )
            worker.start()

        icon.run(setup=setup)
    except Exception as exc:
        LOG.exception("Fatal error pada tray")
        _show_error_box(f"RAWm Mouse Battery gagal berjalan:\n{exc}\n\nLog: {log_path}")
        return 1
    finally:
        if monitor is not None:
            monitor.stop()
        LOG.info("Tray berhenti.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
