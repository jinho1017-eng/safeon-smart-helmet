"""The two sketches must stay identical apart from the unit identity line."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIRST = ROOT / "firmware" / "Helmet_Node" / "Helmet_Node.ino"
SECOND = ROOT / "firmware" / "Helmet_Node_002" / "Helmet_Node_002.ino"


class FirmwareIdentityTests(unittest.TestCase):
    def test_second_sketch_differs_only_in_helmet_unit(self):
        first = FIRST.read_text(encoding="utf-8").splitlines()
        second = SECOND.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(first), len(second))
        differences = [(a, b) for a, b in zip(first, second) if a != b]
        self.assertEqual(differences, [("#define HELMET_UNIT 1", "#define HELMET_UNIT 2")])

    def test_identity_is_derived_from_the_unit_number_and_sent_in_every_frame(self):
        text = FIRST.read_text(encoding="utf-8")
        self.assertIn('constexpr char HELMET_ID[] = "H-00" HELMET_STR(HELMET_UNIT);', text)
        self.assertIn('constexpr char BLUETOOTH_NAME[] = "HELMET-00" HELMET_STR(HELMET_UNIT);', text)
        self.assertIn('\\"helmet_id\\":\\"%s\\"', text)
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))
        self.assertNotIn("H-001", code)
        self.assertNotIn("HELMET-001", code)
        self.assertRegex(text, r"#ifndef HELMET_UNIT\s*\n#define HELMET_UNIT 1\s*\n#endif")

    def test_sampling_fifo_spp_and_pair_reset_logic_are_present_and_unchanged_in_shape(self):
        text = FIRST.read_text(encoding="utf-8")
        for marker in ("void bluetoothSender(void *)", "xQueueOverwrite(bluetoothQueue, &frame)",
                       "void drainAcceleration(uint32_t now)", "writeRegister(ADXL345_REG_FIFO_CTL, 0x90)",
                       "void handlePairReset()", "SerialBT.deleteAllBondedDevices()",
                       "constexpr uint32_t TELEMETRY_MS = 100;", "SerialBT.begin(BLUETOOTH_NAME, false, true)"):
            self.assertIn(marker, text, marker)
        self.assertEqual(len(re.findall(r"^\s*void loop\(\)", text, re.M)), 1)


if __name__ == "__main__":
    unittest.main()
