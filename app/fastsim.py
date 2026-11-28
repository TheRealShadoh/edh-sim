"""Fast statistical game model.

This is NOT a rules engine. Every card is reduced to what it does for a deck's game plan
(land, ramp, card draw, removal, wipe, counterspell, threat, token maker, finisher) plus its
cost, colours and power. Games play out turn by turn with real shuffling, mulligans, land
drops, colour requirements, commander tax, combat and elimination, so the numbers reflect
speed, consistency and interaction density -- not specific card synergies or combos.
"""
from __future__ import annotations

import random
from collections import Counter

from . import analysis, cards

MAX_TURNS = 30
REACTIVE = ("removal", "counter", "wipe", "protection")


def build_spec(resolved: dict, plan_levels: dict | None = None) -> dict:
    """Flatten a resolved deck into plain data the simulator (and worker processes) can use."""
    lib, cmds = [], []
    plan_levels = plan_levels or {}
    ident = [c for e in resolved["entries"] if e["commander"] for c in e["card"]["identity"]]
    for e in resolved["entries"]:
        c = e["card"]
        f = analysis.classify(c)
        roles = set(f["roles"])
        power = float(c.get("power") or 0) if "Creature" in c["types"] else 0.0
        if f["double_strike"]:
            power *= 2
        land_cols = (ident or list(cards.COLORS)) if f["any_color"] else list(f["land_colors"])
        spec = {
            "n": c["name"], "land": f["is_land"], "cmc": int(c["cmc"]),
            "pips": {k: int(v + 0.5) for k, v in c["pips"].items() if v >= 0.5},
            "creature": "Creature" in c["types"] and not f["is_land"], "power": power,
            "evasive": f["evasive"], "haste": f["haste"],
            "ramp": f["ramp_mana"] if "ramp" in roles or f["is_land"] else 0,
            "draw": f["draw_n"] if ("draw" in roles or "cantrip" in roles) else 0,
            "engine": f["draw_engine"], "removal": "removal" in roles, "wipe": "wipe" in roles,
            "one_sided": f["one_sided"], "counter": "counter" in roles, "protect": "protection" in roles,
            "tutor": "tutor" in roles or "recursion" in roles, "tokens": f["tokens"], "token_engine": f["token_engine"],
            "anthem": f["anthem"], "wincon": "wincon" in roles and not f["anthem"],
            "cols": land_cols, "tapped": f["etb_tapped"],
            "reactive": any(r in roles for r in REACTIVE) and not ("Creature" in c["types"]),
            "perm": f["is_perm"], "plan": plan_levels.get(c["name"], 0),
            "flex": bool(c.get("flex_land")) and not f["is_land"], "flex_cols": list(c["identity"]),
        }
        if spec["plan"] == 3:
            spec["wincon"] = True
        if e["commander"]:
            cmds.append(spec)
        else:
            lib.extend([spec] * e["qty"])
    return {"id": resolved["deck"].get("id"), "name": resolved["deck"].get("name"), "lib": lib, "cmds": cmds}


class _Player:
    __slots__ = ("seat", "deck", "lib", "hand", "lands", "tapped_now", "src", "rocks", "creatures", "engines",
                 "token_engines", "anthem", "life", "alive", "cmd", "burst", "mulls", "seen", "cast", "spent",
                 "avail", "lands_t4", "color_screw", "flood", "cmd_turn", "dmg", "out_turn", "killer", "max_mana", "rec", "cast_round", "keys")

    def __init__(self, seat, deck, rng):
        self.seat, self.deck = seat, deck
        self.lib = list(deck["lib"])
        rng.shuffle(self.lib)
        self.hand, self.lands, self.tapped_now, self.rocks = [], 0, 0, 0
        self.src = Counter()
        self.creatures = []            # [power, evasive, sick, spec, is_commander]
        self.engines = self.token_engines = self.anthem = 0
        self.life, self.alive, self.burst = 40, True, 0.0
        self.cmd = [[s, 0] for s in deck["cmds"]]   # [spec, tax]
        self.mulls = 0
        self.seen, self.cast = set(), set()
        self.spent = self.avail = 0
        self.lands_t4 = None
        self.color_screw = self.flood = False
        self.cmd_turn = None
        self.dmg = 0.0
        self.out_turn = None
        self.killer = None
        self.max_mana = 0
        self.rec = None
        self.cast_round = {}
        self.keys = 0

    def draw(self, n=1):
        for _ in range(n):
            if not self.lib:
                return False
            c = self.lib.pop()
            self.hand.append(c)
            self.seen.add(c["n"])
        return True

    def synergy(self):
        # with a plan engine out, each enabler on board is worth a little extra
        return sum(1 for c in self.creatures if c[3] and c[3]["plan"] == 1) if self.keys else 0

    def board_power(self):
        return sum(c[0] for c in self.creatures) + self.anthem * len(self.creatures) + self.synergy()


