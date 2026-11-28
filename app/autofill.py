"""Write a strategy and theme for decks that don't have one yet, and store them in the deck's
agent file. With an AI linked, the model reads the commander and the list; otherwise a
rule-based description is built from the commander's text and what the deck is made of."""
from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter

from . import agent, analysis, decks, llm

STATE = {"running": False, "done": 0, "total": 0, "filled": 0, "current": "", "cancel": False, "source": "", "finished": None, "error": None}
_lock = threading.Lock()

SYS = ("You describe how a Magic: The Gathering Commander deck is meant to be played, for a pilot who has never seen it. "
       'Reply with JSON only: {"theme": "<2 to 5 words, e.g. zombie tribal, +1/+1 counters, artifact tokens>", '
       '"strategy": "<2 or 3 plain sentences: what the deck sets up, how it wins, and which named cards from the list matter most>"}. '
       "Use only cards that are in the list. No preamble.")


def _rules(resolved: dict) -> dict:
    entries = resolved["entries"]
    cmds = [e for e in entries if e["commander"]]
    subs, roles = Counter(), Counter()
    kinds = Counter()
    for e in entries:
        c = e["card"]
        f = analysis.classify(c)
        if f["is_land"]:
            continue
        for r in f["roles"]:
            roles[r] += e["qty"]
        if "Creature" in c["types"]:
            kinds["creature"] += e["qty"]
            for s in c["subtypes"]:
                subs[s] += e["qty"]
        for t in ("Artifact", "Enchantment", "Instant", "Sorcery", "Planeswalker"):
            if t in c["types"]:
                kinds[t.lower()] += e["qty"]
    top_sub, n_sub = (subs.most_common(1) or [("", 0)])[0]
    theme_bits = []
    if n_sub >= 12:
        theme_bits.append(f"{top_sub} tribal")
    if roles["tokens"] >= 10:
        theme_bits.append("tokens")
    if kinds["artifact"] >= 22:
        theme_bits.append("artifacts")
    if kinds["enchantment"] >= 18:
        theme_bits.append("enchantments")
    if kinds["instant"] + kinds["sorcery"] >= 28:
        theme_bits.append("spellslinger")
    if roles["recursion"] >= 8:
        theme_bits.append("graveyard")
    if not theme_bits:
        theme_bits.append("creature combat" if kinds["creature"] >= 28 else "midrange value")
    cmd_txt = ""
    if cmds:
        first = cmds[0]["card"]["oracle"].split("\n//\n")[0].replace("\n", " ")
        first = re.sub(r"\([^)]*\)", "", first).strip()
        cmd_txt = first[:220].rsplit(". ", 1)[0].rstrip(".") + "." if len(first) > 220 else first
    finishers = [e["name"] for e in entries if "wincon" in analysis.classify(e["card"])["roles"] and not e["commander"]][:3]
    s = f"Built around {' and '.join(e['name'] for e in cmds) or 'its commander'}"
    s += f" ({cmd_txt})" if cmd_txt else "."
    s += f" Leans on {', '.join(theme_bits)}."
    if finishers:
        s += f" Closes games with {', '.join(finishers)}."
    return {"theme": ", ".join(theme_bits[:2]), "strategy": s.replace(".)", ")."), "source": "rules"}


def _ai(resolved: dict) -> dict | None:
    cmds = [e for e in resolved["entries"] if e["commander"]]
    lines = []
    for e in cmds:
        c = e["card"]
        oracle = c["oracle"].split("\n//\n")[0].replace("\n", " ")
        lines.append(f"COMMANDER: {c['name']} [{c['type_line']}] {oracle[:400]}")
    by_type: dict[str, list[str]] = {}
    for e in resolved["entries"]:
        c = e["card"]
        if e["commander"] or analysis.classify(c)["is_land"]:
            continue
        t = next((x for x in ("Creature", "Planeswalker", "Artifact", "Enchantment", "Instant", "Sorcery") if x in c["types"]), "Other")
        by_type.setdefault(t, []).append(c["name"])
    for t, names in by_type.items():
        lines.append(f"{t}s: " + ", ".join(names))
    raw = llm.chat([{"role": "system", "content": SYS}, {"role": "user", "content": f"Deck: {resolved['deck'].get('name')}\n" + "\n".join(lines)}],
                   max_tokens=350, timeout=120, temperature=0.3, think=False)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    data = json.loads(m.group(0))
    theme, strat = str(data.get("theme", "")).strip()[:80], str(data.get("strategy", "")).strip()[:700]
    if len(strat) < 20:
        return None
    return {"theme": theme, "strategy": strat, "source": "ai"}


def describe(resolved: dict, use_ai: bool = True) -> dict:
    if use_ai and llm.configured():
        try:
            out = _ai(resolved)
            if out:
                return out
        except Exception:
            pass
    return _rules(resolved)


def fill_deck(deck_id: str, use_ai: bool = True) -> dict | None:
    """Fill whichever of strategy/theme is empty. Returns what was written, or None if nothing was missing."""
    d = decks.get_deck(deck_id)
    if not d:
        return None
    sec = agent.load(deck_id, d)
    need_s, need_t = not sec["Strategy"].strip(), not sec["Theme"].strip()
    if not (need_s or need_t):
        return None
    res = decks.resolve(d)
    if not res["entries"]:
        return None
    out = describe(res, use_ai)
    agent.save(deck_id, d["name"], strategy=out["strategy"] if need_s else None, theme=out["theme"] if need_t else None,
               auto=f"{'the linked AI' if out['source'] == 'ai' else 'the app'} on {time.strftime('%Y-%m-%d')}")
    return out


def missing(scope: str = "all") -> list[str]:
    ids = []
    if scope in ("all", "mine"):
        ids += [x["id"] for x in decks.list_decks() if not (x.get("strategy") and x.get("theme"))]
    if scope in ("all", "precons"):
        ids += [x["id"] for x in decks.list_precons() if not (x.get("strategy") and x.get("theme"))]
    return ids


def counts() -> dict:
    mine, pre = decks.list_decks(), decks.list_precons()
    return {"mine": len(mine), "mine_missing": sum(1 for x in mine if not (x.get("strategy") and x.get("theme"))),
            "precons": len(pre), "precons_missing": sum(1 for x in pre if not (x.get("strategy") and x.get("theme"))),
            "ai": llm.configured()}


def start(scope: str = "all", use_ai: bool = True) -> dict:
    with _lock:
        if STATE["running"]:
            return dict(STATE)
        ids = missing(scope)
        STATE.update(running=True, done=0, total=len(ids), filled=0, current="", cancel=False, finished=None, error=None,
                     source="ai" if (use_ai and llm.configured()) else "rules")

    def work():
        try:
            for deck_id in ids:
                if STATE["cancel"]:
                    break
                d = decks.get_deck(deck_id)
                STATE["current"] = d["name"] if d else deck_id
                try:
                    if fill_deck(deck_id, use_ai):
                        STATE["filled"] += 1
                except Exception as ex:
                    STATE["error"] = f"{STATE['current']}: {str(ex)[:120]}"
                STATE["done"] += 1
        finally:
            STATE.update(running=False, current="", finished=time.time())

    threading.Thread(target=work, daemon=True).start()
    return dict(STATE)
