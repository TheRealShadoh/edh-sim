"""DeckCheck (deckcheck.co) as a second opinion on a deck.

Uses only DeckCheck's documented public endpoint, GET /api/external/deck, which returns a shared deck's
list and, once the owner has run a Threat Index scan there, its score, bracket, benchmark tiers and written
analysis. One request per refresh, cached on disk. DeckCheck's card suggestions (Synergistic Cards,
Recommander, PowerTune) are not in that API and are not fetched."""
from __future__ import annotations

import html
import json
import re
import time
from pathlib import Path

from . import config

API = "https://deckcheck.co/api/external/deck"
DIR = config.DATA_DIR / "deckcheck"
MAX_AGE = 12 * 3600
GROUPS = {"R": "Resources", "A": "Access", "P": "Pressure", "I": "Interaction", "S": "Resilience"}


def deck_ref(url: str) -> str | None:
    """The deck id in a DeckCheck link (/app/builder/<id>, /app/decklist/<id>, /app/deckview/<id>) or a bare id."""
    url = (url or "").strip()
    m = re.search(r"deckcheck\.co/app/(?:builder|decklist|deckview)/([\w-]+)", url)
    if m:
        return m.group(1)
    return url if re.fullmatch(r"[\w-]{6,40}", url) else None


def _text(fragment: str) -> str:
    """Analysis HTML to plain text with headings kept as lines."""
    t = re.sub(r"(?is)<(script|style).*?</\1>", "", fragment or "")
    t = re.sub(r"(?i)<h[1-6][^>]*>", "\n\n## ", t)
    t = re.sub(r"(?i)</h[1-6]>", "\n", t)
    t = re.sub(r"(?i)<li[^>]*>", "\n- ", t)
    t = re.sub(r"(?i)<(br|/p|/div|/ul|/ol)[^>]*>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", t)).strip()


def fetch(ref: str) -> dict:
    """One call to DeckCheck's public deck endpoint. Raises ValueError with a readable message on failure."""
    import requests

    did = deck_ref(ref)
    if not did:
        raise ValueError("That doesn't look like a DeckCheck deck link.")
    try:
        r = requests.get(API, params={"deck_id": did}, timeout=30, headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"})
    except Exception as e:
        raise ValueError(f"Couldn't reach DeckCheck ({type(e).__name__}).") from e
    if r.status_code == 403:
        raise ValueError("That DeckCheck deck is private. Set it to Public or Unlisted on DeckCheck.")
    if r.status_code == 404:
        raise ValueError("DeckCheck has no deck with that link.")
    if r.status_code == 429:
        raise ValueError("DeckCheck is rate-limiting requests; try again in a minute.")
    if r.status_code >= 400:
        raise ValueError(f"DeckCheck answered HTTP {r.status_code}.")
    d = r.json()
    boards = d.get("boards") or {}

    def names(board):
        out = []
        for e in ((boards.get(board) or {}).get("cards") or {}).values():
            n = ((e.get("card") or {}).get("name") or "").strip()
            if n:
                out.append({"name": n, "qty": int(e.get("quantity") or 1)})
        return out
    dti = d.get("dti") or {}
    return {"id": did, "name": d.get("name") or "DeckCheck deck", "url": d.get("publicUrl") or f"https://deckcheck.co/app/decklist/{did}",
            "format": d.get("format"), "updated": d.get("updatedAtUtc"), "fetched": time.time(),
            "commanders": [c["name"] for c in names("commanders")], "cards": names("commanders") + names("mainboard"),
            "considering": [c["name"] for c in names("considering")],
            "score": dti.get("score", d.get("threatIndex")), "max_score": dti.get("maxScore") or 96,
            "bracket": dti.get("bracket", d.get("bracket")), "benchmarks": dti.get("benchmarks") or {},
            "analysis": _text(d.get("fullAnalysis") or "")[:9000]}


def _path(deck_id: str) -> Path:
    return DIR / (re.sub(r"[^\w.-]+", "_", deck_id) + ".json")


def cached(deck_id: str) -> dict | None:
    try:
        return json.loads(_path(deck_id).read_text("utf-8"))
    except Exception:
        return None


def refresh(deck_id: str, ref: str, force: bool = False) -> dict | None:
    """Fetch and cache DeckCheck's view of a deck. Without force, reuses a copy younger than 12 hours."""
    old = cached(deck_id)
    if old and not force and old.get("id") == deck_ref(ref) and time.time() - old.get("fetched", 0) < MAX_AGE:
        return old
    data = fetch(ref)
    DIR.mkdir(parents=True, exist_ok=True)
    _path(deck_id).write_text(json.dumps(data), "utf-8")
    return data


def forget(deck_id: str):
    try:
        _path(deck_id).unlink()
    except Exception:
        pass


def view(deck: dict) -> dict | None:
    """What the pages show: DeckCheck's numbers plus how its list differs from ours."""
    d = cached(deck["id"])
    if not d:
        return None
    ours = {c["name"].split(" // ")[0].lower(): c["name"] for c in deck.get("cards", [])}
    theirs = {c["name"].split(" // ")[0].lower(): c["name"] for c in d.get("cards", [])}
    tiers = [{"code": k, "group": GROUPS.get(k[:1], k[:1]), "tier": v} for k, v in (d.get("benchmarks") or {}).items()]
    return {**{k: d.get(k) for k in ("id", "name", "url", "updated", "fetched", "score", "max_score", "bracket", "analysis", "considering")},
            "tiers": tiers, "scanned": d.get("score") is not None or bool(d.get("analysis")),
            "count": sum(c["qty"] for c in d.get("cards", [])),
            "only_there": sorted(theirs[k] for k in theirs if k not in ours), "only_here": sorted(ours[k] for k in ours if k not in theirs)}


def insights(deck: dict) -> list[dict]:
    """Weaknesses DeckCheck's scan points at: benchmark groups it grades C or F."""
    v = view(deck)
    if not v or not v["tiers"]:
        return []
    out = []
    for g in GROUPS.values():
        low = [t for t in v["tiers"] if t["group"] == g and t["tier"] in ("C", "D", "F")]
        if low:
            out.append({"title": f"DeckCheck grades {g} low", "source": "DeckCheck",
                        "detail": f"DeckCheck's Threat Index scan gave {', '.join(t['code'] + ' ' + t['tier'] for t in low)} "
                                  f"(overall {v['score']} of {v['max_score']}, bracket {v['bracket']}). Its written analysis is under Recommendations."})
    return out


def for_ai(deck: dict) -> dict | None:
    v = view(deck)
    if not v or not v["scanned"]:
        return None
    return {"note": "A second opinion from DeckCheck (deckcheck.co), an outside deck analyser. Weigh it against the simulation record; say where you agree or disagree.",
            "threat_index": v["score"], "out_of": v["max_score"], "bracket": v["bracket"],
            "benchmark_tiers": {t["code"] + " (" + t["group"] + ")": t["tier"] for t in v["tiers"]},
            "written_analysis": (v["analysis"] or "")[:3500], "considering_list": v["considering"][:30]}
