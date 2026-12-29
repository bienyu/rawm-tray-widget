"""Unit test protokol RAWm dan alur read_battery (tanpa hardware)."""

from __future__ import annotations

import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rawm_mouse as rm  # noqa: E402

MARKER = b"\xff\xff\xff\xff"


def json_frame(doc: dict) -> bytes:
    payload = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    return rm.encode_event(rm.CMD_QUERY_RESULT, payload[0], payload[1:])


def notify_frame(level: int, charging: int, subtype: int = rm.NOTIFY_TYPE_MOUSE_BATTERY) -> bytes:
    return rm.encode_event(rm.CMD_NOTIFY, subtype, bytes([level, charging]))


def stream_to_reports(stream: bytes, chunk: int = 63) -> list:
    """Bagi aliran payload menjadi input report langsung (0x80|len)."""
    reports = []
    for off in range(0, len(stream), chunk):
        part = stream[off : off + chunk]
        report = bytearray(rm.REPORT_SIZE)
        report[0] = rm.PACKET_TYPE_EVENT_DATA | len(part)
        report[1 : 1 + len(part)] = part
        reports.append(bytes(report))
    return reports


def stream_to_extended_reports(channel: int, stream: bytes, chunk: int = 62) -> list:
    """Bagi aliran payload menjadi input report extended 0xC0|channel."""
    reports = []
    for off in range(0, len(stream), chunk):
        part = stream[off : off + chunk]
        report = bytearray(rm.REPORT_SIZE)
        report[0] = rm.PACKET_TYPE_EXTENDED | (channel & 0x3F)
        report[1] = rm.PACKET_TYPE_EVENT_DATA | len(part)
        report[2 : 2 + len(part)] = part
        reports.append(bytes(report))
    return reports


def flow_control_report(channel: int = 0) -> bytes:
    report = bytearray(rm.REPORT_SIZE)
    report[0] = rm.PACKET_TYPE_EXTENDED | (channel & 0x3F)
    report[1] = rm.PACKET_TYPE_BUFFER_SIZE | 0x12
    report[2] = 0x10
    return bytes(report)


class FakeDevice:
    """Tiruan hid.device() dengan inbox report yang diisi responder."""

    def __init__(self, opener, path, responder, log):
        self.path = path
        self.opener = opener
        self.responder = responder
        self.log = log
        self.inbox = []
        self.written = []
        self.closed = False
        self.nonblocking = None

    def set_nonblocking(self, value):
        self.nonblocking = value

    def write(self, data):
        payload = bytes(data)
        assert len(payload) == rm.REPORT_SIZE + 1, "hidapi write harus 65 byte (report ID 0 + 64)"
        assert payload[0] == 0, "report ID harus 0"
        self.written.append(payload)
        self.log.append(("write", payload))
        if self.responder is not None:
            for report in self.responder(self, payload) or []:
                self.inbox.append(report)
        return len(payload)

    def read(self, max_length=64):
        if not self.inbox:
            return []
        report = self.inbox.pop(0)
        self.log.append(("read", report))
        return list(report[:max_length])

    def close(self):
        self.closed = True
        self.log.append(("close", self.path))


class FakeHidModule:
    def __init__(self, entries, responders=None, log=None):
        self.entries = list(entries)
        self.responders = responders or {}
        self.log = log if log is not None else []
        self.opened = []
        self.devices = []

    def enumerate(self, vendor_id=0, product_id=0):
        assert vendor_id == rm.RAWM_VENDOR_ID
        return list(self.entries)

    def device(self):
        return FakeDevice(self, None, None, self.log)

    def open_path(self, dev, path):
        dev.path = path
        dev.opener = self
        dev.responder = self.responders.get(path)
        self.opened.append(path)
        self.devices.append(dev)

    # dipanggil oleh FakeDevice? Tidak - dev.open_path di bawah ini yang dipakai.
    def _open(self, dev, path):
        self.open_path(dev, path)


class FakeHidDevice(FakeDevice):
    def open_path(self, path):
        self.path = path
        self.responder = self.opener.responders.get(path)
        self.opener.opened.append(path)
        self.opener.devices.append(self)
        self.log.append(("open", path))


