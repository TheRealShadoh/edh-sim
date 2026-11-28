"""Card database.

Primary source: Forge's card scripts (res/cardsfolder/cardsfolder.zip), which work fully
offline and tell us exactly which cards the Forge engine can play.
Fallback source: Scryfall's /cards/collection API (used when Forge is not installed, or for
cards Forge does not know), cached on disk.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import zipfile
from pathlib import Path

from . import config

COLORS = "WUBRG"
CARD_TYPES = ["Land", "Creature", "Artifact", "Enchantment", "Planeswalker", "Battle", "Instant", "Sorcery"]
SUPERTYPES = {"Legendary", "Basic", "Snow", "World", "Ongoing", "Token"}
BASIC_LAND_COLORS = {"Plains": "W", "Island": "U", "Swamp": "B", "Mountain": "R", "Forest": "G"}

_lock = threading.Lock()
_forge_index: dict[str, dict] | None = None
_scry_cache: dict[str, dict] | None = None


def norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("’", "'").replace("`", "'")
    return re.sub(r"\s+", " ", s).strip().lower()


# ---------------------------------------------------------------- mana cost helpers
def _forge_cost_to_symbols(cost: str) -> list[str]:
    cost = cost.strip()
    if not cost or cost.lower() == "no cost":
        return []
    out = []
    for tok in cost.split():
        if tok.isdigit():
            out.append(tok)
        elif tok == "X":
            out.append("X")
        elif len(tok) == 1:
            out.append(tok)
        elif len(tok) == 2 and tok[0] in COLORS + "C2" and tok[1] in COLORS + "P":
            out.append(f"{tok[0]}/{tok[1]}")
        elif len(tok) == 2 and tok[0] == "P" and tok[1] in COLORS:
            out.append(f"{tok[1]}/P")
        elif len(tok) == 3 and "P" in tok:  # hybrid phyrexian e.g. GUP
            out.append("/".join(tok))
        else:
            out.append(tok)
    return out


def symbols_to_cmc(symbols: list[str]) -> float:
    total = 0.0
    for s in symbols:
        if s.isdigit():
            total += int(s)
        elif s == "X":
            continue
        elif s.startswith("2/"):
            total += 2
        elif s == "S" or s:
            total += 1
    return total


def symbols_to_pips(symbols: list[str]) -> dict[str, float]:
    pips: dict[str, float] = {}
    for s in symbols:
        cols = [c for c in s.split("/") if c in COLORS]
        if not cols:
            continue
        for c in cols:
            pips[c] = pips.get(c, 0) + 1.0 / len(cols)
    return pips


def _colors_in_text(text: str) -> set[str]:
    found = set()
    for sym in re.findall(r"\{([^}]+)\}", text or ""):
        for part in sym.split("/"):
            if part in COLORS:
                found.add(part)
    return found


def _split_types(types: str) -> tuple[list[str], list[str], list[str]]:
    words = types.replace("—", " ").replace(" - ", " ").split()
    supers = [w for w in words if w in SUPERTYPES]
    main = [w for w in words if w in CARD_TYPES or w in ("Kindred", "Tribal")]
    subs = [w for w in words if w not in supers and w not in main]
    return supers, main, subs


def _finish(card: dict) -> dict:
    """Derive fields shared by both sources."""
    supers, main, subs = _split_types(card["type_line"])
    card["supertypes"], card["types"], card["subtypes"] = supers, main, subs
    card["is_land"] = "Land" in main and not ("Creature" in main and card["cmc"] > 0)
    card["pips"] = symbols_to_pips(card["cost"])
    if "identity" not in card:
        ident = set()
        for s in card["cost"] + card.get("back_cost", []):
            ident |= {c for c in s.split("/") if c in COLORS}
        ident |= _colors_in_text(card["oracle"])
        # reminder text does not count for identity; strip parentheses first
        ident_text = re.sub(r"\([^)]*\)", "", card["oracle"])
        ident = {c for c in ident if c in _colors_in_text(ident_text)} | {
            c for s in card["cost"] + card.get("back_cost", []) for c in s.split("/") if c in COLORS
        }
        for sub in subs:
            if sub in BASIC_LAND_COLORS and "Land" in main:
                ident.add(BASIC_LAND_COLORS[sub])
        ident |= set(card.pop("_colors_override", []))
        card["identity"] = [c for c in COLORS if c in ident]
    card.pop("back_cost", None)
    return card


# ---------------------------------------------------------------- Forge source
def _parse_forge_script(text: str) -> dict | None:
    faces = re.split(r"\n\s*ALTERNATE\s*\n", text.replace("\r", ""))
    parsed = []
    for face in faces:
        d = {"keywords": [], "apis": []}
        for line in face.split("\n"):
            if ":" not in line:
                continue
            key, _, val = line.partition(":")
            if key == "Name":
                d["name"] = val.strip()
            elif key == "ManaCost":
                d["cost"] = _forge_cost_to_symbols(val)
            elif key == "Types":
                d["types"] = val.strip()
            elif key == "PT":
                d["pt"] = val.strip()
            elif key == "Loyalty":
                d["loyalty"] = val.strip()
            elif key == "K":
                d["keywords"].append(val.split(":")[0].strip())
            elif key == "Oracle":
                d["oracle"] = val.strip().replace("\\n", "\n")
            elif key == "Colors":
                d["colors"] = val.strip()
            elif key == "AlternateMode":
                d["altmode"] = val.strip()
            elif key == "AI" and "RemoveDeck:All" in val:
                d["ai_remove"] = val.strip()
            if key in ("A", "T", "S", "R", "SVar"):
                d["apis"] += re.findall(r"(?:AB|SP|DB)\$ (\w+)", val)
        if "name" in d:
            parsed.append(d)
    if not parsed:
        return None
    front = parsed[0]
    back = parsed[1] if len(parsed) > 1 else None
    altmode = front.get("altmode", "")
    oracle = front.get("oracle", "")
    cost = front.get("cost", [])
    name = front["name"]
    type_line = front.get("types", "")
    back_cost = back.get("cost", []) if back else []
    if back and altmode == "Split":
        name = f"{front['name']} // {back['name']}"
        cost = cost + back_cost
        oracle = oracle + "\n//\n" + back.get("oracle", "")
    elif back:
        oracle = oracle + "\n//\n" + back.get("oracle", "")
    color_map = {"white": "W", "blue": "U", "black": "B", "red": "R", "green": "G"}
    override = []
    for f in parsed:
        for c in (f.get("colors") or "").split(","):
            if c.strip().lower() in color_map:
                override.append(color_map[c.strip().lower()])
    power = None
    if front.get("pt"):
        p = front["pt"].split("/")[0]
        power = int(p) if p.lstrip("-").isdigit() else 0
    card = {
        "name": name,
        "front": front["name"],
        "back": back["name"] if back else None,
        "cost": cost,
        "back_cost": back_cost,
        "cmc": symbols_to_cmc(cost),
        "type_line": type_line,
        "oracle": oracle,
        "pt": front.get("pt"),
        "power": power,
        "keywords": front.get("keywords", []),
        "source": "forge",
        "forge": True,
        "ai_weak": bool(front.get("ai_remove")),
        # modal double-faced card whose back is a land (Turntimber Symbiosis): a spell that can be a land drop
        "flex_land": bool(back and altmode != "Split" and "Land" in (back.get("types") or "").split()
                          and "Land" not in type_line.split()),
        "_colors_override": override,
    }
    return _finish(card)


def _load_forge_index() -> dict[str, dict]:
    global _forge_index
    if _forge_index is not None:
        return _forge_index
    with _lock:
        if _forge_index is not None:
            return _forge_index
        idx: dict[str, dict] = {}
        zpath = config.forge_cards_zip()
        cache = config.DATA_DIR / "forge_cards.json"
        if zpath and zpath.exists():
            stamp = f"v2-{zpath.stat().st_size}-{int(zpath.stat().st_mtime)}"
            if cache.exists():
                try:
                    blob = json.loads(cache.read_text("utf-8"))
                    if blob.get("stamp") == stamp:
                        idx = blob["cards"]
                except Exception:
                    idx = {}
            if not idx:
                with zipfile.ZipFile(zpath) as z:
                    for info in z.infolist():
                        if not info.filename.endswith(".txt"):
                            continue
                        try:
                            card = _parse_forge_script(z.read(info).decode("utf-8", "replace"))
                        except Exception:
                            card = None
                        if not card:
                            continue
                        idx[norm(card["name"])] = card
                try:
                    cache.write_text(json.dumps({"stamp": stamp, "cards": idx}), "utf-8")
                except Exception:
                    pass
        # secondary keys: front-face names and "front // back"
        extra = {}
        for card in idx.values():
            extra.setdefault(norm(card["front"]), card)
            if card.get("back"):
                extra.setdefault(norm(f"{card['front']} // {card['back']}"), card)
        for k, v in extra.items():
            idx.setdefault(k, v)
        _forge_index = idx
        return idx


def forge_card_count() -> int:
    return len({c["name"] for c in _load_forge_index().values()})


def all_forge_cards() -> list[dict]:
    seen, out = set(), []
    for c in _load_forge_index().values():
        if c["name"] not in seen:
            seen.add(c["name"])
            out.append(c)
    return out


# ---------------------------------------------------------------- Scryfall source
def _scry_cache_load() -> dict[str, dict]:
    global _scry_cache
    if _scry_cache is None:
        p = config.DATA_DIR / "scryfall_cards.json"
        try:
            _scry_cache = json.loads(p.read_text("utf-8")) if p.exists() else {}
        except Exception:
            _scry_cache = {}
    return _scry_cache


def _scry_cache_save():
    try:
        (config.DATA_DIR / "scryfall_cards.json").write_text(json.dumps(_scry_cache), "utf-8")
    except Exception:
        pass


def from_scryfall(obj: dict) -> dict:
    faces = obj.get("card_faces") or []
    front = faces[0] if faces else obj
    mana_cost = obj.get("mana_cost") or front.get("mana_cost") or ""
    cost = re.findall(r"\{([^}]+)\}", mana_cost.split("//")[0] if "//" in mana_cost and obj.get("layout") != "split" else mana_cost)
    oracle = obj.get("oracle_text")
    if oracle is None:
        oracle = "\n//\n".join(f.get("oracle_text", "") for f in faces)
    type_line = (obj.get("type_line") or front.get("type_line") or "").split(" // ")[0]
    p = obj.get("power") or front.get("power")
    power = int(p) if p and str(p).lstrip("-").isdigit() else (0 if p else None)
    card = {
        "name": obj["name"] if obj.get("layout") == "split" else front.get("name", obj["name"]),
        "front": front.get("name", obj["name"]),
        "back": faces[1]["name"] if len(faces) > 1 else None,
        "cost": cost,
        "cmc": float(obj.get("cmc", symbols_to_cmc(cost))),
        "type_line": type_line.replace("—", "").replace("  ", " "),
        "oracle": oracle or "",
        "pt": f"{p}/{obj.get('toughness') or front.get('toughness')}" if p else None,
        "power": power,
        "keywords": obj.get("keywords", []),
        "identity": [c for c in COLORS if c in (obj.get("color_identity") or [])],
        "source": "scryfall",
        "flex_land": len(faces) > 1 and obj.get("layout") == "modal_dfc" and "Land" in (faces[1].get("type_line") or "")
                     and "Land" not in (front.get("type_line") or ""),
        "forge": False,
        "ai_weak": False,
        "edhrec_rank": obj.get("edhrec_rank"),
        "usd": (obj.get("prices") or {}).get("usd"),
    }
    return _finish(card)


def _fetch_scryfall(names: list[str]) -> dict[str, dict]:
    import requests

    found: dict[str, dict] = {}
    for i in range(0, len(names), 75):
        chunk = names[i : i + 75]
        try:
            r = requests.post(
                "https://api.scryfall.com/cards/collection",
                json={"identifiers": [{"name": n.split(" // ")[0]} for n in chunk]},
                headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"},
                timeout=20,
            )
            r.raise_for_status()
            for obj in r.json().get("data", []):
                card = from_scryfall(obj)
                found[norm(card["name"])] = card
                found.setdefault(norm(card["front"]), card)
                found.setdefault(norm(obj["name"]), card)
        except Exception:
            break
        time.sleep(0.12)
    return found


# ---------------------------------------------------------------- public lookup
def lookup(names: list[str], allow_network: bool = True) -> tuple[dict[str, dict], list[str]]:
    """Resolve card names. Returns ({original name: card}, [names not found])."""
    idx = _load_forge_index()
    cache = _scry_cache_load()
    out: dict[str, dict] = {}
    pending: list[str] = []
    for n in names:
        k = norm(n)
        card = idx.get(k) or idx.get(norm(n.split(" // ")[0])) or cache.get(k) or cache.get(norm(n.split(" // ")[0]))
        if card:
            out[n] = card
        else:
            pending.append(n)
    missing: list[str] = []
    if pending and allow_network and config.ALLOW_NETWORK:
        fetched = _fetch_scryfall(pending)
        if fetched:
            with _lock:
                cache.update(fetched)
                _scry_cache_save()
        for n in pending:
            card = fetched.get(norm(n)) or fetched.get(norm(n.split(" // ")[0]))
            if card:
                out[n] = card
            else:
                missing.append(n)
    else:
        missing = pending
    return out, missing


def in_forge(name: str) -> bool:
    idx = _load_forge_index()
    return norm(name) in idx or norm(name.split(" // ")[0]) in idx


def forge_name(name: str) -> str | None:
    idx = _load_forge_index()
    c = idx.get(norm(name)) or idx.get(norm(name.split(" // ")[0]))
    return c["name"] if c else None
