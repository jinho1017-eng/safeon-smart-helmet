from dataclasses import asdict, replace
import json
import math
from pathlib import Path
import tempfile
import unittest

from monitor import Monitor, Sample, Settings, Store, parse_line


class FakeClock:
    def __init__(self): self.value = 100.0
    def __call__(self): return self.value
    def advance(self, seconds): self.value = round(self.value + seconds, 6)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "test.sqlite3"
        self.store = Store(self.path)
        self.clock = FakeClock()
        self.monitor = Monitor(self.store, self.clock)
        self.monitor.settings = replace(Settings(), still_seconds=3, settle_seconds=0.5)
        self.impact = self.monitor.settings.impact_g + 1.0
        self.monitor.wear = "worn"

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def feed(self, distance=80, peak=1, motion=0, axes=(0, 0, 1), gap=False, seconds=0.1):
        self.clock.advance(seconds)
        self.monitor.ingest(Sample("json", distance, *axes, peak_g=peak, motion_g=motion, gap=gap))

    def quiet(self, count=40, **kwargs):
        for _ in range(count): self.feed(**kwargs)

    def test_wear_confirmation_hysteresis_and_invalid_distance(self):
        self.monitor.wear = "unknown"
        self.feed()
        self.assertEqual(self.monitor.wear, "unknown")
        self.quiet(12)
        self.assertEqual(self.monitor.wear, "worn")
        self.quiet(12, distance=120)
        self.assertEqual(self.monitor.wear, "worn")
        self.quiet(12, distance=200)
        self.assertEqual(self.monitor.wear, "unworn")
        self.feed(distance=None)
        self.assertEqual(self.monitor.wear, "unknown")
        self.feed(distance=20)
        self.assertEqual(self.monitor.wear, "unknown")

    def test_no_motion_without_impact_does_not_alarm(self):
        self.quiet(200)
        self.assertIsNone(self.monitor.incident)

    def test_window_peak_triggers_even_when_latest_acceleration_is_normal(self):
        self.feed(peak=self.impact)
        self.assertIsNotNone(self.monitor.incident)
        self.assertAlmostEqual(self.monitor.incident["peak_g"], self.impact)
        self.assertFalse(self.monitor.incident["critical"])

    def test_impact_then_continuous_quiet_latches_alarm_and_ack_does_not_clear(self):
        self.feed(peak=self.impact, motion=self.impact)
        self.quiet()
        self.assertTrue(self.monitor.incident["critical"])
        self.monitor.acknowledge_incident()
        self.assertTrue(self.monitor.incident["acknowledged"])
        self.assertTrue(self.monitor.incident["critical"])
        self.feed(motion=0.5)
        self.assertTrue(self.monitor.incident["critical"])
        self.monitor.clear_incident()
        self.assertIsNone(self.monitor.incident)

    def test_disconnect_is_not_counted_as_stillness(self):
        self.feed(peak=self.impact)
        self.quiet(12)
        self.clock.advance(60)
        self.monitor.tick()
        self.assertFalse(self.monitor.incident["critical"])
        self.assertFalse(self.monitor.snapshot()["device"]["online"])
        self.feed()
        self.assertFalse(self.monitor.incident["critical"])

    def test_missing_acceleration_interrupts_the_quiet_timer(self):
        self.feed(peak=self.impact)
        self.quiet(22)
        for _ in range(40): self.feed(axes=(None, None, None), peak=None, motion=None)
        self.assertFalse(self.monitor.incident["critical"])
        self.quiet(20)
        self.assertFalse(self.monitor.incident["critical"])

    def test_fifo_gap_still_reports_observed_impact_but_cannot_claim_stillness(self):
        self.feed(peak=self.impact, gap=True)
        self.assertIsNotNone(self.monitor.incident)
        for _ in range(60): self.feed(gap=True)
        self.assertFalse(self.monitor.incident["critical"])
        self.assertEqual(self.monitor.movement, "unknown")

    def test_packet_gaps_below_offline_timeout_still_reset_stillness(self):
        self.feed(peak=self.impact)
        for _ in range(20): self.feed(seconds=1)
        self.assertFalse(self.monitor.incident["critical"])

    def test_zero_g_is_not_stationary(self):
        self.feed(peak=self.impact)
        self.quiet(70, axes=(0,0,0), peak=0)
        self.assertFalse(self.monitor.incident["critical"])

    def test_bluetooth_sequence_gaps_cannot_extend_quiet_timer_or_fake_reboots(self):
        self.clock.advance(0.1)
        self.monitor.ingest(Sample("json",80,0,0,1,peak_g=self.impact,motion_g=self.impact,boot_id="bt",seq=0))
        for seq in range(1, 30):
            self.clock.advance(0.1)
            self.monitor.ingest(Sample("json",80,0,0,1,peak_g=1,motion_g=0,boot_id="bt",seq=seq))
        self.assertGreater(self.monitor.snapshot()["device"]["quiet_seconds"], 2)
        for seq in range(40, 80, 2):
            self.clock.advance(0.1)
            self.monitor.ingest(Sample("json",80,0,0,1,peak_g=1,motion_g=0,boot_id="bt",seq=seq))
        self.assertFalse(self.monitor.incident["critical"])
        self.assertLess(self.monitor.snapshot()["device"]["quiet_seconds"], 0.2)
        events = self.store.events()
        self.assertFalse(any(event["kind"] == "reboot" for event in events))
        self.assertFalse(any(event["kind"] == "offline" for event in events))
        # A new uninterrupted interval can still produce the warning.
        for seq in range(79, 115):
            self.clock.advance(0.1)
            self.monitor.ingest(Sample("json",80,0,0,1,peak_g=1,motion_g=0,boot_id="bt",seq=seq))
        self.assertTrue(self.monitor.incident["critical"])

    def test_slow_orientation_change_is_not_counted_as_quiet(self):
        self.feed(peak=self.impact)
        for i in range(100):
            angle=i*0.015
            self.feed(axes=(math.sin(angle),0,math.cos(angle)),motion=0.015)
        self.assertFalse(self.monitor.incident["critical"])

    def test_clear_rejected_without_fresh_acceleration(self):
        self.feed(peak=self.impact)
        self.clock.advance(10)
        with self.assertRaises(ValueError): self.monitor.clear_incident()

    def test_switching_ports_immediately_invalidates_old_device_data(self):
        self.quiet(15)
        self.assertTrue(self.monitor.snapshot()['device']['online'])
        self.monitor.set_link('opening','COM_OTHER','연결 중')
        current=self.monitor.snapshot()['device']
        self.assertFalse(current['online'])
        self.assertIsNone(current['distance_mm'])

    def test_cannot_clear_while_impact_is_still_being_detected(self):
        self.feed(peak=self.impact,motion=1)
        with self.assertRaises(ValueError): self.monitor.clear_incident()

    def test_active_alarm_survives_server_restart(self):
        self.feed(peak=self.impact)
        self.quiet()
        restored=Monitor(self.store,self.clock)
        self.assertTrue(restored.incident["critical"])
        self.assertEqual(restored.snapshot()["device"]["wear"],"unknown")

    def test_firmware_restart_cannot_extend_previous_quiet_timer(self):
        self.monitor.ingest(Sample("json",80,0,0,1,peak_g=self.impact,motion_g=self.impact,boot_id="old",seq=1))
        self.quiet(22)
        self.monitor.latest=Sample("json",80,0,0,1,boot_id="old",seq=20)
        self.monitor.ingest(Sample("json",80,0,0,1,peak_g=1,motion_g=0,boot_id="new",seq=0))
        self.assertFalse(self.monitor.incident["critical"])
        self.assertLess(self.monitor.snapshot()["device"]["quiet_seconds"],0.2)

    def test_impact_deduplicates_consecutive_high_frames(self):
        for _ in range(10): self.feed(peak=self.impact)
        impacts=[event for event in self.store.events() if event["kind"]=="impact"]
        self.assertEqual(len(impacts),1)

    def test_settings_validation(self):
        values=asdict(Settings());values["wear_off_min_mm"]=50
        with self.assertRaises(ValueError): Settings.validate(values)
        values=asdict(Settings());values["impact_g"]=float("nan")
        with self.assertRaises(ValueError): Settings.validate(values)


