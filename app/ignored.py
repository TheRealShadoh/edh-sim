"""Recommendations the owner has declined, with the reason. Kept per deck so they stop being suggested."""
from __future__ import annotations

import json
import re
import threading
import time

from . import config

DIR = config.DATA_DIR / "ignored"
_lock = threading.Lock()


def _path(deck_id: str):
    return DIR / (re.sub(r"[^\w.-]+", "_", deck_id) + ".json")


def load(deck_id: str) -> list[dict]:
    try:
        return json.loads(_path(deck_id).read_text("utf-8"))
    except Exception:
        return []


def names(deck_id: str, kind: str) -> set[str]:
    return {x["card"] for x in load(deck_id) if x.get("kind") == kind}


def add(deck_id: str, kind: str, card: str, reason: str) -> list[dict]:
    with _lock:
        rows = [x for x in load(deck_id) if not (x.get("kind") == kind and x.get("card") == card)]
        rows.append({"kind": kind, "card": card, "reason": (reason or "").strip()[:300], "t": time.time()})
        DIR.mkdir(parents=True, exist_ok=True)
        _path(deck_id).write_text(json.dumps(rows, indent=1), "utf-8")
        return rows


def remove(deck_id: str, kind: str, card: str) -> list[dict]:
    with _lock:
        rows = [x for x in load(deck_id) if not (x.get("kind") == kind and x.get("card") == card)]
        DIR.mkdir(parents=True, exist_ok=True)
        _path(deck_id).write_text(json.dumps(rows, indent=1), "utf-8")
        return rows
