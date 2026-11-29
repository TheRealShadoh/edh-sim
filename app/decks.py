"""Deck parsing, importing, storage and precons."""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from . import cards, config

SECTION_WORDS = {
    "commander": "commander", "commanders": "commander", "command zone": "commander",
    "deck": "main", "main": "main", "mainboard": "main", "main deck": "main", "maindeck": "main",
    "sideboard": "skip", "maybeboard": "skip", "considering": "skip", "tokens": "skip",
    "companion": "main", "about": "skip",
}
LINE_RE = re.compile(r"^(?:(\d+)\s*[xX]?\s+)?(.+?)$")


def _clean_name(raw: str) -> tuple[str, bool]:
    """Strip set codes, collector numbers, foil marks and tags. Returns (name, is_commander_tag)."""
    is_cmdr = bool(re.search(r"\*CMDR\*|\[COMMANDER|#!?Commander|\bCommander\{top\}|\((?:commander|cmdr)\)", raw, re.I))
    s = raw.split("|")[0]                       # Forge "Name|SET|1"
    s = re.sub(r"\s*\((?:commander|cmdr)\)", "", s, flags=re.I)   # "Atla Palani, Nest Tender (Commander)"
    s = re.sub(r"(?<=\w)\+\s*$", "", s.strip())  # Forge foil mark: "Atraxa, Praetors' Voice+|C16"
    s = re.sub(r"\s#.*$", "", s)                # deckstats tags
    s = re.sub(r"\*[A-Z]+\*", "", s)            # *F*, *CMDR*
    s = re.sub(r"\[[^\]]*\]", "", s)            # [SET] / [Commander{top}]
    s = re.sub(r"\^[^^]*\^", "", s)             # archidekt colour tags
    s = re.sub(r"\s\((?:[A-Za-z0-9]{2,6})\)(?:\s+[\w★-]+)?\s*$", "", s)  # (SET) 123
    s = re.sub(r"\s<[^>]*>\s*$", "", s)
    s = s.replace(" / ", " // ") if " // " not in s and re.search(r"\w / \w", s) else s
    return s.strip(), is_cmdr


def parse_text(text: str) -> dict:
    """Parse a pasted decklist (Moxfield/Archidekt/MTGO/MTGA text, or Forge .dck)."""
    name = None
    section = "main"
    explicit_cmdr = False
    groups: list[list[tuple[str, int, str]]] = [[]]
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            if groups[-1]:
                groups.append([])
            continue
        if line.lower().startswith("name=") or line.lower().startswith("name:"):
            name = line[5:].strip()
            continue
        m = re.match(r"^\[(\w+)\]$", line)
        head = m.group(1).lower() if m else re.sub(r"^[/#\s]+", "", line).rstrip(":").lower()
        head = re.sub(r"\s*\(\d+\)$", "", head)
        if m or head in SECTION_WORDS:
            if head == "metadata":
                continue
            section = SECTION_WORDS.get(head, "skip" if m and head not in ("main", "commander") else "main")
            if section == "commander":
                explicit_cmdr = True
            continue
        if line.startswith("//") or line.startswith("#"):
            continue
        if "=" in line and not re.match(r"^\d", line):
            continue
        mm = LINE_RE.match(line)
        if not mm:
            continue
        qty = int(mm.group(1) or 1)
        cname, tag = _clean_name(mm.group(2))
        if not cname or section == "skip":
            continue
        sec = "commander" if (tag or section == "commander") else "main"
        if tag:
            explicit_cmdr = True
        groups[-1].append((cname, qty, sec))
    groups = [g for g in groups if g]
    entries = [e for g in groups for e in g]
    commanders = [n for n, _, s in entries if s == "commander"]
    if not explicit_cmdr and entries:
        # MTGO/Moxfield text export: the commander sits alone in the last (or first) blank-line group
        cand = None
        if len(groups) > 1 and len(groups[-1]) <= 2 and sum(q for _, q, _ in groups[-1]) <= 2:
            cand = [n for n, _, _ in groups[-1]]
        elif len(groups) > 1 and len(groups[0]) <= 2 and sum(q for _, q, _ in groups[0]) <= 2:
            cand = [n for n, _, _ in groups[0]]
        if cand:
            commanders = cand
    merged: dict[str, int] = {}
    for n, q, _ in entries:
        merged[n] = merged.get(n, 0) + q
    return {"name": name, "commanders": commanders, "cards": [{"name": n, "qty": q} for n, q in merged.items()]}


