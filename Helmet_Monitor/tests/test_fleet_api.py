"""Fleet API against a real server subprocess (private port, temp data dir, --no-auto-connect)."""
from __future__ import annotations

from dataclasses import asdict
import csv
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from monitor import Settings  # noqa: E402
from fleet import DEVICE_IDS, FIXED_DEVICE_IDS, PLACEMENTS, REAL_DEVICE_IDS, ZONE_NAMES, FleetController  # noqa: E402
from test_integrated_api import SERVER_DEPENDENCIES_AVAILABLE, ServerProcess, cleanup_temp  # noqa: E402

FIXED_SAMPLE = ("H-003", "H-016", "H-024")


class FleetMetadataTests(unittest.TestCase):
    def test_24_entries_over_3_floors_with_3_zones_each(self):
        self.assertEqual(len(DEVICE_IDS), 24)
        self.assertEqual(len(set(DEVICE_IDS)), 24)
        self.assertEqual(REAL_DEVICE_IDS, ("H-001", "H-002"))
        self.assertEqual(len(FIXED_DEVICE_IDS), 22)
        for floor in (1, 2, 3):
            entries = [item for item in PLACEMENTS.values() if item["floor"] == floor]
            self.assertEqual(len(entries), 8, floor)
            zones = {item["zone"] for item in entries}
            self.assertEqual(zones, {"A", "B", "C"})
            self.assertEqual(sorted(item["zone"] for item in entries), ["A"] * 3 + ["B"] * 3 + ["C"] * 2)
            for item in entries:
                self.assertEqual(item["zone_name"], ZONE_NAMES[item["zone"]])
                self.assertEqual(item["camera_id"], f"F{floor}-{item['zone']}")
                self.assertTrue(0 < item["position"]["x"] < 100 and 0 < item["position"]["y"] < 100)
        self.assertEqual(PLACEMENTS["H-001"]["floor"], 1)
        self.assertEqual(PLACEMENTS["H-001"]["zone"], "A")
        self.assertEqual(PLACEMENTS["H-002"]["floor"], 1)
        self.assertEqual(PLACEMENTS["H-002"]["zone"], "B")
        self.assertEqual(PLACEMENTS["H-001"]["position"], {"x": 16, "y": 25})
        self.assertEqual(PLACEMENTS["H-002"]["position"], {"x": 62, "y": 25})
        self.assertEqual([item for item in DEVICE_IDS if PLACEMENTS[item]["floor"] == 1],
                         ["H-001", "H-003", "H-004", "H-002", "H-005", "H-006", "H-007", "H-008"])
        self.assertEqual(PLACEMENTS["H-009"]["floor"], 2)
        self.assertEqual(PLACEMENTS["H-017"]["floor"], 3)

    def test_controller_rejects_a_fixed_slot_as_real(self):
        with self.assertRaises(ValueError):
            FleetController({"H-003": object()})


class AppStateTests(unittest.TestCase):
    """create_app without running the lifespan: nothing is opened, no thread starts."""

    def setUp(self):
        from server import create_app
        self.temp = tempfile.TemporaryDirectory(prefix="helmet-fleet-state-")
        self.app = create_app(Path(self.temp.name), auto_connect=False)

    def tearDown(self):
        self.app.state.stores["H-001"].close()
        cleanup_temp(self.temp)

    def test_state_dicts_are_exposed_for_fixture_injection(self):
        state = self.app.state
        self.assertEqual(list(state.monitors), ["H-001", "H-002"])
        self.assertEqual(list(state.bridges), ["H-001", "H-002"])
        self.assertEqual(set(state.stores), {"H-001", "H-002"})
        self.assertIs(state.monitor, state.monitors["H-001"])
        self.assertIs(state.bridge, state.bridges["H-001"])
        self.assertIs(state.bridges["H-001"].monitor, state.monitors["H-001"])
        self.assertIs(state.bridges["H-002"].monitor, state.monitors["H-002"])
        self.assertIs(state.bridges["H-001"].registry, state.bridges["H-002"].registry)
        self.assertIs(state.bridges["H-001"].registry, state.port_registry)
        self.assertIs(state.stores["H-002"].db, state.stores["H-001"].db)
        self.assertEqual(state.monitors["H-002"].device_id, "H-002")
        self.assertIsInstance(state.fleet, FleetController)
        snapshot = state.fleet.snapshot()
        self.assertEqual(snapshot["summary"], {"total": 24, "real": 2, "fixed": 22, "online": 0, "active_incidents": 0})

    def test_duplicate_port_guard_is_shared_between_the_units(self):
        from server import PortConflict
        with patch("server.ports", return_value=[{"port": "COM9", "usb": False, "transport": "bluetooth"}]):
            self.app.state.bridges["H-001"].select("COM9")
            with self.assertRaises(PortConflict):
                self.app.state.bridges["H-002"].select("COM9")
            self.app.state.bridges["H-001"].select(None)
            self.app.state.bridges["H-002"].select("COM9")
        self.assertEqual(self.app.state.port_registry.owner("COM9"), "H-002")


