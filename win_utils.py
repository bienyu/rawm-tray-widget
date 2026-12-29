"""Utilitas Windows untuk RAWm Mouse Battery Tray: autostart & single instance."""

from __future__ import annotations

import ctypes
import os
import sys
from typing import Optional

try:
    import winreg
except ImportError:  # pragma: no cover - hanya Windows
    winreg = None

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "RAWm Mouse Battery"

_MUTEX_NAME = "Local\\RawmMouseBatteryTray.SingleInstance"
_mutex_handle: Optional[int] = None


def _launch_command() -> str:
    """Perintah untuk menjalankan ulang aplikasi ini seperti sekarang."""
    if getattr(sys, "frozen", False):  # exe hasil PyInstaller
        return f'"{sys.executable}"'
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tray_app.py")
    exe = sys.executable
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(pythonw):
        exe = pythonw
    return f'"{exe}" "{script}"'


def is_autostart_enabled() -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_QUERY_VALUE) as key:
            value, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            return bool(value)
    except OSError:
        return False


def enable_autostart() -> None:
    if winreg is None:
        raise OSError("Registry hanya tersedia di Windows")
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, _launch_command())


def disable_autostart() -> None:
    if winreg is None:
        return
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
    except FileNotFoundError:
        pass
    except OSError:
        # Nilai sudah tidak ada / tidak bisa dihapus; status tetap "tidak aktif".
        pass


def toggle_autostart() -> bool:
    """Toggle autostart; return status baru (True = aktif)."""
    if is_autostart_enabled():
        disable_autostart()
        return False
    enable_autostart()
    return True


def acquire_single_instance() -> bool:
    """Cegah dua instance tray berjalan bersamaan.

    Return True bila instance ini yang pertama, False bila sudah ada yang jalan.
    Handle mutex disimpan global sampai proses selesai.
    """
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        handle = k32.CreateMutexW(None, False, _MUTEX_NAME)
        err = ctypes.get_last_error()
        _mutex_handle = handle
        if err == 183:  # ERROR_ALREADY_EXISTS
            return False
        return True
    except Exception:
        return True