def split_commanders(text: str) -> list[str]:
    """Commander names typed in a field: one per line, or two joined by ' + ', ' & ' or ' / '."""
    parts = re.split(r"\n|\s\+\s|\s&\s|;|\s/\s", (text or "").replace("\r", ""))
    out = []
    for p in parts:
        n, _ = _clean_name(re.sub(r"^\d+\s*[xX]?\s+", "", p.strip()))
        if n and n not in out:
            out.append(n)
    return out


def check_commanders(names: list[str]) -> list[str]:
    """Validate a deck's commanders and return their card names as the card data spells them.
    One commander is always fine. Two need to be a legal pair: both Partner, a matching 'Partner with' pair,
    both Friends forever, 'Choose a Background' with a Background, or a Doctor with a Doctor's companion."""
    if len(names) > 2:
        raise ValueError(f"{len(names)} cards are marked as commander ({', '.join(names)}). A deck has one, or two that pair.")
    found, missing = cards.lookup(names)
    if missing:
        raise ValueError(f"Commander not recognised: {', '.join(missing)}. Check the spelling.")
    if len(names) < 2:
        return names
    a, b = found[names[0]], found[names[1]]

    def has(c, kw):
        return kw in (c.get("keywords") or []) or kw.lower() in (c.get("oracle") or "").lower()

    def doctor(c):
        return "Doctor" in (c.get("subtypes") or []) and "Lord" in (c.get("subtypes") or [])
    ok = ((("Partner" in (a.get("keywords") or [])) and ("Partner" in (b.get("keywords") or [])))
          or (has(a, "Partner with") and has(b, "Partner with") and names[1].split(",")[0].lower() in (a.get("oracle") or "").lower())
          or (has(a, "Friends forever") and has(b, "Friends forever"))
          or (has(a, "Choose a Background") and "Background" in (b.get("subtypes") or []))
          or (has(b, "Choose a Background") and "Background" in (a.get("subtypes") or []))
          or (has(a, "Doctor's companion") and doctor(b)) or (has(b, "Doctor's companion") and doctor(a)))
    if not ok:
        raise ValueError(f"{names[0]} and {names[1]} are both marked as commander, but they can't share the command zone: "
                         "two commanders need Partner (or a matching Partner with, Friends forever, a Background, or a Doctor and companion). "
                         "Mark only one as the commander.")
    return names


def guess_commander(deck: dict) -> list[str]:
    """If no commander is marked, pick the first legendary creature in list order."""
    if deck.get("commanders"):
        return deck["commanders"]
    found, _ = cards.lookup([c["name"] for c in deck["cards"]])
    for c in deck["cards"]:
        card = found.get(c["name"])
        if card and "Legendary" in card["supertypes"] and ("Creature" in card["types"] or "can be your commander" in card["oracle"]):
            return [c["name"]]
    return []


# ---------------------------------------------------------------- URL import
def _get(url: str, as_json: bool = True):
    import requests

    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) " + config.USER_AGENT,
                                   "Accept": "application/json, text/plain, */*"}, timeout=25)
    r.raise_for_status()
    return r.json() if as_json else r.text


