"""Per-deck agent file: one Markdown file per deck that carries what the deck is trying to do
and what has been learned from playing it.

    data/agents/<deck>.md
        ## Strategy          free text, yours (also set from the Simulate page)
        ## Theme             free text, yours
        ## Plan              written by the app: win cards, key pieces, enablers
        ## Lessons learned   written by post-game reviews; edit freely
        ## Track record      rewritten by the app after every run

Strategy, Theme and Lessons are the source of truth for every deck, precons and opponents
included. The AI pilot reads Strategy and Lessons before each game.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from . import config

DIR = config.DATA_DIR / "agents"
SECTIONS = ["Strategy", "Theme", "Plan", "Lessons learned", "Track record"]
def lessons_keep() -> int:
    """How many lessons a deck keeps (Settings). Past about 15% over, the AI merges them back down to this."""
    try:
        return max(5, min(400, int(config.load_settings().get("lessons_keep") or 100)))
    except Exception:
        return 100
_lock = threading.RLock()


def _slug(deck_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", deck_id).strip("_")[:80] or "deck"


def path(deck_id: str) -> Path:
    return DIR / f"{_slug(deck_id)}.md"


def _parse(text: str) -> dict:
    out = {s: "" for s in SECTIONS}
    title = ""
    cur = None
    for line in text.splitlines():
        if line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        m = re.match(r"^##\s+(.*?)\s*$", line)
        if m:
            name = next((s for s in SECTIONS if s.lower() == m.group(1).lower()), None)
            cur = name
            continue
        if cur:
            out[cur] += line + "\n"
    m = re.search(r"written automatically from the decklist by (.+?)\. Edit", text.split("\n## ")[0])
    out = {k: v.strip() for k, v in out.items()}
    out["title"] = title
    out["auto"] = m.group(1) if m else ""
    return out


def _render(name: str, sec: dict) -> str:
    hint = {"Strategy": "_How this deck wants to play. Not set yet._", "Theme": "_None set._",
            "Plan": "_Filled in after the first run with a strategy._", "Lessons learned": "_Nothing yet. Reviews of AI-pilot games add lessons here._",
            "Track record": "_No runs yet._"}
    parts = [f"# {name}: deck agent", "",
             "This file is the deck's memory. Strategy, Theme and Lessons learned are yours to edit; the app",
             "rewrites Plan and Track record after each run.", ""]
    if sec.get("auto"):
        parts += [f"_The strategy below was written automatically from the decklist by {sec['auto']}. Edit them freely._", ""]
    for s in SECTIONS:
        parts += [f"## {s}", "", sec.get(s) or hint[s], ""]
    return "\n".join(parts)


def _clean(sec: dict) -> dict:
    return {k: ("" if k in SECTIONS and v.strip().startswith("_") and v.strip().endswith("_") else v) for k, v in sec.items()}


def load(deck_id: str, deck: dict | None = None) -> dict:
    """Sections for a deck. Creates the file on first use from anything saved earlier (the deck's
    old strategy/theme fields and the earlier per-deck pilot notes)."""
    with _lock:
        p = path(deck_id)
        if p.exists():
            sec = _clean(_parse(p.read_text("utf-8")))
            sec["exists"] = True
            return sec
        sec = {s: "" for s in SECTIONS}
        if deck:
            sec["Strategy"] = (deck.get("strategy") or "").strip()
            sec["Theme"] = (deck.get("theme") or "").strip()
        old = config.DATA_DIR / "pilot" / "decks" / f"{re.sub(r'[^a-zA-Z0-9_-]+', '_', deck_id)[:80]}.md"
        if old.exists():
            sec["Lessons learned"] = "\n".join(l for l in old.read_text("utf-8").splitlines() if l.startswith("- "))
        sec["exists"] = False
        sec["title"] = ""
        sec["auto"] = ""
        if any(sec[s] for s in SECTIONS) and deck:
            _write(deck_id, deck.get("name") or deck_id, sec)
            sec["exists"] = True
        return sec


def _write(deck_id: str, name: str, sec: dict):
    DIR.mkdir(parents=True, exist_ok=True)
    path(deck_id).write_text(_render(name, sec), "utf-8")


def save(deck_id: str, name: str, auto: str | None = None, **fields) -> dict:
    """Update some sections (strategy=, theme=, plan=, lessons=, record=). None leaves a section alone.
    `auto` marks the strategy/theme as machine-written; a later hand edit of either clears the mark."""
    key = {"strategy": "Strategy", "theme": "Theme", "plan": "Plan", "lessons": "Lessons learned", "record": "Track record"}
    with _lock:
        sec = load(deck_id)
        if auto:
            sec["auto"] = auto
        elif fields.get("strategy") is not None and str(fields["strategy"]).strip() != sec[key["strategy"]]:     # the mark is about the strategy only
            sec["auto"] = ""
        for k, v in fields.items():
            if v is not None and k in key:
                sec[key[k]] = str(v).strip()
        _write(deck_id, name, sec)
        return sec


def raw(deck_id: str) -> str:
    p = path(deck_id)
    return p.read_text("utf-8") if p.exists() else ""


def save_raw(deck_id: str, name: str, text: str):
    with _lock:
        sec = _clean(_parse(text))
        _write(deck_id, name, sec)


def _bullets(text: str) -> list[str]:
    return [l for l in (text or "").splitlines() if l.startswith("- ")]


_condensing: set[str] = set()


MODES = ("auto", "approve", "off")


def lesson_mode(deck_id: str) -> str:
    """What happens to lessons written by game reviews: "auto" adds them (after the rules check), "approve" holds them
    for the owner to accept or reject, "off" discards them. A deck's own choice wins over the default in Settings."""
    try:
        m = json.loads(path(deck_id).with_suffix(".mode.json").read_text("utf-8")).get("lessons")
        if m in MODES:
            return m
    except Exception:
        pass
    m = str(config.load_settings().get("lessons_mode") or "auto")
    return m if m in MODES else "auto"


