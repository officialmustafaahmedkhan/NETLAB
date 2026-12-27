"""Deterministic topology PNG rendering.

The SPA uploads a PNG of what the student actually sees.  This renderer is the
server-side fallback used when a browser cannot rasterize its SVG (headless
clients, API-only submissions, retries after a connection loss) and for tests.
It draws directly from the same ``Workspace.topology()`` payload used by the
canvas, so device IDs, names, links and interface labels stay consistent.
"""

from __future__ import annotations

import base64
import math
from io import BytesIO
from typing import Any

from PIL import Image, ImageDraw, ImageFont

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_NODE_W = 168
_NODE_H = 92
_PAD = 96
_BG = (13, 18, 30)
_GRID = (27, 35, 54)
_NODE_BG = (22, 30, 47)
_NODE_BORDER = (72, 103, 148)
_TEXT = (226, 234, 246)
_MUTED = (138, 158, 188)
_ACCENT = (44, 212, 191)
_LINK_UP = (62, 201, 184)
_LINK_DOWN = (194, 91, 91)

_KIND_COLORS = {
    "router": (52, 152, 219),
    "switch": (46, 204, 113),
    "host": (155, 120, 240),
    "ap": (241, 168, 57),
    "wifi-client": (241, 168, 57),
    "wlc": (241, 168, 57),
}


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _short_if(name: str) -> str:
    return (
        str(name or "")
        .replace("GigabitEthernet", "Gi")
        .replace("TenGigabitEthernet", "Te")
        .replace("FastEthernet", "Fa")
        .replace("Ethernet", "Eth")
    )


def validate_png(data: bytes) -> bool:
    return len(data) > 24 and data[:8] == _PNG_MAGIC


def decode_png_base64(value: str | None) -> bytes | None:
    if not value:
        return None
    try:
        raw = base64.b64decode(value.split(",", 1)[-1], validate=False)
    except Exception:
        return None
    return raw if validate_png(raw) else None


def encode_png_base64(data: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def render_topology_png(topology: dict[str, Any], *, title: str = "NETLAB Topology") -> bytes:
    """Render devices, links, interface labels and status from topology data."""
    devices = [d for d in (topology or {}).get("devices", []) if isinstance(d, dict)]
    links = [ln for ln in (topology or {}).get("links", []) if isinstance(ln, dict)]
    positions: dict[str, tuple[float, float]] = {}
    for d in devices:
        p = d.get("position") or {}
        try:
            x, y = float(p.get("x", 0)), float(p.get("y", 0))
        except (TypeError, ValueError):
            x, y = 0.0, 0.0
        positions[str(d.get("name", ""))] = (x, y)

    if positions:
        min_x = min(x for x, _ in positions.values()) - _NODE_W // 2
        max_x = max(x for x, _ in positions.values()) + _NODE_W // 2
        min_y = min(y for _, y in positions.values()) - _NODE_H // 2
        max_y = max(y for _, y in positions.values()) + _NODE_H // 2
    else:
        min_x, min_y, max_x, max_y = 0, 0, 900, 520

    width = int(max(900, max_x - min_x + 2 * _PAD))
    height = int(max(520, max_y - min_y + 2 * _PAD + 80))
    ox, oy = _PAD - min_x, _PAD + 60 - min_y
    img = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(img)

    # Subtle grid, matching the editor's coordinate system.
    for gx in range(0, width, 24):
        draw.line((gx, 0, gx, height), fill=_GRID, width=1)
    for gy in range(0, height, 24):
        draw.line((0, gy, width, gy), fill=_GRID, width=1)

    f_title = _font(24, bold=True)
    f_label = _font(17, bold=True)
    f_small = _font(13)
    f_sub = _font(12)
    draw.text((28, 20), title, font=f_title, fill=_TEXT)
    draw.text((28, 50), f"{len(devices)} devices · {len(links)} links", font=f_sub, fill=_MUTED)

    def center(name: str) -> tuple[int, int]:
        x, y = positions.get(name, (0, 0))
        return int(x + ox), int(y + oy)

    for ln in links:
        a = ln.get("a") or ln.get("source") or {}
        b = ln.get("b") or ln.get("destination") or {}
        a_name = str(a.get("device") or a.get("deviceId") or "")
        b_name = str(b.get("device") or b.get("deviceId") or "")
        if a_name not in positions or b_name not in positions:
            continue
        x1, y1 = center(a_name)
        x2, y2 = center(b_name)
        up = bool(ln.get("up", True))
        color = _LINK_UP if up else _LINK_DOWN
        draw.line((x1, y1, x2, y2), fill=color, width=3 if up else 2)
        draw.ellipse((x1 - 4, y1 - 4, x1 + 4, y1 + 4), fill=color)
        draw.ellipse((x2 - 4, y2 - 4, x2 + 4, y2 + 4), fill=color)

        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy) or 1.0
        for (src, ifname) in ((a, a.get("interface") or a.get("interfaceId")),
                              (b, b.get("interface") or b.get("interfaceId"))):
            if not ifname:
                continue
            if src is a:
                px, py, vx, vy = x1, y1, dx, dy
            else:
                px, py, vx, vy = x2, y2, -dx, -dy
            off = min(length * 0.34, max(46, length / 2 - 20))
            tx = px + (vx / length) * off
            ty = py + (vy / length) * off
            label = _short_if(str(ifname))
            box = draw.textbbox((0, 0), label, font=f_small)
            draw.rectangle(
                (tx - (box[2] - box[0]) / 2 - 5, ty - 9,
                 tx + (box[2] - box[0]) / 2 + 5, ty + 9),
                fill=_BG,
            )
            draw.text((tx - (box[2] - box[0]) / 2, ty - 7), label, font=f_small, fill=_MUTED)

    for d in devices:
        name = str(d.get("name", ""))
        if name not in positions:
            continue
        cx, cy = center(name)
        left, top = cx - _NODE_W // 2, cy - _NODE_H // 2
        kind = str(d.get("kind", "device"))
        accent = _KIND_COLORS.get(kind, _ACCENT)
        draw.rounded_rectangle(
            (left, top, left + _NODE_W, top + _NODE_H),
            radius=10, fill=_NODE_BG, outline=_NODE_BORDER, width=2,
        )
        draw.rounded_rectangle((left, top, left + 6, top + _NODE_H), radius=3, fill=accent)
        label = str(d.get("hostname") or d.get("name") or "Device")
        draw.text((left + 18, top + 12), label[:22], font=f_label, fill=_TEXT)
        role = str(d.get("model") or d.get("displayName") or kind)
        draw.text((left + 18, top + 38), role[:28], font=f_small, fill=_MUTED)
        ips = [i.get("ip") for i in (d.get("interfaces") or []) if isinstance(i, dict) and i.get("ip")]
        if ips:
            draw.text((left + 18, top + 61), str(ips[0]), font=f_sub, fill=accent)
        if d.get("powered_on") is False:
            draw.text((left + _NODE_W - 42, top + 12), "OFF", font=f_sub, fill=_LINK_DOWN)

    draw.text((28, height - 28), "NETLAB · automatic examination evidence capture", font=f_sub, fill=_MUTED)
    out = BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()
