"""Deck scan: a written read of a deck, produced by the linked AI from the list itself and the deck's record.

It gives what an outside analyser's scan gives: archetype, overview, a primer (core strategy, mulligan
priorities, key tips), weaknesses by severity, key cards, how fast the deck is, plus a short pilot strategy.
Every card it names is checked against the list; anything not in the deck is dropped. The primer is handed
to the AI pilot, and the strategy fills in for decks whose owner hasn't written one."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time

from . import analysis, config, decks, llm

DIR = config.DATA_DIR / "scans"
STATE: dict = {"running": False, "deck": None, "queue": [], "done": [], "error": None}
_lock = threading.Lock()

SYSTEM = (
    "You are an expert Magic: The Gathering Commander deck analyst writing a scan of one deck for its owner and for the AI that pilots it. "
    "Work only from the data given: the full list with each card's mana value, type and rules text, the deck's statistics, and, when present, "
    "its record from simulated games. Rules: name only cards that are in the list, spelled exactly as given; take every mana value and count from the data, "
    "never from memory; describe what a card does only from its rules text; if the owner gave a strategy, the scan must serve it, not replace it. "
    "detected_packages lists cards found by matching rules text, so trust it over your own impression of the list. When its lock_pieces has five or more "
    "cards this is a stax (prison) deck, whatever else it also does: say so in the archetype, and build core_strategy, key_tips, mulligan and "
    "pilot_strategy around landing lock pieces early, staying ahead under them with the parity_breakers (say which breaker works with which lock, "
    "from their rules text), and protecting the lock; ramp is only the means to get there. Also say which of the deck's own cards its locks shut off. "
    "Be concrete and specific to this list. Reply with JSON only, in this shape:\n"
    '{"archetype": "<3-6 words>", "overview": "<one paragraph: what the deck does, how it wins, typical turns>", '
    '"core_strategy": ["<4-6 ordered steps of the game plan>"], '
    '"mulligan": {"keep": "<what a keepable hand has>", "avoid": "<what to send back>"}, '
    '"key_tips": ["<3-6 play tips that follow from card text interactions in this list>"], '
    '"weaknesses": {"critical": ["..."], "moderate": ["..."], "minor": ["..."]}, '
    '"key_cards": [{"card": "<exact name>", "why": "<one sentence>"}], '
    '"speed": {"engine_turn": <turn the engine is usually online>, "threat_turn": <turn of the first must-answer threat>, "win_turn": <typical winning turn>}, '
    '"pilot_strategy": "<2-4 sentences telling a pilot how to play this deck, in order of priority>"}'
)


def _path(deck_id: str):
    return DIR / (re.sub(r"[^\w.-]+", "_", deck_id) + ".json")


def list_hash(deck: dict) -> str:
    return hashlib.sha1("|".join(sorted(f"{c['qty']} {c['name']}" for c in deck.get("cards", []))).encode()).hexdigest()[:12]


def load(deck_id: str) -> dict | None:
    try:
        return json.loads(_path(deck_id).read_text("utf-8"))
    except Exception:
        return None


def view(deck: dict) -> dict | None:
    s = load(deck["id"])
    if s:
        s["stale"] = s.get("list_hash") != list_hash(deck)
    return s


def card_facts(res: dict, text_len: int = 150) -> list[dict]:
    out = []
    for e in res["entries"]:
        c = e["card"]
        out.append({"card": c.get("front") or c["name"], "mv": c.get("cmc"), "type": (c.get("type_line") or "").split(" — ")[0],
                    "commander": bool(e.get("commander")) or None,
                    "text": re.sub(r"\s+", " ", (c.get("oracle") or ""))[:text_len]})
    return out


RE_LOCK = [re.compile(p, re.I) for p in (
    r"skip their untap step",
    r"can't untap more than",
    r"(?:^|\n|\. )(?:nonbasic lands|lands|creatures|artifacts|permanents)[^.\n]*(?:don't|doesn't|can't) untap",
    r"can't cast more than one",
    r"can't cast (?:noncreature |creature |more |spells)",
    r"can cast spells only",
    r"spells?[^.\n]* costs? (?:\{\d+\}|three mana|\d+) (?:more )?to cast",
    r"(?:^|\n|\. )(?:artifacts|creatures|nonbasic lands|lands|permanents)[^.\n]*enter(?: the battlefield)? tapped",
    r"activated abilities of[^.\n]*can't be activated",
    r"can't cast spells or activate",
    r"would search a library[^.\n]*instead",
    r"can't search",
    r"can't draw more than",
    r"tap an untapped creature you control: tap target",
)]
RE_BREAK = re.compile(r"untap all (?:permanents|lands|nonland permanents|creatures)[^.\n]* you control|tap or untap target|untap target (?:legendary )?(?:permanent|land|artifact)", re.I)


def packages(res: dict) -> dict:
    """Card groups found by rules text rather than by the model's impression: lock (stax) pieces, and the
    cards that let this deck keep operating under its own locks."""
    locks, breakers = [], []
    for e in res["entries"]:
        c = e["card"]
        name, text = c.get("front") or c["name"], (c.get("oracle") or "")
        is_land = "Land" in (c.get("type_line") or "").split(" — ")[0]
        if not is_land and any(rx.search(text) for rx in RE_LOCK):
            locks.append(name)
        elif RE_BREAK.search(text):
            breakers.append(name)
    return {"lock_pieces": locks, "parity_breakers": breakers, "is_stax": len(locks) >= 5}


def commander_dependence(sim: dict | None, commanders: list[str]) -> dict | None:
    """How the deck does in games where its commander was cast against games where it wasn't."""
    if not sim or not commanders:
        return None
    name = commanders[0].split(" // ")[0]
    c = (sim.get("cards") or {}).get(name)
    if not c or not c.get("cast") or sim["games"] - c["cast"] < 5 or c.get("cast_wr") is None:
        return None
    other = sim["games"] - c["cast"]
    wins_other = sim["wins"] - round(c["cast_wr"] * c["cast"])
    return {"commander": name, "games_cast": c["cast"], "win_rate_when_cast": round(c["cast_wr"], 3),
            "games_not_cast": other, "win_rate_when_not_cast": round(max(0, wins_other) / other, 3), "avg_round_cast": c.get("avg_round")}


