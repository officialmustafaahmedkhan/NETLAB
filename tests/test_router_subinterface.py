import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import Network  # noqa: E402
from app.engine import cables  # noqa: E402
from app.engine.cli import CLISession  # noqa: E402


def run(cli, *cmds):
    for cmd in cmds:
        out = cli.execute(cmd)
        assert not out.startswith("%"), (cmd, out)


def build_router_on_a_stick():
    net = Network()
    net.add_router("R1", ports=1)
    net.add_switch("SW1", ports=4)
    net.add_host("PC1")
    net.add_host("PC2")
    net.connect("R1", "GigabitEthernet0/0", "SW1", "FastEthernet0/0", cable_type="copper-straight")
    net.connect("PC1", "eth0", "SW1", "FastEthernet0/1")
    net.connect("PC2", "eth0", "SW1", "FastEthernet0/2")

    sw = CLISession(net.devices["SW1"], net)
    run(sw, "enable", "configure terminal",
        "vlan 10", "name HR", "exit",
        "vlan 20", "name ENG", "exit",
        "interface FastEthernet0/0", "switchport mode trunk", "no shutdown", "exit",
        "interface FastEthernet0/1", "switchport mode access", "switchport access vlan 10",
        "no shutdown", "exit",
        "interface FastEthernet0/2", "switchport mode access", "switchport access vlan 20",
        "no shutdown", "exit", "end")

    r1 = CLISession(net.devices["R1"], net)
    run(r1, "enable", "configure terminal",
        "interface GigabitEthernet0/0", "no shutdown",
        # Typing a new interface directly from config-if must work.
        "interface GigabitEthernet0/0.10", "encapsulation dot1Q 10",
        "ip address 10.0.10.1 255.255.255.0", "no shutdown",
        "interface GigabitEthernet0/0.20", "encapsulation dot1Q 20",
        "ip address 10.0.20.1 255.255.255.0", "no shutdown",
        "end")

    pc1 = net.devices["PC1"]
    pc1.primary.set_ip("10.0.10.10", "24")
    pc1.primary.enabled = True
    pc1.gateway = "10.0.10.1"
    pc2 = net.devices["PC2"]
    pc2.primary.set_ip("10.0.20.10", "24")
    pc2.primary.enabled = True
    pc2.gateway = "10.0.20.1"
    return net, r1


def test_subinterface_creation_and_prompt():
    net = Network()
    net.add_router("R1", ports=1)
    cli = CLISession(net.devices["R1"], net)
    run(cli, "enable", "configure terminal", "interface GigabitEthernet0/0")
    assert cli.prompt == "R1(config-if)#"
    run(cli, "interface GigabitEthernet0/0.10")
    assert cli.prompt == "R1(config-if)#"
    assert cli.iface.name == "GigabitEthernet0/0.10"
    assert cli.iface.parent == "GigabitEthernet0/0"
    out = cli.execute("encapsulation dot1Q 10")
    assert out == "", out
    assert cli.iface.dot1q_vlan == 10


def test_encapsulation_requires_subinterface():
    net = Network()
    net.add_router("R1", ports=1)
    cli = CLISession(net.devices["R1"], net)
    run(cli, "enable", "configure terminal", "interface GigabitEthernet0/0")
    out = cli.execute("encapsulation dot1Q 10")
    assert out.startswith("%"), out


def test_router_on_a_stick_ping_between_vlans():
    net, _ = build_router_on_a_stick()
    assert net.devices["R1"].interfaces["GigabitEthernet0/0.10"].dot1q_vlan == 10
    result = net.ping("PC1", "10.0.20.10", count=1)
    assert result["received"] == 1, result


def test_running_config_includes_encapsulation():
    net, r1 = build_router_on_a_stick()
    run_text = r1.execute("show running-config")
    assert "interface GigabitEthernet0/0.10" in run_text
    assert "encapsulation dot1Q 10" in run_text
    replay = r1._running_config_lines()
    assert "encapsulation dot1Q 10" in replay


def test_subinterface_cannot_be_cabled():
    net, _ = build_router_on_a_stick()
    r1 = net.devices["R1"]
    sub = r1.interfaces["GigabitEthernet0/0.10"]
    pc = net.devices["PC1"]
    ok, reason = cables.can_pair("copper-straight", r1, sub, pc, pc.primary)
    assert not ok
    assert "Subinterface" in reason


def test_snapshot_restore_keeps_subinterfaces():
    from app.workspace import Workspace

    net, _ = build_router_on_a_stick()
    w = Workspace()
    w.net = net
    w.positions = {name: {"x": 0, "y": 0} for name in net.devices}
    snap = w.snapshot()

    w2 = Workspace()
    w2.restore(snap)
    r1 = w2.net.devices["R1"]
    sub = r1.interfaces.get("GigabitEthernet0/0.10")
    assert sub is not None, list(r1.interfaces)
    assert sub.dot1q_vlan == 10
    assert sub.parent == "GigabitEthernet0/0"
    # No phantom ports were created from the subinterface count.
    assert "GigabitEthernet0/1" not in r1.interfaces
    result = w2.net.ping("PC1", "10.0.20.10", count=1)
    assert result["received"] == 1, result