def import_url(url: str) -> dict:
    """Fetch a decklist from a deck site. Returns a parsed deck dict (name, commanders, cards)."""
    u = urlparse(url.strip())
    host = u.netloc.lower().replace("www.", "")
    path = u.path.rstrip("/")
    if "deckcheck.co" in host:
        from . import deckcheck
        d = deckcheck.fetch(url)
        if not d["cards"]:
            raise ValueError("DeckCheck returned an empty list for that link.")
        return {"name": d["name"], "commanders": d["commanders"], "cards": d["cards"], "source": url, "deckcheck_url": d["url"]}
    if "archidekt.com" in host:
        m = re.search(r"/decks/(\d+)", path)
        if not m:
            raise ValueError("Could not find an Archidekt deck id in that link.")
        data = _get(f"https://archidekt.com/api/decks/{m.group(1)}/")
        cmd, main = [], {}
        for entry in data.get("cards", []):
            cats = [c.lower() for c in (entry.get("categories") or [])]
            if any(c in ("maybeboard", "sideboard", "considering") for c in cats):
                continue
            oc = (entry.get("card") or {}).get("oracleCard") or {}
            n = oc.get("name")
            if not n:
                continue
            main[n] = main.get(n, 0) + int(entry.get("quantity", 1))
            if "commander" in cats:
                cmd.append(n)
        return {"name": data.get("name") or "Archidekt deck", "commanders": cmd,
                "cards": [{"name": n, "qty": q} for n, q in main.items()], "source": url}
    if "moxfield.com" in host:
        m = re.search(r"/decks/([\w-]+)", path)
        if not m:
            raise ValueError("Could not find a Moxfield deck id in that link.")
        try:
            data = _get(f"https://api2.moxfield.com/v3/decks/all/{m.group(1)}")
        except Exception as e:
            raise ValueError("Moxfield refused the request (it blocks most automated access). "
                             "Use Moxfield's Export > Copy as plain text and paste the list instead.") from e
        boards = data.get("boards") or {}
        def board(name):
            b = boards.get(name) or data.get(name) or {}
            return b.get("cards", b) if isinstance(b, dict) else {}
        cmd, main = [], {}
        for key in ("commanders", "mainboard", "companions"):
            for k, entry in (board(key) or {}).items():
                n = ((entry.get("card") or {}).get("name")) or k
                main[n] = main.get(n, 0) + int(entry.get("quantity", 1))
                if key == "commanders":
                    cmd.append(n)
        return {"name": data.get("name") or "Moxfield deck", "commanders": cmd,
                "cards": [{"name": n, "qty": q} for n, q in main.items()], "source": url}
    if "mtggoldfish.com" in host:
        m = re.search(r"/deck/(?:download/)?(\d+)", path)
        if not m:
            raise ValueError("Could not find an MTGGoldfish deck id in that link.")
        d = parse_text(_get(f"https://www.mtggoldfish.com/deck/download/{m.group(1)}", as_json=False))
        d.update(name=d.get("name") or f"MTGGoldfish {m.group(1)}", source=url)
        return d
    if "tappedout.net" in host:
        d = parse_text(_get(f"https://tappedout.net{path}/?fmt=txt", as_json=False))
        d.update(name=path.split("/")[-1].replace("-", " ").title(), source=url)
        return d
    if "deckstats.net" in host:
        d = parse_text(_get(url.split("?")[0] + "?export_dec=1", as_json=False))
        d.update(name=d.get("name") or "Deckstats deck", source=url)
        return d
    # last resort: treat the URL as a plain-text list
    text = _get(url, as_json=False)
    if "<html" in text[:2000].lower():
        raise ValueError("That site isn't supported for link import. Supported: Archidekt, Moxfield, "
                         "MTGGoldfish, TappedOut, Deckstats, or any link to a plain-text list. "
                         "You can also paste the exported list.")
    d = parse_text(text)
    d.update(name=d.get("name") or host, source=url)
    return d


# ---------------------------------------------------------------- storage
def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "deck"


def save_deck(deck: dict) -> dict:
    deck = dict(deck)
    deck["name"] = (deck.get("name") or "Untitled deck").strip()
    deck["commanders"] = guess_commander(deck)
    if not deck.get("id"):
        deck["id"] = f"{_slug(deck['name'])}-{hashlib.sha1(str(time.time()).encode()).hexdigest()[:6]}"
    deck.setdefault("created", int(time.time()))
    deck.setdefault("theme", "")
    deck.setdefault("strategy", "")
    (config.DECKS_DIR / f"{deck['id']}.json").write_text(json.dumps(deck, indent=1), "utf-8")
    return deck


