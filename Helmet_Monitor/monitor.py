"""Serial telemetry parsing and the helmet state machine. No web or serial side effects."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
import csv
import io
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

KST = timezone(timedelta(hours=9))
LEGACY_DEVICE_ID = "H-001"  # Rows and kv keys written before the fleet schema belong to this unit.
RESPONSE_TITLES = {
    "false_alarm": "이상 없음 · 해결 완료",
    "medical_requested": "의무대 대응 중",
    "reported_119": "119 신고 완료",
    "response_closed": "현장 대응 종료 · 해결 완료",
}
RESOLUTION_ACTIONS = {"false_alarm", "response_closed"}


def timestamp() -> str:
    return datetime.now(KST).isoformat(timespec="milliseconds")


def default_helmet_name(device_id: str) -> str:
    digits = device_id.rsplit("-", 1)[-1]
    return f"{int(digits)}번 안전모" if digits.isdigit() else f"{device_id} 안전모"


def default_settings(device_id: str = LEGACY_DEVICE_ID) -> dict:
    return asdict(Settings(helmet_name=default_helmet_name(device_id)))


@dataclass(frozen=True)
class Settings:
    helmet_name: str = "1번 안전모"
    wear_min_mm: float = 40.0
    wear_on_max_mm: float = 100.0
    wear_off_min_mm: float = 150.0
    wear_confirm_seconds: float = 1.0
    impact_g: float = 6.0
    still_delta_g: float = 0.08
    still_seconds: float = 10.0
    settle_seconds: float = 2.0
    stale_seconds: float = 3.0

    @classmethod
    def validate(cls, values: dict) -> "Settings":
        names = {field.name for field in fields(cls)}
        if not isinstance(values, dict) or set(values) != names:
            raise ValueError("설정 항목이 올바르지 않습니다.")
        name = values["helmet_name"]
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 30:
            raise ValueError("안전모 이름은 1~30자로 입력하세요.")
        normalized = {"helmet_name": name.strip()}
        limits = {
            "wear_min_mm": (1, 500), "wear_on_max_mm": (2, 1500),
            "wear_off_min_mm": (3, 2000), "wear_confirm_seconds": (0.2, 5),
            "impact_g": (1.5, 16), "still_delta_g": (0.01, 1),
            "still_seconds": (3, 120), "settle_seconds": (0.5, 10),
            "stale_seconds": (1, 10),
        }
        for key, (minimum, maximum) in limits.items():
            value = values[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("기준값은 숫자로 입력하세요.")
            if not math.isfinite(value) or not minimum <= value <= maximum:
                raise ValueError(f"{key}: {minimum}~{maximum} 범위로 입력하세요.")
            normalized[key] = float(value)
        if not normalized["wear_min_mm"] < normalized["wear_on_max_mm"] < normalized["wear_off_min_mm"]:
            raise ValueError("거리 기준은 최소 거리 < 착용 상한 < 미착용 하한 순서여야 합니다.")
        return cls(**normalized)


@dataclass(frozen=True)
class Sample:
    protocol: str
    distance_mm: float | None
    ax_g: float | None
    ay_g: float | None
    az_g: float | None
    peak_g: float | None = None
    motion_g: float | None = None
    distance_status: int | None = None
    boot_id: str | None = None
    seq: int | None = None
    uptime_ms: int | None = None
    gap: bool = False
    saturated: bool = False

    @property
    def accel_valid(self) -> bool:
        return all(value is not None for value in (self.ax_g, self.ay_g, self.az_g))


def csv_safe(value):
    """Neutralise spreadsheet formula injection for exported text cells."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def finite(value, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and low <= value <= high else None


def frame_device_id(line: str) -> str | None:
    """Return the helmet_id claimed by a JSON telemetry frame, or None for anything else."""
    if len(line) > 8192 or not line.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("type") != "telemetry":
        return None
    helmet = data.get("helmet_id")
    return helmet if isinstance(helmet, str) and 0 < len(helmet) <= 32 else None


