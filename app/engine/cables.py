from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class CableType:
    id: str
    name: str
    description: str
    visual: str  # straight|dashed|fiber|serial|console|wireless|coax|phone|usb
    supports_auto: bool = True


CABLE_TYPES: Dict[str, CableType] = {
    "auto": CableType("auto", "Automatically Choose Connection Type", "Automatically selects a compatible cable and interfaces.", "auto", True),
    "copper-straight": CableType("copper-straight", "Copper Straight-Through", "Copper Ethernet straight-through cable.", "straight", True),
    "copper-cross": CableType("copper-cross", "Copper Cross-Over", "Copper Ethernet crossover cable.", "dashed", True),
    "fiber": CableType("fiber", "Fiber Optic", "Fiber Ethernet connection.", "fiber", True),
    "serial-dce": CableType("serial-dce", "Serial DCE", "Serial WAN cable (DCE side selected on source).", "serial", False),
    "serial-dte": CableType("serial-dte", "Serial DTE", "Serial WAN cable (DTE side selected on source).", "serial", False),
    "console": CableType("console", "Console", "Console/rollover cable (PC RS-232 to device console).", "console", False),
    "phone": CableType("phone", "Phone", "Phone line connection.", "phone", False),
    "coaxial": CableType("coaxial", "Coaxial", "Coaxial cable connection.", "coax", False),
    "usb": CableType("usb", "USB", "USB connection.", "usb", False),
    "wireless": CableType("wireless", "Wireless Connection", "Wireless association/link.", "wireless", False),
}


def list_cable_types() -> List[dict]:
    return [c.__dict__ for c in CABLE_TYPES.values()]


def normalize_cable_type(cable_type: Optional[str]) -> str:
    if not cable_type:
        return "auto"
    ct = cable_type.strip().lower()
    aliases = {
        "straight": "copper-straight",
        "straight-through": "copper-straight",
        "copper-straight-through": "copper-straight",
        "crossover": "copper-cross",
        "cross-over": "copper-cross",
        "copper-cross-over": "copper-cross",
        "serial": "serial-dce",
    }
    ct = aliases.get(ct, ct)
    if ct not in CABLE_TYPES:
        raise ValueError(f"Unknown cable type: {cable_type}")
    return ct


def iface_kind(iface) -> str:
    # explicit metadata first
    k = (getattr(iface, "port_kind", None) or "").lower()
    name = (iface.name or "").lower()
    if k:
        return k
    if name.startswith("gigabitethernet") or name.startswith("gi"):
        return "gigabitethernet"
    if name.startswith("fastethernet") or name.startswith("fa"):
        return "fastethernet"
    if name.startswith("ethernet") or name.startswith("eth"):
        return "ethernet"
    # Access points / WLCs expose their wired uplink under names like "Port0"
    # or "Management" (see catalog profiles); treat those as Ethernet.
    if name.startswith("port") or name.startswith("mgmt") or name.startswith("management"):
        return "ethernet"
    if name.startswith("serial") or name.startswith("se"):
        return "serial"
    if name.startswith("console"):
        return "console"
    if name.startswith("aux"):
        return "aux"
    if name.startswith("usb"):
        return "usb"
    if name.startswith("coax") or "cable" in name:
        return "coaxial"
    if name.startswith("phone") or name.startswith("fxs") or name.startswith("fxo"):
        return "phone"
    if name.startswith("wlan") or "wireless" in name or name.startswith("dot11"):
        return "wireless"
    if name.startswith("modem"):
        return "modem"
    return "generic"


def is_ethernet_family(kind: str) -> bool:
    return kind in {"ethernet", "fastethernet", "gigabitethernet", "fiber-ethernet"}


def is_fiber(kind: str, iface=None) -> bool:
    connector = ((getattr(iface, "connector", None) or "").lower() if iface else "")
    return kind in {"fiber", "fiber-ethernet", "sfp"} or connector in {"fiber", "sfp"}


def is_serial(kind: str) -> bool:
    return kind in {"serial", "smart-serial"}


def device_supports_wireless(dev) -> bool:
    k = getattr(dev, "kind", "")
    if k in {"ap", "wifi-client", "wireless-router"}:
        return True
    # wireless interface/module presence
    for iface in getattr(dev, "interfaces", {}).values():
        if iface_kind(iface) == "wireless":
            return True
    return False