def delete_deck(deck_id: str) -> bool:
    p = config.DECKS_DIR / f"{Path(deck_id).name}.json"
    if p.exists():
        p.unlink()
        return True
    return False


_precon_cache: dict[str, dict] = {}


def _precon_files() -> list[Path]:
    dirs = [config.PRECON_DIR]
    fd = config.forge_dir()
    if fd:
        dirs.append(fd / "res" / "quest" / "commanderprecons")
    seen, out = set(), []
    for d in dirs:
        if d.is_dir():
            for f in sorted(d.glob("*.dck")):
                if f.name not in seen:
                    seen.add(f.name)
                    out.append(f)
    return out


def list_precons() -> list[dict]:
    from . import agent
    known = agent.known()
    out = []
    for f in _precon_files():
        stem = f.stem
        m = re.match(r"^(.*?)\s*\[(\w+)\]\s*\[(\d{4})\]$", stem)
        full = _get_deck(f"precon:{stem}") or {}
        out.append({"id": f"precon:{stem}", "name": m.group(1) if m else stem, "commanders": full.get("commanders", []),
                    "set": m.group(2) if m else "", "year": int(m.group(3)) if m else 0, "precon": True,
                    "strategy": known.get(agent._slug(f"precon:{stem}"), {}).get("strategy", ""),
                    "theme": known.get(agent._slug(f"precon:{stem}"), {}).get("theme", "")})
    out.sort(key=lambda d: (-d["year"], d["name"]))
    return out


def get_deck(deck_id: str) -> dict | None:
    """A deck with its agent file's strategy and theme applied."""
    from . import agent
    d = _get_deck(deck_id)
    return agent.overlay(d) if d else None


def _get_deck(deck_id: str) -> dict | None:
    if deck_id.startswith("precon:"):
        if deck_id in _precon_cache:
            return _precon_cache[deck_id]
        stem = deck_id[7:]
        for f in _precon_files():
            if f.stem == stem:
                d = parse_text(f.read_text("utf-8", "replace"))
                m = re.match(r"^(.*?)\s*\[(\w+)\]\s*\[(\d{4})\]$", stem)
                d.update(id=deck_id, name=m.group(1) if m else stem, precon=True, theme="", source="precon")
                _precon_cache[deck_id] = d
                return d
        return None
    p = config.DECKS_DIR / f"{Path(deck_id).name}.json"
    if not p.exists():
        return None
    return json.loads(p.read_text("utf-8"))


def list_decks() -> list[dict]:
    from . import agent
    known = agent.known()
    out = []
    for p in config.DECKS_DIR.glob("*.json"):
        try:
            d = json.loads(p.read_text("utf-8"))
            out.append({"id": d["id"], "name": d["name"], "commanders": d.get("commanders", []),
                        "count": sum(c["qty"] for c in d["cards"]),
                        "theme": known.get(agent._slug(d["id"]), {}).get("theme", d.get("theme", "")),
                        "strategy": known.get(agent._slug(d["id"]), {}).get("strategy", d.get("strategy", "")),
                        "created": d.get("created", 0)})
        except Exception:
            continue
    out.sort(key=lambda d: -d["created"])
    return out


def resolve(deck: dict) -> dict:
    """Attach card data. Returns {deck, entries:[{name, qty, card, commander}], missing:[names]}."""
    names = [c["name"] for c in deck["cards"]]
    found, missing = cards.lookup(names)
    cmd = {cards.norm(n) for n in deck.get("commanders", [])}
    entries = []
    for c in deck["cards"]:
        card = found.get(c["name"])
        if not card:
            continue
        is_cmd = cards.norm(c["name"]) in cmd or cards.norm(card["name"]) in cmd or cards.norm(card["front"]) in cmd
        entries.append({"name": card["name"], "qty": c["qty"], "card": card, "commander": is_cmd})
    return {"deck": deck, "entries": entries, "missing": missing}
