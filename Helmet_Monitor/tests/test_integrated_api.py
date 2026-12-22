"""Integration tests against the real HTTP server (``server.py``) in a subprocess.

Each server runs on a randomly allocated loopback port with a TemporaryDirectory
data directory and ``--no-auto-connect``, so no physical COM port, the default
port 8877 or the real ``data`` folder is ever touched. Standard library only.
"""
from __future__ import annotations

from dataclasses import asdict
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from monitor import Settings  # noqa: E402

APP_ID = "helmet-monitor-local"
TTF_MAGIC = b"\x00\x01\x00\x00"
SERVER_DEPENDENCIES_AVAILABLE = all(importlib.util.find_spec(name) for name in ("fastapi", "uvicorn", "serial"))
STARTUP_TIMEOUT = 30.0
SHUTDOWN_TIMEOUT = 10.0


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ServerProcess:
    """Owns one ``server.py`` subprocess bound to a private port and data directory."""

    def __init__(self, data_dir: Path, port: int | None = None):
        self.data_dir = data_dir
        self.port = port or free_loopback_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.runtime_file = data_dir / "runtime.json"
        self.log_path = data_dir / f"server-{self.port}.log"
        self.log = None
        self.process = None

    # ---- lifecycle -------------------------------------------------------
    def start(self):
        self.log = open(self.log_path, "ab")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.process = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "server.py"), "--port", str(self.port),
             "--no-auto-connect", "--data-dir", str(self.data_dir)],
            cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"server exited early with code {self.process.returncode}\n{self.log_tail()}")
            try:
                status, body, _ = self.request("/api/health", timeout=1)
                if status == 200 and json.loads(body).get("app") == APP_ID and self.runtime_file.exists():
                    return self
            except (URLError, OSError, ValueError):
                pass
            time.sleep(0.1)
        self.stop()
        raise RuntimeError(f"server did not become ready within {STARTUP_TIMEOUT}s\n{self.log_tail()}")

    def runtime(self) -> dict:
        return json.loads(self.runtime_file.read_text(encoding="utf-8"))

    def stop(self) -> int | None:
        """Graceful shutdown through the runtime token; terminate only our own process as a fallback."""
        process = self.process
        if process is None:
            return None
        try:
            if process.poll() is None:
                try:
                    # The runtime file lives in our private data directory, so the token
                    # there can only belong to the server we started. (On Windows a venv
                    # python.exe is a redirector, so runtime["pid"] may be a child of ours.)
                    runtime = self.runtime()
                    if runtime.get("app") == APP_ID and runtime.get("port") == self.port:
                        self.request("/api/shutdown", {}, {"X-Local-Token": runtime["token"]}, timeout=3)
                except (OSError, ValueError, KeyError):
                    pass
                try:
                    process.wait(timeout=SHUTDOWN_TIMEOUT)
                except subprocess.TimeoutExpired:
                    self._force_stop(process)
            return process.returncode
        finally:
            self.process = None
            if self.log is not None:
                self.log.close()
                self.log = None

    @staticmethod
    def _force_stop(process):
        """Fallback only: end the process tree we spawned (the venv redirector plus its interpreter)."""
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        else:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def log_tail(self, size=4000) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-size:]
        except OSError:
            return "(no log)"

    # ---- HTTP helpers ----------------------------------------------------
    def request(self, path, body=None, headers=None, method=None, timeout=5):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers = {"Content-Type": "application/json"} if data is not None else {}
        request_headers.update(headers or {})
        req = Request(self.url + path, data=data, headers=request_headers, method=method)
        try:
            with urlopen(req, timeout=timeout) as response:
                return response.status, response.read(), response.headers
        except HTTPError as response:
            return response.code, response.read(), response.headers

    def get_json(self, path):
        status, body, headers = self.request(path)
        return status, json.loads(body), headers


def cleanup_temp(temp: tempfile.TemporaryDirectory):
    # SQLite WAL side files can be released a moment after the process exits on Windows.
    for attempt in range(10):
        try:
            temp.cleanup()
            return
        except PermissionError:
            time.sleep(0.2 * (attempt + 1))
    temp.cleanup()


def changed_settings() -> dict:
    values = asdict(Settings())
    values.update({"helmet_name": "통합 테스트 안전모", "impact_g": 6.5, "still_seconds": 20, "stale_seconds": 4})
    return values


