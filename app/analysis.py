"""Card role classification, deck statistics, insights and rule-based recommendations."""
from __future__ import annotations

import math
import re
from functools import lru_cache

from . import cards, config

NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "x": 3}
PERMANENT = {"Creature", "Artifact", "Enchantment", "Planeswalker", "Battle", "Land"}
# Widely used 100-card Commander deckbuilding ranges (the "template" most guides converge on).
BENCH = {
    "lands": (35, 38), "ramp": (9, 13), "draw": (9, 13), "removal": (6, 10), "wipe": (2, 4),
}
ROLE_LABEL = {"lands": "Lands", "ramp": "Ramp", "draw": "Card draw", "removal": "Targeted removal",
              "wipe": "Board wipes", "counter": "Counterspells", "tutor": "Tutors", "protection": "Protection",
              "recursion": "Recursion", "tokens": "Token makers", "wincon": "Win conditions / finishers",
              "threat": "Creature threats"}

R_REMOVAL = re.compile(
    r"(destroy|exile) (up to \w+ )?(other |another )?target ((?!player|spell|card|land\b)[\w-]+ )*?"
    r"(creature|permanent|artifact|enchantment|planeswalker|battle)s?(?! you control)(?! card)"
    r"|deals? (\d+|x|that much) damage to (any target|(up to \w+ )?(other |another )?target (attacking |blocking )?(creature|planeswalker|permanent))"
    r"|target creature (an opponent controls )?gets -(\d+|x)/-"
    r"|fights? (up to \w+ )?(other |another )?target"
    r"|target (opponent|player) sacrifices (a|an|\w+) (creature|nonland permanent|permanent)"
    r"|return (up to \w+ )?(other |another )?target (nonland permanent|creature|permanent|artifact|enchantment)[^.]{0,40}to (its|their) owners?'s? hand"
    r"|gain control of target (creature|permanent|artifact|nonland permanent)")
R_WIPE = re.compile(
    r"(destroy|exile) all (?!cards)(?!spells)(?!graveyards)|(destroy|exile) each (creature|nonland|permanent|artifact)"
    r"|each (player|opponent) sacrifices (all|\w+) (creatures|permanents|nonland)"
    r"|all (other )?creatures get -(\d+|x)/-|creatures your opponents control get -([2-9]|x)/-"
    r"|deals? (\d+|x) damage to each (other )?(creature|nonflying creature|creature and each)"
    r"|return all (creatures|nonland permanents|permanents)[^.]{0,30}to their owners' hands")
R_COUNTER = re.compile(r"counter target (\w+ )*(spell|ability)")
R_TUTOR = re.compile(r"search your library for (a|an|up to \w+|any number of|x) ([\w\s,'/-]{0,45}?)cards?\b")
R_LANDFETCH = re.compile(r"search your library for [^.]{0,70}?(land|plains|island|swamp|mountain|forest)[^.]{0,160}?onto the battlefield")
R_MANA = re.compile(r"\badds? (an additional |\{|(one|two|three|four|x) mana|an amount of|that much|mana )")
R_DRAW = re.compile(r"(?<!opponent )(?<!player )(?<!they )draws? (a card|(two|three|four|five|six|seven|x|\d+) cards|cards equal to|that many cards)")
R_IMPULSE = re.compile(r"exile the top (card|(two|three|four|x) cards) of your library[^.]*\.[^.]*you may (play|cast)")
R_TOKEN = re.compile(r"creates? (a|an|two|three|four|five|six|x|\d+) (?:tapped )?(?:(\d+)/(\d+) )?[^.]{0,70}?tokens?")
R_RECUR = re.compile(r"return [^.]{0,70}from (your|a|any) graveyard to (your hand|the battlefield)|put [^.]{0,60}from (a|your|any) graveyard onto the battlefield")
R_PROTECT = re.compile(r"(gains?|have|has|gain) (hexproof|indestructible|protection from|shroud)|phases? out")
R_WINCON = re.compile(r"you win the game|loses the game|take an extra turn|each opponent loses (\d+|x|that much) life|double (the number|your|target)|infect\b|creatures you control (get \+[2-9x]|gain trample)")
R_ANTHEM = re.compile(r"(other )?creatures you control get \+(\d+)/\+")
R_COSTRED = re.compile(r"spells? you cast cost [^.]{0,30}less")
R_EXTRA_LAND = re.compile(r"play (an|two|\w+) additional lands?|put (a|up to \w+) land cards? from your hand onto the battlefield")
EVASION_KW = {"flying", "menace", "trample", "fear", "intimidate", "shadow", "horsemanship", "skulk"}


