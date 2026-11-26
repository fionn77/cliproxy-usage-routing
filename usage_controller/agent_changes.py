"""Changes agents make through the MCP endpoint, queued for a phone notification.

The MCP server appends one JSON line per change it carried out (tool, what it
did, the user's quoted words). The Home Assistant publisher (home_assistant.py)
takes the queue, sends each line as a notification event and removes it once
sent; after a failed send the lines wait for the next run. Both sides hold a
lock file, so a change recorded while the publisher takes the queue is kept.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

TEXT_MAX = 300
UNDO_HOURS = 24          # how long a change can be undone from its notification
UNDO_KEEP = 50


def queue_path() -> Path:
    """Read when used, so tests that set the variable after import never touch the live queue."""
    default = Path(os.environ.get("CLIPROXY_USAGE_STATE", Path.home() / ".local/state/cliproxy-usage"))
    return Path(os.environ.get("CLIPROXY_AGENT_CHANGES", default / "agent-changes.jsonl"))


def _sending() -> Path:
    return queue_path().with_suffix(".sending")


@contextmanager
def _locked():
    path = queue_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path.with_suffix(".lock"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def record(tool: str, text: str, words: str = "", now: datetime | None = None, undo_id: str = "") -> None:
    line = {"tool": tool, "text": text[:TEXT_MAX], "words": (words or "")[:TEXT_MAX],
            "at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            **({"undo_id": undo_id} if undo_id else {})}
    with _locked() as path:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as stream:
            stream.write(json.dumps(line) + "\n")


def _read(path: Path) -> list[dict]:
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def take() -> list[dict]:
    """Every change not yet sent (earlier unsent ones first); call sent() after sending them."""
    with _locked() as path:
        items = _read(_sending()) + _read(path)
        if items:
            fd = os.open(_sending(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.writelines(json.dumps(item) + "\n" for item in items)
        path.unlink(missing_ok=True)
    return items


def sent() -> None:
    _sending().unlink(missing_ok=True)


# --- Undo: the settings before and after each change ---------------------------

def _undo_path() -> Path:
    return queue_path().with_name("agent-undo.json")


def _undo_items(now: datetime) -> dict:
    try:
        items = json.loads(_undo_path().read_text())
    except (FileNotFoundError, ValueError):
        return {}
    keep = {}
    for key, item in items.items():
        try:
            if (now - datetime.fromisoformat(item["at"])).total_seconds() < UNDO_HOURS * 3600:
                keep[key] = item
        except (KeyError, TypeError, ValueError):
            continue
    return keep


def _write_undo(items: dict) -> None:
    fd = os.open(_undo_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(items, stream)


def save_undo(item: dict, now: datetime | None = None) -> str:
    """Keep what is needed to undo one change; returns its id."""
    now = now or datetime.now(timezone.utc)
    with _locked():
        items = _undo_items(now)
        key = secrets.token_hex(6)
        items[key] = {**item, "at": now.isoformat(timespec="seconds")}
        _write_undo(dict(sorted(items.items(), key=lambda kv: kv[1]["at"])[-UNDO_KEEP:]))
    return key


def pop_undo(key: str, now: datetime | None = None) -> dict | None:
    """The change to undo (removed, so it is undone once), or None when unknown or too old."""
    with _locked():
        items = _undo_items(now or datetime.now(timezone.utc))
        item = items.pop(key, None)
        _write_undo(items)
    return item
