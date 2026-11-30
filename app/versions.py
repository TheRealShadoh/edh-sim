"""Decklist versions. Every distinct card list a deck has had is a version; results are filed under the
version that played them, so cards that have left the deck stop colouring its numbers. Old versions and
their results are kept and can be looked at any time."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time

from . import config

DIR = config.DATA_DIR / "versions"
_lock = threading.RLock()


def list_hash(deck: dict) -> str:
    return hashlib.sha1("|".join(sorted(f"{c['qty']} {c['name']}" for c in deck.get("cards", []))).encode()).hexdigest()[:12]


def _path(deck_id: str):
    return DIR / (re.sub(r"[^\w.-]+", "_", deck_id) + ".json")


def load(deck_id: str) -> list[dict]:
    try:
        return json.loads(_path(deck_id).read_text("utf-8"))["versions"]
    except Exception:
        return []


def _save(deck_id: str, versions: list[dict]):
    DIR.mkdir(parents=True, exist_ok=True)
    _path(deck_id).write_text(json.dumps({"versions": versions}, indent=1), "utf-8")


def _snapshot(deck: dict) -> dict:
    """The list-only numbers worth comparing between versions."""
    try:
        from . import analysis, decks
        st = analysis.deck_stats(decks.resolve(deck), deck.get("theme", ""))
        return {"lands": st["lands"], "flex_lands": st.get("flex_lands", 0), "avg_cmc": st["avg_cmc"], "curve": st["curve"],
                "roles": {k: st["role_counts"][k] for k in ("ramp", "draw", "removal", "wipe")}}
    except Exception:
        return {}


def ensure(deck: dict) -> tuple[dict, dict | None]:
    """Make sure the deck's current list is registered. Returns (current version, previous version or None when
    the list just changed). Precons never change, so they have a single implicit version."""
    h = list_hash(deck)
    if deck.get("precon"):
        return {"n": 1, "hash": h}, None
    with _lock:
        vs = load(deck["id"])
        if vs and vs[-1]["hash"] == h:
            return vs[-1], None
        names = {c["name"]: c["qty"] for c in deck.get("cards", [])}
        prev = vs[-1] if vs else None
        old = {c["name"]: c["qty"] for c in (prev or {}).get("cards", [])}
        again = next((v for v in vs if v["hash"] == h), None)          # the list went back to an earlier version: keep one history
        v = {"n": len(vs) + 1, "hash": h, "created": time.time(), "count": sum(names.values()),
             "cards": [{"name": n, "qty": q} for n, q in names.items()],
             "added": sorted(n for n in names if n not in old) if prev else [], "removed": sorted(n for n in old if n not in names) if prev else [],
             "same_as": again["n"] if again else None, "stats": _snapshot(deck)}
        vs.append(v)
        _save(deck["id"], vs)
        return v, prev


def current_hash(deck_id: str) -> str | None:
    from . import decks
    d = decks.get_deck(deck_id)
    if not d:
        return None
    v, _ = ensure(d)
    return v["hash"]


def hashes_for(deck_id: str, ver: str | None) -> list[str] | None:
    """Which stored hashes a version filter means. None = every version. A list that returned to an earlier
    version shares that version's results."""
    if ver in (None, "", "all"):
        return None
    from . import decks
    d = decks.get_deck(deck_id)
    if not d:
        return None
    if d.get("precon"):
        return None
    cur, _ = ensure(d)
    if ver == "current":
        return [cur["hash"]]
    vs = load(deck_id)
    hit = next((v for v in vs if str(v["n"]) == str(ver) or v["hash"] == ver), None)
    return [hit["hash"]] if hit else [cur["hash"]]


