"""A rules-of-thumb estimate of a deck's Commander bracket (the official 1 to 5 scale).

It counts what the bracket guidelines name: Game Changers (Scryfall keeps the official list), mass land
destruction, extra-turn cards, and two-card infinite combos when a combo check has been run. It cannot judge
intent, so it never says 1 or 5: those depend on how the deck is meant to be played."""
from __future__ import annotations

import json
import re
import time

from . import config

FILE = config.DATA_DIR / "game_changers.json"
MAX_AGE = 14 * 86400
# Mass land denial as the bracket guidelines mean it: destroying, exiling, bouncing or sacrificing lands in bulk
# (including "all permanents" effects such as Bearer of the Heavens), and locks that stop lands untapping or
# turn nonbasic lands off (Winter Orb, Vorinclex, Voice of Hunger, Blood Moon).
RE_MLD = re.compile(
    r"destroy all (?:[\w,' -]*\b)?lands\b|destroy all permanents|destroy each land|"
    r"exile all (?:[\w,' -]*\b)?lands\b|exile all permanents|"
    r"return all (?:permanents|lands)\b|"
    r"each player sacrifices [^.]*\b(?:lands|permanents)\b|sacrifices? all (?:lands|permanents)\b|"
    r"lands? (?:don't|doesn't|do not|does not) untap|can't untap more than|"
    r"nonbasic lands are\b", re.I)
RE_EXTRA_TURN = re.compile(r"take an? (?:extra|additional) turn|takes an extra turn", re.I)
LABELS = {2: "Core", 3: "Upgraded", 4: "Optimized"}


def game_changers(allow_network: bool = True) -> list[str]:
    try:
        d = json.loads(FILE.read_text("utf-8"))
        if time.time() - d.get("t", 0) < MAX_AGE or not allow_network:
            return d["names"]
    except Exception:
        d = None
    if not allow_network or not config.ALLOW_NETWORK:
        return (d or {}).get("names", [])
    try:
        import requests
        names, url = [], "https://api.scryfall.com/cards/search?q=is%3Agamechanger&unique=cards"
        while url and len(names) < 400:
            r = requests.get(url, timeout=20, headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"})
            r.raise_for_status()
            j = r.json()
            names += [c["name"] for c in j.get("data", [])]
            url = j.get("next_page") if j.get("has_more") else None
            time.sleep(0.1)
        if names:
            FILE.write_text(json.dumps({"t": time.time(), "names": sorted(set(names))}), "utf-8")
            return sorted(set(names))
    except Exception:
        pass
    return (d or {}).get("names", [])


def estimate(resolved: dict, combos: dict | None = None, allow_network: bool = True) -> dict:
    gc_all = {n.lower() for n in game_changers(allow_network)}
    gcs, mld, turns = [], [], []
    for e in resolved["entries"]:
        c = e["card"]
        name, front = c["name"], (c.get("front") or c["name"])
        if name.lower() in gc_all or front.lower() in gc_all or e["name"].split(" // ")[0].lower() in gc_all:
            gcs.append(front)
        text = c.get("oracle") or ""
        if not c.get("is_land") and RE_MLD.search(text):
            mld.append(front)
        if RE_EXTRA_TURN.search(text):
            turns.append(front)
    two = [v["cards"] for v in ((combos or {}).get("included") or []) if len(v.get("cards", [])) == 2] if combos and combos.get("checked") else None
    reasons, bracket = [], 2
    if gcs:
        reasons.append(f"{len(gcs)} Game Changer{'s' if len(gcs) != 1 else ''}: {', '.join(gcs[:8])}{'…' if len(gcs) > 8 else ''}")
        bracket = 3 if len(gcs) <= 3 else 4
    if two:
        reasons.append(f"{len(two)} two-card infinite combo{'s' if len(two) != 1 else ''}, e.g. {' + '.join(two[0])}")
        bracket = max(bracket, 3)
        if len(two) >= 3:
            bracket = 4
    if mld:
        reasons.append("mass land destruction: " + ", ".join(mld[:4]))
        bracket = 4
    if len(turns) >= 2:
        reasons.append(f"{len(turns)} extra-turn cards: {', '.join(turns[:4])}")
        bracket = max(bracket, 3 if len(turns) < 4 else 4)
    if not gc_all:
        reasons.append("the Game Changers list couldn't be loaded, so those weren't counted")
    if not reasons:
        reasons.append("no Game Changers, mass land destruction or extra-turn package found")
    if two is None:
        reasons.append("two-card combos are only counted after a run has checked combos")
    return {"bracket": bracket, "label": LABELS[bracket], "reasons": reasons, "game_changers": gcs,
            "note": "An estimate from what's in the list. Brackets 1 and 5 depend on intent and are never guessed."}
