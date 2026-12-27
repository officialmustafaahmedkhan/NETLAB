from __future__ import annotations

import threading
import uuid
from typing import Dict, Optional

from .engine import Network, wireless
from .engine.cli import CLISession
from .engine.packet import capture_from_dict, capture_to_dict
from .storage import StateStore


class Workspace:
    def __init__(self) -> None:
        self.net = Network()
        self.sessions: Dict[str, CLISession] = {}
        self.positions: Dict[str, dict] = {}
        self.baseline: Dict[str, list] | None = None  # automation config snapshot
        self.startup_configs: Dict[str, list] = {}
        # Successful CLI commands, keyed by the device's unique name. Kept
        # outside the network model so applying an assigned exam topology does
        # not erase evidence already captured for the current question.
        self.command_history: Dict[str, list] = {}
        # Short-lived CLI idempotency cache: retries after a connection loss
        # return the original result instead of executing the command twice.
        self.request_cache: Dict[str, dict] = {}
        self.lock = threading.RLock()

    def session(self, device_name: str) -> CLISession:
        dev = self.net.devices[device_name]
        s = self.sessions.get(device_name)
        if s is None or s.device is not dev:
            s = CLISession(dev, self.net)
            self.sessions[device_name] = s
        return s

    def topology(self) -> dict:
        devices = []
        for d in self.net.devices.values():
            data = d.to_dict()
            data["position"] = self.positions.get(d.name, {"x": 0, "y": 0})
            devices.append(data)
        links = []
        for ln in self.net.links:
            a_up = bool(getattr(ln.a, "is_up", False))
            b_up = bool(getattr(ln.b, "is_up", False))
            physical = bool(getattr(ln, "up", True))
            effective_up = bool(physical and a_up and b_up)
            status = "up" if effective_up else ("down" if (ln.a.link is not None and ln.b.link is not None) else "disconnected")
            links.append({
                "id": getattr(ln, "id", None),
                "cable_type": getattr(ln, "cable_type", "copper-straight"),
                "cableType": getattr(ln, "cable_type", "copper-straight"),
                "a": {"device": ln.a.device.name, "interface": ln.a.name},
                "b": {"device": ln.b.device.name, "interface": ln.b.name},
                "source": {"deviceId": ln.a.device.name, "interfaceId": ln.a.name},
                "destination": {"deviceId": ln.b.device.name, "interfaceId": ln.b.name},
                "up": effective_up,
                "physical_up": physical,
                "status": status,
                "createdAt": getattr(ln, "created_at", None),
            })
        return {"devices": devices, "links": links}

    def apply_lab(self, spec: dict) -> dict:
        """Rebuild this workspace from a lab spec (devices, links, config)."""
        self.net = Network()
        self.sessions = {}
        self.positions = {}
        self.baseline = None
        errors = []
        for d in spec.get("devices", []):
            kind = d.get("kind", "")
            profile_id = d.get("profile_id")
            try:
                if profile_id:
                    dev = self.net.add_device_from_profile(profile_id, d["name"], d.get("x", 0), d.get("y", 0))
                elif kind == "host":
                    dev = self.net.add_host(d["name"])
                elif kind == "switch":
                    dev = self.net.add_switch(d["name"], d.get("ports", 4))
                elif kind == "router":
                    dev = self.net.add_router(d["name"], d.get("ports", 2))
                elif kind == "ap":
                    dev = self.net.add_ap(d["name"], d.get("x", 0), d.get("y", 0))
                elif kind == "wifi-client":
                    dev = self.net.add_wifi_client(d["name"], d.get("x", 0), d.get("y", 0))
                elif kind == "wlc":
                    dev = self.net.add_wlc(d["name"])
                else:
                    errors.append(f"unknown device kind {kind}")
                    continue
                dev.powered_on = bool(d.get("powered_on", True))
                # Restore host/server service configuration (Phase 2).
                svc = d.get("services")
                if isinstance(svc, dict) and hasattr(dev, 'services') and isinstance(dev.services, dict):
                    for k, v in svc.items():
                        if isinstance(v, dict):
                            dev.services.setdefault(k, {}).update(v)
                saved_slots = d.get("slots")
                if isinstance(saved_slots, list) and getattr(dev, 'slots', None) is not None:
                    by = {s.get('name'): s for s in dev.slots}
                    for ss in saved_slots:
                        if ss.get('name') in by:
                            by[ss['name']].update({k:v for k,v in ss.items() if k in ('installed_module','generated_interfaces')})
                        else:
                            by[ss.get('name')] = ss
                    dev.slots = list(by.values())
                    from app.catalog import hardware as catalog_hardware
                    for ss in list(dev.slots):
                        mod_id = ss.get('installed_module')
                        if not mod_id:
                            continue
                        generated = list(ss.get('generated_interfaces') or [])
                        already = generated and all(name in dev.interfaces for name in generated)
                        if already:
                            continue
                        ss['installed_module'] = None
                        ss['generated_interfaces'] = []
                        prev = dev.powered_on
                        dev.powered_on = False
                        catalog_hardware.install_module(dev, getattr(dev,'profile_id',None), mod_id, ss['name'])
                        dev.powered_on = prev
            except Exception as exc:
                errors.append(f"device {d.get('name','?')}: {exc}")
                continue
            self.positions[d["name"]] = {"x": d.get("x", 0), "y": d.get("y", 0)}
        for ln in spec.get("links", []):
            try:
                cable_type = ln.get("cable_type") or ln.get("cableType") or "copper-straight"
                dev_a = ln.get("dev_a") or ln.get("a", {}).get("device") or ln.get("source", {}).get("deviceId")
                if_a = ln.get("if_a") or ln.get("a", {}).get("interface") or ln.get("source", {}).get("interfaceId")
                dev_b = ln.get("dev_b") or ln.get("b", {}).get("device") or ln.get("destination", {}).get("deviceId")
                if_b = ln.get("if_b") or ln.get("b", {}).get("interface") or ln.get("destination", {}).get("interfaceId")
                self.net.connect(dev_a, if_a, dev_b, if_b, cable_type=cable_type)
            except (ValueError, KeyError) as exc:
                errors.append(f"link error: {exc}")
        for device, lines in spec.get("config", {}).items():
            if device not in self.net.devices:
                errors.append(f"config for unknown device {device}")
                continue
            sess = self.session(device)
            for line in lines:
                out = sess.execute(line)
                if out.startswith("%"):
                    errors.append(f"{device}: '{line}' -> {out}")
        errors.extend(self._apply_wireless(spec.get("wireless", {})))
        # store positions from spec if provided
        for d in spec.get("devices", []):
            if d.get("name"):
                self.positions[d["name"]] = {"x": d.get("x", 0), "y": d.get("y", 0)}
        return {"topology": self.topology(), "errors": errors}

    def _apply_wireless(self, wl: dict) -> list:
        wifi = wireless
        errors: list = []
        for s in wl.get("ssids", []):
            dev = self.net.devices.get(s["device"])
            cfg = {"auth": s.get("auth", "open"), "psk": s.get("psk"),
                   "vlan": s.get("vlan", 1), "wmm": s.get("wmm", True),
                   "hidden": s.get("hidden", False)}
            if isinstance(dev, wifi.AccessPoint):
                dev.ssids[s["ssid"]] = cfg
            elif isinstance(dev, wifi.WirelessLANController):
                dev.wlans[s["ssid"]] = cfg
            else:
                errors.append(f"ssid target {s['device']} is not an AP/WLC")
        for c in wl.get("capwap", []):
            res = wifi.capwap_join(self.net, c["ap"], c["wlc"])
            if not res.get("ok"):
                errors.append(f"capwap {c['ap']}->{c['wlc']}: {res.get('error')}")
        for p in wl.get("profiles", []):
            dev = self.net.devices.get(p["client"])
            if isinstance(dev, wifi.WirelessClient):
                dev.profiles[p["ssid"]] = p.get("psk", "")
            else:
                errors.append(f"profile target {p['client']} is not a client")
        return errors

    def export_lab(self) -> dict:
        devices = []
        for d in self.net.devices.values():
            entry = {
                "kind": d.kind,
                "name": d.name,
                "profile_id": getattr(d, "profile_id", None),
                "model": getattr(d, "model", None),
                "display_name": getattr(d, "display_name", None),
                "ports": len([i for i in d.interfaces.values() if getattr(i, "parent", None) is None]),
                "powered_on": bool(getattr(d, "powered_on", True)),
                "slots": getattr(d, "slots", []),
                **self.positions.get(d.name, {"x": 0, "y": 0}),
            }
            if hasattr(d, 'services'):
                entry['services'] = d.services
            devices.append(entry)
        links = [
            {
                "id": getattr(ln, "id", None),
                "dev_a": ln.a.device.name, "if_a": ln.a.name,
                "dev_b": ln.b.device.name, "if_b": ln.b.name,
                "cable_type": getattr(ln, "cable_type", "copper-straight"),
            }
            for ln in self.net.links
        ]
        config = {}
        for d in self.net.devices.values():
            lines = CLISession(d, self.net)._running_config_lines()
            if lines:
                config[d.name] = lines
        return {"devices": devices, "links": links, "config": config, "checks": []}

    def snapshot(self) -> dict:
        return {
            "spec": self.export_lab(),
            "positions": self.positions,
            "baseline": self.baseline,
            "capture": capture_to_dict(self.net.last_capture),
            "startup_configs": getattr(self.net, 'startup_configs', self.startup_configs),
            "command_history": self.command_history,
            "request_cache": self.request_cache,
            "sessions": {
                name: sess.export_state()
                for name, sess in self.sessions.items()
            },
        }

    def restore(self, snap: dict) -> None:
        spec = snap.get("spec") or {"devices": [], "links": [], "config": {}}
        # preserve positions from snapshot over spec defaults
        positions = snap.get("positions") or {}
        for d in spec.get("devices", []):
            if d.get("name") in positions:
                d["x"] = positions[d["name"]].get("x", d.get("x", 0))
                d["y"] = positions[d["name"]].get("y", d.get("y", 0))
        self.apply_lab(spec)
        self.positions.update(positions)
        self.baseline = snap.get("baseline")
        self.startup_configs = snap.get("startup_configs") or {}
        try:
            self.net.startup_configs = self.startup_configs
        except Exception:
            pass
        history = snap.get("command_history")
        self.command_history = history if isinstance(history, dict) else {}
        cache = snap.get("request_cache")
        self.request_cache = cache if isinstance(cache, dict) else {}
        # restore CLI session UI state (mode/prompt context/history metadata)
        for name, sstate in (snap.get("sessions") or {}).items():
            if name not in self.net.devices:
                continue
            sess = self.session(name)
            sess.import_state(sstate)
        # Restore the last packet capture so the analyzer can stream it from any
        # serverless instance, not just the one that ran the ping.
        try:
            self.net.last_capture = capture_from_dict(snap.get("capture") or [])
        except Exception:
            self.net.last_capture = []

    def load_sample(self) -> None:
        self.net = Network()
        self.sessions = {}
        self.baseline = None
        net = self.net
        pc1 = net.add_host("PC1")
        pc2 = net.add_host("PC2")
        net.add_switch("SW1", ports=4)
        pc1.primary.set_ip("192.168.1.10", "24")
        pc1.primary.enabled = True
        pc2.primary.set_ip("192.168.1.20", "24")
        pc2.primary.enabled = True
        net.connect("PC1", "eth0", "SW1", "FastEthernet0/0")
        net.connect("PC2", "eth0", "SW1", "FastEthernet0/1")
        self.positions = {
            "PC1": {"x": 120, "y": 120},
            "SW1": {"x": 360, "y": 260},
            "PC2": {"x": 600, "y": 120},
        }