def set_lesson_mode(deck_id: str, mode: str) -> str:
    p = path(deck_id).with_suffix(".mode.json")
    if mode not in MODES:                    # anything else: back to the default from Settings
        p.unlink(missing_ok=True)
        return lesson_mode(deck_id)
    DIR.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"lessons": mode}), "utf-8")
    return mode


def _pending_path(deck_id: str):
    return path(deck_id).with_suffix(".pending.json")


def pending_lessons(deck_id: str) -> list[dict]:
    try:
        return json.loads(_pending_path(deck_id).read_text("utf-8"))
    except Exception:
        return []


def resolve_pending(deck_id: str, name: str, lessons: list[str] | None, approve: bool) -> list[dict]:
    """Accept (add to the deck's lessons) or reject proposed lessons; None means all of them."""
    with _lock:
        rows = pending_lessons(deck_id)
        pick = [r for r in rows if lessons is None or r["lesson"] in lessons]
        rest = [r for r in rows if r not in pick]
        DIR.mkdir(parents=True, exist_ok=True)
        _pending_path(deck_id).write_text(json.dumps(rest, indent=1), "utf-8")
    if approve and pick:
        add_lessons(deck_id, name, [r["lesson"] for r in pick], approved=True)
    return rest


VET_SYS = (
    "You check lessons that a post-game review wants to add to the notes an AI pilot reads before playing one Magic: The Gathering Commander deck. "
    "A wrong lesson does lasting harm, so only pass a lesson when all of these hold:\n"
    "1. Every card it names does what the lesson says, according to that card's rules text below. Check the kind of ability: one that starts "
    "\"When\", \"Whenever\" or \"At the beginning\" is triggered and cannot be activated or timed by the player; text with no cost and no trigger "
    "is static and cannot be activated at all; a cost before a colon is paid, it is not the target (returning a Forest is a cost, the target is what "
    "the ability names). Check what a card can target or enchant and whose permanents it is meant for.\n"
    "2. It does not go against the owner's strategy or the owner's settled lessons, which are true.\n"
    "3. It is not an unconditional rule (always, never, only, before any) drawn from single games where the right play depends on the board.\n"
    "4. It says something the settled lessons do not already say.\n"
    "When in doubt, fail it. "
    'Reply with JSON only: {"verdicts": [{"n": <number>, "ok": true|false, "why": "<at most 14 words>"}]}'
)


