from __future__ import annotations

import copy
from typing import Dict, List, Optional, Tuple

from app.catalog.loader import get_device
from app.catalog.modules import get_module


def _slot_index(slot_name: str, fallback: int) -> int:
    # extract first integer for naming (Slot0 -> 0). Deterministic.
    import re
    m = re.search(r"(\d+)", slot_name or "")
    if m:
        return int(m.group(1))
    return fallback


def get_compatible_modules(profile_id: str) -> List[dict]:
    profile = get_device(profile_id)
    if not profile:
        return []
    allowed = set(profile.supported_modules or [])
    # also allow by slot supported lists
    for s in profile.slots:
        allowed.update(s.supported_modules or [])
    from app.catalog.modules import list_modules
    mods = []
    for m in list_modules():
        if allowed and m["id"] not in allowed:
            continue
        mods.append(m)
    return mods


def validate_module_installation(device, profile_id: str, module_id: str, slot_name: str) -> Tuple[bool, str]:
    profile = get_device(profile_id)
    if profile is None:
        return False, "Unknown device profile"
    module = get_module(module_id)
    if module is None:
        return False, "Unknown module"
    slot = None
    for s in (getattr(device, "slots", None) or []):
        if s.get("name") == slot_name:
            slot = s
            break
    if slot is None:
        return False, f"Slot '{slot_name}' does not exist on this device"
    if getattr(device, "powered_on", True):
        return False, "Power off the device before installing or removing modules"
    if slot.get("installed_module"):
        return False, f"Slot '{slot_name}' is already occupied"
    if module_id not in (profile.supported_modules or []) and module_id not in (slot.get("supported_modules") or []):
        return False, f"Module {module_id} is not compatible with {profile.model} slot {slot_name}"
    slot_kind = slot.get("slot_kind")
    if slot_kind and slot_kind not in module.get("supported_slot_kinds", []):
        # allow generic pt-module mapping
        if not (slot_kind == "pt-module" and "pt-module" in module.get("supported_slot_kinds", [])):
            return False, f"Module {module_id} does not fit slot type {slot_kind}"
    # duplicate restriction for unique non-stackable modules: prevent same exact module in two slots if module declares unique
    if module.get("unique") and any(s.get("installed_module") == module_id for s in (device.slots or [])):
        return False, f"Module {module_id} is already installed"
    return True, "ok"


def generate_module_interfaces(device, module: dict, slot: dict, slot_index: int) -> List[dict]:
    """Return interface definitions to add for this module instance."""
    defs = []
    base = 0
    # derive base from existing interfaces count for switchport-style modules
    existing = list(getattr(device, "interfaces", {}).keys())
    for spec in module.get("interfaces", []):
        count = int(spec.get("count", 1))
        for i in range(count):
            name = spec["name_template"].format(slot=slot_index, index=i, base=base)
            # avoid collisions by suffixing if needed
            candidate = name
            n = 2
            while candidate in existing or any(d["name"] == candidate for d in defs):
                candidate = f"{name}-{n}"
                n += 1
            defs.append({
                "name": candidate,
                "kind": spec.get("kind", "ethernet"),
                "speed_mbps": spec.get("speed_mbps"),
                "connector": spec.get("connector", "rj45"),
                "switchport": bool(spec.get("switchport", False)),
                "module_id": module["id"],
                "slot_name": slot["name"],
            })
    return defs