def run(deck_id: str) -> dict:
    """Scan one deck now. Raises ValueError with a readable message."""
    if not llm.configured():
        raise ValueError("Link an AI model in Settings first.")
    deck = decks.get_deck(deck_id)
    if not deck:
        raise ValueError("No such deck.")
    res = decks.resolve(deck)
    st = analysis.deck_stats(res, deck.get("theme", ""))
    record = None
    try:
        from . import compiled
        pv = compiled.pooled(deck_id, res, st, None)
        if pv:
            sim = pv["sim"]
            record = {"games": sim["games"], "win_rate": sim["win_rate"], "avg_win_round": sim.get("avg_win_turn"), "avg_game_rounds": sim.get("avg_turns"),
                      "covers": pv["basis"].get("label") or "every engine, including a rough statistical model",
                      "commander_dependence": commander_dependence(sim, st["commanders"]), "loses_most_to": dict(list((sim.get("lost_to") or {}).items())[:4])}
    except Exception:
        record = None
    try:
        from . import brackets
        br = brackets.estimate(res, None, allow_network=False)
    except Exception:
        br = None
    payload = {"deck": deck["name"], "commanders": st["commanders"], "colour_identity": st["identity"],
               "owner_strategy": (deck.get("strategy") or "").strip() or "none given", "owner_theme": (deck.get("theme") or "").strip() or "none given",
               "counts": {"cards": st["total"], "lands": st["lands"], "spell_land_cards": st.get("flex_lands", 0), "avg_mana_value": st["avg_cmc"],
                          "creatures": sum(1 for e in res["entries"] if "Creature" in (e["card"].get("type_line") or "")), **{k: v for k, v in st["role_counts"].items()}},
               "bracket_estimate": br and {"bracket": br["bracket"], "reasons": br["reasons"]},
               "detected_packages": packages(res),
               "simulation_record": record, "list": card_facts(res)}
    raw = llm.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": json.dumps(payload, default=str)}],
                   max_tokens=2600, timeout=600, temperature=0.2)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise ValueError("The model's scan didn't come back as JSON.")
    try:
        out = json.loads(m.group(0))
    except Exception as e:
        raise ValueError("The model's scan was not valid JSON.") from e
    have = {(e["card"].get("front") or e["card"]["name"]).lower(): (e["card"].get("front") or e["card"]["name"]) for e in res["entries"]}
    keys = []
    for k in out.get("key_cards") or []:
        n = have.get(str((k or {}).get("card", "")).strip().lower())
        if n:
            keys.append({"card": n, "why": str(k.get("why", ""))[:240]})
    w = out.get("weaknesses") or {}
    strs = lambda xs, n: [str(x)[:320] for x in (xs or []) if str(x).strip()][:n]
    sp = out.get("speed") or {}
    num = lambda v: int(v) if str(v).lstrip("-").isdigit() and 0 < int(v) < 40 else None
    scan = {"t": time.time(), "model": config.load_settings().get("ai_model"), "list_hash": list_hash(deck), "deck_id": deck_id,
            "archetype": str(out.get("archetype", ""))[:80], "overview": str(out.get("overview", ""))[:1600],
            "core_strategy": strs(out.get("core_strategy"), 7),
            "mulligan": {"keep": str((out.get("mulligan") or {}).get("keep", ""))[:320], "avoid": str((out.get("mulligan") or {}).get("avoid", ""))[:320]},
            "key_tips": strs(out.get("key_tips"), 7),
            "weaknesses": {"critical": strs(w.get("critical"), 4), "moderate": strs(w.get("moderate"), 4), "minor": strs(w.get("minor"), 4)},
            "key_cards": keys[:14], "speed": {k: num(sp.get(k)) for k in ("engine_turn", "threat_turn", "win_turn")},
            "pilot_strategy": str(out.get("pilot_strategy", ""))[:700], "bracket": br, "record": record, "packages": payload["detected_packages"]}
    try:
        scan["checked"] = _verify(scan, res)
    except Exception:
        scan["checked"] = None
    DIR.mkdir(parents=True, exist_ok=True)
    _path(deck_id).write_text(json.dumps(scan, indent=1), "utf-8")
    # a deck whose owner wrote no strategy plays from the scan's
    try:
        from . import agent
        sec = agent.load(deck_id, deck)
        if scan["pilot_strategy"] and (not sec["Strategy"].strip() or sec.get("auto")):
            # no strategy, or only a machine-written one: the scan's is better informed. A hand-written one is never replaced.
            agent.save(deck_id, deck["name"], strategy=scan["pilot_strategy"], auto=f"the deck scan on {time.strftime('%Y-%m-%d')}")
    except Exception:
        pass
    return scan