def _mulligan(p: _Player, rng):
    size = 7
    while True:
        p.hand = []
        p.lib = list(p.deck["lib"])
        rng.shuffle(p.lib)
        hand = [p.lib.pop() for _ in range(min(7, len(p.lib)))]
        lands = sum(1 for c in hand if c["land"] or c["flex"])
        ok = (2 <= lands <= 5) if size == 7 else (2 <= lands <= 4) if size == 6 else lands >= 1
        if ok or size <= 5:
            # London mulligan: bottom the worst cards (extra lands beyond 4, then most expensive spells)
            while len(hand) > size:
                nl = sum(1 for c in hand if c["land"])
                drop = max(hand, key=lambda c: (c["land"] and nl > 3, 0 if c["land"] else c["cmc"]))
                hand.remove(drop)
                p.lib.insert(0, drop)
            p.hand = hand
            for c in hand:
                p.seen.add(c["n"])
            return
        size -= 1
        p.mulls += 1


def _can_pay_colors(p: _Player, pips: dict) -> bool:
    src = p.src
    for col, n in pips.items():
        if src[col] < min(n, 2):
            return False
    return True


def _kill(owner: _Player, creature, players):
    if creature in owner.creatures:
        owner.creatures.remove(creature)
        if creature[4]:
            for slot in owner.cmd:
                if slot[0] is creature[3]:
                    slot[1] += 2


def _protected(p: _Player, rng) -> bool:
    for c in p.hand:
        if c["protect"] and rng.random() < 0.5:
            p.hand.remove(c)
            p.cast.add(c["n"])
            return True
    return False


def _resolve(p: _Player, spec, players, rng, is_cmd=False):
    opps = [o for o in players if o.alive and o is not p]
    if spec["cmc"] >= 5 or spec["wipe"]:
        for o in opps:
            ctr = next((c for c in o.hand if c["counter"]), None)
            if ctr and rng.random() < 0.5:
                o.hand.remove(ctr)
                o.cast.add(ctr["n"])
                if is_cmd:
                    for slot in p.cmd:
                        if slot[0] is spec:
                            slot[1] += 2
                return
    if spec["ramp"] and not spec["land"]:
        p.rocks += spec["ramp"]
    if spec["draw"]:
        p.draw(min(4, spec["draw"]))
        if spec["engine"]:
            p.engines += 1
    if spec["tutor"]:
        best = max(p.lib, key=lambda c: c["plan"], default=None)
        if best is not None and best["plan"]:
            p.lib.remove(best)          # tutors and recursion go and get the plan
            p.hand.append(best)
            p.seen.add(best["n"])
        else:
            p.draw(1)
    if spec["plan"] == 2 and spec["perm"]:
        p.keys += 1
    if spec["creature"]:
        p.creatures.append([spec["power"], spec["evasive"], not spec["haste"], spec, is_cmd])
    if spec["tokens"]:
        n, pw = spec["tokens"]
        for _ in range(min(n, 5)):
            p.creatures.append([float(pw), False, True, None, False])
        if spec["token_engine"]:
            p.token_engines += 1
    if spec["anthem"]:
        p.anthem += spec["anthem"]
    if spec["wincon"]:
        p.burst += (12 + 4 * len(p.creatures)) if spec["plan"] == 3 else (3 + 2 * len(p.creatures))
    if spec["removal"] and opps:
        target_owner = max(opps, key=lambda o: max((c[0] + (3 if c[4] else 0) for c in o.creatures), default=-1))
        if target_owner.creatures:
            victim = max(target_owner.creatures, key=lambda c: c[0] + (3 if c[4] else 0))
            if not _protected(target_owner, rng):
                _kill(target_owner, victim, players)
    if spec["wipe"]:
        for o in players:
            if not o.alive or (o is p and spec["one_sided"]):
                continue
            if o is not p and _protected(o, rng):
                continue
            for cr in list(o.creatures):
                _kill(o, cr, players)


