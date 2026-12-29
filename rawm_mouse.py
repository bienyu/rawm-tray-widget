#!/usr/bin/env python3
"""Pembaca baterai mouse RAWm (VID 0x1915) lewat protokol vendor HID.

Protokol direkonstruksi dari RAWm HUB Web (library.min.js) dan diverifikasi
silang dengan rawm-control / rawm_battery:

  host -> device : report 64 byte, [0x80|len] [frame...]  (langsung)
                   [0xC0|channel] [0x80|len] [frame...]    (lewat dongle 2.4G)
  device -> host : penanda FF FF FF FF lalu frame:
                   [cmd | (len>>8)<<4] [len & 0xFF] [subtype] [data...]
  query          : CMD_QUERY (0x1) subtype OS_PC (0x3),
                   data = 00 00 + timestamp Unix 8 byte little-endian (13 byte,
                   persis seperti send_event_query() di RAWm HUB Web)
  balasan        : CMD_QUERY_RESULT (0x2), payload JSON:
                   {"dn": nama, "battery": persen, "chr": 0/1, ...}
  notifikasi     : CMD_NOTIFY (0xB) subtype 0x17 -> [persen, charging]

Modul ini juga mendeteksi apakah perangkat RAWm sedang dipakai proses lain
(WebHID di Chrome/Edge, RAWm HUB, dsb). Deteksinya memakai uji buka eksklusif
(CreateFileW dengan share mode 0) pada path perangkat: selama proses lain
memegang handle perangkat, uji ini gagal dengan ERROR_SHARING_VIOLATION dan
poll HID tidak dilakukan sama sekali.

Dipakai oleh tray_app.py; bisa juga dijalankan langsung:

    python rawm_mouse.py            # baca sekali
    python rawm_mouse.py --json     # keluaran JSON
    python rawm_mouse.py --check    # hanya cek perangkat sedang dipakai/tidak
    python rawm_mouse.py --debug    # log report mentah
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Iterator, Optional

try:
    import hid
except ImportError:  # pragma: no cover - tergantung lingkungan
    hid = None

LOG = logging.getLogger("rawm_mouse")

# ---------------------------------------------------------------------------
# Konstanta protokol RAWm
# ---------------------------------------------------------------------------
RAWM_VENDOR_ID = 0x1915
VENDOR_USAGE_PAGE = 0xFF00
REPORT_SIZE = 64

PACKET_TYPE_MASK = 0xC0
PACKET_TYPE_EVENT_DATA = 0x80
PACKET_TYPE_EXTENDED = 0xC0
PACKET_TYPE_BUFFER_SIZE = 0x40
PACKET_SIZE_MASK = 0x3F
PACKET_CHANNEL_MASK = 0x3F

CMD_QUERY = 0x1
CMD_QUERY_RESULT = 0x2
CMD_NOTIFY = 0xB
CMD_PING = 0xE
OS_PC = 0x3

NOTIFY_TYPE_MOUSE_BATTERY = 0x17  # data[0] = persen, data[1] == 1 saat charging

ESB_CHANNEL_MOUSE = 0x0

# Product ID receiver/dongle RAWm (dari tabel perangkat RAWm HUB, vendor 0x1915).
RECEIVER_PIDS = frozenset(
    {
        0x232A,
        0x232B,
        0x2335,
        0x2336,
        0x233B,
        0x233C,
        0x2346,
        0x2347,
        0x234B,
    }
)

# Keyboard RAWm (Z68A, AK60) - bukan target aplikasi mouse.
KEYBOARD_PIDS = frozenset({0x2342, 0x2345})

# Urutan mencoba receiver: yang paling umum untuk mouse lebih dulu.
_RECEIVER_ORDER = {0x232A: 0, 0x233C: 1, 0x2347: 2, 0x2336: 3}

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80

ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_DEVICE_NOT_CONNECTED = 1167
ERROR_NO_SUCH_DEVICE = 433

# Status hasil probe perangkat
PROBE_FREE = "free"
PROBE_BUSY = "busy"
PROBE_MISSING = "missing"
PROBE_UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# Error
# ---------------------------------------------------------------------------
class RawmError(Exception):
    """Kesalahan umum modul RAWm."""


class RawmDeviceNotFound(RawmError):
    """Tidak ada interface vendor RAWm (usage page 0xFF00) di sistem."""


class RawmBusy(RawmError):
    """Perangkat RAWm sedang dipegang proses lain (mis. WebHID / RAWm HUB)."""


class RawmNoAnswer(RawmError):
    """Perangkat ditemukan tetapi mouse tidak menjawab query."""


@dataclass(frozen=True)
class ReportRecord:
    """Satu record di dalam input report HID."""

    channel: Optional[int]  # None = langsung (tanpa wrapper extended)
    kind: str               # "data" atau "buffer"
    payload: bytes


@dataclass(frozen=True)
class Frame:
    """Satu frame protokol RAWm setelah penanda FF FF FF FF."""

    cmd: int
    size: int
    subtype: int
    data: bytes

    @property
    def payload(self) -> bytes:
        """Isi frame persis seperti yang dilihat web driver: subtype + data."""
        return bytes([self.subtype]) + self.data


@dataclass
class BatteryInfo:
    """Data baterai asli yang dilaporkan mouse."""

    name: str
    battery: int
    charging: bool
    wired: Optional[bool] = None
    via_receiver: bool = False
    firmware: Optional[str] = None
    product_id: Optional[int] = None
    product_name: Optional[str] = None
    path: Optional[bytes] = None
    raw: Optional[dict] = None
    source: str = "query"  # "query" atau "notify"

    def to_dict(self, updated_at: Optional[float] = None) -> dict:
        state = "charging" if self.charging else "discharging"
        data = {
            "name": self.name,
            "battery": self.battery,
            "charging": self.charging,
            "state": state,
            "wired": self.wired,
            "via_receiver": self.via_receiver,
            "firmware": self.firmware,
            "product_id": self.product_id,
            "product_name": self.product_name,
            "source": self.source,
        }
        if updated_at is not None:
            data["timestamp"] = int(updated_at)
        if self.raw is not None:
            data["raw"] = self.raw
        return data


# ---------------------------------------------------------------------------
# CRC & encoding
# ---------------------------------------------------------------------------
def crc16(data: bytes) -> int:
    """CRC-16 varian firmware RAWm (sama dengan crc16_compute di library.min.js)."""
    crc = 0xFFFF
    for byte in data:
        crc = ((crc >> 8) & 0xFF) | ((crc << 8) & 0xFFFF)
        crc ^= byte
        crc ^= (crc & 0xFF) >> 4
        crc ^= ((crc << 8) << 4) & 0xFFFF
        crc ^= ((crc & 0xFF) << 4) << 1 & 0xFFFF
        crc &= 0xFFFF
    return crc


def encode_event(cmd: int, subtype: int, data: bytes = b"", crc: bool = False) -> bytes:
    """Bangun satu frame host->device, opsional dibungkus envelope CRC."""
    if not (0 <= cmd <= 0x0F):
        raise ValueError(f"cmd tidak valid: {cmd!r}")
    if not (0 <= subtype <= 0xFF):
        raise ValueError(f"subtype tidak valid: {subtype!r}")
    size = 3 + len(data)
    if size > 0xFFF:
        raise ValueError(f"frame terlalu besar: {size}")
    inner = bytes([((size >> 8) << 4) | (cmd & 0x0F), size & 0xFF, subtype & 0xFF]) + bytes(data)
    if not crc:
        return inner
    total = len(inner) + 5
    if total > 0xFFF:
        raise ValueError(f"frame CRC terlalu besar: {total}")
    checksum = crc16(inner)
    return (
        bytes(
            [
                ((total >> 8) << 4) | 0x3,  # CMD_CONFIG
                total & 0xFF,
                0x24,  # CONFIG_TYPE_CRC
                checksum & 0xFF,
                (checksum >> 8) & 0xFF,
            ]
        )
        + inner
    )


def encode_query_frame(timestamp: Optional[float] = None) -> bytes:
    """Frame CMD_QUERY (13 byte): 00 00 + timestamp Unix 8 byte little-endian.

    Sama dengan send_event_query() di RAWm HUB Web (timestamp 64-bit) dan
    rawm_battery.py. Query tidak perlu dibungkus CRC walau perangkat
    melaporkan ``"crc": 1``.
    """
    ts = int(time.time() if timestamp is None else timestamp) & ((1 << 64) - 1)
    data = b"\x00\x00" + ts.to_bytes(8, "little")
    return encode_event(CMD_QUERY, OS_PC, data)


def make_output_reports(frame: bytes, channel: Optional[int] = None) -> list:
    """Bungkus frame menjadi report 65 byte (report ID 0 + 64 byte) untuk hidapi."""
    if not frame:
        raise ValueError("frame kosong")
    reports: list = []
    via_channel = channel is not None
    chunk_size = REPORT_SIZE - 2 if via_channel else REPORT_SIZE - 1
    for offset in range(0, len(frame), chunk_size):
        chunk = frame[offset : offset + chunk_size]
        report = bytearray(REPORT_SIZE + 1)  # byte 0 = report ID 0
        pos = 1
        if via_channel:
            report[pos] = PACKET_TYPE_EXTENDED | (int(channel) & PACKET_CHANNEL_MASK)
            pos += 1
        report[pos] = PACKET_TYPE_EVENT_DATA | (len(chunk) & PACKET_SIZE_MASK)
        report[pos + 1 : pos + 1 + len(chunk)] = chunk
        reports.append(bytes(report))
    return reports


def write_frame(dev: Any, frame: bytes, channel: Optional[int] = None) -> None:
    """Kirim frame ke perangkat melalui hidapi device handle."""
    for report in make_output_reports(frame, channel):
        written = dev.write(report)
        if isinstance(written, int) and written < 0:
            raise RawmError("Gagal menulis report HID")
        if isinstance(written, int) and 0 < written < len(report):
            LOG.debug("write() hanya menulis %d dari %d byte", written, len(report))
            raise RawmError("Tulisan report HID tidak lengkap")


# ---------------------------------------------------------------------------
# Parsing input report & reassembly frame
# ---------------------------------------------------------------------------
def iter_report_records(report: Any) -> Iterator[ReportRecord]:
    """Pecah satu input report menjadi record data / flow-control.

    Format record (bisa berurutan dalam satu report):
      [0xC0|channel]? [0x80|len] [payload...]    -> data
      [0xC0|channel]? [0x40|len] [...]           -> iklan buffer receiver
    """
    data = bytes(report)
    n = len(data)
    i = 0
    while i < n:
        channel: Optional[int] = None
        head = data[i]
        if (head & PACKET_TYPE_MASK) == PACKET_TYPE_EXTENDED:
            channel = head & PACKET_CHANNEL_MASK
            i += 1
            if i >= n:
                return
            head = data[i]
        kind = head & PACKET_TYPE_MASK
        size = head & PACKET_SIZE_MASK
        if kind == PACKET_TYPE_BUFFER_SIZE:
            yield ReportRecord(channel, "buffer", b"")
            return
        if kind != PACKET_TYPE_EVENT_DATA:
            return
        if size == 0 or i + 1 + size > n:
            return
        payload = data[i + 1 : i + 1 + size]
        yield ReportRecord(channel, "data", payload)
        i += 1 + size


class FrameStream:
    """Rakit ulang frame dari aliran payload yang mungkin terpotong antar report."""

    MARKER = b"\xff\xff\xff\xff"
    MAX_FRAME = 0x0FFF

    def __init__(self) -> None:
        self._buf = bytearray()

    def reset(self) -> None:
        self._buf.clear()

    def feed(self, payload: bytes) -> list:
        self._buf += payload
        out: list = []
        while True:
            idx = self._buf.find(self.MARKER)
            if idx < 0:
                # Simpan 3 byte terakhir: bisa jadi awal penanda yang terpotong.
                if len(self._buf) > 3:
                    del self._buf[:-3]
                return out
            if idx:
                del self._buf[:idx]
            if len(self._buf) < 6:
                return out
            size = ((self._buf[4] << 4) & 0x0F00) | self._buf[5]
            if size < 3 or size > self.MAX_FRAME:
                del self._buf[:4]  # penanda rusak; lewati
                continue
            if len(self._buf) < 4 + size:
                return out
            raw = bytes(self._buf[4 : 4 + size])
            del self._buf[: 4 + size]
            out.append(Frame(raw[0] & 0x0F, size, raw[2], raw[3:]))


def decode_query_json(frame: Frame) -> Optional[dict]:
    """Decode payload JSON dari frame CMD_QUERY_RESULT; None jika bukan JSON valid."""
    raw = frame.payload.rstrip(b"\x00")
    if not raw:
        return None
    try:
        text = raw.decode("utf-8", errors="replace")
        doc = json.loads(text)
    except (ValueError, UnicodeDecodeError) as exc:
        LOG.debug("Balasan query bukan JSON valid (%s): %r", exc, raw[:60])
        return None
    return doc if isinstance(doc, dict) else None


# ---------------------------------------------------------------------------
# Deteksi perangkat sedang dipakai (WebHID / aplikasi lain)
# ---------------------------------------------------------------------------
_kernel32_probe = None
_INVALID_HANDLE = None


def _get_probe_api():
    """Lazy-load kernel32 agar modul tetap bisa diimpor di non-Windows."""
    global _kernel32_probe, _INVALID_HANDLE
    if _kernel32_probe is not None:
        return _kernel32_probe
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,  # dwShareMode
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _kernel32_probe = k32
    return k32


def probe_path(path: Any) -> str:
    """Cek apakah path HID sedang dipegang proses lain.

    Membuka dengan dwShareMode=0 (eksklusif). Jika proses lain - termasuk tab
    Chrome/Edge yang memakai WebHID, RAWm HUB, atau tool HID lain - sedang
    memegang handle perangkat, panggilan gagal dengan ERROR_SHARING_VIOLATION
    dan fungsi ini mengembalikan PROBE_BUSY tanpa mengirim report apa pun.

    Return: PROBE_FREE, PROBE_BUSY, PROBE_MISSING, atau PROBE_UNKNOWN.
    """
    if os.name != "nt":
        return PROBE_FREE
    if isinstance(path, (bytes, bytearray)):
        try:
            path_text = bytes(path).decode("utf-8")
        except UnicodeDecodeError:
            path_text = bytes(path).decode("mbcs", errors="replace")
    else:
        path_text = str(path)

    k32 = _get_probe_api()
    ctypes.set_last_error(0)
    handle = k32.CreateFileW(
        path_text,
        GENERIC_READ | GENERIC_WRITE,
        0,  # tidak mengizinkan share apa pun
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle != _INVALID_HANDLE:
        k32.CloseHandle(handle)
        return PROBE_FREE

    err = ctypes.get_last_error()
    if err in (ERROR_SHARING_VIOLATION, ERROR_ACCESS_DENIED):
        return PROBE_BUSY
    if err in (
        ERROR_FILE_NOT_FOUND,
        ERROR_PATH_NOT_FOUND,
        ERROR_DEVICE_NOT_CONNECTED,
        ERROR_NO_SUCH_DEVICE,
    ):
        return PROBE_MISSING
    LOG.debug("probe_path: error tak terduga %d untuk %s", err, path_text)
    return PROBE_UNKNOWN


# ---------------------------------------------------------------------------
# Enumerasi perangkat RAWm
# ---------------------------------------------------------------------------
def _require_hid():
    if hid is None:
        raise RawmError(
            "Library 'hidapi' belum terpasang. Jalankan: pip install hidapi"
        )


def _device_sort_key(dev_info: dict) -> tuple:
    pid = int(dev_info.get("product_id") or 0)
    if pid in RECEIVER_PIDS:
        rank = _RECEIVER_ORDER.get(pid, 10 + (pid & 0xFF))
        return (1, rank)
    return (0, 0)  # mouse kabel/direct dicoba lebih dulu


def find_vendor_devices() -> list:
    """Kembalikan semua interface vendor RAWm (usage page 0xFF00), bukan keyboard."""
    _require_hid()
    try:
        entries = hid.enumerate(RAWM_VENDOR_ID, 0)
    except Exception as exc:  # hidapi melempar OSError
        raise RawmError(f"Gagal enumerasi HID: {exc}") from exc

    devices: list = []
    seen = set()
    for entry in entries:
        try:
            usage_page = int(entry.get("usage_page") or 0)
        except (TypeError, ValueError):
            continue
        if usage_page != VENDOR_USAGE_PAGE:
            continue
        pid = int(entry.get("product_id") or 0)
        if pid in KEYBOARD_PIDS:
            continue
        path = entry.get("path")
        if not path or path in seen:
            continue
        seen.add(path)
        devices.append(entry)
    devices.sort(key=_device_sort_key)
    return devices


def _entry_path(dev_info: dict) -> str:
    path = dev_info.get("path")
    if isinstance(path, (bytes, bytearray)):
        return bytes(path).decode("utf-8", errors="replace")
    return str(path)


def _entry_label(dev_info: dict) -> str:
    return (
        dev_info.get("product_string")
        or f"RAWm 0x{int(dev_info.get('product_id') or 0):04x}"
    )


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _as_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _clamp_int(value: Any, low: int, high: int) -> int:
    return max(low, min(high, int(round(float(value)))))


def _looks_like_receiver_doc(doc: dict) -> bool:
    if doc.get("receiver") is True:
        return True
    name = doc.get("dn")
    return isinstance(name, str) and "receiver" in name.lower()


def battery_info_from_doc(
    doc: dict,
    dev_info: dict,
    via_receiver: bool,
    source: str = "query",
) -> Optional[BatteryInfo]:
    """Ubah JSON query menjadi BatteryInfo; None jika bukan data mouse valid."""
    if not isinstance(doc, dict):
        return None
    name = doc.get("dn")
    if not isinstance(name, str) or not name.strip():
        return None
    if _looks_like_receiver_doc(doc):
        return None
    if "battery" not in doc or not _is_number(doc.get("battery")):
        return None
    try:
        battery = _clamp_int(doc["battery"], 0, 100)
    except (TypeError, ValueError, OverflowError):
        return None

    charging = _as_flag(doc.get("chr", 0))
    wired = _as_flag(doc["wired"]) if "wired" in doc else None
    firmware = doc.get("r") if isinstance(doc.get("r"), str) else None
    doc_pid = doc.get("pi")
    product_id = (
        int(doc_pid)
        if isinstance(doc_pid, int) and not isinstance(doc_pid, bool)
        else int(dev_info.get("product_id") or 0)
    )
    return BatteryInfo(
        name=name.strip(),
        battery=battery,
        charging=charging,
        wired=wired,
        via_receiver=via_receiver,
        firmware=firmware,
        product_id=product_id,
        product_name=dev_info.get("product_string"),
        path=dev_info.get("path"),
        raw=doc,
        source=source,
    )


def _query_channel(
    dev: Any,
    dev_info: dict,
    channel: Optional[int],
    timeout: float,
    debug: bool = False,
):
    """Kirim query berulang pada satu channel sampai dapat data baterai/timeout.

    Return: (BatteryInfo | None, receiver_seen: bool, notify_seen: bool)
    """
    via_receiver = channel is not None
    frame = encode_query_frame()
    stream = FrameStream()
    deadline = time.monotonic() + max(0.05, float(timeout))
    retry_interval = 0.7
    next_send = 0.0
    receiver_seen = False
    notify_data = None
    attempts = 0

    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        if now >= next_send:
            write_frame(dev, frame, channel)
            attempts += 1
            next_send = now + retry_interval
            if debug:
                LOG.debug(
                    ">> query #%d ke %s (%s)",
                    attempts,
                    _entry_label(dev_info),
                    f"channel {channel}" if via_receiver else "direct",
                )

        try:
            report = dev.read(REPORT_SIZE)
        except OSError as exc:
            raise RawmError(f"Gagal membaca report HID: {exc}") from exc

        if not report:
            # Non-blocking: beri napas singkat, jangan busy-loop.
            time.sleep(0.01)
            continue

        if debug:
            LOG.debug("<< %s", bytes(report).hex(" "))

        for record in iter_report_records(report):
            if record.kind != "data":
                continue
            if record.channel != channel:
                continue  # abaikan stream channel lain / receiver direct
            for parsed in stream.feed(record.payload):
                if parsed.cmd == CMD_QUERY_RESULT:
                    doc = decode_query_json(parsed)
                    if doc is None:
                        continue
                    info = battery_info_from_doc(doc, dev_info, via_receiver)
                    if info is not None:
                        return info, receiver_seen, False
                    if _looks_like_receiver_doc(doc) or "esb_ch" in doc:
                        receiver_seen = True
                elif (
                    parsed.cmd == CMD_NOTIFY
                    and parsed.subtype == NOTIFY_TYPE_MOUSE_BATTERY
                    and parsed.data
                ):
                    level = max(0, min(100, int(parsed.data[0])))
                    charging = len(parsed.data) > 1 and parsed.data[1] == 1
                    notify_data = (level, charging)
                elif parsed.cmd == CMD_PING:
                    # Keep-alive dari perangkat; query berikutnya tetap dikirim
                    # oleh jadwal next_send.
                    if debug:
                        LOG.debug("ping dari perangkat")

    if notify_data is not None:
        level, charging = notify_data
        label = dev_info.get("product_string") or "RAWm Mouse"
        info = BatteryInfo(
            name=label,
            battery=level,
            charging=charging,
            via_receiver=via_receiver,
            product_id=int(dev_info.get("product_id") or 0),
            product_name=dev_info.get("product_string"),
            path=dev_info.get("path"),
            raw=None,
            source="notify",
        )
        return info, receiver_seen, True
    return None, receiver_seen, False


def query_device(dev_info: dict, timeout: float = 3.0, debug: bool = False) -> BatteryInfo:
    """Buka satu kandidat perangkat dan query baterainya."""
    _require_hid()
    path = dev_info.get("path")
    pid = int(dev_info.get("product_id") or 0)
    via_receiver = pid in RECEIVER_PIDS

    dev = hid.device()
    try:
        dev.open_path(path)
    except OSError as exc:
        raise
    except Exception as exc:
        raise RawmError(f"Gagal membuka {_entry_label(dev_info)}: {exc}") from exc

    try:
        try:
            dev.set_nonblocking(1)
        except Exception:
            pass

        if via_receiver:
            info, _, _ = _query_channel(dev, dev_info, ESB_CHANNEL_MOUSE, timeout, debug)
            if info is not None:
                return info
        else:
            info, seen, _ = _query_channel(dev, dev_info, None, timeout, debug)
            if info is not None:
                return info
            # Fallback: dongle receiver yang PID-nya tidak ada di daftar.
            # Balasan langsungnya adalah identitas receiver, bukan baterai
            # mouse; query ulang lewat channel ESB 0.
            if seen:
                info, _, _ = _query_channel(dev, dev_info, ESB_CHANNEL_MOUSE, timeout, debug)
                if info is not None:
                    return info

        raise RawmNoAnswer(
            f"Tidak ada jawaban dari {_entry_label(dev_info)} "
            "(mouse mungkin tidur/off, atau bukan mouse RAWm)"
        )
    finally:
        try:
            dev.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# API utama
# ---------------------------------------------------------------------------
def read_battery(timeout: float = 3.0, debug: bool = False) -> BatteryInfo:
    """Baca sekali data baterai mouse RAWm.

    - Jika perangkat sedang dipegang proses lain (WebHID / RAWm HUB), tidak
      ada report yang dikirim dan RawmBusy dilempar.
    - Jika tidak ada perangkat RAWm: RawmDeviceNotFound.
    - Jika perangkat ada tapi tidak menjawab: RawmNoAnswer.
    """
    _require_hid()
    devices = find_vendor_devices()
    if not devices:
        raise RawmDeviceNotFound(
            "Perangkat RAWm (VID 0x1915) tidak ditemukan. "
            "Pastikan mouse/dongle receiver terpasang."
        )

    busy_count = 0
    last_error = None
    attempted = 0

    for dev_info in devices:
        label = _entry_label(dev_info)
        state = probe_path(dev_info.get("path"))
        if state == PROBE_BUSY:
            busy_count += 1
            LOG.info("%s sedang dipakai proses lain (WebHID/aplikasi lain) - dilewati", label)
            continue
        if state == PROBE_MISSING:
            LOG.debug("%s hilang saat diprobe", label)
            continue

        attempted += 1
        try:
            info = query_device(dev_info, timeout=timeout, debug=debug)
            LOG.info(
                "Baterai %s: %d%% (%s)%s",
                info.name,
                info.battery,
                "mengisi" if info.charging else "tidak mengisi",
                " via receiver" if info.via_receiver else "",
            )
            return info
        except RawmNoAnswer as exc:
            last_error = exc
            LOG.info("%s", exc)
        except RawmError as exc:
            last_error = exc
            LOG.warning("Query %s gagal: %s", label, exc)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            # hidapi tidak selalu mengisi winerror; cek ulang dengan probe
            # eksklusif untuk membedakan "dipegang proses lain" vs error HID.
            if winerror in (ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION) or (
                probe_path(dev_info.get("path")) == PROBE_BUSY
            ):
                busy_count += 1
                LOG.info("%s sedang dipakai proses lain: %s", label, exc)
            else:
                last_error = RawmError(f"Gagal mengakses {label}: {exc}")
                LOG.warning("%s", last_error)

    if busy_count:
        raise RawmBusy(
            "Perangkat RAWm sedang dipakai aplikasi lain (WebHID / RAWm HUB) — poll ditunda."
        )
    if last_error is not None:
        raise last_error
    raise RawmDeviceNotFound(
        "Perangkat RAWm tidak ditemukan. Pastikan mouse/dongle receiver terpasang."
    )


def check_devices() -> list:
    """Hanya cek status ketersediaan perangkat (tanpa membuka/mengirim report)."""
    devices = find_vendor_devices()
    return [
        {
            "product": _entry_label(d),
            "product_id": int(d.get("product_id") or 0),
            "path": _entry_path(d),
            "status": probe_path(d.get("path")),
        }
        for d in devices
    ]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_result_json(info: BatteryInfo) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(json.dumps(info.to_dict(updated_at=time.time()), ensure_ascii=False, indent=2))


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Baca baterai mouse RAWm (VID 0x1915) lewat protokol vendor HID."
    )
    parser.add_argument("--json", action="store_true", help="cetak hasil sebagai JSON")
    parser.add_argument("--debug", action="store_true", help="log report HID mentah")
    parser.add_argument("--timeout", type=float, default=3.0, help="batas tunggu jawaban (detik)")
    parser.add_argument(
        "--check",
        action="store_true",
        help="hanya cek apakah perangkat sedang dipakai proses lain (WebHID), tanpa query",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="[%(asctime)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.check:
        try:
            rows = check_devices()
        except RawmError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            if not rows:
                print("Tidak ada perangkat RAWm (vendor 0x1915, usage page 0xFF00) ditemukan.")
            for row in rows:
                print(f"{row['product']} (0x{row['product_id']:04x}): {row['status']}")
        if not rows:
            return 3
        if any(r["status"] == PROBE_FREE for r in rows):
            return 0
        if any(r["status"] == PROBE_BUSY for r in rows):
            return 2
        return 3

    try:
        info = read_battery(timeout=args.timeout, debug=args.debug)
    except RawmBusy as exc:
        print(f"busy: {exc}", file=sys.stderr)
        return 2
    except RawmDeviceNotFound as exc:
        print(f"not found: {exc}", file=sys.stderr)
        return 3
    except RawmNoAnswer as exc:
        print(f"no answer: {exc}", file=sys.stderr)
        return 4
    except RawmError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        _print_result_json(info)
    else:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        state = "charging" if info.charging else "discharging"
        via = " via receiver" if info.via_receiver else ""
        print(f"{info.name}: {info.battery}% ({state}){via}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