VERIFY_SYS = (
    "You fact-check statements about a Magic: The Gathering Commander deck against the rules text of its cards. Flag a statement only when it says "
    "a named card does something its rules text does not say, mixes up two cards, or gives a wrong mana value. For each flagged statement name the "
    "card and copy, word for word from that card's rules text, the phrase showing what the card really does (for a wrong mana value, quote the "
    "mana value line). A flag without an exact quote is ignored. When in doubt, do not flag. "
    'Reply with JSON only: {"wrong": [{"n": <number>, "card": "<card name>", "evidence": "<exact quote>", "why": "<at most 12 words>"}]}'
)


def _verify(scan: dict, res: dict) -> dict:
    """Second pass over a scan: statements that misdescribe a card are removed, but only when the model can quote
    the card's real text as proof. Returns what was removed."""
    norm = lambda t: re.sub(r"[^a-z0-9 ]+", " ", (t or "").lower()).strip()
    facts = {f["card"]: f for f in card_facts(res, 420)}
    short = {n: n.split(",")[0].strip() for n in facts}
    items: list[tuple[str, int, str]] = []          # (section, index, text)
    for sec in ("core_strategy", "key_tips"):
        items += [(sec, i, t) for i, t in enumerate(scan.get(sec) or [])]
    for sev in ("critical", "moderate", "minor"):
        items += [("weaknesses." + sev, i, t) for i, t in enumerate((scan.get("weaknesses") or {}).get(sev) or [])]
    items += [("key_cards", i, f"{k['card']}: {k['why']}") for i, k in enumerate(scan.get("key_cards") or [])]
    if not items:
        return {"removed": []}
    blob = " ".join(t for _, _, t in items).lower()
    used = [n for n in facts if n.lower() in blob or (len(short[n]) >= 5 and short[n].lower() in blob)][:40]
    texts = "\n".join(f"- {n} (mana value {int(facts[n]['mv'] or 0)}, {facts[n]['type']}): {facts[n]['text']}" for n in used)
    raw = llm.chat([{"role": "system", "content": VERIFY_SYS},
                    {"role": "user", "content": f"Card rules text:\n{texts}\n\nStatements:\n" + "\n".join(f"{i + 1}. {t}" for i, (_, _, t) in enumerate(items))}],
                   max_tokens=900, timeout=420, temperature=0.0)
    m = re.search(r"\{.*\}", raw, re.S)
    flags = (json.loads(m.group(0)).get("wrong") or []) if m else []
    removed, kill = [], set()
    for f in flags:
        n = f.get("n")
        if not str(n).isdigit() or not (1 <= int(n) <= len(items)):
            continue
        card = next((c for c in used if c.lower() == str(f.get("card", "")).strip().lower() or short[c].lower() == str(f.get("card", "")).strip().lower()), None)
        ev = norm(str(f.get("evidence", "")))
        proof_text = norm(facts[card]["text"] + f" mana value {int(facts[card]['mv'] or 0)}") if card else ""
        if card and len(ev) >= 10 and ev in proof_text:
            sec, idx, text = items[int(n) - 1]
            kill.add((sec, idx))
            removed.append({"statement": text[:200], "why": str(f.get("why", ""))[:100], "card": card})
    for sec in ("core_strategy", "key_tips"):
        scan[sec] = [t for i, t in enumerate(scan.get(sec) or []) if (sec, i) not in kill]
    for sev in ("critical", "moderate", "minor"):
        scan["weaknesses"][sev] = [t for i, t in enumerate(scan["weaknesses"].get(sev) or []) if ("weaknesses." + sev, i) not in kill]
    scan["key_cards"] = [k for i, k in enumerate(scan.get("key_cards") or []) if ("key_cards", i) not in kill]
    return {"removed": removed, "statements": len(items)}