def vet_lessons(deck_id: str, lessons: list[str]) -> tuple[list[str], list[dict]]:
    """Rules-and-strategy check on lessons a review proposes. Returns (passed, failed with reasons). If the model
    cannot be asked, nothing passes."""
    from . import cards as _cards, decks as _decks, llm
    lessons = [l.strip().lstrip("-• ").strip() for l in lessons if l and l.strip()]
    if not lessons:
        return [], []
    # plain checks first, no model needed: not English, an absolute rule, or a repeat of what is already there
    from difflib import SequenceMatcher
    have = [_norm(h[2:].replace("[keep]", "")) for h in _bullets(load(deck_id).get("Lessons learned", ""))]
    pre_bad, rest = [], []
    for l in lessons:
        if sum(ord(ch) > 0x2FF for ch in l) > max(2, len(l) // 10):
            pre_bad.append({"lesson": l, "why": "failed the check: not written in English", "kind": "check"})
        elif re.search(r"\b(never|always|only ever|before any|at all times|every turn)\b", l, re.I):
            pre_bad.append({"lesson": l, "why": "failed the check: an always/never rule; the right play depends on the board", "kind": "check"})
        elif any(SequenceMatcher(None, _norm(l), h).ratio() >= 0.8 for h in have) or any(SequenceMatcher(None, _norm(l), _norm(o)).ratio() >= 0.8 for o in rest):
            pre_bad.append({"lesson": l, "why": "failed the check: says what an existing lesson already says", "kind": "check"})
        else:
            rest.append(l)
    lessons = rest
    if not lessons:
        return [], pre_bad
    failed = lambda why: ([], pre_bad + [{"lesson": l, "why": why, "kind": "check"} for l in lessons])
    if not llm.configured():
        return failed("could not be checked: no AI model linked")
    deck = _decks.get_deck(deck_id) or {}
    names_ = [c["name"].split(" // ")[0] for c in deck.get("cards", [])]
    found, _ = _cards.lookup(names_, allow_network=False)
    short = {n: n.split(",")[0].strip() for n in names_}
    text_of = {n: re.sub(r"\s+", " ", (found[n].get("oracle") or "")) for n in names_ if n in found}
    named = sorted({n for l in lessons for n in names_ if n in text_of and (n.lower() in l.lower() or (len(short[n]) >= 5 and short[n].lower() in l.lower()))})
    pins = [l[2:] for l in _bullets(load(deck_id).get("Lessons learned", "")) if l[2:].lstrip().lower().startswith("[keep]")]
    user = ("Owner's strategy:\n" + ((deck.get("strategy") or "").strip()[:6000] or "(none written)")
            + "\n\nOwner's settled lessons:\n" + ("\n".join("- " + p for p in pins[:40]) or "(none)")
            + "\n\nRules text of the cards named:\n" + ("\n".join(f"{n} [{found[n].get('type_line', '')}]: {text_of[n][:420]}" for n in named) or "(no card of this deck is named)")
            + "\n\nLessons to check:\n" + "\n".join(f"{i + 1}. {l}" for i, l in enumerate(lessons)))
    try:
        raw_ = llm.chat([{"role": "system", "content": VET_SYS}, {"role": "user", "content": user}], max_tokens=1500, think=True)    # worth thinking about: a bad lesson misleads every later game
        m = re.search(r"\{.*\}", raw_, re.S)
        verdicts = {int(v["n"]): v for v in (json.loads(m.group(0)) if m else {}).get("verdicts", []) if str(v.get("n", "")).isdigit()}
    except Exception as ex:
        return failed("could not be checked: " + str(ex)[:80])
    ok, bad = [], []
    for i, l in enumerate(lessons):
        v = verdicts.get(i + 1)
        if v and v.get("ok") is True:
            ok.append(l)
        else:
            bad.append({"lesson": l, "why": "failed the rules check: " + str((v or {}).get("why") or "no verdict")[:120], "kind": "check"})
    return ok, pre_bad + bad


def _log_removed(deck_id: str, rows: list[dict]):
    if not rows:
        return
    with _lock:
        old = removed_lessons(deck_id)
        now = time.strftime("%Y-%m-%d")
        DIR.mkdir(parents=True, exist_ok=True)
        _removed_path(deck_id).write_text(json.dumps((old + [{**r, "when": now} for r in rows])[-300:], indent=1), "utf-8")


def propose_lessons(deck_id: str, name: str, lessons: list[str]) -> dict:
    """What a game review calls. Lessons are checked against the cards' rules text and the owner's strategy; what passes
    is added, held for approval, or discarded, according to the deck's lesson mode."""
    mode = lesson_mode(deck_id)
    lessons = [l for l in lessons if l and l.strip()]
    if mode == "off" or not lessons:
        return {"mode": mode, "added": 0, "held": 0, "failed": 0}
    ok, bad = vet_lessons(deck_id, lessons)
    _log_removed(deck_id, bad)
    if mode == "approve":
        with _lock:
            rows = pending_lessons(deck_id)
            seen = {_norm(r["lesson"])[:60] for r in rows} | {_norm(h[2:])[:60] for h in _bullets(load(deck_id).get("Lessons learned", ""))}
            new = [l for l in ok if _norm(l)[:60] not in seen]
            if new:
                DIR.mkdir(parents=True, exist_ok=True)
                _pending_path(deck_id).write_text(json.dumps((rows + [{"lesson": l, "when": time.strftime("%Y-%m-%d %H:%M")} for l in new])[-200:], indent=1), "utf-8")
        return {"mode": mode, "added": 0, "held": len(new), "failed": len(bad)}
    add_lessons(deck_id, name, ok, approved=True)
    return {"mode": mode, "added": len(ok), "held": 0, "failed": len(bad)}


def add_lessons(deck_id: str, name: str, lessons: list[str], approved: bool = False) -> None:
    """Append lessons. When the list has grown past the kept number, the AI trims it, but never while the
    file lock is held: a slow model call must not freeze every page that reads this deck."""
    lessons = [l.strip().lstrip("-• ").strip() for l in lessons if l and l.strip()]
    if not lessons:
        return
    with _lock:
        sec = load(deck_id)
        have = _bullets(sec.get("Lessons learned", ""))
        seen = {h[2:].strip().lower()[:60] for h in have}
        new = [l for l in lessons if l.lower()[:60] not in seen]
        if not new:
            return
        have += ["- " + l for l in new]
        sec["Lessons learned"] = "\n".join(have)
        _write(deck_id, name, sec)
        keep = lessons_keep()
        over = len(have) > keep + max(4, keep * 15 // 100)
        if not over or deck_id in _condensing:
            return
        _condensing.add(deck_id)
    try:
        _trim(deck_id, name, have)
    finally:
        _condensing.discard(deck_id)


def _trim(deck_id: str, name: str, snapshot: list[str], force: bool = False) -> None:
    pinned = [l for l in snapshot if l[2:].lstrip().lower().startswith("[keep]")]      # the owner's own lessons are never trimmed
    rest = [l for l in snapshot if l not in pinned]
    kept = pinned + _condense("\n".join(rest), force).splitlines()    # the slow part, outside the lock
    with _lock:
        sec = load(deck_id)
        now = _bullets(sec.get("Lessons learned", ""))
        was = set(snapshot)
        sec["Lessons learned"] = "\n".join(kept + [l for l in now if l not in was])     # keep anything added meanwhile
        _write(deck_id, name, sec)


def condense_now(deck_id: str, name: str) -> dict:
    """Tidy the lessons on request (the button on the deck page)."""
    with _lock:
        have = _bullets(load(deck_id).get("Lessons learned", ""))
    if len(have) >= 4:
        _trim(deck_id, name, have, force=True)
    return {"before": len(have), "after": len(_bullets(load(deck_id).get("Lessons learned", "")))}


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (t or "").lower()).strip()


def _removed_path(deck_id: str):
    return path(deck_id).with_suffix(".removed.json")


def removed_lessons(deck_id: str) -> list[dict]:
    """Lessons an audit took out, kept so the owner can read why and put any back."""
    try:
        return json.loads(_removed_path(deck_id).read_text("utf-8"))
    except Exception:
        return []


def restore_lesson(deck_id: str, name: str, lesson: str) -> list[dict]:
    with _lock:
        rows = removed_lessons(deck_id)
        keep = [r for r in rows if r["lesson"] != lesson]
        if len(keep) != len(rows):
            _removed_path(deck_id).write_text(json.dumps(keep, indent=1), "utf-8")
            sec = load(deck_id)
            sec["Lessons learned"] = (sec.get("Lessons learned", "").rstrip() + "\n- " + lesson).strip()
            _write(deck_id, name, sec)
        return keep


AUDIT_SYS = (
    "You check lessons that an AI pilot reads before playing one Magic: The Gathering Commander deck. For each numbered lesson give one verdict:\n"
    '- "keep": consistent with the card rules text, the owner\'s strategy and the owner\'s confirmed lessons, or you cannot prove otherwise.\n'
    '- "wrong": it says a card does something its rules text does not say, or mixes up two cards. Name the card and copy, word for word from that '
    "card's rules text below, the phrase that shows what the card really does.\n"
    '- "contradicts": it goes against the owner\'s strategy or a confirmed lesson. Copy, word for word, the phrase from the strategy or confirmed lesson it goes against.\n'
    "You must be able to quote your proof exactly from the text given; a verdict without an exact quote is ignored. When in doubt, keep. "
    'Reply with JSON only: {"verdicts": [{"n": <number>, "verdict": "keep"|"wrong"|"contradicts", "card": "<card name, for wrong>", "evidence": "<exact quote>", "why": "<at most 12 words>"}]}'
)


def audit_lessons(deck_id: str, name: str) -> dict:
    """Remove lessons that are provably wrong, and nothing else.

    A model on its own deletes too much and for bad reasons, so it is boxed in:
    1. duplicates are found by text comparison, not by the model;
    2. the model sees lessons in small batches with the rules text of every card they name, and must quote its proof
       word for word; a verdict whose quote is not really in that card's text (or in the owner's strategy) is thrown away;
    3. every batch carries two control lessons, one true and one false, written from the card data; if the model gets
       either wrong, that whole batch is ignored;
    4. the owner's [keep] lessons are never touched, and are the yardstick for 'contradicts';
    5. removed lessons are kept in a side file with the reason, and can be put back."""
    from concurrent.futures import ThreadPoolExecutor
    from difflib import SequenceMatcher
    from . import cards as _cards, decks as _decks, llm
    with _lock:
        have = _bullets(load(deck_id).get("Lessons learned", ""))
    before = len(have)
    if before < 2:
        return {"before": before, "after": before, "dropped": [], "batches": 0, "untrusted_batches": 0}
    deck = _decks.get_deck(deck_id) or {}
    is_pinned = lambda l: l[2:].lstrip().lower().startswith("[keep]")
    dropped: list[dict] = []

    # 1. duplicates, by text
    kept: list[str] = []
    for l in have:
        twin = None if is_pinned(l) else next((k for k in kept if SequenceMatcher(None, _norm(l[2:]), _norm(k[2:])).ratio() >= 0.88), None)
        if twin:
            dropped.append({"lesson": l[2:], "why": "says the same as: " + twin[2:][:80], "kind": "duplicate"})
        else:
            kept.append(l)

    # card text for every card a lesson names (full name, or the short name before the comma)
    names_ = [c["name"].split(" // ")[0] for c in deck.get("cards", [])]
    found, _ = _cards.lookup(names_, allow_network=False)
    short = {n: n.split(",")[0].strip() for n in names_}
    text_of = {n: re.sub(r"\s+", " ", (found[n].get("oracle") or "")) for n in names_ if n in found}

    def cards_in(lesson: str) -> list[str]:
        low = lesson.lower()
        return [n for n in names_ if n in text_of and (n.lower() in low or (len(short[n]) >= 5 and short[n].lower() in low))]

    untrusted = batches = 0
    if llm.configured():
        cmds = [c.split(" // ")[0] for c in deck.get("commanders") or []]
        strategy = (deck.get("strategy") or "").strip()
        primer = ""
        try:
            from . import scan
            primer = scan.primer_text(deck_id)
        except Exception:
            pass
        anchors = [l[2:].replace("[keep]", "").replace("[KEEP]", "").strip() for l in kept if is_pinned(l)]
        ground = _norm(" ".join([strategy] + anchors))
        todo = [l for l in kept if not is_pinned(l)]
        # controls: one true and one false statement built from card data, to catch a model that is guessing
        ctl_card = next((n for n in cmds if n in text_of), next(iter(text_of), None))
        land = next((n for n in names_ if n in found and found[n].get("is_land") and not text_of.get(n, "").strip() == ""), None)
        ctl_true = f"{ctl_card} has mana value {int(found[ctl_card].get('cmc') or 0)}." if ctl_card else None
        ctl_false = (f"{ctl_card} is a land: tap it for mana instead of casting it." if ctl_card and not found[ctl_card].get("is_land") else None)
        size = 10
        groups = [todo[i:i + size] for i in range(0, len(todo), size)]

        def judge(group: list[str]) -> list[dict] | None:
            items = [l[2:] for l in group]
            extra = [x for x in (ctl_true, ctl_false) if x]
            numbered = items + extra
            used = []
            for it in numbered:
                for n in cards_in(it):
                    if n not in used:
                        used.append(n)
            for n in cmds:
                if n in text_of and n not in used:
                    used.append(n)
            texts = "\n".join(f"- {n} (mana value {int(found[n].get('cmc') or 0)}, {found[n].get('type_line')}): {text_of[n][:420]}" for n in used[:30])
            user = (f"Deck: {name}. Commander: {', '.join(cmds)}.\nOwner's strategy: {strategy or 'none given'}\n"
                    + ("Owner's confirmed lessons (always true):\n" + "\n".join("- " + a for a in anchors) + "\n" if anchors else "")
                    + f"\nCard rules text:\n{texts}\n\nLessons to check:\n" + "\n".join(f"{i + 1}. {t}" for i, t in enumerate(numbered)))
            try:
                out = llm.chat([{"role": "system", "content": AUDIT_SYS}, {"role": "user", "content": user}],
                               max_tokens=300 + len(numbered) * 70, timeout=420, temperature=0.0)
                m = re.search(r"\{.*\}", out, re.S)
                verdicts = {int(v["n"]): v for v in (json.loads(m.group(0)).get("verdicts") or []) if str(v.get("n", "")).isdigit()} if m else None
            except Exception:
                return None
            if verdicts is None:
                return None
            vt = lambda i: str((verdicts.get(i) or {}).get("verdict", "keep")).lower()
            # controls
            if ctl_true and vt(len(items) + 1) != "keep":
                return None
            if ctl_false and vt(len(items) + (2 if ctl_true else 1)) == "keep":
                return None
            res = []
            for i, it in enumerate(items, 1):
                v = verdicts.get(i) or {}
                kind, ev = vt(i), _norm(str(v.get("evidence", "")))
                if kind not in ("wrong", "contradicts") or len(ev) < (6 if kind == "wrong" else 12):
                    continue
                if kind == "wrong":
                    card = next((n for n in used if n.lower() == str(v.get("card", "")).strip().lower() or short[n].lower() == str(v.get("card", "")).strip().lower()), None)
                    ok = bool(card) and ev in _norm(text_of[card]) and card in cards_in(it)
                    proof = f"{card}'s text: \"{str(v.get('evidence', ''))[:110]}\"" if ok else ""
                else:
                    ok = ev in ground
                    proof = f"against: \"{str(v.get('evidence', ''))[:110]}\"" if ok else ""
                if ok:
                    res.append({"lesson": it, "why": (str(v.get("why", ""))[:90] + " (" + proof + ")").strip(), "kind": kind})
            return res

        with ThreadPoolExecutor(max_workers=3) as ex:
            for group, res in zip(groups, ex.map(judge, groups)):
                batches += 1
                if res is None:
                    untrusted += 1
                else:
                    dropped += res
    gone = {"- " + d["lesson"] for d in dropped}
    if gone:
        with _lock:
            sec = load(deck_id)
            sec["Lessons learned"] = "\n".join(l for l in _bullets(sec.get("Lessons learned", "")) if l not in gone)
            _write(deck_id, name, sec)
            rows = removed_lessons(deck_id)
            rows += [dict(d, t=time.time()) for d in dropped]
            _removed_path(deck_id).write_text(json.dumps(rows[-300:], indent=1), "utf-8")
    return {"before": before, "after": before - len(gone), "dropped": dropped, "batches": batches, "untrusted_batches": untrusted}


def _condense(text: str, force: bool = False) -> str:
    """Trim a lessons list to the kept number. Short lists are rewritten and merged by the AI. Long ones are
    trimmed by asking only for the numbers of the lines to drop, which takes a model seconds instead of minutes."""
    from . import llm
    keep = lessons_keep()
    lines = _bullets(text)
    if len(lines) <= keep and not (force and len(lines) <= 24):
        return "\n".join(lines)
    try:
        if len(lines) <= 24:
            out = llm.chat([{"role": "system", "content": "You maintain the lessons file a pilot reads before playing one Magic: The Gathering Commander "
                             f"deck. Rewrite the notes below as at most {keep} bullet points of at most 22 words each. Merge lessons that say "
                             "the same thing, keep the most specific and most often repeated ones (name the cards), put the most important "
                             "first, and drop generic advice and anything contradicted by later lines. Output only the bullets, each starting with '- '."},
                            {"role": "user", "content": text}], max_tokens=300 + keep * 45, timeout=240, temperature=0.2, think=False)
            bullets = [l for l in out.splitlines() if l.strip().startswith(("-", "*", "•"))]
            if len(bullets) >= 3:
                return "\n".join("- " + b.strip().lstrip("-*• ").strip() for b in bullets[:keep])
        else:
            drop_n = len(lines) - keep
            numbered = "\n".join(f"{i + 1}. {l[2:]}" for i, l in enumerate(lines))
            out = llm.chat([{"role": "system", "content": "You maintain the lessons file a pilot reads before playing one Magic: The Gathering Commander "
                             f"deck. The numbered list below has too many lessons. Choose exactly {drop_n} to delete: duplicates of another line "
                             "(keep the more specific one), generic advice that names no card, and lessons contradicted by later lines. "
                             'Reply with JSON only: {"drop": [line numbers]}'},
                            {"role": "user", "content": numbered}], max_tokens=200 + drop_n * 6, timeout=240, temperature=0.1, think=False)
            m = re.search(r"\{.*\}", out, re.S)
            drop = {int(x) for x in (json.loads(m.group(0)).get("drop") or []) if str(x).lstrip("-").isdigit()} if m else set()
            drop = {x for x in drop if 1 <= x <= len(lines)}
            if drop:
                left = [l for i, l in enumerate(lines) if i + 1 not in drop]
                return "\n".join(left[-keep:] if len(left) > keep else left)
    except Exception:
        pass
    return "\n".join(lines[-keep:])


def plan_text(plan: dict | None) -> str | None:
    if not plan:
        return None
    lines = []
    if plan.get("summary"):
        lines.append(plan["summary"])
    lines.append(f"- Win cards: {', '.join(plan.get('win') or []) or 'none named'}")
    lines.append(f"- Key pieces: {', '.join(plan.get('key') or []) or 'none'}")
    lines.append(f"- Enablers: {', '.join(plan.get('enablers') or []) or 'none'}")
    lines.append(f"\n_Read from the strategy by {'the linked AI' if plan.get('source') == 'ai' else 'matching your wording against the cards'} on {time.strftime('%Y-%m-%d')}._")
    return "\n".join(lines)


def record_text(deck_id: str) -> str:
    """Track record across every run, from the history database."""
    from . import history
    lines = []
    label = {"forge": "Forge engine", "pilot": "AI pilot", "fast": "Fast model"}
    d_real = history.deck(deck_id, "real")
    d_fast = history.deck(deck_id, "fast")
    base = d_real or d_fast
    if not base:
        return ""
    lines.append(f"- Runs: {base['runs_hero']} as the tested deck, {base['runs_opp']} as an opponent")
    per: dict[str, list[int]] = {}
    for e in base["engines"]:
        t = per.setdefault(e["engine"], [0, 0])
        t[0] += e["wins"]; t[1] += e["games"]
    for eng, (w, g) in per.items():
        if g:
            lines.append(f"- {label.get(eng, eng)}: {w} wins in {g} games ({round(w / g * 100)}%)")
    for d, tag in ((d_real, "real games"), (d_fast, "fast model")):
        if d and d["best"]:
            lines.append(f"- Most impactful cards ({tag}): " + ", ".join(f"{c['name']} ({'+' if c['impact'] > 0 else ''}{round(c['impact'] * 100)} pts)" for c in d["best"][:5]))
        if d and d["worst"]:
            lines.append(f"- Worst cards ({tag}): " + ", ".join(f"{c['name']} ({round(c['impact'] * 100)} pts)" for c in d["worst"][:5]))
    lines.append(f"\n_Updated {time.strftime('%Y-%m-%d %H:%M')}._")
    return "\n".join(lines)


def known() -> dict[str, dict]:
    """{slug: {strategy, theme}} for every agent file, used to show saved strategies in lists."""
    out = {}
    if DIR.is_dir():
        for p in DIR.glob("*.md"):
            try:
                sec = _clean(_parse(p.read_text("utf-8")))
                out[p.stem] = {"strategy": sec["Strategy"], "theme": sec["Theme"]}
            except Exception:
                continue
    return out


def overlay(deck: dict) -> dict:
    """Apply the agent file's strategy and theme to a deck dict (the file wins over older fields)."""
    sec = load(deck["id"], deck)
    if sec.get("exists"):
        deck = dict(deck)
        deck["strategy"] = sec["Strategy"]
        deck["theme"] = sec["Theme"]
    return deck