def _count_first_mana(oracle: str) -> int:
    m = re.search(r"adds? ((?:\{[^}]+\})+)", oracle)
    if m:
        return len(re.findall(r"\{", m.group(1)))
    m = re.search(r"adds? (one|two|three|four) mana", oracle)
    if m:
        return NUM[m.group(1)]
    return 1


@lru_cache(maxsize=60000)
def _classify_cached(name: str, type_line: str, oracle: str, cmc: float, power, kw: tuple) -> dict:
    if " // " not in name:
        oracle = oracle.split("\n//\n")[0]
    o = oracle.lower()
    o_noremind = re.sub(r"\([^)]*\)", "", o)
    types = set(type_line.split())
    is_land = "Land" in types and not ("Creature" in types and cmc > 0)
    is_perm = bool(types & PERMANENT)
    kws = {k.lower() for k in kw} | set(re.findall(r"\b(flying|menace|trample|haste|deathtouch|lifelink|double strike|vigilance|infect)\b", o_noremind))
    roles: set[str] = set()
    f = {"ramp_mana": 0, "draw_n": 0, "draw_engine": False, "tokens": None, "token_engine": False,
         "anthem": 0, "etb_tapped": False, "land_colors": "", "any_color": False, "one_sided": False}
    repeat = bool(re.search(r"whenever|at the beginning of|\{t\}", o_noremind)) and is_perm

    if is_land:
        cols = cards._colors_in_text(oracle)
        for sub, c in cards.BASIC_LAND_COLORS.items():
            if sub in types:
                cols.add(c)
        f["land_colors"] = "".join(c for c in cards.COLORS if c in cols)
        f["any_color"] = bool(re.search(r"mana of any (one )?(color|type)|any color in your commander", o))
        f["etb_tapped"] = bool(re.search(r"enters (the battlefield )?tapped", o)) and "unless" not in o and "you may" not in o
        if re.search(r"\{c\}\{c\}|adds? (two|three) mana", o):
            f["ramp_mana"] = 1
        roles.add("land")
    else:
        if R_LANDFETCH.search(o) or R_EXTRA_LAND.search(o):
            roles.add("ramp"); f["ramp_mana"] = 1
        elif R_MANA.search(o_noremind) and "Instant" not in types and "Sorcery" not in types:
            roles.add("ramp"); f["ramp_mana"] = min(3, _count_first_mana(o_noremind))
        elif re.search(r"creates? [^.]{0,60}treasure", o) and repeat:
            roles.add("ramp"); f["ramp_mana"] = 1
        elif R_COSTRED.search(o):
            roles.add("ramp"); f["ramp_mana"] = 1
        elif R_MANA.search(o_noremind):
            roles.add("ritual")

        m = R_DRAW.search(o_noremind)
        if m:
            word = (m.group(2) or "a")
            n = int(word) if word.isdigit() else NUM.get(word, 2)
            if "cards equal" in m.group(0) or "that many" in m.group(0):
                n = 3
            f["draw_n"] = n
            f["draw_engine"] = repeat
            roles.add("draw" if (n >= 2 or repeat) else "cantrip")
        elif R_IMPULSE.search(o_noremind):
            f["draw_n"] = 2; f["draw_engine"] = repeat; roles.add("draw")

        if R_WIPE.search(o_noremind):
            roles.add("wipe")
            f["one_sided"] = bool(re.search(r"your opponents control|you don't control", o_noremind))
        elif R_REMOVAL.search(o_noremind):
            roles.add("removal")
        if R_COUNTER.search(o_noremind):
            roles.add("counter")
        m = R_TUTOR.search(o_noremind)
        if m and not ("land" in m.group(2) and "nonland" not in m.group(2)) and not re.search(r"plains|island|swamp|mountain|forest", m.group(2)):
            roles.add("tutor")
        if R_RECUR.search(o_noremind):
            roles.add("recursion")
        if R_PROTECT.search(o_noremind):
            roles.add("protection")
        m = R_TOKEN.search(o_noremind)
        if m and "treasure" not in m.group(0) and "clue" not in m.group(0) and "food" not in m.group(0):
            word = m.group(1)
            n = int(word) if word.isdigit() else NUM.get(word, 1)
            f["tokens"] = (n, int(m.group(2)) if m.group(2) else 1)
            f["token_engine"] = repeat
            roles.add("tokens")
        m = R_ANTHEM.search(o_noremind)
        if m:
            f["anthem"] = int(m.group(2)); roles.add("wincon")
        if R_WINCON.search(o_noremind):
            roles.add("wincon")
        if "Creature" in types and (power or 0) >= 4 or "Planeswalker" in types:
            roles.add("threat")
    f.update(roles=sorted(roles), is_land=is_land, is_perm=is_perm,
             evasive=bool(kws & EVASION_KW) or "can't be blocked" in o_noremind,
             haste="haste" in kws, double_strike="double strike" in kws, lifelink="lifelink" in kws,
             deathtouch="deathtouch" in kws)
    return f