def _turn(p: _Player, players, turn, rng):
    opps = [o for o in players if o.alive and o is not p]
    rec = p.rec
    if rec is not None:
        rec.append(["t", p.seat + 1, turn])
    for c in p.creatures:
        c[2] = False
    if not p.draw(1 + min(2, p.engines)):
        if rec is not None:
            rec.append(["x", p.seat + 1, "ran out of cards"])
        p.alive, p.out_turn, p.killer = False, turn, "decking"
        return
    for _ in range(min(2, p.token_engines)):
        p.creatures.append([1.0, False, True, None, False])
    # land drop: prefer a land that adds a colour we lack, untapped when it matters
    lands = [c for c in p.hand if c["land"]]
    p.tapped_now = 0
    if not lands:
        # no land this turn: a spell/land card is played as its land side, unless it is castable soon and lands are plentiful
        flex = [c for c in p.hand if c["flex"] and not (p.lands >= 5 and c["cmc"] <= p.lands + p.rocks + 1)]
        if flex:
            card = min(flex, key=lambda c: (c["plan"], -c["cmc"]))
            p.hand.remove(card)
            p.lands += 1
            p.cast.add(card["n"])
            p.tapped_now = 1
            for col in card["flex_cols"]:
                p.src[col] += 1
            if rec is not None:
                rec.append(["l", p.seat + 1, card["n"] + " (as a land)"])
    if lands:
        need = Counter()
        for c in p.hand:
            if not c["land"]:
                for col in c["pips"]:
                    if p.src[col] == 0:
                        need[col] += 1
        land = max(lands, key=lambda l: (sum(need[c] for c in l["cols"]), not l["tapped"], len(l["cols"])))
        p.hand.remove(land)
        p.lands += 1
        p.cast.add(land["n"])
        if rec is not None:
            rec.append(["l", p.seat + 1, land["n"]])
        for col in land["cols"]:
            p.src[col] += 1
        if land["tapped"]:
            p.tapped_now = 1
        if land["ramp"]:
            p.rocks += land["ramp"]
    mana = p.lands - p.tapped_now + p.rocks
    p.max_mana = max(p.max_mana, mana)
    if turn == 4:
        p.lands_t4 = p.lands
    start_mana = mana
    my_power = p.board_power()
    opp_best = max((o.board_power() for o in opps), default=0)
    big_target = any(c[0] >= 4 or c[4] for o in opps for c in o.creatures)
    while mana > 0:
        options = []
        for c in p.hand:
            if c["land"] or c["cmc"] > mana or c["counter"] or (c["protect"] and not c["perm"]):
                continue
            if not _can_pay_colors(p, c["pips"]):
                if turn <= 8:
                    p.color_screw = True
                continue
            if c["wipe"]:
                if opp_best < my_power + 8:
                    continue
                pr = 90
            elif c["ramp"]:
                pr = 80 - c["cmc"] if turn <= 5 else 20
            elif c["removal"] and not c["creature"]:
                if not big_target:
                    continue
                pr = 55
            elif c["draw"]:
                pr = 60 if len(p.hand) <= 4 else 35
            else:
                pr = 40 + c["cmc"]
            if c["plan"]:
                pr = max(pr, (0, 66, 86, 96)[c["plan"]])
            options.append((pr, c, None))
        for slot in p.cmd:
            spec, tax = slot
            on_board = any(cr[3] is spec and cr[4] for cr in p.creatures) or (not spec["creature"] and slot[1] < 0)
            if not on_board and spec["cmc"] + tax <= mana and _can_pay_colors(p, spec["pips"]):
                options.append((88 if spec["plan"] else 70, spec, slot))
        if not options:
            break
        pr, spec, slot = max(options, key=lambda t: t[0])
        if slot is not None:
            mana -= spec["cmc"] + slot[1]
            if p.cmd_turn is None:
                p.cmd_turn = turn
            if not spec["creature"]:
                slot[1] = -1          # non-creature commander stays out
            p.cast.add(spec["n"])
            p.cast_round.setdefault(spec["n"], turn)
            if rec is not None:
                rec.append(["c", p.seat + 1, spec["n"], 1 if spec["perm"] else 0])
            _resolve(p, spec, players, rng, is_cmd=True)
        else:
            p.hand.remove(spec)
            mana -= spec["cmc"]
            p.cast.add(spec["n"])
            p.cast_round.setdefault(spec["n"], turn)
            if rec is not None:
                rec.append(["c", p.seat + 1, spec["n"], 1 if spec["perm"] else 0])
                before = {o.seat: [c[3]["n"] for c in o.creatures if c[3]] for o in players}
            _resolve(p, spec, players, rng)
            if rec is not None:
                for o in players:
                    now = [c[3]["n"] for c in o.creatures if c[3]]
                    for nme in before[o.seat]:
                        if nme in now:
                            now.remove(nme)
                        else:
                            rec.append(["z", nme, "Graveyard"])
            if spec["wipe"]:
                opp_best = max((o.board_power() for o in opps), default=0)
                my_power = p.board_power()
    if turn <= 8:
        p.spent += start_mana - mana
        p.avail += start_mana
    if turn >= 6 and mana >= 3 and not any(not c["land"] and not c["reactive"] for c in p.hand):
        p.flood = True
    # combat
    opps = [o for o in opps if o.alive]
    attackers = [c for c in p.creatures if not c[2]]
    if opps and (attackers or p.burst):
        if rng.random() < 0.7:
            target = max(opps, key=lambda o: o.board_power() + (40 - o.life) * 0.4)
        else:
            target = rng.choice(opps)
        bonus = p.anthem
        evasive = sum(c[0] + bonus for c in attackers if c[1]) + p.burst
        ground = sum(c[0] + bonus for c in attackers if not c[1]) + p.synergy()
        block = target.board_power()
        # hold back when attacking would not get through and we are the one under pressure
        if ground + evasive > block * 0.5 or my_power >= opp_best:
            dmg = evasive + max(0.0, ground - block * 0.7)
            if ground > 0 and target.creatures:
                if rng.random() < 0.35:
                    grounders = [c for c in attackers if not c[1]]
                    if grounders:
                        _kill(p, min(grounders, key=lambda c: c[0]), players)
                if rng.random() < 0.35:
                    _kill(target, min(target.creatures, key=lambda c: c[0]), players)
            if dmg > 0:
                if rec is not None:
                    rec.append(["a", p.seat + 1, [c[3]["n"] for c in attackers if c[3]][:12], target.seat + 1])
                    rec.append(["h", target.seat + 1, int(target.life), int(target.life - dmg)])
                target.life -= dmg
                p.dmg += dmg
                if target.life <= 0:
                    target.alive, target.out_turn, target.killer = False, turn, p.seat
                    if rec is not None:
                        rec.append(["x", target.seat + 1, "life total reached 0"])
        p.burst = 0.0
    while len(p.hand) > 7:
        p.hand.remove(max(p.hand, key=lambda c: (c["land"] and p.lands > 6, c["cmc"])))


