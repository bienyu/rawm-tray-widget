"""Unit test logika tray (tanpa pystray/Windows asli)."""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tray_app  # noqa: E402
from rawm_mouse import (  # noqa: E402
    BatteryInfo,
    RawmBusy,
    RawmDeviceNotFound,
    RawmNoAnswer,
)


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeIcon:
    def __init__(self) -> None:
        self.icon = None
        self.title = ""
        self.visible = False
        self.update_count = 0
        self.notify_calls = []
        self.stopped = False

    def update_menu(self) -> None:
        self.update_count += 1

    def notify(self, message, title=None) -> None:
        self.notify_calls.append((title, message))

    def stop(self) -> None:
        self.stopped = True


def info(percent: int = 85, charging: bool = False, name: str = "LEVIATHAN V4") -> BatteryInfo:
    return BatteryInfo(name=name, battery=percent, charging=charging)


class IconTests(unittest.TestCase):
    def test_level_colors(self):
        self.assertEqual(tray_app.level_color(40, False), tray_app.LEVEL_COLORS[0][1])
        self.assertEqual(tray_app.level_color(39, False), tray_app.LEVEL_COLORS[1][1])
        self.assertEqual(tray_app.level_color(30, False), tray_app.LEVEL_COLORS[1][1])
        self.assertEqual(tray_app.level_color(29, False), tray_app.LEVEL_COLORS[2][1])
        self.assertEqual(tray_app.level_color(0, False), tray_app.LEVEL_COLORS[2][1])
        self.assertEqual(tray_app.level_color(None, False), tray_app.UNKNOWN_COLOR)
        self.assertEqual(tray_app.level_color(15, True), tray_app.CHARGING_COLOR)
        self.assertEqual(tray_app.level_color(None, True), tray_app.CHARGING_COLOR)

    def test_make_icon_all_states(self):
        for percent, charging in ((None, False), (None, True), (5, False), (85, False), (100, True)):
            image = tray_app.make_icon(percent, charging)
            self.assertEqual(image.size, (64, 64))
            self.assertEqual(image.mode, "RGBA")
            alpha = image.getchannel("A")
            self.assertIsNotNone(alpha.getbbox(), f"ikon kosong untuk {percent}")

    def test_charging_differs_from_discharging(self):
        plain = tray_app.make_icon(80, False).tobytes()
        charging = tray_app.make_icon(80, True).tobytes()
        self.assertNotEqual(plain, charging)


