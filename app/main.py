"""FastAPI application: REST API for the simulator plus the static SPA."""

from __future__ import annotations

import asyncio
import json
import os

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .engine import automation, dissect, labs, pcap, templates, tutor, wan, wireless
from .engine import cables as cable_engine
from .catalog import loader as catalog_loader
from .catalog import modules as catalog_modules
from .catalog import hardware as catalog_hardware
from .exam import api as exam_api
from .exam.evidence import record_command
from .exam.store import ExamError
from .storage import StorageUnavailable
from .workspace import WorkspaceStore
from portal import api as portal_api
from portal import guard as portal_guard
from portal import security as portal_security
from shared import config

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

app = FastAPI(title="NetSim", version="0.1.0")
store = WorkspaceStore()


# POST endpoints that are pure computations and never mutate the workspace.
# Skipping persistence for them avoids pointless writes (and KV cost/latency).
_READ_ONLY_POST = (
    "/api/ping",
    "/api/traceroute",
    "/api/tutor",
    "/api/lab/grade",
    "/api/links/compatible",
    "/api/wireless/scan",
    "/api/wan/",
)


@app.exception_handler(ExamError)
async def exam_error_handler(request: Request, exc: ExamError):
    return JSONResponse(status_code=exc.status, content={"detail": exc.detail})


@app.exception_handler(StorageUnavailable)
async def storage_unavailable_handler(request: Request, exc: StorageUnavailable):
    return JSONResponse(
        status_code=503,
        content={
            "detail": "Shared state store is unavailable; your changes may not have been saved. Please retry.",
            "error": str(exc),
        },
    )


@app.middleware("http")
async def persist_workspace_state(request, call_next):
    try:
        denied = await run_in_threadpool(portal_guard.check, request)
    except StorageUnavailable as exc:
        return await storage_unavailable_handler(request, exc)
    if denied:
        return JSONResponse(status_code=denied[0], content={"detail": denied[1]})
    response = await call_next(request)
    # Persist after mutating requests so serverless instances/cold starts can restore state.
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return response
    if request.url.path.startswith(_READ_ONLY_POST):
        return response
    if getattr(request.state, "skip_persistence", False):
        return response
    wid = request.headers.get("x-workspace", "default")
    wsobj = store._spaces.get(wid)
    if wsobj is None:
        return response
    try:
        store.save(wid, wsobj)
    except StorageUnavailable as exc:
        # The mutation ran in memory but could not be persisted. Fail loudly so
        # the client retries instead of believing unsaved state is durable.
        return JSONResponse(
            status_code=503,
            content={
                "detail": "Shared state store is unavailable; your changes were not saved. Please retry.",
                "error": str(exc),
            },
        )
    return response


def wsid(workspace: str | None) -> str:
    return workspace or "default"


def ws(workspace: str | None):
    return store.get(wsid(workspace))


def save_ws(workspace: str | None, w) -> None:
    store.save(wsid(workspace), w)


class DeviceIn(BaseModel):
    kind: str = ""
    profile_id: str | None = None
    name: str
    ports: int | None = None
    x: float = 0
    y: float = 0


class LinkIn(BaseModel):
    dev_a: str = ""
    if_a: str = ""
    dev_b: str = ""
    if_b: str = ""
    cable_type: str = "copper-straight"
    link_id: str | None = None


class CliIn(BaseModel):
    device: str
    command: str


class PingIn(BaseModel):
    src: str
    dst: str
    count: int = 4


class PositionIn(BaseModel):
    name: str
    x: float
    y: float


class TutorIn(BaseModel):
    question: str = ""


class LabSpecIn(BaseModel):
    spec: dict


class GradeIn(BaseModel):
    checks: list = []


class TemplateIn(BaseModel):
    id: str


class PushIn(BaseModel):
    device: str
    config: list = []


class IntentIn(BaseModel):
    device: str
    intent: dict = {}


class RenderIn(BaseModel):
    template: str = ""
    variables: dict = {}
    device: str | None = None
    push: bool = False


class ValidateIn(BaseModel):
    assertions: list = []


class WifiDeviceIn(BaseModel):
    name: str
    kind: str  # ap | wifi-client | wlc
    x: float = 0.0
    y: float = 0.0


class SsidIn(BaseModel):
    device: str  # AP or WLC name
    ssid: str
    auth: str = "open"  # open | wpa2-psk | wpa3-sae
    psk: str | None = None
    vlan: int = 1
    wmm: bool = True
    hidden: bool = False


class WifiProfileIn(BaseModel):
    client: str
    ssid: str
    psk: str = ""


class CapwapIn(BaseModel):
    ap: str
    wlc: str


class WifiActionIn(BaseModel):
    client: str
    ssid: str | None = None
    x: float | None = None
    y: float | None = None


class PppIn(BaseModel):
    auth: str = "none"
    client: dict | None = None
    server_users: dict | None = None
    pppoe: bool = False