class FakeHid(FakeHidModule):
    def device(self):
        return FakeHidDevice(self, None, None, self.log)


def vendor_entry(pid: int, path: bytes, product: str, usage_page: int = 0xFF00) -> dict:
    return {
        "path": path,
        "vendor_id": rm.RAWM_VENDOR_ID,
        "product_id": pid,
        "product_string": product,
        "usage_page": usage_page,
        "usage": 1,
        "interface_number": 2,
    }


class EncodingTests(unittest.TestCase):
    def test_crc_vectors(self):
        self.assertEqual(rm.crc16(b""), 0xFFFF)
        self.assertEqual(rm.crc16(b"\x00"), 0xE1F0)
        self.assertEqual(rm.crc16(b"\x01\x02\x03"), 0xADAD)
        self.assertEqual(
            rm.crc16(bytes([0x01, 0x0B, 0x03, 0, 0, 0x92, 0x2F, 0xE9, 0x6A, 0, 0])),
            0xD918,
        )

    def test_query_frame(self):
        # Sama dengan send_event_query() RAWm HUB: 5 byte header + timestamp 8 byte.
        frame = rm.encode_query_frame(timestamp=0x010203040506)
        self.assertEqual(len(frame), 13)
        self.assertEqual(frame[:5], bytes([0x01, 0x0D, 0x03, 0x00, 0x00]))
        self.assertEqual(frame[5:], bytes([0x06, 0x05, 0x04, 0x03, 0x02, 0x01, 0x00, 0x00]))
        self.assertEqual(frame[0] & 0x0F, rm.CMD_QUERY)

    def test_query_frame_real_timestamp_fits_u64(self):
        frame = rm.encode_query_frame(timestamp=1_800_000_000)
        self.assertEqual(len(frame), 13)
        self.assertEqual(frame[1], 13)
        ts = int.from_bytes(frame[5:13], "little")
        self.assertEqual(ts, 1_800_000_000)

    def test_direct_report_wrapping(self):
        frame = rm.encode_query_frame(timestamp=1000)
        reports = rm.make_output_reports(frame)
        self.assertEqual(len(reports), 1)
        rep = reports[0]
        self.assertEqual(len(rep), 65)
        self.assertEqual(rep[0], 0)
        self.assertEqual(rep[1], 0x80 | 13)
        self.assertEqual(rep[2:15], frame)
        self.assertEqual(rep[15:], bytes(50))

    def test_extended_report_wrapping_and_chunking(self):
        frame = bytes(range(200))
        direct = rm.make_output_reports(frame)
        self.assertEqual([r[1] & 0x3F for r in direct], [63, 63, 63, 11])
        for rep in direct:
            self.assertEqual(len(rep), 65)
            self.assertEqual(rep[0], 0)
            self.assertEqual(rep[1] & 0xC0, 0x80)
        rebuilt = b"".join(r[2 : 2 + (r[1] & 0x3F)] for r in direct)
        self.assertEqual(rebuilt, frame)

        ext = rm.make_output_reports(frame, channel=0)
        self.assertEqual(len(ext), 4)
        self.assertEqual([r[2] & 0x3F for r in ext], [62, 62, 62, 14])
        for rep in ext:
            self.assertEqual(len(rep), 65)
            self.assertEqual(rep[0], 0)
            self.assertEqual(rep[1], 0xC0)
            self.assertEqual(rep[2] & 0xC0, 0x80)
        rebuilt = b"".join(r[3 : 3 + (r[2] & 0x3F)] for r in ext)
        self.assertEqual(rebuilt, frame)
        ext1 = rm.make_output_reports(b"abc", channel=0x25)
        self.assertEqual(ext1[0][1], 0xC0 | 0x25)
        self.assertEqual(ext1[0][2], 0x80 | 3)

    def test_encode_event_bounds(self):
        with self.assertRaises(ValueError):
            rm.encode_event(0x10, 0)
        with self.assertRaises(ValueError):
            rm.encode_event(1, 0x100)
        with self.assertRaises(ValueError):
            rm.encode_event(1, 0, bytes(0xFFF))

    def test_crc_envelope(self):
        frame = rm.encode_event(rm.CMD_QUERY, rm.OS_PC, bytes(8), crc=True)
        total = ((frame[0] >> 4) << 8) | frame[1]
        self.assertEqual(total, 11 + 5)
        self.assertEqual(frame[0] & 0x0F, 0x3)
        self.assertEqual(frame[2], 0x24)
        inner = frame[5:]
        checksum = rm.crc16(inner)
        self.assertEqual(frame[3] | (frame[4] << 8), checksum)


