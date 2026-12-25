"""A small Cisco IOS-like command interpreter.

This is intentionally pragmatic, not a full IOS clone: it covers the CCNA-level
commands needed to configure and inspect the simulated devices. Each device has
its own CLISession holding the current mode and selected interface.
"""

from __future__ import annotations

import ipaddress
import re
from typing import TYPE_CHECKING, List, Optional

from . import bgp as bgp_mod
from . import clihelp
from . import igp as igp_mod
from .acl import AclEntry
from .models import DhcpPool, Host, Router, Switch

if TYPE_CHECKING:
    from .simulator import Network

USER, PRIV, CONFIG, CONFIG_IF = "user", "priv", "config", "config-if"
CONFIG_DHCP, CONFIG_ROUTER = "config-dhcp", "config-router"
CONFIG_ACL = "config-acl"
CONFIG_LINE = "config-line"
CONFIG_VLAN = "config-vlan"


def _is_ipv4(token: str) -> bool:
    if "." not in token:
        return False
    try:
        ipaddress.IPv4Address(token)
        return True
    except ValueError:
        return False


_ADDR_KEYWORDS = {"any", "host", "eq", "log"}


def _parse_addr_spec(toks: List[str]) -> tuple:
    """Parse a Cisco address spec, returning (addr, wildcard, remaining)."""
    if not toks:
        raise ValueError("Incomplete command")
    if toks[0] == "any":
        return "0.0.0.0", "255.255.255.255", toks[1:]
    if toks[0] == "host":
        if len(toks) < 2:
            raise ValueError("Incomplete command")
        return toks[1], "0.0.0.0", toks[2:]
    addr = toks[0]
    if len(toks) > 1 and _is_ipv4(toks[1]) and toks[1] not in _ADDR_KEYWORDS:
        return addr, toks[1], toks[2:]
    return addr, "0.0.0.0", toks[1:]


def _match(token: str, *options: str) -> Optional[str]:
    """Cisco-style unique-prefix matching for a single keyword."""
    token = token.lower()
    hits = [o for o in options if o.startswith(token)]
    return hits[0] if len(hits) == 1 else (token if token in options else None)


def _split_v6_prefix(spec: str) -> tuple:
    """Split 'INPUT/len' into (network, prefixlen); default /64 when omitted."""
    if "/" in spec:
        addr, plen = spec.split("/", 1)
        return addr, int(plen)
    return spec, 64


def _classful_prefix(addr: str) -> int:
    """Classful network mask length for a classful IGP `network` statement."""
    first = int(addr.split(".")[0])
    if first < 128:
        return 8
    if first < 192:
        return 16
    return 24


def _split_v4_prefix(spec: str) -> tuple:
    """Split 'a.b.c.d/len' or 'a.b.c.d mask' style into (network, prefixlen)."""
    if "/" in spec:
        addr, plen = spec.split("/", 1)
        return addr, int(plen)
    return spec, 24


def _expand_vlan_list(spec: str) -> list:
    """Expand '10', '10,20' or '10-12' into a list of vlan ids."""
    out = []
    for part in spec.split(","):
        if "-" in part:
            lo, hi = part.split("-", 1)
            out.extend(range(int(lo), int(hi) + 1))
        elif part.strip().isdigit():
            out.append(int(part))
    return out


