from types import SimpleNamespace
import unittest
from unittest.mock import patch

from windows_serial import _bluetooth_details, registered_windows_ports


class WindowsSerialTests(unittest.TestCase):
    def test_helmet_name_and_outgoing_direction_follow_the_registered_device(self):
        root = r"SYSTEM\CurrentControlSet\Enum\BTHENUM"
        outgoing = "{00001101-0000-1000-8000-00805f9b34fb}_LOCALMFG&0002"
        incoming = "{00001101-0000-1000-8000-00805f9b34fb}_LOCALMFG&0000"
        device = "DEV_C88541C4BC1A"
        remote = "7&123&0&C88541C4BC1A_C00000000"
        local = "7&123&0&000000000000_00000003"
        children = {root:[device,outgoing,incoming], root+"\\"+device:["device_instance"],
                    root+"\\"+outgoing:[remote], root+"\\"+incoming:[local]}
        values = {root+"\\"+device+r"\device_instance":{"FriendlyName":"HELMET-001"},
                  root+"\\"+outgoing+"\\"+remote+r"\Device Parameters":{"PortName":"COM9"},
                  root+"\\"+incoming+"\\"+local+r"\Device Parameters":{"PortName":"COM10"}}
        with patch("windows_serial._subkeys", side_effect=lambda _, path: children.get(path, [])), \
             patch("windows_serial._values", side_effect=lambda _, path: values.get(path, {})):
            result = _bluetooth_details(None)
        self.assertEqual(result["COM9"], {"direction":"outgoing", "bluetooth_name":"HELMET-001"})
        self.assertEqual(result["COM10"]["direction"], "incoming")
        self.assertIsNone(result["COM10"]["bluetooth_name"])

    def test_stale_aliases_and_non_com_registry_values_are_excluded(self):
        with patch("windows_serial.sys.platform", "win32"), \
             patch.dict("sys.modules", {"winreg":SimpleNamespace()}), \
             patch("windows_serial._values", return_value={"active":"COM9", "stale":"COM88", "duplicate":"com9", "other":"LPT1"}), \
             patch("windows_serial._bluetooth_details", return_value={"COM9":{"direction":"outgoing", "bluetooth_name":"HELMET-001"}}), \
             patch("windows_serial._device_target", side_effect=lambda port: r"\Device\BthModem1" if port == "COM9" else None):
            result = registered_windows_ports()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["port"], "COM9")
        self.assertEqual(result[0]["description"], "HELMET-001 · 발신")
        self.assertFalse(result[0]["usb"])


if __name__ == "__main__":
    unittest.main()