class MonitorTests(unittest.TestCase):
    def make_monitor(self, clock=None, reader=None, notifier=None):
        return tray_app.TrayMonitor(
            interval_sec=1800.0,
            busy_retry_sec=60.0,
            error_retry_sec=300.0,
            timeout=3.0,
            debug=False,
            clock=clock or FakeClock(),
            reader=reader or (lambda timeout, debug: info()),
            notifier=notifier,
        )

    def test_success_schedules_next_poll_30_minutes(self):
        clock = FakeClock(1000.0)
        calls = []

        def reader(**kwargs):
            calls.append(kwargs)
            return info(85)

        m = self.make_monitor(clock=clock, reader=reader)
        self.assertEqual(m.state.next_poll_at, 1000.0)
        m._poll_once()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], {"timeout": 3.0, "debug": False})
        self.assertEqual(m.state.info.battery, 85)
        self.assertEqual(m.state.updated_at, 1000.0)
        self.assertFalse(m.state.busy)
        self.assertIsNone(m.state.error)
        self.assertEqual(m.state.next_poll_at, 2800.0)
        self.assertEqual(m.status_line(), "Baterai: 85% (tidak mengisi)")
        self.assertIn("RAWm LEVIATHAN V4: 85% (tidak mengisi)", m.tooltip())
        self.assertIn("poll ", m.tooltip())
        self.assertLessEqual(len(m.tooltip()), 127)

    def test_charging_status_line(self):
        m = self.make_monitor(reader=lambda timeout, debug: info(42, charging=True))
        m._poll_once()
        self.assertEqual(m.status_line(), "Baterai: 42% (mengisi daya)")
        self.assertIn("mengisi", m.tooltip())

    def test_busy_without_data_skips_and_retries_soon(self):
        clock = FakeClock(2000.0)
        calls = []

        def reader(**kwargs):
            calls.append(1)
            raise RawmBusy("sedang dipakai")

        m = self.make_monitor(clock=clock, reader=reader)
        m._poll_once()
        self.assertTrue(m.state.busy)
        self.assertIsNone(m.state.error)
        self.assertIsNone(m.state.info)
        self.assertEqual(m.state.next_poll_at, 2060.0)
        self.assertEqual(m.status_line(), "Baterai: belum ada data")
        self.assertIn("Ditunda", m.detail_line())
        self.assertIn("DITUNDA", m.tooltip())
        self.assertIn("cek lagi", m.tooltip())

        clock.advance(60.0)
        m._poll_once()
        self.assertEqual(len(calls), 2)
        self.assertEqual(m.state.next_poll_at, 2120.0)

    def test_busy_after_success_keeps_last_reading_and_timestamp(self):
        clock = FakeClock(3000.0)
        mode = {"busy": False}

        def reader(**kwargs):
            if mode["busy"]:
                raise RawmBusy("dipakai")
            return info(73)

        m = self.make_monitor(clock=clock, reader=reader)
        icon = FakeIcon()
        m._icon = icon
        m._poll_once()
        self.assertEqual(m.state.info.battery, 73)
        self.assertEqual(m.state.updated_at, 3000.0)
        self.assertEqual(icon.icon.size, (64, 64))

        mode["busy"] = True
        clock.advance(1800.0)
        m._poll_once()
        self.assertTrue(m.state.busy)
        self.assertEqual(m.state.info.battery, 73)
        self.assertEqual(m.state.updated_at, 3000.0)
        self.assertEqual(m.state.next_poll_at, 4800.0 + 60.0)
        self.assertEqual(m.status_line(), "Baterai: 73% (tidak mengisi)")
        self.assertIn("73%", m.tooltip())
        self.assertIn("DITUNDA", m.tooltip())
        self.assertIn("cek lagi", m.tooltip())
        self.assertIn("Cek bebas WebHID berikutnya", m.next_line())
        self.assertIn("Ditunda", m.detail_line())
        self.assertEqual(icon.title, m.tooltip())

        # Perangkat bebas lagi: poll sukses, status busy hilang.
        mode["busy"] = False
        clock.advance(60.0)
        m._poll_once()
        self.assertFalse(m.state.busy)
        self.assertEqual(m.state.updated_at, 4860.0)
        self.assertEqual(m.state.next_poll_at, 4860.0 + 1800.0)
        self.assertNotIn("DITUNDA", m.tooltip())

    def test_no_answer_error_and_recovery(self):
        clock = FakeClock(4000.0)
        mode = {"fail": True}

        def reader(**kwargs):
            if mode["fail"]:
                raise RawmNoAnswer("Mouse tidak menjawab (tidur/off?)")
            return info(60)

        m = self.make_monitor(clock=clock, reader=reader)
        m._poll_once()
        self.assertIsNone(m.state.info)
        self.assertFalse(m.state.busy)
        self.assertIn("Mouse tidak menjawab", m.state.error)
        self.assertEqual(m.state.next_poll_at, 4300.0)
        self.assertTrue(m.detail_line().startswith("Gagal:"))
        self.assertIn("poll ", m.tooltip())

        mode["fail"] = False
        clock.advance(300.0)
        m._poll_once()
        self.assertIsNone(m.state.error)
        self.assertEqual(m.state.info.battery, 60)
        self.assertEqual(m.state.next_poll_at, 4300.0 + 1800.0)

    def test_not_found_and_unexpected_exception_are_caught(self):
        def not_found(**kwargs):
            raise RawmDeviceNotFound("Perangkat RAWm tidak ditemukan.")

        m = self.make_monitor(clock=FakeClock(5000.0), reader=not_found)
        m._poll_once()
        self.assertIn("tidak ditemukan", m.state.error)
        self.assertEqual(m.state.next_poll_at, 5300.0)

        def boom(**kwargs):
            raise RuntimeError("boom")

        clock = FakeClock(6000.0)
        m2 = self.make_monitor(clock=clock, reader=boom)
        m2._poll_once()  # tidak boleh melempar
        self.assertEqual(m2.state.error, "boom")
        self.assertEqual(m2.state.next_poll_at, 6300.0)
        self.assertIn("boom", m2.tooltip())

    def test_low_battery_notifies_once_per_run_only_when_discharging(self):
        clock = FakeClock(7000.0)
        notes = []
        m = self.make_monitor(
            clock=clock,
            reader=lambda timeout, debug: info(15, charging=False),
            notifier=lambda title, message: notes.append((title, message)),
        )
        m._poll_once()
        self.assertEqual(len(notes), 1)
        self.assertIn("lemah", notes[0][0])
        self.assertIn("15%", notes[0][1])

        clock.advance(1800.0)
        m._poll_once()
        self.assertEqual(len(notes), 1, "notifikasi lemah hanya sekali per run")

        charging_notes = []
        m_charging = self.make_monitor(
            clock=clock,
            reader=lambda timeout, debug: info(10, charging=True),
            notifier=lambda title, message: charging_notes.append((title, message)),
        )
        m_charging._poll_once()
        self.assertEqual(charging_notes, [], "saat charging tidak ada peringatan lemah")

    def test_low_battery_notification_via_icon_when_no_notifier(self):
        icon = FakeIcon()
        m = self.make_monitor(
            clock=FakeClock(7100.0),
            reader=lambda timeout, debug: info(12, charging=False),
        )
        m._icon = icon
        m._poll_once()
        self.assertEqual(len(icon.notify_calls), 1)
        title, message = icon.notify_calls[0]
        self.assertIn("lemah", title)
        self.assertIn("12%", message)
        self.assertEqual(icon.title, m.tooltip())

    def test_manual_refresh_polls_immediately_and_notifies_result(self):
        clock = FakeClock(8000.0)
        calls = []

        def reader(**kwargs):
            calls.append(1)
            return info(66, charging=False)

        notes = []
        m = self.make_monitor(
            clock=clock,
            reader=reader,
            notifier=lambda title, message: notes.append((title, message)),
        )
        m._poll_once()
        self.assertEqual(m.state.next_poll_at, 9800.0)
        self.assertEqual(notes, [])

        clock.advance(100.0)
        m.request_refresh()
        self.assertTrue(m._manual_pending)
        self.assertEqual(m.state.next_poll_at, 8100.0)
        m._poll_once()
        self.assertEqual(len(calls), 2)
        self.assertFalse(m._manual_pending)
        self.assertEqual(m.state.updated_at, 8100.0)
        self.assertEqual(m.state.next_poll_at, 8100.0 + 1800.0)
        self.assertEqual(len(notes), 1)
        self.assertIn("66%", notes[0][1])

    def test_manual_refresh_while_busy_notifies_postponed(self):
        notes = []
        m = self.make_monitor(
            clock=FakeClock(9000.0),
            reader=lambda timeout, debug: (_ for _ in ()).throw(RawmBusy("dipakai")),
            notifier=lambda title, message: notes.append((title, message)),
        )
        m.request_refresh()
        m._poll_once()
        self.assertEqual(len(notes), 1)
        self.assertIn("ditunda", notes[0][0].lower())
        self.assertIn("WebHID", notes[0][1])

    def test_manual_refresh_during_poll_runs_again_immediately(self):
        clock = FakeClock(10000.0)
        calls = []
        holder = {}

        def reader(**kwargs):
            calls.append(1)
            if len(calls) == 1:
                # Pengguna menekan Refresh sekarang saat poll pertama berjalan.
                holder["m"].request_refresh()
            return info(70)

        m = self.make_monitor(clock=clock, reader=reader)
        holder["m"] = m
        m._poll_once()
        self.assertEqual(len(calls), 1)
        self.assertTrue(m._manual_pending)
        self.assertEqual(m.state.next_poll_at, 10000.0, "poll ulang harus dijadwalkan segera")

        m._poll_once()
        self.assertEqual(len(calls), 2)
        self.assertFalse(m._manual_pending)
        self.assertEqual(m.state.next_poll_at, 10000.0 + 1800.0)

    def test_manual_refresh_while_no_answer_notifies_error(self):
        notes = []
        m = self.make_monitor(
            clock=FakeClock(9100.0),
            reader=lambda timeout, debug: (_ for _ in ()).throw(RawmNoAnswer("tidak menjawab")),
            notifier=lambda title, message: notes.append((title, message)),
        )
        m.request_refresh()
        m._poll_once()
        self.assertEqual(len(notes), 1)
        self.assertIn("tidak ada jawaban", notes[0][0].lower())
        self.assertIn("tidak menjawab", notes[0][1])

    def test_tooltip_is_truncated_to_windows_limit(self):
        long_name = "X" * 200
        m = self.make_monitor(
            clock=FakeClock(9200.0),
            reader=lambda timeout, debug: info(55, name=long_name),
        )
        m._poll_once()
        self.assertLessEqual(len(m.tooltip()), 127)

        m_err = self.make_monitor(
            clock=FakeClock(9300.0),
            reader=lambda timeout, debug: (_ for _ in ()).throw(RawmNoAnswer("E" * 300)),
        )
        m_err._poll_once()
        self.assertLessEqual(len(m_err.tooltip()), 127)

    def test_initial_texts(self):
        m = self.make_monitor(clock=FakeClock(1.0))
        self.assertEqual(m.status_line(), "Baterai: belum ada data")
        self.assertEqual(m.detail_line(), "Mencari data baterai...")
        self.assertIn("Poll berikutnya", m.next_line())

    def test_worker_thread_polls_and_stops(self):
        polled = threading.Event()

        def reader(**kwargs):
            polled.set()
            return info(88)

        m = tray_app.TrayMonitor(
            interval_sec=1800.0,
            busy_retry_sec=60.0,
            error_retry_sec=300.0,
            timeout=3.0,
            debug=False,
            reader=reader,
        )
        icon = FakeIcon()
        thread = threading.Thread(target=m.run_worker, args=(icon,), daemon=True)
        thread.start()
        self.assertTrue(polled.wait(2.0), "worker harus segera poll di awal")
        deadline = time.monotonic() + 2.0
        while (
            m.state.info is None or icon.title != m.tooltip()
        ) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(m.state.info.battery, 88)
        self.assertEqual(icon.title, m.tooltip())
        m.stop()
        thread.join(2.0)
        self.assertFalse(thread.is_alive(), "worker harus berhenti setelah stop()")


