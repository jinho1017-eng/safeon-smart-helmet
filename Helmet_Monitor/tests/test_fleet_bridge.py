"""Port ownership and frame identity across two SerialBridges. No real COM port is opened."""
from pathlib import Path
from queue import Queue
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from monitor import Monitor, Store
from server import PortConflict, PortRegistry, SerialBridge, choose_port

USB = {"port": "COM8", "usb": True, "transport": "usb"}
BT_001 = {"port": "COM9", "usb": False, "transport": "bluetooth", "direction": "outgoing", "bluetooth_name": "HELMET-001"}
BT_002 = {"port": "COM12", "usb": False, "transport": "bluetooth", "direction": "outgoing", "bluetooth_name": "HELMET-002"}
BT_IN = {"port": "COM13", "usb": False, "transport": "bluetooth", "direction": "incoming", "bluetooth_name": None}
BT_OTHER = {"port": "COM14", "usb": False, "transport": "bluetooth", "direction": "outgoing", "bluetooth_name": "JBL Speaker"}


class ChoosePortTests(unittest.TestCase):
    def test_second_unit_never_guesses_the_single_usb_port(self):
        self.assertEqual(choose_port([USB], None), "COM8")
        self.assertIsNone(choose_port([USB], None, "HELMET-002", usb_guess=False))
        self.assertIsNone(choose_port([USB, BT_OTHER, BT_IN], None, "HELMET-002", usb_guess=False))

    def test_only_the_matching_outgoing_bluetooth_name_is_matched(self):
        available = [USB, BT_001, BT_002, BT_IN, BT_OTHER]
        self.assertEqual(choose_port(available, None, "HELMET-002", usb_guess=False), "COM12")
        self.assertEqual(choose_port(available, None, "HELMET-001"), "COM9")
        self.assertIsNone(choose_port([BT_IN, BT_OTHER], None, "HELMET-001", usb_guess=False))
        self.assertIsNone(choose_port([{**BT_002, "direction": "incoming"}], None, "HELMET-002", usb_guess=False))

    def test_saved_port_wins_but_ports_owned_by_the_other_unit_are_excluded(self):
        available = [USB, BT_001, BT_002]
        self.assertEqual(choose_port(available, "COM12", "HELMET-001"), "COM12")
        self.assertEqual(choose_port(available, "COM12", "HELMET-001", exclude=["com12"]), "COM9")
        self.assertIsNone(choose_port([USB], "COM8", "HELMET-002", usb_guess=False, exclude=["COM8"]))
        self.assertIsNone(choose_port([USB], None, exclude=["COM8"]))


class PortRegistryTests(unittest.TestCase):
    def test_claims_are_exclusive_case_insensitive_and_released_on_switch(self):
        registry = PortRegistry()
        registry.claim("COM9", "H-001")
        with self.assertRaises(PortConflict):
            registry.claim("com9", "H-002")
        self.assertEqual(registry.owner("COM9"), "H-001")
        registry.claim("COM9", "H-001")  # re-selecting your own port is fine
        registry.claim("COM10", "H-001")  # switching drops the previous claim
        self.assertIsNone(registry.owner("COM9"))
        registry.claim("COM9", "H-002")
        self.assertEqual(registry.claimed_by_others("H-001"), ["COM9"])
        registry.claim(None, "H-002")  # disconnect releases
        self.assertIsNone(registry.owner("COM9"))
        registry.release("H-001")
        self.assertEqual(registry.owners, {})


