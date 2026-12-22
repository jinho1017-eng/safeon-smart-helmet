from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from monitor import Monitor, Store
from server import SerialBridge, choose_port, ports


class BluetoothPortTests(unittest.TestCase):
    def setUp(self):
        registry_patch = patch("server.registered_windows_ports", return_value=[])
        self.registry = registry_patch.start()
        self.addCleanup(registry_patch.stop)

    @patch("server.list_ports.comports")
    def test_windows_bluetooth_ports_are_selectable_and_distinguished_from_usb(self, mock_ports):
        mock_ports.return_value = [
            SimpleNamespace(device="COM8", description="CP210x USB to UART", hwid="USB VID:PID=10C4:EA60", vid=0x10C4, pid=0xEA60),
            SimpleNamespace(device="COM12", description="표준 Bluetooth에서 직렬 링크", hwid="BTHENUM\\SPP", vid=None, pid=None),
            SimpleNamespace(device="COM13", description="장치", hwid="BTHENUM\\SPP", vid=None, pid=None),
        ]
        available = ports()
        self.assertEqual([item["transport"] for item in available], ["usb", "bluetooth", "bluetooth"])
        self.assertFalse(available[1]["usb"])
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "test.sqlite3")
            try:
                bridge = SerialBridge(Monitor(store))
                bridge.select("COM12")
                self.assertEqual(bridge.current(), "COM12")
                self.assertEqual(store.get("serial_port"), "COM12")
                bridge.select(None)
                self.assertIsNone(bridge.current())
                self.assertFalse(bridge.auto_discover)
            finally:
                store.close()

    def test_restore_selected_bluetooth_port_over_usb_candidate(self):
        available = [{"port": "COM8", "usb": True}, {"port": "COM12", "usb": False}]
        self.assertEqual(choose_port(available, "COM12"), "COM12")

    def test_unknown_bluetooth_ports_are_never_auto_selected(self):
        available = [{"port": "COM5", "usb": False}, {"port": "COM6", "usb": False}]
        self.assertIsNone(choose_port(available, None))
        self.assertIsNone(choose_port(available, "COM12"))

    def test_usb_auto_connect_remains_unambiguous(self):
        self.assertEqual(choose_port([{"port": "COM8", "usb": True}], None), "COM8")
        self.assertIsNone(choose_port([{"port": "COM8", "usb": True}, {"port": "COM9", "usb": True}], None))

    @patch("server.list_ports.comports", return_value=[])
    def test_registered_helmet_is_visible_and_selectable_when_setupapi_is_empty(self, _):
        self.registry.return_value = [{"port":"COM9", "description":"HELMET-001 · 발신",
                                      "transport":"bluetooth", "usb":False,
                                      "vid":None, "pid":None, "bluetooth_name":"HELMET-001",
                                      "direction":"outgoing"}]
        self.assertEqual(ports()[0]["bluetooth_name"], "HELMET-001")
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "test.sqlite3")
            try:
                bridge = SerialBridge(Monitor(store))
                bridge.select("COM9")
                self.assertEqual(bridge.current(), "COM9")
            finally:
                store.close()

    @patch("server.list_ports.comports")
    def test_registry_fallback_does_not_duplicate_ports_or_discard_usb_identity(self, mock_ports):
        mock_ports.return_value = [SimpleNamespace(device="COM8", description="CP210x USB",
                                                    hwid="USB VID:PID=10C4:EA60", vid=0x10C4, pid=0xEA60)]
        self.registry.return_value = [
            {"port":"COM8", "description":"Windows 시리얼 포트", "transport":"serial", "usb":False},
            {"port":"COM10", "description":"수신", "transport":"bluetooth", "usb":False},
            {"port":"COM9", "description":"HELMET-001 · 발신", "transport":"bluetooth", "usb":False},
        ]
        available = ports()
        self.assertEqual([item["port"] for item in available], ["COM8", "COM9", "COM10"])
        self.assertTrue(available[0]["usb"])
        self.assertEqual(available[0]["vid"], 0x10C4)


if __name__ == "__main__":
    unittest.main()
