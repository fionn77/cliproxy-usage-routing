"""Time zone for displayed times: CLIPROXY_TIMEZONE, else the system's, else UTC."""
from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _system() -> str | None:
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    path = Path("/etc/timezone")
    return path.read_text().strip() if path.is_file() else None


def zone() -> ZoneInfo:
    for name in (os.environ.get("CLIPROXY_TIMEZONE"), os.environ.get("TZ", "").lstrip(":"), _system()):
        if name:
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return ZoneInfo("UTC")


LOCAL = zone()