class RecordTests(unittest.TestCase):
    def test_direct_record(self):
        report = bytearray(64)
        report[0] = 0x80 | 4
        report[1:5] = b"abcd"
        recs = list(rm.iter_report_records(report))
        self.assertEqual(recs, [rm.ReportRecord(None, "data", b"abcd")])

    def test_extended_record(self):
        report = bytearray(64)
        report[0] = 0xC0 | 5
        report[1] = 0x80 | 3
        report[2:5] = b"xyz"
        recs = list(rm.iter_report_records(report))
        self.assertEqual(recs, [rm.ReportRecord(5, "data", b"xyz")])

    def test_buffer_size_record_ignored(self):
        recs = list(rm.iter_report_records(flow_control_report(0)))
        self.assertEqual(recs, [rm.ReportRecord(0, "buffer", b"")])

    def test_multiple_records_in_one_report(self):
        report = bytes(
            [
                0xC0,
                0x80 | 3,
                1,
                2,
                3,
                0xC1,
                0x80 | 2,
                9,
                8,
            ]
        ) + bytes(55)
        recs = list(rm.iter_report_records(report))
        self.assertEqual(
            recs,
            [
                rm.ReportRecord(0, "data", b"\x01\x02\x03"),
                rm.ReportRecord(1, "data", b"\x09\x08"),
            ],
        )

    def test_truncated_or_empty_records(self):
        self.assertEqual(list(rm.iter_report_records(b"")), [])
        self.assertEqual(list(rm.iter_report_records(b"\x00" * 64)), [])
        self.assertEqual(list(rm.iter_report_records(bytes([0xC0, 0x80 | 10, 1, 2]))), [])
        self.assertEqual(list(rm.iter_report_records(bytes([0x80, 0]))), [])

    def test_padding_zero_after_direct_record(self):
        report = bytearray(64)
        report[0] = 0x80 | 2
        report[1:3] = b"hi"
        self.assertEqual(
            list(rm.iter_report_records(report)), [rm.ReportRecord(None, "data", b"hi")]
        )


class FrameStreamTests(unittest.TestCase):
    def test_split_marker_and_frame(self):
        frame1 = rm.encode_event(rm.CMD_QUERY_RESULT, 0x7B, b'"battery":1}')
        frame2 = rm.encode_event(rm.CMD_NOTIFY, 0x17, b"\x2a\x01")
        wire = b"\x12\x34" + MARKER + frame1 + MARKER + frame2
        stream = rm.FrameStream()
        out = []
        for i in range(len(wire)):
            out.extend(stream.feed(wire[i : i + 1]))
        self.assertEqual([f.cmd for f in out], [rm.CMD_QUERY_RESULT, rm.CMD_NOTIFY])
        self.assertEqual(out[0].payload, b"{" + b'"battery":1}')
        self.assertEqual(out[1].subtype, 0x17)
        self.assertEqual(out[1].data, b"\x2a\x01")

    def test_garbage_before_marker_skipped(self):
        frame = rm.encode_event(rm.CMD_NOTIFY, 0x17, b"\x50\x00")
        stream = rm.FrameStream()
        out = stream.feed(b"garbage" + MARKER + frame)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].data, b"\x50\x00")

    def test_multiple_frames_one_feed(self):
        f1 = rm.encode_event(rm.CMD_PING, 0, b"")
        f2 = rm.encode_event(rm.CMD_NOTIFY, 0x17, b"\x20\x00")
        out = rm.FrameStream().feed(MARKER + f1 + MARKER + f2)
        self.assertEqual([f.cmd for f in out], [rm.CMD_PING, rm.CMD_NOTIFY])

    def test_invalid_size_marker_skipped(self):
        bad = MARKER + bytes([0x02, 0x01])  # size 1 < 3
        good = MARKER + rm.encode_event(rm.CMD_NOTIFY, 0x17, b"\x21\x00")
        out = rm.FrameStream().feed(bad + good)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].subtype, 0x17)

    def test_incomplete_frame_buffered(self):
        frame = rm.encode_event(rm.CMD_NOTIFY, 0x17, b"\x21\x01")
        stream = rm.FrameStream()
        self.assertEqual(stream.feed(MARKER + frame[:-1]), [])
        out = stream.feed(frame[-1:])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].data, b"\x21\x01")