class QosClassifyIn(BaseModel):
    packet: dict = {}
    classes: list = []


class QosPoliceIn(BaseModel):
    packets: list = []  # [[time, size_bytes], ...]
    cir_bps: int = 1_000_000
    bc_bytes: int = 1500


class QosScheduleIn(BaseModel):
    queues: list = []
    rounds: int = 1


class SdwanIn(BaseModel):
    paths: list = []  # [{system_ip,color,encap?,loss,latency,jitter,up,preference}]
    sla: dict = {}
    preferred_colors: list | None = None


class VxlanIn(BaseModel):
    vteps: list = []        # [{name, ip, vnis:[...]}]
    advertise: list = []    # [{vtep, vni, mac}]
    forward: dict | None = None  # {src_vtep, vni, dst_mac}


class MplsIn(BaseModel):
    path: list = []
    fec: str = ""
    php: bool = True


class SrIn(BaseModel):
    sid_list: list = []
    node_sids: dict = {}


def _inspector_payload(w, name: str) -> dict | None:
    """Everything the inspector pane needs, computed inside the workspace lock."""
    dev = w.net.devices.get(name)
    if dev is None:
        return None
    pid = getattr(dev, "profile_id", "") or ""
    profile = catalog_loader.get_device(pid)
    profile_dict = profile.to_dict() if profile else {
        "id": None,
        "model": getattr(dev, "model", None),
        "display_name": getattr(dev, "display_name", dev.name),
        "category": "Unknown",
        "physical": {},
        "ports": [],
        "slots": [],
    }
    return {
        "hardware": catalog_hardware.device_hardware_view(dev, profile_dict),
        "modules": catalog_hardware.get_compatible_modules(pid) if pid else [],
        "prompt": w.session(name).prompt,
    }


