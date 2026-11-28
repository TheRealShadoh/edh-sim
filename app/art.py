"""Card art lookup. Image URLs come from Scryfall once, are cached on disk, and the browser is
redirected to Scryfall's image CDN, so the API is hit at most once per card."""
from __future__ import annotations

import json
import threading
import time

from . import cards, config

_cache: dict[str, dict] | None = None
_lock = threading.Lock()
_miss: dict[str, float] = {}


def _load() -> dict[str, dict]:
    global _cache
    if _cache is None:
        p = config.DATA_DIR / "art_cache.json"
        try:
            _cache = json.loads(p.read_text("utf-8")) if p.exists() else {}
        except Exception:
            _cache = {}
    return _cache


def _save():
    try:
        (config.DATA_DIR / "art_cache.json").write_text(json.dumps(_cache), "utf-8")
    except Exception:
        pass


def _uris(obj: dict) -> dict | None:
    u = obj.get("image_uris") or ((obj.get("card_faces") or [{}])[0].get("image_uris"))
    if not u:
        return None
    return {"art": u.get("art_crop"), "normal": u.get("normal"), "small": u.get("small")}


def prefetch(names: list[str]):
    """Resolve many cards in a few requests (75 per call)."""
    if not config.ALLOW_NETWORK:
        return
    import requests

    cache = _load()
    todo = sorted({n.split(" // ")[0] for n in names if cards.norm(n.split(" // ")[0]) not in cache})
    for i in range(0, len(todo), 75):
        chunk = todo[i:i + 75]
        try:
            r = requests.post("https://api.scryfall.com/cards/collection",
                              json={"identifiers": [{"name": n} for n in chunk]},
                              headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"}, timeout=20)
            r.raise_for_status()
            with _lock:
                for obj in r.json().get("data", []):
                    u = _uris(obj)
                    if not u:
                        continue
                    cache[cards.norm(obj["name"])] = u
                    cache[cards.norm(obj["name"].split(" // ")[0])] = u
                _save()
        except Exception:
            return
        time.sleep(0.12)


def url(name: str, version: str = "art") -> str | None:
    cache = _load()
    key = cards.norm(name.split(" // ")[0])
    if key not in cache:
        if not config.ALLOW_NETWORK or time.time() - _miss.get(key, 0) < 600:
            return None
        prefetch([name])
        if key not in cache:
            _miss[key] = time.time()
            return None
    u = cache[key]
    return u.get(version) or u.get("normal")