class ParserTests(unittest.TestCase):
    def test_existing_monitor_text(self):
        sample=parse_line('t=2000 ms | Distance=120 mm (12.0 cm) | Ax=0.012 g  Ay=-0.020 g  Az=1.004 g  Total=1.004 g')
        self.assertEqual(sample.protocol,'legacy')
        self.assertEqual(sample.distance_mm,120)
        self.assertAlmostEqual(sample.ay_g,-0.020)

    def test_error_text_is_not_a_zero_measurement(self):
        sample=parse_line('t=2000 ms | Distance=N/A [status=4 error=0] | Accel=N/A [NOT_READY]')
        self.assertIsNone(sample.distance_mm)
        self.assertFalse(sample.accel_valid)

    def test_bad_frames_are_ignored(self):
        for line in ['boot log','{','[]','{"type":"telemetry","v":1,"helmet_id":"another"}']:
            self.assertIsNone(parse_line(line))

    def test_json_validity_and_gap_are_separate(self):
        data={"type":"telemetry","v":1,"helmet_id":"H-001","distance_valid":False,
              "distance_mm":80,"accel_valid":True,"ax_g":0,"ay_g":0,"az_g":1,"peak_g":5,"accel_gap":True}
        sample=parse_line(json.dumps(data))
        self.assertIsNone(sample.distance_mm)
        self.assertTrue(sample.accel_valid)
        self.assertTrue(sample.gap)

    def test_non_finite_axes_are_unavailable(self):
        data={"type":"telemetry","v":1,"helmet_id":"H-001","accel_valid":True,"ax_g":float('nan'),"ay_g":0,"az_g":1}
        self.assertFalse(parse_line(json.dumps(data)).accel_valid)


if __name__=='__main__': unittest.main()
