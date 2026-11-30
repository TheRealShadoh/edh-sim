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

from . import agent, cards, config, llm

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
                 table: dict[int, str] | None = None) -> dict:
    """`table`: seat number -> what the deck in that seat is trying to do, for the other seats at this table."""
    notes = read_notes(deck["id"])
    s = {"id": session_id, "deck_id": deck["id"], "deck_name": deck["name"], "strategy": strategy, "plan": plan,
         "face": face_rule(deck), "rules_only": rules_only, "primer": _primer(deck["id"]), "table": table or {},
         "soul": notes["soul"][-2500:], "deck_notes": notes.get("deck", "")[-(agent.lessons_keep() * 320):], "games": {}, "game": 0,
         "calls": 0, "fallbacks": 0, "overrides": 0, "secs": 0.0}
    with _lock:
        SESSIONS[session_id] = s
    return s


def close_session(session_id: str):
    SESSIONS.pop(session_id, None)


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
            "What you control here: mulligans, and in your own main phases which spell or ability to play, the target of a play that "
            "takes one target, and whether to run a mana loop. The engine's AI makes your attacks and blocks, picks targets for triggered "
            "abilities, and plays anything at instant speed on other players' turns. So do in your main phase whatever your plan needs done.\n"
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
            '\nReply with JSON only: {"choice": <option number, or "pass">, "target": <target number, only for options that list targets>, '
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
    return (f"Round {d.get('round') or d['turn']}, {d['phase']}. Your life: {me['life']}. Lands: {me['lands']} ({me['lands_untapped']} untapped). "
            f"Cards in library: {me['library']}, graveyard: {me['graveyard']}.\n"
            f"Commander still in the command zone: {', '.join(me['command']) or 'none (already out or unavailable)'}.\n"
            f"Your board (non-land): {', '.join(me['board'][:24]) or 'empty'}.\nYour hand:\n{hand}\nOpponents:\n{opp}" + _plans_text(d, s))


def _ask(s: dict, user: str, max_tokens: int = 160) -> dict | None:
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
    m = re.search(r"\{.*?\}", raw, re.S)
    if not m:
        s["fallbacks"] += 1
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        mm = re.search(r'"choice"\s*:\s*"?(\w+)', raw)
        if mm:
            mt = re.search(r'"target"\s*:\s*"?(\d+)', raw)
            return {"choice": mm.group(1), "why": "", "target": mt.group(1) if mt else ""}
        s["fallbacks"] += 1
        return None


def decide(d: dict) -> str:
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
        ans = _ask(s, user)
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
        ans = _ask(s, user)
        ai = "keep" if d.get("ai_keep") else "mull"
        choice = str((ans or {}).get("choice", "")).lower()
        out = "keep" if choice.startswith("keep") else "mull" if choice.startswith("mull") else ai
        log.append({"type": "mulligan", "turn": 0, "hand": me["hand"], "pick": out, "why": (ans or {}).get("why", ""),
                    "engine": ai, "by": "pilot" if ans else "engine"})
        return out
    if kind == "play":
        all_opts = d["options"]
        raw_pick = d.get("ai_pick", -1)
        opts, ai_pick, wanted = apply_face(s.get("face"), all_opts, raw_pick)
        if not opts:
            return "pass"
        lines = []
        for o in opts:
            if o["kind"] == "loop":
                lines.append(f"  {o['i']}: MANA LOOP available. {o['text']}. The engine runs it for you and you keep the mana until this phase ends.")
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
            lines.append(f"  {o['i']}: {label} {body}{extra}" + ("" if o["ai_would"] else "  [the engine's own AI would hold this]") + tg)
        hint = f"The engine's own AI would choose option {ai_pick}." if ai_pick >= 0 else "The engine's own AI would pass."
        user = _state_text(d, s) + "\n\nLegal plays right now:\n" + "\n".join(lines) + f"\n  pass: play nothing more for now\n{hint}"
        ans = _ask(s, user)
        out, why = "ai", ""
        target_txt, reply = "", ""
        if ans is not None:
            choice = str(ans.get("choice", "")).strip().lower()
            why = str(ans.get("why", ""))[:240]
            if choice.startswith("pass"):
                out = "pass"
            elif choice.lstrip("-").isdigit() and any(o["i"] == int(choice) for o in opts):
                out = str(int(choice))
                o = next(o for o in opts if o["i"] == int(choice))
                tgt = str(ans.get("target", "")).strip()
                if o.get("targets") and tgt.isdigit() and int(tgt) < len(o["targets"]):
                    target_txt = o["targets"][int(tgt)]
                    reply = f"{out} {int(tgt)}"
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
    if kind == "loop":
        s["loops"] = s.get("loops", 0) + 1
        log.append({"type": "play", "turn": s.get("last_round", 0), "phase": "MAIN", "life": 0, "hand": [], "board": [], "lands": 0, "options": [],
                    "pick": f"(the engine ran the mana loop: {d.get('mana', 0)} mana made)", "engine": "(pass)", "why": "", "by": "engine"})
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
            agent.add_lessons(deck["id"], deck["name"], out["lessons_deck"])
            _append_lessons(soul_path(), SOUL_SEED, out["lessons_general"])
    return out
