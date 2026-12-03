"""AI pilot: an LLM makes the deck's decisions while Forge enforces the rules.

The Java side (pilot/forge-pilot.jar) asks this module what to do at each decision point:
keep or mulligan, and which legal spell or ability to play in the pilot's main phases.
Every decision is logged. After each game a reviewer pass reads the log, lists mistakes and
writes lessons into plain-text notes the pilot reads before its next game:
    data/pilot/soul.md            what it has learned about playing Commander in general
    data/pilot/decks/<deck>.md    what it has learned about one deck
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from . import agent, cards, config, llm, policy

PILOT_DIR = config.DATA_DIR / "pilot"
DECK_NOTES = PILOT_DIR / "decks"
NOTES_CAP = 2800            # characters kept in soul.md before the AI condenses it
SESSIONS: dict[str, dict] = {}
_lock = threading.Lock()

SOUL_SEED = """# Pilot notes (general)

Lessons the AI pilot has written for itself after reviewing its games. Edit freely: the pilot
reads this file before every game.

- Follow the deck owner's stated strategy before generic "good stuff" plays.
- Ramp and card draw early; hold nothing that advances the plan when the mana is there.
"""


def jar_path() -> Path | None:
    for p in (config.ROOT / "pilot" / "forge-pilot.jar",):
        if p.exists():
            return p
    return None


def available() -> bool:
    return bool(config.forge_available() and jar_path() and llm.configured())


# ---------------------------------------------------------------- notes
def _slug(deck_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", deck_id)[:80]


def soul_path() -> Path:
    PILOT_DIR.mkdir(parents=True, exist_ok=True)
    p = PILOT_DIR / "soul.md"
    if not p.exists():
        p.write_text(SOUL_SEED, "utf-8")
    return p


def deck_notes_path(deck_id: str) -> Path:
    DECK_NOTES.mkdir(parents=True, exist_ok=True)
    return DECK_NOTES / f"{_slug(deck_id)}.md"


def read_notes(deck_id: str | None = None) -> dict:
    out = {"soul": soul_path().read_text("utf-8")}
    if deck_id:
        out["deck"] = agent.load(deck_id)["Lessons learned"]     # per-deck lessons live in the deck's agent file
    return out


def write_notes(kind: str, text: str, deck_id: str | None = None):
    p = soul_path() if kind == "soul" else deck_notes_path(deck_id or "")
    p.write_text(text, "utf-8")


def _append_lessons(path: Path, header: str, lessons: list[str]):
    lessons = [l.strip().lstrip("-• ").strip() for l in lessons if l and l.strip()]
    if not lessons:
        return
    text = path.read_text("utf-8") if path.exists() else header
    have = text.lower()
    new = [l for l in lessons if l.lower()[:60] not in have]
    if not new:
        return
    text = text.rstrip() + "\n" + "\n".join(f"- {l}" for l in new) + "\n"
    if len(text) > NOTES_CAP or sum(1 for l in text.splitlines() if l.startswith("- ")) > 16:
        text = _condense(text, header)
    path.write_text(text, "utf-8")


def _condense(text: str, header: str) -> str:
    """Notes grew past the cap: have the model merge duplicates; fall back to dropping the oldest lines."""
    try:
        out = llm.chat([{"role": "system", "content": "You maintain a pilot's lessons file for Magic: The Gathering Commander. "
                         "Rewrite the notes below as at most 12 bullet points of at most 22 words each: merge duplicates, keep the most specific and "
                         "most often repeated lessons, most important first, drop anything contradicted by later lines. Output only the bullets."},
                        {"role": "user", "content": text}], max_tokens=900, timeout=150)
        bullets = [l for l in out.splitlines() if l.strip().startswith(("-", "*", "•"))]
        if len(bullets) >= 3:
            return header.rstrip() + "\n\n" + "\n".join("- " + b.strip().lstrip("-*• ").strip() for b in bullets[:12]) + "\n"
    except Exception:
        pass
    lines = text.splitlines()
    head = [l for l in lines if not l.startswith("- ")]
    bullets = [l for l in lines if l.startswith("- ")]
    return "\n".join(head).rstrip() + "\n" + "\n".join(bullets[-12:]) + "\n"


# ---------------------------------------------------------------- sessions and decisions
def face_rule(deck: dict) -> dict | None:
    """A deck can say which side of a two-sided commander to cast (Esika, God of the Tree // The Prismatic Bridge)."""
    want = (deck.get("commander_face") or "").strip().lower()
    if want not in ("front", "back"):
        return None
    fronts = [c.split(" // ")[0].strip() for c in deck.get("commanders") or []]
    return {"want": want, "fronts": fronts} if fronts else None


def _face_of(o: dict, rule: dict) -> str | None:
    """'front' or 'back' when this option casts a ruled commander, else None."""
    if o.get("kind") != "cast" or o.get("card") not in rule["fronts"]:
        return None
    text = (o.get("text") or "").strip()          # front: "Esika, God of the Tree - Creature 1 / 4"; back: "The Prismatic Bridge"
    return "front" if not text or text.startswith(o["card"]) else "back"


def apply_face(rule: dict | None, opts: list[dict], ai_pick: int) -> tuple[list[dict], int, int]:
    """Drop the commander side the owner doesn't want. Returns (allowed options, the engine's pick or -1 if it
    was dropped, index of the wanted side if it is castable now else -1)."""
    if not rule:
        return opts, ai_pick, -1
    allowed, wanted = [], -1
    for o in opts:
        f = _face_of(o, rule)
        if f and f != rule["want"]:
            continue
        if f:
            wanted = o["i"]
        allowed.append(o)
    return allowed, (ai_pick if any(o["i"] == ai_pick for o in allowed) else -1), wanted


def _primer(deck_id: str) -> str:
    try:
        from . import scan
        return scan.primer_text(deck_id)
    except Exception:
        return ""


def _lines(deck_id: str) -> list[list[str]]:
    """The deck's confirmed combos (from its scan), as lists of card names."""
    try:
        from . import scan
        sc = scan.load(deck_id) or {}
        return [l["cards"] for l in (sc.get("confirmed_win_lines") or []) if l.get("source") == "Commander Spellbook" and 2 <= len(l["cards"]) <= 3][:6]
    except Exception:
        return []


def _packs(deck_id: str) -> dict:
    try:
        from . import scan
        pk = (scan.load(deck_id) or {}).get("packages") or {}
        return {"locks": pk.get("lock_pieces") or [], "breakers": pk.get("parity_breakers") or []} if pk.get("is_stax") else {}
    except Exception:
        return {}


def _lock_check(s: dict, d: dict, opts: list[dict]) -> str:
    """For a stax deck: when a lock that stops permanents untapping is on offer, say which of its own breakers are out."""
    pk = s.get("pk") or {}
    if not pk:
        return ""
    hard = []
    for o in opts:
        if o["kind"] == "cast" and o["card"] in pk["locks"]:
            found, _ = cards.lookup([o["card"]], allow_network=False)
            if re.search(r"untap", (found.get(o["card"]) or {}).get("oracle") or "", re.I):
                hard.append(o["card"])
    if not hard:
        return ""
    board = [re.sub(r" [0-9-]+/[0-9-]+.*$| \(tapped\)$", "", b) for b in (d.get("me") or {}).get("board") or []]
    out_ = [b for b in pk["breakers"] if b in board or b in ((d.get("me") or {}).get("command") or [])]
    return ("\nLock check: " + ", ".join(sorted(set(hard))) + " would stop your own permanents untapping too. Your cards that keep you running under it, on the battlefield now: "
            + (", ".join(out_) if out_ else "NONE, so casting it now locks you out as well; wait unless it stops an opponent winning") + ".")


def _sinks(deck: dict) -> list[str]:
    """Cards in the list with X in their mana cost: where a mana loop's output can go."""
    try:
        names = [c["name"].split(" // ")[0] for c in deck.get("cards") or []]
        found, _ = cards.lookup(names, allow_network=False)
        return [n for n in names if n in found and "X" in (found[n].get("cost") or [])][:8]
    except Exception:
        return []


def brief(deck: dict, strategy: str | None = None) -> str:
    """A few lines on what a deck is trying to do, for the pilots facing it: its saved strategy (or its
    scan's, if it has none) and the cards its plan leans on."""
    combo = ""
    arche, keys, strat = "", [], (strategy if strategy is not None else deck.get("strategy") or "").strip()
    try:
        from . import scan
        sc = scan.load(deck["id"]) or {}
        arche = (sc.get("archetype") or "").strip()
        keys = [k["card"] for k in (sc.get("key_cards") or [])[:6]]
        strat = strat or (sc.get("pilot_strategy") or "").strip()
        wl = sc.get("win_lines") or (sc.get("confirmed_win_lines") or [])[:2]
        combo = "; ".join(" + ".join(l["cards"]) for l in wl[:2])
    except Exception:
        pass
    strat = re.sub(r"\s+", " ", strat)
    strat = strat if len(strat) <= 460 else strat[:460].rsplit(" ", 1)[0] + "…"
    cmd = " + ".join(deck.get("commanders") or [])
    head = deck["name"] + (f" (commander {cmd}{'; ' + arche if arche else ''})" if cmd or arche else "")
    return f"{head}: {strat or 'plan not known'}" + (f" Leans on: {', '.join(keys)}." if keys else "") + (f" Can win at once with: {combo}." if combo else "")


def open_session(session_id: str, deck: dict, strategy: str, plan: dict | None, rules_only: bool = False,
                 table: dict[int, str] | None = None, table_only: bool = False) -> dict:
    """`table`: seat number -> what the deck in that seat is trying to do, for the other seats at this table.
    `table_only`: no model at all (Forge-engine games): a decision is answered from the deck's learned table when the
    situation is known, and left to the engine's AI when it is not."""
    notes = read_notes(deck["id"])
    s = {"id": session_id, "deck_id": deck["id"], "deck_name": deck["name"], "strategy": strategy, "plan": plan,
         "lines": _lines(deck["id"]), "sinks": _sinks(deck), "pk": _packs(deck["id"]),
         "face": face_rule(deck), "rules_only": rules_only, "table_only": table_only, "primer": "" if table_only else _primer(deck["id"]), "table": table or {},
         "soul": notes["soul"][-2500:], "deck_notes": notes.get("deck", "")[-(agent.lessons_keep() * 320):], "games": {}, "game": 0,
         "calls": 0, "fallbacks": 0, "overrides": 0, "secs": 0.0, "from_table": 0,
         "pol_ver": None if rules_only else policy.version(deck["id"], strategy)}
    with _lock:
        SESSIONS[session_id] = s
    return s


def close_session(session_id: str):
    s = SESSIONS.pop(session_id, None)
    if s:
        policy.flush(s["deck_id"])


def _card_text(name: str) -> str:
    found, _ = cards.lookup([name], allow_network=False)
    c = found.get(name)
    if not c:
        return name
    cost = "".join("{" + x + "}" for x in c["cost"])
    text = c["oracle"].split("\n//\n")[0].replace("\n", " ")
    return f"{name} {cost} [{c['type_line']}{' ' + c['pt'] if c.get('pt') else ''}] {text[:230]}"


def _system(s: dict) -> str:
    plan = s.get("plan") or {}
    plan_txt = ""
    if plan:
        plan_txt = (f"\nPlan cards in this deck. Win cards: {', '.join(plan.get('win') or []) or 'none named'}. "
                    f"Key pieces: {', '.join(plan.get('key') or []) or 'none'}. "
                    f"Enablers: {', '.join((plan.get('enablers') or [])[:25]) or 'none'}.")
    return ("You are piloting a Commander (EDH) deck in a real four-player game. A rules engine enforces the rules and only "
            "offers you legal plays; it also handles land drops, targets, payments, combat and responses. Your job is to pick "
            "the play that best follows the deck owner's strategy.\n"
            "You make every decision the engine's AI would otherwise make alone: mulligans, which spell or ability to play in any phase "
            "(your main phases, in response to an opponent's spell, in the end step before your turn), the target of a play or trigger "
            "that takes one target, which card a tutor fetches, your attacks and your blocks. Each time you are shown what the engine's AI would do; keep it when "
            "it is right and change it when your plan says otherwise. Outside your own main phases, act only when it matters now "
            "(stopping a real threat, protecting your win, a play your plan wants at that moment); otherwise pass.\n"
            "You are also told what each opponent's deck is trying to do, including any combo it can win with at once. Use it to judge "
            "threats, not to sit on answers. For each answer you could use (removal, a counterspell, a lock), weigh two things: how close "
            "that opponent really is to winning (how many of the cards their plan or combo needs are already on the battlefield, how much "
            "mana and how many cards in hand they have to finish it) against how much damage the threat in front of you does right now. "
            "Use the answer on a real threat that is hurting you or about to; do not hold it back for a combo that is still several pieces "
            "or turns away. Save it only when an opponent is one piece or one turn from winning and nothing on the table is as dangerous. "
            "When you do answer a plan, hit the card it needs rather than whatever is biggest, and don't stall your own plan over an "
            "opponent who is far behind.\n"
            f"Deck: {s['deck_name']}.\nOwner's strategy: {s['strategy'] or 'none given: play to win sensibly.'}{plan_txt}\n"
            + (f"\nPrimer from a scan of this list (follow it where it doesn't conflict with the owner's strategy):\n{s['primer']}\n" if s.get("primer") else "") +
            "\nIf a lesson below contradicts the owner's strategy, the primer or a card's rules text, ignore that lesson.\n"
            f"\nYour own lessons from earlier games (general):\n{s['soul'] or '(none yet)'}\n"
            f"\nYour lessons for this deck:\n{s['deck_notes'] or '(none yet)'}\n"
            "\nSome options list their legal targets, numbered. For those, also give the target number: put an Aura or a removal spell "
            "on the permanent your plan needs it on (a combo Aura goes on your own combo piece, never on an opponent's creature). "
            "If you leave the target out, the engine's AI picks it.\n"
            "An option called a mana loop means the engine has found a mana source on your board together with a way to untap it "
            "again and again. Choosing it makes the engine carry the loop out and leaves you with a very large amount of mana for the "
            "rest of this phase only. Take it when you have, or can then find, a way to spend that mana to win now: a spell with X "
            "in its cost cast for a huge X, or an ability you can repeat. After the loop you are asked again; cast the finisher next.\n"
            "Any other combo that repeats (sacrifice a creature, bring it back, do it again; or cast, untap, recast) you can ask the "
            'engine to repeat: reply {"loop": [option numbers in the order to do them], "sacrifice": {"<option number>": <what to sacrifice>}, '
            '"targets": {"<option number>": <target number>}} (the last two only where an option lists them). The engine plays that sequence over and over '
            "for you, with every trigger resolving normally, and stops when a step is no longer legal or a full round gains nothing. "
            "Use it only for a real loop you can name from the rules text of the cards involved; start it once every piece is on the "
            "battlefield.\n"
            '\nReply with JSON only: {"choice": <option number, or "pass">, "target": <target number, only for options that list targets>, '
            '"sacrifice": <number, only for options that list what to sacrifice>, '
            '"why": "<reason in at most 8 words>"}. '
            "Pass only when holding everything is better than every option. You are asked again after each play, "
            "so choose the single best next play.")


def _plans_text(d: dict, s: dict | None) -> str:
    table = (s or {}).get("table") or {}
    if not table:
        return ""
    lines = []
    for o in d["opponents"]:
        m = re.match(r"Ai.([0-9]+).-", o["name"])
        if m and int(m.group(1)) in table:
            lines.append("  - " + table[int(m.group(1))])
    return ("\nWhat each opponent is trying to do:\n" + "\n".join(lines)) if lines else ""


def _state_text(d: dict, s: dict | None = None) -> str:
    me = d["me"]
    hand = "\n".join("  - " + _card_text(n) for n in me["hand"]) or "  (empty)"
    opp = "\n".join(f"  - {re.sub(r'^Ai.[0-9]+.-', '', o['name'])}: life {o['life']}, {o['hand']} cards in hand, {o['lands']} lands, board: "
                    f"{', '.join(o['board'][:14]) or 'empty'}" for o in d["opponents"])
    whose = d.get("active")
    turn_txt = "" if not whose else (" It is your turn." if whose == "you" else f" It is {whose}'s turn, not yours.")
    stack_txt = ("\nOn the stack, top first: " + "; ".join(d["stack"]) + ".") if d.get("stack") else ""
    if (d.get("me") or {}).get("pool"):
        stack_txt += f"\nMana floating in your pool right now: {d['me']['pool']} (it is lost when this phase ends, so spend it now)."
        if int(d["me"]["pool"] or 0) >= 20:
            stack_txt += (" That is effectively unlimited: cast the finisher if you hold it (X as large as possible); otherwise cast EVERY tutor, draw spell and "
                          "card-advantage permanent you hold, and use every ability that finds or draws cards, right now, to dig for Walking Ballista or Finale of Devastation. "
                          "Passing with this mana unspent throws the turn away. Do not cast lock pieces before the dig is done.")
    return (f"Round {d.get('round') or d['turn']}, {d['phase']}.{turn_txt}{stack_txt} Your life: {me['life']}. Lands: {me['lands']} ({me['lands_untapped']} untapped). "
            f"Cards in library: {me['library']}, graveyard: {me['graveyard']}.\n"
            f"Commander still in the command zone: {', '.join(me['command']) or 'none (already out or unavailable)'}.\n"
            f"Your board (non-land): {', '.join(me['board'][:24]) or 'empty'}.\nYour hand:\n{hand}\nOpponents:\n{opp}" + _plans_text(d, s))


def _ask(s: dict, user: str, max_tokens: int = 160, learn: tuple | None = None) -> dict | None:
    """Answer one decision. `learn` = (signature, encode, decode): with it, a situation the model has already answered the
    same way several times is answered from the deck's learned table, and every model answer is recorded there."""
    s["_src"] = "pilot"
    tabled = None
    if learn and s.get("pol_ver"):
        sig, enc, dec = learn
        try:
            sem, audit = policy.lookup(s["deck_id"], s["pol_ver"], sig)
            ans = dec(sem) if sem is not None else None
        except Exception:
            sem, ans, audit = None, None, False
        if ans is not None:
            if not audit or s.get("table_only"):
                s["from_table"] += 1
                s["_src"] = "table"
                return ans
            tabled = (sem, ans)                  # an audit: ask the model too and see whether the table still agrees
    if s.get("table_only"):
        s["unknown"] = s.get("unknown", 0) + 1
        return None                              # not a situation this deck has learned: the engine's AI decides
    out = _ask_model(s, user, max_tokens)
    if learn and s.get("pol_ver") and out is not None:
        try:
            policy.learn(s["deck_id"], s["pol_ver"], learn[0], learn[1](out), audit_of=tabled[0] if tabled else None)
        except Exception:
            pass
    if out is None and tabled:
        s["from_table"] += 1
        s["_src"] = "table"
        return tabled[1]
    return out


def _ask_model(s: dict, user: str, max_tokens: int = 160) -> dict | None:
    t = time.time()
    try:
        raw = llm.chat([{"role": "system", "content": _system(s)}, {"role": "user", "content": user}],
                       max_tokens=max_tokens, timeout=200, temperature=0.2, think=False)
    except Exception:
        s["fallbacks"] += 1
        return None
    finally:
        s["calls"] += 1
        s["secs"] += time.time() - t
    i = raw.find("{")
    if i < 0:
        s["fallbacks"] += 1
        return None
    try:
        return json.JSONDecoder().raw_decode(raw[i:])[0]
    except Exception:
        mm = re.search(r'"choice"\s*:\s*"?(\w+)', raw)
        if mm:
            mt = re.search(r'"target"\s*:\s*"?(\d+)', raw)
            return {"choice": mm.group(1), "why": "", "target": mt.group(1) if mt else ""}
        s["fallbacks"] += 1
        return None


WHY_TABLE = "(answered from what this deck has learned)"
_srt = lambda xs: sorted(xs, key=lambda x: json.dumps(x, sort_keys=True, default=str))      # sorts lists that mix text and None


def _combo_status(s: dict, d: dict, fetchable: list[str] | None = None) -> str:
    """Where this deck's confirmed combos stand right now, worked out from the board and hand, not left to the model."""
    lines = s.get("lines") or []
    if not lines:
        return ""
    me = d.get("me") or {}
    board = [re.sub(r" [0-9-]+/[0-9-]+.*$| \(tapped\)$", "", b) for b in me.get("board") or []]
    hand = list(me.get("hand") or []) + list(me.get("command") or [])
    out = []
    for cards_ in lines[:5]:
        on = [c for c in cards_ if c in board]
        inh = [c for c in cards_ if c in hand and c not in on]
        miss = [c for c in cards_ if c not in on and c not in inh]
        if not on and not inh:
            continue
        t = " + ".join(cards_) + ": " + ("ALL PIECES ON THE BATTLEFIELD" if not miss and not inh else
                                         ", ".join(([f"on the battlefield: {', '.join(on)}"] if on else []) + ([f"in hand: {', '.join(inh)}"] if inh else [])
                                                   + ([f"missing: {', '.join(miss)}"] if miss else [])))
        if fetchable and miss and all(m in fetchable for m in miss) and len(miss) == 1:
            t += f"  -> taking {miss[0]} here completes it"
        out.append(t)
    sinks = s.get("sinks") or []
    txt = ""
    if out:
        txt += "\nYour combos right now:\n  " + "\n  ".join(out)
        txt += ("\n  A combo piece that attaches to or targets another card (an Aura, an untap effect) only works on its listed partner: "
                "put it on that card and no other, and hold it in hand until the partner is on the battlefield unless you need it for something else.")
    if sinks and (out or me.get("pool")):
        have = [c for c in sinks if c in hand or c in board]
        txt += "\nCards that turn unlimited mana into a win (X in their cost): " + ", ".join(sinks) + (f". You have: {', '.join(have)}." if have else ". You have none of them yet: a tutor should find one before you loop.")
        if fetchable:
            can = [c for c in sinks if c in fetchable]
            if can:
                txt += f" This search can take: {', '.join(can)}."
    return txt


def _search(s: dict, d: dict, log: list) -> str:
    """A tutor or similar: the engine's AI has picked a card to take; the pilot may take a different one."""
    if s.get("rules_only"):
        return "ai"
    ch = d["choices"]
    names = [c["name"] for c in ch]
    ai = d.get("ai", -1)
    show = "\n".join(f"  [{i}] {c['name']} {c.get('cost') or ''} ({c.get('type') or ''})" for i, c in enumerate(ch))
    src, dst = str(d.get("from", "")).lower(), str(d.get("to", "")).lower()
    taking = "library" in src or "graveyard" in src or not src          # a tutor or a recursion effect: you gain the card
    if taking:
        lines_ = s.get("lines") or []
        pieces = [n for n in names if any(n in l for l in lines_)]
        user = (_state_text(d, s) + _combo_status(s, d, names) + f"\n\n{_card_text(d['card'])} lets you take one card (it goes to: {dst or 'your hand'}). Choices:\n{show}"
                + (f"\nThe engine's AI would take [{ai}] {names[ai]}." if 0 <= ai < len(names) else "")
                + (f"\nCombo pieces this search can take: {', '.join(pieces)}." if pieces else "")
                + "\nA search is scarce. Take a missing combo piece or a finisher when one is on offer; take plain mana (a mana rock, a land Aura, a mana creature) "
                  "only if you have fewer than three mana sources. If you have a mana loop available or a lot of mana floating, take the card that wins with it. "
                  "A card with X in its cost put straight onto the battlefield has X = 0."
                + '\nReply with JSON only: {"take": <choice number>, "why": "<reason in at most 8 words>"}')
        verb = "finds"
    else:
        what = ("put back on top of your library: you will NOT have it in hand" if "library" in dst else
                "exile from your hand: you lose it" if "exile" in dst else
                "put into your graveyard: you lose it" if "graveyard" in dst else f"move from {src} to {dst}")
        user = (_state_text(d, s) + f"\n\n{_card_text(d['card'])} makes you choose one card to {what}. Choices:\n{show}"
                + (f"\nThe engine's AI would choose [{ai}] {names[ai]}." if 0 <= ai < len(names) else "")
                + "\nChoose the card you need LEAST: never a combo piece, a finisher or your only mana source."
                + '\nReply with JSON only: {"take": <number of the card to give up>, "why": "<reason in at most 8 words>"}')
        verb = "gives up"
    enc = lambda a: names[int(str(a.get("take", "")).strip())] if str(a.get("take", "")).strip().isdigit() and int(str(a.get("take", "")).strip()) < len(names) else None
    dec = lambda sem: {"take": names.index(sem), "why": WHY_TABLE} if sem in names else None
    pool = (d.get("me") or {}).get("pool") or 0
    ans = _ask(s, user, learn=(policy.signature("search", d, [d["card"], d.get("from"), d.get("to"), sorted(names), names[ai] if 0 <= ai < len(names) else None, "big" if pool >= 20 else "small"]), enc, dec))
    t = str((ans or {}).get("take", "")).strip()
    ok = t.isdigit() and int(t) < len(names)
    engine = names[ai] if 0 <= ai < len(names) else "(nothing)"
    # the combo arithmetic is not left to the model: a search takes the one missing piece, or the finisher once a loop is on the battlefield,
    # and a forced discard never throws a combo piece or finisher away while something else can go
    me_ = d.get("me") or {}
    board_ = {re.sub(r" [0-9-]+/[0-9-]+.*$| \(tapped\)$", "", x) for x in me_.get("board") or []}
    held_ = board_ | set(me_.get("hand") or []) | set(me_.get("command") or [])
    lines_all, sinks_ = s.get("lines") or [], s.get("sinks") or []
    rule = None
    if taking:
        if any(all(c in board_ for c in l) for l in lines_all) and not any(c in held_ for c in sinks_) and "battlefield" not in dst:
            rule = next((c for c in sinks_ if c in names), None)
        if rule is None and not any(all(c in board_ for c in l) for l in lines_all):
            best = None
            for l in lines_all:
                miss = [c for c in l if c not in held_]
                if len(miss) == 1 and miss[0] in names:
                    score = sum(1 for c in l if c in board_)
                    if best is None or score > best[0]:
                        best = (score, miss[0])
            rule = best[1] if best else None
        if rule is not None and not (ok and names[int(t)] == rule):
            t, ok = str(names.index(rule)), True
            ans = {"why": "rule: the piece that completes or wins the combo"}
    else:
        prot = {c for l in lines_all for c in l} | set(sinks_)
        if ok and names[int(t)] in prot:
            free = [i for i, n in enumerate(names) if n not in prot]
            if free:
                t = str(ai if ai in free else free[0])
                ans = {"why": "rule: never give up a combo piece"}
    if ok and int(t) != ai:
        s["overrides"] += 1
    log.append({"type": "play", "turn": d.get("round") or d["turn"], "phase": d["phase"], "life": d["me"]["life"], "hand": d["me"]["hand"],
                "board": d["me"]["board"][:20], "lands": d["me"]["lands"], "options": names[:14],
                "pick": f"{d['card']} {verb} {names[int(t)] if ok else engine}", "engine": f"{d['card']} {verb} {engine}",
                "why": str((ans or {}).get("why", ""))[:240], "by": "pilot" if ok else "engine"})
    return t if ok else "ai"


def _pairs_codec(left: list[str], right: list[str], field: str):
    """Encode/decode an attack or block plan as pairs of labels, so it survives a different listing order."""
    def enc(ans):
        plan = ans.get(field)
        if not isinstance(plan, dict):
            return "ai"
        out = []
        for k, v in plan.items():
            if str(k).strip().isdigit() and str(v).strip().lstrip("-").isdigit() and 0 <= int(k) < len(left) and 0 <= int(v) < len(right):
                out.append([left[int(k)], right[int(v)]])
        return sorted(out)

    def dec(sem):
        if sem == "ai":
            return {field: "ai", "why": WHY_TABLE}
        used, plan = set(), {}
        for a, b in sem:
            i = next((i for i, x in enumerate(left) if x == a and i not in used), None)
            j = next((j for j, x in enumerate(right) if x == b), None)
            if i is None or j is None:
                return None
            used.add(i)
            plan[str(i)] = j
        return {field: plan, "why": WHY_TABLE}
    return enc, dec


def _choice_codec(allowed: tuple[str, ...]):
    enc = lambda ans: next((a for a in allowed if str(ans.get("choice", "")).lower().startswith(a[:4])), None)
    dec = lambda sem: {"choice": sem, "why": WHY_TABLE} if sem in allowed else None
    return enc, dec


def _play_codec(opts: list[dict]):
    key = lambda o: [o["card"], o["kind"], (o.get("text") or "")[:160]]

    def enc(ans):
        if isinstance(ans.get("loop"), list) and ans["loop"]:
            return None                                   # loops are always put to the model
        c = str(ans.get("choice", "")).strip().lower()
        if c.startswith("pass"):
            return {"pass": 1}
        o = next((o for o in opts if c.lstrip("-").isdigit() and o["i"] == int(c)), None)
        if o is None or o["kind"] == "loop":
            return None
        t, k = str(ans.get("target", "")).strip(), str(ans.get("sacrifice", "")).strip()
        return {"o": key(o), "tg": o["targets"][int(t)] if o.get("targets") and t.isdigit() and int(t) < len(o["targets"]) else None,
                "sc": o["sacrifice"][int(k)] if o.get("sacrifice") and k.isdigit() and int(k) < len(o["sacrifice"]) else None}

    def dec(sem):
        if sem.get("pass"):
            return {"choice": "pass", "why": WHY_TABLE}
        o = next((o for o in opts if key(o) == sem["o"]), None)
        if o is None:
            return None
        out = {"choice": o["i"], "why": WHY_TABLE}
        if sem.get("tg") is not None:
            if sem["tg"] not in (o.get("targets") or []):
                return None
            out["target"] = o["targets"].index(sem["tg"])
        if sem.get("sc") is not None:
            if sem["sc"] not in (o.get("sacrifice") or []):
                return None
            out["sacrifice"] = o["sacrifice"].index(sem["sc"])
        return out
    return enc, dec


def _side(s: dict, d: dict, kind: str, log: list) -> str:
    """Attacks, blocks and trigger targets: the engine's AI has chosen; the pilot keeps or changes it."""
    if s.get("rules_only"):
        return "ai"
    base = {"type": "play", "turn": d.get("round") or d["turn"], "phase": d["phase"], "life": d["me"]["life"], "hand": d["me"]["hand"],
            "board": d["me"]["board"][:20], "lands": d["me"]["lands"]}
    if kind == "target":
        tg = d["targets"]
        ai = d.get("ai_target", -1)
        user = (_state_text(d, s) + f"\n\nA triggered ability of {_card_text(d['card'])} needs a target ({d.get('text', '')[:160]}).\nLegal targets: "
                + "; ".join(f"[{k}] {t}" for k, t in enumerate(tg)) + (f"\nThe engine's AI would pick [{ai}]." if ai >= 0 else "")
                + ("\nEach choice says what will happen: UNTAP one of your tapped permanents (best: a mana source you can use again right now, in this phase), "
                   "or TAP an opponent's permanent (a blocker before your other attackers connect, or a land or mana rock they need on their turn). "
                   "Mana made in combat is lost when combat ends unless you can spend it at once, so if you have nothing to cast right now, tap an opponent's permanent instead."
                   if d.get("tap_untap") else "")
                + '\nReply with JSON only: {"target": <target number>, "why": "<reason in at most 8 words>"}')
        enc = lambda a: tg[int(str(a.get("target", "")).strip())] if str(a.get("target", "")).strip().isdigit() and int(str(a.get("target", "")).strip()) < len(tg) else None
        dec = lambda sem: {"target": tg.index(sem), "why": WHY_TABLE} if sem in tg else None
        ans = _ask(s, user, learn=(policy.signature("target", d, [d["card"], d.get("text", "")[:120], sorted(tg), tg[ai] if 0 <= ai < len(tg) else None]), enc, dec))
        t = str((ans or {}).get("target", "")).strip()
        ok = t.isdigit() and int(t) < len(tg)
        engine = tg[ai] if 0 <= ai < len(tg) else "(none)"
        pick = tg[int(t)] if ok else engine
        if ok and int(t) != ai:
            s["overrides"] += 1
        log.append({**base, "options": tg[:12], "pick": f"{d['card']} trigger -> {pick}", "engine": f"{d['card']} trigger -> {engine}",
                    "why": str((ans or {}).get("why", ""))[:240], "by": "pilot" if ok else "engine"})
        return t if ok else "ai"
    if kind == "attack":
        defs, atk = d["defenders"], d["attackers"]
        show = lambda a: f"  [{a['i']}] {a['card']}: " + (f"the engine's AI attacks [{a['ai']}] {defs[a['ai']]}" if 0 <= a["ai"] < len(defs) else "the engine's AI keeps it home")
        user = (_state_text(d, s) + "\n\nDeclare attackers. Who can be attacked: " + "; ".join(f"[{k}] {t}" for k, t in enumerate(defs))
                + "\nYour creatures that can attack:\n" + "\n".join(show(a) for a in atk)
                + "\nKeep back creatures you need for mana or blocking unless the attack is worth it. Creatures you leave out do not attack."
                + '\nReply with JSON only: {"attacks": {"<creature number>": <number of who it attacks>}, "why": "<reason in at most 8 words>"} '
                  'or {"attacks": "ai"} to keep the engine\'s attack, or {"attacks": {}} for no attack.')
        # when the attackers are big enough to kill every opponent at once (Finale of Devastation), spread them: one pile on one player wins nothing
        life_of = {re.sub(r"^Ai.[0-9]+.-", "", o["name"]): int(o.get("life") or 0) for o in d.get("opponents") or []}
        pl = sorted([(life_of[t[7:]], k) for k, t in enumerate(defs) if str(t).startswith("player ") and t[7:] in life_of and life_of[t[7:]] > 0], reverse=True)
        pw = sorted([(int(m.group(1)), a["i"]) for a in atk for m in [re.search(r" (-?\d+)/-?\d+", a["card"])] if m], reverse=True)
        if pl and len(pw) >= len(pl) and all(pw[k][0] >= pl[k][0] for k in range(len(pl))) and pw[len(pl) - 1][0] >= 20:
            spread = [(pw[k][1], pl[k % len(pl)][1]) for k in range(len(pw))]
            s["overrides"] += 1
            log.append({**base, "options": [a["card"] for a in atk][:12], "pick": "Attack: lethal on every opponent, attackers spread across all of them",
                        "engine": "", "why": "rule: kill the whole table at once", "by": "rule"})
            return " ".join(f"{a}:{dd}" for a, dd in spread)
        enc, dec = _pairs_codec([a["card"] for a in atk], defs, "attacks")
        ans = _ask(s, user, max_tokens=260, learn=(policy.signature("attack", d, [_srt([a["card"], defs[a["ai"]] if 0 <= a["ai"] < len(defs) else None] for a in atk), defs]), enc, dec))
        engine = ", ".join(f"{a['card']} -> {defs[a['ai']]}" for a in atk if 0 <= a["ai"] < len(defs)) or "(no attack)"
        plan = (ans or {}).get("attacks")
        if not isinstance(plan, dict):
            log.append({**base, "options": [a["card"] for a in atk][:12], "pick": "Attack: " + engine, "engine": "Attack: " + engine, "why": "", "by": "engine"})
            return "ai"
        pairs = [(int(k), int(v)) for k, v in plan.items() if str(k).strip().isdigit() and str(v).strip().lstrip("-").isdigit()
                 and 0 <= int(k) < len(atk) and 0 <= int(v) < len(defs)]
        mine = ", ".join(f"{atk[a]['card']} -> {defs[dd]}" for a, dd in pairs) or "(no attack)"
        if mine != engine:
            s["overrides"] += 1
        log.append({**base, "options": [a["card"] for a in atk][:12], "pick": "Attack: " + mine, "engine": "Attack: " + engine,
                    "why": str(ans.get("why", ""))[:240], "by": "pilot"})
        return " ".join(f"{a}:{dd}" for a, dd in pairs) or "none"
    atk, bl = d["attackers"], d["blockers"]
    show = lambda b: f"  [{b['j']}] {b['card']}: " + (f"the engine's AI blocks [{b['ai']}] with it" if 0 <= b["ai"] < len(atk) else "the engine's AI does not block with it")
    inc = sum(int(m.group(1)) for a in atk for m in [re.search(r" (-?\d+)/-?\d+", a["card"])] if m)
    life = (d.get("me") or {}).get("life") or 0
    lethal = (f"\nUnblocked, this attack deals about {inc} damage and you are at {life} life: " +
              ("it is NOT lethal, so do not block with a creature that would die unless it is worth nothing to your plan." if inc < life else "it IS lethal unless you block enough of it."))
    user = (_state_text(d, s) + "\n\nDeclare blockers. Attacking you:\n" + "\n".join(f"  [{a['i']}] {a['card']}" for a in atk)
            + "\nYour creatures that can block:\n" + "\n".join(show(b) for b in bl)
            + lethal + "\nDo not throw away creatures your plan needs (mana creatures, combo pieces) unless the damage would kill you or lose the game."
            + '\nReply with JSON only: {"blocks": {"<your creature number>": <attacker number it blocks>}, "why": "<reason in at most 8 words>"} '
              'or {"blocks": "ai"} to keep the engine\'s blocks, or {"blocks": {}} for no blocks.')
    enc, dec = _pairs_codec([b["card"] for b in bl], [a["card"] for a in atk], "blocks")
    ans = _ask(s, user, max_tokens=260, learn=(policy.signature("block", d, [sorted(a["card"] for a in atk),
                                               _srt([b["card"], atk[b["ai"]]["card"] if 0 <= b["ai"] < len(atk) else None] for b in bl)]), enc, dec))
    engine = ", ".join(f"{b['card']} blocks {atk[b['ai']]['card']}" for b in bl if 0 <= b["ai"] < len(atk)) or "(no blocks)"
    plan = (ans or {}).get("blocks")
    if not isinstance(plan, dict):
        log.append({**base, "options": [b["card"] for b in bl][:12], "pick": "Block: " + engine, "engine": "Block: " + engine, "why": "", "by": "engine"})
        return "ai"
    pairs = [(int(k), int(v)) for k, v in plan.items() if str(k).strip().isdigit() and str(v).strip().lstrip("-").isdigit()
             and 0 <= int(k) < len(bl) and 0 <= int(v) < len(atk)]
    if inc < life:                       # not lethal: a blocker that dies without killing what it blocks is thrown away
        pt = lambda t: tuple(int(x) for x in (re.search(r" (-?\d+)/(-?\d+)", t).groups() if re.search(r" (-?\d+)/(-?\d+)", t) else (0, 99)))
        kept = [(j, a) for j, a in pairs if not (pt(atk[a]["card"])[0] >= pt(bl[j]["card"])[1] and pt(bl[j]["card"])[0] < pt(atk[a]["card"])[1])]
        if len(kept) != len(pairs):
            s["chumps_refused"] = s.get("chumps_refused", 0) + len(pairs) - len(kept)
            pairs = kept
    mine = ", ".join(f"{bl[j]['card']} blocks {atk[a]['card']}" for j, a in pairs) or "(no blocks)"
    if mine != engine:
        s["overrides"] += 1
    log.append({**base, "options": [b["card"] for b in bl][:12], "pick": "Block: " + mine, "engine": "Block: " + engine,
                "why": str(ans.get("why", ""))[:240], "by": "pilot"})
    return " ".join(f"{j}:{a}" for j, a in pairs) or "none"


def decide(d: dict) -> str:
    """Called by the Forge pilot hook; see _decide. A decision answered from the learned table is logged as such."""
    s = SESSIONS.get(d.get("session", ""))
    if not s:
        return "ai"
    s["_src"] = ""
    log = s["games"].get(int(d.get("game", s.get("game", 0)) or 0))
    n = len(log) if log is not None else 0
    out = _decide(d)
    log = s["games"].get(int(d.get("game", s.get("game", 0)) or 0))
    if s.get("_src") == "table" and log is not None and len(log) > n:
        log[-1]["by"] = "table"
    return out


def _decide(d: dict) -> str:
    """Called by the Forge pilot hook. Returns plain text: an option number, 'pass', 'keep', 'mull' or 'ai'."""
    s = SESSIONS.get(d.get("session", ""))
    if not s:
        return "ai"
    kind = d.get("type")
    if kind == "start":
        s["game"] = int(d.get("game", 0))
        s["games"][s["game"]] = []
        return "ok"
    log = s["games"].setdefault(int(d.get("game", s["game"])), [])
    if kind == "land" and s.get("rules_only"):
        return "land"
    if kind == "land":
        # The engine wants to spend a spell/land card as its land drop: the pilot decides whether the spell is worth more.
        me = d["me"]
        user = (_state_text(d, s) + f"\n\nThe engine wants to play {d['card']} as your land for this turn. Its other side is the spell "
                f"{d.get('spell_side')} {d.get('spell_cost') or ''}: {str(d.get('spell_text') or '').replace(chr(10), ' ')[:260]}\n"
                f"Other land cards in your hand: {d.get('other_lands_in_hand', 0)}. If you hold it, "
                + ("another land from your hand is played instead." if d.get("other_lands_in_hand") else "you make no land drop from this card this turn.")
                + '\nReply with JSON only: {"choice": "land" or "hold", "why": "<reason in at most 8 words>"}')
        ans = _ask(s, user, learn=(policy.signature("land", d, [d["card"], d.get("spell_side"), d.get("other_lands_in_hand", 0)]), *_choice_codec(("land", "hold"))))
        choice = str((ans or {}).get("choice", "")).lower()
        out = "hold" if choice.startswith("hold") else "land"
        as_land, as_spell = f"{d['card']} (as a land)", f"{d.get('spell_side')} (keep for the spell)"
        if ans is not None and out == "hold":
            s["overrides"] += 1
        log.append({"type": "play", "turn": d.get("round") or d["turn"], "phase": d["phase"], "life": me["life"], "hand": me["hand"],
                    "board": me["board"][:20], "lands": me["lands"], "options": [as_land, as_spell],
                    "pick": as_spell if out == "hold" else as_land, "engine": as_land, "why": str((ans or {}).get("why", ""))[:240],
                    "by": "pilot" if ans is not None else "engine"})
        return out
    if s.get("rules_only"):
        # no model involved: the engine's AI plays, except it may only cast the commander side the owner chose
        if kind != "play":
            return "ai"
        raw_pick = d.get("ai_pick", -1)
        _, pick, wanted = apply_face(s.get("face"), d["options"], raw_pick)
        if raw_pick >= 0 and pick < 0:
            return str(wanted) if wanted >= 0 else "pass"
        return "ai"
    if kind == "mulligan":
        me = d["me"]
        size = len(me["hand"])
        user = (f"Opening hand decision ({size} cards; a mulligan draws a new 7 and puts {d.get('cards_to_return', 0) + 1} on the bottom).\n"
                "Hand:\n" + "\n".join("  - " + _card_text(n) for n in me["hand"]) +
                '\nReply with JSON only: {"choice": "keep" or "mulligan", "why": "<reason in at most 8 words>"}')
        ai = "keep" if d.get("ai_keep") else "mull"
        found, _ = cards.lookup(list(me["hand"]), allow_network=False)
        known = [found[n] for n in me["hand"] if found.get(n)]
        nl = sum(1 for c in known if "Land" in c["type_line"].split("//")[0])
        if len(known) == size and size >= 6 and int(d.get("cards_to_return", 0) or 0) < 2 and (nl < 2 or nl >= size - 1):
            # a hand that cannot function is not a judgement call: one land (or none), or nothing but lands
            log.append({"type": "mulligan", "turn": 0, "hand": me["hand"], "pick": "mull", "why": f"{nl} land{'s' if nl != 1 else ''} in {size} cards: unkeepable",
                        "engine": ai, "by": "rule"})
            return "mull"
        user += f"\nThis hand has {nl} land{'s' if nl != 1 else ''}. Keep only with at least 2 lands and something to do with them."
        if int(d.get("cards_to_return", 0) or 0) >= 3:
            log.append({"type": "mulligan", "turn": 0, "hand": me["hand"], "pick": "keep", "why": "no further mulligans", "engine": ai, "by": "rule"})
            return "keep"
        ans = _ask(s, user, learn=(policy.signature("mulligan", {"me": {"hand": me["hand"]}}, [d.get("cards_to_return", 0)]), *_choice_codec(("keep", "mulligan"))))
        choice = str((ans or {}).get("choice", "")).lower()
        out = "keep" if choice.startswith("keep") else "mull" if choice.startswith("mull") else ai
        log.append({"type": "mulligan", "turn": 0, "hand": me["hand"], "pick": out, "why": (ans or {}).get("why", ""),
                    "engine": ai, "by": "pilot" if ans else "engine"})
        return out
    if kind == "play":
        all_opts = d["options"]
        raw_pick = d.get("ai_pick", -1)
        opts, ai_pick, wanted = apply_face(s.get("face"), all_opts, raw_pick)
        # a combo piece that attaches to a card (Freed from the Real, Swift Reconfiguration) only goes on its partner; its bare tap/untap
        # abilities are only worth anything inside the mana loop, which has its own line
        my_board = {re.sub(r" [0-9-]+/[0-9-]+.*$| \(tapped\)$", "", b_) for b_ in (d.get("me") or {}).get("board") or []}
        tname = lambda t: re.sub(r" [0-9-]+/[0-9-]+.*$| \(.*$|, tapped.*$", "", str(t))
        partners_of = lambda c: {x for l in (s.get("lines") or []) if c in l for x in l if x != c}
        keep = []
        for o in opts:
            if o["kind"] not in ("cast", "loop") and re.search(r": (Untap|Tap) (enchanted creature|this creature|" + re.escape(o["card"]) + r")\.?\s*$", (o.get("text") or "").strip()):
                continue
            if o["kind"] == "cast" and o["card"] in (s.get("sinks") or []) and "x" in o and int((d.get("me") or {}).get("pool") or 0) < 20 \
                    and any(c in my_board or c in ((d.get("me") or {}).get("hand") or []) for l in (s.get("lines") or []) for c in l):
                tl = (cards.lookup([o["card"]], allow_network=False)[0].get(o["card"]) or {}).get("type_line", "")
                if "Creature" in tl:
                    continue                      # the finisher for a mana loop is not spent as a small creature while the combo is in reach
            if o["kind"] == "cast" and o.get("targets") and partners_of(o["card"]):
                idx = [k for k, t in enumerate(o["targets"]) if "(yours)" in str(t) and tname(t) in partners_of(o["card"])]
                if not idx:
                    continue                      # no partner on the battlefield yet: hold it
                o = {**o, "partner_idx": idx}
            keep.append(o)
        if len(keep) != len(opts):
            opts = keep
            if ai_pick >= 0 and not any(o["i"] == ai_pick for o in opts):
                ai_pick = -1
                wanted = -1
        if not opts:
            return "pass"
        lines = []
        for o in opts:
            if o["kind"] == "loop":
                lines.append(f"  {o['i']}: MANA LOOP available. {o['text']}. The engine runs it for you and you keep the mana until this phase ends. "
                             "It achieves nothing unless you then spend the mana this same turn: on a finisher in your hand, or on a tutor or draw spell that finds one. "
                             "If you have neither, do not take it; play your normal turn.")
                continue
            label = "Cast" if o["kind"] == "cast" else "Activate an ability of"
            extra = "" if o["kind"] == "cast" else f" ({o['text'][:140]})"
            body = _card_text(o["card"])
            side = (o.get("text") or "").strip()
            if o["kind"] == "cast" and side and not side.startswith(o["card"]) and len(side) < 60:
                # the other side of a two-sided card: say which side this casts and what it does
                found, _ = cards.lookup([o["card"]], allow_network=False)
                back = ((found.get(o["card"]) or {}).get("oracle") or "").split("\n//\n")
                body = f"{side} (the other side of {o['card']}; cost {o.get('cost') or 'as printed'}) " + (back[1].replace("\n", " ")[:230] if len(back) > 1 else "")
            tg = ""
            if o.get("targets"):
                tg = "\n       targets: " + "; ".join(f"[{k}] {t}" for k, t in enumerate(o["targets"]))
                if o.get("ai_target", -1) >= 0:
                    tg += f"  (the engine's AI would pick [{o['ai_target']}])"
            if o.get("sacrifice"):
                tg += "\n       what to sacrifice: " + "; ".join(f"[{k}] {t}" for k, t in enumerate(o["sacrifice"])) + "  (left out, the engine sacrifices its weakest)"
            if "x" in o:
                extra += f"  [cast now, X would be {o['x']}" + (": too small to do anything useful" if o["x"] == 0 else "") + "]"
            lines.append(f"  {o['i']}: {label} {body}{extra}" + ("" if o["ai_would"] else "  [the engine's own AI would hold this]") + tg)
        hint = f"The engine's own AI would choose option {ai_pick}." if ai_pick >= 0 else "The engine's own AI would pass."
        if d.get("active") and (d["active"] != "you" or not str(d.get("phase", "")).upper().startswith("MAIN")):
            hint += " This is not your main phase: pass unless acting now really matters."
        user = _state_text(d, s) + _combo_status(s, d) + _lock_check(s, d, opts) + "\n\nLegal plays right now:\n" + "\n".join(lines) + f"\n  pass: play nothing more for now\n{hint}"
        sig = policy.signature("play", d, [_srt([o["card"], o["kind"], (o.get("text") or "")[:160], bool(o["ai_would"]), o.get("targets"), o.get("sacrifice"),
                                                    o.get("ai_target", -1)] for o in opts), next(([o["card"], o["kind"]] for o in opts if o["i"] == ai_pick), None)])
        ans = _ask(s, user, learn=(sig, *_play_codec(opts)))
        out, why = "ai", ""
        target_txt, reply = "", ""
        if ans is not None and isinstance(ans.get("loop"), list) and ans["loop"]:
            steps = [o for i in ans["loop"] for o in opts if str(i).strip().isdigit() and o["i"] == int(str(i).strip()) and o["kind"] != "loop"]
            if len(steps) == len(ans["loop"]) and len(steps) <= 6:
                why = str(ans.get("why", ""))[:240]
                names = [o["card"] for o in steps]
                s["overrides"] += 1
                log.append({"type": "play", "turn": d.get("round") or d["turn"], "phase": d["phase"], "life": d["me"]["life"], "hand": d["me"]["hand"],
                            "board": d["me"]["board"][:20], "lands": d["me"]["lands"], "options": [o["card"] for o in opts],
                            "pick": "Repeat as a loop: " + " then ".join(names), "engine": "(no loop)", "why": why, "by": "pilot"})
                def tok(o):
                    t = str((ans.get("targets") or {}).get(str(o["i"]), "")).strip() if isinstance(ans.get("targets"), dict) else ""
                    k = str((ans.get("sacrifice") or {}).get(str(o["i"]), "")).strip() if isinstance(ans.get("sacrifice"), dict) else ""
                    return str(o["i"]) + (f":{int(t)}" if t.isdigit() and o.get("targets") and int(t) < len(o["targets"]) else "") \
                        + (f":s{int(k)}" if k.isdigit() and o.get("sacrifice") and int(k) < len(o["sacrifice"]) else "")
                return "loop " + " ".join(tok(o) for o in steps)
        if ans is not None:
            choice = str(ans.get("choice", "")).strip().lower()
            why = str(ans.get("why", ""))[:240]
            if choice.startswith("pass"):
                out = "pass"
            elif choice.lstrip("-").isdigit() and any(o["i"] == int(choice) for o in opts):
                out = str(int(choice))
                o = next(o for o in opts if o["i"] == int(choice))
                tgt = str(ans.get("target", "")).strip()
                if o.get("partner_idx") and not (tgt.isdigit() and int(tgt) in o["partner_idx"]) and not (tgt.isdigit() and int(tgt) < len(o["targets"]) and "(yours)" not in str(o["targets"][int(tgt)])):
                    tgt = str(o["partner_idx"][0])        # on one of your own cards it only works on its combo partner
                if o.get("targets") and tgt.isdigit() and int(tgt) < len(o["targets"]):
                    target_txt = o["targets"][int(tgt)]
                    reply = f"{out} {int(tgt)}"
                sk = str(ans.get("sacrifice", "")).strip()
                if o.get("sacrifice") and sk.isdigit() and int(sk) < len(o["sacrifice"]):
                    target_txt = (target_txt + ", " if target_txt else "") + "sacrificing " + o["sacrifice"][int(sk)]
                    reply = (reply or out) + f" s{int(sk)}"
        if out == "ai" and raw_pick >= 0 and ai_pick < 0:
            out = str(wanted) if wanted >= 0 else "pass"       # the engine wanted the side the owner ruled out
        by_i = {o["i"]: o for o in all_opts}
        name_of = lambda o: ("Mana loop with " + o["card"]) if o["kind"] == "loop" else ((o.get("text") or "").strip() if (s.get("face") and _face_of(o, s["face"]) == "back") else o["card"])
        picked = name_of(by_i[int(out)]) if out.isdigit() else ("(pass)" if out == "pass" else (name_of(by_i[ai_pick]) if ai_pick >= 0 else "(pass)"))
        engine_card = name_of(by_i[raw_pick]) if raw_pick >= 0 else "(pass)"
        if out != "ai" and picked != engine_card:
            s["overrides"] += 1
        log.append({"type": "play", "turn": d.get("round") or d["turn"], "phase": d["phase"], "life": d["me"]["life"], "hand": d["me"]["hand"],
                    "board": d["me"]["board"][:20], "lands": d["me"]["lands"], "options": [name_of(o) for o in opts],
                    "pick": picked + (f" -> {target_txt}" if target_txt else ""), "engine": engine_card, "why": why, "by": "pilot" if out != "ai" else "engine"})
        return reply or out
    if kind == "search":
        return _search(s, d, log)
    if kind in ("attack", "block", "target"):
        return _side(s, d, kind, log)
    if kind == "loop":
        s["loops"] = s.get("loops", 0) + 1
        log.append({"type": "play", "turn": s.get("last_round", 0), "phase": "MAIN", "life": 0, "hand": [], "board": [], "lands": 0, "options": [],
                    "pick": (f"(the engine ran the mana loop: {d.get('mana', 0)} mana made)" if "mana" in d else f"(the engine repeated the sequence {d.get('rounds', 0)} times)"), "engine": "(pass)", "why": "", "by": "engine"})
        return "ok"
    return "ai"


# ---------------------------------------------------------------- post-game review
REVIEW_SYS = (
    "You are a strict Magic: The Gathering Commander coach reviewing one finished game for the deck named below. "
    "The game was run by a rules engine, so illegal plays cannot have happened; under rules_flags list only things in the log "
    "that look like the engine mishandled a card. Identify real mistakes in the deck's play and say what the better play was. "
    "Judge the play against the owner's strategy. Be specific: name cards and rounds. If the log does not show hands, do not "
    "guess at cards that were never played. Reply with JSON only:\n"
    '{"summary": "<two sentences on how the game went for this deck>", '
    '"mistakes": [{"round": <number>, "what": "<the play>", "better": "<what should have happened>"}], '
    '"rules_flags": ["<anything that looked wrong with the rules handling>"], '
    '"lessons_deck": ["<lesson specific to piloting this deck>"], "lessons_general": ["<lesson that applies to any deck>"]}\n'
    "At most 5 mistakes, 3 deck lessons and 2 general lessons. Each lesson is one sentence of at most 20 words that names the "
    "cards involved; skip any lesson that is generic advice. Use empty lists when there is nothing worth saying. "
    "Lessons are read by the pilot before every future game, so a wrong one does lasting harm: describe what a card does only from "
    "the rules text given under 'Card texts'; never write a lesson that contradicts the owner's strategy or tells the pilot to delay "
    "the deck's commander or main engine; one lost game is not proof a play was wrong. If unsure, write no lesson. "
    "Before you write about a card, read its rules text and get the kind of ability right: an ability that begins When, Whenever or At the beginning "
    "is triggered and happens by itself, so nobody 'activates' it or forgets to; text with no cost is static and cannot be activated; in 'cost: effect' "
    "the cost is not the target. Check what a card can target, and mana a land or creature can really produce, before calling a play possible. "
    "A 'whenever ... deals combat damage' trigger happens after damage is dealt: it cannot be used before attacking or before combat. "
    "A lesson is advice that depends on the board: do not write always/never rules. "
    "Begin the summary by naming the main cause of the result, one of: deck construction, opening hand, sequencing, target choice, "
    "combat, locking itself out, a combo it had but did not carry out, an engine limit, or simply being outplayed. Cards that lock "
    "the table or break parity under a lock are doing their job even when they are not ramp, draw, removal or a finisher: do not call them useless."
)


def _transcript(replay: dict, max_lines: int = 220) -> str:
    seats = replay["seats"]
    hero = replay["hero_seat"]
    name = lambda k: ("YOU" if k == hero else seats[k - 1]["name"]) if 0 < k <= len(seats) else "?"
    lines, rnd = [], 0
    for e in replay["events"]:
        t = e[0]
        if t == "t":
            if e[2] != rnd and e[1] == hero or e[2] > rnd:
                rnd = max(rnd, e[2])
            lines.append(f"R{e[2]} {name(e[1])}'s turn")
        elif t == "l" and e[1] == hero:
            lines.append(f"  YOU play land {e[2]}")
        elif t == "c":
            lines.append(f"  {name(e[1])} casts {e[2]}")
        elif t == "g" and (e[1] == hero or e[3]):
            lines.append(f"  {name(e[1])}'s {e[2]} {'triggers' if e[3] else 'is activated'}" + (f" (target: {e[4]})" if len(e) > 4 and e[4] else ""))
        elif t == "e":
            lines.append(f"  {name(e[1])} gets {e[2]} onto the battlefield without casting it" + (f" (taken from {name(e[3])})" if e[3] else ""))
        elif t == "a":
            lines.append(f"  {name(e[1])} attacks {name(e[3]) if e[3] else 'a planeswalker'} with {', '.join(e[2][:5])}")
        elif t == "h" and abs(e[3] - e[2]) >= 3:
            lines.append(f"  {name(e[1])} life {e[2]} -> {e[3]}")
        elif t == "z":
            lines.append(f"  {e[1]} leaves the battlefield")
        elif t == "x":
            lines.append(f"  {name(e[1])} is out ({e[2]})")
        elif t == "w":
            lines.append(f"  {name(e[1])} wins")
    if len(lines) > max_lines:
        lines = lines[:max_lines // 2] + ["  ... (middle of the game omitted) ..."] + lines[-max_lines // 2:]
    return "\n".join(lines)


def review_game(replay: dict, deck: dict, strategy: str, decisions: list[dict] | None, learn: bool) -> dict:
    """One reviewer pass over a finished game. With `learn`, lessons are appended to the notes files."""
    parts = [f"Deck under review: {deck['name']} (commander: {', '.join(deck.get('commanders') or [])}).",
             f"Owner's strategy: {strategy or 'none given'}.",
             f"Result: the deck {'WON' if replay.get('won') else 'LOST'} in round {replay.get('rounds')}. Pilot: "
             + ("an AI pilot (its decisions and hands are listed below)." if decisions else "the engine's built-in AI (hands are not visible in the log)."),
             "\nGame log (R = round):\n" + _transcript(replay)]
    try:
        hero = replay.get("hero_seat")
        played = []
        for e in replay.get("events") or []:
            if e[0] in ("c", "g", "e") and e[1] == hero and isinstance(e[2], str) and e[2] not in played:
                played.append(e[2])
        cmds = [c.split(" // ")[0] for c in deck.get("commanders") or []]
        texts = [_card_text(n) for n in (cmds + [p for p in played if p not in cmds])[:28]]
        if texts:
            parts.insert(2, "Card texts (the only source for what these cards do):\n" + "\n".join("  - " + t for t in texts))
        primer = _primer(deck.get("id", ""))
        if primer:
            parts.insert(2, "Primer for this deck:\n" + primer)
        pins = [l.strip() for l in (read_notes(deck.get("id", "")).get("deck") or "").splitlines() if "[keep]" in l]
        if pins:
            parts.insert(2, "Settled lessons from the deck's owner (these are true: never contradict them and don't repeat them):\n" + "\n".join(pins[:40]))
    except Exception:
        pass
    if decisions:
        dl = []
        for x in decisions[-70:]:
            if x["type"] == "mulligan":
                dl.append(f"Opening hand {x['hand']} -> {x['pick']} ({x['why']})")
            else:
                dl.append(f"R{x['turn']} hand {x['hand']} | options {x['options']} | chose {x['pick']}"
                          + (f" (engine AI preferred {x['engine']})" if x["engine"] != x["pick"] else "") + (f" because {x['why']}" if x["why"] else ""))
        parts.append("\nThe pilot's decisions:\n" + "\n".join(dl))
    try:
        raw = llm.chat([{"role": "system", "content": REVIEW_SYS}, {"role": "user", "content": "\n".join(parts)}],
                       max_tokens=900, timeout=240, temperature=0.2, think=False)     # light reasoning: a review per deck per game adds up
        m = re.search(r"\{.*\}", raw, re.S)
        data = json.loads(m.group(0)) if m else {}
    except Exception as ex:
        return {"error": str(ex)[:200]}
    out = {"summary": str(data.get("summary", ""))[:500],
           "mistakes": [{"round": x.get("round"), "what": str(x.get("what", ""))[:240], "better": str(x.get("better", ""))[:240]}
                        for x in (data.get("mistakes") or [])[:5] if isinstance(x, dict)],
           "rules_flags": [str(x)[:240] for x in (data.get("rules_flags") or [])[:4] if x],
           "lessons_deck": [str(x)[:240] for x in (data.get("lessons_deck") or [])[:3] if x],
           "lessons_general": [str(x)[:240] for x in (data.get("lessons_general") or [])[:2] if x]}
    if learn:
        with _lock:
            pass
        try:
            out["lessons_result"] = agent.propose_lessons(deck["id"], deck["name"], out["lessons_deck"])    # checked, then added / held / dropped
        except Exception:
            pass
        with _lock:
            _append_lessons(soul_path(), SOUL_SEED, out["lessons_general"])
    return out