class FakeSerial:
    """Serial double that replays queued lines, then idles like a silent port."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.opened = threading.Event()
        self.drained = threading.Event()
        self.closed = threading.Event()
        self.owner = None

    def open(self):
        self.owner = threading.get_ident()
        self.opened.set()

    def read_until(self, *_):
        if self.lines:
            return self.lines.pop(0)
        self.drained.set()
        time.sleep(0.01)
        return b""

    def cancel_read(self):
        pass

    def close(self):
        assert threading.get_ident() == self.owner, "Port closed outside its reader thread"
        self.closed.set()


def frame(helmet_id, seq):
    return (f'{{"type":"telemetry","v":1,"helmet_id":"{helmet_id}","boot_id":"b","seq":{seq},"uptime_ms":{seq * 100},'
            '"distance_mm":80,"distance_valid":true,"distance_status":0,"accel_valid":true,'
            '"ax_g":0,"ay_g":0,"az_g":1,"peak_g":1,"motion_g":0,"accel_gap":false,"saturated":false}\n').encode()


class DualBridgeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.folder.name) / "test.sqlite3")
        self.registry = PortRegistry()
        self.first = Monitor(self.store)
        self.second = Monitor(self.store.scoped("H-002"))
        self.bridges = {"H-001": SerialBridge(self.first, self.registry), "H-002": SerialBridge(self.second, self.registry)}
        self.available = [USB, BT_001, BT_002, BT_IN, BT_OTHER]
        self.port_patch = patch("server.ports", side_effect=lambda: [dict(item) for item in self.available])
        self.port_patch.start()
        self.serial_lines = []
        self.instances = Queue()
        self.serial_patch = patch("server.serial.Serial", side_effect=self.new_serial)
        self.serial_patch.start()

    def new_serial(self, **_):
        handle = FakeSerial(self.serial_lines)
        self.instances.put(handle)
        return handle

    def tearDown(self):
        for bridge in self.bridges.values():
            if bridge.thread.is_alive():
                bridge.stop()
        self.serial_patch.stop()
        self.port_patch.stop()
        self.store.close()
        self.folder.cleanup()

    def test_bridge_identity_defaults_follow_the_monitor(self):
        self.assertEqual(self.bridges["H-001"].device_id, "H-001")
        self.assertEqual(self.bridges["H-002"].device_id, "H-002")
        self.assertEqual(self.bridges["H-002"].bluetooth_name, "HELMET-002")
        self.assertTrue(self.bridges["H-001"].usb_guess)
        self.assertFalse(self.bridges["H-002"].usb_guess)
        self.assertIs(self.bridges["H-001"].registry, self.bridges["H-002"].registry)
        legacy = SerialBridge(Monitor(self.store))
        self.assertEqual(legacy.device_id, "H-001")
        self.assertIsInstance(legacy.registry, PortRegistry)

    def test_manual_duplicate_port_is_rejected_atomically(self):
        self.bridges["H-001"].select("COM9")
        with self.assertRaises(PortConflict):
            self.bridges["H-002"].select("COM9")
        self.assertIsNone(self.bridges["H-002"].current())
        self.assertEqual(self.second.connection["state"], "idle")
        self.assertIsNone(self.second.store.get("serial_port"))
        self.assertEqual(self.registry.owner("COM9"), "H-001")
        # Switching H-001 away releases the port immediately for H-002.
        self.bridges["H-001"].select("COM8")
        self.bridges["H-002"].select("COM9")
        self.assertEqual(self.registry.owner("COM9"), "H-002")
        self.assertEqual(self.registry.owner("COM8"), "H-001")
        self.assertEqual(self.store.get("serial_port"), "COM8")
        self.assertEqual(self.second.store.get("serial_port"), "COM9")
        self.bridges["H-001"].select(None)
        self.assertIsNone(self.registry.owner("COM8"))

    def test_startup_restores_each_units_saved_port(self):
        self.store.put("serial_port", "COM9")
        self.store.scoped("H-002").put("serial_port", "COM12")
        for bridge in self.bridges.values():
            bridge.start(auto=True)
        self.assertEqual(self.bridges["H-001"].current(), "COM9")
        self.assertEqual(self.bridges["H-002"].current(), "COM12")
        self.assertEqual(self.registry.owner("COM9"), "H-001")
        self.assertEqual(self.registry.owner("COM12"), "H-002")

    def test_startup_with_the_same_saved_port_gives_it_to_one_unit_only(self):
        self.store.put("serial_port", "COM9")
        self.store.scoped("H-002").put("serial_port", "COM9")
        self.available = [USB, BT_001, BT_IN]
        self.bridges["H-001"].start(auto=True)
        self.bridges["H-002"].start(auto=True)
        self.assertEqual(self.bridges["H-001"].current(), "COM9")
        self.assertIsNone(self.bridges["H-002"].current())
        self.assertEqual(self.registry.owner("COM9"), "H-001")

    def test_second_unit_never_takes_the_single_usb_port_but_matches_its_own_name(self):
        self.available = [USB]
        self.bridges["H-001"].start(auto=True)
        self.bridges["H-002"].start(auto=True)
        self.assertEqual(self.bridges["H-001"].current(), "COM8")
        self.assertIsNone(self.bridges["H-002"].current())
        self.available = [USB, BT_OTHER, BT_IN, BT_002]
        deadline = time.monotonic() + 5
        while self.bridges["H-002"].current() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.bridges["H-002"].current(), "COM12")
        self.assertEqual(self.registry.owner("COM12"), "H-002")
        self.assertEqual(self.bridges["H-001"].current(), "COM8")

    def test_discovery_skips_a_port_already_claimed_by_the_other_unit(self):
        self.available = [USB]
        self.bridges["H-002"].select("COM8")  # user manually gives the USB port to H-002
        self.bridges["H-001"].start(auto=True)
        self.assertIsNone(self.bridges["H-001"].current())
        self.assertEqual(self.registry.owner("COM8"), "H-002")

    def test_frames_from_the_other_helmet_never_update_this_monitor(self):
        bridge = self.bridges["H-002"]
        bridge.data_timeout = 60
        self.serial_lines = [frame("H-001", i) for i in range(5)] + [b"boot noise\n"]
        bridge.start(auto=False)
        bridge.select("COM12")
        handle = self.instances.get(timeout=2)
        self.assertTrue(handle.drained.wait(2))
        self.assertFalse(self.second.snapshot()["device"]["online"])
        self.assertIsNone(self.second.snapshot()["device"]["distance_mm"])
        self.assertFalse(self.first.snapshot()["device"]["online"])
        self.assertEqual(self.second.connection["state"], "connected")
        self.assertIn("H-001", self.second.connection["message"])
        self.assertNotIn("online", {event["kind"] for event in self.second.store.events()})
        # The unit's own frames are accepted on the same session and the warning is cleared.
        handle.lines.extend(frame("H-002", i) for i in range(5))
        deadline = time.monotonic() + 2
        while not self.second.snapshot()["device"]["online"] and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.second.snapshot()["device"]["online"])
        self.assertNotIn("H-001", self.second.connection["message"])
        self.assertFalse(self.first.snapshot()["device"]["online"])

    def test_silent_wrong_device_port_times_out_instead_of_looking_connected(self):
        bridge = self.bridges["H-002"]
        bridge.data_timeout = 0.05
        self.serial_lines = [frame("H-001", i) for i in range(3)]
        bridge.start(auto=False)
        with self.assertLogs("helmet-monitor-local", level="WARNING"):
            bridge.select("COM12")
            handle = self.instances.get(timeout=2)
            self.assertTrue(handle.closed.wait(2))
        self.assertEqual(self.second.connection["state"], "retrying")
        self.assertFalse(self.second.snapshot()["device"]["online"])

    def test_stop_releases_the_claimed_port(self):
        self.bridges["H-001"].start(auto=False)
        self.bridges["H-001"].select("COM9")
        self.bridges["H-001"].stop()
        self.assertIsNone(self.registry.owner("COM9"))
        self.bridges["H-002"].select("COM9")
        self.assertEqual(self.registry.owner("COM9"), "H-002")


if __name__ == "__main__":
    unittest.main()