def can_pair(cable_type: str, a_dev, a_iface, b_dev, b_iface) -> Tuple[bool, str]:
    if getattr(a_iface, "parent", None) is not None or getattr(b_iface, "parent", None) is not None:
        return False, "Subinterfaces cannot be cabled; connect the physical parent interface"
    ak = iface_kind(a_iface)
    bk = iface_kind(b_iface)
    a_fiber = is_fiber(ak, a_iface)
    b_fiber = is_fiber(bk, b_iface)
    a_eth = is_ethernet_family(ak) or a_fiber
    b_eth = is_ethernet_family(bk) or b_fiber

    if cable_type == "console":
        # Console: PC/laptop RS232-like side represented as console/usb/aux? or generic host ethernet in our simple model.
        # Accept host-side ethernet/usb/console to device console, and also generic host to console for usability.
        a_is_host = getattr(a_dev, "kind", "") in {"host", "server"}
        b_is_host = getattr(b_dev, "kind", "") in {"host", "server"}
        if ak == "console" and (b_is_host or bk in {"console", "usb", "ethernet", "fastethernet", "gigabitethernet"}):
            return True, "ok"
        if bk == "console" and (a_is_host or ak in {"console", "usb", "ethernet", "fastethernet", "gigabitethernet"}):
            return True, "ok"
        return False, "Console cable requires a console port on one end and a terminal/PC port on the other"

    if cable_type == "copper-straight":
        if a_fiber or b_fiber:
            return False, "Straight-through copper cable cannot connect fiber interfaces"
        if not (a_eth and b_eth):
            return False, "Straight-through cable requires Ethernet interfaces"
        # Modern Ethernet/Auto-MDIX makes straight-through widely usable; keep it permissive
        # for backward compatibility with existing labs/topologies while still rejecting fiber/media mismatch.
        return True, "ok (auto-MDIX modeled where needed)"

    if cable_type == "copper-cross":
        if a_fiber or b_fiber:
            return False, "Crossover copper cable cannot connect fiber interfaces"
        if not (a_eth and b_eth):
            return False, "Crossover cable requires Ethernet interfaces"
        akd, bkd = getattr(a_dev,"kind",""), getattr(b_dev,"kind","")
        same_like = (akd == bkd) or ({akd,bkd} <= {"host","server"}) or ({akd,bkd} <= {"router","switch"} and akd==bkd)
        if same_like or ({akd,bkd} == {"router","host"}) or ({akd,bkd} == {"router","server"}):
            # router-host usually straight-through; but allow explicit cross as "historical/forced" only for similar devices
            if ({akd,bkd} == {"router","host"}) or ({akd,bkd} == {"router","server"}):
                return False, "Use straight-through cable for router-to-host/server Ethernet connections"
            return True, "ok"
        # allow but warn by message? validation boolean only
        return True, "ok"

    if cable_type == "fiber":
        if not (a_fiber and b_fiber and a_eth and b_eth):
            return False, "Fiber cable requires fiber-capable Ethernet interfaces on both ends"
        return True, "ok"

    if cable_type in {"serial-dce", "serial-dte"}:
        if not (is_serial(ak) and is_serial(bk)):
            return False, "Serial cable requires serial interfaces on both ends"
        if getattr(a_dev, "name", None) == getattr(b_dev, "name", None) and a_iface.name == b_iface.name:
            return False, "Cannot connect an interface to itself"
        return True, "ok"

    if cable_type == "phone":
        if not ((ak in {"phone","modem"} or bk in {"phone","modem"}) or (ak=="phone" and bk=="phone")):
            # be permissive for modem/phone ports named generically
            if "phone" in ak or "phone" in bk or "modem" in ak or "modem" in bk or "fxs" in ak or "fxo" in ak or "fxs" in bk or "fxo" in bk:
                return True, "ok"
            return False, "Phone cable requires compatible phone/modem interfaces"
        return True, "ok"

    if cable_type == "coaxial":
        if ak in {"coaxial","modem"} and bk in {"coaxial","modem"}:
            return True, "ok"
        if "coax" in ak or "coax" in bk or "modem" in ak or "modem" in bk:
            return True, "ok"
        return False, "Coaxial cable requires compatible coaxial/modem interfaces"

    if cable_type == "usb":
        if ak == "usb" and bk == "usb":
            return True, "ok"
        return False, "USB connection requires USB interfaces on both ends"

    if cable_type == "wireless":
        if ak == "wireless" and bk == "wireless":
            return True, "ok"
        if device_supports_wireless(a_dev) and device_supports_wireless(b_dev):
            # allow wireless logical link when wireless interfaces exist
            return True, "ok"
        return False, "Wireless connection requires wireless-capable devices/interfaces"

    return False, "Unsupported cable/interface combination"


def choose_auto_cable(a_dev, a_iface, b_dev, b_iface) -> Optional[str]:
    # priority order
    candidates = ["copper-straight", "copper-cross", "fiber", "serial-dce", "console", "wireless", "coaxial", "phone", "usb"]
    for ct in candidates:
        ok, _ = can_pair(ct, a_dev, a_iface, b_dev, b_iface)
        if ok:
            # special case: prefer crossover for like Ethernet devices if straight-through was rejected
            return ct
    return None