def parse_line(line: str, device_id: str = LEGACY_DEVICE_ID) -> Sample | None:
    """Accept our JSON telemetry and the existing Sensor_Monitor_Test text lines.

    JSON frames are only accepted when their helmet_id equals ``device_id``; a frame
    from any other unit never becomes a sample. The identity-less legacy text format
    predates the fleet and stays bound to the original unit only.
    """
    if len(line) > 8192:
        return None
    if line.lstrip().startswith("{"):
        try:
            data = json.loads(line)
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict) or data.get("type") != "telemetry" or data.get("v") != 1:
            return None
        if data.get("helmet_id") != device_id:
            return None
        axes = [finite(data.get(key), -64, 64) for key in ("ax_g", "ay_g", "az_g")]
        if data.get("accel_valid") is not True:
            axes = [None, None, None]
        distance = finite(data.get("distance_mm"), 0, 3000) if data.get("distance_valid") is True else None
        boot = data.get("boot_id")
        seq = data.get("seq")
        uptime = data.get("uptime_ms")
        return Sample(
            "json", distance, *axes,
            peak_g=finite(data.get("peak_g"), 0, 112),
            motion_g=finite(data.get("motion_g"), 0, 224),
            distance_status=int(data["distance_status"]) if type(data.get("distance_status")) is int else None,
            boot_id=boot if isinstance(boot, str) and len(boot) <= 64 else None,
            seq=seq if type(seq) is int and 0 <= seq <= 0xFFFFFFFF else None,
            uptime_ms=uptime if type(uptime) is int and 0 <= uptime <= 0xFFFFFFFF else None,
            gap=data.get("accel_gap") is True,
            saturated=data.get("saturated") is True,
        )
    if device_id != LEGACY_DEVICE_ID:
        return None
    if not line.startswith("t=") or "Distance=" not in line or " | " not in line:
        return None
    number = r"([-+]?\d+(?:\.\d+)?)"
    distance_match = re.search(r"Distance=" + number + r" mm", line)
    axes = []
    for axis in "xyz":
        match = re.search(r"A" + axis + "=" + number + r" g", line)
        axes.append(finite(float(match.group(1)), -64, 64) if match else None)
    distance = finite(float(distance_match.group(1)), 0, 3000) if distance_match else None
    return Sample("legacy", distance, *axes)