def classify(card: dict) -> dict:
    return _classify_cached(card["name"], card["type_line"], card["oracle"], card["cmc"], card.get("power"),
                            tuple(card.get("keywords", [])))


# ---------------------------------------------------------------- themes
THEME_SYNONYMS = {
    "token": r"token", "counter": r"\bcounters?\b(?! target)|proliferate", "lifegain": r"gains? [^.]{0,12}life|lifelink",
    "life": r"gains? [^.]{0,12}life|lifelink", "artifact": r"artifact", "enchantment": r"enchantment|aura|constellation",
    "enchantress": r"enchantment|aura|constellation", "graveyard": r"graveyard|mill|dies", "reanimator": r"graveyard|reanimate",
    "reanimation": r"graveyard", "mill": r"mill|library into [^.]{0,20}graveyard", "spellslinger": r"instant|sorcery|noncreature spell",
    "spell": r"instant|sorcery|noncreature spell", "voltron": r"equip|aura|attach|equipment", "equipment": r"equip",
    "aristocrat": r"sacrifice|dies", "sacrifice": r"sacrifice|dies", "landfall": r"landfall|land enters|additional land",
    "land": r"landfall|land enters|additional land|land card", "blink": r"exile [^.]{0,40}return|enters", "flicker": r"exile [^.]{0,40}return|enters",
    "storm": r"storm|instant|sorcery", "wheel": r"discards? (their|your) hand|each player draws", "discard": r"discard",
    "stax": r"can't|doesn't untap|costs? [^.]{0,12}more", "burn": r"deals? [^.]{0,12}damage", "treasure": r"treasure",
    "dragon": r"dragon", "superfriend": r"planeswalker|loyalty|proliferate", "planeswalker": r"planeswalker|loyalty",
    "energy": r"\{e\}|energy", "infect": r"infect|poison|toxic|proliferate", "poison": r"infect|poison|toxic|proliferate",
    "vehicle": r"vehicle|crew", "tribal": r"", "typal": r"", "theft": r"gain control", "control": r"counter target|destroy|exile",
    "draw": r"draw", "combat": r"attack|combat", "attack": r"attack|combat", "go-wide": r"token|creatures you control", "wide": r"token|creatures you control",
    "lifedrain": r"loses? [^.]{0,12}life|gains? [^.]{0,12}life", "drain": r"loses? [^.]{0,12}life",
}
STOP = {"the", "a", "an", "and", "or", "of", "with", "deck", "theme", "themed", "matters", "based", "style", "build", "my", "to", "on", "in", "for", "+1/+1"}


def theme_regex(theme: str) -> re.Pattern | None:
    if not theme or not theme.strip():
        return None
    parts = []
    if "+1/+1" in theme:
        parts.append(THEME_SYNONYMS["counter"])
    for tok in re.split(r"[\s,;/]+", theme.lower()):
        tok = tok.strip(".!?()")
        if not tok or tok in STOP:
            continue
        sing = tok[:-1] if tok.endswith("s") and len(tok) > 3 else tok
        if sing.endswith("ie"):
            sing = sing[:-2] + "y"
        if sing in THEME_SYNONYMS or tok in THEME_SYNONYMS:
            pat = THEME_SYNONYMS.get(sing, THEME_SYNONYMS.get(tok))
            if pat:
                parts.append(pat)
        else:
            parts.append(re.escape(sing))
            if sing.endswith("f"):          # elf -> elves, wolf -> wolves
                parts.append(re.escape(sing[:-1]) + "ves")
    return re.compile("|".join(parts)) if parts else None


def on_theme(card: dict, rx: re.Pattern | None) -> bool:
    return bool(rx and rx.search((card["type_line"] + "\n" + card["oracle"]).lower()))


# ---------------------------------------------------------------- statistics
def _hyper(pop: int, succ: int, draws: int, k: int) -> float:
    if k < 0 or k > succ or draws - k > pop - succ or draws > pop:
        return 0.0
    return math.comb(succ, k) * math.comb(pop - succ, draws - k) / math.comb(pop, draws)


