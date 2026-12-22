from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
import re
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import serial
from serial.tools import list_ports
import uvicorn

from fleet import BLUETOOTH_NAMES, PLACEMENTS, REAL_DEVICE_IDS, FleetController
from monitor import LEGACY_DEVICE_ID, RESOLUTION_ACTIONS, RESPONSE_TITLES, Monitor, Store, frame_device_id, parse_line, timestamp
from windows_serial import registered_windows_ports

ROOT = Path(__file__).resolve().parent
APP_ID = "helmet-monitor-local"
logger = logging.getLogger(APP_ID)


def ports():
    result = []
    for item in list_ports.comports():
        description = item.description or "시리얼 포트"
        identity = ((item.hwid or "") + " " + description).upper()
        bluetooth = "BTHENUM" in identity or "BLUETOOTH" in identity or "블루투스" in identity
        transport = "bluetooth" if bluetooth else "usb" if item.vid is not None else "serial"
        result.append({"port": item.device, "description": description,
                       "transport": transport, "usb": item.vid is not None,
                       "vid": item.vid, "pid": item.pid})
    by_port = {item["port"].upper(): item for item in result}
    for item in registered_windows_ports():
        existing = by_port.get(item["port"].upper())
        if existing is None:
            by_port[item["port"].upper()] = item
        elif not existing["usb"] and item["transport"] == "bluetooth":
            # Add the device name and direction without overwriting USB IDs.
            for key in ("description", "transport", "bluetooth_name", "direction"):
                if key in item:
                    existing[key] = item[key]
    return sorted(by_port.values(), key=lambda item:
                  (int(item["port"][3:]) if item["port"].upper().startswith("COM") and
                   item["port"][3:].isdigit() else 1000000, item["port"]))


def choose_port(available, previous, bluetooth_name=None, usb_guess=True, exclude=()):
    """Pick a port for one unit without ever guessing another unit's port.

    1. The port this unit used before, if it is present again.
    2. The outgoing Bluetooth port whose registered device name is this unit's own
       name (HELMET-001/HELMET-002). Unknown Bluetooth ports can belong to unrelated
       devices and are never guessed.
    3. Only for the legacy unit: a single unambiguous USB port.
    Ports in ``exclude`` are claimed by another unit and are never candidates.
    """
    blocked = {port.upper() for port in exclude if port}
    candidates = [item for item in available if item["port"].upper() not in blocked]
    if previous and previous in [item["port"] for item in candidates]:
        return previous
    if bluetooth_name:
        for item in candidates:
            if (item.get("transport") == "bluetooth" and item.get("direction") == "outgoing"
                    and item.get("bluetooth_name") == bluetooth_name):
                return item["port"]
    if not usb_guess:
        return None
    usb_ports = [item["port"] for item in candidates if item["usb"]]
    return usb_ports[0] if len(usb_ports) == 1 else None


class PortConflict(ValueError):
    """The COM port is already assigned to another real helmet."""