def primer_text(deck_id: str) -> str:
    """The part of a scan a pilot should read before playing."""
    s = load(deck_id)
    if not s:
        return ""
    parts = []
    if s.get("core_strategy"):
        parts.append("Game plan: " + " ".join(f"({i + 1}) {x}" for i, x in enumerate(s["core_strategy"])))
    m = s.get("mulligan") or {}
    if m.get("keep"):
        parts.append(f"Mulligans: keep {m['keep']} Send back {m.get('avoid', '')}")
    if s.get("key_tips"):
        parts.append("Tips: " + " ".join("- " + x for x in s["key_tips"]))
    return "\n".join(parts)[:2200]


def _work():
    while True:
        with _lock:
            if not STATE["queue"]:
                STATE.update(running=False, deck=None)
                return
            did = STATE["queue"].pop(0)
            STATE["deck"] = did
        try:
            run(did)
            STATE["done"].append({"deck": did, "ok": True})
        except Exception as ex:
            STATE["done"].append({"deck": did, "ok": False, "error": str(ex)[:200]})
            STATE["error"] = str(ex)[:200]


def start(deck_ids: list[str]) -> dict:
    with _lock:
        for d in deck_ids:
            if d not in STATE["queue"] and d != STATE["deck"]:
                STATE["queue"].append(d)
        if not STATE["running"]:
            STATE.update(running=True, done=[], error=None)
            threading.Thread(target=_work, daemon=True).start()
    return status()


def status() -> dict:
    return {"running": STATE["running"], "deck": STATE["deck"], "queued": list(STATE["queue"]), "done": STATE["done"][-20:], "error": STATE["error"]}