def deck_stats(resolved: dict, theme: str = "") -> dict:
    entries = resolved["entries"]
    rx = theme_regex(theme)
    listed = sum(c.get("qty", 1) for c in resolved.get("deck", {}).get("cards", [])) or sum(e["qty"] for e in entries)
    total = listed                     # count the list as written, even if a name wasn't recognised
    cmd_entries = [e for e in entries if e["commander"]]
    identity = sorted({c for e in cmd_entries for c in e["card"]["identity"]}, key=cards.COLORS.index)
    library = [e for e in entries if not e["commander"]]
    lib_size = sum(e["qty"] for e in library)

    curve = {str(i): {"creature": 0, "other": 0} for i in range(8)}
    types = {t: 0 for t in cards.CARD_TYPES}
    pips = {c: 0.0 for c in cards.COLORS}
    sources = {c: 0 for c in cards.COLORS + "C"}
    roles: dict[str, list[str]] = {k: [] for k in ROLE_LABEL}
    role_counts = {k: 0 for k in ROLE_LABEL}
    lands = nonland = flex = 0
    flex_names = []
    cmc_sum = 0.0
    tapped_lands = basics = 0
    theme_cards, off_identity, not_in_forge, ai_weak, dupes = [], [], [], [], []
    card_rows = []
    for e in entries:
        c, q = e["card"], e["qty"]
        f = classify(c)
        main_type = next((t for t in cards.CARD_TYPES if t in c["types"]), "Other")
        if f["is_land"]:
            main_type = "Land"
        types[main_type] = types.get(main_type, 0) + q
        is_theme = on_theme(c, rx)
        if is_theme and not f["is_land"]:
            theme_cards.append(c["name"])
        if identity and any(col not in identity for col in c["identity"]):
            off_identity.append(c["name"])
        if not c.get("forge"):
            not_in_forge.append(c["name"])
        if c.get("ai_weak"):
            ai_weak.append(c["name"])
        if q > 1 and "Basic" not in c["supertypes"] and "any number of cards named" not in c["oracle"].lower():
            dupes.append(c["name"])
        if f["is_land"]:
            lands += q
            roles["lands"].append(c["name"]); role_counts["lands"] += q
            if "Basic" in c["supertypes"]:
                basics += q
            if f["etb_tapped"]:
                tapped_lands += q
            cols = cards.COLORS if f["any_color"] else f["land_colors"]
            for col in cols:
                if not identity or col in identity:
                    sources[col] += q
            if not cols:
                sources["C"] += q
        else:
            if c.get("flex_land"):
                # spell on the front, land on the back: it can be the land drop when one is needed
                flex += q
                flex_names.append(c["name"])
                roles["lands"].append(c["name"])
                role_counts["lands"] += q
                for col in c["identity"]:
                    if not identity or col in identity:
                        sources[col] += q
            nonland += q
            cmc_sum += c["cmc"] * q
            b = str(int(min(7, c["cmc"])))
            curve[b]["creature" if "Creature" in c["types"] else "other"] += q
            for col, n in c["pips"].items():
                pips[col] += n * q
            for r in f["roles"]:
                if r in roles:
                    roles[r].append(c["name"]); role_counts[r] += q
        card_rows.append({"name": c["name"], "qty": q, "cmc": c["cmc"], "type": main_type, "cost": c["cost"],
                          "roles": [r for r in f["roles"] if r != "land"] + (["also a land"] if c.get("flex_land") else []), "commander": e["commander"],
                          "theme": is_theme, "forge": bool(c.get("forge")), "ai_weak": bool(c.get("ai_weak")),
                          "identity": c["identity"]})

    # opening hand / land-drop maths on the 99 (commander lives in the command zone)
    lib_lands = sum(e["qty"] for e in library if classify(e["card"])["is_land"] or e["card"].get("flex_land"))
    lib_ramp = sum(e["qty"] for e in library if "ramp" in classify(e["card"])["roles"] and e["card"]["cmc"] <= 2)
    hand = {str(k): round(_hyper(lib_size, lib_lands, 7, k), 4) for k in range(8)} if lib_size >= 7 else {}
    keepable = sum(v for k, v in hand.items() if 2 <= int(k) <= 4)

    def p_at_least(succ, draws, k):
        return sum(_hyper(lib_size, succ, draws, i) for i in range(k, min(succ, draws) + 1)) if lib_size >= draws else 0.0
    odds = {
        "keepable_7": round(keepable, 4),
        "land_drop_t3": round(p_at_least(lib_lands, 10, 3), 4),
        "land_drop_t4": round(p_at_least(lib_lands, 11, 4), 4),
        "land_drop_t5": round(p_at_least(lib_lands, 12, 5), 4),
        "early_ramp_t2": round(p_at_least(lib_ramp, 9, 1), 4),
        "expected_lands_t5": round(12 * lib_lands / lib_size, 2) if lib_size else 0,
    }
    pip_total = sum(pips.values()) or 1
    src_total = sum(sources[c] for c in cards.COLORS) or 1
    color_balance = {c: {"pips": round(pips[c], 1), "pip_share": round(pips[c] / pip_total, 3),
                         "sources": sources[c], "source_share": round(sources[c] / src_total, 3)}
                     for c in cards.COLORS if pips[c] or sources[c]}
    issues = []
    if total != 100:
        issues.append(f"Deck has {total} cards; Commander decks are exactly 100 including the commander.")
    if not cmd_entries:
        issues.append("No commander is set for this deck.")
    if off_identity:
        issues.append(f"{len(off_identity)} card(s) fall outside the commander's colour identity: " + ", ".join(off_identity[:8]))
    if dupes:
        issues.append("Singleton violations: " + ", ".join(dupes[:8]))
    if resolved["missing"]:
        issues.append(f"{len(resolved['missing'])} card name(s) were not recognised: " + ", ".join(resolved["missing"][:8]))
    return {
        "total": total, "lands": lands, "flex_lands": flex, "flex_land_names": sorted(flex_names),
        "nonland": nonland, "basics": basics, "tapped_lands": tapped_lands,
        "avg_cmc": round(cmc_sum / nonland, 2) if nonland else 0,
        "avg_cmc_with_lands": round(cmc_sum / total, 2) if total else 0,
        "curve": curve, "types": {k: v for k, v in types.items() if v}, "identity": identity,
        "commanders": [e["name"] for e in cmd_entries],
        "color_balance": color_balance, "colorless_sources": sources["C"],
        "roles": {k: sorted(set(v)) for k, v in roles.items() if k != "lands"},
        "role_counts": role_counts, "bench": BENCH, "role_labels": ROLE_LABEL,
        "opening_hand_lands": hand, "odds": odds,
        "theme": theme, "theme_cards": sorted(set(theme_cards)),
        "theme_share": round(len(set(theme_cards)) / max(1, nonland), 3) if rx else None,
        "issues": issues, "not_in_forge": not_in_forge, "ai_weak": ai_weak, "missing": resolved["missing"],
        "cards": sorted(card_rows, key=lambda r: (r["type"] == "Land", r["cmc"], r["name"])),
    }


