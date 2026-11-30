"""Run manager: simulation jobs, progress, report assembly and persistence."""
from __future__ import annotations

import json
import math
import os
import random
import tempfile
import threading
import time
import traceback
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path

from . import agent, analysis, art, autofill, combos, config, decks, fastsim, forge, history as hist, llm, pilot, plan as planmod

MAX_REPLAYS = 24


def _seat_info(res: dict) -> dict:
    return {"name": res["deck"]["name"], "deck_id": res["deck"]["id"],
            "commanders": [e["name"] for e in res["entries"] if e["commander"]]}

RUNS: dict[str, dict] = {}
_lock = threading.Lock()


def cpu_count() -> int:
    return os.cpu_count() or 2


def default_parallel(engine: str) -> int:
    n = cpu_count()
    if engine == "forge":
        # each Forge JVM wants ~2 cores and a few GB of RAM
        cap = 8
        try:
            # stay inside the memory this machine/container actually has (heap + ~0.7 GB overhead per JVM)
            kb = int(next(l for l in open("/proc/meminfo") if l.startswith("MemTotal")).split()[1])
            per = config.load_settings()["forge_heap_mb"] + 700
            cap = max(1, min(cap, int((kb / 1024 - 1500) // per)))
        except Exception:
            pass
        return max(1, min(cap, n // 2))
    if engine == "pilot":
        # each table waits on the model between plays, so several tables keep the model server busy; one game per table
        return max(1, min(4, default_parallel("forge")))
    return max(1, n - 1)


def wilson(wins: int, n: int) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    z, p = 1.96, wins / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return [round(max(0, (c - m) / d), 4), round(min(1, (c + m) / d), 4)]


def summarize(agg: dict, names: dict[str, str], engine: str) -> dict:
    n = agg["games"] or 1
    wins = agg["wins"]
    full = engine == "fast"
    metrics = {
        "mull_rate": round(agg["mull_games"] / n, 4), "avg_mulls": round(agg["mulls"] / n, 3),
        "screw_rate": round(agg["screw"] / n, 4), "avg_lands_t4": round(agg["lands_t4"] / n, 2),
        "first_player_wr": round(agg["first_wins"] / agg["first"], 4) if agg["first"] else None,
        "first_player_games": agg["first"],
    }
    if full:
        metrics.update({
            "color_screw_rate": round(agg["color_screw"] / n, 4), "flood_rate": round(agg["flood"] / n, 4),
            "mana_efficiency": round(agg["spent"] / agg["avail"], 4) if agg["avail"] else None,
            "avg_commander_turn": round(agg["cmd_turn_sum"] / agg["cmd_games"], 2) if agg["cmd_games"] else None,
            "commander_cast_rate": round(agg["cmd_games"] / n, 4), "avg_damage": round(agg["dmg"] / n, 1),
        })
    cards = {}
    for name, seen in agg["seen"].items():
        cast = agg["cast"].get(name, 0)
        cards[name] = {
            "seen": seen, "cast": cast,
            "avg_round": round(agg["cast_round"].get(name, 0) / cast, 1) if cast and agg["cast_round"].get(name) else None,
            "seen_wr": round(agg["seen_w"].get(name, 0) / seen, 4) if seen else None,
            "cast_wr": round(agg["cast_w"].get(name, 0) / cast, 4) if cast else None,
            "stuck_rate": round(agg["stuck"].get(name, 0) / seen, 4) if seen and full else 0,
        }
    for name, cast in agg["cast"].items():
        if name not in cards:
            cards[name] = {"seen": cast, "cast": cast, "seen_wr": None,
                           "avg_round": round(agg["cast_round"].get(name, 0) / cast, 1) if cast and agg["cast_round"].get(name) else None,
                           "cast_wr": round(agg["cast_w"].get(name, 0) / cast, 4) if cast else None, "stuck_rate": 0}
    return {
        "engine": engine, "games": agg["games"], "wins": wins, "draws": agg["draws"],
        "win_rate": round(wins / n, 4), "ci": wilson(wins, agg["games"]),
        "avg_pod_size": round(agg["pod"] / n, 2), "avg_turns": round(agg["turns"] / n, 1),
        "avg_win_turn": round(agg["win_turns"] / wins, 1) if wins else None,
        "turn_hist": dict(sorted(agg["turn_hist"].items(), key=lambda t: int(t[0]))),
        "metrics": metrics,
        "by_opponent": {k: {"name": names.get(k, k), "games": v[0], "wins": v[1]} for k, v in agg["by_opp"].items()},
        "lost_to": {names.get(k, k): v for k, v in sorted(agg["winners"].items(), key=lambda t: -t[1])},
        "cards": cards,
    }


# ---------------------------------------------------------------- engines
def _run_fast(run: dict, hero_res: dict, opp_res: list[dict], games: int, pod: int, parallel: int, plans: dict) -> dict:
    hero = fastsim.build_spec(hero_res, planmod.levels(plans.get(hero_res["deck"]["id"])))
    pool = [fastsim.build_spec(r, planmod.levels(plans.get(r["deck"]["id"]))) for r in opp_res]
    agg = fastsim.new_agg()
    chunks = max(parallel * 4, 1)
    per = max(25, math.ceil(games / chunks))
    tasks, left = [], games
    while left > 0:
        k = min(per, left)
        tasks.append((hero, pool, pod, k, random.getrandbits(48)))
        left -= k
    _progress(run, "fast", 0, games, "Running fast model")
    done = 0
    info = {r["deck"]["id"]: _seat_info(r) for r in [hero_res] + opp_res}
    rng = random.Random()
    for _ in range(min(6, games)):
        k = pod - 1
        opps = rng.sample(pool, k) if len(pool) >= k else [rng.choice(pool) for _ in range(k)]
        ev: list = []
        g = fastsim.play_game([hero] + opps, rng, ev)
        fastsim.add_game(agg, g)
        done += 1
        if len(run["_replays"]) < MAX_REPLAYS:
            run["_replays"].append({"engine": "fast", "seats": [info[d] for d in g["seats"]], "hero_seat": g["hero_seat"],
                                    "events": ev, "winner_seat": g["winner_seat"], "rounds": g["turns"], "won": g["won"]})
    tasks = [t for t in tasks]
    if tasks and done:
        # the recorded games count toward the total
        cut = done
        new = []
        for t in tasks:
            take = min(cut, t[3])
            cut -= take
            if t[3] - take > 0:
                new.append((t[0], t[1], t[2], t[3] - take, t[4]))
        tasks = new
    if parallel <= 1 or games <= 200:
        for t in tasks:
            if run.get("cancel"):
                break
            fastsim.merge(agg, fastsim.run_chunk(t))
            done += t[3]
            _progress(run, "fast", done, games, "Running fast model")
    else:
        with ProcessPoolExecutor(max_workers=parallel) as ex:
            futs = {ex.submit(fastsim.run_chunk, t): t[3] for t in tasks}
            for fut in as_completed(futs):
                fastsim.merge(agg, fut.result())
                done += futs[fut]
                _progress(run, "fast", done, games, "Running fast model")
                if run.get("cancel"):
                    for f in futs:
                        f.cancel()
                    break
    return agg


def _run_forge(run: dict, hero_res: dict, opp_res: list[dict], games: int, pod: int, parallel: int, notes: list[str],
               pilot_ctx: dict | None = None) -> dict:
    """Real games through Forge. With pilot_ctx, the deck under test is piloted by the linked AI:
    one game per JVM so each game's review can feed the next game's notes."""
    agg = fastsim.new_agg()
    engine_name = "pilot" if pilot_ctx else "forge"
    tmp = Path(tempfile.mkdtemp(prefix="mtgsim_"))
    hero_id = hero_res["deck"]["id"]
    swapped = forge.write_dck(hero_res, tmp / "hero.dck", "HERO")
    if swapped:
        notes.append(f"Forge doesn't implement {len(swapped)} card(s) in your deck; each was replaced by a basic land for engine games: " + ", ".join(swapped[:12]))
    info = {hero_id: _seat_info(hero_res)}
    for r in opp_res:
        info[r["deck"]["id"]] = _seat_info(r)
    from . import cards as _cards
    deck_names = {r["deck"]["id"]: {(_cards.forge_name(e["name"]) or e["name"]) for e in r["entries"]} for r in [hero_res] + opp_res}
    res_by_id = {r["deck"]["id"]: r for r in opp_res}
    opp_files = []
    for i, r in enumerate(opp_res):
        sw = forge.write_dck(r, tmp / f"opp{i}.dck", f"OPP{i}")
        if sw:
            notes.append(f"{r['deck']['name']}: {len(sw)} card(s) not in Forge were replaced by basic lands.")
        opp_files.append((f"opp{i}.dck", r["deck"]["id"]))
    # Split the games into batches; every batch is one JVM with its own randomly drawn table and seating.
    # one game per table when the AI pilots (so reviews feed the next game) or when opponents are redrawn every game
    per = 1 if (pilot_ctx or run["params"].get("random_opponents")) else max(1, min(10, math.ceil(games / max(parallel, 1))))
    batches, left = [], games
    rng = random.Random()
    while left > 0:
        k = min(per, left)
        need = pod - 1
        opps = rng.sample(opp_files, need) if len(opp_files) >= need else [rng.choice(opp_files) for _ in range(need)]
        seats = [("hero.dck", hero_id)] + opps
        rng.shuffle(seats)
        hero_seat = [s[1] for s in seats].index(hero_id) + 1 if ("hero.dck", hero_id) in seats else 1
        hero_seat = next(i for i, s in enumerate(seats) if s[0] == "hero.dck") + 1
        batches.append((seats, hero_seat, k))
        left -= k
    state = {"done": 0, "ms": 0}
    lock = threading.Lock()
    live: list[forge.ForgeBatch] = []
    run["_batches"] = live
    run["_kill"] = lambda: [b.kill() for b in live]
    _progress(run, engine_name, 0, games, "Starting the AI pilot's first game" if pilot_ctx else
              "Starting Forge (first games take a minute while it loads 34,000 cards)")
    counter = {"n": 0}

    filled: set[str] = set()
    fill_lock = threading.Lock()

    def work(seats, hero_seat, k):
        if run.get("cancel"):
            return
        if run["params"].get("random_opponents"):
            # opponents drawn at random get a strategy written the first time they sit down, if they have none
            for _, did in seats:
                if did == hero_id:
                    continue
                with fill_lock:
                    if did in filled:
                        continue
                    filled.add(did)
                    dk = decks.get_deck(did) or {}
                    if (dk.get("strategy") or "").strip():
                        continue
                    try:
                        if autofill.fill_deck(did, bool(run["params"].get("use_ai", True))):
                            run["_autofilled"] = run.get("_autofilled", 0) + 1
                    except Exception:
                        pass
        session = sess = None
        others: dict[int, dict] = {}
        if pilot_ctx:
            with lock:
                counter["n"] += 1
                session = f"{run['id']}:{counter['n']}"
            # every pilot is told what the other decks at the table are trying to do
            table = {}
            for i, st_ in enumerate(seats):
                try:
                    if i + 1 == hero_seat:
                        table[i + 1] = pilot.brief(hero_res["deck"], pilot_ctx["strategy"])
                    elif st_[1] in res_by_id:
                        table[i + 1] = pilot.brief(res_by_id[st_[1]]["deck"])
                except Exception:
                    pass
            facing = lambda seat: {k: v for k, v in table.items() if k != seat}
            sess = pilot.open_session(session, hero_res["deck"], pilot_ctx["strategy"], pilot_ctx["plan"], table=facing(hero_seat))
            run["_pilot_sessions"].append(sess)
            # Your own decks are AI-piloted in every seat, each with its own strategy, plan and lessons.
            for i, st_ in enumerate(seats):
                did = st_[1]
                if i + 1 == hero_seat or did.startswith("precon:") or did not in res_by_id:
                    continue
                dk = res_by_id[did]["deck"]
                others[i + 1] = pilot.open_session(f"{session}/s{i + 1}", dk, (dk.get("strategy") or "").strip(),
                                                   (pilot_ctx.get("plans") or {}).get(did), table=facing(i + 1))
                run["_opp_sessions"].append(others[i + 1])
        ruled: list[int] = []
        if not pilot_ctx and pilot.jar_path():
            # Engine-only games: a deck that names which side of its two-sided commander to cast still gets that enforced,
            # and a deck that has learned answers from AI-piloted games uses them here (no model: unknown situations stay with Forge).
            learned: set[int] = set()
            for i, st_ in enumerate(seats):
                dk = hero_res["deck"] if i + 1 == hero_seat else (res_by_id.get(st_[1]) or {}).get("deck")
                if not dk:
                    continue
                if _has_learned(dk):
                    learned.add(i + 1)
                if pilot.face_rule(dk) or i + 1 in learned:
                    ruled.append(i + 1)
            if ruled:
                with lock:
                    counter["n"] += 1
                    session = f"{run['id']}:r{counter['n']}"
                for seat in ruled:
                    dk = hero_res["deck"] if seat == hero_seat else res_by_id[seats[seat - 1][1]]["deck"]
                    if seat in learned:
                        ts = pilot.open_session(session if seat == hero_seat else f"{session}/s{seat}", dk, (dk.get("strategy") or "").strip(), None, table_only=True)
                        run.setdefault("_table_sessions", []).append(ts)
                    else:
                        pilot.open_session(session if seat == hero_seat else f"{session}/s{seat}", dk, "", None, rules_only=True)
        jar = pilot.jar_path() if (pilot_ctx or ruled) else None
        extra_seats = sorted(others) if pilot_ctx else [x for x in ruled if x != hero_seat]
        b = forge.ForgeBatch([s[0] for s in seats], tmp, k, hero_seat, [info[s[1]] for s in seats],
                             pilot_session=session, pilot_jar=jar,
                             deck_cards=[deck_names.get(s[1], set()) for s in seats], pilot_seats=extra_seats, rules_only=bool(ruled))
        live.append(b)

        def on_game(g):
            winner_id = seats[g["winner"] - 1][1] if g["winner"] else None
            game = {"won": g["winner"] == hero_seat, "draw": g["winner"] is None,
                    "turns": max(g["turns"].values()) or g["rounds"], "winner": winner_id,
                    "opponents": [s[1] for i, s in enumerate(seats) if i + 1 != hero_seat], "pod": len(seats),
                    "mulls": g["mulls"], "lands_t4": g["lands_t4"], "cast": g["cast"], "seen": g["cast"],
                    "cast_round": g["cast_round"],
                    "table": [(s[1], g["winner"] == i + 1, set(g["cast_all"].get(i + 1, {})), g["cast_all"].get(i + 1, {}))
                              for i, s in enumerate(seats)],
                    "first": False}
            rep = {"engine": engine_name, "seats": b.seats, "hero_seat": hero_seat, "events": g["events"],
                   "winner_seat": g["winner"], "rounds": game["turns"], "forge_turn": g["rounds"], "won": game["won"]}
            decisions = None
            if pilot_ctx:
                decisions = list(sess["games"].get(sess["game"], []))
                rep["decisions"] = decisions
            with lock:
                fastsim.add_game(agg, game)
                idx = None
                if len(run["_replays"]) < MAX_REPLAYS:
                    run["_replays"].append(rep)
                    idx = len(run["_replays"]) - 1
                state["done"] += 1
                state["ms"] += g["ms"]
                avg = state["ms"] / state["done"] / 1000
                n_done = state["done"]
                _progress(run, engine_name, n_done, games, (f"AI pilot: about {avg / 60:.1f} min per game" if pilot_ctx
                                                             else f"Forge engine: about {avg:.0f}s per game"))
            want = run["params"].get("review_games")
            want = (games if pilot_ctx else 3) if want in (None, "") else int(want)
            # Reviews for every one of your decks at this table run side by side: the model server handles them together.
            jobs_ = []
            if llm.configured() and run["params"].get("use_ai", True) and len(run["_reviews"]) < want and not run.get("cancel"):
                def hero_review():
                    rv = pilot.review_game(rep, dict(info[hero_id], id=hero_id), run.get("_strategy", ""), decisions, learn=bool(pilot_ctx))
                    rv.update(game=n_done, replay=idx, won=game["won"], rounds=game["turns"], engine=engine_name)
                    with lock:
                        run["_reviews"].append(rv)
                jobs_.append(hero_review)
            if others and llm.configured() and run["params"].get("use_ai", True) and not run.get("cancel"):
                for seat, osess in others.items():
                    def opp_review(seat=seat, osess=osess):
                        dk = res_by_id[osess["deck_id"]]["deck"]
                        odec = list(osess["games"].get(osess["game"], []))
                        orep = dict(rep, hero_seat=seat, won=g["winner"] == seat, decisions=odec)
                        rv = pilot.review_game(orep, dict(info[osess["deck_id"]], id=osess["deck_id"]), osess["strategy"], odec, learn=True)
                        rv.update(game=n_done, replay=idx, won=g["winner"] == seat, rounds=game["turns"], engine=engine_name,
                                  deck_id=osess["deck_id"], deck=dk["name"])
                        with lock:
                            run["_opp_reviews"].append(rv)
                    jobs_.append(opp_review)
            if jobs_:
                if pilot_ctx:
                    _progress(run, engine_name, n_done, games, f"Reviewing game {n_done} and writing lessons")
                ths = [threading.Thread(target=j, daemon=True) for j in jobs_]
                for t_ in ths:
                    t_.start()
                for t_ in ths:
                    t_.join()
        got = b.run(on_game, should_stop=lambda: bool(run.get("cancel")))
        # Forge occasionally crashes mid-batch on a card interaction; play the missing games in a fresh JVM
        retries = 0
        while got < k and retries < 2 and not run.get("cancel"):
            retries += 1
            crash = next((l for l in reversed(b.tail) if "Exception" in l or "Error" in l), "")
            b = forge.ForgeBatch([s[0] for s in seats], tmp, k - got, hero_seat, [info[s[1]] for s in seats],
                                 pilot_session=session, pilot_jar=jar,
                                 deck_cards=[deck_names.get(s[1], set()) for s in seats], pilot_seats=extra_seats, rules_only=bool(ruled))
            live.append(b)
            more = b.run(on_game, should_stop=lambda: bool(run.get("cancel")))
            with lock:
                notes.append(f"Forge stopped partway through a batch ({got} of {k} games" + (f"; {crash[:160]}" if crash else "")
                             + f"). The remaining games were replayed and {more} finished.")
            got += more
        if session:
            pilot.close_session(session)
            for seat in list(others) + ruled:
                pilot.close_session(f"{session}/s{seat}")
        if got < k and not run.get("cancel"):
            with lock:
                notes.append(f"A Forge batch finished only {got} of {k} games after two retries.")

    with ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
        futs = []
        for i, (seats, hero_seat, k) in enumerate(batches):
            futs.append(ex.submit(work, seats, hero_seat, k))
            if i < parallel:
                time.sleep(1.5)      # stagger JVM start-up
        for f in futs:
            f.result()
    run.pop("_kill", None)
    run["_batches"] = []
    return agg


# ---------------------------------------------------------------- orchestration
def _progress(run: dict, phase: str, done: int, total: int, message: str):
    run["progress"] = {"phase": phase, "done": done, "total": total, "message": message}
    run["updated"] = time.time()


def start(params: dict) -> dict:
    run_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:5]
    run = {"id": run_id, "status": "running", "params": params, "created": time.time(), "updated": time.time(),
           "progress": {"phase": "prepare", "done": 0, "total": 0, "message": "Loading decks"}, "report": None, "error": None,
           "_replays": [], "_batches": [], "_reviews": [], "_pilot_sessions": [], "_opp_sessions": [], "_opp_reviews": []}
    with _lock:
        RUNS[run_id] = run
    threading.Thread(target=_execute, args=(run,), daemon=True).start()
    return public(run)


def cancel(run_id: str) -> bool:
    run = RUNS.get(run_id)
    if not run or run["status"] != "running":
        return False
    run["cancel"] = True
    k = run.get("_kill")
    if k:
        k()
    return True


def took(run: dict) -> float | None:
    """Seconds a run took from start to finish (None while it runs or if the times weren't saved)."""
    a, b = run.get("created"), run.get("finished")
    return round(b - a, 1) if a and b and b >= a else None


_learned_cache: dict[str, tuple[float, bool]] = {}


def _has_learned(deck: dict) -> bool:
    """Does this deck have answers learned from AI-piloted games that are ready to reuse? (checked at most once a minute)"""
    hit = _learned_cache.get(deck["id"])
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    try:
        from . import policy
        ok = policy.summary(deck["id"], (deck.get("strategy") or "").strip())["ready"] > 0
    except Exception:
        ok = False
    _learned_cache[deck["id"]] = (time.time(), ok)
    return ok


def public(run: dict) -> dict:
    return {k: v for k, v in run.items() if not k.startswith("_") and k != "cancel"}


def _execute(run: dict):
    p = run["params"]
    notes: list[str] = []
    try:
        hero_deck = decks.get_deck(p["primary"])
        if not hero_deck:
            raise ValueError("Primary deck not found.")
        theme = (p.get("theme") if p.get("theme") is not None else hero_deck.get("theme") or "").strip()
        hero_res = decks.resolve(hero_deck)
        if not [e for e in hero_res["entries"] if e["commander"]]:
            raise ValueError("The primary deck has no commander set. Open the deck and pick one.")
        opp_res = []
        random_opps = bool(p.get("random_opponents"))
        opp_ids = p.get("opponents") or []
        if random_opps:
            # every game draws its opponents afresh from every precon and every other saved deck
            opp_ids = [x["id"] for x in decks.list_precons()] + [x["id"] for x in decks.list_decks()]
            _progress(run, "prepare", 0, 0, f"Loading {len(opp_ids)} decks to draw opponents from")
        for oid in opp_ids:
            d = decks.get_deck(oid)
            if d and d["id"] != hero_deck["id"]:
                opp_res.append(decks.resolve(d))
        if not opp_res:
            raise ValueError("Pick at least one opposing deck.")
        names = {r["deck"]["id"]: r["deck"]["name"] for r in opp_res + [hero_res]}
        threading.Thread(target=art.prefetch, daemon=True,
                         args=([e["name"] for r in ([hero_res] if random_opps else [hero_res] + opp_res) for e in r["entries"]],)).start()
        games = max(1, min(200000, int(p.get("games") or 100)))
        pod = max(2, min(4, int(p.get("pod_size") or 4)))
        engine = p.get("engine") or "auto"
        if engine == "both":            # older name for running every engine
            engine = "all"
        per_eng = p.get("engines") or {}

        def eng_param(name, key, default):
            try:
                v = int((per_eng.get(name) or {}).get(key) or 0)
            except (TypeError, ValueError):
                v = 0
            return v if v > 0 else default
        have_forge = config.forge_available()
        if engine == "auto":
            engine = "forge" if have_forge else "fast"
        if engine == "pilot" and not pilot.available():
            notes.append("The AI pilot needs Forge and a linked AI model; " + ("no AI is linked in Settings" if not llm.configured() else "Forge or the pilot add-on is missing")
                         + ", so Forge's built-in pilot was used instead.")
            engine = "forge"
        if engine in ("forge", "all", "pilot") and not have_forge:
            notes.append("Forge isn't available on this machine (needs Java 17+ and a Forge install), so the fast model was used instead.")
            engine = "fast"
        # Decks at the table with no saved strategy get one written now (themes are only ever set by the owner) and stored in their agent file.
        # (With random opponents the pool is every deck: those are filled as they are drawn, see _run_forge.)
        use_ai = bool(p.get("use_ai", True))
        fill = [hero_res] if random_opps else [hero_res] + opp_res
        for i, r in enumerate(fill):
            dk = r["deck"]
            if run.get("cancel"):
                break
            is_hero = r is hero_res
            if is_hero and (p.get("strategy") or "").strip():
                continue
            if (dk.get("strategy") or "").strip():
                continue
            _progress(run, "prepare", i, len(fill), f"Writing a strategy for {dk['name']}")
            try:
                out = autofill.fill_deck(dk["id"], use_ai)
            except Exception:
                out = None
            if out:
                fresh = decks.get_deck(dk["id"])
                r["deck"] = fresh
                if is_hero:
                    hero_deck = fresh
                    if not theme:
                        theme = (fresh.get("theme") or "").strip()
                    if not (dk.get("strategy") or "").strip():
                        notes.append(f"{dk['name']} had no saved strategy, so one was written from the decklist and saved: \"{fresh.get('strategy', '')[:220]}\" Edit it on the deck page.")
        if random_opps and engine in ("fast", "all"):
            # the fast model draws from the whole pool thousands of times, so write every missing one in the background
            try:
                autofill.start("all", use_ai)
            except Exception:
                pass
        stats = analysis.deck_stats(hero_res, theme)
        strategy = (p.get("strategy") if p.get("strategy") is not None else hero_deck.get("strategy") or "").strip()
        if not strategy:
            strategy = (hero_deck.get("strategy") or "").strip()
        plans = {}
        if strategy:
            _progress(run, "prepare", 0, 0, "Reading the deck's strategy")
            plans[hero_deck["id"]] = planmod.build(hero_res, strategy, use_ai=bool(p.get("use_ai", True)))
        for r in opp_res:       # opponents play to their own saved strategy too (rule-based reading)
            if (r["deck"].get("strategy") or "").strip():
                plans[r["deck"]["id"]] = planmod.build(r, r["deck"]["strategy"], use_ai=False)
        plan = plans.get(hero_deck["id"])
        run["_strategy"] = strategy
        # the deck remembers what it was told: strategy and theme given for this run are saved to its agent file
        try:
            agent.save(hero_deck["id"], hero_deck["name"], strategy=strategy or None, theme=theme or None, plan=agent.plan_text(plan))
        except Exception:
            pass
        if plan and plan.get("note"):
            notes.append(plan["note"])
        sims, aggs = {}, {}
        if engine in ("fast", "all"):
            fast_games = games if engine == "fast" else min(200000, eng_param("fast", "games", max(games, int(p.get("fast_games") or 2000))))
            par = (eng_param("fast", "parallel", 0) if engine == "all" else int(p.get("parallel") or 0)) or default_parallel("fast")
            agg = _run_fast(run, hero_res, opp_res, fast_games, pod, par, plans)
            sims["fast"] = summarize(agg, names, "fast")
            aggs["fast"] = agg
        if engine in ("forge", "all") and not run.get("cancel"):
            forge_games = games if engine == "forge" else eng_param("forge", "games", games)
            par = (eng_param("forge", "parallel", 0) if engine == "all" else int(p.get("parallel") or 0)) or default_parallel("forge")
            agg = _run_forge(run, hero_res, opp_res, forge_games, pod, par, notes)
            if agg["games"]:
                sims["forge"] = summarize(agg, names, "forge")
                aggs["forge"] = agg
            elif not run.get("cancel"):
                notes.append("Forge produced no completed games; see the notes above.")
        if engine == "all" and not pilot.available():
            notes.append("The AI pilot was skipped: it needs a linked AI model (Settings) and the pilot add-on.")
        if (engine == "pilot" or (engine == "all" and pilot.available())) and not run.get("cancel"):
            pilot_games = games if engine == "pilot" else eng_param("pilot", "games", 5)
            par = (eng_param("pilot", "parallel", 0) if engine == "all" else int(p.get("parallel") or 0)) or default_parallel("pilot")
            agg = _run_forge(run, hero_res, opp_res, pilot_games, pod, par, notes, pilot_ctx={"strategy": strategy, "plan": plan, "plans": plans})
            if agg["games"]:
                sims["pilot"] = summarize(agg, names, "pilot")
                aggs["pilot"] = agg
            elif not run.get("cancel"):
                notes.append("The AI pilot produced no completed games; see the notes above.")
        # headline engine: AI-piloted games are the closest thing to real play, then Forge, then the fast model
        sim = sims.get("pilot") or sims.get("forge") or sims.get("fast")
        meta = {r["deck"]["id"]: _seat_info(r) for r in [hero_res] + opp_res}
        try:        # file every deck's games under the decklist version that played them
            from . import versions as _ver
            for r_ in [hero_res] + opp_res:
                meta[r_["deck"]["id"]]["ver"] = _ver.ensure(r_["deck"])[0]["hash"]
        except Exception:
            pass
        for eng_name, a in aggs.items():
            try:
                hist.record(run["id"], eng_name, a["decks"], meta, hero_deck["id"])
            except Exception as ex:
                notes.append(f"Couldn't save history for this run ({type(ex).__name__}).")
        if sim and sims.get("forge") and sims.get("fast"):
            # hand/mana metrics the engine log doesn't expose come from the fast model
            for k, v in sims["fast"]["metrics"].items():
                sim["metrics"].setdefault(k, v)
        _progress(run, "analysis", 0, 0, "Checking combos and building recommendations")
        combo_max = int(p.get("combo_max") or 0) or None
        found = combos.find(hero_res)
        if not found["ok"]:
            notes.append(f"Combo check skipped: {found['error']}.")
        lim = combos.apply_limit(found, combo_max)
        vio_ids = {v["id"] for v in lim["violations"]}
        for v in found["included"]:
            v["breaks_rule"] = v["id"] in vio_ids
        for v in found["almost"]:
            v["breaks_rule"] = bool(combo_max and v["infinite"] and len(v["cards"]) <= combo_max)
        # near-misses: one card away, smallest and most complete first
        found["almost"].sort(key=lambda v: (len(v.get("missing", [])) != 1, len(v["cards"]), v["extra_requirements"]))
        combo_report = {"checked": found["ok"], "included": found["included"], "almost": found["almost"][:40],
                        "violations": lim["violations"], "blocked_adds": lim["blocked_adds"], "max_cards": combo_max}
        impact = None
        if sim:
            land_names = {e["name"] for e in hero_res["entries"] if analysis.classify(e["card"])["is_land"]}
            impact = hist.rank_cards({n: {"cast": c["cast"], "cast_wins": round((c["cast_wr"] or 0) * c["cast"])}
                                         for n, c in sim["cards"].items()}, sim["games"], sim["wins"], land_names)
        pilot_report = None
        if run["_pilot_sessions"]:
            ss = run["_pilot_sessions"]
            calls = sum(s["calls"] for s in ss)
            pilot_report = {"decisions": calls, "from_table": sum(s.get("from_table", 0) for s in ss),
                            "overrides": sum(s["overrides"] for s in ss), "fallbacks": sum(s["fallbacks"] for s in ss),
                            "avg_seconds": round(sum(s["secs"] for s in ss) / calls, 1) if calls else None,
                            "model": config.load_settings()["ai_model"], "notes": pilot.read_notes(hero_deck["id"])}
        plan_report = None
        if plan and sim:
            lv = planmod.levels(plan)
            rows = []
            for name, level in sorted(lv.items(), key=lambda t: -t[1]):
                cs = sim["cards"].get(name) or {}
                rows.append({"name": name, "role": ("", "enabler", "key", "win")[level], "cast": cs.get("cast", 0),
                             "cast_rate": round(cs.get("cast", 0) / sim["games"], 4) if sim["games"] else 0,
                             "avg_round": cs.get("avg_round"), "cast_wr": cs.get("cast_wr")})
            plan_report = dict(plan, cards=rows, engine=sim["engine"])
        ins = analysis.insights(stats, sim)
        if plan_report:
            n = sim["games"]
            for row in plan_report["cards"]:
                if row["role"] == "win" and row["cast"] >= 5 and row["cast_wr"] is not None:
                    (ins["strengths"] if row["cast_wr"] > sim["win_rate"] + 0.04 else ins["weaknesses"]).append({
                        "title": f"{row['name']}: wins {round(row['cast_wr']*100)}% of the games it resolves in",
                        "detail": f"Cast in {round(row['cast_rate']*100)}% of games, on average in round {row['avg_round']}; the deck's overall win rate is {round(sim['win_rate']*100)}%."})
                elif row["role"] in ("win", "key") and n >= 20 and row["cast_rate"] < 0.15:
                    ins["weaknesses"].append({"title": f"The plan rarely finds {row['name']}",
                                              "detail": f"Cast in only {round(row['cast_rate']*100)}% of games. More tutors or card draw would get it there more often."})
        # DeckCheck as a second opinion, when the deck has a DeckCheck link (one cached request, refreshed at most twice a day)
        dc_view = None
        try:
            from . import brackets, deckcheck
            if (hero_deck.get("deckcheck_url") or "").strip() and config.ALLOW_NETWORK:
                try:
                    deckcheck.refresh(hero_deck["id"], hero_deck["deckcheck_url"])
                except ValueError as ex:
                    notes.append(f"DeckCheck: {ex}")
            dc_view = deckcheck.view(hero_deck)
            ins["weaknesses"] += deckcheck.insights(hero_deck)
        except Exception:
            pass
        if lim["violations"]:
            ins["weaknesses"].insert(0, {"title": f"{len(lim['violations'])} infinite combo(s) break your {combo_max}-card rule",
                                         "detail": "; ".join(" + ".join(v["cards"]) for v in lim["violations"][:4])})
        try:
            from . import scan as scanmod
            core = scanmod.core_cards(hero_res["deck"]["id"])
        except Exception:
            core = set()
        cuts = analysis.suggest_cuts(hero_res, stats, sim, theme, lim["cut_pieces"], keep=core)
        if plan:
            protected = set(planmod.levels(plan))
            cuts = [c for c in cuts if c["name"] not in protected or c["name"] in lim["cut_pieces"]]
        budget = float(p["budget"]) if p.get("budget") else None
        try:        # recommendations the owner has declined stay out, and make room for others
            from . import ignored as _ign
            _skip = _ign.names(hero_deck["id"], "add")
            cuts = [c for c in cuts if c["name"] not in _ign.names(hero_deck["id"], "cut")]
            blocked = dict(lim["blocked_adds"], **{n: "you declined this suggestion" for n in _skip})
        except Exception:
            blocked = lim["blocked_adds"]
        adds = analysis.suggest_adds(hero_res, stats, theme, blocked, budget, notes)
        report = {"deck_id": hero_deck["id"], "deck_name": hero_deck["name"], "theme": theme, "combo_max": combo_max,
                  "stats": stats, "sim": sim, "sims": sims, "strategy": strategy, "plan": plan_report,
                  "impact": impact, "reviews": sorted(run["_reviews"], key=lambda r: r.get("game", 0)),
                  "opp_reviews": sorted(run["_opp_reviews"], key=lambda r: r.get("game", 0)),
                  "opp_pilots": [{"deck": n, "decisions": sum(s["calls"] for s in run["_opp_sessions"] if s["deck_name"] == n),
                                  "overrides": sum(s["overrides"] for s in run["_opp_sessions"] if s["deck_name"] == n)}
                                 for n in sorted({s["deck_name"] for s in run["_opp_sessions"]})], "pilot": pilot_report,
                  "learned_use": ([{"deck": n, "answered": sum(s.get("from_table", 0) for s in run["_table_sessions"] if s["deck_name"] == n),
                                    "left_to_forge": sum(s.get("unknown", 0) for s in run["_table_sessions"] if s["deck_name"] == n)}
                                   for n in sorted({s["deck_name"] for s in run["_table_sessions"]})] if run.get("_table_sessions") else None),
                  "insights": ins, "cuts": cuts, "adds": adds,
                  "combos": combo_report, "notes": notes, "ai": None, "ai_error": None, "deckcheck": dc_view,
                  "list_hash": (meta.get(hero_deck["id"]) or {}).get("ver"), "version_check": bool(p.get("version_check")),
                  "bracket": _bracket(hero_res, combo_report),
                  "opponents": [r["deck"]["name"] for r in opp_res] if not random_opps else [],
                  "random_opponents": len(opp_res) if random_opps else 0, "engine": engine, "pod_size": pod,
                  "replays": [{"n": i, "engine": x["engine"], "won": x["won"], "rounds": x["rounds"],
                               "winner": (x["seats"][x["winner_seat"] - 1]["name"] if x["winner_seat"] else None)}
                              for i, x in enumerate(run["_replays"])]}
        # Cuts and the AI analysis are built from the deck's whole record (this run included), not this run alone.
        pv = None
        try:
            from . import compiled
            pv = compiled.pooled(hero_deck["id"], hero_res, stats, report)
        except Exception as ex:
            notes.append(f"Couldn't pool earlier runs into the recommendations ({type(ex).__name__}); they use this run only.")
        if pv and pv["basis"]["games"] > (sim["games"] if sim else 0):
            report["cuts_run"] = cuts
            report["cuts"] = pv["cuts"]
            report["pooled"] = dict(pv["basis"], insights=pv["insights"])
        if p.get("use_ai", True) and llm.configured() and not run.get("cancel"):
            _progress(run, "ai", 0, 0, "Asking the AI analyst")
            try:
                report["ai"] = llm.analyse(report, pv if report.get("pooled") else None)
                report["ai_model"] = config.load_settings()["ai_model"]
            except Exception as ex:
                report["ai_error"] = str(ex)[:400]
        try:
            played = {hero_deck["id"]} | {k for a in aggs.values() for k in a["decks"]}
            for r in [x for x in [hero_res] + opp_res if x["deck"]["id"] in played]:      # every deck that sat at a table gets its track record refreshed
                rec = agent.record_text(r["deck"]["id"])
                if rec:
                    agent.save(r["deck"]["id"], r["deck"]["name"], record=rec)
            sec = agent.load(hero_deck["id"])
            report["agent"] = {"strategy": sec["Strategy"], "theme": sec["Theme"], "plan": sec["Plan"], "lessons": sec["Lessons learned"],
                               "record": sec["Track record"], "file": str(agent.path(hero_deck["id"]))}
        except Exception as ex:
            notes.append(f"Couldn't update the deck's agent file ({type(ex).__name__}).")
        run["report"] = report
        run["status"] = "cancelled" if run.get("cancel") else "done"
        _progress(run, "done", 1, 1, "Finished")
    except Exception as ex:
        run["status"] = "error"
        run["error"] = str(ex)
        run["trace"] = traceback.format_exc()[-1500:]
    finally:
        run["finished"] = time.time()
        try:
            (config.RUNS_DIR / f"{run['id']}.json").write_text(json.dumps(public(run), default=list), "utf-8")
            if run["_replays"]:
                (config.RUNS_DIR / f"{run['id']}.replays").write_text(json.dumps(run["_replays"], default=list), "utf-8")
        except Exception:
            pass


def get(run_id: str) -> dict | None:
    run = RUNS.get(run_id)
    if run:
        return public(run)
    p = config.RUNS_DIR / f"{Path(run_id).name}.json"
    if p.exists():
        return json.loads(p.read_text("utf-8"))
    return None


def live(run_id: str) -> dict:
    """Tables for the run page. Forge only prints a game's log when the game ends, so each table
    carries its most recently finished game for the page to play back."""
    run = RUNS.get(run_id)
    tables = []
    if run:
        for i, b in enumerate(list(run.get("_batches") or [])):
            if b.proc is None or (b.proc.poll() is not None and b.last is None):
                continue
            t = {"table": i + 1, "game": b.game_no, "of": b.games, "seats": b.seats, "hero_seat": b.hero_seat,
                 "running": b.proc.poll() is None, "events": None}
            if b.last is not None:
                t["events"] = b.last["events"]
                t["won"] = b.last["winner"] == b.hero_seat
            tables.append(t)
    tables = [t for t in tables if t["running"]] or tables[-3:]
    decisions = []
    if run and run.get("_pilot_sessions"):
        s = run["_pilot_sessions"][-1]
        decisions = [dict(d, game=s["game"]) for d in s["games"].get(s["game"], [])[-10:]]
    return {"tables": tables, "decisions": decisions, "reviews": len(run["_reviews"]) if run else 0}


def replay(run_id: str, n: int) -> dict | None:
    run = RUNS.get(run_id)
    items = run["_replays"] if run else None
    if items is None:
        p = config.RUNS_DIR / f"{Path(run_id).name}.replays"
        if not p.exists():
            return None
        items = json.loads(p.read_text("utf-8"))
    return items[n] if 0 <= n < len(items) else None


def _bracket(res: dict, combo_report: dict | None) -> dict | None:
    try:
        from . import brackets
        return brackets.estimate(res, combo_report, allow_network=config.ALLOW_NETWORK)
    except Exception:
        return None


def history() -> list[dict]:
    out = {}
    for p in config.RUNS_DIR.glob("*.json"):
        try:
            r = json.loads(p.read_text("utf-8"))
            rep = r.get("report") or {}
            sim = rep.get("sim") or {}
            out[r["id"]] = {"id": r["id"], "status": r["status"], "created": r["created"], "deck": rep.get("deck_name"), "deck_id": rep.get("deck_id"),
                            "engine": rep.get("engine"), "games": sim.get("games"), "win_rate": sim.get("win_rate"), "secs": took(r)}
        except Exception:
            continue
    for r in RUNS.values():
        if r["status"] == "running":
            d = decks.get_deck(r["params"].get("primary", "")) or {}
            out[r["id"]] = {"id": r["id"], "status": "running", "created": r["created"], "deck": d.get("name"),
                            "engine": r["params"].get("engine"), "games": None, "win_rate": None, "secs": round(time.time() - r["created"], 1)}
    return sorted(out.values(), key=lambda r: -r["created"])[:50]


def strip_engine(run_id: str, engine: str) -> str:
    """Take one engine's games out of a finished run. Returns "deleted" when nothing else was in the run,
    "trimmed" when other engines' games remain, "busy" for a run still playing, "missing" if there is no such run."""
    rid = Path(run_id).name
    live_run = RUNS.get(rid)
    if live_run and live_run.get("status") == "running":
        return "busy"
    p = config.RUNS_DIR / f"{rid}.json"
    if not p.exists():
        hist.delete_engine(rid, engine)
        return "missing"
    r = json.loads(p.read_text("utf-8"))
    rep = r.get("report") or {}
    sims = rep.get("sims") or {}
    have = set(sims) or {(r.get("params") or {}).get("engine")}
    if not rep or have <= {engine}:
        delete(rid)
        return "deleted"
    if engine not in have:
        hist.delete_engine(rid, engine)
        return "missing"
    hist.delete_engine(rid, engine)
    sims.pop(engine, None)
    rep["sim"] = sims.get("pilot") or sims.get("forge") or sims.get("fast") or rep.get("sim")
    rp = config.RUNS_DIR / f"{rid}.replays"
    if rp.exists():
        items = [x for x in json.loads(rp.read_text("utf-8")) if x.get("engine") != engine]
        rp.write_text(json.dumps(items, default=list), "utf-8")
        rep["replays"] = [{"n": i, "engine": x["engine"], "won": x.get("won"), "rounds": x.get("rounds"),
                           "winner": (x["seats"][x["winner_seat"] - 1]["name"] if x.get("winner_seat") else None)} for i, x in enumerate(items)]
    else:
        rep["replays"] = [x for x in rep.get("replays") or [] if x.get("engine") != engine]
    for k in ("reviews", "opp_reviews"):
        rep[k] = [x for x in rep.get(k) or [] if x.get("engine", "pilot") != engine]
    if engine == "pilot":
        rep["pilot"], rep["opp_pilots"] = None, []
    rep.setdefault("notes", []).append(f"The {engine} games were cleared from this run on {time.strftime('%Y-%m-%d')}.")
    p.write_text(json.dumps(r, default=list), "utf-8")
    RUNS.pop(rid, None)
    return "trimmed"


CLEAR = {"pilot": ("pilot",), "forge": ("forge",), "fast": ("fast",), "all": ("pilot", "forge", "fast")}


def clear_plan(deck_id: str | None, which: str) -> dict:
    """What clearing would remove: runs, games per engine, and which other decks lose games with it."""
    engines = CLEAR.get(which)
    if not engines:
        raise ValueError("Unknown kind of run.")
    found = hist.run_engines(deck_id, engines)
    games = {e: 0 for e in engines}
    others: dict[str, int] = {}
    for (rid, eng), v in found.items():
        games[eng] += v["decks"].get(deck_id, v["games"]) if deck_id else v["games"]
        for d, g in v["decks"].items():
            if d != deck_id:
                others[d] = others.get(d, 0) + g
    names = {}
    for d in others:
        dk = decks.get_deck(d)
        names[d] = dk["name"] if dk else d.replace("precon:", "")
    stray = 0
    if not deck_id:                       # run files with no record in the results store (failed or very old runs)
        known = {rid for rid, _ in found}
        for p in config.RUNS_DIR.glob("*.json"):
            if p.stem in known or p.stem in RUNS:
                continue
            try:
                e = (json.loads(p.read_text("utf-8")).get("params") or {}).get("engine")
            except Exception:
                e = None
            if which == "all" or e in engines:
                stray += 1
    return {"which": which, "deck": deck_id, "runs": len({rid for rid, _ in found}) + stray, "games": games,
            "other_decks": sorted(({"deck": names[d], "games": g} for d, g in others.items()), key=lambda x: -x["games"]) if deck_id else [],
            "decks_affected": len(others) + (1 if deck_id else 0), "keys": sorted(found), "stray": stray}


def clear_data(deck_id: str | None, which: str) -> dict:
    """Delete results. For one deck: every run it took part in on these engines goes, so the other decks in those games
    lose them too. With no deck: every deck's results on these engines."""
    plan = clear_plan(deck_id, which)
    done = {"deleted": 0, "trimmed": 0, "busy": 0, "missing": 0}
    for rid, eng in plan["keys"]:
        done[strip_engine(rid, eng)] += 1
    if not deck_id:
        engines = CLEAR[which]
        for p in list(config.RUNS_DIR.glob("*.json")):
            live_run = RUNS.get(p.stem)
            if live_run and live_run.get("status") == "running":
                continue
            try:
                r = json.loads(p.read_text("utf-8"))
            except Exception:
                continue
            if r.get("report"):
                continue                               # still holds other engines' games
            if which == "all" or (r.get("params") or {}).get("engine") in engines:
                delete(p.stem)
                done["deleted"] += 1
    plan.pop("keys", None)
    return {**plan, **done}


def delete(run_id: str) -> bool:
    p = config.RUNS_DIR / f"{Path(run_id).name}.json"
    RUNS.pop(run_id, None)
    rp = config.RUNS_DIR / f"{Path(run_id).name}.replays"
    if rp.exists():
        rp.unlink()
    try:
        hist.delete_run(Path(run_id).name)      # a deleted run leaves no trace in any deck's results
    except Exception:
        pass
    if p.exists():
        p.unlink()
        return True
    return False