class JsonTests(unittest.TestCase):
    def test_decode_json_with_trailing_nuls(self):
        doc = {"dn": "ER21Pro", "battery": 87, "chr": 0}
        frame = rm.Frame(rm.CMD_QUERY_RESULT, 0, 0x7B, json.dumps(doc).encode()[1:] + b"\x00\x00")
        self.assertEqual(rm.decode_query_json(frame), doc)

    def test_decode_json_invalid(self):
        self.assertIsNone(rm.decode_query_json(rm.Frame(2, 3, 0x7B, b"nope")))
        self.assertIsNone(rm.decode_query_json(rm.Frame(2, 3, 0x7B, b"[1,2,3]")))

    def test_battery_info_from_doc(self):
        info = rm.battery_info_from_doc(
            {"dn": " ER21Pro ", "battery": 103.6, "chr": 1, "r": "G-1.0.0", "pi": 0x2338, "wired": 0},
            vendor_entry(0x2338, b"p", "ER21Pro"),
            via_receiver=False,
        )
        self.assertEqual(info.name, "ER21Pro")
        self.assertEqual(info.battery, 100)
        self.assertTrue(info.charging)
        self.assertEqual(info.firmware, "G-1.0.0")
        self.assertEqual(info.product_id, 0x2338)
        self.assertFalse(info.wired)
        self.assertFalse(info.via_receiver)

    def test_battery_info_rejects_receiver_and_invalid(self):
        dev = vendor_entry(0x232A, b"p", "USB Receiver")
        self.assertIsNone(
            rm.battery_info_from_doc({"dn": "RAWM HS Receiver", "battery": 100}, dev, True)
        )
        self.assertIsNone(
            rm.battery_info_from_doc({"dn": "Mouse", "battery": 100, "receiver": True}, dev, True)
        )
        self.assertIsNone(rm.battery_info_from_doc({"battery": 50}, dev, False))
        self.assertIsNone(rm.battery_info_from_doc({"dn": "Mouse"}, dev, False))
        self.assertIsNone(
            rm.battery_info_from_doc({"dn": "Mouse", "battery": True}, dev, False)
        )


