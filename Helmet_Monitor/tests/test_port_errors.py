import unittest
import serial

from server import TelemetryTimeout, port_error_message


class PortErrorTests(unittest.TestCase):
    def test_missing_windows_device_is_not_reported_as_an_occupied_port(self):
        error = serial.SerialException("could not open port 'COM9': OSError(22, 'device missing', None, 433)")
        message = port_error_message(error, "COM9")
        self.assertIn("433", message)
        self.assertIn("다시 등록", message)
        self.assertNotIn("시리얼 모니터", message)

    def test_access_denied_identifies_the_port_conflict(self):
        message = port_error_message(serial.SerialException("PermissionError(13, 'denied', None, 5)"), "COM8")
        self.assertIn("시리얼 모니터", message)
        self.assertIn("COM8", message)

    def test_missing_port_name_can_be_refreshed_without_reflashing(self):
        message = port_error_message(serial.SerialException("[WinError 2] file not found"), "COM9")
        self.assertIn("목록을 새로고침", message)

    def test_telemetry_timeout_is_distinct_from_open_failure(self):
        message = port_error_message(TelemetryTimeout("no data"), "COM9")
        self.assertIn("센서 데이터", message)
        self.assertNotIn("433", message)


if __name__ == "__main__":
    unittest.main()
