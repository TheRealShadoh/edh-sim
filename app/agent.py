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
        parts += [f"_The strategy and theme below were written automatically from the decklist by {sec['auto']}. Edit them freely._", ""]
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
        elif any(fields.get(k) is not None and str(fields[k]).strip() != sec[key[k]] for k in ("strategy", "theme")):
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


def add_lessons(deck_id: str, name: str, lessons: list[str]) -> None:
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


def audit_lessons(deck_id: str, name: str) -> dict:
    """Have the AI throw out lessons that misdescribe a card, contradict the owner's strategy or each other, or
    tell the pilot to hold back the deck's own engine. Card rules text is supplied so it judges from the cards."""
    from . import cards as _cards, decks as _decks, llm
    with _lock:
        have = _bullets(load(deck_id).get("Lessons learned", ""))
    if len(have) < 2 or not llm.configured():
        return {"before": len(have), "after": len(have), "dropped": []}
    deck = _decks.get_deck(deck_id) or {}
    blob = " ".join(have).lower()
    names_ = [c["name"].split(" // ")[0] for c in deck.get("cards", [])]
    mentioned = [n for n in names_ if n.lower() in blob][:45]
    for c in deck.get("commanders") or []:
        if c.split(" // ")[0] not in mentioned:
            mentioned.insert(0, c.split(" // ")[0])
    found, _ = _cards.lookup(mentioned, allow_network=False)
    texts = "\n".join(f"- {n} (mana value {found[n].get('cmc')}, {found[n].get('type_line')}): " + re.sub(r"\s+", " ", found[n].get("oracle") or "")[:260]
                      for n in mentioned if n in found)
    primer = ""
    try:
        from . import scan
        primer = scan.primer_text(deck_id)
    except Exception:
        pass
    numbered = "\n".join(f"{i + 1}. {l[2:]}" for i, l in enumerate(have))
    pinned = {i + 1 for i, l in enumerate(have) if l[2:].lstrip().lower().startswith("[keep]")}
    dropped = []
    try:
        out = llm.chat([{"role": "system", "content":
                         "You audit the lessons file an AI pilot reads before every game with one Magic: The Gathering Commander deck. "
                         "Delete every lesson that: (a) says a card does something its rules text below does not say, or confuses two cards; "
                         "(b) contradicts the owner's strategy or the primer; (c) tells the pilot to delay or not cast the deck's commander or main engine; "
                         "(d) contradicts another lesson (keep the one that fits the strategy); (e) duplicates another lesson; (f) is generic advice naming no card. "
                         "Judge card behaviour only from the rules text given. Lessons marked [keep] were written by the deck's owner: they are "
                         "correct, never delete them, and delete any other lesson that contradicts one of them. Be conservative: when a lesson is "
                         "plausible and consistent with the strategy and card text, keep it. "
                         'Reply with JSON only: {"drop": [{"n": <line number>, "why": "<at most 10 words>"}]}'},
                        {"role": "user", "content": f"Deck: {name}. Commander: {', '.join(deck.get('commanders') or [])}.\n"
                                                    f"Owner's strategy: {(deck.get('strategy') or 'none given').strip()}\n"
                                                    + (f"Primer:\n{primer}\n" if primer else "")
                                                    + f"\nCard rules text:\n{texts}\n\nLessons:\n{numbered}"}],
                       max_tokens=400 + len(have) * 22, timeout=600, temperature=0.1)
        m = re.search(r"\{.*\}", out, re.S)
        for x in (json.loads(m.group(0)).get("drop") or []) if m else []:
            n = x.get("n") if isinstance(x, dict) else x
            if str(n).lstrip("-").isdigit() and 1 <= int(n) <= len(have) and int(n) not in pinned:
                dropped.append({"lesson": have[int(n) - 1][2:], "why": str(x.get("why", "") if isinstance(x, dict) else "")[:120]})
    except Exception as ex:
        return {"before": len(have), "after": len(have), "dropped": [], "error": f"{type(ex).__name__}: {str(ex)[:120]}"}
    if len(dropped) > 0.6 * len(have):          # a model that wants most of the file gone is not trusted with all of it
        dropped = dropped[:int(0.6 * len(have))]
    gone = {"- " + d["lesson"] for d in dropped}
    if gone and len(gone) < len(have):          # never wipe the whole file on one model's say-so
        with _lock:
            sec = load(deck_id)
            sec["Lessons learned"] = "\n".join(l for l in _bullets(sec.get("Lessons learned", "")) if l not in gone)
            _write(deck_id, name, sec)
    elif gone:
        dropped = []
    return {"before": len(have), "after": len(have) - len(dropped), "dropped": dropped}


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