class ReadBatteryTests(unittest.TestCase):
    def setUp(self):
        self.log = []

    def _run(self, fake_hid, probe="free", timeout=0.35):
        with mock.patch.object(rm, "hid", fake_hid), mock.patch.object(
            rm, "probe_path", return_value=probe
        ):
            return rm.read_battery(timeout=timeout)

    def test_direct_mouse_success(self):
        device_doc = {
            "dn": "LEVIATHAN V4",
            "pi": 0x234A,
            "r": "G-1.0.0",
            "battery": 64,
            "chr": 1,
            "wired": 0,
        }

        def responder(dev, report):
            device_doc["battery"] = 64  # jawaban query pertama
            wire = MARKER + json_frame(device_doc) + b"\x00\x00"
            return stream_to_reports(wire, 63)

        path = b"p-direct"
        fake = FakeHid([vendor_entry(0x234A, path, "LEVIATHAN V4")], {path: responder}, self.log)
        info = self._run(fake)
        self.assertEqual(info.name, "LEVIATHAN V4")
        self.assertEqual(info.battery, 64)
        self.assertTrue(info.charging)
        self.assertFalse(info.via_receiver)
        self.assertEqual(info.firmware, "G-1.0.0")
        self.assertEqual(info.source, "query")
        self.assertEqual(fake.opened, [path])
        self.assertTrue(fake.devices[0].closed)
        self.assertIsNone(fake.devices[0].nonblocking == 0 or None)
        # Pastikan report pertama adalah query langsung.
        first = fake.devices[0].written[0]
        self.assertEqual(first[1] & 0xC0, 0x80)
        self.assertEqual(first[1] & 0x3F, 13)
        self.assertEqual(first[2], rm.CMD_QUERY)
        self.assertEqual(first[3], 13)
        self.assertEqual(first[4], rm.OS_PC)
        self.assertEqual(first[5:7], b"\x00\x00")

    def test_direct_mouse_json_split_across_reports(self):
        doc = {
            "dn": "ER21Pro",
            "pi": 0x2338,
            "battery": 87,
            "chr": 0,
            "cpi": 1600,
            "kdf": list(range(60)),
        }
        wire = MARKER + json_frame(doc) + b"\x00\x00"

        def responder(dev, report):
            return stream_to_reports(wire, 63)

        path = b"p-direct"
        fake = FakeHid([vendor_entry(0x2338, path, "ER21Pro")], {path: responder}, self.log)
        info = self._run(fake)
        self.assertEqual(info.battery, 87)
        self.assertFalse(info.charging)

    def test_receiver_queries_channel_zero_and_ignores_other_channels(self):
        doc = {"dn": "ES21Pro", "pi": 0x2352, "battery": 55, "chr": 1, "esb_ch": 0}
        wrong = {"dn": "Keyboard", "battery": 99, "chr": 0}
        stream = MARKER + json_frame(doc) + b"\x00"
        wrong_wire = MARKER + json_frame(wrong)
        sent_state = {"first": True}

        def responder(dev, report):
            if sent_state["first"]:
                sent_state["first"] = False
                # flow-control (harus diabaikan), lalu data dari channel lain (diabaikan),
                # lalu jawaban mouse di channel 0 yang terpecah dua report.
                return (
                    [flow_control_report(0)]
                    + stream_to_extended_reports(1, wrong_wire, 62)
                    + stream_to_extended_reports(0, stream, 62)
                )
            return []

        path = b"p-recv"
        fake = FakeHid([vendor_entry(0x232A, path, "RAWm Receiver")], {path: responder}, self.log)
        info = self._run(fake, timeout=0.5)
        self.assertEqual(info.name, "ES21Pro")
        self.assertEqual(info.battery, 55)
        self.assertTrue(info.charging)
        self.assertTrue(info.via_receiver)
        self.assertEqual(fake.opened, [path])
        self.assertTrue(fake.devices[0].closed)
        first = fake.devices[0].written[0]
        self.assertEqual(first[1], 0xC0)  # extended, channel 0
        self.assertEqual(first[2], 0x80 | 13)
        self.assertEqual(first[3], rm.CMD_QUERY)
        self.assertEqual(first[4], 13)
        self.assertEqual(first[5], rm.OS_PC)
        self.assertEqual(len(stream_to_extended_reports(0, stream, 62)), 2)

    def test_busy_skips_without_opening_or_writing(self):
        entries = [vendor_entry(0x232A, b"p-recv", "RAWm Receiver")]
        fake = FakeHid(entries, {}, self.log)
        with self.assertRaises(rm.RawmBusy):
            self._run(fake, probe="busy")
        self.assertEqual(fake.opened, [])
        self.assertEqual(fake.log, [])
        self.assertEqual(fake.devices, [])

    def test_busy_first_candidate_then_free_second(self):
        doc = {"dn": "SA-MH01", "pi": 0x232C, "battery": 71, "chr": 0}

        def responder(dev, report):
            return stream_to_reports(MARKER + json_frame(doc))

        path_a, path_b = b"p-a", b"p-b"
        entries = [
            vendor_entry(0x232A, path_a, "RAWm Receiver"),
            vendor_entry(0x232C, path_b, "SA-MH01"),
        ]
        fake = FakeHid(entries, {path_b: responder}, self.log)

        def probe(path):
            return "busy" if path == path_a else "free"

        with mock.patch.object(rm, "hid", fake), mock.patch.object(rm, "probe_path", side_effect=probe):
            info = rm.read_battery(timeout=0.4)
        self.assertEqual(info.name, "SA-MH01")
        self.assertEqual(info.battery, 71)
        self.assertEqual(fake.opened, [path_b])

    def test_no_answer_raises(self):
        path = b"p-recv"
        fake = FakeHid([vendor_entry(0x232A, path, "RAWm Receiver")], {path: None}, self.log)
        start = time.monotonic()
        with self.assertRaises(rm.RawmNoAnswer):
            self._run(fake, timeout=0.15)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.1)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(fake.devices[0].closed)
        self.assertGreaterEqual(len(fake.devices[0].written), 1)

    def test_no_devices_raises_not_found(self):
        fake = FakeHid([], {}, self.log)
        with self.assertRaises(rm.RawmDeviceNotFound):
            self._run(fake)

    def test_keyboard_interfaces_are_filtered(self):
        entries = [
            vendor_entry(0x2342, b"kb", "Z68A"),
            vendor_entry(0x2345, b"kb2", "AK60"),
            vendor_entry(0x234A, b"mouse", "LEVIATHAN V4"),
            vendor_entry(0x234A, b"mouse-kbd", "LEVIATHAN V4", usage_page=0x01),
        ]
        fake = FakeHid(entries, {}, self.log)
        with mock.patch.object(rm, "hid", fake):
            devices = rm.find_vendor_devices()
        self.assertEqual([d["path"] for d in devices], [b"mouse"])

    def test_direct_candidates_sorted_before_receivers(self):
        entries = [
            vendor_entry(0x232A, b"recv", "USB Receiver"),
            vendor_entry(0x234A, b"mouse", "LEVIATHAN V4"),
        ]
        fake = FakeHid(entries, {}, self.log)
        with mock.patch.object(rm, "hid", fake):
            devices = rm.find_vendor_devices()
        self.assertEqual([d["path"] for d in devices], [b"mouse", b"recv"])

    def test_notification_fallback(self):
        def responder(dev, report):
            return stream_to_extended_reports(0, MARKER + notify_frame(37, 1))

        path = b"p-recv"
        fake = FakeHid([vendor_entry(0x232A, path, "RAWm Receiver")], {path: responder}, self.log)
        info = self._run(fake, timeout=0.2)
        self.assertEqual(info.battery, 37)
        self.assertTrue(info.charging)
        self.assertEqual(info.source, "notify")
        self.assertEqual(info.name, "RAWm Receiver")

    def test_receiver_identity_direct_falls_back_to_channel_zero(self):
        mouse_doc = {"dn": "SA-MH01", "pi": 0x232C, "battery": 77, "chr": 0}
        recv_doc = {"dn": "Unknown Receiver", "pi": 0x2999, "battery": 100, "esb_ch": 255}
        state = {"n": 0}

        def responder(dev, report):
            state["n"] += 1
            # report[1] bit 0xC0 == 0xC0 -> lewat wrapper extended channel 0
            via_channel = (report[1] & 0xC0) == 0xC0
            if via_channel:
                return stream_to_extended_reports(0, MARKER + json_frame(mouse_doc), 62)
            return stream_to_reports(MARKER + json_frame(recv_doc), 63)

        path = b"p-mystery"
        fake = FakeHid([vendor_entry(0x2999, path, "USB Receiver")], {path: responder}, self.log)
        info = self._run(fake, timeout=0.25)
        self.assertEqual(info.name, "SA-MH01")
        self.assertEqual(info.battery, 77)
        self.assertTrue(info.via_receiver)
        self.assertGreaterEqual(len(fake.devices[0].written), 2)
        # query pertama direct, berikutnya channel 0
        self.assertEqual(fake.devices[0].written[0][1] & 0xC0, 0x80)
        self.assertEqual(fake.devices[0].written[1][1] & 0xC0, 0xC0)

    def test_direct_receiver_doc_without_fallback_does_not_show_default_100(self):
        recv_doc = {"dn": "RAWM Receiver", "pi": 0x232A, "battery": 100, "esb_ch": 255}

        def responder(dev, report):
            return stream_to_reports(MARKER + json_frame(recv_doc), 63)

        path = b"p-recv"
        fake = FakeHid([vendor_entry(0x2998, path, "USB Receiver")], {path: responder}, self.log)
        with self.assertRaises(rm.RawmNoAnswer):
            self._run(fake, timeout=0.15)


if __name__ == "__main__":
    unittest.main(verbosity=2)
