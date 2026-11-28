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


def add_lessons(deck_id: str, name: str, lessons: list[str]) -> None:
    lessons = [l.strip().lstrip("-• ").strip() for l in lessons if l and l.strip()]
    if not lessons:
        return
    with _lock:
        sec = load(deck_id)
        have = sec["Lessons learned"].lower()
        new = [l for l in lessons if l.lower()[:60] not in have]
        if not new:
            return
        text = (sec["Lessons learned"].rstrip() + "\n" + "\n".join(f"- {l}" for l in new)).strip()
        keep = lessons_keep()
        if sum(1 for l in text.splitlines() if l.startswith("- ")) > keep + max(4, keep * 15 // 100) or len(text) > keep * 300:
            text = _condense(text)
        sec["Lessons learned"] = text
        _write(deck_id, name, sec)


def condense_now(deck_id: str, name: str) -> dict:
    """Have the AI tidy a deck's lessons on request."""
    with _lock:
        sec = load(deck_id)
        before = sum(1 for l in sec["Lessons learned"].splitlines() if l.strip())
        if before:
            sec["Lessons learned"] = _condense(sec["Lessons learned"])
            _write(deck_id, name, sec)
        after = sum(1 for l in sec["Lessons learned"].splitlines() if l.strip())
        return {"before": before, "after": after}


def _condense(text: str) -> str:
    from . import llm
    LESSONS_KEEP = lessons_keep()
    try:
        out = llm.chat([{"role": "system", "content": "You maintain the lessons file a pilot reads before playing one Magic: The Gathering Commander "
                         f"deck. Rewrite the notes below as at most {LESSONS_KEEP} bullet points of at most 22 words each. Merge lessons that say "
                         "the same thing, keep the most specific and most often repeated ones (name the cards), put the most important "
                         "first, and drop generic advice and anything contradicted by later lines. Output only the bullets, each starting with '- '."},
                        {"role": "user", "content": text}], max_tokens=300 + LESSONS_KEEP * 45, timeout=300, temperature=0.2)
        bullets = [l for l in out.splitlines() if l.strip().startswith(("-", "*", "•"))]
        if len(bullets) >= 3:
            return "\n".join("- " + b.strip().lstrip("-*• ").strip() for b in bullets[:LESSONS_KEEP])
    except Exception:
        pass
    return "\n".join([l for l in text.splitlines() if l.startswith("- ")][-LESSONS_KEEP:])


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