class PortRegistry:
    """Atomic COM port ownership shared by every SerialBridge of one server.

    A port is owned from the moment a bridge targets it (manual selection, saved-port
    restore or discovery) until that bridge releases it, so two units can never try
    to open the same Windows port.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.owners: dict[str, str] = {}

    @staticmethod
    def _key(port):
        return port.upper()

    def owner(self, port):
        with self.lock:
            return self.owners.get(self._key(port)) if port else None

    def claim(self, port, device_id):
        """Give ``port`` to ``device_id`` and drop its previous port. Raises PortConflict."""
        with self.lock:
            key = self._key(port) if port else None
            if key is not None:
                current = self.owners.get(key)
                if current not in (None, device_id):
                    raise PortConflict(f"{port}는 {current}에서 사용 중입니다. 다른 포트를 선택하세요.")
            for existing, owner in list(self.owners.items()):
                if owner == device_id and existing != key:
                    del self.owners[existing]
            if key is not None:
                self.owners[key] = device_id

    def release(self, device_id):
        with self.lock:
            for existing, owner in list(self.owners.items()):
                if owner == device_id:
                    del self.owners[existing]

    def claimed_by_others(self, device_id):
        with self.lock:
            return [port for port, owner in self.owners.items() if owner != device_id]


class TelemetryTimeout(serial.SerialException):
    pass


def port_error_message(error, port):
    if isinstance(error, TelemetryTimeout):
        return "센서 데이터가 없어 포트를 다시 연결합니다. ESP32 전원과 Bluetooth 발신 COM 포트를 확인하세요."
    code = getattr(error, "winerror", None)
    if code is None:
        # pySerial wraps ctypes.WinError() in a SerialException string.
        match = re.search(r"\[WinError\s+(\d+)\]|None,\s*(\d+)\)", str(error))
        if match:
            code = int(next(value for value in match.groups() if value is not None))
    if code == 433:
        return f"{port}의 실제 Windows 장치가 없습니다(오류 433). 노트북을 재시작하고 Windows에서 HELMET-001의 발신 COM 포트를 다시 등록하세요."
    if code in (2, 3):
        return f"{port}를 찾을 수 없습니다. Windows에 등록된 현재 발신 COM 포트를 확인하고 목록을 새로고침하세요."
    if code in (5, 32):
        return f"{port}를 사용할 수 없습니다. 다른 프로그램의 시리얼 모니터를 닫고 다시 연결하세요(Windows {code})."
    return "포트를 열 수 없습니다. ESP32 전원과 Windows Bluetooth 페어링 및 발신 COM 포트를 확인하세요."


class SerialBridge:
    def __init__(self, monitor: Monitor, registry: PortRegistry | None = None, device_id: str | None = None,
                 bluetooth_name: str | None = None, usb_guess: bool | None = None):
        self.monitor = monitor
        self.device_id = device_id or getattr(monitor, "device_id", LEGACY_DEVICE_ID)
        self.bluetooth_name = bluetooth_name or BLUETOOTH_NAMES.get(self.device_id)
        # Only the original unit may take the single unknown USB port; a second unit
        # must be restored from its own saved port or matched by its Bluetooth name.
        self.usb_guess = (self.device_id == LEGACY_DEVICE_ID) if usb_guess is None else usb_guess
        self.registry = registry or PortRegistry()
        self.lock = threading.RLock()
        self.halt = threading.Event()
        self.wake = threading.Event()
        self.desired = None
        self.selection = 0
        self.data_timeout = 6.0
        self.auto_discover = False
        self.last_discovery = 0.0
        self.handle = None
        self.foreign_id = None
        self.thread = threading.Thread(target=self.run, name=f"helmet-serial-{self.device_id}", daemon=True)

    def _candidate(self):
        """Port this unit could use now (no claim yet); None when nothing safe exists."""
        available = ports()
        previous = self.monitor.store.get("serial_port")
        return choose_port(available, previous, self.bluetooth_name, self.usb_guess,
                           exclude=self.registry.claimed_by_others(self.device_id))

    def _adopt(self, candidate):
        """Claim a discovered port atomically. The caller holds self.lock. Returns the port or None."""
        if not candidate or not self.auto_discover or self.desired is not None:
            return None
        try:
            self.registry.claim(candidate, self.device_id)
        except PortConflict:
            return None
        self.desired = candidate
        return candidate

    def start(self, auto=True):
        self.auto_discover = auto
        if auto:
            candidate = self._candidate()
            with self.lock:
                self._adopt(candidate)
        self.thread.start()

    def select(self, port):
        if port is not None and port not in [item["port"] for item in ports()]:
            raise ValueError("포트를 찾을 수 없습니다. USB 연결 또는 Windows Bluetooth 페어링을 확인하고 목록을 새로고침하세요.")
        with self.lock:
            # Atomic: a port owned by the other unit raises before anything changes here.
            self.registry.claim(port, self.device_id)
            self.auto_discover = False
            self.desired = port
            self.selection += 1
            self.foreign_id = None
            self._interrupt_read()
            self.monitor.set_link("opening" if port else "idle", port,
                                  "연결 중" if port else "연결을 해제했습니다.")
            if port:
                self.monitor.store.put("serial_port", port)
        self.wake.set()

    def current(self):
        with self.lock:
            return self.desired

    def target(self):
        with self.lock:
            return self.desired, self.selection

    def _interrupt_read(self):
        # The caller holds self.lock. Only the reader thread closes the port;
        # pySerial explicitly supports cancel_read() from another thread.
        if self.handle is not None:
            try:
                self.handle.cancel_read()
            except (AttributeError, NotImplementedError, OSError, serial.SerialException):
                pass  # The normal 0.2-second read timeout also wakes the reader.

    def run(self):
        while not self.halt.is_set():
            port, selection = self.target()
            if not port:
                if self.auto_discover and time.monotonic() - self.last_discovery > 2:
                    self.last_discovery = time.monotonic()
                    candidate = self._candidate()
                    with self.lock:
                        if self._adopt(candidate):
                            continue
                self.wake.wait(0.5)
                self.wake.clear()
                continue
            handle = None
            try:
                with self.lock:
                    if self.halt.is_set() or self.target() != (port, selection):
                        continue
                    self.monitor.set_link("opening", port, "연결 중")
                handle = serial.Serial(port=None, baudrate=115200, timeout=0.2, write_timeout=0.5)
                handle.dtr = False
                handle.rts = False
                handle.port = port
                handle.open()
                with self.lock:
                    if self.halt.is_set() or self.target() != (port, selection):
                        continue
                    self.handle = handle
                    self.foreign_id = None
                    self.monitor.set_link("connected", port, "센서 데이터 수신 대기")
                pending = bytearray()
                discard = False
                last_sample = time.monotonic()
                while not self.halt.is_set() and self.target() == (port, selection):
                    part = handle.read_until(b"\n", 8192)
                    if self.halt.is_set() or self.target() != (port, selection):
                        break
                    if not part:
                        self.monitor.tick()
                        if time.monotonic() - last_sample >= self.data_timeout:
                            raise TelemetryTimeout("No valid sensor telemetry")
                        continue
                    if not discard:
                        pending.extend(part)
                        if len(pending) > 8192:
                            pending.clear()
                            discard = True
                    if part.endswith(b"\n"):
                        if not discard:
                            text = pending.decode("utf-8", errors="replace").strip()
                            sample = parse_line(text, self.device_id)
                            if sample is not None:
                                with self.lock:
                                    if self.halt.is_set() or self.target() != (port, selection):
                                        break
                                    if self.foreign_id is not None:
                                        self.foreign_id = None
                                        self.monitor.set_link("connected", port, "센서 데이터 수신 대기")
                                    self.monitor.ingest(sample)
                                    last_sample = time.monotonic()
                            else:
                                self._note_foreign_frame(text, port, selection)
                        pending.clear()
                        discard = False
                    if time.monotonic() - last_sample >= self.data_timeout:
                        raise TelemetryTimeout("No valid sensor telemetry")
            except (serial.SerialException, OSError) as error:
                if not self.halt.is_set() and self.target() == (port, selection):
                    message = port_error_message(error, port)
                    logger.warning("Serial %s: %s", port, error)
                    self.monitor.set_link("retrying", port, message)
            except Exception:
                logger.exception("Serial reader failed")
                if not self.halt.is_set() and self.target() == (port, selection):
                    self.monitor.set_link("retrying", port, "데이터 수신 오류. 연결을 다시 시도합니다.")
            finally:
                with self.lock:
                    if self.handle is handle:
                        self.handle = None
                    if handle is not None:
                        try:
                            handle.close()
                        except (OSError, serial.SerialException, AttributeError):
                            logger.warning("Serial %s cleanup failed", port, exc_info=True)
            if not self.halt.is_set() and self.target() == (port, selection):
                self.wake.wait(2)
                self.wake.clear()

    def _note_foreign_frame(self, text, port, selection):
        """Telemetry from another helmet must never look like this unit's data.

        The sample is dropped; the link message names the other unit until valid
        frames arrive or the data timeout releases the port.
        """
        other = frame_device_id(text)
        if other is None or other == self.device_id:
            return
        with self.lock:
            if self.halt.is_set() or self.target() != (port, selection) or self.foreign_id == other:
                return
            self.foreign_id = other
            self.monitor.set_link("connected", port,
                                  f"{port}에서 {other} 안전모의 데이터가 수신됩니다. {self.device_id}({self.bluetooth_name or ''})의 발신 포트를 선택하세요.")

    def stop(self):
        self.halt.set()
        self.wake.set()
        with self.lock:
            self._interrupt_read()
        self.thread.join(timeout=3)
        self.registry.release(self.device_id)
        self.monitor.set_link("idle", None, "서버 종료")


def load_cameras(path: Path):
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("Could not read CCTV configuration: %s", path.name)
        return {}
    if not isinstance(config, dict):
        logger.warning("CCTV configuration must be an object keyed by camera ID")
        return {}
    cameras = {}
    for camera_id in {placement["camera_id"] for placement in PLACEMENTS.values()}:
        source = config.get(camera_id)
        if not isinstance(source, dict):
            continue
        url, media_type = source.get("url"), source.get("type")
        if isinstance(url, str) and media_type in ("mjpeg", "video"):
            try:
                parsed = urlparse(url)
                valid_host = re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?", parsed.netloc)
                if parsed.scheme in ("http", "https") and valid_host and parsed.port != 0:
                    cameras[camera_id] = {"url": url, "type": media_type}
                    # Optional prerecorded demonstration pair; never creates sensor incidents.
                    danger_url = source.get("danger_url")
                    if media_type == "video" and source.get("demo") is True and isinstance(danger_url, str):
                        danger = urlparse(danger_url)
                        # Both demo clips must use the same already-approved origin.
                        if danger.scheme == parsed.scheme and danger.netloc == parsed.netloc:
                            cameras[camera_id].update(demo=True, danger_url=danger_url)
                    continue
            except ValueError:
                pass
        logger.warning("Invalid CCTV source for %s", camera_id)
    return cameras


def create_app(data_dir: Path | None = None, auto_connect=True, port=8877):
    data_dir = data_dir or ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    # One SQLite file; H-001 keeps its original rows/keys, H-002 is namespaced beside it.
    store = Store(data_dir / "monitor.sqlite3")
    stores = {LEGACY_DEVICE_ID: store}
    for device_id in REAL_DEVICE_IDS:
        stores.setdefault(device_id, store.scoped(device_id))
    monitors = {device_id: Monitor(stores[device_id]) for device_id in REAL_DEVICE_IDS}
    registry = PortRegistry()
    bridges = {device_id: SerialBridge(monitors[device_id], registry) for device_id in REAL_DEVICE_IDS}
    fleet = FleetController(monitors, bridges, cameras=load_cameras(data_dir / "cameras.json"))
    camera_origins = {"mjpeg": set(), "video": set()}
    for source in fleet.cameras.values():
        url = urlparse(source["url"])
        camera_origins[source["type"]].add(f"{url.scheme}://{url.netloc}")
    image_sources = " ".join(["'self'", "data:", *sorted(camera_origins["mjpeg"])])
    media_sources = " ".join(["'self'", *sorted(camera_origins["video"])])
    content_security_policy = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        f"img-src {image_sources}; media-src {media_sources}; connect-src 'self'; frame-ancestors 'none'"
    )
    monitor = monitors[LEGACY_DEVICE_ID]  # Legacy aliases: the pre-fleet API is H-001.
    bridge = bridges[LEGACY_DEVICE_ID]
    token = secrets.token_urlsafe(32)
    runtime_file = data_dir / "runtime.json"

    @asynccontextmanager
    async def lifespan(app):
        runtime_file.write_text(json.dumps({"app": APP_ID, "pid": os.getpid(), "port": port,
                                           "token": token, "started_at": timestamp()}), encoding="utf-8")
        # H-001 starts first so an unambiguous USB port can only ever be taken by it.
        for item in bridges.values():
            item.start(auto_connect)
        try:
            yield
        finally:
            for item in bridges.values():
                item.stop()
            try:
                current = json.loads(runtime_file.read_text(encoding="utf-8"))
                if current.get("token") == token:
                    runtime_file.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
            store.close()

    app = FastAPI(title="안전모 관제", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.monitor = monitor
    app.state.bridge = bridge
    app.state.monitors = monitors
    app.state.bridges = bridges
    app.state.stores = stores
    app.state.fleet = fleet
    app.state.port_registry = registry
    app.state.shutdown_callback = None
    app.state.stopping = False

    def real_device(device_id: str):
        """Resolve a mutable real unit: 404 unknown, 409 fixed demonstration entries."""
        if device_id in monitors:
            return monitors[device_id], bridges[device_id]
        if fleet.is_fixed(device_id):
            raise HTTPException(409, f"{device_id}는 시연 고정 항목이라 제어할 수 없습니다.")
        raise HTTPException(404, f"{device_id} 안전모를 찾을 수 없습니다.")

    async def do_connect(request: Request, target: SerialBridge):
        try:
            body = await request.json()
            selected = body.get("port") if isinstance(body, dict) else None
            if not isinstance(selected, str) or len(selected) > 100:
                raise ValueError("COM 포트를 선택하세요.")
            target.select(selected)
        except PortConflict as error:
            raise HTTPException(409, str(error))
        except (ValueError, TypeError) as error:
            raise HTTPException(400, str(error))
        return {"ok": True}

    async def do_settings(request: Request, target: Monitor):
        try:
            target.update_settings(await request.json())
        except (ValueError, TypeError) as error:
            raise HTTPException(400, str(error))
        return {"ok": True}

    async def do_clear(request: Request, target: Monitor):
        body = await request.json()
        if not isinstance(body, dict) or body.get("confirm") is not True:
            raise HTTPException(400, "현장 확인 후 해제하세요.")
        try:
            target.clear_incident()
        except ValueError as error:
            raise HTTPException(409, str(error))
        return {"ok": True}

    def sse(request: Request, producer):
        async def generate():
            while not app.state.stopping and not await request.is_disconnected():
                yield "data: " + json.dumps(producer(), ensure_ascii=False, allow_nan=False) + "\n\n"
                await asyncio.sleep(0.25)
        return StreamingResponse(generate(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    def csv_response(text: str, filename: str):
        return Response(text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.middleware("http")
    async def local_access(request: Request, call_next):
        if request.url.hostname not in ("127.0.0.1", "localhost", "testserver"):
            return Response("Forbidden host", status_code=403)
        # Keep local control endpoints unavailable to cross-origin web pages.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin:
                parsed = urlparse(origin)
                if parsed.hostname not in ("127.0.0.1", "localhost", "testserver") or parsed.netloc != request.headers.get("host"):
                    return Response("Forbidden origin", status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = content_security_policy
        return response

    @app.get("/api/health")
    def health():
        return {"app": APP_ID, "version": 1, "status": "running"}

    @app.get("/api/ports")
    def get_ports():
        listed = ports()
        for item in listed:
            item["in_use_by"] = registry.owner(item["port"])
        return {"ports": listed}

    # ---- fleet (24 entries: 2 real units + 22 fixed demonstration states) ----
    @app.get("/api/fleet")
    def get_fleet():
        return fleet.snapshot()

    @app.get("/api/fleet/stream")
    async def fleet_stream(request: Request):
        return sse(request, fleet.snapshot)

    @app.get("/api/fleet/events.csv")
    def export_fleet_events():
        return csv_response(fleet.csv(), "helmet-fleet-events.csv")

    @app.get("/api/devices/{device_id}/state")
    def get_device_state(device_id: str):
        entry = fleet.entry(device_id)
        if entry is None:
            raise HTTPException(404, f"{device_id} 안전모를 찾을 수 없습니다.")
        return {"server_at": timestamp(), **entry}

    @app.post("/api/devices/{device_id}/connect")
    async def device_connect(device_id: str, request: Request):
        return await do_connect(request, real_device(device_id)[1])

    @app.post("/api/devices/{device_id}/disconnect")
    def device_disconnect(device_id: str):
        real_device(device_id)[1].select(None)
        return {"ok": True}

    @app.post("/api/devices/{device_id}/settings")
    async def device_settings(device_id: str, request: Request):
        return await do_settings(request, real_device(device_id)[0])

    @app.post("/api/devices/{device_id}/incident/ack")
    def device_acknowledge(device_id: str):
        real_device(device_id)[0].acknowledge_incident()
        return {"ok": True}

    @app.post("/api/devices/{device_id}/incident/clear")
    async def device_clear(device_id: str, request: Request):
        return await do_clear(request, real_device(device_id)[0])

    @app.get("/api/devices/{device_id}/incidents/{incident_id}/events")
    def incident_events(device_id: str, incident_id: str):
        owner = real_device(device_id)[0]
        if not 1 <= len(incident_id) <= 128:
            raise HTTPException(400, "사고 번호가 올바르지 않습니다.")
        return {"events": [{**row, "device_name": owner.settings.helmet_name}
                           for row in owner.store.incident_events(incident_id)]}

    @app.get("/api/events/{event_id}")
    def event_detail(event_id: int):
        row = store.find_event(event_id)
        if not row or row["device_id"] not in monitors:
            raise HTTPException(404, "이벤트를 찾을 수 없습니다.")
        owner = monitors[row["device_id"]]
        return {
            **row, "device_name": owner.settings.helmet_name,
            "responses": owner.store.incident_responses(row["incident_id"]) if row["incident_id"] else [],
        }

    @app.post("/api/devices/{device_id}/incident/response")
    async def record_danger_response(device_id: str, request: Request):
        target = real_device(device_id)[0]
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "조치 내용을 확인하세요.")
        if not isinstance(body, dict) or type(body.get("event_id")) is not int or body.get("confirm") is not True:
            raise HTTPException(400, "위험 이벤트와 조치를 확인하세요.")
        event_id, action, reason = body["event_id"], body.get("action"), body.get("reason", "")
        if not isinstance(action, str) or action not in RESPONSE_TITLES or not isinstance(reason, str):
            raise HTTPException(400, "유효한 조치를 선택하세요.")
        reason = reason.strip()
        if len(reason) > 500 or action in RESOLUTION_ACTIONS and not reason:
            raise HTTPException(400, "해결 사유를 1~500자로 입력하세요.")
        row = store.find_event(event_id) if 0 < event_id < 2**63 else None
        if not row or row["device_id"] != device_id or row["severity"] != "danger" or not row["incident_id"]:
            raise HTTPException(404, "해당 안전모의 위험 이벤트를 찾을 수 없습니다.")
        try:
            return {"ok": True, "response": target.respond_to_danger(row, action, reason)}
        except ValueError as error:
            raise HTTPException(409, str(error))

    @app.post("/api/events/{event_id}/ack")
    def acknowledge_event(event_id: int):
        # Event IDs are global; the owning unit's store acknowledges the row.
        row = store.find_event(event_id)
        if row is None or row["device_id"] not in stores:
            raise HTTPException(404, "이벤트를 찾을 수 없습니다.")
        stores[row["device_id"]].acknowledge(event_id=event_id)
        return {"ok": True}

    # ---- legacy single-helmet API: aliases for H-001 ----
    @app.get("/api/state")
    def get_state():
        return monitor.snapshot()

    @app.get("/api/stream")
    async def stream(request: Request):
        return sse(request, monitor.snapshot)

    @app.post("/api/connect")
    async def connect(request: Request):
        return await do_connect(request, bridge)

    @app.post("/api/disconnect")
    def disconnect():
        bridge.select(None)
        return {"ok": True}

    @app.post("/api/settings")
    async def settings(request: Request):
        return await do_settings(request, monitor)

    @app.post("/api/incident/ack")
    def acknowledge():
        monitor.acknowledge_incident()
        return {"ok": True}

    @app.post("/api/incident/clear")
    async def clear(request: Request):
        return await do_clear(request, monitor)

    @app.get("/api/events.csv")
    def export_events():
        return csv_response(monitor.csv(), "helmet-events.csv")

    @app.post("/api/shutdown")
    def shutdown(request: Request):
        if not secrets.compare_digest(request.headers.get("X-Local-Token", ""), token):
            raise HTTPException(403, "Local launcher required")
        app.state.stopping = True
        if app.state.shutdown_callback:
            app.state.shutdown_callback()
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(ROOT / "web" / "index.html")

    app.mount("/assets", StaticFiles(directory=ROOT / "web"), name="assets")
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--no-auto-connect", action="store_true")
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args()
    app = create_app(args.data_dir, not args.no_auto_connect, args.port)
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, access_log=False, log_level="info", timeout_graceful_shutdown=4)
    server = uvicorn.Server(config)
    app.state.shutdown_callback = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