def play_game(decks: list[dict], rng: random.Random, rec: list | None = None) -> dict:
    """decks[0] is always the deck under test; seating order is shuffled."""
    order = list(range(len(decks)))
    rng.shuffle(order)
    players = [None] * len(decks)
    for seat, di in enumerate(order):
        players[seat] = _Player(seat, decks[di], rng)
        players[seat].rec = rec
        _mulligan(players[seat], rng)
        if rec is not None and players[seat].mulls:
            rec.append(["m", seat + 1, 7 - players[seat].mulls])
    hero = players[order.index(0)]
    winner, turn = None, 0
    for turn in range(1, MAX_TURNS + 1):
        for p in players:
            if p.alive:
                _turn(p, players, turn, rng)
                alive = [q for q in players if q.alive]
                if len(alive) <= 1:
                    winner = alive[0] if alive else None
                    break
        if winner is not None or sum(q.alive for q in players) <= 1:
            break
    if rec is not None and winner is not None:
        rec.append(["w", winner.seat + 1])
    stuck = {c["n"] for c in hero.hand if not c["land"] and not c["reactive"]}
    killer = None
    if hero.killer is not None and hero.killer != "decking":
        killer = players[hero.killer].deck["id"]
    return {
        "won": winner is hero, "draw": winner is None, "turns": turn,
        "winner": winner.deck["id"] if winner else None,
        "opponents": [p.deck["id"] for p in players if p is not hero],
        "pod": len(players), "mulls": hero.mulls, "lands_t4": hero.lands_t4 if hero.lands_t4 is not None else hero.lands,
        "color_screw": hero.color_screw, "flood": hero.flood, "spent": hero.spent, "avail": hero.avail,
        "cmd_turn": hero.cmd_turn, "dmg": hero.dmg, "out_turn": hero.out_turn, "killer": killer,
        "seen": hero.seen, "cast": hero.cast, "stuck": stuck, "first": order[0] == 0,
        "cast_round": hero.cast_round,
        "table": [(p.deck["id"], p is winner, p.cast, p.cast_round) for p in players],
        "seats": [p.deck["id"] for p in players], "hero_seat": hero.seat + 1,
        "winner_seat": winner.seat + 1 if winner else None,
    }


