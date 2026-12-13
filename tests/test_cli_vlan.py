import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import Network  # noqa: E402
from app.engine.cli import CLISession  # noqa: E402


def _switch_session():
    net = Network()
    net.add_switch("SW1", ports=4)
    cli = CLISession(net.devices["SW1"], net)
    cli.execute("enable")
    cli.execute("configure terminal")
    return net, cli


def test_vlan_command_enters_config_vlan_mode():
    _, cli = _switch_session()
    out = cli.execute("vlan 10")
    assert out == ""
    assert cli.prompt == "SW1(config-vlan)#"
    cli.execute("name HR")
    assert cli.prompt == "SW1(config-vlan)#"


def test_vlan_name_is_saved_and_shown():
    net, cli = _switch_session()
    cli.execute("vlan 10")
    cli.execute("name HR")
    assert net.devices["SW1"].vlans[10] == "HR"
    cli.execute("exit")
    assert cli.prompt == "SW1(config)#"
    cli.execute("end")
    assert cli.prompt == "SW1#"
    out = cli.execute("show vlan brief")
    assert "HR" in out
    assert "10" in out


def test_vlan_range_applies_name_and_allows_global_commands():
    net, cli = _switch_session()
    cli.execute("vlan 10,20")
    cli.execute("name SALES")
    assert net.devices["SW1"].vlans[10] == "SALES"
    assert net.devices["SW1"].vlans[20] == "SALES"
    # A global command typed from config-vlan should be accepted (IOS behaviour).
    cli.execute("interface FastEthernet0/1")
    assert cli.prompt == "SW1(config-if)#"
    assert cli.iface.name == "FastEthernet0/1"


def test_vlan_help_lists_name():
    _, cli = _switch_session()
    cli.execute("vlan 10")
    out = cli.execute("?")
    assert "name" in out
    assert "Set the VLAN name" in out


def test_running_config_includes_and_replays_vlan_name():
    net, cli = _switch_session()
    cli.execute("vlan 10")
    cli.execute("name HR")
    cli.execute("end")
    run = cli.execute("show running-config")
    assert "vlan 10" in run
    assert "name HR" in run

    net2 = Network()
    net2.add_switch("SW2", ports=4)
    replay = CLISession(net2.devices["SW2"], net2)
    for line in cli._running_config_lines():
        out = replay.execute(line)
        assert not out.startswith("%"), (line, out)
    assert net2.devices["SW2"].vlans[10] == "HR"