class MenuTests(unittest.TestCase):
    def _items(self, menu):
        result = []
        for item in menu.items:
            text = item.text(item) if callable(item.text) else item.text
            result.append((text, item))
        return result

    def test_menu_entries(self):
        m = tray_app.TrayMonitor(
            clock=FakeClock(100.0), reader=lambda timeout, debug: info(50)
        )
        icon = FakeIcon()
        menu = tray_app.build_menu(m)
        items = self._items(menu)
        texts = [t for t, _ in items]
        self.assertIn("Baterai: belum ada data", texts)
        self.assertIn("Refresh sekarang", texts)
        self.assertIn("Mulai dengan Windows", texts)
        self.assertIn("Keluar", texts)
        self.assertTrue(any(t.startswith("v") and "tidak resmi" in t for t in texts))

        by_text = {t: item for t, item in items}
        refresh = by_text["Refresh sekarang"]
        self.assertTrue(refresh.default)
        self.assertTrue(refresh.enabled)
        refresh(icon)  # MenuItem.__call__(icon) menjalankan aksinya
        self.assertTrue(m._manual_pending)
        self.assertLessEqual(m.state.next_poll_at, 100.0)

        quit_item = by_text["Keluar"]
        quit_item(icon)
        self.assertTrue(icon.stopped)
        self.assertTrue(m._stop_event.is_set())

    def test_disabled_status_items_are_disabled(self):
        m = tray_app.TrayMonitor(clock=FakeClock(100.0), reader=lambda timeout, debug: info(50))
        menu = tray_app.build_menu(m)
        for text, item in self._items(menu):
            if text.startswith("Baterai:") or text.startswith("Poll berikutnya") or text.startswith("v"):
                self.assertFalse(item.enabled, text)