def on_change(deck_id: str, prev: dict, cur: dict) -> dict:
    """The list changed. Clear out what referred to cards that are gone, rescan, and play a quick test so the
    new list has hand and mana numbers to compare with the old one."""
    from . import agent, decks, ignored, jobs, llm
    out = {"removed": cur.get("removed", []), "added": cur.get("added", []), "lessons_dropped": 0, "test_run": None, "scan": False}
    deck = decks.get_deck(deck_id)
    if not deck:
        return out
    gone = [n.split(" // ")[0] for n in cur.get("removed", [])]
    if gone:
        try:        # lessons about cards no longer in the deck (the owner's [keep] lessons stay)
            with agent._lock:
                sec = agent.load(deck_id)
                lines = sec.get("Lessons learned", "").splitlines()
                keep = [l for l in lines if not (l.startswith("- ") and not l[2:].lstrip().lower().startswith("[keep]")
                                                 and any(g.lower() in l.lower() for g in gone))]
                out["lessons_dropped"] = len(lines) - len(keep)
                if out["lessons_dropped"]:
                    sec["Lessons learned"] = "\n".join(keep)
                    agent._write(deck_id, deck["name"], sec)
        except Exception:
            pass
    try:            # declined suggestions that no longer apply
        have = {c["name"] for c in deck["cards"]}
        for x in ignored.load(deck_id):
            if (x["kind"] == "cut" and x["card"] not in have) or (x["kind"] == "add" and x["card"] in have):
                ignored.remove(deck_id, x["kind"], x["card"])
    except Exception:
        pass
    try:
        if llm.configured():
            from . import scan
            scan.start([deck_id])
            out["scan"] = True
    except Exception:
        pass
    try:            # a quick fast-model test against the decks it has been meeting, for hand and mana numbers
        from . import compiled
        old = compiled.compile_deck(deck_id, "all", "hero", _pooled=False, ver=str(prev["n"])) if prev else None
        names = [o["name"] for o in sorted((old or {}).get("by_opponent") or [], key=lambda o: -o["games"])]
        by_name = {d["name"]: d["id"] for d in decks.list_decks() + decks.list_precons()}
        opps = [by_name[n] for n in names if n in by_name and by_name[n] != deck_id][:6]
        if len(opps) < 3:
            opps += [d["id"] for d in decks.list_decks() if d["id"] != deck_id and d["id"] not in opps][: 3 - len(opps)]
        if len(opps) < 3:
            import random
            opps += random.sample([d["id"] for d in decks.list_precons()], 3 - len(opps))
        r = jobs.start({"primary": deck_id, "opponents": opps, "games": 3000, "engine": "fast", "pod_size": 4, "use_ai": False, "version_check": True})
        out["test_run"] = r["id"]
    except Exception as ex:
        out["test_error"] = f"{type(ex).__name__}: {str(ex)[:120]}"
    return out


def history(deck_id: str) -> list[dict]:
    """Every version with its record, newest first, for the deck page."""
    from . import compiled, decks
    d = decks.get_deck(deck_id)
    if not d or d.get("precon"):
        return []
    cur, _ = ensure(d)
    out = []
    for v in load(deck_id):
        row = {k: v.get(k) for k in ("n", "hash", "created", "count", "added", "removed", "same_as", "stats")}
        row["current"] = v["hash"] == cur["hash"] and v["n"] == cur["n"]
        try:
            real = compiled.compile_deck(deck_id, "real", "all", _pooled=False, ver=str(v["n"]))
            fast = compiled.compile_deck(deck_id, "fast", "all", _pooled=False, ver=str(v["n"]))
            m = (fast or {}).get("metrics") or {}
            row["real"] = {"games": real["games"], "wins": real["wins"], "win_rate": real["win_rate"]} if real else None
            for k in ("pilot", "forge"):
                e = ((real or {}).get("per_engine") or {}).get(k)
                row[k] = {"games": e["games"], "wins": e["wins"], "win_rate": e["wins"] / e["games"] if e["games"] else None} if e else None
            row["fast"] = {"games": fast["games"], "win_rate": fast["win_rate"],
                           **{k: m.get(k) for k in ("screw_rate", "color_screw_rate", "flood_rate", "mull_rate", "mana_efficiency", "avg_commander_turn")}} if fast else None
        except Exception:
            row["real"] = row["fast"] = row["pilot"] = row["forge"] = None
        out.append(row)
    return out[::-1]