@unittest.skipUnless(SERVER_DEPENDENCIES_AVAILABLE, "fastapi/uvicorn/pyserial are not installed for this interpreter")
class IntegratedApiTests(unittest.TestCase):
    """One shared server process for all read-mostly checks; nothing here changes persisted settings."""

    server: ServerProcess

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="helmet-itest-")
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

    # ---- static assets ---------------------------------------------------
    def assert_asset(self, path, content_type_prefix, disk_name):
        status, body, headers = self.server.request(path)
        self.assertEqual(status, 200, path)
        self.assertTrue(headers.get("Content-Type", "").lower().startswith(content_type_prefix),
                        f"{path}: {headers.get('Content-Type')}")
        self.assertEqual(body, (ROOT / "web" / disk_name).read_bytes(), f"{path} body differs from disk file")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))
        return body

    def test_index_and_web_assets_served_with_content_types(self):
        body = self.assert_asset("/", "text/html", "index.html")
        self.assertIn(b"<html", body.lower())
        self.assert_asset("/assets/app.js", ("application/javascript", "text/javascript"), "app.js")
        self.assert_asset("/assets/style.css", "text/css", "style.css")
        self.assert_asset("/assets/helmet.svg", "image/svg+xml", "helmet.svg")

    def test_fonts_served_as_binary_truetype(self):
        for name in ("Inter.ttf", "JetBrainsMono.ttf"):
            status, body, headers = self.server.request(f"/assets/fonts/{name}")
            self.assertEqual(status, 200, name)
            content_type = headers.get("Content-Type", "").lower()
            self.assertFalse(content_type.startswith("text/"), f"{name} served as {content_type}")
            self.assertTrue(body.startswith(TTF_MAGIC), f"{name} is not TrueType data")
            self.assertEqual(len(body), (ROOT / "web" / "fonts" / name).stat().st_size)
            self.assertEqual(int(headers["Content-Length"]), len(body))

    def test_unknown_and_traversal_asset_paths_are_not_served(self):
        self.assertEqual(self.server.request("/assets/does-not-exist.js")[0], 404)
        status, body, _ = self.server.request("/assets/..%2Fserver.py")
        self.assertNotEqual(status, 200)
        self.assertNotIn(b"def create_app", body)
        self.assertEqual(self.server.request("/docs")[0], 404)
        self.assertEqual(self.server.request("/openapi.json")[0], 404)

    # ---- identity and initial state --------------------------------------
    def test_health_identity_and_runtime_file(self):
        status, health, _ = self.server.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health, {"app": APP_ID, "version": 1, "status": "running"})
        runtime = self.server.runtime()
        self.assertEqual(runtime["app"], APP_ID)
        # A Windows venv python.exe redirects to the real interpreter, so the pid may be a child of ours.
        self.assertIsInstance(runtime["pid"], int)
        self.assertGreater(runtime["pid"], 0)
        self.assertNotEqual(runtime["pid"], os.getpid())
        self.assertEqual(runtime["port"], self.server.port)
        self.assertIsInstance(runtime["token"], str)
        self.assertGreaterEqual(len(runtime["token"]), 32)
        self.assertTrue((self.server.data_dir / "monitor.sqlite3").exists())

    def test_initial_state_has_no_fabricated_sensor_readings(self):
        status, state, headers = self.server.get_json("/api/state")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Content-Type", "").startswith("application/json"))
        self.assertEqual(state["settings"], asdict(Settings()))
        self.assertEqual(state["connection"]["state"], "idle")
        self.assertIsNone(state["connection"]["port"])
        device = state["device"]
        self.assertEqual(device["id"], "H-001")
        self.assertEqual(device["name"], Settings().helmet_name)
        self.assertFalse(device["online"])
        self.assertEqual(device["severity"], "offline")
        self.assertEqual(device["wear"], "unknown")
        self.assertEqual(device["movement"], "unknown")
        for key in ("distance_mm", "ax_g", "ay_g", "az_g", "total_g", "peak_g", "session_peak_g",
                    "incident", "last_at", "age_seconds", "protocol"):
            self.assertIsNone(device[key], key)
        self.assertFalse(device["accel_valid"])
        self.assertFalse(device["distance_valid"])
        self.assertEqual(device["quiet_seconds"], 0)
        self.assertEqual(state["history"], [])

    def test_ports_listing_is_json_without_opening_anything(self):
        status, body, _ = self.server.get_json("/api/ports")
        self.assertEqual(status, 200)
        self.assertIsInstance(body["ports"], list)
        for item in body["ports"]:
            self.assertIn(item["transport"], ("bluetooth", "usb", "serial"))
        self.assertEqual(self.server.get_json("/api/state")[1]["connection"]["state"], "idle")

    # ---- server-sent events ----------------------------------------------
    def test_stream_delivers_json_snapshots_as_sse(self):
        with urlopen(self.server.url + "/api/stream", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(response.headers.get("Content-Type", "").startswith("text/event-stream"))
            self.assertEqual(response.headers.get("X-Accel-Buffering"), "no")
            snapshots = []
            while len(snapshots) < 2:
                line = response.readline().decode("utf-8")
                self.assertTrue(line.startswith("data: "), repr(line))
                snapshots.append(json.loads(line[6:]))
                self.assertEqual(response.readline(), b"\n")
        for snapshot in snapshots:
            self.assertIn("device", snapshot)
            self.assertIn("connection", snapshot)
            self.assertEqual(snapshot["device"]["id"], "H-001")
            self.assertFalse(snapshot["device"]["online"])
        self.assertLessEqual(snapshots[0]["server_at"], snapshots[1]["server_at"])

    # ---- settings validation ---------------------------------------------
    def test_invalid_settings_are_rejected_and_old_settings_kept(self):
        before = self.server.get_json("/api/state")[1]
        cross_field = asdict(Settings())
        cross_field["wear_off_min_mm"] = 50  # not greater than wear_on_max_mm
        missing_key = asdict(Settings())
        del missing_key["impact_g"]
        out_of_range = asdict(Settings())
        out_of_range["impact_g"] = 0.1
        boolean = asdict(Settings())
        boolean["still_seconds"] = True
        for payload in (cross_field, missing_key, out_of_range, boolean, [], "text"):
            status, body, _ = self.server.request("/api/settings", payload)
            self.assertEqual(status, 400, payload)
            self.assertIsInstance(json.loads(body)["detail"], str)
        status, _, _ = self.server.request("/api/settings", None, {"Content-Type": "application/json"},
                                           method="POST")
        self.assertEqual(status, 400)
        after = self.server.get_json("/api/state")[1]
        self.assertEqual(after["settings"], asdict(Settings()))
        self.assertEqual(after["settings"], before["settings"])
        self.assertEqual([event["id"] for event in after["events"]], [event["id"] for event in before["events"]])

    # ---- connection control ----------------------------------------------
    def test_unknown_com_port_is_rejected_without_changing_connection(self):
        before = self.server.get_json("/api/state")[1]["connection"]
        for payload in ({"port": "COM_NOT_A_REAL_DEVICE"}, {"port": 123}, {"port": "X" * 101}, {}, []):
            status, body, _ = self.server.request("/api/connect", payload)
            self.assertEqual(status, 400, payload)
            self.assertIsInstance(json.loads(body)["detail"], str)
        status, body, _ = self.server.request("/api/connect", None, {"Content-Type": "application/json"}, method="POST")
        self.assertEqual(status, 400, "empty body")
        self.assertIsInstance(json.loads(body)["detail"], str)
        after = self.server.get_json("/api/state")[1]["connection"]
        self.assertEqual(after["state"], "idle")
        self.assertIsNone(after["port"])
        self.assertEqual(after, before)

    def test_disconnect_without_connection_is_idempotent(self):
        for _ in range(2):
            status, body, _ = self.server.request("/api/disconnect", {})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True})
        connection = self.server.get_json("/api/state")[1]["connection"]
        self.assertEqual(connection["state"], "idle")
        self.assertIsNone(connection["port"])

    # ---- origin / host protections ---------------------------------------
    def test_cross_origin_control_requests_are_rejected(self):
        for origin in ("https://example.com", "http://localhost:1", f"http://evil.example:{self.server.port}", "null"):
            status, body, _ = self.server.request("/api/disconnect", {}, {"Origin": origin})
            self.assertEqual(status, 403, origin)
            self.assertEqual(body, b"Forbidden origin")
        same_origin = f"http://127.0.0.1:{self.server.port}"
        status, body, _ = self.server.request("/api/incident/ack", {}, {"Origin": same_origin})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        # Reads from any origin stay plain GETs; the browser blocks the response itself.
        self.assertEqual(self.server.request("/api/health", headers={"Origin": "https://example.com"})[0], 200)

    def test_foreign_host_header_is_rejected(self):
        for host in ("evil.example", f"evil.example:{self.server.port}", "127.0.0.1.nip.io"):
            status, body, _ = self.server.request("/api/health", headers={"Host": host})
            self.assertEqual(status, 403, host)
            self.assertEqual(body, b"Forbidden host")
            self.assertEqual(self.server.request("/", headers={"Host": host})[0], 403)
        status, body, _ = self.server.request("/api/health", headers={"Host": f"localhost:{self.server.port}"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["app"], APP_ID)

    # ---- incidents -------------------------------------------------------
    def test_clear_requires_confirmation_and_live_acceleration(self):
        for payload in ({}, {"confirm": "yes"}, {"confirm": 1}, []):
            self.assertEqual(self.server.request("/api/incident/clear", payload)[0], 400, payload)
        status, body, _ = self.server.request("/api/incident/clear", {"confirm": True})
        self.assertEqual(status, 409)
        self.assertIsInstance(json.loads(body)["detail"], str)
        # Fleet contract: event IDs are global and an unknown ID is 404 (previously a silent 200).
        self.assertEqual(self.server.request("/api/events/999999/ack", {})[0], 404)
        self.assertEqual(self.server.request("/api/events/abc/ack", {})[0], 422)

    # ---- CSV export --------------------------------------------------------
    def test_csv_export_has_bom_header_and_attachment_disposition(self):
        status, body, headers = self.server.request("/api/events.csv")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/csv; charset=utf-8")
        self.assertEqual(headers.get("Content-Disposition"), 'attachment; filename="helmet-events.csv"')
        self.assertTrue(body.startswith("﻿".encode("utf-8")))
        text = body.decode("utf-8-sig")
        lines = text.splitlines()
        self.assertEqual(lines[0], "번호,발생 시각,안전모,등급,내용,상세,최대 가속도 g,인지 시각")
        events = self.server.get_json("/api/state")[1]["events"]
        self.assertEqual(len(lines) - 1, len(events))

    # ---- shutdown protection ---------------------------------------------
    def test_shutdown_is_forbidden_without_the_local_token(self):
        wrong = "x" * len(self.server.runtime()["token"])
        for headers in ({}, {"X-Local-Token": ""}, {"X-Local-Token": wrong}):
            status, body, _ = self.server.request("/api/shutdown", {}, headers)
            self.assertEqual(status, 403, headers)
            self.assertEqual(json.loads(body)["detail"], "Local launcher required")
        self.assertEqual(self.server.request("/api/shutdown", {}, method="GET")[0], 405)
        time.sleep(0.3)
        self.assertIsNone(self.server.process.poll(), "server must keep running after rejected shutdown")
        self.assertEqual(self.server.get_json("/api/health")[0], 200)
        self.assertTrue(self.server.runtime_file.exists())


@unittest.skipUnless(SERVER_DEPENDENCIES_AVAILABLE, "fastapi/uvicorn/pyserial are not installed for this interpreter")
class SettingsPersistenceAcrossRestartTests(unittest.TestCase):
    """Settings and event history must survive a token shutdown and a fresh start on the same data directory."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="helmet-itest-restart-")
        self.data_dir = Path(self.temp.name)
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.stop()
        cleanup_temp(self.temp)

    def start(self) -> ServerProcess:
        server = ServerProcess(self.data_dir).start()
        self.servers.append(server)
        return server

    def test_full_settings_save_persists_across_restart(self):
        first = self.start()
        first_pid = first.runtime()["pid"]
        values = changed_settings()
        status, body, _ = first.request("/api/settings", values)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        state = first.get_json("/api/state")[1]
        self.assertEqual(state["settings"], values)
        self.assertEqual(state["device"]["name"], values["helmet_name"])
        settings_events = [event for event in state["events"] if event["kind"] == "settings"]
        self.assertEqual(len(settings_events), 1)

        self.assertEqual(first.stop(), 0, first.log_tail())
        self.assertFalse(first.runtime_file.exists(), "runtime.json must be removed by the owning process")

        second = self.start()
        self.assertNotEqual(second.runtime()["pid"], first_pid)
        state = second.get_json("/api/state")[1]
        self.assertEqual(state["settings"], values)
        self.assertEqual(state["device"]["name"], values["helmet_name"])
        self.assertEqual([event["id"] for event in state["events"]], [event["id"] for event in settings_events])
        self.assertFalse(state["device"]["online"])
        self.assertIsNone(state["device"]["distance_mm"])
        csv_rows = second.request("/api/events.csv")[1].decode("utf-8-sig").splitlines()
        self.assertEqual(len(csv_rows), 2)
        self.assertIn(values["helmet_name"], csv_rows[1])

    def test_token_shutdown_stops_only_the_owning_process(self):
        server = self.start()
        runtime = server.runtime()
        status, body, _ = server.request("/api/shutdown", {}, {"X-Local-Token": runtime["token"]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        server.process.wait(timeout=SHUTDOWN_TIMEOUT)
        self.assertEqual(server.process.returncode, 0, server.log_tail())
        self.assertFalse(server.runtime_file.exists())
        with self.assertRaises((URLError, OSError)):
            urlopen(server.url + "/api/health", timeout=1)


if __name__ == "__main__":
    unittest.main()
