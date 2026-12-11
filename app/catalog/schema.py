from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional


def _slug(text: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "-" for ch in text).strip("-")


@dataclass
class PortDef:
    name: str
    kind: str = "ethernet"  # ethernet|fastethernet|gigabit|serial|console|usb|wireless|wan|sfp|modular
    speed_mbps: Optional[int] = None
    manageable: bool = True
    connector: str = "rj45"
    poe: bool = False
    notes: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SlotDef:
    name: str
    slot_kind: str = "module"  # module|sfp|nm|wic|hwic|pt-module
    supported_modules: List[str] = field(default_factory=list)
    removable: bool = True
    occupied_by: Optional[str] = None
    notes: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class CapabilitySet:
    can_route: bool = False
    can_switch: bool = False
    can_host: bool = False
    can_wireless: bool = False
    can_firewall: bool = False
    can_wan: bool = False
    can_iot: bool = False
    cli: bool = False
    dhcp_server: bool = False
    dhcp_client: bool = False
    nat: bool = False
    acl: bool = False
    ospf: bool = False
    bgp: bool = False
    vlan: bool = False
    stp: bool = False
    ipv6: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DeviceProfile:
    id: str
    model: str
    display_name: str
    manufacturer: str
    category: str
    device_type: str
    engine_kind: str  # host|switch|router|ap|wifi-client|wlc|generic
    icon: str = "device"
    ports: List[PortDef] = field(default_factory=list)
    slots: List[SlotDef] = field(default_factory=list)
    supported_modules: List[str] = field(default_factory=list)
    physical: Dict[str, Any] = field(default_factory=dict)
    capabilities: CapabilitySet = field(default_factory=CapabilitySet)
    default_config: Dict[str, Any] = field(default_factory=dict)
    aliases: List[str] = field(default_factory=list)
    verified: bool = False
    notes: str = ""

    def default_port_count(self) -> int:
        return len([p for p in self.ports if p.kind not in ("console", "usb")])

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ports"] = [p.to_dict() if hasattr(p, "to_dict") else p for p in self.ports]
        d["slots"] = [s.to_dict() if hasattr(s, "to_dict") else s for s in self.slots]
        caps = self.capabilities
        d["capabilities"] = caps.to_dict() if hasattr(caps, "to_dict") else caps
        return d
