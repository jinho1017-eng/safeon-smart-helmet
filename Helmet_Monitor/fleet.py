"""Fleet metadata and snapshot composition for the 3-floor site view.

Two helmets (H-001, H-002) are real units with their own Monitor/SerialBridge.
H-003..H-024 are fixed demonstration entries: manual placement only, no sensor
history, no events, no timestamps and no fabricated telemetry. Placement here is
hand-authored metadata, not GPS or location tracking.
"""
from __future__ import annotations

import csv
import io

from monitor import csv_safe, default_helmet_name, timestamp

REAL_DEVICE_IDS = ("H-001", "H-002")
BLUETOOTH_NAMES = {"H-001": "HELMET-001", "H-002": "HELMET-002"}
FLEET_SIZE = 24
FLOORS = (1, 2, 3)
ZONE_NAMES = {"A": "골조 작업", "B": "자재 구역", "C": "이동·설비"}
# Slot order inside every floor: A×3, B×3, C×2 (percent x, y of the floor plan).
SLOTS = (
    ("A", 16, 25), ("A", 30, 25), ("A", 23, 56),
    ("B", 62, 25), ("B", 76, 25), ("B", 88, 25),
    ("C", 66, 73), ("C", 84, 73),
)
ROOMS = {  # Suggested drawing bounds (percent) so every floor shows three labelled zones.
    "A": {"x": 6, "y": 12, "w": 34, "h": 64},
    "B": {"x": 55, "y": 12, "w": 39, "h": 35},
    "C": {"x": 55, "y": 60, "w": 39, "h": 26},
}
FLOOR_ORDER = {
    1: ("H-001", "H-003", "H-004", "H-002", "H-005", "H-006", "H-007", "H-008"),
    2: tuple(f"H-{n:03d}" for n in range(9, 17)),
    3: tuple(f"H-{n:03d}" for n in range(17, 25)),
}


def _build_placements() -> dict[str, dict]:
    result = {}
    for floor in FLOORS:
        for (zone, x, y), device_id in zip(SLOTS, FLOOR_ORDER[floor]):
            result[device_id] = {"id": device_id, "floor": floor, "zone": zone, "zone_name": ZONE_NAMES[zone],
                                 "position": {"x": x, "y": y}, "camera_id": f"F{floor}-{zone}",
                                 "source": "real" if device_id in REAL_DEVICE_IDS else "fixed"}
    return result


PLACEMENTS = _build_placements()
DEVICE_IDS = tuple(PLACEMENTS)  # 24 IDs in floor/slot order.
FIXED_DEVICE_IDS = tuple(device_id for device_id in DEVICE_IDS if device_id not in REAL_DEVICE_IDS)
assert len(DEVICE_IDS) == FLEET_SIZE and len(FIXED_DEVICE_IDS) == FLEET_SIZE - len(REAL_DEVICE_IDS)

FIXED_CONNECTION = {"state": "fixed", "port": None, "message": "시연 고정 항목 (실제 장치 아님)"}


def fixed_device(device_id: str) -> dict:
    """Static demonstration state. Mirrors the real device keys with null telemetry."""
    return {
        "id": device_id, "name": default_helmet_name(device_id), "online": False,
        "wear": "worn", "severity": "normal", "movement": "unknown",
        "distance_mm": None, "distance_status": None, "accel_valid": False, "distance_valid": False,
        "ax_g": None, "ay_g": None, "az_g": None, "total_g": None, "peak_g": None, "session_peak_g": None,
        "saturated": False, "accel_gap": False, "protocol": None,
        "quiet_seconds": None, "incident": None, "last_at": None, "age_seconds": None,
    }


def fixed_entry(device_id: str) -> dict:
    placement = PLACEMENTS[device_id]
    return {**placement, "settings": None, "connection": dict(FIXED_CONNECTION),
            "device": fixed_device(device_id), "history": [], "events": []}


def real_entry(device_id: str, snapshot: dict) -> dict:
    placement = PLACEMENTS[device_id]
    return {**placement, "settings": snapshot["settings"], "connection": snapshot["connection"],
            "device": snapshot["device"], "history": snapshot["history"], "events": snapshot["events"]}


class FleetController:
    """Composes the FleetState from the real monitors plus the fixed placements."""

    def __init__(self, monitors: dict, bridges: dict | None = None, event_limit: int = 100, cameras: dict | None = None):
        self.monitors = monitors
        self.bridges = bridges or {}
        self.event_limit = event_limit
        self.cameras = cameras or {}
        for device_id in monitors:
            if device_id not in PLACEMENTS or PLACEMENTS[device_id]["source"] != "real":
                raise ValueError(f"{device_id} is not a real fleet slot")

    def is_real(self, device_id: str) -> bool:
        return device_id in self.monitors

    def is_fixed(self, device_id: str) -> bool:
        return device_id in PLACEMENTS and device_id not in self.monitors

    def is_known(self, device_id: str) -> bool:
        return device_id in PLACEMENTS

    def names(self) -> dict[str, str]:
        return {device_id: monitor.settings.helmet_name for device_id, monitor in self.monitors.items()}

    def _store(self):
        return next(iter(self.monitors.values())).store

    def events(self, limit: int | None = None) -> list[dict]:
        names = self.names()
        rows = self._store().all_events(limit or self.event_limit, device_ids=list(self.monitors))
        return [{**row, "device_name": names.get(row["device_id"], row["device_id"])} for row in rows]

    def entry(self, device_id: str) -> dict | None:
        if device_id in self.monitors:
            return real_entry(device_id, self.monitors[device_id].snapshot())
        if device_id in PLACEMENTS:
            return fixed_entry(device_id)
        return None

    def snapshot(self) -> dict:
        snapshots = {device_id: monitor.snapshot() for device_id, monitor in self.monitors.items()}
        devices = [real_entry(device_id, snapshots[device_id]) if device_id in snapshots else fixed_entry(device_id)
                   for device_id in DEVICE_IDS]
        online = sum(1 for snap in snapshots.values() if snap["device"]["online"])
        incidents = sum(1 for snap in snapshots.values() if snap["device"]["incident"])
        snapshot = {
            "server_at": timestamp(), "devices": devices, "events": self.events(),
            "summary": {"total": len(devices), "real": len(snapshots), "fixed": len(devices) - len(snapshots),
                        "online": online, "active_incidents": incidents},
        }
        if self.cameras:
            snapshot["cameras"] = self.cameras
        return snapshot

    def csv(self) -> str:
        out = io.StringIO(newline="")
        writer = csv.writer(out)
        writer.writerow(["번호", "발생 시각", "안전모 ID", "안전모", "등급", "내용", "상세", "최대 가속도 g", "인지 시각"])
        names = self.names()
        for event in self._store().all_events(100000, device_ids=list(self.monitors)):
            writer.writerow([csv_safe(value) for value in (
                event["id"], event["created_at"], event["device_id"], names.get(event["device_id"], event["device_id"]),
                event["severity"], event["title"], event["detail"], event["peak_g"], event["acknowledged_at"])])
        return "﻿" + out.getvalue()