class MenuHookTests(unittest.TestCase):
    def test_hook_refreshes_menu_before_right_click_only(self):
        class HookIcon(FakeIcon):
            """Tiruan pystray._win32.Icon: bound _on_notify disimpan di dict."""

            def __init__(self):
                super().__init__()
                self.calls = []
                self._message_handlers = {0x0401: self._on_notify}

            def _on_notify(self, wparam, lparam):
                self.calls.append(("notify", wparam, lparam))

            def update_menu(self):
                self.calls.append(("update_menu",))

        m = tray_app.TrayMonitor(clock=FakeClock(1.0), reader=lambda timeout, debug: info(55))
        icon = HookIcon()
        m._icon = icon
        self.assertTrue(tray_app.install_menu_refresh_hook(icon, m))
        # Message loop memanggil handler dari _message_handlers (klik kanan).
        icon._message_handlers[0x0401](1, 0x0205)
        self.assertEqual(icon.calls[0], ("update_menu",))
        self.assertEqual(icon.calls[1], ("notify", 1, 0x0205))

        icon.calls.clear()
        icon._message_handlers[0x0401](1, 0x0202)  # klik kiri: tanpa refresh menu
        self.assertEqual(icon.calls, [("notify", 1, 0x0202)])

    def test_hook_returns_false_when_icon_has_no_notify(self):
        m = tray_app.TrayMonitor(clock=FakeClock(1.0), reader=lambda timeout, debug: info(55))
        self.assertFalse(tray_app.install_menu_refresh_hook(FakeIcon(), m))


if __name__ == "__main__":
    unittest.main(verbosity=2)
