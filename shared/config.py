"""Environment-driven settings shared by the simulator and portal."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Portal UI assets are separate from the simulator SPA but served by the same app.
PORTAL_STATIC_DIR = ROOT / "portal" / "static"
PORTAL_COOKIE_NAME = "netlab_portal_session"
PORTAL_SESSION_TTL_SECONDS = int(os.environ.get("NETLAB_PORTAL_SESSION_TTL", "28800"))
PORTAL_EXAM_SESSION_TTL_SECONDS = int(os.environ.get("NETLAB_EXAM_SESSION_TTL", "14400"))
PORTAL_RESET_TTL_SECONDS = int(os.environ.get("NETLAB_RESET_TTL", "1800"))
PORTAL_SECURE_COOKIES = os.environ.get("NETLAB_PORTAL_SECURE_COOKIES", "").lower() in {
    "1", "true", "yes", "on"
}
PORTAL_ALLOW_DEV_RESET_TOKEN = os.environ.get(
    "NETLAB_PORTAL_DEV_RESET", ""
).lower() in {"1", "true", "yes", "on"}

# Bootstrap credentials are used only when the user store is empty.
BOOTSTRAP_ADMIN_USERNAME = os.environ.get("NETLAB_ADMIN_USERNAME", "admin")
BOOTSTRAP_ADMIN_PASSWORD = os.environ.get("NETLAB_ADMIN_PASSWORD", "Admin@12345")
BOOTSTRAP_ADMIN_NAME = os.environ.get("NETLAB_ADMIN_NAME", "System Administrator")

# Branding
PRODUCT_NAME = "NETLAB"
PRODUCT_TAGLINE = "Network Simulation & Examination Management Platform"