def install_module(device, profile_id: str, module_id: str, slot_name: str) -> dict:
    ok, msg = validate_module_installation(device, profile_id, module_id, slot_name)
    if not ok:
        return {"ok": False, "error": msg}
    module = copy.deepcopy(get_module(module_id))
    slots = device.slots or []
    slot = next(s for s in slots if s.get("name") == slot_name)
    slot_index = _slot_index(slot_name, slots.index(slot))
    ifaces = generate_module_interfaces(device, module, slot, slot_index)
    # materialize interfaces on engine device
    for idef in ifaces:
        if idef["name"] in device.interfaces:
            return {"ok": False, "error": f"Interface name collision: {idef['name']}"}
    for idef in ifaces:
        iface = device.add_interface(idef["name"])
        # switchport-style modules come up enabled like switch ports; routed serial/eth default disabled
        if idef.get("switchport") or getattr(device, "kind", "") == "switch":
            iface.enabled = True
        else:
            iface.enabled = False
        # attach metadata
        setattr(iface, "module_id", module_id)
        setattr(iface, "slot_name", slot_name)
        setattr(iface, "port_kind", idef.get("kind"))
        setattr(iface, "speed_mbps", idef.get("speed_mbps"))
    slot["installed_module"] = module_id
    slot["generated_interfaces"] = [i["name"] for i in ifaces]
    # nested provided slots (representative)
    for sub in module.get("provides_slots", []):
        sub_name = sub["name_template"].format(slot=slot_index)
        if not any(s.get("name") == sub_name for s in slots):
            slots.append({
                "name": sub_name,
                "slot_kind": sub.get("slot_kind", "module"),
                "supported_modules": sub.get("supported_modules", ["WIC-1T","WIC-2T","WIC-1ENET","WIC-1AM","WIC-2AM"]),
                "removable": True,
                "installed_module": None,
                "generated_interfaces": [],
                "parent_slot": slot_name,
            })
    device.slots = slots
    return {"ok": True, "module": module_id, "slot": slot_name, "interfaces": [i["name"] for i in ifaces]}


def remove_module(device, profile_id: str, slot_name: str) -> dict:
    profile = get_device(profile_id)
    if profile is None:
        return {"ok": False, "error": "Unknown device profile"}
    if getattr(device, "powered_on", True):
        return {"ok": False, "error": "Power off the device before installing or removing modules"}
    slot = next((s for s in (device.slots or []) if s.get("name") == slot_name), None)
    if slot is None:
        return {"ok": False, "error": f"Slot '{slot_name}' does not exist"}
    if not slot.get("installed_module"):
        return {"ok": False, "error": f"Slot '{slot_name}' is empty"}
    # refuse if any nested subslot has module installed
    for s in (device.slots or []):
        if s.get("parent_slot") == slot_name and s.get("installed_module"):
            return {"ok": False, "error": f"Remove module from subslot {s.get('name')} first"}
    # refuse removal if interfaces are connected
    generated = list(slot.get("generated_interfaces") or [])
    for ifname in generated:
        iface = device.interfaces.get(ifname)
        if iface and iface.link is not None:
            return {"ok": False, "error": f"Interface {ifname} is connected. Disconnect link before removing module."}
    # remove interfaces
    for ifname in generated:
        iface = device.interfaces.pop(ifname, None)
        if iface and iface.link is not None:
            # defensive cleanup (should be blocked above)
            peer = iface.link.other_end(iface)
            peer.link = None
            iface.link = None
    # remove nested empty provided slots created by this module
    device.slots = [s for s in (device.slots or []) if not (s.get("parent_slot") == slot_name and not s.get("installed_module"))]
    removed = slot.get("installed_module")
    slot["installed_module"] = None
    slot["generated_interfaces"] = []
    return {"ok": True, "removed": removed, "slot": slot_name, "interfaces_removed": generated}


def device_hardware_view(device, profile: dict) -> dict:
    slots = getattr(device, "slots", []) or []
    return {
        "device": {"name": device.name, "kind": device.kind, "profile_id": getattr(device, "profile_id", None), "model": getattr(device, "model", None), "display_name": getattr(device, "display_name", None)},
        "profile": {"id": profile.get("id"), "model": profile.get("model"), "display_name": profile.get("display_name"), "category": profile.get("category"), "physical": profile.get("physical", {}), "ports": profile.get("ports", []), "slots": profile.get("slots", [])},
        "power_on": bool(getattr(device, "powered_on", True)),
        "slots": slots,
        "interfaces": [
            {
                "name": i.name,
                "up": i.is_up,
                "enabled": i.enabled,
                "connected": i.link is not None,
                "ip": i.ip,
                "mac": i.mac,
                "module_id": getattr(i, "module_id", None),
                "slot_name": getattr(i, "slot_name", None),
                "port_kind": getattr(i, "port_kind", None),
            }
            for i in device.interfaces.values()
        ],
    }