class Store:
    """One SQLite file shared by every real helmet.

    A Store is scoped to one ``device_id``. The legacy unit (H-001) keeps the original
    unprefixed kv keys (``settings``/``incident``/``serial_port``) and its old event rows,
    so an existing database keeps working unchanged. Other units prefix their kv keys
    (``H-002:settings``) and tag their event rows. ``scoped()`` opens a second view on
    the same connection and lock so the two units never race on the file.
    """

    def __init__(self, path: Path | None, device_id: str = LEGACY_DEVICE_ID, _shared: "Store | None" = None):
        self.device_id = device_id
        if _shared is not None:
            self.lock = _shared.lock
            self.db = _shared.db
            self._owner = False
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._owner = True
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
                kind TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL,
                detail TEXT NOT NULL, incident_id TEXT, peak_g REAL, acknowledged_at TEXT
            );
        """)
        self._migrate()
        self.db.commit()

    def _migrate(self):
        # Additive only: pre-fleet rows have no device column and all belong to H-001.
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(events)")}
        if "device_id" not in columns:
            self.db.execute(f"ALTER TABLE events ADD COLUMN device_id TEXT NOT NULL DEFAULT '{LEGACY_DEVICE_ID}'")
        self.db.execute("CREATE INDEX IF NOT EXISTS events_device_id ON events(device_id, id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS events_incident ON events(device_id, incident_id, id)")

    def scoped(self, device_id: str) -> "Store":
        return Store(None, device_id, _shared=self)

    def key(self, name: str) -> str:
        return name if self.device_id == LEGACY_DEVICE_ID else f"{self.device_id}:{name}"

    def get(self, key: str, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM kv WHERE key=?", (self.key(key),)).fetchone()
            return json.loads(row[0]) if row else default

    def put(self, key: str, value):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (self.key(key), json.dumps(value, ensure_ascii=False)))
            self.db.commit()

    def event(self, kind: str, severity: str, title: str, detail: str = "", incident_id=None, peak_g=None):
        with self.lock:
            cursor = self.db.execute(
                "INSERT INTO events (created_at,kind,severity,title,detail,incident_id,peak_g,device_id) VALUES (?,?,?,?,?,?,?,?)",
                (timestamp(), kind, severity, title, detail, incident_id, peak_g, self.device_id),
            )
            self.db.commit()
            return cursor.lastrowid

    def events(self, limit=200):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM events WHERE device_id=? ORDER BY id DESC LIMIT ?", (self.device_id, limit))]

    def incident_events(self, incident_id, limit=1000):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM events WHERE device_id=? AND incident_id=? ORDER BY id DESC LIMIT ?",
                (self.device_id, incident_id, limit))]

    def all_events(self, limit=200, device_ids=None):
        """Latest rows across units (global event IDs); optionally restricted to ``device_ids``."""
        with self.lock:
            if device_ids is None:
                rows = self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
            else:
                ids = list(device_ids)
                if not ids:
                    return []
                rows = self.db.execute(
                    f"SELECT * FROM events WHERE device_id IN ({','.join('?' * len(ids))}) ORDER BY id DESC LIMIT ?",
                    (*ids, limit))
            return [dict(row) for row in rows]

    def find_event(self, event_id: int):
        with self.lock:
            row = self.db.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
            return dict(row) if row else None

    def danger_event(self, incident_id: str):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM events WHERE device_id=? AND incident_id=? AND severity='danger' ORDER BY id LIMIT 1",
                (self.device_id, incident_id),
            ).fetchone()
            return dict(row) if row else None

    def incident_responses(self, incident_id: str):
        with self.lock:
            return [dict(row) for row in self.db.execute(
                "SELECT * FROM events WHERE device_id=? AND incident_id=? AND kind IN (?,?,?,?) ORDER BY id",
                (self.device_id, incident_id, *RESPONSE_TITLES),
            )]

    def record_response(self, incident_id: str, action: str, reason: str, incident: dict | None):
        created_at = timestamp()
        with self.lock, self.db:
            self.db.execute(
                "UPDATE events SET acknowledged_at=? WHERE device_id=? AND incident_id=? AND acknowledged_at IS NULL",
                (created_at, self.device_id, incident_id),
            )
            cursor = self.db.execute(
                "INSERT INTO events (created_at,kind,severity,title,detail,incident_id,device_id) VALUES (?,?,?,?,?,?,?)",
                (created_at, action, "info", RESPONSE_TITLES[action], reason, incident_id, self.device_id),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO kv VALUES (?,?)",
                (self.key("incident"), json.dumps(incident, ensure_ascii=False)),
            )
            return self.find_event(cursor.lastrowid)

    def acknowledge(self, event_id=None, incident_id=None):
        # Scoped to this unit: another unit's rows are never touched, even by a global event ID.
        with self.lock:
            if incident_id:
                self.db.execute("UPDATE events SET acknowledged_at=? WHERE incident_id=? AND device_id=? AND acknowledged_at IS NULL",
                                (timestamp(), incident_id, self.device_id))
            else:
                self.db.execute("UPDATE events SET acknowledged_at=? WHERE id=? AND device_id=? AND acknowledged_at IS NULL",
                                (timestamp(), event_id, self.device_id))
            self.db.commit()

    def close(self):
        with self.lock:
            if self._owner:
                self.db.close()


class Monitor:
    def __init__(self, store: Store, clock=time.monotonic, device_id: str | None = None):
        self.store = store
        self.clock = clock
        self.device_id = device_id or store.device_id
        self.lock = threading.RLock()
        saved = store.get("settings", default_settings(self.device_id))
        self.settings = Settings.validate(saved)
        self.incident = store.get("incident")
        self.connection = {"state": "idle", "port": None, "message": "COM 포트를 선택하세요."}
        self.latest: Sample | None = None
        self.last_packet: float | None = None
        self.last_at: str | None = None
        self.last_accel: float | None = None
        self.previous_vector = None
        self.wear = "unknown"
        self.candidate = None
        self.candidate_since = None
        self.movement = "unknown"
        self.quiet_since = None
        self.quiet_vector = None
        self.settle_until = 0.0
        self.last_impact = -float("inf")
        self.was_above_impact = False
        self.stream_live = False
        self.ever_connected = False
        self.history = deque(maxlen=600)
        self.highest_session_g = None
        self.observation_until = None
        self.moving_since = None

    def set_link(self, state: str, port: str | None, message: str):
        with self.lock:
            self.connection = {"state": state, "port": port, "message": message}
            if state in ("idle", "opening", "error", "retrying"):
                self._lose_continuity()

    def _lose_continuity(self):
        if self.stream_live:
            self.store.event("offline", "warning", "데이터 수신 중단", self.connection.get("port") or "")
        self.stream_live = False
        self._reset_sensor_state()

    def _reset_sensor_state(self, preserve_wear=False):
        self.moving_since = None
        self.moving_last_at = None
        self.moving_evidence = 0.0
        self.previous_vector = None
        self.last_accel = None
        self.quiet_since = None
        self.quiet_vector = None
        self.candidate = None
        self.candidate_since = None
        if not preserve_wear:
            self.wear = "unknown"
        self.movement = "unknown"

    def tick(self):
        now = self.clock()
        with self.lock:
            if self.observation_until is not None and now >= self.observation_until:
                self._end_observation("관찰 시간 종료")
            if self.last_packet is not None and now - self.last_packet > self.settings.stale_seconds:
                self._lose_continuity()
            if self.last_accel is not None and now - self.last_accel > 0.75:
                self.quiet_since = None
                self.quiet_vector = None
                self.movement = "unknown"

    def ingest(self, sample: Sample):
        now = self.clock()
        with self.lock:
            old = self.latest
            if old and ((sample.boot_id and old.boot_id and sample.boot_id != old.boot_id) or
                        (sample.seq is not None and old.seq is not None and sample.seq <= old.seq)):
                self._lose_continuity()
                self.store.event("reboot", "info", "안전모 장치 재시작")
            elif old and sample.seq is not None and old.seq is not None and sample.seq != old.seq + 1:
                # Bluetooth can drop/replace frames during congestion. Missing
                # intervals cannot count as continuous post-impact stillness.
                # Preserve a recent wearing decision only across a short transport gap.
                # Motion continuity must still restart; reboot/link loss clears wearing.
                self._reset_sensor_state(preserve_wear=(self.stream_live and self.last_packet is not None
                                                       and now - self.last_packet <= 0.75))
            if self.last_packet is not None and now - self.last_packet > self.settings.stale_seconds:
                self._lose_continuity()
            if not self.stream_live:
                self.store.event("online", "info", "센서 연결 복구" if self.ever_connected else "센서 연결", self.connection.get("port") or "")
                self.ever_connected = True
            self.stream_live = True
            self.latest = sample
            self.last_packet = now
            self.last_at = timestamp()
            self._update_wear(sample.distance_mm, now)
            magnitude = None
            peak = None
            motion = None
            if sample.accel_valid:
                vector = (sample.ax_g, sample.ay_g, sample.az_g)
                magnitude = math.sqrt(sum(value * value for value in vector))
                peak = max(magnitude, sample.peak_g or 0)
                continuous = not sample.gap and self.last_accel is not None and now - self.last_accel <= 0.75
                motion = None if sample.gap else sample.motion_g
                if motion is None and continuous and self.previous_vector is not None:
                    motion = math.sqrt(sum((a - b) ** 2 for a, b in zip(vector, self.previous_vector)))
                if not continuous:
                    self.moving_since = self.moving_last_at = None
                    self.moving_evidence = 0.0
                    self.quiet_since = None
                    self.quiet_vector = None
                if self.quiet_vector is not None and motion is not None:
                    motion = max(motion, math.sqrt(sum((a - b) ** 2 for a, b in zip(vector, self.quiet_vector))))
                self.previous_vector = vector
                self.last_accel = now
                self.highest_session_g = max(self.highest_session_g or 0, peak)
                if old and sample.seq is not None and old.seq is not None and sample.seq != old.seq + 1:
                    # First received sample after a gap cannot start a continuous timer.
                    motion = None
                self._update_incident(peak, motion, now, vector, magnitude)
            else:
                self.moving_since = self.moving_last_at = None
                self.moving_evidence = 0.0
                self.last_accel = None
                self.previous_vector = None
                self.quiet_since = None
                self.quiet_vector = None
                self.movement = "unknown"
                self.was_above_impact = False
            self.history.append({"at": time.time() * 1000, "distance_cm": None if sample.distance_mm is None else sample.distance_mm / 10,
                                 "total_g": magnitude, "peak_g": peak,
                                 "ax_g": sample.ax_g if sample.accel_valid else None,
                                 "ay_g": sample.ay_g if sample.accel_valid else None,
                                 "az_g": sample.az_g if sample.accel_valid else None})

    def _update_wear(self, distance, now):
        s = self.settings
        if distance is None or distance < s.wear_min_mm:
            self.wear, self.candidate, self.candidate_since = "unknown", None, None
            return
        target = "worn" if distance <= s.wear_on_max_mm else ("unworn" if distance >= s.wear_off_min_mm else None)
        if target is None or target == self.wear:
            self.candidate = self.candidate_since = None
            return
        if target != self.candidate:
            self.candidate, self.candidate_since = target, now
        elif now - self.candidate_since >= s.wear_confirm_seconds:
            self.wear = target
            self.candidate = self.candidate_since = None
            self.store.event("wear", "info" if target == "worn" else "warning", "착용 확인" if target == "worn" else "미착용 확인", f"거리 {distance / 10:.1f} cm")

    def _end_observation(self, reason):
        self.observation_until = None
        self.moving_since = None
        self.moving_last_at = None
        self.moving_evidence = 0.0
        self.quiet_since = self.quiet_vector = None
        if self.incident and not self.incident["critical"]:
            self.incident["observation"] = reason
            self.store.put("incident", self.incident)
            self.store.event("observation_end", "warning", reason,
                             "충격 기록 유지 · 담당자 확인 필요", self.incident["id"])

    def _update_incident(self, peak, motion, now, vector, magnitude):
        s = self.settings
        above = peak >= s.impact_g
        if self.wear == "worn" and above and not self.was_above_impact and now - self.last_impact >= 0.75:
            self.last_impact = now
            self.settle_until = now + s.settle_seconds
            self.quiet_since = None
            self.quiet_vector = None
            # A later impact after observation ends starts a fresh incident.
            if self.incident is None or (not self.incident["critical"] and self.observation_until is None):
                self.incident = {"id": uuid.uuid4().hex, "created_at": timestamp(), "peak_g": peak,
                                 "critical": False, "acknowledged": False}
            else:
                self.incident["peak_g"] = max(self.incident["peak_g"], peak)
                self.incident["acknowledged"] = False
            if not self.incident["critical"]:
                self.observation_until = now + max(60.0, s.settle_seconds + s.still_seconds * 2)
                self.moving_since = self.moving_last_at = None
                self.moving_evidence = 0.0
                self.incident["observation"] = "관찰 중"
            self.store.event("impact", "warning", "충격 발생", f"최대 {peak:.2f} g", self.incident["id"], peak)
            self.store.put("incident", self.incident)
        self.was_above_impact = above
        if self.incident and peak > self.incident["peak_g"]:
            self.incident["peak_g"] = peak
            self.store.put("incident", self.incident)
        if motion is None:
            self.moving_since = self.moving_last_at = None
            self.moving_evidence = 0.0
            self.movement = "unknown"
            self.quiet_since = None
            self.quiet_vector = None
            return
        # Gravity is included. Near-zero/free-fall and excessive acceleration
        # are not a stationary helmet. The quiet anchor also catches slow drift.
        moving = motion > s.still_delta_g or above or not 0.5 <= magnitude <= 1.5
        self.movement = "moving" if moving else "still"
        if not self.incident or self.incident["critical"]:
            self.quiet_since = None
            self.quiet_vector = None
            return
        if self.observation_until is None:
            self.quiet_since = self.quiet_vector = None
            return
        if now >= self.observation_until:
            self._end_observation("관찰 시간 종료")
            return
        # Hand movement naturally has brief still samples. Require 5 seconds of
        # recovery with at least 3 seconds of measured motion and no still gap
        # longer than 1 second. Link/sampling gaps reset this evidence above.
        recovery_motion = moving and not above and now >= self.settle_until and 0.5 <= magnitude <= 1.5
        if recovery_motion:
            if self.moving_since is None:
                self.moving_since = now
                self.moving_evidence = 0.0
            if self.moving_last_at is not None:
                self.moving_evidence += min(0.25, now - self.moving_last_at)
            self.moving_last_at = now
            if now - self.moving_since >= 5.0 and self.moving_evidence >= 3.0:
                self._end_observation("지속 움직임 확인 · 관찰 종료")
                return
        elif now < self.settle_until or above or (self.moving_last_at is not None and now - self.moving_last_at > 1.0):
            self.moving_since = self.moving_last_at = None
            self.moving_evidence = 0.0
        if moving or now < self.settle_until:
            self.quiet_since = None
            self.quiet_vector = None
            return
        if self.quiet_since is None:
            self.quiet_since = now
            self.quiet_vector = vector
        if now - self.quiet_since >= s.still_seconds and not self.incident["critical"]:
            self.incident["critical"] = True
            self.observation_until = None
            self.moving_since = None
            self.incident["acknowledged"] = False
            self.store.event("immobility", "danger", "충격 후 움직임 없음", f"연속 {s.still_seconds:g}초 정지 감지", self.incident["id"], self.incident["peak_g"])
            self.store.put("incident", self.incident)

    def update_settings(self, values: dict):
        settings = Settings.validate(values)
        with self.lock:
            if self.observation_until is not None:
                self._end_observation("판정 기준 변경 · 관찰 종료")
            self.settings = settings
            self.store.put("settings", asdict(settings))
            self.wear = "unknown"
            self.candidate = self.candidate_since = None
            self.quiet_since = None
            self.quiet_vector = None
            self.was_above_impact = False
            self.settle_until = self.clock() + settings.settle_seconds
            self.store.event("settings", "info", "판정 기준 변경")

    def acknowledge_incident(self):
        with self.lock:
            if self.incident:
                self.incident["acknowledged"] = True
                self.store.acknowledge(incident_id=self.incident["id"])
                self.store.put("incident", self.incident)

    def clear_incident(self):
        self.tick()
        with self.lock:
            if not self.stream_live or self.latest is None or not self.latest.accel_valid or self.movement == "unknown":
                raise ValueError("가속도 데이터가 정상 수신되는 상태에서 해제하세요.")
            current_total = math.sqrt(self.latest.ax_g ** 2 + self.latest.ay_g ** 2 + self.latest.az_g ** 2)
            if self.latest.gap or max(current_total, self.latest.peak_g or 0) >= self.settings.impact_g:
                raise ValueError("충격 또는 데이터 수집 공백이 감지되고 있습니다. 정상 수신 상태를 확인하세요.")
            if self.incident:
                self.store.acknowledge(incident_id=self.incident["id"])
                self.store.event("clear", "info", "관리자 상황 해제", incident_id=self.incident["id"])
                self.incident = None
                self.observation_until = self.moving_since = None
                self.quiet_since = None
                self.quiet_vector = None
                self.store.put("incident", None)

    def respond_to_danger(self, event: dict, action: str, reason: str):
        incident_id = event["incident_id"]
        with self.lock:
            responses = self.store.incident_responses(incident_id)
            previous = next((row for row in responses if row["kind"] == action), None)
            if previous:
                return previous
            incident = self.incident
            if not incident or not incident["critical"] or incident["id"] != incident_id:
                raise ValueError("이미 해제되었거나 다른 위험으로 바뀌었습니다. 현재 경고를 확인하세요.")
            if action == "response_closed" and not responses:
                raise ValueError("의무대 또는 119 대응을 기록한 뒤 종료하세요.")
            updated = None if action in RESOLUTION_ACTIONS else {**incident, "acknowledged": True}
            response = self.store.record_response(incident_id, action, reason, updated)
            self.incident = updated
            if updated is None:
                self.observation_until = self.moving_since = None
                self.quiet_since = None
                self.quiet_vector = None
            return response

    def snapshot(self):
        self.tick()
        with self.lock:
            sample = self.latest
            live = self.stream_live
            valid_accel = live and sample is not None and sample.accel_valid and self.last_accel is not None and self.clock() - self.last_accel <= 0.75
            valid_distance = live and sample is not None and sample.distance_mm is not None
            quiet = 0 if self.quiet_since is None else max(0, self.clock() - self.quiet_since)
            incident = dict(self.incident) if self.incident else None
            if incident and not incident["critical"] and self.observation_until is None:
                incident["observation"] = incident.get("observation") if incident.get("observation") not in (None, "관찰 중") else "관찰 중단 · 담당자 확인 필요"
            if incident and incident["critical"]:
                incident["danger_event"] = self.store.danger_event(incident["id"])
                incident["responses"] = self.store.incident_responses(incident["id"])
            severity = "danger" if incident and incident["critical"] else (
                "warning" if incident else ("offline" if not live else (
                    "warning" if self.wear == "unworn" else ("normal" if self.wear == "worn" and valid_accel else "unknown"))))
            name = self.settings.helmet_name
            return {
                "server_at": timestamp(), "settings": asdict(self.settings),
                "connection": dict(self.connection),
                "device": {
                    "id": self.device_id, "name": name, "online": live,
                    "wear": self.wear, "severity": severity, "movement": self.movement,
                    "distance_mm": sample.distance_mm if valid_distance else None,
                    "distance_status": sample.distance_status if sample else None,
                    "accel_valid": valid_accel, "distance_valid": valid_distance,
                    "ax_g": sample.ax_g if valid_accel else None, "ay_g": sample.ay_g if valid_accel else None,
                    "az_g": sample.az_g if valid_accel else None,
                    "total_g": math.sqrt(sample.ax_g ** 2 + sample.ay_g ** 2 + sample.az_g ** 2) if valid_accel else None,
                    "peak_g": (sample.peak_g if sample.peak_g is not None else math.sqrt(sample.ax_g ** 2 + sample.ay_g ** 2 + sample.az_g ** 2)) if valid_accel else None,
                    "session_peak_g": self.highest_session_g,
                    "saturated": sample.saturated if sample and live else False,
                    "accel_gap": sample.gap if sample and live else False,
                    "protocol": sample.protocol if sample else None,
                    "quiet_seconds": quiet, "incident": incident, "last_at": self.last_at,
                    "age_seconds": None if self.last_packet is None else max(0, self.clock() - self.last_packet),
                },
                "history": list(self.history),
                "events": [{**event, "device_name": name} for event in self.store.events(100)],
            }

    def csv(self):
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(["번호", "발생 시각", "안전모", "등급", "내용", "상세", "최대 가속도 g", "인지 시각"])
        with self.lock:
            for event in self.store.events(10000):
                writer.writerow([csv_safe(value) for value in (event["id"], event["created_at"], self.settings.helmet_name,
                                 event["severity"], event["title"], event["detail"], event["peak_g"], event["acknowledged_at"])])
        return "\ufeff" + out.getvalue()
