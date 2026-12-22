import json
import tempfile
import unittest
from pathlib import Path

from monitor import Store, timestamp
from test_integrated_api import SERVER_DEPENDENCIES_AVAILABLE, ServerProcess


@unittest.skipUnless(SERVER_DEPENDENCIES_AVAILABLE, "server dependencies are required")
class DangerResponseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data = Path(temp.name)
        store = Store(data / "monitor.sqlite3")
        self.first = self.seed(store, "danger-first")
        self.second = self.seed(store.scoped("H-002"), "danger-second")
        store.close()
        self.server = ServerProcess(data)
        self.addCleanup(self.server.stop)
        self.server.start()

    @staticmethod
    def seed(store, incident_id):
        store.put("incident", {"id": incident_id, "created_at": timestamp(), "peak_g": 8.2,
                               "critical": True, "acknowledged": False})
        return store.event("immobility", "danger", "충격 후 움직임 없음",
                           "연속 정지 감지", incident_id, 8.2)

    def respond(self, device, event_id, action, reason="", confirm=True):
        status, body, _ = self.server.request(f"/api/devices/{device}/incident/response", {
            "event_id": event_id, "action": action, "reason": reason, "confirm": confirm,
        })
        return status, json.loads(body)

    def test_validation_and_resolution_are_scoped_to_a_single_danger(self):
        self.assertEqual(self.respond("H-001", self.second, "reported_119")[0], 404)
        self.assertEqual(self.respond("H-003", self.first, "reported_119")[0], 409)
        self.assertEqual(self.respond("H-001", self.first, "false_alarm", "  ")[0], 400)
        self.assertEqual(self.respond("H-001", self.first, "reported_119", confirm=False)[0], 400)
        status, result = self.respond("H-001", self.first, "false_alarm", "착용자와 현장 확인")
        self.assertEqual(status, 200)
        self.assertEqual(self.respond("H-001", self.first, "false_alarm", "착용자와 현장 확인")[1], result)
        self.assertEqual(self.respond("H-001", self.first, "reported_119")[0], 409)
        fleet = self.server.get_json("/api/fleet")[1]
        devices = {entry["id"]: entry["device"] for entry in fleet["devices"]}
        self.assertIsNone(devices["H-001"]["incident"])
        self.assertEqual(devices["H-002"]["incident"]["danger_event"]["id"], self.second)
        detail = self.server.get_json(f"/api/events/{self.first}")[1]
        self.assertEqual(detail["responses"][0]["detail"], "착용자와 현장 확인")

    def test_responses_and_resolution_survive_restart(self):
        self.assertEqual(self.respond("H-001", self.first, "response_closed", "완료")[0], 409)
        for action in ("medical_requested", "reported_119"):
            self.assertEqual(self.respond("H-001", self.first, action)[0], 200)
        self.server.stop()
        self.server.start()
        incident = self.server.get_json("/api/devices/H-001/state")[1]["device"]["incident"]
        self.assertTrue(incident["critical"])
        self.assertEqual([row["kind"] for row in incident["responses"]], ["medical_requested", "reported_119"])
        self.assertEqual(self.respond("H-001", self.first, "response_closed", "현장 대응 완료")[0], 200)
        self.assertIsNone(self.server.get_json("/api/devices/H-001/state")[1]["device"]["incident"])
        self.assertEqual(self.server.get_json(f"/api/events/{self.first}")[1]["responses"][-1]["kind"], "response_closed")
