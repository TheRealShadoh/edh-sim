"""Turn a deck owner's free-text strategy into a structured game plan.

The plan names cards in the deck by role:
  win       cards the deck wants to resolve to end the game ("if it hits Primal Surge, cast it and win")
  key       engines the plan revolves around (often the commander)
  enablers  pieces that feed the engine (eggs, changelings, sacrifice outlets...)
With an AI linked, the model reads the strategy and the decklist and picks the cards; names are
checked against the deck. Without one (or if the call fails) a rule-based reading is used: cards
named in the text, plus cards whose creature types or text match words in the strategy.
"""
from __future__ import annotations

import json
import re

from . import analysis, cards, llm

STOPWORDS = {"the", "and", "a", "an", "of", "to", "it", "if", "or", "them", "that", "this", "with", "into", "for", "new",
             "wants", "want", "make", "play", "get", "try", "way", "win", "deck", "cast", "creature", "creatures", "card",
             "cards", "hopefully", "scary", "hits", "hit", "then", "when", "my", "is", "on", "in", "as", "by", "from", "out",
             "game", "turn", "big", "more", "all", "any", "its", "be", "at", "up", "so", "they", "their", "killed", "flip"}
CONCEPTS = {
    "sacrifice": r"sacrifice (a|an|another|any number of|x|two|three) ", "sac": r"sacrifice (a|an|another|any number of|x) ",
    "sacrificing": r"sacrifice (a|an|another|any number of|x) ",
    "changeling": r"changeling", "token": r"creates? [^.]{0,60}token", "counter": r"\+1/\+1 counter|proliferate",
    "reanimate": r"from (your|a) graveyard (on)?to the battlefield", "graveyard": r"graveyard",
    "ramp": r"search your library for [^.]{0,40}land|add \{", "landfall": r"landfall|whenever a land enters",
    "lifegain": r"you gain [^.]{0,10}life|lifelink", "mill": r"\bmills?\b", "discard": r"discard", "blink": r"exile [^.]{0,50}return",
    "flicker": r"exile [^.]{0,50}return", "wheel": r"discards? (their|your) hand", "storm": r"\bstorm\b", "copy": r"\bcopy\b",
    "equipment": r"\bequip\b", "aura": r"enchant creature", "treasure": r"treasure", "dies": r"\bdies\b", "death": r"\bdies\b",
    "cheat": r"put [^.]{0,60}onto the battlefield", "topdeck": r"top (card )?of your library", "top": r"top (card )?of your library",
}


def _sing(w: str) -> str:
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("ves") and len(w) > 4:
        return w[:-3] + "f"
    if w.endswith("s") and len(w) > 3 and not w.endswith("ss"):
        return w[:-1]
    return w


def _rules(resolved: dict, strategy: str) -> dict:
    text = " " + re.sub(r"[^a-z0-9+/' -]", " ", strategy.lower()) + " "
    words = {_sing(w) for w in re.split(r"[\s/-]+", text) if w and w not in STOPWORDS}
    win, key, enablers = [], [], []
    sentences = [s for s in re.split(r"[.;!\n]+", strategy.lower()) if s.strip()]
    for e in resolved["entries"]:
        c = e["card"]
        if analysis.classify(c)["is_land"]:
            continue
        front = c["front"].lower()
        short = front.split(",")[0].strip()
        named = (" " + front in text) or (len(short) >= 5 and re.search(r"\b" + re.escape(short) + r"\b", text))
        if named:
            wants_win = any((short in s or front in s) and re.search(r"\bwin|\bfinish|\bclose|\bend the game|\bkill", s) for s in sentences)
            (win if wants_win and not e["commander"] else key).append(c["name"])
            continue
        subs = {s.lower() for s in c["subtypes"]}
        o = c["oracle"].lower()
        hit = bool(subs & words)
        if not hit:
            for w in words:
                pat = CONCEPTS.get(w)
                if pat and re.search(pat, o):
                    hit = True
                    break
        if hit:
            enablers.append(c["name"])
    for e in resolved["entries"]:
        if e["commander"] and e["name"] not in key:
            key.append(e["name"])
    return {"win": win, "key": key, "enablers": enablers}


def _ai(resolved: dict, strategy: str) -> dict | None:
    lines = []
    for e in resolved["entries"]:
        c = e["card"]
        if analysis.classify(c)["is_land"]:
            continue
        lines.append(f"{c['name']} | {c['type_line']} | {c['oracle'][:140].replace(chr(10), ' ')}")
    sys = ("You map a Commander deck owner's strategy onto the cards actually in their deck. Reply with JSON only, no prose: "
           '{"summary": "<one sentence restating the game plan>", "win": [...], "key": [...], "enablers": [...]}. '
           "win = cards the owner wants to resolve to win the game (at most 4). key = the engines the plan revolves around, "
           "usually including the commander (at most 8). enablers = pieces that feed the plan (at most 30). "
           "Use exact card names from the list. Do not include cards unrelated to the stated strategy.")
    user = f"Strategy: {strategy}\n\nNonland cards in the deck (name | type | text):\n" + "\n".join(lines)
    raw = llm.chat([{"role": "system", "content": sys}, {"role": "user", "content": user}], max_tokens=1500, timeout=150)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    data = json.loads(m.group(0))
    by_norm = {}
    for e in resolved["entries"]:
        by_norm[cards.norm(e["name"])] = e["name"]
        by_norm[cards.norm(e["card"]["front"])] = e["name"]
    out = {"summary": str(data.get("summary", ""))[:300]}
    for k in ("win", "key", "enablers"):
        out[k] = []
        for n in data.get(k) or []:
            real = by_norm.get(cards.norm(str(n)))
            if real and real not in out[k]:
                out[k].append(real)
    return out


def build(resolved: dict, strategy: str, use_ai: bool = True) -> dict | None:
    strategy = (strategy or "").strip()
    if not strategy:
        return None
    plan = _rules(resolved, strategy)
    plan.update(source="rules", summary="", note="")
    if use_ai and llm.configured():
        try:
            ai = _ai(resolved, strategy)
            if ai and (ai["win"] or ai["key"] or ai["enablers"]):
                # keep anything the owner named outright, let the model decide the rest
                for k in ("win", "key"):
                    for n in plan[k]:
                        if n not in ai["win"] and n not in ai["key"]:
                            ai[k].append(n)
                plan = dict(ai, source="ai", note="")
        except Exception as ex:
            plan["note"] = f"AI plan reading failed ({str(ex)[:120]}); used the rule-based reading."
    seen = set()
    for k in ("win", "key", "enablers"):      # one role per card, strongest first
        plan[k] = [n for n in plan[k] if not (n in seen or seen.add(n))]
    plan["strategy"] = strategy
    return plan


def levels(plan: dict | None) -> dict[str, int]:
    if not plan:
        return {}
    lv = {n: 1 for n in plan["enablers"]}
    lv.update({n: 2 for n in plan["key"]})
    lv.update({n: 3 for n in plan["win"]})
    return lv