# ---------------------------------------------------------------- insights
def insights(stats: dict, sim: dict | None) -> dict:
    S, W = [], []
    rc = stats["role_counts"]
    for key in ("lands", "ramp", "draw", "removal", "wipe"):
        lo, hi = BENCH[key]
        n, label = rc[key], ROLE_LABEL[key]
        if n < lo:
            W.append({"title": f"Light on {label.lower()}", "detail": f"{n} in the deck" + (f" (counting {stats['flex_lands']} spell/land cards as lands)" if key == "lands" and stats.get("flex_lands") else "") + f"; most Commander lists run {lo}-{hi}."})
        elif n > hi + (2 if key != "lands" else 1):
            if key == "lands":
                W.append({"title": "Heavy on lands", "detail": f"{n} lands" + (f" (counting {stats['flex_lands']} spell/land cards)" if stats.get("flex_lands") else "") + f"; {lo}-{hi} is typical, so some draws will flood."})
            else:
                S.append({"title": f"Deep {label.lower()} suite", "detail": f"{n} cards, above the usual {lo}-{hi}."})
        else:
            S.append({"title": f"Healthy {label.lower()} count", "detail": f"{n}" + (f" ({stats['lands']} lands plus {stats['flex_lands']} spell/land cards)" if key == "lands" and stats.get("flex_lands") else "") + f", inside the usual {lo}-{hi} range."})
    if stats["avg_cmc"] >= 3.6:
        W.append({"title": "Top-heavy curve", "detail": f"Average mana value of nonland cards is {stats['avg_cmc']}; above about 3.5 the deck tends to stumble early."})
    elif stats["avg_cmc"] and stats["avg_cmc"] <= 2.9:
        S.append({"title": "Lean curve", "detail": f"Average mana value {stats['avg_cmc']} lets the deck double-spell early."})
    if stats["lands"] and stats["tapped_lands"] / stats["lands"] > 0.3:
        W.append({"title": "Slow mana base", "detail": f"{stats['tapped_lands']} of {stats['lands']} lands always enter tapped."})
    for col, b in stats["color_balance"].items():
        if b["pip_share"] > 0.15 and b["source_share"] + 0.1 < b["pip_share"]:
            W.append({"title": f"{col} sources lag behind {col} costs",
                      "detail": f"{col} is {round(b['pip_share']*100)}% of coloured pips but only {round(b['source_share']*100)}% of coloured land sources ({b['sources']} lands)."})
    od = stats["odds"]
    if od.get("keepable_7") and od["keepable_7"] < 0.72:
        W.append({"title": "Opening hands are shaky", "detail": f"Only {round(od['keepable_7']*100)}% of seven-card hands have 2-4 lands."})
    if rc["wincon"] + rc["threat"] < 8:
        W.append({"title": "Few ways to close a game", "detail": f"Only {rc['wincon']} finisher effects and {rc['threat']} big threats were detected."})
    if rc["protection"] + rc["counter"] >= 6:
        S.append({"title": "Good protection for key pieces", "detail": f"{rc['protection']} protection effects and {rc['counter']} counterspells."})
    if stats.get("theme_share") is not None:
        pct = round(stats["theme_share"] * 100)
        (S if pct >= 30 else W).append({"title": f"Theme density {pct}%",
                                        "detail": f"{len(stats['theme_cards'])} nonland cards match \"{stats['theme']}\"." + ("" if pct >= 30 else " Themed decks usually want 30%+.")})
    if sim:
        n_players = sim.get("avg_pod_size") or 4
        fair = 1 / n_players
        wr = sim["win_rate"]
        lo, hi = sim.get("ci", [wr, wr])
        if lo > fair:
            S.append({"title": f"Wins more than its share: {round(wr*100,1)}%", "detail": f"An even pod of {round(n_players)} would give {round(fair*100)}%. 95% range {round(lo*100)}-{round(hi*100)}% over {sim['games']} games."})
        elif hi < fair:
            W.append({"title": f"Wins less than its share: {round(wr*100,1)}%", "detail": f"An even pod of {round(n_players)} would give {round(fair*100)}%. 95% range {round(lo*100)}-{round(hi*100)}% over {sim['games']} games."})
        m = sim.get("metrics", {})
        if m.get("screw_rate", 0) > 0.2:
            W.append({"title": "Misses early land drops", "detail": f"Stuck on fewer than 3 lands on its fourth turn in {round(m['screw_rate']*100)}% of games."})
        if m.get("color_screw_rate", 0) > 0.25:
            W.append({"title": "Colour-screwed often", "detail": f"Had the mana but not the colours to cast a spell in {round(m['color_screw_rate']*100)}% of games."})
        if m.get("flood_rate", 0) > 0.3:
            W.append({"title": "Floods out", "detail": f"Ran out of things to cast with lands to spare in {round(m['flood_rate']*100)}% of games."})
        if m.get("mull_rate", 0) > 0.3:
            W.append({"title": "Mulligans a lot", "detail": f"Took at least one mulligan in {round(m['mull_rate']*100)}% of games."})
        if m.get("mana_efficiency") and m["mana_efficiency"] >= 0.75:
            S.append({"title": "Uses its mana well", "detail": f"Spent {round(m['mana_efficiency']*100)}% of available mana over the first eight turns."})
        elif m.get("mana_efficiency") and m["mana_efficiency"] < 0.55:
            W.append({"title": "Leaves mana unused", "detail": f"Spent only {round(m['mana_efficiency']*100)}% of available mana over the first eight turns."})
        opp = sim.get("by_opponent", {})
        rated = [(v["wins"] / v["games"], k, v) for k, v in opp.items() if v["games"] >= max(5, sim["games"] * 0.1)]
        if rated:
            rated.sort()
            worst, best = rated[0], rated[-1]
            if worst[0] < wr - 0.05:
                W.append({"title": f"Struggles against {worst[2]['name']}", "detail": f"{round(worst[0]*100)}% win rate in the {worst[2]['games']} games it was at the table."})
            if best[0] > wr + 0.05 and best[1] != worst[1]:
                S.append({"title": f"Performs well against {best[2]['name']}", "detail": f"{round(best[0]*100)}% win rate in the {best[2]['games']} games it was at the table."})
        if sim.get("avg_win_turn") and sim.get("avg_turns") and sim["avg_win_turn"] < sim["avg_turns"] - 0.7:
            S.append({"title": "Closes quickly when it wins", "detail": f"Wins in round {sim['avg_win_turn']} on average; games overall last {sim['avg_turns']} rounds."})
    return {"strengths": S, "weaknesses": W}


