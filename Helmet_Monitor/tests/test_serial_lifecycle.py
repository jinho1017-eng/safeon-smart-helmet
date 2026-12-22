from pathlib import Path
from queue import Queue
import tempfile
import threading
import unittest
from unittest.mock import patch

from monitor import Monitor, Store
from server import SerialBridge


class FakeSerial:
    def __init__(self):
        self.opened = threading.Event()
        self.reading = threading.Event()
        self.closed = threading.Event()
        self.cancelled = threading.Event()
        self.owner = None
        self.close_count = 0

    def open(self):
        self.owner = threading.get_ident()
        self.opened.set()

    def read_until(self, *_):
        self.reading.set()
        self.cancelled.wait(0.01)
        self.cancelled.clear()
        return b""

    def cancel_read(self):
        self.cancelled.set()

    def close(self):
        # Reproduce the Windows failure: control threads may cancel reads but
        # must not concurrently dispose the reader's overlapped handles.
        if threading.get_ident() != self.owner:
            raise AssertionError("Port closed outside its reader thread")
        self.close_count += 1
        if self.close_count != 1:
            raise AssertionError("Port closed twice")
        self.closed.set()


class SerialLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.folder.name) / "test.sqlite3")
        self.monitor = Monitor(self.store)
        self.bridge = SerialBridge(self.monitor)
        self.instances = Queue()
        self.port_patch = patch("server.ports", return_value=[{"port": "COM9", "usb": False}])
        self.serial_patch = patch("server.serial.Serial", side_effect=self.new_serial)
        self.port_patch.start()
        self.serial_patch.start()
        self.bridge.start(auto=False)

    def new_serial(self, **_):
        handle = FakeSerial()
        self.instances.put(handle)
        return handle

    def connect(self):
        self.bridge.select("COM9")
        handle = self.instances.get(timeout=1)
        self.assertTrue(handle.reading.wait(1))
        return handle

    def tearDown(self):
        self.bridge.stop()
        self.serial_patch.stop()
        self.port_patch.stop()
        self.store.close()
        self.folder.cleanup()

    def test_manual_disconnect_cancels_read_and_closes_once_in_worker(self):
        handle = self.connect()
        self.bridge.select(None)
        self.assertTrue(handle.closed.wait(1))
        self.assertEqual(handle.close_count, 1)
        self.assertIsNone(self.bridge.current())

    def test_shutdown_during_read_releases_port_without_close_race(self):
        handle = self.connect()
        self.bridge.stop()
        self.assertTrue(handle.closed.is_set())
        self.assertEqual(handle.close_count, 1)
        self.assertFalse(self.bridge.thread.is_alive())

    def test_selecting_same_port_again_opens_a_fresh_session(self):
        first = self.connect()
        self.bridge.select("COM9")
        second = self.instances.get(timeout=1)
        self.assertTrue(second.opened.wait(1))
        self.assertTrue(first.closed.is_set())
        self.assertEqual(first.close_count, 1)
        self.assertIsNot(first, second)

    def test_open_port_without_sensor_data_is_released_for_reconnection(self):
        self.bridge.data_timeout = 0.03
        with self.assertLogs("helmet-monitor-local", level="WARNING"):
            handle = self.connect()
            self.assertTrue(handle.closed.wait(1))
        self.assertEqual(handle.close_count, 1)
        self.assertFalse(self.monitor.snapshot()["device"]["online"])


if __name__ == "__main__":
    unittest.main()
