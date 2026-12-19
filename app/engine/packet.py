"""Packet, frame and protocol data units used by the simulation engine.

Everything here is a plain in-memory representation of the bytes that would be
on the wire. The simulator passes these objects hop by hop and records them in
the capture log so the UI can show a Wireshark-style breakdown.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Optional, Union

BROADCAST_MAC = "FFFF.FFFF.FFFF"

ETHERTYPE_IPV4 = 0x0800
ETHERTYPE_ARP = 0x0806

ARP_REQUEST = 1
ARP_REPLY = 2

PROTO_ICMP = 1
PROTO_TCP = 6
PROTO_UDP = 17

ICMP_ECHO_REQUEST = 8
ICMP_ECHO_REPLY = 0
ICMP_TIME_EXCEEDED = 11
ICMP_DEST_UNREACHABLE = 3

DHCP_DISCOVER = 1
DHCP_OFFER = 2
DHCP_REQUEST = 3
DHCP_ACK = 5

_DHCP_NAMES = {
    DHCP_DISCOVER: "DHCP Discover",
    DHCP_OFFER: "DHCP Offer",
    DHCP_REQUEST: "DHCP Request",
    DHCP_ACK: "DHCP ACK",
}


@dataclass
class ArpPacket:
    operation: int
    sender_mac: str
    sender_ip: str
    target_ip: str
    target_mac: str = "0000.0000.0000"

    def summary(self) -> str:
        if self.operation == ARP_REQUEST:
            return f"ARP Who has {self.target_ip}? Tell {self.sender_ip}"
        return f"ARP {self.sender_ip} is at {self.sender_mac}"


@dataclass
class IcmpMessage:
    icmp_type: int
    identifier: int = 1
    sequence: int = 1

    def summary(self) -> str:
        if self.icmp_type == ICMP_ECHO_REQUEST:
            return f"Echo (ping) request id={self.identifier} seq={self.sequence}"
        if self.icmp_type == ICMP_ECHO_REPLY:
            return f"Echo (ping) reply id={self.identifier} seq={self.sequence}"
        if self.icmp_type == ICMP_TIME_EXCEEDED:
            return "Time-to-live exceeded"
        if self.icmp_type == ICMP_DEST_UNREACHABLE:
            return "Destination unreachable"
        return f"ICMP type={self.icmp_type}"


@dataclass
class DhcpMessage:
    msg_type: int
    client_mac: str
    your_ip: str = "0.0.0.0"  # offered/assigned address
    server_ip: str = "0.0.0.0"
    gateway: Optional[str] = None
    dns: Optional[str] = None
    prefix: Optional[int] = None

    def summary(self) -> str:
        name = _DHCP_NAMES.get(self.msg_type, f"DHCP type={self.msg_type}")
        extra = f" yiaddr={self.your_ip}" if self.your_ip != "0.0.0.0" else ""
        return f"{name}{extra}"


@dataclass
class DnsMessage:
    """Small simulated DNS message (query/response) carried over UDP/53."""

    query_id: int
    qr: str  # "query" | "response"
    name: str
    qtype: str = "A"
    answer_ip: Optional[str] = None
    ttl: int = 60
    rcode: str = "NOERROR"

    def summary(self) -> str:
        if self.qr == "query":
            return f"DNS Standard query 0x{self.query_id:04x} {self.qtype} {self.name}"
        if self.answer_ip:
            return f"DNS Standard query response 0x{self.query_id:04x} {self.qtype} {self.name} A {self.answer_ip}"
        return f"DNS Standard query response 0x{self.query_id:04x} {self.rcode} {self.name}"


@dataclass
class TcpSegment:
    """Simplified TCP segment for lab simulation (handshake/flags)."""

    src_port: int
    dst_port: int
    seq: int = 0
    ack: int = 0
    flags: str = "SYN"  # e.g. SYN, SYN,ACK, ACK, FIN,ACK, RST
    window: int = 8192
    payload_len: int = 0

    def summary(self) -> str:
        bits = self.flags.replace(",", " ").strip()
        extra = f" Len={self.payload_len}" if self.payload_len else ""
        return f"{self.src_port} -> {self.dst_port} [{bits}] Seq={self.seq} Ack={self.ack} Win={self.window}{extra}"


@dataclass
class IpPacket:
    src_ip: str
    dst_ip: str
    protocol: int
    payload: Union[IcmpMessage, DhcpMessage, DnsMessage, TcpSegment]
    ttl: int = 64
    src_port: Optional[int] = None
    dst_port: Optional[int] = None

    def summary(self) -> str:
        return f"{self.src_ip} -> {self.dst_ip} ttl={self.ttl} {self.payload.summary()}"


@dataclass
class Frame:
    src_mac: str
    dst_mac: str
    payload: Union[ArpPacket, IpPacket]
    ethertype: int = ETHERTYPE_IPV4
    vlan: Optional[int] = None

    def is_broadcast(self) -> bool:
        return self.dst_mac.upper() == BROADCAST_MAC

    def summary(self) -> str:
        proto = "ARP" if self.ethertype == ETHERTYPE_ARP else "IPv4"
        vlan = f" vlan={self.vlan}" if self.vlan is not None else ""
        return f"[{proto}{vlan}] {self.src_mac} -> {self.dst_mac} | {self.payload.summary()}"


@dataclass
class CaptureEntry:
    """A single observation of a frame leaving one interface and arriving at
    another, recorded for the capture/animation view."""

    step: int
    src_device: str
    src_interface: str
    dst_device: str
    dst_interface: str
    frame: Frame = field(repr=False)

    def _protocol(self) -> str:
        payload = self.frame.payload
        if isinstance(payload, ArpPacket):
            return "ARP"
        if isinstance(payload, IpPacket):
            inner = payload.payload
            if isinstance(inner, DhcpMessage):
                return "DHCP"
            if isinstance(inner, DnsMessage):
                return "DNS"
            if isinstance(inner, TcpSegment):
                return "TCP"
            if isinstance(inner, IcmpMessage):
                return "ICMP"
            if payload.protocol == PROTO_UDP:
                return "UDP"
            if payload.protocol == PROTO_TCP:
                return "TCP"
        return "IPv4"

    def to_dict(self) -> dict:
        return {
            "step": self.step,
            "from": {"device": self.src_device, "interface": self.src_interface},
            "to": {"device": self.dst_device, "interface": self.dst_interface},
            "summary": self.frame.summary(),
            "protocol": self._protocol(),
            "vlan": self.frame.vlan,
        }


# --------------------------------------------------------------------------
# JSON (de)serialization for captures so the shared store can hand the most
# recent frame log to another serverless instance. Without this the packet
# analyzer appears empty whenever the capture stream request lands on a
# different instance than the one that ran the ping.
# --------------------------------------------------------------------------
def _without(data: dict, *keys: str) -> dict:
    return {k: v for k, v in data.items() if k not in keys}


def frame_to_dict(frame: Frame) -> dict:
    payload = frame.payload
    if isinstance(payload, ArpPacket):
        body = {"kind": "arp", **asdict(payload)}
    else:
        inner = payload.payload
        if isinstance(inner, DhcpMessage):
            sub = {"kind": "dhcp", **asdict(inner)}
        elif isinstance(inner, DnsMessage):
            sub = {"kind": "dns", **asdict(inner)}
        elif isinstance(inner, TcpSegment):
            sub = {"kind": "tcp", **asdict(inner)}
        else:
            sub = {"kind": "icmp", **asdict(inner)}
        body = {
            "kind": "ip",
            "src_ip": payload.src_ip,
            "dst_ip": payload.dst_ip,
            "protocol": payload.protocol,
            "ttl": payload.ttl,
            "src_port": payload.src_port,
            "dst_port": payload.dst_port,
            "payload": sub,
        }
    return {
        "src_mac": frame.src_mac,
        "dst_mac": frame.dst_mac,
        "ethertype": frame.ethertype,
        "vlan": frame.vlan,
        "payload": body,
    }


def frame_from_dict(data: dict) -> Frame:
    body = data.get("payload") or {}
    kind = body.get("kind")
    if kind == "arp":
        packet = ArpPacket(**_without(body, "kind"))
    elif kind == "ip":
        sub = body.get("payload") or {}
        sk = sub.get("kind")
        if sk == "dhcp":
            inner = DhcpMessage(**_without(sub, "kind"))
        elif sk == "dns":
            inner = DnsMessage(**_without(sub, "kind"))
        elif sk == "tcp":
            inner = TcpSegment(**_without(sub, "kind"))
        else:
            inner = IcmpMessage(**_without(sub, "kind"))
        packet = IpPacket(
            src_ip=body["src_ip"],
            dst_ip=body["dst_ip"],
            protocol=body["protocol"],
            payload=inner,
            ttl=body.get("ttl", 64),
            src_port=body.get("src_port"),
            dst_port=body.get("dst_port"),
        )
    else:
        raise ValueError(f"unknown frame payload kind: {kind!r}")
    return Frame(
        src_mac=data["src_mac"],
        dst_mac=data["dst_mac"],
        ethertype=int(data.get("ethertype", ETHERTYPE_IPV4)),
        vlan=data.get("vlan"),
        payload=packet,
    )


def capture_to_dict(entries) -> list:
    return [
        {
            "step": e.step,
            "src_device": e.src_device,
            "src_interface": e.src_interface,
            "dst_device": e.dst_device,
            "dst_interface": e.dst_interface,
            "frame": frame_to_dict(e.frame),
        }
        for e in entries or []
    ]


def capture_from_dict(items) -> list:
    entries: list = []
    for item in items or []:
        try:
            frame = frame_from_dict(item.get("frame") or {})
        except Exception:
            continue
        entries.append(
            CaptureEntry(
                step=int(item.get("step", 0)),
                src_device=item.get("src_device", ""),
                src_interface=item.get("src_interface", ""),
                dst_device=item.get("dst_device", ""),
                dst_interface=item.get("dst_interface", ""),
                frame=frame,
            )
        )
    return entries