@app.get("/api/topology")
def get_topology(inspector: str | None = Query(default=None),
                 x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        data = w.topology()
        # Let the UI fetch topology + inspector in one round-trip. On a hosted
        # deployment each extra call costs a full network RTT.
        if inspector:
            payload = _inspector_payload(w, inspector)
            if payload is not None:
                data["inspector"] = payload
        return data


@app.get("/api/catalog/devices")
def get_catalog_devices():
    return {"categories": catalog_loader.categories(), "devices": catalog_loader.list_devices()}


@app.get("/api/catalog/devices/{device_id}")
def get_catalog_device(device_id: str):
    p = catalog_loader.get_device(device_id)
    if p is None:
        raise HTTPException(404, "no such catalog device")
    return p.to_dict()


@app.get("/api/catalog/modules")
def get_catalog_modules(profile_id: str | None = None):
    if profile_id:
        return {"modules": catalog_hardware.get_compatible_modules(profile_id)}
    return {"modules": catalog_modules.list_modules()}


@app.get("/api/cables")
def get_cables():
    return {"cables": cable_engine.list_cable_types()}


@app.post("/api/devices")
def add_device(body: DeviceIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        try:
            if body.profile_id:
                w.net.add_device_from_profile(body.profile_id, body.name, body.x, body.y)
            elif body.kind == "host":
                w.net.add_host(body.name)
            elif body.kind == "switch":
                w.net.add_switch(body.name, body.ports or 4)
            elif body.kind == "router":
                w.net.add_router(body.name, body.ports or 2)
            elif body.kind in ("ap", "wifi-client", "wlc"):
                if body.kind == "ap":
                    w.net.add_ap(body.name, body.x, body.y)
                elif body.kind == "wifi-client":
                    w.net.add_wifi_client(body.name, body.x, body.y)
                else:
                    w.net.add_wlc(body.name)
            else:
                raise HTTPException(400, f"unknown kind {body.kind}")
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        w.positions[body.name] = {"x": body.x, "y": body.y}
        save_ws(x_workspace, w)
        return w.topology()


@app.delete("/api/devices/{name}")
def delete_device(name: str, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.pop(name, None)
        if dev is None:
            raise HTTPException(404, "no such device")
        w.net.links = [
            ln for ln in w.net.links
            if ln.a.device.name != name and ln.b.device.name != name
        ]
        for d in w.net.devices.values():
            for i in d.interfaces.values():
                if i.link and (i.link.a.device.name == name or i.link.b.device.name == name):
                    i.link = None
        w.positions.pop(name, None)
        w.sessions.pop(name, None)
        return w.topology()


class AutoLinkIn(BaseModel):
    dev_a: str
    dev_b: str
    cable_type: str = "auto"


class CompatIn(BaseModel):
    dev_a: str
    if_a: str
    dev_b: str
    cable_type: str = "auto"


def _link_payload(ln):
    a_up = bool(getattr(ln.a, "is_up", False))
    b_up = bool(getattr(ln.b, "is_up", False))
    physical = bool(getattr(ln, "up", True))
    effective_up = bool(physical and a_up and b_up)
    return {
        "id": getattr(ln, "id", None),
        "cable_type": getattr(ln, "cable_type", "copper-straight"),
        "cableType": getattr(ln, "cable_type", "copper-straight"),
        "a": {"device": ln.a.device.name, "interface": ln.a.name},
        "b": {"device": ln.b.device.name, "interface": ln.b.name},
        "source": {"deviceId": ln.a.device.name, "interfaceId": ln.a.name},
        "destination": {"deviceId": ln.b.device.name, "interfaceId": ln.b.name},
        "up": effective_up,
        "physical_up": physical,
        "status": "up" if effective_up else "down",
        "createdAt": getattr(ln, "created_at", None),
    }


@app.post("/api/links")
def add_link(body: LinkIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        try:
            ln = w.net.connect(body.dev_a, body.if_a, body.dev_b, body.if_b, cable_type=body.cable_type or "copper-straight")
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        save_ws(x_workspace, w)
        return {"ok": True, "link": _link_payload(ln), "topology": w.topology()}


@app.post("/api/links/delete")
def delete_link(body: LinkIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        removed = False
        if body.link_id:
            removed = w.net.disconnect_link_by_id(body.link_id)
        else:
            removed = w.net.disconnect_link(body.dev_a, body.if_a, body.dev_b, body.if_b)
        if not removed:
            # tolerate already-removed links to keep UI resilient
            pass
        save_ws(x_workspace, w)
        return {"ok": True, "removed": removed, "topology": w.topology()}


@app.post("/api/links/compatible")
def compatible_interfaces(body: CompatIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        a = w.net.devices.get(body.dev_a)
        b = w.net.devices.get(body.dev_b)
        if a is None or b is None:
            raise HTTPException(404, "device not found")
        a_if = a.get_interface(body.if_a)
        if a_if is None:
            raise HTTPException(404, "source interface not found")
        options = []
        requested = cable_engine.normalize_cable_type(body.cable_type)
        for b_if in b.interfaces.values():
            if b_if.link is not None or getattr(b_if, "parent", None) is not None:
                continue
            cable = requested
            if requested == "auto":
                cable = cable_engine.choose_auto_cable(a, a_if, b, b_if) or ""
                ok = bool(cable)
                reason = "ok" if ok else "No compatible cable type"
            else:
                ok, reason = cable_engine.can_pair(requested, a, a_if, b, b_if)
            if ok:
                options.append({
                    "interface": b_if.name,
                    "cable_type": cable,
                    "reason": reason,
                    "port_kind": getattr(b_if, "port_kind", None),
                    "speed_mbps": getattr(b_if, "speed_mbps", None),
                })
        return {"ok": True, "options": options}


@app.post("/api/links/auto")
def auto_link(body: AutoLinkIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        a = w.net.devices.get(body.dev_a)
        b = w.net.devices.get(body.dev_b)
        if a is None or b is None:
            raise HTTPException(404, "device not found")
        requested = cable_engine.normalize_cable_type(body.cable_type)
        best = None
        # prefer ethernet-like then others; deterministic
        def score(iface):
            k = cable_engine.iface_kind(iface)
            pref = 0 if cable_engine.is_ethernet_family(k) or cable_engine.is_fiber(k, iface) else 1
            return (pref, iface.name)
        for a_if in sorted([i for i in a.interfaces.values() if i.link is None and getattr(i, "parent", None) is None], key=score):
            for b_if in sorted([i for i in b.interfaces.values() if i.link is None and getattr(i, "parent", None) is None], key=score):
                cable = requested
                if requested == "auto":
                    cable = cable_engine.choose_auto_cable(a, a_if, b, b_if)
                    if not cable:
                        continue
                    ok, _ = True, "ok"
                else:
                    ok, _ = cable_engine.can_pair(cable, a, a_if, b, b_if)
                if ok:
                    best = (a_if.name, b_if.name, cable)
                    break
            if best:
                break
        if not best:
            raise HTTPException(
                400,
                f"No compatible available interfaces/cable type found between "
                f"{body.dev_a} and {body.dev_b}. Make sure both devices have a free "
                f"port of a compatible type.",
            )
        if_a, if_b, cable = best
        ln = w.net.connect(body.dev_a, if_a, body.dev_b, if_b, cable_type=cable)
        save_ws(x_workspace, w)
        return {"ok": True, "link": _link_payload(ln), "topology": w.topology()}


@app.patch("/api/positions")
def set_position(body: PositionIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        if body.name in w.net.devices:
            w.positions[body.name] = {"x": body.x, "y": body.y}
            save_ws(x_workspace, w)
        return {"ok": True}


class ModuleActionIn(BaseModel):
    module_id: str | None = None
    slot_name: str


class PowerIn(BaseModel):
    powered_on: bool


@app.get("/api/devices/{name}/hardware")
def get_device_hardware(name: str, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(name)
        if dev is None:
            raise HTTPException(404, "no such device")
        profile = catalog_loader.get_device(getattr(dev, 'profile_id', '') or '')
        profile_dict = profile.to_dict() if profile else {"id": None, "model": getattr(dev,'model',None), "display_name": getattr(dev,'display_name',dev.name), "category": "Unknown", "physical": {}, "ports": [], "slots": []}
        return catalog_hardware.device_hardware_view(dev, profile_dict)


@app.post("/api/devices/{name}/power")
def set_device_power(name: str, body: PowerIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(name)
        if dev is None:
            raise HTTPException(404, "no such device")
        dev.powered_on = bool(body.powered_on)
        profile = catalog_loader.get_device(getattr(dev, 'profile_id', '') or '')
        profile_dict = profile.to_dict() if profile else {"id": None, "model": getattr(dev,'model',None), "display_name": getattr(dev,'display_name',dev.name), "category": "Unknown", "physical": {}, "ports": [], "slots": []}
        return {"ok": True, "powered_on": dev.powered_on, "topology": w.topology(), "hardware": catalog_hardware.device_hardware_view(dev, profile_dict)}


@app.get("/api/devices/{name}/inspector")
def get_device_inspector(name: str, x_workspace: str | None = Header(default=None)):
    """Everything the inspector pane needs, in one round-trip.

    The UI used to fire /hardware, /modules/compatible and /cli/<name>/prompt
    separately; on a hosted deployment each call pays the full network RTT, so
    consolidating them removes two sequential round-trips per device click.
    """
    w = ws(x_workspace)
    with w.lock:
        payload = _inspector_payload(w, name)
    if payload is None:
        raise HTTPException(404, "no such device")
    return payload


@app.get("/api/devices/{name}/modules/compatible")
def get_compatible_modules(name: str, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(name)
        if dev is None:
            raise HTTPException(404, "no such device")
        pid = getattr(dev, 'profile_id', None)
        mods = catalog_hardware.get_compatible_modules(pid) if pid else []
        return {"modules": mods}


@app.post("/api/devices/{name}/modules/install")
def install_module(name: str, body: ModuleActionIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(name)
        if dev is None:
            raise HTTPException(404, "no such device")
        if not body.module_id:
            raise HTTPException(400, "module_id is required")
        pid = getattr(dev, 'profile_id', None)
        if not pid:
            raise HTTPException(400, "Device has no hardware profile")
        res = catalog_hardware.install_module(dev, pid, body.module_id, body.slot_name)
        if not res.get('ok'):
            raise HTTPException(400, res.get('error','install failed'))
        profile = catalog_loader.get_device(pid)
        return {"ok": True, "result": res, "topology": w.topology(), "hardware": catalog_hardware.device_hardware_view(dev, profile.to_dict() if profile else {})}


@app.post("/api/devices/{name}/modules/remove")
def remove_module(name: str, body: ModuleActionIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(name)
        if dev is None:
            raise HTTPException(404, "no such device")
        pid = getattr(dev, 'profile_id', None)
        if not pid:
            raise HTTPException(400, "Device has no hardware profile")
        res = catalog_hardware.remove_module(dev, pid, body.slot_name)
        if not res.get('ok'):
            raise HTTPException(400, res.get('error','remove failed'))
        profile = catalog_loader.get_device(pid)
        return {"ok": True, "result": res, "topology": w.topology(), "hardware": catalog_hardware.device_hardware_view(dev, profile.to_dict() if profile else {})}


# ----------------------------------------------------------- services (Phase 2)

class ServicesIn(BaseModel):
    services: dict


@app.get("/api/devices/{name}/services")
def get_services(name: str, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        d = w.net.devices.get(name)
        if not d:
            raise HTTPException(404, "no such device")
        return {"name": name, "services": getattr(d, 'services', {}), "dns_local": getattr(d, 'dns_local', {})}


@app.post("/api/devices/{name}/services")
def set_services(name: str, body: ServicesIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        d = w.net.devices.get(name)
        if not d:
            raise HTTPException(404, "no such device")
        if not hasattr(d, 'services'):
            raise HTTPException(400, "device does not support services")
        for k, v in (body.services or {}).items():
            if isinstance(v, dict):
                d.services.setdefault(k, {}).update(v)
            else:
                d.services[k] = v
        dns = d.services.get('dns') or {}
        if dns.get('enabled'):
            d.dns_local = {str(r.get('name','')).lower().rstrip('.'): str(r.get('ip','')).strip()
                           for r in (dns.get('records') or []) if r.get('name') and r.get('ip')}
        return {"ok": True, "services": d.services}


class HttpBrowseIn(BaseModel):
    url: str
    source: str | None = None


@app.post("/api/services/http")
def sim_http_browse(body: HttpBrowseIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        url = (body.url or '').strip()
        hostpart = url.replace('http://','').replace('https://','').split('/')[0].split(':')[0].lower()
        path = '/'
        tmp = url.replace('http://','').replace('https://','')
        if '/' in tmp:
            path = '/' + tmp.split('/',1)[1]
        if not path: path = '/'
        target = None
        for dev in w.net.devices.values():
            for iface in getattr(dev,'interfaces',{}).values():
                if iface.ip == hostpart:
                    target = dev
                    break
            if target: break
        if target is None:
            ip = w.net.resolve_name(hostpart)
            if ip:
                for dev in w.net.devices.values():
                    for iface in getattr(dev,'interfaces',{}).values():
                        if iface.ip == ip:
                            target = dev
                            break
                    if target: break
        if target is None:
            return {"ok": False, "error": f"Host not found: {hostpart}"}
        svc = getattr(target, 'services', {}) or {}
        http_cfg = svc.get('http') or {}
        if not http_cfg.get('enabled'):
            return {"ok": False, "error": f"HTTP service is not enabled on {target.name}"}
        for page in (http_cfg.get('pages') or []):
            if str(page.get('path','/')) == path:
                return {"ok": True, "host": target.name, "path": path, "status": 200, "content": page.get('content','')}
        pages = http_cfg.get('pages') or []
        if pages:
            return {"ok": True, "host": target.name, "path": path, "status": 200, "content": pages[0].get('content',''), "note": "default page"}
        return {"ok": False, "error": "No pages configured"}


@app.post("/api/services/action")
def sim_service_action(body: dict, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        name = body.get('device')
        action = body.get('action')
        d = w.net.devices.get(name)
        if not d or not hasattr(d, 'services'):
            raise HTTPException(404, 'service device not found')
        svc = d.services
        if action == 'ntp':
            ntp = svc.get('ntp') or {}
            if not ntp.get('enabled'):
                return {'ok': False, 'error': 'NTP service is disabled'}
            return {'ok': True, 'time': '2026-01-01T00:00:00Z', 'stratum': ntp.get('stratum',8), 'device': name}
        if action == 'syslog':
            sl = svc.get('syslog') or {}
            if not sl.get('enabled'):
                return {'ok': False, 'error': 'Syslog service is disabled'}
            msg = str(body.get('message','test log'))
            logs = sl.setdefault('logs', [])
            logs.append({'message': msg})
            return {'ok': True, 'count': len(logs), 'logs': logs[-20:]}
        if action == 'ftp-list':
            ftp = svc.get('ftp') or {}
            if not ftp.get('enabled'):
                return {'ok': False, 'error': 'FTP service is disabled'}
            return {'ok': True, 'files': ftp.get('files', [])}
        if action == 'tftp-list':
            tftp = svc.get('tftp') or {}
            if not tftp.get('enabled'):
                return {'ok': False, 'error': 'TFTP service is disabled'}
            return {'ok': True, 'files': tftp.get('files', [])}
        return {'ok': False, 'error': f'unsupported action: {action}'}


@app.post("/api/cli")
def run_cli(request: Request, body: CliIn, x_workspace: str | None = Header(default=None),
            x_netlab_exam_token: str | None = Header(default=None),
            x_request_id: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        if body.device not in w.net.devices:
            raise HTTPException(404, "no such device")
        # Idempotency: a retry after a dropped response must not execute the
        # configuration command twice (or duplicate its evidence entry).
        if x_request_id:
            cached = w.request_cache.get(x_request_id)
            if cached and cached.get("device") == body.device and cached.get("command") == body.command:
                return {"output": cached["output"], "prompt": cached["prompt"], "cached": True}
        sess = w.session(body.device)
        output = sess.execute(body.command)
        entry = record_command(
            exam_api.repo, w,
            device_name=body.device, command=body.command, output=output,
            prompt=sess.prompt, request_id=x_request_id, source="cli",
            session_token=x_netlab_exam_token,
        )
        # Feed the portal live command center from the real CLI execution path.
        # A portal failure must never break the simulator console.
        if entry and x_netlab_exam_token:
            try:
                from portal import events as portal_events
                from portal import exams as portal_exams

                legacy_session = exam_api.repo.get_session(x_netlab_exam_token)
                if legacy_session:
                    exam_row = portal_exams.repo.get("exam", str(legacy_session["examId"])) or {}
                    qid = portal_exams.exam_question_id(
                        exam_row, int(legacy_session.get("currentIndex", 0)))
                    portal_events.record_event(
                        "DEVICE_COMMAND_EXECUTED",
                        exam_id=str(legacy_session["examId"]),
                        student_id=str(legacy_session["studentId"]),
                        question_id=qid,
                        device_id=body.device,
                        event_id=x_request_id,
                        payload={
                            "command": body.command,
                            "success": True,
                            "output": output[:4000],
                            "prompt": sess.prompt,
                            "privileged": str(sess.prompt).endswith("#"),
                            "permitted": True,
                        },
                        source="cli",
                    )
            except Exception:
                pass
        if x_request_id:
            w.request_cache[x_request_id] = {
                "device": body.device, "command": body.command,
                "output": output, "prompt": sess.prompt,
            }
            if len(w.request_cache) > 250:
                for old in list(w.request_cache)[:50]:
                    w.request_cache.pop(old, None)
        # Pure reads/help that produced no evidence can skip the state write;
        # anything logged must be persisted so it survives a refresh.
        head = body.command.strip().split()[:1]
        if entry is None and head and head[0].lower() in ("show", "?"):
            request.state.skip_persistence = True
        return {"output": output, "prompt": sess.prompt}


@app.get("/api/cli/{device}/prompt")
def cli_prompt(device: str, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        if device not in w.net.devices:
            raise HTTPException(404, "no such device")
        return {"prompt": w.session(device).prompt}


@app.post("/api/ping")
def run_ping(body: PingIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return w.net.ping(body.src, body.dst, body.count)


@app.post("/api/traceroute")
def run_traceroute(body: PingIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return w.net.traceroute(body.src, body.dst)


@app.post("/api/reset")
def reset(x_workspace: str | None = Header(default=None)):
    w = store.reset(x_workspace or "default")
    with w.lock:
        return w.topology()


@app.post("/api/sample")
def sample(x_workspace: str | None = Header(default=None)):
    w = store.reset(x_workspace or "default")
    with w.lock:
        w.load_sample()
        save_ws(x_workspace, w)
        return w.topology()


@app.get("/api/capture/stream")
async def stream_capture(workspace: str | None = None, gap: int = 110):
    """Server-Sent Events stream of the most recent capture, one frame per tick.

    EventSource cannot set request headers, so the workspace rides as a query
    param. Each frame is emitted as a dissected JSON object; a final ``end``
    event closes the stream. This is the "live" Packet-Tracer-style feed: the
    frames were computed by the engine, then paced out over the wire.
    """
    w = ws(workspace)
    with w.lock:
        frames = dissect.capture_list(list(w.net.last_capture))
    delay = max(0.0, min(gap, 2000) / 1000.0)

    async def gen():
        for f in frames:
            yield f"data: {json.dumps(f)}\n\n"
            await asyncio.sleep(delay)
        yield "event: end\ndata: {}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/capture.pcap")
def download_pcap(x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        data = pcap.to_pcap(w.net.last_capture)
    return Response(
        content=data,
        media_type="application/vnd.tcpdump.pcap",
        headers={"Content-Disposition": "attachment; filename=netsim-capture.pcap"},
    )


@app.post("/api/tutor")
def ask_tutor(body: TutorIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return tutor.explain(w.net, body.question)


@app.post("/api/lab/apply")
def apply_lab(body: LabSpecIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        result = w.apply_lab(body.spec)
        save_ws(x_workspace, w)
        return result


@app.get("/api/templates")
def get_templates():
    return {"templates": templates.list_templates()}


@app.post("/api/templates/apply")
def apply_template(body: TemplateIn, x_workspace: str | None = Header(default=None)):
    tpl = templates.get_template(body.id)
    if tpl is None:
        raise HTTPException(404, "no such template")
    w = store.reset(x_workspace or "default")
    with w.lock:
        result = w.apply_lab(tpl["spec"])
    return {
        "id": tpl["id"],
        "name": tpl["name"],
        "objective": tpl["objective"],
        "checks": tpl["spec"].get("checks", []),
        "topology": result["topology"],
        "errors": result["errors"],
    }


@app.get("/api/lab/export")
def export_lab(x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return w.export_lab()


@app.post("/api/lab/grade")
def grade_lab(body: GradeIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return labs.grade_lab(w.net, body.checks)


def _run_config(w, device: str, lines: list, *, session_token: str | None = None,
                request_id: str | None = None) -> dict:
    """netmiko-style: enter config mode, run lines, leave. Returns per-line output.

    Config pushed through automation is evidence too: each line is recorded by
    the same logger used by the interactive CLI.
    """
    if device not in w.net.devices:
        raise HTTPException(404, "no such device")
    sess = w.session(device)
    outputs = []
    errors = []
    for i, cmd in enumerate(["enable", "configure terminal", *lines, "end"]):
        out = sess.execute(cmd)
        record_command(
            exam_api.repo, w, device_name=device, command=cmd, output=out,
            prompt=sess.prompt,
            request_id=f"{request_id}:{i}" if request_id else None,
            source="automation", session_token=session_token,
        )
        if cmd not in ("enable", "configure terminal", "end"):
            outputs.append({"command": cmd, "output": out})
            if out.startswith("%"):
                errors.append(f"'{cmd}' -> {out}")
    return {"applied": outputs, "errors": errors, "prompt": sess.prompt}


@app.post("/api/automation/push")
def automation_push(body: PushIn, x_workspace: str | None = Header(default=None),
                    x_netlab_exam_token: str | None = Header(default=None),
                    x_request_id: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return _run_config(w, body.device, list(body.config),
                           session_token=x_netlab_exam_token, request_id=x_request_id)


@app.get("/api/automation/intent/{device}")
def automation_get_intent(device: str, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(device)
        if dev is None:
            raise HTTPException(404, "no such device")
        return automation.device_intent(dev)


@app.post("/api/automation/intent")
def automation_apply_intent(body: IntentIn, x_workspace: str | None = Header(default=None),
                            x_netlab_exam_token: str | None = Header(default=None),
                            x_request_id: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        lines = automation.intent_to_cli(body.intent)
        result = _run_config(w, body.device, lines,
                             session_token=x_netlab_exam_token, request_id=x_request_id)
        result["generated_cli"] = lines
        result["intent"] = automation.device_intent(w.net.devices[body.device])
        return result


@app.post("/api/automation/render")
def automation_render(body: RenderIn, x_workspace: str | None = Header(default=None),
                      x_netlab_exam_token: str | None = Header(default=None),
                      x_request_id: str | None = Header(default=None)):
    rendered = automation.render_template(body.template, body.variables)
    lines = [ln for ln in (line.rstrip() for line in rendered.splitlines()) if ln]
    out = {"rendered": rendered, "lines": lines}
    if body.push and body.device:
        w = ws(x_workspace)
        with w.lock:
            out["result"] = _run_config(w, body.device, lines,
                                        session_token=x_netlab_exam_token, request_id=x_request_id)
    return out


@app.post("/api/automation/snapshot")
def automation_snapshot(x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        w.baseline = automation.snapshot(w.net)
        return {"baseline": w.baseline}


@app.get("/api/automation/drift")
def automation_drift(x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        if w.baseline is None:
            raise HTTPException(409, "no baseline snapshot; POST /api/automation/snapshot first")
        current = automation.snapshot(w.net)
        drift = automation.diff_snapshots(w.baseline, current)
        return {"drift": drift, "in_sync": not drift}


@app.post("/api/automation/validate")
def automation_validate(body: ValidateIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return automation.validate(w.net, body.assertions)


@app.post("/api/wireless/device")
def wireless_add_device(body: WifiDeviceIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        try:
            if body.kind == "ap":
                w.net.add_ap(body.name, body.x, body.y)
            elif body.kind == "wifi-client":
                w.net.add_wifi_client(body.name, body.x, body.y)
            elif body.kind == "wlc":
                w.net.add_wlc(body.name)
            else:
                raise HTTPException(400, f"unknown wireless kind {body.kind}")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        w.positions[body.name] = {"x": body.x, "y": body.y}
        return {"ok": True, "topology": w.topology()}


@app.post("/api/wireless/ssid")
def wireless_add_ssid(body: SsidIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(body.device)
        cfg = {"auth": body.auth, "psk": body.psk, "vlan": body.vlan,
               "wmm": body.wmm, "hidden": body.hidden}
        if isinstance(dev, wireless.AccessPoint):
            dev.ssids[body.ssid] = cfg
        elif isinstance(dev, wireless.WirelessLANController):
            dev.wlans[body.ssid] = cfg
        else:
            raise HTTPException(400, "device is not an AP or WLC")
        return {"ok": True, "ssid": body.ssid}


@app.post("/api/wireless/profile")
def wireless_add_profile(body: WifiProfileIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(body.client)
        if not isinstance(dev, wireless.WirelessClient):
            raise HTTPException(400, "not a wireless client")
        dev.profiles[body.ssid] = body.psk
        return {"ok": True}


@app.post("/api/wireless/capwap")
def wireless_capwap(body: CapwapIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        res = wireless.capwap_join(w.net, body.ap, body.wlc)
        if not res["ok"]:
            raise HTTPException(400, res["error"])
        return res


@app.post("/api/wireless/scan")
def wireless_scan(body: WifiActionIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        dev = w.net.devices.get(body.client)
        if not isinstance(dev, wireless.WirelessClient):
            raise HTTPException(400, "not a wireless client")
        return {"results": wireless.scan(w.net, dev)}


@app.post("/api/wireless/associate")
def wireless_associate(body: WifiActionIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return wireless.associate(w.net, body.client, body.ssid)


@app.post("/api/wireless/move")
def wireless_move(body: WifiActionIn, x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        if body.x is None or body.y is None:
            raise HTTPException(400, "x and y are required")
        res = wireless.move(w.net, body.client, body.x, body.y)
        w.positions[body.client] = {"x": body.x, "y": body.y}
        return res


@app.get("/api/wireless/status")
def wireless_status(x_workspace: str | None = Header(default=None)):
    w = ws(x_workspace)
    with w.lock:
        return wireless.status(w.net)


@app.post("/api/wan/ppp")
def wan_ppp(body: PppIn):
    if body.pppoe:
        return wan.pppoe_session(body.auth, body.client, body.server_users)
    return wan.ppp_negotiate(body.auth, body.client, body.server_users)


@app.post("/api/wan/qos/classify")
def wan_qos_classify(body: QosClassifyIn):
    return {"class": wan.classify(body.packet, body.classes)}


@app.post("/api/wan/qos/police")
def wan_qos_police(body: QosPoliceIn):
    pkts = [(float(t), int(s)) for t, s in body.packets]
    return wan.police(pkts, body.cir_bps, body.bc_bytes)


@app.post("/api/wan/qos/schedule")
def wan_qos_schedule(body: QosScheduleIn):
    return {"order": wan.llq_schedule(body.queues, body.rounds)}


def _to_path(d: dict) -> wan.SdwanPath:
    tloc = wan.Tloc(d["system_ip"], d["color"], d.get("encap", "ipsec"))
    return wan.SdwanPath(tloc, loss=d.get("loss", 0.0), latency=d.get("latency", 0.0),
                         jitter=d.get("jitter", 0.0), up=d.get("up", True),
                         preference=d.get("preference", 0))


def _path_out(p: wan.SdwanPath | None) -> dict | None:
    if p is None:
        return None
    return {"system_ip": p.tloc.system_ip, "color": p.tloc.color,
            "encap": p.tloc.encap, "loss": p.loss, "latency": p.latency,
            "jitter": p.jitter, "preference": p.preference, "bfd": wan.bfd_state(p)}


@app.post("/api/wan/sdwan/route")
def wan_sdwan_route(body: SdwanIn):
    paths = [_to_path(d) for d in body.paths]
    res = wan.app_aware_route(paths, body.sla, body.preferred_colors)
    best = wan.omp_best_path(paths)
    return {"chosen": _path_out(res["chosen"]), "omp_best": _path_out(best),
            "sla_met": res["sla_met"], "fallback": res["fallback"],
            "eligible_colors": res["eligible_colors"]}


@app.post("/api/wan/vxlan")
def wan_vxlan(body: VxlanIn):
    fabric = wan.VxlanFabric()
    for v in body.vteps:
        fabric.add_vtep(v["name"], v["ip"], v.get("vnis", []))
    routes = [fabric.evpn_advertise(a["vtep"], a["vni"], a["mac"]) for a in body.advertise]
    out = {"evpn_routes": routes,
           "mac_table": [{"vni": k[0], "mac": k[1], "vtep": v}
                         for k, v in fabric.mac_table.items()]}
    if body.forward:
        out["forward"] = fabric.forward(body.forward["src_vtep"],
                                        body.forward["vni"], body.forward["dst_mac"])
    return out


@app.post("/api/wan/mpls")
def wan_mpls(body: MplsIn):
    return wan.ldp_lsp(body.path, body.fec, php=body.php)


@app.post("/api/wan/sr")
def wan_sr(body: SrIn):
    try:
        return wan.sr_resolve(body.sid_list, body.node_sids)
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


app.include_router(exam_api.router)

# Institutional portal: separate package, same FastAPI process and StateStore.
portal_security.bootstrap_admin()
app.include_router(portal_api.router)
app.mount("/portal-static", StaticFiles(directory=config.PORTAL_STATIC_DIR), name="portal-static")


@app.get("/healthz")
def healthz():
    info = {"status": "ok", "store": store._store.mode}
    # Diagnostic: names of KV-related env vars visible to this function (never values).
    info["kv_env"] = {
        "KV_REST_API_URL": bool(os.environ.get("KV_REST_API_URL")),
        "KV_REST_API_TOKEN": bool(os.environ.get("KV_REST_API_TOKEN")),
        "UPSTASH_REDIS_REST_URL": bool(os.environ.get("UPSTASH_REDIS_REST_URL")),
        "UPSTASH_REDIS_REST_TOKEN": bool(os.environ.get("UPSTASH_REDIS_REST_TOKEN")),
        "REDIS_URL": bool(os.environ.get("REDIS_URL")),
        "REDIS_TLS_URL": bool(os.environ.get("REDIS_TLS_URL")),
    }
    info["kv_env_names"] = sorted(
        k for k in os.environ if any(t in k.upper() for t in ("KV", "UPSTASH", "REDIS", "REST"))
    )
    if store._store.mode == "file":
        info["warning"] = (
            "No shared store configured. Set REDIS_URL (redis:// or rediss://), or "
            "KV_REST_API_URL/KV_REST_API_TOKEN, or "
            "UPSTASH_REDIS_REST_URL/UPSTASH_REDIS_REST_TOKEN. On serverless hosts "
            "state is ephemeral and requests can hit instances missing your topology."
        )
    return info


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
