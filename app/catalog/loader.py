from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

from .schema import CapabilitySet, DeviceProfile, PortDef, SlotDef

DATA_DIR = Path(__file__).resolve().parent / "data"


def _load_json(name: str) -> list:
    path = DATA_DIR / name
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _port(p: dict) -> PortDef:
    return PortDef(
        name=p["name"],
        kind=p.get("kind", "ethernet"),
        speed_mbps=p.get("speed_mbps"),
        manageable=p.get("manageable", True),
        connector=p.get("connector", "rj45"),
        poe=p.get("poe", False),
        notes=p.get("notes", ""),
    )


def _slot(s: dict) -> SlotDef:
    return SlotDef(
        name=s["name"],
        slot_kind=s.get("slot_kind", "module"),
        supported_modules=list(s.get("supported_modules", [])),
        removable=s.get("removable", True),
        occupied_by=s.get("occupied_by"),
        notes=s.get("notes", ""),
    )


def _caps(c: dict | None) -> CapabilitySet:
    c = c or {}
    known = {f.name for f in CapabilitySet.__dataclass_fields__.values()}  # type: ignore[attr-defined]
    return CapabilitySet(**{k: bool(v) for k, v in c.items() if k in known})


def _profile(d: dict) -> DeviceProfile:
    return DeviceProfile(
        id=d["id"],
        model=d["model"],
        display_name=d.get("display_name", d["model"]),
        manufacturer=d.get("manufacturer", "Generic"),
        category=d["category"],
        device_type=d.get("device_type", d["category"].lower().rstrip("s")),
        engine_kind=d.get("engine_kind", "generic"),
        icon=d.get("icon", d.get("engine_kind", "device")),
        ports=[_port(p) for p in d.get("ports", [])],
        slots=[_slot(s) for s in d.get("slots", [])],
        supported_modules=list(d.get("supported_modules", [])),
        physical=dict(d.get("physical", {})),
        capabilities=_caps(d.get("capabilities")),
        default_config=dict(d.get("default_config", {})),
        aliases=list(d.get("aliases", [])),
        verified=bool(d.get("verified", False)),
        notes=d.get("notes", ""),
    )


@lru_cache(maxsize=1)
def load_catalog() -> Dict[str, DeviceProfile]:
    profiles: Dict[str, DeviceProfile] = {}
    for name in ("devices.json",):
        for item in _load_json(name):
            p = _profile(item)
            profiles[p.id] = p
    return profiles


def list_devices() -> List[dict]:
    return [p.to_dict() for p in load_catalog().values()]


def get_device(device_id: str) -> Optional[DeviceProfile]:
    cat = load_catalog()
    p = cat.get(device_id)
    if p:
        return p
    lowered = device_id.lower()
    for item in cat.values():
        if item.model.lower() == lowered or lowered in [a.lower() for a in item.aliases]:
            return item
    return None


def categories() -> List[dict]:
    cat = load_catalog()
    order = [
        "Routers", "Switches", "End Devices", "Servers", "Wireless Devices",
        "Security Devices", "WAN Devices", "IoT Devices", "Network Infrastructure",
    ]
    grouped: Dict[str, List[dict]] = {k: [] for k in order}
    for p in cat.values():
        grouped.setdefault(p.category, []).append(p.to_dict())
    return [{"name": k, "devices": v} for k, v in grouped.items() if v]


def device_ports_for_engine(profile: DeviceProfile) -> List[str]:
    """Port names to materialize in the engine for this profile.
    Only manageable network interfaces (not console/usb/power)."""
    names = []
    for p in profile.ports:
        if p.kind in ("console", "usb", "power"):
            continue
        names.append(p.name)
    return names