def run_chunk(args) -> dict:
    """Worker entry point: play `games` games and return summed counters."""
    hero, opp_pool, pod_size, games, seed = args
    rng = random.Random(seed)
    agg = new_agg()
    for _ in range(games):
        k = pod_size - 1
        opps = rng.sample(opp_pool, k) if len(opp_pool) >= k else [rng.choice(opp_pool) for _ in range(k)]
        add_game(agg, play_game([hero] + opps, rng))
    return agg


def new_agg() -> dict:
    return {"games": 0, "wins": 0, "draws": 0, "turns": 0, "win_turns": 0, "pod": 0, "mull_games": 0, "mulls": 0,
            "screw": 0, "color_screw": 0, "flood": 0, "spent": 0, "avail": 0, "cmd_turn_sum": 0, "cmd_games": 0,
            "lands_t4": 0, "dmg": 0.0, "first": 0, "first_wins": 0,
            "by_opp": {}, "winners": {}, "killers": {}, "turn_hist": {},
            "seen": {}, "seen_w": {}, "cast": {}, "cast_w": {}, "stuck": {}, "cast_round": {}, "decks": {}}


def add_game(a: dict, g: dict):
    a["games"] += 1
    w = 1 if g["won"] else 0
    a["wins"] += w
    a["draws"] += 1 if g["draw"] else 0
    a["turns"] += g["turns"]
    a["win_turns"] += g["turns"] if w else 0
    a["pod"] += g["pod"]
    a["mulls"] += g["mulls"]
    a["mull_games"] += 1 if g["mulls"] else 0
    a["screw"] += 1 if (g.get("lands_t4") is not None and g["lands_t4"] < 3) else 0
    a["color_screw"] += 1 if g.get("color_screw") else 0
    a["flood"] += 1 if g.get("flood") else 0
    a["spent"] += g.get("spent", 0)
    a["avail"] += g.get("avail", 0)
    if g.get("cmd_turn"):
        a["cmd_turn_sum"] += g["cmd_turn"]
        a["cmd_games"] += 1
    a["lands_t4"] += g.get("lands_t4") or 0
    a["dmg"] += g.get("dmg", 0)
    if g.get("first"):
        a["first"] += 1
        a["first_wins"] += w
    for o in set(g["opponents"]):
        d = a["by_opp"].setdefault(o, [0, 0])
        d[0] += 1
        d[1] += w
    if g["winner"] and not w:
        a["winners"][g["winner"]] = a["winners"].get(g["winner"], 0) + 1
    if g.get("killer"):
        a["killers"][g["killer"]] = a["killers"].get(g["killer"], 0) + 1
    t = str(g["turns"])
    a["turn_hist"][t] = a["turn_hist"].get(t, 0) + 1
    for key, src in (("seen", g.get("seen", ())), ("cast", g.get("cast", ())), ("stuck", g.get("stuck", ()))):
        d = a[key]
        for n in src:
            d[n] = d.get(n, 0) + 1
    for deck_id, won, cast, rounds in g.get("table") or ():
        t = a["decks"].setdefault(deck_id, {"g": 0, "w": 0, "cast": {}, "cast_w": {}, "round": {}})
        t["g"] += 1
        t["w"] += 1 if won else 0
        for n in cast:
            t["cast"][n] = t["cast"].get(n, 0) + 1
            if won:
                t["cast_w"][n] = t["cast_w"].get(n, 0) + 1
        for n, rnd in (rounds or {}).items():
            t["round"][n] = t["round"].get(n, 0) + rnd
    d = a["cast_round"]
    for n, rnd in (g.get("cast_round") or {}).items():
        d[n] = d.get(n, 0) + rnd
    if w:
        for key, src in (("seen_w", g.get("seen", ())), ("cast_w", g.get("cast", ()))):
            d = a[key]
            for n in src:
                d[n] = d.get(n, 0) + 1


def merge(a: dict, b: dict) -> dict:
    for k, v in b.items():
        if k == "decks":
            for deck_id, t in v.items():
                cur = a["decks"].setdefault(deck_id, {"g": 0, "w": 0, "cast": {}, "cast_w": {}, "round": {}})
                cur["g"] += t["g"]
                cur["w"] += t["w"]
                for kk in ("cast", "cast_w", "round"):
                    for n, x in t[kk].items():
                        cur[kk][n] = cur[kk].get(n, 0) + x
        elif isinstance(v, dict):
            d = a[k]
            for kk, vv in v.items():
                if isinstance(vv, list):
                    cur = d.setdefault(kk, [0] * len(vv))
                    for i, x in enumerate(vv):
                        cur[i] += x
                else:
                    d[kk] = d.get(kk, 0) + vv
        else:
            a[k] += v
    return a
