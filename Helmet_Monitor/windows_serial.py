"""Read-only Windows serial-port fallback when SetupAPI enumeration is empty."""
from __future__ import annotations

import re
import sys


def _values(registry, path):
    try:
        with registry.OpenKey(registry.HKEY_LOCAL_MACHINE, path) as key:
            return {name: value for name, value, _ in
                    (registry.EnumValue(key, i) for i in range(registry.QueryInfoKey(key)[1]))}
    except OSError:
        return {}


def _subkeys(registry, path):
    try:
        with registry.OpenKey(registry.HKEY_LOCAL_MACHINE, path) as key:
            return [registry.EnumKey(key, i) for i in range(registry.QueryInfoKey(key)[0])]
    except OSError:
        return []


def _bluetooth_details(registry):
    root = r"SYSTEM\CurrentControlSet\Enum\BTHENUM"
    branches = _subkeys(registry, root)
    names, result = {}, {}
    for branch in branches:
        if not re.fullmatch(r"DEV_[0-9A-F]{12}", branch, re.I):
            continue
        path = root + "\\" + branch
        for instance in _subkeys(registry, path):
            name = _values(registry, path + "\\" + instance).get("FriendlyName")
            if isinstance(name, str) and name:
                names[branch[4:].upper()] = name
    for branch in branches:
        if not branch.upper().startswith("{00001101-0000-1000-8000-00805F9B34FB}"):
            continue
        path = root + "\\" + branch
        for instance in _subkeys(registry, path):
            port = _values(registry, path + "\\" + instance + r"\Device Parameters").get("PortName")
            if not isinstance(port, str) or not re.fullmatch(r"COM\d+", port, re.I):
                continue
            match = re.search(r"&([0-9A-F]{12})_[0-9A-F]+$", instance, re.I)
            if not match:
                continue
            address = match.group(1).upper()
            result[port.upper()] = {
                "direction": "incoming" if address == "000000000000" else "outgoing",
                "bluetooth_name": names.get(address),
            }
    return result


def _device_target(port):
    import ctypes
    from ctypes import wintypes

    query = ctypes.WinDLL("kernel32", use_last_error=True).QueryDosDeviceW
    query.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    query.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(1024)
    return buffer.value if query(port, buffer, len(buffer)) else None


def registered_windows_ports():
    if sys.platform != "win32":
        return []
    import winreg

    mappings = _values(winreg, r"HARDWARE\DEVICEMAP\SERIALCOMM")
    details = _bluetooth_details(winreg)
    result = []
    seen = set()
    for port in mappings.values():
        if not isinstance(port, str) or not re.fullmatch(r"COM\d+", port, re.I):
            continue
        port = port.upper()
        if port in seen:
            continue
        target = _device_target(port)
        if not target:
            continue  # Do not display stale registry entries without a device alias.
        seen.add(port)
        bluetooth = target.lower().startswith(r"\device\bthmodem")
        info = details.get(port, {}) if bluetooth else {}
        direction = {"outgoing": "발신", "incoming": "수신"}.get(info.get("direction"))
        label = info.get("bluetooth_name") or ("Bluetooth 시리얼 포트" if bluetooth else "Windows 시리얼 포트")
        if direction:
            label += " · " + direction
        result.append({"port": port, "description": label,
                       "transport": "bluetooth" if bluetooth else "serial",
                       "usb": False, "vid": None, "pid": None,
                       "source": "windows-registry", **info})
    return result
