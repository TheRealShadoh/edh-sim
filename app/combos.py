"""Infinite-combo detection via the Commander Spellbook API (https://commanderspellbook.com)."""
from __future__ import annotations

from . import config

URL = "https://backend.commanderspellbook.com/find-my-combos"


def _variant(v: dict) -> dict:
    uses = [((u.get("card") or {}).get("name") or "") for u in v.get("uses", [])]
    produces = [((p.get("feature") or {}).get("name") or "") for p in v.get("produces", [])]
    return {"id": v.get("id"), "cards": [u for u in uses if u], "results": [p for p in produces if p],
            "extra_requirements": len(v.get("requires", []) or []),
            "infinite": any("infinite" in p.lower() or "win the game" in p.lower() for p in produces),
            "prerequisites": " ".join(str(v.get(k) or "") for k in ("easyPrerequisites", "notablePrerequisites")).strip()[:500],
            "mana_needed": str(v.get("manaNeeded") or "")[:80],
            "description": (v.get("description") or "")[:1800]}


def find(resolved: dict) -> dict:
    """Returns {ok, included:[...], almost:[...], error}. `almost` are combos missing exactly one card."""
    if not config.ALLOW_NETWORK:
        return {"ok": False, "error": "offline mode", "included": [], "almost": []}
    import requests

    body = {"commanders": [{"card": e["name"].split(" // ")[0], "quantity": 1} for e in resolved["entries"] if e["commander"]],
            "main": [{"card": e["name"].split(" // ")[0], "quantity": e["qty"]} for e in resolved["entries"] if not e["commander"]]}
    included, almost = [], []
    try:
        url = URL
        for _ in range(4):
            r = requests.post(url, json=body, headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"}, timeout=30)
            r.raise_for_status()
            data = r.json()
            res = data.get("results", data)
            included += [_variant(v) for v in res.get("included", [])]
            almost += [_variant(v) for v in res.get("almostIncluded", [])]
            url = data.get("next")
            if not url:
                break
    except Exception as ex:
        return {"ok": False, "error": f"Commander Spellbook lookup failed: {type(ex).__name__}", "included": [], "almost": []}
    have = {e["name"].split(" // ")[0].lower() for e in resolved["entries"]}
    for v in almost:
        v["missing"] = [c for c in v["cards"] if c.lower() not in have]
    return {"ok": True, "error": None, "included": included, "almost": almost}


def apply_limit(found: dict, max_cards: int | None) -> dict:
    """Split results by the user's rule: 'no infinite combos of N cards or fewer'.
    Returns violations, a {card: reason} map for cuts, and a {card: reason} map of cards not to add."""
    violations, pieces, blocked = [], {}, {}
    if max_cards:
        for v in found.get("included", []):
            if v["infinite"] and len(v["cards"]) <= max_cards:
                violations.append(v)
                # cutting the piece that appears in the most violating combos breaks them fastest
        counts: dict[str, int] = {}
        for v in violations:
            for c in v["cards"]:
                counts[c] = counts.get(c, 0) + 1
        for v in violations:
            pick = max(v["cards"], key=lambda c: counts[c])
            pieces[pick] = f"piece of a {len(v['cards'])}-card infinite combo ({' + '.join(v['cards'])}), which breaks your {max_cards}-card limit"
        for v in found.get("almost", []):
            if v["infinite"] and len(v["cards"]) <= max_cards:
                for c in v.get("missing", []):
                    blocked[c] = f"would complete a {len(v['cards'])}-card infinite combo with " + " + ".join(x for x in v["cards"] if x != c)
    return {"violations": violations, "cut_pieces": pieces, "blocked_adds": blocked}