# ---------------------------------------------------------------- recommendations
_precon_freq: dict[str, int] | None = None


def precon_frequency() -> dict[str, int]:
    """How many of the bundled precons contain each card: an offline 'staple' signal."""
    global _precon_freq
    if _precon_freq is None:
        from . import decks
        freq: dict[str, int] = {}
        for p in decks.list_precons():
            d = decks.get_deck(p["id"])
            for c in (d or {}).get("cards", []):
                k = cards.norm(c["name"])
                freq[k] = freq.get(k, 0) + 1
        _precon_freq = freq
    return _precon_freq


def suggest_cuts(resolved: dict, stats: dict, sim: dict | None, theme: str, combo_pieces: dict[str, str],
                 keep: set[str] | None = None) -> list[dict]:
    """`keep`: cards the deck's scan found to be part of its real plan (lock pieces and the cards that break
    parity under them in a stax deck, and the pieces of its confirmed win lines). They don't fit the generic
    ramp/draw/removal roles and their win-rate numbers come from small samples, so they are never suggested
    as cuts unless they break the owner's combo rule."""
    keep = {k for k in (keep or set()) if k not in combo_pieces}
    rx = theme_regex(theme)
    rc = stats["role_counts"]
    surplus = {k for k in ("ramp", "draw", "removal", "wipe") if rc[k] > BENCH[k][1] + 1}
    short = {k for k in ("ramp", "draw", "removal", "wipe") if rc[k] < BENCH[k][0]}
    top_heavy = stats["avg_cmc"] > 3.4
    card_stats = (sim or {}).get("cards", {})
    overall = (sim or {}).get("win_rate", 0)
    out = []
    useful = {"ramp", "draw", "removal", "wipe", "counter", "tutor", "protection", "recursion", "wincon", "tokens"}
    for e in resolved["entries"]:
        c = e["card"]
        if (c.get("front") or c["name"]) in keep or c["name"] in keep:
            continue
        f = classify(c)
        if e["commander"] or f["is_land"] or c.get("flex_land"):
            continue            # spell/land cards double as land drops, so they are not judged as spells
        score, why = 0.0, []
        roles = set(f["roles"]) & useful
        themed = on_theme(c, rx)
        if c["name"] in combo_pieces:
            score += 6; why.append(combo_pieces[c["name"]])
        if not roles and not themed and "threat" not in f["roles"]:
            score += 2; why.append("no ramp, draw, interaction or finisher role detected")
        if c["cmc"] >= 6:
            score += (1.5 if top_heavy else 1.0) + (0.6 if c["cmc"] >= 7 else 0); why.append(f"costs {int(c['cmc'])} mana" + (" in an already top-heavy deck" if top_heavy else ""))
        elif c["cmc"] == 5 and top_heavy:
            score += 0.7; why.append("5 mana in a top-heavy deck")
        if roles and roles <= surplus:
            score += 1.2; why.append("the deck already has plenty of " + "/".join(sorted(ROLE_LABEL[r].lower() for r in roles)))
        if roles & short:
            score -= 2
        if rx:
            if themed:
                score -= 2
            else:
                score += 1; why.append(f"doesn't support the \"{theme}\" theme")
        cs = card_stats.get(c["name"])
        if cs and cs.get("seen", 0) >= 15:
            if cs.get("stuck_rate", 0) > 0.5:
                score += 1.5; why.append(f"stayed uncast in hand in {round(cs['stuck_rate']*100)}% of games it was drawn")
            if "impact" in cs:
                # pooled record across every run: impact is already measured against the deck's typical card
                if cs["impact"] is not None and cs["impact"] < -0.05:
                    score += 1.2 + (0.6 if cs["impact"] < -0.12 else 0)
                    why.append(f"rated {round(-cs['impact']*100)} points below the deck's typical card over the {cs['cast']} games it was played in, all runs together")
                elif cs["impact"] is not None and cs["impact"] > 0.05:
                    score -= 1.5
            elif cs.get("cast", 0) >= 15 and cs.get("cast_wr") is not None:
                delta = cs["cast_wr"] - overall
                if delta < -0.05:
                    score += 1.2; why.append(f"win rate was {round(-delta*100)} points lower in games it was cast")
                elif delta > 0.05:
                    score -= 1.5
        if c.get("ai_weak"):
            why.append("note: Forge's AI plays this card poorly, so engine results may undersell it")
        if score >= 2 and why:
            out.append({"name": c["name"], "score": round(score, 2), "cmc": c["cmc"], "reasons": why})
    out.sort(key=lambda r: -r["score"])
    return out[:12]


