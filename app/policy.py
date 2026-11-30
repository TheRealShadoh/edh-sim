"""Learned answers for the AI pilot.

Every answer the model gives is recorded against an exact description of the situation it was asked about.
Once the same situation has drawn the same answer several times, later games answer it from this table
instead of asking the model. Anything not in the table still goes to the model, and its answer is added.

Matching is strict on purpose: the decision type, the phase, this seat's hand, board and mana, every
opponent's board, the stack and the exact options on offer must all be the same. A table belongs to one
decklist and one strategy; when either changes it starts again, because habits learned under an old plan
would be replayed otherwise.
"""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from pathlib import Path

from . import config

DIR = config.DATA_DIR / "policy"
AGREE = 0.8            # share of recorded answers the top answer needs before it is reused
AUDIT = 0.05           # share of table answers that are also put to the model, to check the table still agrees
MAX_ENTRIES = 40000
_lock = threading.Lock()
_cache: dict[str, dict] = {}
_dirty: dict[str, int] = {}


def min_repeats() -> int:
    """How many identical answers a situation needs before the table answers it. 0 switches the table off."""
    try:
        return max(0, min(50, int(config.load_settings().get("policy_min", 3))))
    except Exception:
        return 3


def _path(deck_id: str) -> Path:
    return DIR / (hashlib.sha1(deck_id.encode()).hexdigest()[:10] + "-" + "".join(c if c.isalnum() else "_" for c in deck_id)[:50] + ".json")


def version(deck_id: str, strategy: str) -> str:
    try:
        from . import versions
        lh = versions.current_hash(deck_id) or ""
    except Exception:
        lh = ""
    return hashlib.sha1((lh + "\n" + (strategy or "").strip()).encode()).hexdigest()[:12]


def _blank(ver: str) -> dict:
    return {"ver": ver, "created": time.time(), "entries": {}, "hits": 0, "asks": 0, "audits": 0, "audit_agree": 0}


def _load(deck_id: str, ver: str) -> dict:
    t = _cache.get(deck_id)
    if t is None:
        try:
            t = json.loads(_path(deck_id).read_text(encoding="utf-8"))
        except Exception:
            t = _blank(ver)
        _cache[deck_id] = t
    if t.get("ver") != ver:                    # the list or the strategy changed: old habits no longer apply
        t = _cache[deck_id] = _blank(ver)
        _dirty[deck_id] = 10 ** 6
    return t


def _save(deck_id: str, force: bool = False):
    if not force and _dirty.get(deck_id, 0) < 25:
        return
    t = _cache.get(deck_id)
    if t is None:
        return
    if len(t["entries"]) > MAX_ENTRIES:          # keep what was seen most recently
        keep = sorted(t["entries"].items(), key=lambda kv: -kv[1].get("t", 0))[:MAX_ENTRIES * 3 // 4]
        t["entries"] = dict(keep)
    DIR.mkdir(parents=True, exist_ok=True)
    p = _path(deck_id)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(t, separators=(",", ":")), encoding="utf-8")
    tmp.replace(p)
    _dirty[deck_id] = 0


def flush(deck_id: str | None = None):
    with _lock:
        for d in ([deck_id] if deck_id else list(_cache)):
            if _dirty.get(d):
                _save(d, force=True)


def _bucket(life) -> str:
    try:
        life = int(life)
    except Exception:
        return "?"
    return "low" if life <= 10 else "mid" if life <= 25 else "high"


def signature(kind: str, d: dict, extra) -> str:
    """An exact description of the situation, independent of the order cards happen to be listed in."""
    me = d.get("me") or {}
    opp = sorted((o["name"].split("-", 1)[-1], sorted(o.get("board") or []), _bucket(o.get("life")), o.get("lands")) for o in d.get("opponents") or [])
    body = [kind, d.get("phase"), d.get("active"), sorted(me.get("hand") or []), sorted(me.get("board") or []), me.get("lands"),
            me.get("lands_untapped"), sorted(me.get("command") or []), _bucket(me.get("life")), opp, d.get("stack") or [], extra]
    return hashlib.sha1(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:20]


def lookup(deck_id: str, ver: str, sig: str):
    """(answer, audit): the learned answer for this situation, or (None, False). `audit` asks the caller to put the
    situation to the model as well and report back with `audited`."""
    n = min_repeats()
    if not n:
        return None, False
    with _lock:
        t = _load(deck_id, ver)
        e = t["entries"].get(sig)
        if not e:
            return None, False
        total = sum(e["a"].values())
        top, cnt = max(e["a"].items(), key=lambda kv: kv[1])
        if cnt < n or cnt / total < AGREE:
            return None, False
        e["t"] = time.time()
        e["h"] = e.get("h", 0) + 1
        t["hits"] += 1
        _dirty[deck_id] = _dirty.get(deck_id, 0) + 1
        _save(deck_id)
        return json.loads(top), random.random() < AUDIT


def learn(deck_id: str, ver: str, sig: str, answer, audit_of=None):
    """Record the model's answer. With `audit_of` (the table's answer for the same situation) it also scores the table."""
    if answer is None or not min_repeats():
        return
    key = json.dumps(answer, sort_keys=True, separators=(",", ":"))
    with _lock:
        t = _load(deck_id, ver)
        e = t["entries"].setdefault(sig, {"a": {}, "t": 0})
        e["a"][key] = e["a"].get(key, 0) + 1
        e["t"] = time.time()
        t["asks"] += 1
        if audit_of is not None:
            t["audits"] += 1
            t["audit_agree"] += 1 if json.dumps(audit_of, sort_keys=True, separators=(",", ":")) == key else 0
        _dirty[deck_id] = _dirty.get(deck_id, 0) + 1
        _save(deck_id)


def summary(deck_id: str, strategy: str = "") -> dict:
    n = min_repeats()
    with _lock:
        t = _load(deck_id, version(deck_id, strategy))
        ready = 0
        for e in t["entries"].values():
            total = sum(e["a"].values())
            cnt = max(e["a"].values())
            if n and cnt >= n and cnt / total >= AGREE:
                ready += 1
        return {"on": bool(n), "min_repeats": n, "situations": len(t["entries"]), "ready": ready, "hits": t["hits"], "asks": t["asks"],
                "audits": t["audits"], "audit_agree": t["audit_agree"], "since": t.get("created")}


def forget(deck_id: str):
    with _lock:
        _cache.pop(deck_id, None)
        _dirty.pop(deck_id, None)
        try:
            _path(deck_id).unlink()
        except FileNotFoundError:
            pass
