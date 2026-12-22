"""Two real helmets on one database: migration, namespacing and isolation."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from monitor import LEGACY_DEVICE_ID, Monitor, Sample, Settings, Store, default_settings, frame_device_id, parse_line

OLD_SCHEMA = """
    CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        kind TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL,
        detail TEXT NOT NULL, incident_id TEXT, peak_g REAL, acknowledged_at TEXT
    );
"""


class FakeClock:
    def __init__(self): self.value = 100.0
    def __call__(self): return self.value
    def advance(self, seconds): self.value = round(self.value + seconds, 6)


def frame(helmet_id, **extra):
    data = {"type": "telemetry", "v": 1, "helmet_id": helmet_id, "distance_valid": True, "distance_mm": 80,
            "accel_valid": True, "ax_g": 0, "ay_g": 0, "az_g": 1, "peak_g": 1, "motion_g": 0}
    data.update(extra)
    return json.dumps(data)


class OldDatabaseMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "old.sqlite3"
        db = sqlite3.connect(self.path)
        db.executescript(OLD_SCHEMA)
        self.old_settings = asdict(replace(Settings(), helmet_name="현장 1호", impact_g=6.0))
        self.old_incident = {"id": "abc", "created_at": "2026-11-09T20:47:38.641+09:00", "peak_g": 17.8,
                             "critical": True, "acknowledged": False}
        for key, value in (("settings", self.old_settings), ("incident", self.old_incident), ("serial_port", "COM10")):
            db.execute("INSERT INTO kv VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False)))
        for row_id, kind in ((1, "online"), (5, "impact"), (61, "wear")):
            db.execute("INSERT INTO events (id,created_at,kind,severity,title,detail,incident_id,peak_g) VALUES (?,?,?,?,?,?,?,?)",
                       (row_id, "2026-11-09T21:00:00.000+09:00", kind, "info", kind, "", "abc" if kind == "impact" else None, None))
        db.commit()
        db.close()

    def tearDown(self):
        self.temp.cleanup()

    def test_old_rows_keep_ids_and_belong_to_h001(self):
        store = Store(self.path)
        try:
            columns = {row[1] for row in store.db.execute("PRAGMA table_info(events)")}
            self.assertIn("device_id", columns)
            rows = store.db.execute("SELECT id, device_id FROM events ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in rows], [(1, "H-001"), (5, "H-001"), (61, "H-001")])
            self.assertEqual([event["id"] for event in store.events()], [61, 5, 1])
            second = store.scoped("H-002")
            self.assertEqual(second.events(), [])
            # New rows continue the single global sequence instead of colliding.
            new_id = second.event("online", "info", "센서 연결")
            self.assertGreater(new_id, 61)
            self.assertEqual([event["id"] for event in store.events()], [61, 5, 1])
            self.assertEqual(store.find_event(new_id)["device_id"], "H-002")
            self.assertIsNone(store.find_event(999999))
        finally:
            store.close()

    def test_h001_keys_are_preserved_and_h002_is_namespaced(self):
        store = Store(self.path)
        try:
            first = Monitor(store)
            second = Monitor(store.scoped("H-002"))
            self.assertEqual(asdict(first.settings), self.old_settings)
            self.assertEqual(first.incident, self.old_incident)
            self.assertEqual(store.get("serial_port"), "COM10")
            self.assertEqual(asdict(second.settings), default_settings("H-002"))
            self.assertEqual(second.settings.helmet_name, "2번 안전모")
            self.assertIsNone(second.incident)
            self.assertIsNone(second.store.get("serial_port"))
            second.store.put("serial_port", "COM12")
            second.update_settings({**asdict(second.settings), "impact_g": 9.0})
            keys = {row[0]: row[1] for row in store.db.execute("SELECT key, value FROM kv")}
            self.assertEqual(set(keys), {"settings", "incident", "serial_port", "H-002:serial_port", "H-002:settings"})
            self.assertEqual(json.loads(keys["settings"]), self.old_settings)
            self.assertEqual(json.loads(keys["serial_port"]), "COM10")
            self.assertEqual(store.get("serial_port"), "COM10")
            self.assertEqual(asdict(Monitor(store).settings), self.old_settings)
            self.assertEqual(Monitor(store.scoped("H-002")).settings.impact_g, 9.0)
        finally:
            store.close()

    def test_migration_is_idempotent_across_reopen(self):
        for _ in range(2):
            store = Store(self.path)
            store.close()
        db = sqlite3.connect(self.path)
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 3)
            self.assertEqual(sum(1 for row in db.execute("PRAGMA table_info(events)") if row[1] == "device_id"), 1)
        finally:
            db.close()


class DualMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "fleet.sqlite3")
        self.clock = FakeClock()
        self.first = Monitor(self.store, self.clock)
        self.second = Monitor(self.store.scoped("H-002"), self.clock)
        for monitor in (self.first, self.second):
            monitor.settings = replace(monitor.settings, still_seconds=3, settle_seconds=0.5)
        self.impact = Settings().impact_g + 1.0

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def feed(self, monitor, peak=1, motion=0, seconds=0.1):
        self.clock.advance(seconds)
        monitor.ingest(Sample("json", 80, 0, 0, 1, peak_g=peak, motion_g=motion))

    def test_snapshot_identity_and_defaults(self):
        self.assertEqual(self.first.snapshot()["device"]["id"], "H-001")
        self.assertEqual(self.second.snapshot()["device"]["id"], "H-002")
        self.assertEqual(self.first.settings.helmet_name, Settings().helmet_name)
        self.assertEqual(self.second.settings.helmet_name, "2번 안전모")

    def test_incident_on_one_unit_never_touches_the_other(self):
        for _ in range(12):
            self.feed(self.first)
            self.feed(self.second)
        self.feed(self.second, peak=self.impact, motion=self.impact)
        for _ in range(40):
            self.feed(self.second)
            self.feed(self.first)
        self.assertTrue(self.second.incident["critical"])
        self.assertIsNone(self.first.incident)
        # H-001 was worn and quiet the whole time: it stays normal while H-002 is critical.
        self.assertEqual(self.first.snapshot()["device"]["severity"], "normal")
        self.assertEqual(self.first.snapshot()["device"]["wear"], "worn")
        self.assertEqual(self.second.snapshot()["device"]["severity"], "danger")
        self.assertIsNone(self.store.get("incident"))
        self.assertEqual(self.store.scoped("H-002").get("incident")["id"], self.second.incident["id"])
        kinds = {event["kind"] for event in self.first.snapshot()["events"]}
        self.assertNotIn("impact", kinds)
        self.assertTrue(all(event["device_id"] == "H-001" for event in self.first.snapshot()["events"]))
        self.assertTrue(all(event["device_id"] == "H-002" and event["device_name"] == "2번 안전모"
                            for event in self.second.snapshot()["events"]))

    def test_ack_and_clear_on_one_unit_cannot_affect_the_other(self):
        for _ in range(12):
            self.feed(self.first)
            self.feed(self.second)
        self.feed(self.first, peak=self.impact, motion=self.impact)
        self.feed(self.second, peak=self.impact, motion=self.impact)
        for _ in range(40):
            self.feed(self.first)
            self.feed(self.second)
        self.first.acknowledge_incident()
        self.assertTrue(self.first.incident["acknowledged"])
        self.assertFalse(self.second.incident["acknowledged"])
        self.assertTrue(all(event["acknowledged_at"] is None for event in self.second.store.events()
                            if event["kind"] in ("impact", "immobility")))
        self.first.clear_incident()
        self.assertIsNone(self.first.incident)
        self.assertTrue(self.second.incident["critical"])
        self.assertEqual(Monitor(self.store.scoped("H-002"), self.clock).incident["id"], self.second.incident["id"])
        # A global event ID from H-002 cannot be acknowledged through H-001's scoped store.
        impact = next(event for event in self.second.store.events() if event["kind"] == "impact")
        self.first.store.acknowledge(event_id=impact["id"])
        self.assertIsNone(self.store.find_event(impact["id"])["acknowledged_at"])
        self.second.store.acknowledge(event_id=impact["id"])
        self.assertIsNotNone(self.store.find_event(impact["id"])["acknowledged_at"])

    def test_settings_are_independent_per_unit(self):
        self.second.update_settings({**asdict(self.second.settings), "impact_g": 12.0, "helmet_name": "2층 반장"})
        self.assertEqual(self.first.settings.impact_g, Settings().impact_g)
        self.assertEqual(self.first.snapshot()["device"]["name"], Settings().helmet_name)
        self.assertEqual(self.second.snapshot()["device"]["name"], "2층 반장")
        for _ in range(12):
            self.feed(self.first)
            self.feed(self.second)
        self.feed(self.first, peak=self.impact)
        self.feed(self.second, peak=self.impact)
        self.assertIsNotNone(self.first.incident)
        self.assertIsNone(self.second.incident)

    def test_global_event_listing_spans_units_in_id_order(self):
        self.feed(self.first)
        self.feed(self.second)
        rows = self.store.all_events(10, device_ids=["H-001", "H-002"])
        self.assertEqual([row["device_id"] for row in rows], ["H-002", "H-001"])
        self.assertEqual(self.store.all_events(10, device_ids=[]), [])


class ParserIdentityTests(unittest.TestCase):
    def test_default_keeps_old_single_helmet_semantics(self):
        self.assertIsNotNone(parse_line(frame("H-001")))
        self.assertIsNone(parse_line(frame("H-002")))

    def test_each_unit_only_accepts_its_own_frames(self):
        self.assertIsNotNone(parse_line(frame("H-002"), "H-002"))
        self.assertIsNone(parse_line(frame("H-001"), "H-002"))
        self.assertIsNone(parse_line(frame("H-003"), "H-002"))
        self.assertIsNone(parse_line(frame(None), "H-002"))
        self.assertIsNone(parse_line(frame("H-002", v=2), "H-002"))

    def test_identity_less_legacy_text_stays_bound_to_the_original_unit(self):
        line = "t=2000 ms | Distance=120 mm (12.0 cm) | Ax=0.012 g  Ay=-0.020 g  Az=1.004 g  Total=1.004 g"
        self.assertIsNotNone(parse_line(line, LEGACY_DEVICE_ID))
        self.assertIsNone(parse_line(line, "H-002"))

    def test_frame_device_id_reports_claimed_identity_only_for_telemetry(self):
        self.assertEqual(frame_device_id(frame("H-002")), "H-002")
        self.assertIsNone(frame_device_id("boot log"))
        self.assertIsNone(frame_device_id('{"type":"other","helmet_id":"H-002"}'))
        self.assertIsNone(frame_device_id(frame(123)))


if __name__ == "__main__":
    unittest.main()