ROLE_QUERIES = {
    "ramp": ["otag:ramp -t:land", '(o:"add {" or o:"search your library for a basic land") -t:land mv<=3'],
    "draw": ["otag:card-advantage -t:land", '(o:"draw two cards" or o:"draw a card" o:whenever) -t:land'],
    "removal": ["otag:removal -otag:board-wipe -t:land", '(o:"destroy target" or o:"exile target") -t:land mv<=3'],
    "wipe": ["otag:board-wipe", '(o:"destroy all creatures" or o:"exile all creatures" or o:"destroy all nonland")'],
    "wincon": ['(o:"creatures you control get +" or o:"each opponent loses" or o:"creatures you control gain trample")', '(o:"creatures you control get +")'],
    "lands": ["t:land -t:basic", "t:land -t:basic"],
}


def _scryfall_search(q: str, limit: int = 40) -> list[dict]:
    import requests

    r = requests.get("https://api.scryfall.com/cards/search", params={"q": q, "order": "edhrec", "unique": "cards"},
                     headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"}, timeout=20)
    if r.status_code == 404:
        return []
    r.raise_for_status()
    return [cards.from_scryfall(o) for o in r.json().get("data", [])[:limit]]


def _offline_candidates(role: str, identity: list[str], rx, have: set[str], limit: int) -> list[dict]:
    freq = precon_frequency()
    pool = []
    for c in cards.all_forge_cards():
        k = cards.norm(c["name"])
        n = freq.get(k, 0)
        if n < 2 or k in have or any(col not in identity for col in c["identity"]):
            continue
        f = classify(c)
        if role == "lands":
            if not f["is_land"] or "Basic" in c["supertypes"] or f["etb_tapped"]:
                continue
        elif role == "theme":
            if f["is_land"] or not on_theme(c, rx):
                continue
        elif role not in f["roles"]:
            continue
        pool.append((n + (3 if on_theme(c, rx) else 0), c))
    pool.sort(key=lambda t: -t[0])
    return [dict(c, precon_count=freq.get(cards.norm(c["name"]), 0)) for _, c in pool[:limit]]


def suggest_adds(resolved: dict, stats: dict, theme: str, blocked: dict[str, str], budget: float | None,
                 log: list[str]) -> list[dict]:
    """Suggest additions for under-filled roles (and the theme). Uses Scryfall's EDHREC-ranked
    search when online; otherwise falls back to cards that show up across many precons."""
    rx = theme_regex(theme)
    rc = stats["role_counts"]
    identity = stats["identity"]
    have = {cards.norm(e["name"]) for e in resolved["entries"]} | {cards.norm(e["card"]["front"]) for e in resolved["entries"]}
    wants: list[tuple[str, int, str]] = []
    for key in ("lands", "ramp", "draw", "removal", "wipe"):
        lo, hi = BENCH[key]
        if rc[key] < lo:
            wants.append((key, min(6, lo - rc[key] + 1), f"{ROLE_LABEL[key]}: deck has {rc[key]}, target {lo}-{hi}"))
    if rc["wincon"] + rc["threat"] < 8:
        wants.append(("wincon", 3, "More ways to close out a game"))
    if rx and (stats.get("theme_share") or 0) < 0.4:
        wants.append(("theme", 6, f"Strengthens the \"{theme}\" theme"))
    if not wants:
        wants = [("draw", 2, "Card draw upgrades (no category is short)"), ("removal", 2, "Interaction upgrades (no category is short)")]
        if rx:
            wants.append(("theme", 4, f"Strengthens the \"{theme}\" theme"))
    ident_q = "id<=" + ("".join(identity).lower() if identity else "c")
    price_q = f" usd<={budget:g}" if budget else ""
    theme_q = ""
    if rx:
        toks = [t for t in re.split(r"[\s,;/]+", theme.lower()) if t and t not in STOP][:3]
        if toks:
            theme_q = " (" + " or ".join(f'o:"{t.rstrip("s")}" or t:"{t.rstrip("s")}"' for t in toks) + ")"
    online = config.ALLOW_NETWORK
    out, used = [], set()
    for role, need, reason in wants:
        cands: list[dict] = []
        if online:
            queries = [f"f:commander {ident_q}{theme_q}{price_q} -t:land"] if role == "theme" else []
            if role != "theme":
                for base in ROLE_QUERIES[role]:
                    if theme_q and role != "lands":
                        queries.append(f"f:commander {ident_q} {base}{theme_q}{price_q}")
                    queries.append(f"f:commander {ident_q} {base}{price_q}")
            try:
                for q in queries:
                    got = _scryfall_search(q)
                    for c in got:
                        if role != "theme" and role != "lands" and role not in classify(c)["roles"] and "otag:" not in q:
                            continue
                        cands.append(c)
                    if len({c["name"] for c in cands if cards.norm(c["name"]) not in have}) >= need * 3:
                        break
            except Exception as ex:
                online = False
                log.append(f"Scryfall search unavailable ({type(ex).__name__}); using offline suggestions from precon staples.")
        if not cands:
            cands = _offline_candidates(role, identity, rx, have, need * 4)
        picked = 0
        for c in cands:
            k = cards.norm(c["name"])
            if k in have or k in used or cards.norm(c["front"]) in have:
                continue
            if c["name"] in blocked or c["front"] in blocked:
                log.append(f"Skipped {c['name']}: {blocked.get(c['name']) or blocked.get(c['front'])}")
                continue
            if any(col not in identity for col in c["identity"]):
                continue
            used.add(k)
            note = []
            if c.get("edhrec_rank"):
                note.append(f"EDHREC rank #{c['edhrec_rank']}")
            if c.get("precon_count"):
                note.append(f"in {c['precon_count']} precons")
            if c.get("usd"):
                note.append(f"${c['usd']}")
            out.append({"name": c["name"], "role": role, "reason": reason, "cmc": c["cmc"], "type": c["type_line"],
                        "theme": on_theme(c, rx), "note": ", ".join(note), "forge": cards.in_forge(c["name"])})
            picked += 1
            if picked >= need:
                break
    return out