@unittest.skipUnless(SERVER_DEPENDENCIES_AVAILABLE, "fastapi/uvicorn/pyserial are not installed for this interpreter")
class FleetApiTests(unittest.TestCase):
    server: ServerProcess

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="helmet-fleet-itest-")
        cls.server = ServerProcess(Path(cls.temp.name))
        try:
            cls.server.start()
        except Exception:
            cleanup_temp(cls.temp)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.stop()
        finally:
            cleanup_temp(cls.temp)

    def fleet(self):
        status, body, _ = self.server.get_json("/api/fleet")
        self.assertEqual(status, 200)
        return body

    def test_fleet_snapshot_shape(self):
        body = self.fleet()
        self.assertEqual(set(body), {"server_at", "devices", "events", "summary"})
        self.assertEqual(body["summary"], {"total": 24, "real": 2, "fixed": 22, "online": 0, "active_incidents": 0})
        self.assertEqual([entry["id"] for entry in body["devices"]], list(DEVICE_IDS))
        for entry in body["devices"]:
            self.assertEqual(set(entry), {"id", "source", "floor", "zone", "zone_name", "position", "camera_id",
                                          "settings", "connection", "device", "history", "events"})
            self.assertIn(entry["floor"], (1, 2, 3))
            self.assertIn(entry["zone"], ("A", "B", "C"))
            self.assertEqual(entry["device"]["id"], entry["id"])
        real = {entry["id"]: entry for entry in body["devices"] if entry["source"] == "real"}
        self.assertEqual(set(real), {"H-001", "H-002"})
        self.assertEqual(real["H-001"]["settings"], asdict(Settings()))
        self.assertEqual(real["H-002"]["settings"]["helmet_name"], "2번 안전모")
        self.assertEqual(real["H-002"]["device"]["name"], "2번 안전모")
        self.assertEqual(real["H-001"]["connection"]["state"], "idle")
        self.assertEqual(real["H-002"]["connection"]["state"], "idle")
        for entry in real.values():
            self.assertFalse(entry["device"]["online"])
            self.assertEqual(entry["device"]["severity"], "offline")
            self.assertIsNone(entry["device"]["distance_mm"])

    def test_fixed_entries_are_static_and_fabricate_nothing(self):
        body = self.fleet()
        fixed = [entry for entry in body["devices"] if entry["source"] == "fixed"]
        self.assertEqual(len(fixed), 22)
        for entry in fixed:
            self.assertIsNone(entry["settings"])
            self.assertEqual(entry["connection"]["state"], "fixed")
            self.assertIsNone(entry["connection"]["port"])
            self.assertEqual(entry["history"], [])
            self.assertEqual(entry["events"], [])
            device = entry["device"]
            self.assertFalse(device["online"])
            self.assertEqual(device["wear"], "worn")
            self.assertEqual(device["severity"], "normal")
            self.assertEqual(device["movement"], "unknown")
            self.assertIsNone(device["incident"])
            self.assertIsNone(device["last_at"])
            for key in ("distance_mm", "distance_status", "ax_g", "ay_g", "az_g", "total_g", "peak_g",
                        "session_peak_g", "quiet_seconds", "age_seconds", "protocol"):
                self.assertIsNone(device[key], (entry["id"], key))
            self.assertFalse(device["accel_valid"])
            self.assertFalse(device["distance_valid"])
            self.assertEqual(device["name"], f"{int(entry['id'][2:])}번 안전모")
        self.assertFalse(any(event["device_id"] not in REAL_DEVICE_IDS for event in body["events"]))

    def test_device_state_routes(self):
        status, body, _ = self.server.get_json("/api/devices/H-002/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["id"], "H-002")
        self.assertEqual(body["source"], "real")
        self.assertEqual(body["floor"], 1)
        self.assertEqual(body["zone"], "B")
        self.assertIn("server_at", body)
        self.assertEqual(body["device"]["id"], "H-002")
        status, body, _ = self.server.get_json("/api/devices/H-017/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["source"], "fixed")
        self.assertEqual(body["floor"], 3)
        self.assertEqual(self.server.request("/api/devices/H-099/state")[0], 404)
        self.assertEqual(self.server.request("/api/devices/h-001/state")[0], 404)

    def test_unknown_ids_are_404_and_fixed_ids_reject_every_mutation_with_409(self):
        before = self.fleet()
        values = asdict(Settings())
        calls = (("connect", {"port": "COM1"}), ("disconnect", {}), ("settings", values),
                 ("incident/ack", {}), ("incident/clear", {"confirm": True}))
        for action, payload in calls:
            self.assertEqual(self.server.request(f"/api/devices/H-099/{action}", payload)[0], 404, action)
            for device_id in FIXED_SAMPLE:
                status, body, _ = self.server.request(f"/api/devices/{device_id}/{action}", payload)
                self.assertEqual(status, 409, (device_id, action))
                self.assertIsInstance(json.loads(body)["detail"], str)
        after = self.fleet()
        self.assertEqual([event["id"] for event in after["events"]], [event["id"] for event in before["events"]])
        self.assertEqual([entry for entry in after["devices"] if entry["source"] == "fixed"],
                         [entry for entry in before["devices"] if entry["source"] == "fixed"])
        self.assertEqual(after["summary"], before["summary"])

    def test_per_device_settings_and_incident_controls_are_isolated(self):
        values = asdict(Settings())
        values.update({"helmet_name": "2호 안전모 테스트", "impact_g": 7.5})
        status, body, _ = self.server.request("/api/devices/H-002/settings", values)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        bad = dict(values, impact_g=0.1)
        self.assertEqual(self.server.request("/api/devices/H-002/settings", bad)[0], 400)
        legacy = self.server.get_json("/api/state")[1]
        self.assertEqual(legacy["settings"], asdict(Settings()))
        self.assertEqual(legacy["device"]["name"], Settings().helmet_name)
        second = self.server.get_json("/api/devices/H-002/state")[1]
        self.assertEqual(second["settings"], values)
        self.assertEqual(second["device"]["name"], values["helmet_name"])
        settings_events = [event for event in second["events"] if event["kind"] == "settings"]
        self.assertEqual(len(settings_events), 1)
        self.assertEqual(settings_events[0]["device_id"], "H-002")
        self.assertEqual(settings_events[0]["device_name"], values["helmet_name"])
        self.assertEqual([event["kind"] for event in legacy["events"] if event["kind"] == "settings"], [])
        fleet_events = self.fleet()["events"]
        self.assertEqual([event["id"] for event in fleet_events], [settings_events[0]["id"]])
        # Incident controls per unit: nothing latched, so ack is a no-op and clear is refused.
        self.assertEqual(self.server.request("/api/devices/H-002/incident/ack", {})[0], 200)
        self.assertEqual(self.server.request("/api/devices/H-002/incident/clear", {})[0], 400)
        self.assertEqual(self.server.request("/api/devices/H-002/incident/clear", {"confirm": True})[0], 409)
        self.assertEqual(self.server.request("/api/devices/H-001/incident/clear", {"confirm": True})[0], 409)
        # Global event ack finds the owning unit; unknown IDs are 404.
        self.assertEqual(self.server.request(f"/api/events/{settings_events[0]['id']}/ack", {})[0], 200)
        self.assertIsNotNone(next(event for event in self.server.get_json("/api/devices/H-002/state")[1]["events"]
                                  if event["id"] == settings_events[0]["id"])["acknowledged_at"])
        self.assertEqual(self.server.request("/api/events/999999/ack", {})[0], 404)
        # Restore the defaults so the other checks see the same baseline.
        self.assertEqual(self.server.request("/api/devices/H-002/settings", asdict(Settings(helmet_name="2번 안전모")))[0], 200)

    def test_device_connect_validation_and_disconnect(self):
        for payload in ({"port": "COM_NOT_A_REAL_DEVICE"}, {"port": 1}, {}, []):
            self.assertEqual(self.server.request("/api/devices/H-002/connect", payload)[0], 400, payload)
        self.assertEqual(self.server.request("/api/devices/H-002/disconnect", {})[0], 200)
        self.assertEqual(self.server.get_json("/api/devices/H-002/state")[1]["connection"]["state"], "idle")
        self.assertEqual(self.server.get_json("/api/state")[1]["connection"]["state"], "idle")

    def test_ports_listing_includes_in_use_by(self):
        status, body, _ = self.server.get_json("/api/ports")
        self.assertEqual(status, 200)
        for item in body["ports"]:
            self.assertIn("in_use_by", item)
            self.assertIsNone(item["in_use_by"])

    def test_fleet_csv_has_bom_identity_columns_and_is_formula_safe(self):
        status, body, headers = self.server.request("/api/fleet/events.csv")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/csv; charset=utf-8")
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["번호", "발생 시각", "안전모 ID", "안전모", "등급", "내용", "상세", "최대 가속도 g", "인지 시각"])
        fleet_events = self.fleet()["events"]
        self.assertEqual(len(rows) - 1, len(fleet_events))
        for row in rows[1:]:
            self.assertIn(row[2], REAL_DEVICE_IDS)
            for cell in row:
                self.assertFalse(cell.startswith(("=", "+", "@")), cell)
        # Legacy CSV stays H-001 only.
        legacy_rows = self.server.request("/api/events.csv")[1].decode("utf-8-sig").splitlines()
        self.assertEqual(legacy_rows[0], "번호,발생 시각,안전모,등급,내용,상세,최대 가속도 g,인지 시각")
        self.assertEqual(len(legacy_rows) - 1, len(self.server.get_json("/api/state")[1]["events"]))

    def test_fleet_stream_is_sse_with_fleet_state(self):
        with urlopen(self.server.url + "/api/fleet/stream", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers.get("Content-Type", "").startswith("text/event-stream"))
            line = response.readline().decode("utf-8")
            self.assertTrue(line.startswith("data: "))
            state = json.loads(line[6:])
        self.assertEqual(len(state["devices"]), 24)
        self.assertEqual(state["summary"]["real"], 2)

    def test_legacy_aliases_still_describe_h001(self):
        state = self.server.get_json("/api/state")[1]
        self.assertEqual(state["device"]["id"], "H-001")
        self.assertEqual(set(state), {"server_at", "settings", "connection", "device", "history", "events"})
        health = self.server.get_json("/api/health")[1]
        self.assertEqual(health, {"app": "helmet-monitor-local", "version": 1, "status": "running"})
        with urlopen(self.server.url + "/api/stream", timeout=5) as response:
            line = response.readline().decode("utf-8")
            self.assertEqual(json.loads(line[6:])["device"]["id"], "H-001")

    def test_database_rows_carry_device_ids_and_h002_keys_are_namespaced(self):
        db = sqlite3.connect(f"file:{self.server.data_dir / 'monitor.sqlite3'}?mode=ro", uri=True)
        try:
            self.assertIn("device_id", {row[1] for row in db.execute("PRAGMA table_info(events)")})
            owners = {row[0] for row in db.execute("SELECT DISTINCT device_id FROM events")}
            self.assertTrue(owners <= set(REAL_DEVICE_IDS))
            keys = {row[0] for row in db.execute("SELECT key FROM kv")}
            self.assertTrue(all(key.startswith("H-002:") or ":" not in key for key in keys))
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
