import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import dissect  # noqa: E402
from app.engine.packet import (  # noqa: E402
    ARP_REQUEST,
    DHCP_OFFER,
    PROTO_ICMP,
    PROTO_UDP,
    ArpPacket,
    Frame,
    IpPacket,
    IcmpMessage,
    DhcpMessage,
    capture_from_dict,
    capture_to_dict,
    frame_from_dict,
    frame_to_dict,
)
from app.workspace import Workspace  # noqa: E402


def test_arp_frame_roundtrip():
    frame = Frame(
        src_mac="0200.0000.0001",
        dst_mac="FFFF.FFFF.FFFF",
        payload=ArpPacket(ARP_REQUEST, "0200.0000.0001", "192.168.1.10", "192.168.1.20"),
        ethertype=0x0806,
    )
    clone = frame_from_dict(frame_to_dict(frame))
    assert clone.src_mac == frame.src_mac
    assert clone.dst_mac == frame.dst_mac
    assert clone.ethertype == frame.ethertype
    assert isinstance(clone.payload, ArpPacket)
    assert clone.payload.target_ip == frame.payload.target_ip


def test_ip_icmp_frame_roundtrip_with_vlan():
    frame = Frame(
        src_mac="0200.0000.0002",
        dst_mac="0200.0000.0003",
        payload=IpPacket("10.0.10.10", "10.0.20.10", PROTO_ICMP, IcmpMessage(8, 1, 2)),
        vlan=20,
    )
    clone = frame_from_dict(frame_to_dict(frame))
    assert clone.vlan == 20
    assert isinstance(clone.payload, IpPacket)
    assert isinstance(clone.payload.payload, IcmpMessage)
    assert clone.payload.payload.sequence == 2


def test_dhcp_frame_roundtrip():
    frame = Frame(
        src_mac="0200.0000.0004",
        dst_mac="FFFF.FFFF.FFFF",
        payload=IpPacket(
            "0.0.0.0", "255.255.255.255", PROTO_UDP,
            DhcpMessage(DHCP_OFFER, "0200.0000.0004", your_ip="192.168.1.50",
                        gateway="192.168.1.1", prefix=24),
        ),
    )
    clone = frame_from_dict(frame_to_dict(frame))
    assert isinstance(clone.payload.payload, DhcpMessage)
    assert clone.payload.payload.your_ip == "192.168.1.50"


def test_capture_survives_snapshot_restore():
    w = Workspace()
    w.load_sample()
    result = w.net.ping("PC1", "192.168.1.20", count=1)
    assert result["received"] == 1
    assert w.net.last_capture, "ping should record frames"

    snap = w.snapshot()
    assert snap["capture"], "snapshot should embed the capture"
    # The payload must be plain JSON types so the shared store can persist it.
    import json
    json.dumps(snap)

    w2 = Workspace()
    w2.restore(snap)
    assert len(w2.net.last_capture) == len(w.net.last_capture)
    frames = dissect.capture_list(w2.net.last_capture)
    assert frames, "restored capture should still dissect"
    assert any(f.get("protocol") == "ARP" for f in frames)


def test_capture_roundtrip_helper_matches_dissect():
    w = Workspace()
    w.load_sample()
    w.net.ping("PC1", "192.168.1.20", count=2)
    restored = capture_from_dict(capture_to_dict(w.net.last_capture))
    assert len(restored) == len(w.net.last_capture)
    assert dissect.capture_list(restored)[0]["summary"] == dissect.capture_list(w.net.last_capture)[0]["summary"]


def test_topology_can_carry_inspector_in_one_call():
    from fastapi.testclient import TestClient

    from app.main import app

    wid = "test-topology-inspector"
    client = TestClient(app)
    client.post("/api/sample", headers={"X-Workspace": wid})
    res = client.get("/api/topology", params={"inspector": "PC1"},
                     headers={"X-Workspace": wid})
    assert res.status_code == 200
    data = res.json()
    assert data["devices"], "topology payload should still be intact"
    assert data["inspector"]["prompt"] == "PC1>"
    assert data["inspector"]["hardware"]["device"]["name"] == "PC1"