class CLISession:
    def __init__(self, device, network: "Network"):
        self.device = device
        self.network = network
        self.mode = USER
        self.iface = None  # selected interface in config-if
        self.iface_range = []  # selected interfaces for interface range
        self.pool = None  # selected DHCP pool in config-dhcp
        self.acl_name = None  # selected ACL in config-acl
        self.router_proto = "ospf"  # protocol of the current config-router block
        self.line_id = None  # selected line in config-line (e.g. 'vty 0 4')
        self.vlan_ids: list = []  # VLANs selected in config-vlan

    # --------------------------------------------------------------- prompt
    @property
    def prompt(self) -> str:
        h = self.device.hostname
        if self.mode == USER:
            return f"{h}>"
        if self.mode == PRIV:
            return f"{h}#"
        if self.mode == CONFIG:
            return f"{h}(config)#"
        if self.mode == CONFIG_IF:
            return f"{h}(config-if)#"
        if self.mode == CONFIG_DHCP:
            return f"{h}(dhcp-config)#"
        if self.mode == CONFIG_ROUTER:
            return f"{h}(config-router)#"
        if self.mode == CONFIG_ACL:
            kind = self.device.acls.get(self.acl_name, {}).get("kind", "standard")
            tag = "std" if kind == "standard" else "ext"
            return f"{h}(config-{tag}-nacl)#"
        if self.mode == CONFIG_LINE:
            return f"{h}(config-line)#"
        if self.mode == CONFIG_VLAN:
            return f"{h}(config-vlan)#"
        return f"{h}#"

    def export_state(self) -> dict:
        pool = self.pool
        if pool is not None and not isinstance(pool, str):
            pool = getattr(pool, "name", None)
        return {
            "mode": self.mode,
            "iface": self.iface.name if self.iface is not None else None,
            "pool": pool,
            "acl_name": self.acl_name,
            "router_proto": self.router_proto,
            "line_id": self.line_id,
            "vlan_ids": list(self.vlan_ids),
        }

    def import_state(self, state: dict) -> None:
        mode = state.get("mode")
        if mode in {USER, PRIV, CONFIG, CONFIG_IF, CONFIG_DHCP, CONFIG_ROUTER, CONFIG_ACL, CONFIG_LINE, CONFIG_VLAN}:
            self.mode = mode
        iface_name = state.get("iface")
        self.iface = self.device.interfaces.get(iface_name) if iface_name else None
        pool = state.get("pool")
        if isinstance(pool, str):
            self.pool = getattr(self.device, "dhcp_pools", {}).get(pool)
        else:
            self.pool = pool
        self.acl_name = state.get("acl_name")
        self.router_proto = state.get("router_proto", "ospf")
        self.line_id = state.get("line_id")
        self.vlan_ids = [int(v) for v in state.get("vlan_ids", [])]
        # sanity: if referenced objects missing, fall back safely
        if self.mode == CONFIG_IF and self.iface is None:
            self.mode = CONFIG
        if self.mode == CONFIG_DHCP and (not self.pool or self.pool not in getattr(self.device, "dhcp_pools", {})):
            self.mode = CONFIG
            self.pool = None
        if self.mode == CONFIG_ACL and (not self.acl_name or self.acl_name not in getattr(self.device, "acls", {})):
            self.mode = CONFIG
            self.acl_name = None
        if self.mode == CONFIG_LINE and (not self.line_id or not isinstance(getattr(self.device, "vty_lines", None), dict) or self.line_id not in self.device.vty_lines):
            self.mode = CONFIG
            self.line_id = None
        if self.mode == CONFIG_VLAN and not all(v in getattr(self.device, "vlans", {}) for v in self.vlan_ids):
            self.mode = CONFIG
            self.vlan_ids = []

    # --------------------------------------------------------------- execute
    def execute(self, line: str) -> str:
        # Cisco-style context help: any line containing '?' shows what may be
        # typed here, without executing anything (the buffer is preserved by
        # the console UI). Handle before stripping so 'ip address ?' works.
        if "?" in line:
            help_text = clihelp.context_help(self.mode, self.device, line)
            if help_text is not None:
                return help_text
        line = line.strip()
        if not line:
            return ""
        parts = line.split()
        head = parts[0].lower()

        _config_modes = (CONFIG, CONFIG_IF, CONFIG_DHCP, CONFIG_ROUTER, CONFIG_ACL, CONFIG_LINE, CONFIG_VLAN)
        # universal navigation
        if head in ("exit", "quit"):
            return self._exit()
        if head == "end":
            self.mode = PRIV if self.mode in _config_modes else self.mode
            self.iface = None
            self.pool = None
            self.acl_name = None
            self.line_id = None
            self.vlan_ids = []
            return ""
        if head == "help":
            return ("Context help: type '?' on its own to list commands, or "
                    "'<command> ?' to see the next option (e.g. 'ip address ?').")

        try:
            if self.mode == USER:
                return self._user(parts)
            if self.mode == PRIV:
                return self._priv(parts)
            if self.mode == CONFIG:
                return self._config(parts)
            if self.mode == CONFIG_IF:
                return self._config_if(parts)
            if self.mode == CONFIG_DHCP:
                return self._config_dhcp(parts)
            if self.mode == CONFIG_ROUTER:
                return self._config_router(parts)
            if self.mode == CONFIG_ACL:
                return self._config_acl(parts)
            if self.mode == CONFIG_LINE:
                return self._config_line(parts)
            if self.mode == CONFIG_VLAN:
                return self._config_vlan(parts)
        except ValueError as exc:
            return f"% {exc}"
        return "% Invalid input - type ? for a list of commands"

    # ----------------------------------------------------------------- modes
    def _exit(self) -> str:
        if self.mode in (CONFIG_IF, CONFIG_DHCP, CONFIG_ROUTER, CONFIG_ACL, CONFIG_LINE, CONFIG_VLAN):
            self.mode = CONFIG
            self.iface = None
            self.iface_range = []
            self.pool = None
            self.acl_name = None
            self.line_id = None
            self.vlan_ids = []
        elif self.mode == CONFIG:
            self.mode = PRIV
        elif self.mode == PRIV:
            self.mode = USER
        return ""

    def _user(self, parts):
        cmd = _match(parts[0], "enable", "ping", "traceroute", "tracert", "show", "exit", "ipconfig", "nslookup", "arp", "tcping", "telnet", "netstat")
        if cmd == "enable":
            self.mode = PRIV
            return ""
        if cmd == "ping":
            return self._ping(parts)
        if cmd in ("traceroute", "tracert"):
            return self._traceroute(parts)
        if cmd == "ipconfig":
            return self._ipconfig(parts)
        if cmd == "nslookup":
            return self._nslookup(parts)
        if cmd == "arp":
            return self._arp_cmd(parts)
        if cmd in ("tcping", "telnet"):
            return self._tcping(parts)
        if cmd == "netstat":
            return self._netstat(parts)
        if cmd == "show":
            return self._show(parts)
        return "% Invalid input - type ? for a list of commands"

    def _priv(self, parts):
        cmd = _match(parts[0], "configure", "ping", "traceroute", "tracert", "show", "disable",
                     "write", "copy", "reload", "clear", "ipconfig", "nslookup", "arp", "tcping", "telnet", "netstat")
        if cmd == "configure":
            self.mode = CONFIG
            return "Enter configuration commands, one per line. End with CNTL/Z."
        if cmd == "disable":
            self.mode = USER
            return ""
        if cmd == "ping":
            return self._ping(parts)
        if cmd in ("traceroute", "tracert"):
            return self._traceroute(parts)
        if cmd == "ipconfig":
            return self._ipconfig(parts)
        if cmd == "nslookup":
            return self._nslookup(parts)
        if cmd == "arp":
            return self._arp_cmd(parts)
        if cmd in ("tcping", "telnet"):
            return self._tcping(parts)
        if cmd == "netstat":
            return self._netstat(parts)
        if cmd == "clear":
            return self._clear(parts)
        if cmd == "show":
            return self._show(parts)
        if cmd == "copy":
            if len(parts) >= 3 and parts[1].lower().startswith('run') and parts[2].lower().startswith('start'):
                self.network.startup_configs[self.device.name] = self._running_config_lines()
                return "Destination filename [startup-config]?\nBuilding configuration...\n[OK]"
            if len(parts) >= 3 and parts[1].lower().startswith('start') and parts[2].lower().startswith('run'):
                cfg = (getattr(self.network, 'startup_configs', {}) or {}).get(self.device.name)
                if not cfg:
                    return "% startup-config not present"
                for line in cfg:
                    self.execute(line)
                return "[OK]"
            raise ValueError("Incomplete command")
        if cmd == "write":
            self.network.startup_configs[self.device.name] = self._running_config_lines()
            return "Building configuration...\n[OK]"
        if cmd == "reload":
            return "Reload requested. (simulated: use copy startup-config running-config to restore)"
        return "% Invalid input - type ? for a list of commands"

    def _config(self, parts):
        if parts[0].lower() == "do" and len(parts) > 1:
            return self._priv(parts[1:])
        cmd = _match(parts[0], "hostname", "interface", "ip", "ipv6", "no",
                     "spanning-tree", "vlan", "router", "access-list",
                     "aaa", "username", "zone-pair", "zone", "crypto", "dot1x", "line",
                     "banner", "enable", "service", "do")
        if cmd in ("aaa", "username", "zone-pair", "zone", "crypto", "dot1x"):
            return self._config_security(parts)
        if cmd == "ipv6":
            return self._config_ipv6(parts)
        if cmd == "access-list":
            return self._numbered_acl(parts)
        if cmd == "spanning-tree":
            return self._spanning_tree(parts)
        if cmd == "vlan":
            if not isinstance(self.device, Switch):
                raise ValueError("vlan database only valid on a switch")
            if len(parts) < 2:
                raise ValueError("Incomplete command")
            ids = _expand_vlan_list(parts[1])
            if not ids:
                raise ValueError("Incomplete command")
            for vid in ids:
                if not 1 <= vid <= 4094:
                    raise ValueError(f"VLAN id {vid} out of range (1-4094)")
                self.device.vlans.setdefault(vid, f"VLAN{vid:04d}")
            self.vlan_ids = ids
            self.mode = CONFIG_VLAN
            return ""
        if cmd == "router":
            return self._router_proto(parts)
        if cmd == "line":
            return self._config_line_enter(parts)
        if cmd == "hostname":
            if len(parts) < 2:
                raise ValueError("Incomplete command")
            self.device.hostname = parts[1]
            return ""
        if cmd == "banner":
            if len(parts) >= 3 and parts[1].lower().startswith("motd"):
                self.device.banner_motd = " ".join(parts[2:]).strip()
                return ""
            raise ValueError("Incomplete command")
        if cmd == "enable":
            if len(parts) >= 3 and parts[1].lower() in ("secret", "password"):
                val = " ".join(parts[2:])
                if parts[1].lower() == "secret":
                    self.device.enable_secret = val
                else:
                    self.device.enable_password = val
                return ""
            raise ValueError("Incomplete command")
        if cmd == "service":
            if len(parts) >= 2 and "password-encryption".startswith(parts[-1].lower()):
                self.device.service_password_encryption = True
                return ""
            # accept common service commands as no-op
            if len(parts) >= 2:
                return ""
            raise ValueError("Incomplete command")
        if cmd == "interface":
            if len(parts) < 2:
                raise ValueError("Incomplete command")
            # interface range fa0/1 - 10  |  interface range fa0/1-10
            if len(parts) >= 3 and _match(parts[1], "range") == "range":
                names = self._expand_interface_range(" ".join(parts[2:]))
                ifaces = []
                for nm in names:
                    iface = self.device.get_interface(nm)
                    if iface is None:
                        iface = self._ensure_subinterface(nm)
                    if iface is None:
                        iface = self._ensure_svi(nm)
                    # Skip ports that do not exist on this model so a broad
                    # range like fa0/1-10 still works on a smaller switch.
                    if iface is not None:
                        ifaces.append(iface)
                if not ifaces:
                    raise ValueError(f"Invalid interface range ({names[0]})")
                self.iface = ifaces[0]
                self.iface_range = ifaces
                self.mode = CONFIG_IF
                return ""
            name = " ".join(parts[1:])
            iface = self.device.get_interface(name)
            if iface is None:
                iface = self._ensure_subinterface(name)
            if iface is None:
                iface = self._ensure_svi(name)
            if iface is None:
                iface = self._ensure_serial(name)
            if iface is None:
                raise ValueError(f"Invalid interface {name}")
            self.iface = iface
            self.iface_range = []
            self.mode = CONFIG_IF
            return ""
        if cmd == "ip":
            return self._config_ip(parts)
        if cmd == "no":
            return self._config_no(parts)
        return "% Invalid input - type ? for a list of commands"

    def _ensure_subinterface(self, raw_name):
        """Create a router subinterface like GigabitEthernet0/0.10 on demand."""
        if not isinstance(self.device, Router):
            return None
        compact = raw_name.replace(" ", "")
        if "." not in compact:
            return None
        base_part, sub_part = compact.rsplit(".", 1)
        if not sub_part.isdigit():
            return None
        number = int(sub_part)
        if not 1 <= number <= 4094:
            raise ValueError("Subinterface number must be between 1 and 4094")
        base = self.device.get_interface(base_part)
        if base is None or getattr(base, "parent", None) is not None:
            return None
        name = f"{base.name}.{number}"
        existing = self.device.interfaces.get(name)
        if existing is not None:
            return existing
        # Subinterfaces are administratively up by default in IOS; the parent
        # still has to be brought up with `no shutdown`.
        return self.device.add_interface(name, parent=base.name, enabled=True)

    def _ensure_svi(self, raw_name):
        """Create a switch SVI like Vlan10 on demand."""
        if not isinstance(self.device, Switch):
            return None
        name = " ".join(raw_name.split()).strip()
        m = re.match(r"^vlan\s*(\d+)$", name, re.IGNORECASE)
        if not m:
            return None
        vid = int(m.group(1))
        if not 1 <= vid <= 4094:
            raise ValueError("VLAN id must be between 1 and 4094")
        canonical = f"Vlan{vid}"
        existing = self.device.get_interface(canonical)
        if existing is not None:
            return existing
        # create SVI; enabled False until 'no shutdown'
        return self.device.add_interface(canonical, enabled=False, vlan=vid)

    def _ensure_serial(self, raw_name):
        """Create a router serial interface like Serial0/0/0 on demand."""
        if not isinstance(self.device, Router):
            return None
        name = " ".join(raw_name.split()).strip()
        m = re.match(r"^(?:serial|se|s)\s*(\d+(?:/\d+)*)$", name, re.IGNORECASE)
        if not m:
            return None
        canonical = f"Serial{m.group(1)}"
        existing = self.device.get_interface(canonical)
        if existing is not None:
            return existing
        return self.device.add_interface(canonical, enabled=False)

    def _config_vlan(self, parts):
        cmd = _match(parts[0], "name", "no", "state", "mtu", "shutdown")
        if cmd == "name":
            if len(parts) < 2:
                raise ValueError("Incomplete command")
            name = " ".join(parts[1:])[:32]
            for vid in self.vlan_ids:
                self.device.vlans[vid] = name
            return ""
        if cmd == "no":
            if len(parts) >= 2 and _match(parts[1], "name") == "name":
                for vid in self.vlan_ids:
                    self.device.vlans[vid] = f"VLAN{vid:04d}"
                return ""
            if len(parts) >= 2 and _match(parts[1], "shutdown") == "shutdown":
                return ""
            raise ValueError("Incomplete command")
        if cmd == "mtu":
            if len(parts) < 2 or not parts[1].isdigit():
                raise ValueError("Incomplete command")
            if not 1500 <= int(parts[1]) <= 9216:
                raise ValueError("MTU must be between 1500 and 9216")
            return ""
        if cmd == "shutdown":
            return ""
        if cmd == "state":
            if len(parts) >= 2 and _match(parts[1], "active", "suspend") in ("active", "suspend"):
                return ""
            raise ValueError("Incomplete command")
        # IOS lets you type a global/config command from a submode (this is how
        # `vlan 10` followed directly by `interface ...` works); drop back to
        # global config and run it there instead of rejecting it.
        self.mode = CONFIG
        self.vlan_ids = []
        return self._config(parts)

    def _config_ip(self, parts):
        if len(parts) == 2 and parts[1].lower() == "routing":
            if not isinstance(self.device, Router):
                raise ValueError("ip routing only valid on a router")
            self.device.ip_routing = True
            return ""
        if len(parts) >= 3 and _match(parts[1], "default-gateway") == "default-gateway":
            self.device.gateway = parts[2]
            return ""
        if len(parts) >= 5 and _match(parts[1], "route") == "route":
            if not isinstance(self.device, Router):
                raise ValueError("ip route only valid on a router")
            network, mask, next_hop = parts[2], parts[3], parts[4]
            prefix = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen if "." in mask else int(mask)
            self.device.static_routes.append((network, prefix, next_hop))
            self.network.compute_dynamic_routes()
            return ""
        # ip dhcp snooping [vlan <id>]  (switch global) — checked before pool
        if (len(parts) >= 3 and _match(parts[1], "dhcp") == "dhcp"
                and _match(parts[2], "snooping") == "snooping"):
            return self._ip_dhcp_snooping(parts)
        if len(parts) >= 3 and _match(parts[1], "dhcp") == "dhcp":
            return self._ip_dhcp(parts)
        # ip arp inspection vlan <id>  (switch global)
        if (len(parts) >= 4 and _match(parts[1], "arp") == "arp"
                and _match(parts[2], "inspection") == "inspection"):
            if not isinstance(self.device, Switch):
                raise ValueError("ip arp inspection only valid on a switch")
            if _match(parts[3], "vlan") == "vlan" and len(parts) >= 5:
                self.device.dai = True
                for v in _expand_vlan_list(parts[4]):
                    self.device.dai_vlans.add(v)
                return ""
            raise ValueError("Incomplete command")
        # ip ips signature <id> <icmp|udp|ip> [type <n>|port <n>] <alert|drop> [name <NAME>]
        if len(parts) >= 2 and _match(parts[1], "ips") == "ips":
            return self._ip_ips(parts)
        if len(parts) >= 2 and _match(parts[1], "access-list") == "access-list":
            return self._named_acl_header(parts)
        if len(parts) >= 2 and _match(parts[1], "nat") == "nat":
            return self._ip_nat(parts)
        raise ValueError("Incomplete command")

    def _ip_ips(self, parts):
        if not isinstance(self.device, Router):
            raise ValueError("ip ips only valid on a router")
        if len(parts) < 5 or _match(parts[2], "signature") != "signature":
            raise ValueError("ip ips signature <id> <icmp|udp|ip> [type/port <n>] <alert|drop> [name <n>]")
        sig = {"id": parts[3], "proto": _match(parts[4], "icmp", "udp", "tcp", "ip"), "action": "alert"}
        if sig["proto"] is None:
            raise ValueError("signature proto must be icmp|udp|tcp|ip")
        rest = parts[5:]
        i = 0
        while i < len(rest):
            tok = _match(rest[i], "type", "port", "alert", "drop", "name")
            if tok == "type" and i + 1 < len(rest):
                sig["icmp_type"] = int(rest[i + 1])
                i += 2
            elif tok == "port" and i + 1 < len(rest):
                sig["port"] = int(rest[i + 1])
                i += 2
            elif tok in ("alert", "drop"):
                sig["action"] = tok
                i += 1
            elif tok == "name" and i + 1 < len(rest):
                sig["name"] = rest[i + 1]
                i += 2
            else:
                i += 1
        self.device.ips_signatures.append(sig)
        return ""

    def _config_security(self, parts):
        cmd = _match(parts[0], "aaa", "username", "zone-pair", "zone", "crypto", "dot1x")
        if cmd == "aaa":
            if isinstance(self.device, Router):
                self.device.aaa_enabled = True
            return ""  # aaa new-model / authentication lists accepted
        if cmd == "username" and len(parts) >= 4 and _match(parts[2], "password", "secret"):
            if isinstance(self.device, (Router, Switch)):
                self.device.aaa_users[parts[1]] = parts[3]
            return ""
        if cmd == "dot1x":
            if (isinstance(self.device, Switch) and len(parts) >= 2
                    and _match(parts[1], "system-auth-control") == "system-auth-control"):
                self.device.dot1x_system = True
            return ""
        if cmd == "zone":
            return ""  # zone security <name>: zones are applied on interfaces
        if cmd == "zone-pair":
            self._require_router("zone-pair")
            toks = parts[1:]
            if toks and _match(toks[0], "security") == "security":
                toks = toks[1:]
            if len(toks) >= 3:
                action = _match(toks[2], "permit", "inspect", "deny")
                if action is None:
                    raise ValueError("zone-pair action must be permit|inspect|deny")
                self.device.zone_pairs[(toks[0], toks[1])] = action
                return ""
            raise ValueError("zone-pair security <src> <dst> <permit|inspect|deny>")
        if cmd == "crypto":
            self._require_router("crypto")
            toks = parts[1:]
            if toks and _match(toks[0], "tunnel") == "tunnel" and len(toks) >= 4:
                ln, lp = _split_v4_prefix(toks[2])
                rn, rp = _split_v4_prefix(toks[3])
                self.device.crypto_tunnels.append({
                    "peer": toks[1], "local_net": ln, "local_prefix": lp,
                    "remote_net": rn, "remote_prefix": rp,
                })
                return ""
            raise ValueError("crypto tunnel <peer> <local/len> <remote/len>")
        return ""

    def _ip_dhcp_snooping(self, parts):
        if not isinstance(self.device, Switch):
            raise ValueError("ip dhcp snooping only valid on a switch")
        self.device.dhcp_snooping = True
        if len(parts) >= 5 and _match(parts[3], "vlan") == "vlan":
            for v in _expand_vlan_list(parts[4]):
                self.device.dhcp_snoop_vlans.add(v)
        return ""

    def _config_ipv6(self, parts):
        # ipv6 unicast-routing (enable v6 forwarding) - accepted, no state needed
        if len(parts) >= 2 and _match(parts[1], "unicast-routing") == "unicast-routing":
            return ""
        # ipv6 route <prefix>/<len> <next-hop>
        if len(parts) >= 4 and _match(parts[1], "route") == "route":
            if not isinstance(self.device, Router):
                raise ValueError("ipv6 route only valid on a router")
            net, prefix = _split_v6_prefix(parts[2])
            self.device.static_routes6.append((net, prefix, parts[3]))
            return ""
        # ipv6 default-gateway <addr> (host)
        if len(parts) >= 3 and _match(parts[1], "default-gateway") == "default-gateway":
            if not isinstance(self.device, Host):
                raise ValueError("ipv6 default-gateway only valid on a host")
            self.device.gateway6 = parts[2]
            return ""
        raise ValueError("Incomplete command")

    # -------------------------------------------------------------- ACL (cfg)
    def _require_router(self, feature: str) -> "Router":
        if not isinstance(self.device, Router):
            raise ValueError(f"{feature} only valid on a router")
        return self.device

    def _require_switch_iface(self, feature: str):
        if not isinstance(self.device, Switch):
            raise ValueError(f"{feature} only valid on a switch")
        if self.iface is None:
            raise ValueError("not in interface configuration mode")

    def _numbered_acl(self, parts):
        """access-list <n> {permit|deny} ... (standard 1-99/1300-1999, ext 100-199/2000-2699)."""
        self._require_router("access-list")
        if len(parts) < 4 or not parts[1].isdigit():
            raise ValueError("Incomplete command")
        num = int(parts[1])
        kind = "extended" if (100 <= num <= 199 or 2000 <= num <= 2699) else "standard"
        action = _match(parts[2], "permit", "deny")
        if action not in ("permit", "deny"):
            raise ValueError("expected permit or deny")
        acl = self.device.acls.setdefault(parts[1], {"kind": kind, "entries": []})
        entry = self._build_acl_entry(kind, action, parts[3:])
        acl["entries"].append(entry)
        return ""


    def _config_line_enter(self, parts):
        # line vty 0 4 | line console 0
        if len(parts) < 2:
            raise ValueError("Incomplete command")
        line_type = _match(parts[1], "vty", "console")
        if line_type == "vty":
            if len(parts) < 4:
                raise ValueError("Incomplete command")
            start, end = parts[2], parts[3]
            line_id = f"vty {start} {end}"
        elif line_type == "console":
            line_id = "console 0"
        else:
            raise ValueError("Unsupported line type (use line vty 0 4 or line console 0)")
        if not hasattr(self.device, "vty_lines") or self.device.vty_lines is None:
            self.device.vty_lines = {}
        self.device.vty_lines.setdefault(line_id, {
            "password": None,
            "login": False,
            "transport_input": None,
            "access_class_in": None,
            "access_class_out": None,
        })
        self.line_id = line_id
        self.mode = CONFIG_LINE
        return ""

    def _config_line(self, parts):
        cmd = _match(parts[0], "password", "login", "transport", "access-class", "no")
        if self.line_id is None:
            self.line_id = "vty 0 4"
        if not hasattr(self.device, "vty_lines") or self.device.vty_lines is None:
            self.device.vty_lines = {}
        line = self.device.vty_lines.setdefault(self.line_id, {
            "password": None, "login": False, "transport_input": None,
            "access_class_in": None, "access_class_out": None,
        })
        if cmd == "password":
            if len(parts) < 2:
                raise ValueError("Incomplete command")
            # supports: password <pw>  OR password 7 <pw>
            if len(parts) >= 3 and parts[1] in ("0", "7"):
                line["password"] = parts[2]
            else:
                line["password"] = parts[1]
            return ""
        if cmd == "login":
            # login / login local
            line["login"] = True
            line["login_local"] = (len(parts) >= 2 and _match(parts[1], "local") == "local")
            return ""
        if cmd == "transport":
            # transport input ssh|telnet|all|none|ssh telnet...
            if len(parts) >= 3 and _match(parts[1], "input") == "input":
                vals = [p.lower() for p in parts[2:]]
                allowed = {"ssh", "telnet", "all", "none"}
                if not vals or any(v not in allowed for v in vals):
                    raise ValueError("transport input must be ssh|telnet|all|none")
                line["transport_input"] = vals
                return ""
            raise ValueError("Incomplete command")
        if cmd == "access-class":
            # access-class <name|num> in|out
            if len(parts) < 3:
                raise ValueError("Incomplete command")
            acl_name = parts[1]
            direction = _match(parts[2], "in", "out")
            if direction == "in":
                line["access_class_in"] = acl_name
            elif direction == "out":
                line["access_class_out"] = acl_name
            else:
                raise ValueError("access-class direction must be in or out")
            return ""
        if cmd == "no":
            if len(parts) >= 2 and _match(parts[1], "login") == "login":
                line["login"] = False
                line["login_local"] = False
                return ""
            if len(parts) >= 2 and _match(parts[1], "password") == "password":
                line["password"] = None
                return ""
            if len(parts) >= 3 and _match(parts[1], "access-class") == "access-class":
                # no access-class <acl> in/out
                direction = _match(parts[-1], "in", "out")
                if direction == "in":
                    line["access_class_in"] = None
                elif direction == "out":
                    line["access_class_out"] = None
                return ""
            return ""
        return "% Invalid input - type ? for a list of commands"
    def _named_acl_header(self, parts):
        """ip access-list standard|extended NAME -> enter config-acl."""
        self._require_router("ip access-list")
        kind = _match(parts[2], "standard", "extended") if len(parts) >= 3 else None
        if kind not in ("standard", "extended") or len(parts) < 4:
            raise ValueError("Incomplete command")
        name = parts[3]
        self.device.acls.setdefault(name, {"kind": kind, "entries": []})
        self.acl_name = name
        self.mode = CONFIG_ACL
        return ""

    def _config_acl(self, parts):
        action = _match(parts[0], "permit", "deny")
        if action not in ("permit", "deny"):
            raise ValueError("expected permit or deny")
        acl = self.device.acls[self.acl_name]
        entry = self._build_acl_entry(acl["kind"], action, parts[1:])
        acl["entries"].append(entry)
        return ""

    def _build_acl_entry(self, kind: str, action: str, toks: list) -> AclEntry:
        if kind == "standard":
            src, wild, _rest = _parse_addr_spec(toks)
            return AclEntry(action=action, proto="_std", src=src, src_wild=wild)
        if not toks:
            raise ValueError("Incomplete command")
        proto = _match(toks[0], "ip", "icmp", "tcp", "udp") or toks[0]
        src, swild, rest = _parse_addr_spec(toks[1:])
        dst, dwild, rest = _parse_addr_spec(rest)
        port_op, port = None, None
        if rest and _match(rest[0], "eq") == "eq" and len(rest) >= 2:
            port_op, port = "eq", int(rest[1])
        return AclEntry(action=action, proto=proto, src=src, src_wild=swild,
                        dst=dst, dst_wild=dwild, dst_port_op=port_op, dst_port=port)

    # -------------------------------------------------------------- NAT (cfg)
    def _ip_nat(self, parts):
        rt = self._require_router("ip nat")
        sub = _match(parts[2], "inside", "outside", "pool") if len(parts) >= 3 else None
        if sub == "pool":
            return self._ip_nat_pool(parts)
        if sub != "inside" or len(parts) < 5 or _match(parts[3], "source") != "source":
            raise ValueError("Incomplete command")
        kind = _match(parts[4], "static", "list")
        if kind == "static" and len(parts) >= 7:
            rt.nat_static.append((parts[5], parts[6]))
            return ""
        if kind == "list" and len(parts) >= 6:
            acl = parts[5]
            rule = {"acl": acl, "pool": None, "interface": None, "overload": False}
            i = 6
            while i < len(parts):
                tok = _match(parts[i], "pool", "interface", "overload")
                if tok == "pool" and i + 1 < len(parts):
                    rule["pool"] = parts[i + 1]
                    i += 2
                elif tok == "interface" and i + 1 < len(parts):
                    rule["interface"] = parts[i + 1]
                    i += 2
                elif tok == "overload":
                    rule["overload"] = True
                    i += 1
                else:
                    i += 1
            rt.nat_dynamic.append(rule)
            return ""
        raise ValueError("Incomplete command")

    def _ip_nat_pool(self, parts):
        rt = self.device
        if len(parts) < 6:
            raise ValueError("Incomplete command")
        name, start, end = parts[3], parts[4], parts[5]
        prefix = 24
        if len(parts) >= 8:
            kw = _match(parts[6], "netmask", "prefix-length")
            if kw == "netmask":
                prefix = ipaddress.IPv4Network(f"0.0.0.0/{parts[7]}").prefixlen
            elif kw == "prefix-length":
                prefix = int(parts[7])
        rt.nat_pools[name] = {"start": start, "end": end, "prefix": prefix}
        return ""

    def _ip_dhcp(self, parts):
        if not isinstance(self.device, Router):
            raise ValueError("DHCP server only valid on a router")
        sub = _match(parts[2], "pool", "excluded-address")
        if sub == "pool" and len(parts) >= 4:
            name = parts[3]
            pool = self.device.dhcp_pools.get(name) or DhcpPool(name=name)
            self.device.dhcp_pools[name] = pool
            self.pool = pool
            self.mode = CONFIG_DHCP
            return ""
        if sub == "excluded-address" and len(parts) >= 4:
            lo = ipaddress.ip_address(parts[3])
            hi = ipaddress.ip_address(parts[4]) if len(parts) >= 5 else lo
            for n in range(int(lo), int(hi) + 1):
                self.device.dhcp_excluded.add(str(ipaddress.ip_address(n)))
            return ""
        raise ValueError("Incomplete command")

    def _config_dhcp(self, parts):
        cmd = _match(parts[0], "network", "default-router", "dns-server")
        if cmd == "network" and len(parts) >= 3:
            self.pool.network = parts[1]
            self.pool.prefix = (
                ipaddress.IPv4Network(f"0.0.0.0/{parts[2]}").prefixlen if "." in parts[2] else int(parts[2])
            )
            return ""
        if cmd == "default-router" and len(parts) >= 2:
            self.pool.gateway = parts[1]
            return ""
        if cmd == "dns-server" and len(parts) >= 2:
            self.pool.dns = parts[1]
            return ""
        raise ValueError("Incomplete command")

    def _router_proto(self, parts):
        if not isinstance(self.device, Router):
            raise ValueError("routing protocols only valid on a router")
        proto = _match(parts[1], "ospf", "bgp", "eigrp", "rip")
        if proto == "rip":
            self.device.rip_enabled = True
            self.router_proto = "rip"
            self.mode = CONFIG_ROUTER
            return ""
        if len(parts) < 3:
            raise ValueError("Incomplete command")
        if proto == "ospf":
            self.device.ospf_pid = int(parts[2])
            self.router_proto = "ospf"
        elif proto == "bgp":
            self.device.bgp_asn = int(parts[2])
            self.router_proto = "bgp"
        elif proto == "eigrp":
            self.device.eigrp_asn = int(parts[2])
            self.router_proto = "eigrp"
        else:
            raise ValueError("only router ospf|bgp|eigrp <id> or router rip is supported")
        self.mode = CONFIG_ROUTER
        return ""

    def _config_router(self, parts):
        if self.router_proto == "bgp":
            return self._config_router_bgp(parts)
        if self.router_proto in ("eigrp", "rip"):
            return self._config_router_igp(parts)
        cmd = _match(parts[0], "network", "no")
        if cmd == "network" and len(parts) >= 5 and _match(parts[3], "area") == "area":
            net, wildcard, area = parts[1], parts[2], int(parts[4])
            # convert wildcard mask (e.g. 0.0.0.255) to a prefix length
            inv = int(ipaddress.ip_address(wildcard))
            prefix = 32 - bin(inv).count("1")
            self.device.ospf_networks.append((net, prefix, area))
            self.network.compute_dynamic_routes()
            return ""
        raise ValueError("Incomplete command")

    def _config_router_igp(self, parts):
        """EIGRP/RIP router-config: network, redistribute, and accepted no-ops."""
        target = self.router_proto  # "eigrp" | "rip"
        cmd = _match(parts[0], "network", "redistribute", "version", "no",
                     "auto-summary", "passive-interface", "default-metric")
        if cmd == "network" and len(parts) >= 2:
            net = parts[1]
            if len(parts) >= 3 and "." in parts[2]:  # EIGRP wildcard mask
                inv = int(ipaddress.ip_address(parts[2]))
                prefix = 32 - bin(inv).count("1")
            else:
                prefix = _classful_prefix(net)
            if target == "eigrp":
                self.device.eigrp_networks.append((net, prefix))
            else:
                self.device.rip_networks.append((net, prefix))
            self.network.compute_dynamic_routes()
            return ""
        if cmd == "redistribute" and len(parts) >= 2:
            src = _match(parts[1], "connected", "static", "ospf", "bgp", "eigrp", "rip")
            if src is None:
                raise ValueError("unsupported redistribute source")
            self.device.redistribute.setdefault(target, set()).add(src)
            self.network.compute_dynamic_routes()
            return ""
        if cmd in ("version", "auto-summary", "passive-interface", "default-metric", "no"):
            return ""  # accepted, no behavioural effect in this model
        raise ValueError("Incomplete command")

    def _config_router_bgp(self, parts):
        cmd = _match(parts[0], "neighbor", "network", "no")
        if cmd == "neighbor" and len(parts) >= 4 and _match(parts[2], "remote-as") == "remote-as":
            self.device.bgp_neighbors.append({"ip": parts[1], "remote_as": int(parts[3])})
            return ""
        if cmd == "network" and len(parts) >= 2:
            net = parts[1]
            if len(parts) >= 4 and _match(parts[2], "mask") == "mask":
                prefix = ipaddress.IPv4Network(f"0.0.0.0/{parts[3]}").prefixlen if "." in parts[3] else int(parts[3])
            else:
                # classful default when no mask given
                prefix = ipaddress.IPv4Network(f"{net}/24", strict=False).prefixlen
            self.device.bgp_networks.append((net, prefix))
            return ""
        raise ValueError("Incomplete command")

    def _config_no(self, parts):
        if len(parts) == 3 and _match(parts[1], "ip") == "ip" and parts[2].lower() == "routing":
            if not isinstance(self.device, Router):
                raise ValueError("ip routing only valid on a router")
            self.device.ip_routing = False
            return ""
        if len(parts) >= 3 and parts[1].lower() == "banner" and parts[2].lower().startswith("motd"):
            self.device.banner_motd = None
            return ""
        if len(parts) >= 3 and parts[1].lower() == "enable" and parts[2].lower() in ("secret","password"):
            if parts[2].lower() == 'secret': self.device.enable_secret = None
            else: self.device.enable_password = None
            return ""
        if len(parts) >= 2 and parts[1].lower() == "service":
            self.device.service_password_encryption = False
            return ""
        if (len(parts) >= 3 and _match(parts[1], "ip") == "ip"
                and _match(parts[2], "default-gateway") == "default-gateway"):
            if not isinstance(self.device, (Host, Switch)):
                raise ValueError("ip default-gateway only valid on a host/switch")
            self.device.gateway = None
            return ""
        if (len(parts) >= 5 and _match(parts[1], "ip") == "ip"
                and _match(parts[2], "route") == "route"):
            if not isinstance(self.device, Router):
                raise ValueError("ip route only valid on a router")
            network, mask, next_hop = parts[3], parts[4], parts[5] if len(parts) >= 6 else None
            prefix = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen if "." in mask else int(mask)
            before = len(getattr(self.device, "static_routes", []))
            self.device.static_routes = [
                r for r in getattr(self.device, "static_routes", [])
                if not (r[0] == network and int(r[1]) == int(prefix) and (next_hop is None or r[2] == next_hop))
            ]
            if len(self.device.static_routes) == before:
                # try loose match without next-hop
                self.device.static_routes = [
                    r for r in getattr(self.device, "static_routes", [])
                    if not (r[0] == network and int(r[1]) == int(prefix))
                ]
            return ""
        if len(parts) >= 2 and _match(parts[1], "hostname") == "hostname":
            self.device.hostname = self.device.name
            return ""
        if len(parts) >= 3 and _match(parts[1], "router") == "router":
            proto = _match(parts[2], "rip", "eigrp", "eirgp", "ospf", "bgp")
            if proto == "eirgp":
                proto = "eigrp"
            if proto == "rip":
                if not isinstance(self.device, Router):
                    raise ValueError("rip only valid on a router")
                self.device.rip_enabled = False
                self.device.rip_networks = []
                self.device.rip_routes = []
                self.device.rip_version = 2
                return ""
            if proto == "eigrp":
                if not isinstance(self.device, Router):
                    raise ValueError("eigrp only valid on a router")
                if len(parts) >= 4:
                    try:
                        asn = int(parts[3])
                    except Exception:
                        asn = None
                    if asn is not None and getattr(self.device, "eigrp_asn", None) not in (None, asn):
                        return ""
                self.device.eigrp_asn = None
                self.device.eigrp_networks = []
                self.device.eigrp_routes = []
                self.network.compute_dynamic_routes()
                return ""
            if proto == "ospf":
                if not isinstance(self.device, Router):
                    raise ValueError("ospf only valid on a router")
                if len(parts) >= 4:
                    try:
                        pid = int(parts[3])
                    except Exception:
                        pid = None
                    if pid is not None and getattr(self.device, "ospf_pid", None) not in (None, pid):
                        return ""
                self.device.ospf_pid = None
                self.device.ospf_networks = []
                self.device.ospf_routes = []
                return ""
            if proto == "bgp":
                if not isinstance(self.device, Router):
                    raise ValueError("bgp only valid on a router")
                self.device.bgp_asn = None
                self.device.bgp_neighbors = []
                self.device.bgp_networks = []
                self.device.bgp_routes = []
                return ""
        return "% Invalid input - type ? for a list of commands"

    def _spanning_tree(self, parts):
        if not isinstance(self.device, Switch):
            raise ValueError("spanning-tree only valid on a switch")
        # spanning-tree mode pvst|rapid-pvst
        if len(parts) >= 3 and _match(parts[1], "mode") == "mode":
            mode = _match(parts[2], "pvst", "rapid-pvst", "mst")
            self.device.stp_mode = "rapid-pvst" if mode == "rapid-pvst" else "pvst"
            return ""
        # spanning-tree vlan <id> priority <n>  /  spanning-tree priority <n>
        toks = parts[1:]
        if toks and _match(toks[0], "vlan") == "vlan":
            toks = toks[2:] if len(toks) >= 2 else []
        if len(toks) >= 2 and _match(toks[0], "priority") == "priority":
            prio = int(toks[1])
            if prio % 4096 != 0:
                raise ValueError("Bridge priority must be a multiple of 4096")
            self.device.bridge_priority = prio
            return ""
        raise ValueError("Incomplete command")

    def _fhrp(self, parts, proto):
        """standby|vrrp <group> {ip <vip> | priority <n> | preempt}."""
        self._require_router("standby/vrrp")
        if self.iface is None:
            raise ValueError("not in interface configuration mode")
        if len(parts) < 3 or not parts[1].isdigit():
            raise ValueError("Incomplete command")
        group = int(parts[1])
        cfg = self.iface.hsrp.setdefault(group, {"vip": None, "priority": 100, "preempt": False, "proto": proto})
        cfg["proto"] = proto
        sub = _match(parts[2], "ip", "priority", "preempt")
        if sub == "ip" and len(parts) >= 4:
            cfg["vip"] = parts[3]
        elif sub == "priority" and len(parts) >= 4:
            cfg["priority"] = int(parts[3])
        elif sub == "preempt":
            cfg["preempt"] = True
        else:
            raise ValueError("Incomplete command")
        return ""

    def _channel_group(self, parts):
        """channel-group <n> [mode active|passive|on|desirable|auto]."""
        if self.iface is None:
            raise ValueError("not in interface configuration mode")
        if len(parts) < 2 or not parts[1].isdigit():
            raise ValueError("Incomplete command")
        self.iface.channel_group = int(parts[1])
        mode = "on"
        if len(parts) >= 4 and _match(parts[2], "mode") == "mode":
            mode = _match(parts[3], "active", "passive", "on", "desirable", "auto") or parts[3]
        self.iface.channel_mode = mode
        return ""

    def _expand_interface_range(self, raw: str):
        # Accept: fa0/1-10, fa0/1 - 10, fastethernet0/1-10, gi0/0/0-2
        s = raw.strip()
        # handle spaces around dash: "fa0/1 - 10"
        s = re.sub(r"\s*-\s*", "-", s)
        m = re.match(r"^(.*?)(\d+)\s*-\s*(\d+)$", s)
        if not m:
            # maybe comma separated
            parts = [p.strip() for p in raw.split(",") if p.strip()]
            return parts if parts else [raw.strip()]
        prefix, a, b = m.group(1), int(m.group(2)), int(m.group(3))
        if b < a or (b - a) > 48:
            raise ValueError("Invalid interface range")
        # prefix includes trailing slash/module like "fa0/" or "GigabitEthernet0/0/"
        return [f"{prefix}{n}" for n in range(a, b + 1)]

    def _config_if(self, parts):
        # apply to all selected range interfaces when active
        if getattr(self, "iface_range", None) and len(self.iface_range) > 1:
            # interface command switches context; don't loop it.
            first = parts[0].lower() if parts else ""
            if first != "interface":
                result = ""
                for iface in list(self.iface_range):
                    self.iface = iface
                    result = self._config_if_one(parts)
                # keep iface as first for prompt consistency
                self.iface = self.iface_range[0]
                return result
        return self._config_if_one(parts)

    def _config_if_one(self, parts):
        if parts[0].lower() == "do" and len(parts) > 1:
            return self._priv(parts[1:])
        cmd = _match(parts[0], "ip", "ipv6", "no", "shutdown", "switchport",
                     "standby", "vrrp", "channel-group",
                     "zone-member", "dot1x", "authentication",
                     "encapsulation", "interface", "clock", "clockrate",
                     "description", "speed", "duplex", "do")
        if cmd == "interface":
            # IOS allows picking another interface directly from config-if.
            self.iface = None
            self.mode = CONFIG
            return self._config(parts)
        if cmd == "encapsulation":
            return self._encapsulation(parts)
        if cmd == "description":
            self.iface.description = " ".join(parts[1:]) if len(parts) > 1 else ""
            return ""
        if cmd == "speed":
            if len(parts) < 2: raise ValueError("Incomplete command")
            self.iface.speed = str(parts[1])
            return ""
        if cmd == "duplex":
            if len(parts) < 2: raise ValueError("Incomplete command")
            self.iface.duplex = str(parts[1]).lower()
            return ""
        if cmd == "zone-member":
            self._require_router("zone-member")
            # zone-member security <zone>
            if len(parts) >= 3 and _match(parts[1], "security") == "security":
                self.iface.zone = parts[2]
                return ""
            raise ValueError("zone-member security <zone>")
        if cmd == "dot1x":
            # dot1x pae authenticator / dot1x port-control auto
            self._require_switch_iface("dot1x")
            if len(parts) >= 2 and _match(parts[1], "port-control") == "port-control":
                self.iface.dot1x = True
            elif len(parts) >= 3 and _match(parts[1], "pae") == "pae":
                self.iface.dot1x = True
            else:
                self.iface.dot1x = True
            return ""
        if cmd == "authentication":
            # authentication port-control auto
            self._require_switch_iface("authentication")
            if len(parts) >= 3 and _match(parts[1], "port-control") == "port-control":
                self.iface.dot1x = True
                return ""
            return ""
        if cmd == "ipv6" and len(parts) >= 3 and _match(parts[1], "address") == "address":
            addr, plen = _split_v6_prefix(parts[2])
            self.iface.set_ipv6(addr, plen)
            return ""
        if cmd in ("standby", "vrrp"):
            return self._fhrp(parts, "vrrp" if cmd == "vrrp" else "hsrp")
        if cmd == "channel-group":
            return self._channel_group(parts)
        if cmd == "ip" and len(parts) >= 3 and _match(parts[1], "address") == "address":
            if parts[2].lower() == "dhcp":
                return self._ip_address_dhcp()
            if len(parts) >= 4:
                self.iface.set_ip(parts[2], parts[3])
                return ""
            raise ValueError("Incomplete command")
        if cmd == "ip" and len(parts) >= 3 and _match(parts[1], "helper-address") == "helper-address":
            if not isinstance(self.device, Router):
                raise ValueError("ip helper-address only valid on a router")
            self.device.helper_addresses[self.iface.name] = parts[2]
            return ""
        if cmd == "ip" and len(parts) >= 4 and _match(parts[1], "access-group") == "access-group":
            direction = _match(parts[3], "in", "out")
            if direction == "in":
                self.iface.acl_in = parts[2]
            elif direction == "out":
                self.iface.acl_out = parts[2]
            else:
                raise ValueError("expected in or out")
            return ""
        if (cmd == "ip" and len(parts) >= 4 and _match(parts[1], "dhcp") == "dhcp"
                and _match(parts[2], "snooping") == "snooping"
                and _match(parts[3], "trust") == "trust"):
            self.iface.dhcp_snoop_trust = True
            return ""
        if (cmd == "ip" and len(parts) >= 4 and _match(parts[1], "arp") == "arp"
                and _match(parts[2], "inspection") == "inspection"
                and _match(parts[3], "trust") == "trust"):
            self.iface.dhcp_snoop_trust = True  # DAI shares the snooping trust state
            return ""
        if (cmd == "ip" and len(parts) >= 3 and _match(parts[1], "verify") == "verify"
                and _match(parts[2], "source") == "source"):
            self.iface.ip_source_guard = True
            return ""
        if cmd == "ip" and len(parts) >= 3 and _match(parts[1], "nat") == "nat":
            if not isinstance(self.device, Router):
                raise ValueError("ip nat only valid on a router")
            role = _match(parts[2], "inside", "outside")
            if role not in ("inside", "outside"):
                raise ValueError("expected inside or outside")
            self.iface.nat_role = role
            return ""
        if cmd == "shutdown":
            self.iface.enabled = False
            return ""
        if cmd == "no" and len(parts) >= 2:
            sub = _match(parts[1], "shutdown", "ip", "encapsulation", "description", "speed", "duplex", "switchport")
            if sub == "shutdown":
                self.iface.enabled = True
                return ""
            if sub == "description":
                self.iface.description = None
                return ""
            if sub == "speed":
                self.iface.speed = None
                return ""
            if sub == "duplex":
                self.iface.duplex = None
                return ""
            if sub == "ip" and len(parts) >= 3 and _match(parts[2], "address") == "address":
                self.iface.ip = None
                self.iface.prefix = None
                return ""
            if sub == "encapsulation" and getattr(self.iface, "parent", None) is not None:
                self.iface.dot1q_vlan = None
                self.iface.dot1q_native = False
                return ""
            if sub == "switchport":
                # basic reset
                if len(parts) >= 4 and parts[2] == 'access' and parts[3] == 'vlan':
                    self.iface.vlan = 1; return ""
                if len(parts) >= 3 and parts[2] == 'mode':
                    self.iface.mode = 'access'; return ""
                if len(parts) >= 5 and parts[2] == 'trunk' and parts[3] == 'native' and parts[4] == 'vlan':
                    self.iface.native_vlan = 1; self.iface.vlan = 1; return ""
                if len(parts) >= 5 and parts[2] == 'trunk' and parts[3] == 'allowed' and parts[4] == 'vlan':
                    self.iface.allowed_vlans = None; return ""
                return ""
        if cmd == "switchport":
            return self._switchport(parts)
        if cmd == "clockrate":
            # accept 'clockrate 64000'
            if len(parts) < 2:
                raise ValueError("Incomplete command")
            self.iface.clock_rate = int(parts[1])
            return ""
        if cmd == "clock":
            # accept 'clock rate 64000'
            if len(parts) >= 3 and _match(parts[1], "rate") == "rate":
                self.iface.clock_rate = int(parts[2])
                return ""
            raise ValueError("Incomplete command")
        return "% Invalid input - type ? for a list of commands"

    def _encapsulation(self, parts):
        """encapsulation dot1Q <vlan> [native] on a router subinterface."""
        if not isinstance(self.device, Router) or self.iface is None or getattr(self.iface, "parent", None) is None:
            raise ValueError("encapsulation dot1Q is only valid on a router subinterface")
        if len(parts) < 3 or _match(parts[1], "dot1q") != "dot1q" or not parts[2].isdigit():
            raise ValueError("Incomplete command: encapsulation dot1Q <vlan> [native]")
        vlan = int(parts[2])
        if not 1 <= vlan <= 4094:
            raise ValueError("VLAN id must be between 1 and 4094")
        self.iface.dot1q_vlan = vlan
        self.iface.dot1q_native = any(_match(t, "native") == "native" for t in parts[3:])
        return ""

    def _switchport(self, parts):
        if not isinstance(self.device, Switch):
            raise ValueError("switchport only valid on a switch")
        if len(parts) >= 4 and _match(parts[1], "access") == "access" and _match(parts[2], "vlan") == "vlan":
            self.iface.vlan = int(parts[3])
            return ""
        if len(parts) >= 3 and _match(parts[1], "mode") == "mode":
            self.iface.mode = _match(parts[2], "access", "trunk") or parts[2]
            return ""
        if (len(parts) >= 5 and _match(parts[1], "trunk") == "trunk"
                and _match(parts[2], "native") == "native" and _match(parts[3], "vlan") == "vlan"):
            v = int(parts[4])
            self.iface.native_vlan = v
            self.iface.vlan = v  # compat
            return ""
        if (len(parts) >= 5 and _match(parts[1], "trunk") == "trunk"
                and _match(parts[2], "allowed") == "allowed" and _match(parts[3], "vlan") == "vlan"):
            action = None
            vals = parts[4]
            if len(parts) >= 6 and parts[4].lower() in ("add", "remove"):
                action = parts[4].lower(); vals = parts[5]
            vids = _expand_vlan_list(vals)
            if action == "add":
                cur = set(self.iface.allowed_vlans) if self.iface.allowed_vlans is not None else set()
                cur.update(vids); self.iface.allowed_vlans = cur
            elif action == "remove":
                cur = set(self.iface.allowed_vlans) if self.iface.allowed_vlans is not None else set(range(1, 1006))
                for v in vids: cur.discard(v)
                self.iface.allowed_vlans = cur
            else:
                self.iface.allowed_vlans = set(vids)
            return ""
        if _match(parts[1], "port-security") == "port-security":
            return self._port_security(parts)
        raise ValueError("Incomplete command")

    def _port_security(self, parts):
        """switchport port-security [maximum N | violation MODE |
        mac-address sticky | mac-address <mac>]."""
        i = self.iface
        if len(parts) == 2:  # bare 'switchport port-security' enables it
            i.port_security = True
            return ""
        sub = _match(parts[2], "maximum", "violation", "mac-address")
        if sub == "maximum" and len(parts) >= 4:
            i.port_security_max = int(parts[3])
        elif sub == "violation" and len(parts) >= 4:
            mode = _match(parts[3], "shutdown", "restrict", "protect")
            if mode is None:
                raise ValueError("violation must be shutdown|restrict|protect")
            i.port_security_violation = mode
        elif sub == "mac-address" and len(parts) >= 4:
            if _match(parts[3], "sticky") == "sticky":
                i.port_security_sticky = True
            else:
                i.port_security_macs.add(parts[3].upper())
        else:
            raise ValueError("Incomplete command")
        i.port_security = True
        return ""

    def _ip_address_dhcp(self):
        if not isinstance(self.device, Host):
            raise ValueError("ip address dhcp is only supported on hosts")
        self.device.dhcp_enabled = True
        self.iface.enabled = True
        lease = self.network.dhcp_request(self.device.name)
        if not lease:
            return "% DHCP: no offer received"
        return f"DHCP: assigned {lease['ip']}/{lease['prefix']}" + (
            f", gateway {lease['gateway']}" if lease.get("gateway") else "")

    # ------------------------------------------------------------------ ping
    def _ping(self, parts):
        if len(parts) < 2:
            raise ValueError("Incomplete command")
        if not isinstance(self.device, Host):
            return "% ping is only supported from hosts in this simulator"
        if ":" in parts[1]:  # IPv6 target
            res = self.network.ping6(self.device.name, parts[1], count=4)
            if not res["ok"]:
                return f"% {res['error']}"
            dots = "!!!!" if res["received"] == res["sent"] else "." * res["sent"]
            return (
                f"Pinging {parts[1]} with 4 packets:\n{dots}\n"
                f"Success rate is {100 - res['loss_pct']:.0f} percent "
                f"({res['received']}/{res['sent']})"
            )
        res = self.network.ping(self.device.name, parts[1], count=4)
        if not res["ok"]:
            return f"% {res['error']}"
        dots = "".join("!" if r["reply"] else "." for r in res["results"])
        shown = parts[1]
        if res.get("target") and res.get("dst") and res["target"] != res["dst"]:
            shown = f"{res['target']} [{res['dst']}]"
        return (
            f"Pinging {shown} with 4 packets:\n{dots}\n"
            f"Success rate is {100 - res['loss_pct']:.0f} percent "
            f"({res['received']}/{res['sent']})"
        )

    # ------------------------------------------------------------ traceroute
    def _traceroute(self, parts):
        if len(parts) < 2:
            raise ValueError("Incomplete command")
        if not isinstance(self.device, Host):
            return "% traceroute is only supported from hosts in this simulator"
        res = self.network.traceroute(self.device.name, parts[1])
        if not res["ok"]:
            return f"% {res['error']}"
        rows = [f"Tracing the route to {res.get('target', parts[1])}" + (f" [{res['dst']}]" if res.get('target') != res.get('dst') else ""), ""]
        for hop in res["hops"]:
            target = hop["hop"] if hop["hop"] else "* * *  Request timed out"
            rows.append(f"  {hop['ttl']:<3} {target}")
        if not res["reached"]:
            rows.append("  (destination not reached)")
        return "\n".join(rows)

    def _ipconfig(self, parts):
        if not isinstance(self.device, Host):
            return "% ipconfig is only supported from hosts in this simulator"
        h = self.device
        iface = h.primary
        lines = ["Windows IP Configuration", "", f"Ethernet adapter {iface.name}:", ""]
        mask = 'Unassigned'
        if getattr(iface, 'prefix', None) is not None:
            try:
                import ipaddress as _ip
                mask = str(_ip.IPv4Network(f'0.0.0.0/{iface.prefix}').netmask)
            except Exception:
                mask = str(iface.prefix)
        lines.append(f"   IPv4 Address. . . . . . . . . . . : {iface.ip or 'Unassigned'}")
        lines.append(f"   Subnet Mask . . . . . . . . . . . : {mask}")
        lines.append(f"   Default Gateway . . . . . . . . . : {h.gateway or ''}")
        lines.append(f"   DNS Server  . . . . . . . . . . . : {getattr(h, 'dns_server', None) or ''}")
        lines.append(f"   MAC Address . . . . . . . . . . . : {iface.mac}")
        if len(parts) > 1 and parts[1].lower() in ("/all", "all"):
            lease = getattr(h, "dhcp_lease", None)
            lines.append(f"   DHCP Enabled. . . . . . . . . . . : {'Yes' if getattr(h, 'dhcp_enabled', False) else 'No'}")
            if lease:
                lines.append(f"   DHCP Lease IP . . . . . . . . . . : {lease.get('ip', '')}")
        return "\n".join(lines)

    def _nslookup(self, parts):
        if len(parts) < 2:
            raise ValueError("Incomplete command")
        if not isinstance(self.device, Host):
            return "% nslookup is only supported from hosts in this simulator"
        res = self.network.nslookup(self.device.name, parts[1])
        if not res.get("ok"):
            return f"% {res.get('error', 'lookup failed')}"
        lines = [f"Server:  {res.get('server', '')}", f"Name:    {res.get('name', parts[1])}"]
        if res.get("address"):
            lines.append(f"Address: {res['address']}")
        else:
            lines.append("*** Non-existent domain")
        return "\n".join(lines)

    def _arp_cmd(self, parts):
        # Windows-style `arp -a` maps to show arp for hosts.
        if not isinstance(self.device, Host):
            return "% arp is only supported from hosts in this simulator"
        return self._show_arp()

    def _tcping(self, parts):
        # Supports: tcping <host> <port>  and  telnet <host> <port>
        if len(parts) < 3:
            name = parts[0].lower() if parts else "tcping"
            if name == "telnet":
                raise ValueError("Incomplete command (usage: telnet <host> <port>)")
            raise ValueError("Incomplete command (usage: tcping <host> <port>)")
        if not isinstance(self.device, Host):
            return f"% {parts[0]} is only supported from hosts in this simulator"
        try:
            port = int(parts[2])
        except Exception:
            raise ValueError("Invalid port")
        res = self.network.tcp_connect(self.device.name, parts[1], port)
        if not res.get("ok"):
            return f"% {res.get('error', 'failed')}"
        target = res.get("target", parts[1])
        dst = res.get("dst", target)
        shown = f"{target} [{dst}]" if target != dst else target
        if parts[0].lower() == "telnet":
            if res.get("established"):
                return f"Connecting To {shown}...Could not open connection to the host, on port {port}: Connect failed" if False else f"Connecting To {shown}...Connected (simulated TCP handshake complete)."
            return f"Connecting To {shown}...Could not open connection to the host, on port {port}: Connect failed"
        state = "Established" if res.get("established") else "Failed"
        return f"TCP connect to {shown}:{port} -> {state}"

    def _netstat(self, parts):
        if not isinstance(self.device, Host):
            return "% netstat is only supported from hosts in this simulator"
        rows = ["", "Active Connections", "", "  Proto  Local Address          Foreign Address        State"]
        local = self.device.primary.ip or "0.0.0.0"
        # show recent simulated TCP result if any
        cap = getattr(self.network, "last_capture", []) or []
        seen = set()
        for c in cap:
            p = c.to_dict() if hasattr(c, "to_dict") else c
            if p.get("protocol") != "TCP":
                continue
            summ = p.get("summary", "")
            # rough parse
            if "SYN" in summ and "ACK" in summ:
                key = ("TCP", local, summ)
                if key in seen: continue
                seen.add(key)
                rows.append(f"  TCP    {local}:40000        {p.get('to',{}).get('device','?')}:80           ESTABLISHED")
        if len(rows) == 4:
            rows.append("  (no active TCP connections captured)")
        rows.append("")
        rows.append("  UDP    DNS queries use UDP/53 (use nslookup to generate)")
        return "\n".join(rows)

    def _clear(self, parts):
        if (len(parts) >= 4 and _match(parts[1], "ip") == "ip"
                and _match(parts[2], "nat") == "nat"):
            if isinstance(self.device, Router):
                self.device.nat_table = []
                self.device.nat_pat_reverse = {}
                self.device.nat_pool_map = {}
            return ""
        return ""

    # ------------------------------------------------------------------ show
    def _show(self, parts):
        if len(parts) < 2:
            raise ValueError("Incomplete command")
        what = parts[1].lower()
        if what == "ipv6" and len(parts) >= 3 and parts[2].startswith("route"):
            return self._show_ipv6_route()
        if what == "ipv6" and len(parts) >= 3 and parts[2].startswith("int"):
            return self._show_ipv6_int_brief()
        if what.startswith("ip") and len(parts) >= 3 and parts[2].startswith("int"):
            return self._show_ip_int_brief()
        if what.startswith("ip") and len(parts) >= 3 and parts[2].startswith("route"):
            return self._show_ip_route()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("eigrp") and parts[3].startswith("nei"):
            return self._show_ip_eigrp_neighbors()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("ospf") and parts[3].startswith("nei"):
            return self._show_ip_ospf_neighbor()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("dhcp") and parts[3].startswith("bind"):
            return self._show_ip_dhcp_binding()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("nat") and parts[3].startswith("trans"):
            return self._show_ip_nat_translations()
        if (what.startswith("ip") and len(parts) >= 5 and parts[2].startswith("dhcp")
                and parts[3].startswith("snoop") and parts[4].startswith("bind")):
            return self._show_ip_dhcp_snooping_binding()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("dhcp") and parts[3].startswith("snoop"):
            return self._show_ip_dhcp_snooping()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("arp") and parts[3].startswith("insp"):
            return self._show_ip_arp_inspection()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("verify") and parts[3].startswith("source"):
            return self._show_ip_verify_source()
        if what.startswith("ip") and len(parts) >= 3 and parts[2].startswith("ips"):
            return self._show_ip_ips()
        if what.startswith("port-security"):
            return self._show_port_security()
        if what.startswith("crypto"):
            return self._show_crypto_session()
        if what.startswith("zone-pair"):
            return self._show_zone_pair()
        if (what.startswith("auth") or what.startswith("dot1x")):
            return self._show_authentication_sessions()
        if what.startswith("ip") and len(parts) >= 3 and parts[2].startswith("access"):
            return self._show_ip_access_lists()
        if what.startswith("ip") and len(parts) >= 3 and parts[2].startswith("bgp"):
            if len(parts) >= 4 and parts[3].startswith("sum"):
                return self._show_ip_bgp_summary()
            return self._show_ip_bgp()
        if what.startswith("access-list"):
            return self._show_ip_access_lists()
        if what.startswith("standby"):
            return self._show_standby()
        if what.startswith("ether"):
            return self._show_etherchannel()
        if what.startswith("cdp") and len(parts) >= 3 and parts[2].startswith("nei"):
            return self._show_cdp_neighbors(detail="detail" in [p.lower() for p in parts[3:]])
        if what.startswith("lldp") and len(parts) >= 3 and parts[2].startswith("nei"):
            return self._show_lldp_neighbors()
        if what.startswith("span"):
            return self._show_spanning_tree()
        if what.startswith("vlan"):
            return self._show_vlan()
        if what.startswith("mac"):
            return self._show_mac_table()
        if what.startswith("arp"):
            return self._show_arp()
        if what.startswith("run"):
            return self._show_run()
        if what.startswith("start"):
            cfg = (getattr(self.network, 'startup_configs', {}) or {}).get(self.device.name)
            if not cfg:
                return "startup-config is not present"
            return "\n".join(cfg)
        if what.startswith("ver"):
            return f"NetSim IOS (simulated)\n{self.device.hostname} uptime is 0 minutes"
        if what.startswith("clock"):
            return "*00:00:00.000 UTC Mon Mar 1 1993"
        if what.startswith("access-lists") or what.startswith("access-list"):
            return self._show_ip_access_lists()
        if what.startswith("ip") and len(parts) >= 3 and parts[2].startswith("protocol"):
            return self._show_ip_protocols()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("nat") and parts[3].startswith("stat"):
            return self._show_ip_nat_statistics()
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("ospf") and parts[3].startswith("data"):
            return "OSPF Router with ID (process)\n\n                Router Link States (Area 0)\n\n  (simulated - LSDB summary unavailable in this build)"
        if what.startswith("ip") and len(parts) >= 4 and parts[2].startswith("eigrp") and parts[3].startswith("top"):
            return self._show_ip_eigrp_topology()
        if what.startswith("interfaces") and len(parts) >= 3 and parts[2].startswith("trunk"):
            return self._show_interfaces_trunk()
        if what.startswith("interfaces") or what.startswith("interface"):
            return self._show_interfaces()
        return "% Invalid input - type show ? for a list of options"

    def _show_ip_protocols(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        lines = []
        if self.device.ospf_pid is not None:
            lines.append(f"Routing Protocol is \"ospf {self.device.ospf_pid}\"")
            lines.append("  Routing Information Sources:")
        if getattr(self.device,'rip_enabled',False):
            lines.append("Routing Protocol is \"rip\"")
        if getattr(self.device,'eigrp_asn',None) is not None:
            lines.append(f"Routing Protocol is \"eigrp {self.device.eigrp_asn}\"")
        if getattr(self.device,'bgp_asn',None) is not None:
            lines.append(f"Routing Protocol is \"bgp {self.device.bgp_asn}\"")
        if self.device.static_routes:
            lines.append("Routing Protocol is \"static\"")
        return "\n".join(lines) if lines else "% No routing protocols configured"

    def _show_ip_nat_statistics(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        total = len(getattr(self.device,'nat_translations',[]))
        statics = len(getattr(self.device,'nat_static',[]))
        dyn = len(getattr(self.device,'nat_dynamic',[]))
        return f"Total active translations: {total}\nStatic translations: {statics}\nDynamic rules: {dyn}\nInside interfaces: {[i.name for i in self.device.interfaces.values() if i.nat_role=='inside']}\nOutside interfaces: {[i.name for i in self.device.interfaces.values() if i.nat_role=='outside']}"

    def _show_interfaces(self):
        out = []
        for i in self.device.interfaces.values():
            status = "up" if i.is_up else "down"
            admin = "up" if i.enabled else "administratively down"
            out.append(f"{i.name} is {admin}, line protocol is {status}")
            if i.description:
                out.append(f"  Description: {i.description}")
            out.append(f"  Hardware is Ethernet, address is {i.mac}")
            if i.ip:
                mask = str(ipaddress.IPv4Network(f"0.0.0.0/{i.prefix}").netmask)
                out.append(f"  Internet address is {i.ip}/{i.prefix} ({mask})")
            if i.speed: out.append(f"  Speed: {i.speed}")
            if i.duplex: out.append(f"  Duplex: {i.duplex}")
        return "\n".join(out) if out else "% No interfaces"

    def _show_interfaces_trunk(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        rows = ["Port        Mode         Encapsulation  Status        Native vlan"]
        for i in self.device.interfaces.values():
            if getattr(i,'mode',None) == 'trunk':
                rows.append(f"{i.name:<12}{'on':<13}{'802.1q':<15}{'trunking':<14}{getattr(i,'native_vlan',1)}")
        return "\n".join(rows) if len(rows)>1 else "% No trunk ports"

    def _show_ip_int_brief(self):
        rows = ["Interface              IP-Address      Status    Protocol"]
        for i in self.device.interfaces.values():
            ip = i.ip or "unassigned"
            status = "up" if i.enabled else "administratively down"
            proto = "up" if i.is_up else "down"
            rows.append(f"{i.name:<22} {ip:<15} {status:<9} {proto}")
        return "\n".join(rows)

    def _show_ip_route(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        self.network.compute_dynamic_routes()
        bgp_mod.compute(self.network)
        igp_mod.compute(self.network)
        rows = ["Codes: C - connected, S - static, O - OSPF, D - EIGRP, "
                "R - RIP, B - BGP", ""]
        body = []
        for i in self.device.interfaces.values():
            if i.is_up and i.network:
                body.append(f"C    {i.network} is directly connected, {i.name}")
        for net, prefix, nh in self.device.static_routes:
            body.append(f"S    {net}/{prefix} [1/0] via {nh}")
        for net, prefix, nh, cost in self.device.ospf_routes:
            body.append(f"O    {net}/{prefix} [110/{cost}] via {nh}")
        for net, prefix, nh, metric in self.device.eigrp_routes:
            body.append(f"D    {net}/{prefix} [90/{metric}] via {nh}")
        for net, prefix, nh, hops in self.device.rip_routes:
            body.append(f"R    {net}/{prefix} [120/{hops}] via {nh}")
        for net, prefix, nh, _as_path in self.device.bgp_routes:
            body.append(f"B    {net}/{prefix} [20/0] via {nh}")
        if not body:
            return "% No routes"
        return "\n".join(rows + body)

    def _show_ipv6_route(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        rows = ["IPv6 Routing Table", ""]
        body = []
        for i in self.device.interfaces.values():
            if i.is_up and i.network6:
                body.append(f"C   {i.network6} [0/0] via {i.name}, directly connected")
        for net, prefix, nh in self.device.static_routes6:
            body.append(f"S   {net}/{prefix} [1/0] via {nh}")
        if not body:
            return "% No IPv6 routes"
        return "\n".join(rows + body)

    def _show_ipv6_int_brief(self):
        rows = ["Interface              IPv6-Address                  Status"]
        for i in self.device.interfaces.values():
            addr = f"{i.ipv6}/{i.ipv6_prefix}" if i.ipv6 else "unassigned"
            status = "up" if i.is_up else ("down" if i.enabled else "admin down")
            rows.append(f"{i.name:<22} {addr:<29} {status}")
        return "\n".join(rows)

    def _show_ip_eigrp_neighbors(self):
        if not isinstance(self.device, Router) or self.device.eigrp_asn is None:
            return "% EIGRP not running"
        igp_mod.compute(self.network)
        nbrs = self.network.eigrp_neighbors(self.device)
        if not nbrs:
            return "% No EIGRP neighbors"
        rows = [f"EIGRP-IPv4 Neighbors for AS({self.device.eigrp_asn})",
                "Address          Interface"]
        for n in nbrs:
            rows.append(f"{n['address']:<16} {n['interface']}")
        return "\n".join(rows)

    def _show_ip_eigrp_topology(self):
        if not isinstance(self.device, Router) or self.device.eigrp_asn is None:
            return "% EIGRP not running"
        self.network.compute_dynamic_routes()
        rows = [f"EIGRP-IPv4 Topology Table for AS({self.device.eigrp_asn})"]
        if not self.device.eigrp_routes:
            rows.append("(no learned routes)")
            return "\n".join(rows)
        for net, prefix, nh, metric in self.device.eigrp_routes:
            rows.append(f"P {net}/{prefix}, 1 successors, FD is {metric}")
            rows.append(f"        via {nh}")
        return "\n".join(rows)

    def _show_ip_ospf_neighbor(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        if self.device.ospf_pid is None:
            return "% OSPF not running"
        neighbors = self.network.ospf_neighbors(self.device)
        if not neighbors:
            return "% No OSPF neighbors"
        rows = ["Neighbor ID     Address          Interface"]
        for n in neighbors:
            rows.append(f"{n['neighbor']:<15} {n['address']:<16} {n['interface']}")
        return "\n".join(rows)

    def _show_ip_dhcp_binding(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        if not self.device.dhcp_leases:
            return "% No DHCP bindings"
        rows = ["IP address       Hardware address   Pool"]
        for lease in self.device.dhcp_leases:
            rows.append(f"{lease['ip']:<16} {lease['mac']:<18} {lease['pool']}")
        return "\n".join(rows)

    def _show_ip_access_lists(self):
        if not isinstance(self.device, Router) or not self.device.acls:
            return "% No access lists configured"
        rows = []
        for name, acl in self.device.acls.items():
            label = name if name.isdigit() else f"{acl['kind']} IP access list {name}"
            if name.isdigit():
                label = f"{'Standard' if acl['kind'] == 'standard' else 'Extended'} IP access list {name}"
            rows.append(label)
            for n, entry in enumerate(acl["entries"], start=10):
                rows.append(f"    {n} {entry.text()}")
        return "\n".join(rows)

    def _show_ip_nat_translations(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        if not self.device.nat_table:
            return "% No NAT translations"
        rows = ["Pro   Inside global        Inside local         Outside"]
        for t in self.device.nat_table:
            rows.append(f"{t['pro']:<5} {t['inside_global']:<20} {t['inside_local']:<20} {t['outside']}")
        return "\n".join(rows)

    # ------------------------------------------------------- Phase 10 security
    def _show_port_security(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        rows = ["Secure Port  MaxSecureAddr  CurrentAddr  Violation     Port Status"]
        any_secured = False
        for i in self.device.interfaces.values():
            if not i.port_security:
                continue
            any_secured = True
            status = "err-disabled" if i.err_disabled else "secure-up"
            rows.append(f"{i.name:<12} {i.port_security_max:<14} {len(i.port_security_macs):<12} "
                        f"{i.port_security_violation:<13} {status}")
        if not any_secured:
            return "% No interfaces with port security enabled"
        return "\n".join(rows)

    def _show_ip_dhcp_snooping(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        sw = self.device
        state = "enabled" if sw.dhcp_snooping else "disabled"
        vlans = ",".join(str(v) for v in sorted(sw.dhcp_snoop_vlans)) or "none"
        rows = [f"Switch DHCP snooping is {state}",
                f"DHCP snooping is configured on following VLANs: {vlans}",
                "Interface            Trusted",
                "-------------------- -------"]
        for i in sw.interfaces.values():
            rows.append(f"{i.name:<20} {'yes' if i.dhcp_snoop_trust else 'no'}")
        return "\n".join(rows)

    def _show_ip_dhcp_snooping_binding(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        b = self.device.dhcp_snoop_bindings
        if not b:
            return "% No DHCP snooping bindings"
        rows = ["MacAddress          IpAddress        VLAN   Interface"]
        for e in b:
            rows.append(f"{e['mac']:<19} {e['ip']:<16} {e['vlan']:<6} {e['interface']}")
        return "\n".join(rows)

    def _show_ip_arp_inspection(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        sw = self.device
        vlans = ",".join(str(v) for v in sorted(sw.dai_vlans)) or "none"
        rows = [f"Source Mac Validation: {'enabled' if sw.dai else 'disabled'}",
                f"Dynamic ARP Inspection enabled on VLANs: {vlans}",
                "Interface            Trust State"]
        for i in sw.interfaces.values():
            rows.append(f"{i.name:<20} {'Trusted' if i.dhcp_snoop_trust else 'Untrusted'}")
        return "\n".join(rows)

    def _show_ip_verify_source(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        rows = ["Interface            Filter-type  Filter-mode"]
        for i in self.device.interfaces.values():
            if i.ip_source_guard:
                rows.append(f"{i.name:<20} ip           active")
        if len(rows) == 1:
            return "% IP source guard not configured"
        return "\n".join(rows)

    def _show_ip_ips(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        rt = self.device
        rows = ["Signatures:"]
        for s in rt.ips_signatures:
            extra = ""
            if "icmp_type" in s:
                extra = f" type {s['icmp_type']}"
            elif "port" in s:
                extra = f" port {s['port']}"
            rows.append(f"  [{s['id']}] {s.get('name', '-')} proto={s['proto']}{extra} action={s['action']}")
        rows.append("Alerts:")
        if not rt.ips_alerts:
            rows.append("  (none)")
        for a in rt.ips_alerts:
            rows.append(f"  sig={a['sig']} {a['src']} -> {a['dst']} action={a['action']}")
        return "\n".join(rows)

    def _show_crypto_session(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        sessions = self.network.crypto_sessions(self.device)
        if not sessions:
            return "% No crypto sessions"
        rows = []
        for s in sessions:
            rows.append(f"Peer: {s['peer']}  Status: {s['status']}")
            rows.append(f"  IPSEC FLOW: {s['local']} -> {s['remote']}")
        return "\n".join(rows)

    def _show_zone_pair(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        if not self.device.zone_pairs:
            return "% No zone-pairs configured"
        rows = ["Zone-pair                  Policy"]
        for (src, dst), action in self.device.zone_pairs.items():
            rows.append(f"{src}->{dst:<20} {action}")
        return "\n".join(rows)

    def _show_authentication_sessions(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        rows = ["Interface            802.1X  Status"]
        any_dot1x = False
        for i in self.device.interfaces.values():
            if not i.dot1x:
                continue
            any_dot1x = True
            status = "Authorized" if i.dot1x_authorized else "Unauthorized"
            rows.append(f"{i.name:<20} enabled {status}")
        if not any_dot1x:
            return "% No interfaces running 802.1X"
        return "\n".join(rows)

    def _show_cdp_neighbors(self, detail: bool = False):
        neighbors = self.network.neighbors(self.device)
        if not neighbors:
            return "% No CDP neighbors"
        if detail:
            blocks = []
            for n in neighbors:
                blocks.append(
                    f"Device ID: {n['neighbor']}\n"
                    f"  Platform: {n['platform']},  Capabilities: {n['capability']}\n"
                    f"  Interface: {n['local_interface']},  Port ID (outgoing port): {n['neighbor_interface']}"
                )
            return "\n-------------------------\n".join(blocks)
        rows = [
            "Capability Codes: R - Router, S - Switch, H - Host",
            "",
            "Device ID        Local Intrfce      Capability  Port ID",
        ]
        for n in neighbors:
            rows.append(
                f"{n['neighbor']:<16} {n['local_interface']:<18} {n['capability']:<11} {n['neighbor_interface']}"
            )
        return "\n".join(rows)

    def _show_lldp_neighbors(self):
        neighbors = self.network.neighbors(self.device)
        if not neighbors:
            return "% No LLDP neighbors"
        rows = ["Device ID        Local Intf         Port ID"]
        for n in neighbors:
            rows.append(f"{n['neighbor']:<16} {n['local_interface']:<18} {n['neighbor_interface']}")
        return "\n".join(rows)

    def _show_ip_bgp(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        if self.device.bgp_asn is None:
            return "% BGP not active"
        bgp_mod.compute(self.network)
        rows = [f"BGP table for AS {self.device.bgp_asn}",
                "   Network            Next Hop         Path"]
        for net, prefix, nh, as_path in self.device.bgp_routes:
            path = " ".join(str(a) for a in as_path) + " i"
            rows.append(f"*> {net}/{prefix:<14} {nh:<16} {path}")
        for net, prefix in self.device.bgp_networks:
            rows.append(f"*> {net}/{prefix:<14} {'0.0.0.0':<16} i (local)")
        if len(rows) == 2:
            return "% No BGP prefixes"
        return "\n".join(rows)

    def _show_ip_bgp_summary(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        if self.device.bgp_asn is None:
            return "% BGP not active"
        rows = [f"BGP router identifier {self.device.name}, local AS number {self.device.bgp_asn}",
                "Neighbor        V    AS  State/PfxRcd"]
        for r in bgp_mod.summary(self.network, self.device):
            state = str(r["prefixes"]) if r["state"] == "Established" else r["state"]
            rows.append(f"{r['neighbor']:<15} 4 {r['remote_as']:>5}  {state}")
        return "\n".join(rows)

    def _show_standby(self):
        if not isinstance(self.device, Router):
            return "% Not a router"
        rows = self.network.standby_state(self.device)
        if not rows:
            return "% No HSRP/VRRP groups configured"
        out = []
        for r in rows:
            out.append(
                f"{r['interface']} - Group {r['group']} ({r['proto']})\n"
                f"  State is {r['state']}\n"
                f"  Virtual IP address is {r['vip']}\n"
                f"  Priority {r['priority']}\n"
                f"  Active router is {r['active_router']}"
            )
        return "\n".join(out)

    def _show_etherchannel(self):
        rows = self.network.etherchannel_summary(self.device)
        if not rows:
            return "% No EtherChannels configured"
        out = ["Group  Protocol    Ports", "------+-----------+-----------------------------"]
        for r in rows:
            flag = "(U)" if r["up"] else "(D)"
            ports = " ".join(f"{m}{flag}" for m in r["members"])
            out.append(f"{r['group']:<6} {r['proto']:<11} {ports}")
        return "\n".join(out)

    def _show_spanning_tree(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        self.network.compute_spanning_tree()
        sw = self.device
        switches = [d for d in self.network.devices.values() if isinstance(d, Switch)]
        root = min(switches, key=lambda s: s.bridge_id) if switches else sw
        is_root = root is sw
        proto = "rstp" if sw.stp_mode == "rapid-pvst" else "ieee"
        role_abbr = {"root": "Root", "designated": "Desg", "alternate": "Altn"}
        rows = [
            "VLAN0001",
            f"  Spanning tree enabled protocol {proto}",
            f"  Bridge ID  Priority {sw.bridge_priority}  Address {sw.bridge_id[1]}",
            f"  Root ID    Priority {root.bridge_priority}  Address {root.bridge_id[1]}"
            + ("  (this bridge is the root)" if is_root else ""),
            "",
            "Interface           Role  Sts",
        ]
        for i in sw.interfaces.values():
            if not i.is_up:
                continue
            sts = "FWD" if i.stp_state == "forwarding" else "BLK"
            role = role_abbr.get(i.stp_role, "Desg")
            rows.append(f"{i.name:<19} {role:<5} {sts}")
        return "\n".join(rows)

    def _show_vlan(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        sw = self.device
        members: dict = {}
        for i in sw.interfaces.values():
            # SVIs (Vlan10 etc.) are Layer 3, not switchport members.
            if i.name.lower().startswith("vlan"):
                continue
            if i.mode == "access":
                members.setdefault(i.vlan, []).append(i.name)
        for vid in members:
            sw.vlans.setdefault(vid, f"VLAN{vid:04d}")
        rows = ["VLAN Name                             Ports"]
        for vid in sorted(sw.vlans):
            name = sw.vlans[vid] if vid != 1 else "default"
            ports = ", ".join(members.get(vid, []))
            rows.append(f"{vid:<4} {name:<32} {ports}")
        return "\n".join(rows)

    def _show_mac_table(self):
        if not isinstance(self.device, Switch):
            return "% Not a switch"
        rows = ["Vlan    Mac Address       Ports"]
        for (vlan, mac), port in self.device.mac_table.items():
            rows.append(f"{vlan:<7} {mac:<17} {port}")
        return "\n".join(rows) if len(rows) > 1 else "% MAC table empty"

    def _show_arp(self):
        table = getattr(self.device, "arp_table", {})
        rows = ["Protocol  Address          Hardware Addr"]
        for ip, mac in table.items():
            rows.append(f"Internet  {ip:<16} {mac}")
        return "\n".join(rows) if len(rows) > 1 else "% ARP cache empty"

    def _show_run(self):
        lines = []
        dev = self.device
        if getattr(dev, 'service_password_encryption', False):
            lines.append("service password-encryption")
        lines.append(f"hostname {dev.hostname}")
        if getattr(dev, 'enable_secret', None):
            lines.append(f"enable secret {dev.enable_secret}")
        if getattr(dev, 'enable_password', None):
            lines.append(f"enable password {dev.enable_password}")
        if getattr(dev, 'banner_motd', None):
            lines.append(f"banner motd {dev.banner_motd}")
        if isinstance(dev, Router) and getattr(dev, 'ip_routing', True) is False:
            lines.append("no ip routing")
        if isinstance(dev, Switch) and dev.stp_mode == "rapid-pvst":
            lines.append("spanning-tree mode rapid-pvst")
        if isinstance(dev, Switch) and dev.bridge_priority != 32768:
            lines.append(f"spanning-tree vlan 1 priority {dev.bridge_priority}")
        if isinstance(dev, Switch):
            for vid in sorted(dev.vlans):
                if vid == 1:
                    continue
                lines.append(f"vlan {vid}")
                name = dev.vlans[vid]
                if name and name != f"VLAN{vid:04d}":
                    lines.append(f" name {name}")
                lines.append("!")
        for i in dev.interfaces.values():
            lines.append(f"interface {i.name}")
            if getattr(i, "description", None):
                lines.append(f" description {i.description}")
            if getattr(i, "parent", None) is not None and i.dot1q_vlan is not None:
                native = " native" if i.dot1q_native else ""
                lines.append(f" encapsulation dot1Q {i.dot1q_vlan}{native}")
            if isinstance(dev, Switch):
                if i.mode == "trunk":
                    lines.append(" switchport mode trunk")
                    native_vlan = getattr(i, 'native_vlan', i.vlan)
                    if native_vlan != 1:
                        lines.append(f" switchport trunk native vlan {native_vlan}")
                    allowed = getattr(i, 'allowed_vlans', None)
                    if allowed is not None:
                        vids = ",".join(str(v) for v in sorted(allowed))
                        lines.append(f" switchport trunk allowed vlan {vids}")
                elif i.vlan != 1:
                    lines.append(f" switchport access vlan {i.vlan}")
            if i.clock_rate:
                lines.append(f" clock rate {i.clock_rate}")
            if getattr(i, 'speed', None):
                lines.append(f" speed {i.speed}")
            if getattr(i, 'duplex', None):
                lines.append(f" duplex {i.duplex}")
            if isinstance(dev, Host) and getattr(dev, "dhcp_enabled", False):
                lines.append(" ip address dhcp")
            elif i.ip:
                mask = str(ipaddress.IPv4Network(f"0.0.0.0/{i.prefix}").netmask)
                lines.append(f" ip address {i.ip} {mask}")
            lines.extend(self._iface_sec_lines(i, indent=" "))
            lines.append(" no shutdown" if i.enabled else " shutdown")
            lines.append("!")
        for line in self._security_defs():
            lines.append(line)
        if isinstance(dev, (Host, Switch)) and getattr(dev, "gateway", None):
            lines.append(f"ip default-gateway {dev.gateway}")
        if isinstance(dev, Host) and dev.gateway6:
            lines.append(f"ipv6 default-gateway {dev.gateway6}")
        if isinstance(dev, Router):
            for name, pool in dev.dhcp_pools.items():
                lines.append(f"ip dhcp pool {name}")
                if pool.network and pool.prefix:
                    mask = str(ipaddress.IPv4Network(f"0.0.0.0/{pool.prefix}").netmask)
                    lines.append(f" network {pool.network} {mask}")
                if pool.gateway:
                    lines.append(f" default-router {pool.gateway}")
                if pool.dns:
                    lines.append(f" dns-server {pool.dns}")
                lines.append("!")
            for net, prefix, nh in dev.static_routes:
                mask = str(ipaddress.IPv4Network(f"0.0.0.0/{prefix}").netmask)
                lines.append(f"ip route {net} {mask} {nh}")
            if dev.ospf_pid is not None:
                lines.append(f"router ospf {dev.ospf_pid}")
                for net, prefix, area in dev.ospf_networks:
                    wildcard = str(ipaddress.IPv4Address((1 << (32 - prefix)) - 1))
                    lines.append(f" network {net} {wildcard} area {area}")
                lines.append("!")
            if dev.bgp_asn is not None:
                lines.append(f"router bgp {dev.bgp_asn}")
                for nb in dev.bgp_neighbors:
                    lines.append(f" neighbor {nb['ip']} remote-as {nb['remote_as']}")
                for net, prefix in dev.bgp_networks:
                    mask = str(ipaddress.IPv4Network(f"0.0.0.0/{prefix}").netmask)
                    lines.append(f" network {net} mask {mask}")
                lines.append("!")
            for line in self._igp_v6_defs(indent=" "):
                lines.append(line)
            for line in self._acl_defs(indent=True):
                lines.append(line)
            for line in self._nat_defs():
                lines.append(line)
        return "\n".join(lines)

    def _running_config_lines(self):
        """Replayable CLI command list (drives lab apply / export)."""
        cmds = ["enable", "configure terminal"]
        dev = self.device
        if getattr(dev, 'service_password_encryption', False):
            cmds.append("service password-encryption")
        cmds.append(f"hostname {dev.hostname}")
        if getattr(dev, 'enable_secret', None):
            cmds.append(f"enable secret {dev.enable_secret}")
        if getattr(dev, 'enable_password', None):
            cmds.append(f"enable password {dev.enable_password}")
        if getattr(dev, 'banner_motd', None):
            cmds.append(f"banner motd {dev.banner_motd}")
        if isinstance(dev, Router) and getattr(dev, 'ip_routing', True) is False:
            cmds.append("no ip routing")
        if isinstance(dev, Switch) and dev.stp_mode == "rapid-pvst":
            cmds.append("spanning-tree mode rapid-pvst")
        if isinstance(dev, Switch) and dev.bridge_priority != 32768:
            cmds.append(f"spanning-tree vlan 1 priority {dev.bridge_priority}")
        if isinstance(dev, Switch):
            for vid in sorted(dev.vlans):
                if vid == 1:
                    continue
                cmds.append(f"vlan {vid}")
                name = dev.vlans[vid]
                if name and name != f"VLAN{vid:04d}":
                    cmds.append(f"name {name}")
                cmds.append("exit")
        for i in dev.interfaces.values():
            cmds.append(f"interface {i.name}")
            if getattr(i, "description", None):
                cmds.append(f"description {i.description}")
            if getattr(i, "parent", None) is not None and i.dot1q_vlan is not None:
                native = " native" if i.dot1q_native else ""
                cmds.append(f"encapsulation dot1Q {i.dot1q_vlan}{native}")
            if isinstance(dev, Switch):
                if i.mode == "trunk":
                    cmds.append("switchport mode trunk")
                    native_vlan = getattr(i, 'native_vlan', i.vlan)
                    if native_vlan != 1:
                        cmds.append(f"switchport trunk native vlan {native_vlan}")
                    allowed = getattr(i, 'allowed_vlans', None)
                    if allowed is not None:
                        vids = ",".join(str(v) for v in sorted(allowed))
                        cmds.append(f"switchport trunk allowed vlan {vids}")
                elif i.vlan != 1:
                    cmds.append(f"switchport access vlan {i.vlan}")
            if i.clock_rate:
                cmds.append(f"clock rate {i.clock_rate}")
            if getattr(i, 'speed', None):
                cmds.append(f"speed {i.speed}")
            if getattr(i, 'duplex', None):
                cmds.append(f"duplex {i.duplex}")
            if isinstance(dev, Host) and getattr(dev, "dhcp_enabled", False):
                cmds.append("ip address dhcp")
            elif i.ip:
                mask = str(ipaddress.IPv4Network(f"0.0.0.0/{i.prefix}").netmask)
                cmds.append(f"ip address {i.ip} {mask}")
            cmds.extend(self._iface_sec_lines(i))
            cmds.append("no shutdown" if i.enabled else "shutdown")
            cmds.append("exit")
        cmds.extend(self._security_defs())
        if isinstance(dev, (Host, Switch)) and getattr(dev, "gateway", None):
            cmds.append(f"ip default-gateway {dev.gateway}")
        if isinstance(dev, Host) and dev.gateway6:
            cmds.append(f"ipv6 default-gateway {dev.gateway6}")
        if isinstance(dev, Router):
            for name, pool in dev.dhcp_pools.items():
                cmds.append(f"ip dhcp pool {name}")
                if pool.network and pool.prefix:
                    mask = str(ipaddress.IPv4Network(f"0.0.0.0/{pool.prefix}").netmask)
                    cmds.append(f"network {pool.network} {mask}")
                if pool.gateway:
                    cmds.append(f"default-router {pool.gateway}")
                if pool.dns:
                    cmds.append(f"dns-server {pool.dns}")
                cmds.append("exit")
            for net, prefix, nh in dev.static_routes:
                mask = str(ipaddress.IPv4Network(f"0.0.0.0/{prefix}").netmask)
                cmds.append(f"ip route {net} {mask} {nh}")
            if dev.ospf_pid is not None:
                cmds.append(f"router ospf {dev.ospf_pid}")
                for net, prefix, area in dev.ospf_networks:
                    wildcard = str(ipaddress.IPv4Address((1 << (32 - prefix)) - 1))
                    cmds.append(f"network {net} {wildcard} area {area}")
                cmds.append("exit")
            if dev.bgp_asn is not None:
                cmds.append(f"router bgp {dev.bgp_asn}")
                for nb in dev.bgp_neighbors:
                    cmds.append(f"neighbor {nb['ip']} remote-as {nb['remote_as']}")
                for net, prefix in dev.bgp_networks:
                    mask = str(ipaddress.IPv4Network(f"0.0.0.0/{prefix}").netmask)
                    cmds.append(f"network {net} mask {mask}")
                cmds.append("exit")
            cmds.extend(self._igp_v6_defs(indent="", replay=True))
        if isinstance(dev, Router):
            cmds.extend(self._acl_defs(indent=False))
            cmds.extend(self._nat_defs())
        cmds.append("end")
        return cmds

    def _igp_v6_defs(self, indent: str = "", replay: bool = False) -> list:
        """IPv6 static routes + EIGRP/RIP router config (show_run + replay)."""
        dev = self.device
        if not isinstance(dev, Router):
            return []
        term = "exit" if replay else "!"
        out = []
        for net, prefix, nh in dev.static_routes6:
            out.append(f"ipv6 route {net}/{prefix} {nh}")
        if dev.eigrp_asn is not None:
            out.append(f"router eigrp {dev.eigrp_asn}")
            for net, prefix in dev.eigrp_networks:
                wildcard = str(ipaddress.IPv4Address((1 << (32 - prefix)) - 1))
                out.append(f"{indent}network {net} {wildcard}")
            for src in sorted(dev.redistribute.get("eigrp", set())):
                out.append(f"{indent}redistribute {src}")
            out.append(term)
        if dev.rip_enabled:
            out.append("router rip")
            out.append(f"{indent}version 2")
            for net, _prefix in dev.rip_networks:
                out.append(f"{indent}network {net}")
            for src in sorted(dev.redistribute.get("rip", set())):
                out.append(f"{indent}redistribute {src}")
            out.append(term)
        return out

    def _security_defs(self) -> list:
        """Global Phase 10 security config (works for both show_run and replay)."""
        dev = self.device
        out = []
        if isinstance(dev, Switch):
            if dev.dhcp_snooping:
                out.append("ip dhcp snooping")
                for v in sorted(dev.dhcp_snoop_vlans):
                    out.append(f"ip dhcp snooping vlan {v}")
            if dev.dai:
                for v in sorted(dev.dai_vlans):
                    out.append(f"ip arp inspection vlan {v}")
            if dev.dot1x_system:
                out.append("dot1x system-auth-control")
            for user, pw in dev.aaa_users.items():
                out.append(f"username {user} password {pw}")
        if isinstance(dev, Router):
            if dev.aaa_enabled:
                out.append("aaa new-model")
            for user, pw in dev.aaa_users.items():
                out.append(f"username {user} password {pw}")
            for (src, dst), action in dev.zone_pairs.items():
                out.append(f"zone-pair security {src} {dst} {action}")
            for t in dev.crypto_tunnels:
                out.append(f"crypto tunnel {t['peer']} {t['local_net']}/{t['local_prefix']} "
                           f"{t['remote_net']}/{t['remote_prefix']}")
            for s in dev.ips_signatures:
                extra = ""
                if "icmp_type" in s:
                    extra = f" type {s['icmp_type']}"
                elif "port" in s:
                    extra = f" port {s['port']}"
                name = f" name {s['name']}" if s.get("name") else ""
                out.append(f"ip ips signature {s['id']} {s['proto']}{extra} {s['action']}{name}")
        return out

    def _iface_sec_lines(self, i, indent: str = "") -> list:
        """Interface-level ACL / NAT / FHRP / EtherChannel lines (show_run + replay)."""
        out = []
        if i.ipv6:
            out.append(f"{indent}ipv6 address {i.ipv6}/{i.ipv6_prefix}")
        if i.channel_group is not None:
            out.append(f"{indent}channel-group {i.channel_group} mode {i.channel_mode or 'on'}")
        if isinstance(self.device, Switch):
            if i.port_security:
                out.append(f"{indent}switchport port-security")
                if i.port_security_max != 1:
                    out.append(f"{indent}switchport port-security maximum {i.port_security_max}")
                if i.port_security_violation != "shutdown":
                    out.append(f"{indent}switchport port-security violation {i.port_security_violation}")
                if i.port_security_sticky:
                    out.append(f"{indent}switchport port-security mac-address sticky")
            if i.dhcp_snoop_trust:
                out.append(f"{indent}ip dhcp snooping trust")
            if i.ip_source_guard:
                out.append(f"{indent}ip verify source")
            if i.dot1x:
                out.append(f"{indent}authentication port-control auto")
        if i.zone:
            out.append(f"{indent}zone-member security {i.zone}")
        if not isinstance(self.device, Router):
            return out
        if i.acl_in:
            out.append(f"{indent}ip access-group {i.acl_in} in")
        if i.acl_out:
            out.append(f"{indent}ip access-group {i.acl_out} out")
        if i.nat_role:
            out.append(f"{indent}ip nat {i.nat_role}")
        for group, cfg in sorted(i.hsrp.items()):
            verb = "vrrp" if cfg.get("proto") == "vrrp" else "standby"
            if cfg.get("vip"):
                out.append(f"{indent}{verb} {group} ip {cfg['vip']}")
            if cfg.get("priority", 100) != 100:
                out.append(f"{indent}{verb} {group} priority {cfg['priority']}")
            if cfg.get("preempt"):
                out.append(f"{indent}{verb} {group} preempt")
        return out

    def _acl_defs(self, indent: bool) -> list:
        """ACL definition lines. ``indent`` => show-style (entries indented);
        otherwise replayable commands using config-acl mode + exit."""
        out = []
        for name, acl in self.device.acls.items():
            if name.isdigit():
                for e in acl["entries"]:
                    out.append(f"access-list {name} {e.text()}")
            else:
                out.append(f"ip access-list {acl['kind']} {name}")
                for e in acl["entries"]:
                    out.append(f" {e.text()}" if indent else e.text())
                if not indent:
                    out.append("exit")
        return out

    def _nat_defs(self) -> list:
        out = []
        dev = self.device
        for name, pool in dev.nat_pools.items():
            out.append(f"ip nat pool {name} {pool['start']} {pool['end']} prefix-length {pool['prefix']}")
        for inside_local, inside_global in dev.nat_static:
            out.append(f"ip nat inside source static {inside_local} {inside_global}")
        for r in dev.nat_dynamic:
            s = f"ip nat inside source list {r['acl']}"
            if r.get("pool"):
                s += f" pool {r['pool']}"
            if r.get("interface"):
                s += f" interface {r['interface']}"
            if r.get("overload"):
                s += " overload"
            out.append(s)
        return out