class WorkspaceStore:
    def __init__(self) -> None:
        self._spaces: Dict[str, Workspace] = {}
        # Version of the snapshot each cached workspace was built from. Lets a
        # warm instance reuse its parsed copy when nothing changed elsewhere,
        # instead of rebuilding the whole topology on every request.
        self._revs: Dict[str, object] = {}
        # RLock: reset() calls save() while holding the lock.
        self._lock = threading.RLock()
        self._store = StateStore()

    def _key(self, wid: str) -> str:
        return f"netlab:workspace:{wid}"

    @staticmethod
    def _build(snap) -> Workspace:
        ws = Workspace()
        if isinstance(snap, dict) and snap.get("spec"):
            try:
                ws.restore(snap)
            except Exception:
                # Keep whatever restored successfully. Falling back to an empty
                # workspace here would look like a reset and could be persisted
                # over good data.
                pass
        return ws

    def get(self, wid: str) -> Workspace:
        with self._lock:
            # File mode is single-process: the in-memory copy is authoritative.
            if self._store.mode == "file":
                ws = self._spaces.get(wid)
                if ws is not None:
                    return ws
                ws = self._build(self._store.get(self._key(wid)))
                self._spaces[wid] = ws
                return ws

            # Shared store (REST or Redis). Read the stored payload, which is
            # {rev, snap}; data and revision are written atomically together so
            # a cached copy is only reused when its revision still matches.
            # This keeps warm instances from serving stale state (404 "no such
            # device") without rebuilding the topology on every request.
            payload = self._store.get(self._key(wid))
            if isinstance(payload, dict) and "snap" in payload:
                rev = payload.get("rev")
                snap = payload.get("snap")
            else:  # legacy plain snapshot from before revisions existed
                rev = None
                snap = payload
            cached = self._spaces.get(wid)
            if cached is not None and self._revs.get(wid) == rev:
                return cached
            ws = self._build(snap)
            self._spaces[wid] = ws
            self._revs[wid] = rev
            return ws

    def save(self, wid: str, ws: Workspace) -> None:
        with self._lock:
            if self._store.mode == "file":
                self._spaces[wid] = ws
                self._store.set(self._key(wid), ws.snapshot())
                return
            rev = uuid.uuid4().hex
            # One atomic write: readers either see the old {rev, snap} or the new
            # one, never a new revision paired with old data.
            self._store.set(self._key(wid), {"rev": rev, "snap": ws.snapshot()})
            self._spaces[wid] = ws
            self._revs[wid] = rev

    def reset(self, wid: str) -> Workspace:
        with self._lock:
            ws = Workspace()
            # save() takes the reentrant lock again and overwrites both data and rev.
            self.save(wid, ws)
            return ws
