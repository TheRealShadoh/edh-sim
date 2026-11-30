"""Data gather for "My decks": keep playing the saved decks against each other until stopped.

One pass gives every saved deck a turn as the tested deck (AI-piloted by default) for a few games against
the other saved decks, with an optional precon seat. Each run is an ordinary run: its games go into the
results store, it is analysed against the deck's whole record, reviews add lessons to the deck's agent
file, and the next run starts from that updated file. If the linked AI model stops answering, the run in
progress is stopped (its finished games are kept), and the loop waits 15 minutes before trying again."""
from __future__ import annotations

import json
import random
import threading
import time

from . import config, decks, jobs, llm, pilot

WAIT_SECONDS = 15 * 60
FILE = config.DATA_DIR / "gather.json"
_lock = threading.Lock()
STATE: dict = {"running": False, "phase": "idle", "message": "", "params": {}, "started": None, "deadline": None, "finished": None,
               "passes": 0, "runs": 0, "games": 0, "current": None, "wait_until": None, "outages": 0, "stop": None, "log": [], "error": None}


def _save():
    try:
        FILE.write_text(json.dumps({k: STATE[k] for k in ("running", "params", "started", "deadline", "passes", "runs", "games", "outages", "log")}), "utf-8")
    except Exception:
        pass


def status() -> dict:
    out = dict(STATE)
    out["log"] = STATE["log"][-60:]
    out["now"] = time.time()
    out["my_decks"] = len(decks.list_decks())
    out["pilot_available"] = pilot.available()
    cur = STATE.get("current")
    if cur and cur.get("run"):
        r = jobs.RUNS.get(cur["run"])
        if r:
            out["current"] = dict(cur, progress=r.get("progress"))
    return out


def model_ok() -> bool:
    if not llm.configured():
        return False
    try:
        llm.list_models()
        return True
    except Exception:
        pass
    try:
        llm.chat([{"role": "user", "content": "Reply with the word ok."}], max_tokens=8, timeout=60, think=False)
        return True
    except Exception:
        return False


def _needs_model(engine: str) -> bool:
    return engine == "pilot" or (engine == "all" and pilot.available())


def _sleep(seconds: float) -> bool:
    """Sleep in small steps. Returns False if a stop was asked for or the time limit passed."""
    end = time.time() + seconds
    while time.time() < end:
        if STATE["stop"] or (STATE["deadline"] and time.time() >= STATE["deadline"]):
            return False
        time.sleep(1)
    return True


def _table(hero_id: str, p: dict) -> tuple[list[str], int]:
    """Opponents for one run: the other saved decks first, then the precon seat(s)."""
    pod = max(2, min(4, int(p.get("pod_size") or 4)))
    others = [d["id"] for d in decks.list_decks() if d["id"] != hero_id]
    random.shuffle(others)
    precon = (p.get("precon") or "none") if (p.get("mode") or "rotate") == "rotate" else "none"     # the two random modes never seat precons
    pre_ids = [d["id"] for d in decks.list_precons()]
    seats: list[str] = []
    if precon == "random" and pre_ids:
        seats.append(random.choice(pre_ids))
    elif precon not in ("none", "random") and precon in pre_ids:
        seats.append(precon)
    mine = others[:max(0, pod - 1 - len(seats))]
    seats = mine + seats
    if precon == "random":                      # not enough saved decks to fill the table: more random precons
        while len(seats) < pod - 1 and pre_ids:
            c = random.choice(pre_ids)
            if c not in seats:
                seats.append(c)
    return seats, 1 + len(seats)


def _wait_for_model(reason: str) -> bool:
    STATE["outages"] += 1
    while True:
        STATE.update(phase="waiting", wait_until=time.time() + WAIT_SECONDS,
                     message=f"{reason} Everything played so far is saved. Trying again in 15 minutes.")
        STATE["log"].append({"t": time.time(), "kind": "wait", "text": reason})
        _save()
        if not _sleep(WAIT_SECONDS):
            return False
        if model_ok():
            STATE.update(wait_until=None, message="The model is answering again.")
            STATE["log"].append({"t": time.time(), "kind": "resume", "text": "The model is answering again."})
            return True
        reason = "The linked AI model is still not answering."


def _one_run(hero: dict, p: dict) -> str:
    """Play one run for one deck. Returns 'ok', 'outage' or 'stop'."""
    engine = p.get("engine") or "pilot"
    games = max(1, int(p.get("games") or 5))
    chosen = (p.get("mode") or "rotate") == "chosen"
    if chosen:      # the classic set-up: opponents the owner picked, or a fresh random table every game
        opps = [o for o in (p.get("opponents") or []) if decks.get_deck(o)]
        pod = max(2, min(4, int(p.get("pod_size") or 4)))
        if not opps and not p.get("random_opponents"):
            return "ok"
    else:
        opps, pod = _table(hero["id"], p)
        if not opps:
            return "ok"
    while any(r["status"] == "running" for r in jobs.RUNS.values()):      # never pile onto a run started by hand
        STATE.update(phase="queued", message="Waiting for another run to finish.")
        if not _sleep(10):
            return "stop"
    body = {"primary": hero["id"], "opponents": opps, "games": games, "engine": engine, "pod_size": pod,
            "parallel": int(p.get("parallel") or 0), "use_ai": bool(p.get("use_ai", True)), "gather": True,
            "combo_max": int(p.get("combo_max") or 0), "budget": p.get("budget") or "",
            "random_opponents": bool(chosen and p.get("random_opponents")),
            "engines": p.get("engines") or {"forge": {"games": games}, "pilot": {"games": games}, "fast": {"games": int(p.get("fast_games") or 2000)}}}
    if chosen or (p.get("mode") == "main"):       # a theme or strategy typed on the page applies to the one deck being tested
        for k in ("theme", "strategy"):
            if (p.get(k) or "").strip():
                body[k] = p[k].strip()
    run = jobs.start(body)
    rid = run["id"]
    STATE.update(phase="playing", current={"run": rid, "deck": hero["name"], "deck_id": hero["id"],
                          "opponents": [jobs_name(o) for o in opps] or (["random opponents each game"] if body["random_opponents"] else [])},
                 message=f"{hero['name']} is playing {games} game{'s' if games != 1 else ''}.")
    fails, last_ping, outcome = 0, time.time(), "ok"
    while True:
        r = jobs.RUNS.get(rid)
        if not r or r["status"] != "running":
            break
        if STATE["stop"] == "now" or (STATE["deadline"] and time.time() >= STATE["deadline"]):
            jobs.cancel(rid)
            outcome = "stop"
        elif _needs_model(engine) and time.time() - last_ping > 60 and outcome == "ok":
            last_ping = time.time()
            # the fast and Forge parts of an "all" run don't need the model; only watch it while the pilot plays
            if engine == "pilot" or (r.get("progress") or {}).get("phase") == "pilot":
                fails = 0 if model_ok() else fails + 1
                if fails >= 2:
                    jobs.cancel(rid)
                    outcome = "outage"
        time.sleep(2)
    r = jobs.RUNS.get(rid) or {}
    rep = r.get("report") or {}
    sims = rep.get("sims") or {}
    played = sum(s["games"] for s in sims.values())
    wins = sum(s["wins"] for s in sims.values())
    P = rep.get("pilot") or {}
    if outcome == "ok" and P.get("decisions") and P.get("fallbacks", 0) * 2 >= P["decisions"] and not model_ok():
        outcome = "outage"          # the run finished, but mostly on Forge's AI because the model wasn't answering
    STATE["runs"] += 1
    STATE["games"] += played
    STATE["log"].append({"t": time.time(), "kind": "run", "run": rid, "deck": hero["name"], "deck_id": hero["id"], "engine": engine,
                         "games": played, "wins": wins, "secs": jobs.took(r) or round(time.time() - (r.get("created") or time.time()), 1), "status": r.get("status"), "error": (r.get("error") or "")[:160],
                         "lessons": sum(len(v.get("lessons_deck") or []) for v in rep.get("reviews") or []),
                         "opponents": [jobs_name(o) for o in opps] or (["random opponents each game"] if body["random_opponents"] else [])})
    STATE["log"] = STATE["log"][-400:]
    STATE["current"] = None
    _save()
    return outcome


def jobs_name(deck_id: str) -> str:
    d = decks.get_deck(deck_id)
    return d["name"] if d else deck_id


def _loop():
    p = STATE["params"]
    engine = p.get("engine") or "pilot"
    try:
        while not STATE["stop"] and not (STATE["deadline"] and time.time() >= STATE["deadline"]):
            mine = decks.list_decks()
            if not mine and (p.get("mode") or "rotate") != "chosen":
                STATE["error"] = "There are no saved decks to gather data for."
                break
            mode = p.get("mode") or "rotate"
            if mode != "chosen" and len(mine) < 2 and ((p.get("precon") or "none") == "none" or mode != "rotate"):
                STATE["error"] = "Only one saved deck and no precon seat: nothing to play against."
                break
            if mode == "chosen":        # one deck against the opponents picked on the page (it may be a precon)
                full = decks.get_deck(p.get("primary") or "")
                order = [{"id": full["id"], "name": full["name"]}] if full else []
                if not order:
                    STATE["error"] = "The deck for this run no longer exists."
                    break
            elif mode == "main":        # one deck is always the tested deck; the other seats are drawn from the rest of My decks
                order = [d for d in mine if d["id"] == p.get("main_deck")]
                if not order:
                    STATE["error"] = "The main deck for this gather no longer exists."
                    break
            elif mode == "random":      # every seat, the tested deck included, is drawn at random from My decks
                order = [random.choice(mine)]
            else:
                order = mine[:]
                random.shuffle(order)
            for hero in order:
                if STATE["stop"] or (STATE["deadline"] and time.time() >= STATE["deadline"]):
                    break
                if _needs_model(engine) and not model_ok():
                    if not _wait_for_model("The linked AI model is not answering, so the AI pilot can't play."):
                        break
                try:        # a deck with no scan yet, or whose list changed, is scanned first so the pilot has its primer
                    from . import scan as _scan
                    full = decks.get_deck(hero["id"])
                    sv = _scan.view(full) if full else None
                    if full and llm.configured() and (not sv or sv.get("stale")):
                        STATE.update(phase="scanning", message=f"Scanning {hero['name']} before it plays.")
                        _scan.run(hero["id"])
                except Exception:
                    pass
                out = _one_run(hero, p)
                if out == "outage":
                    if not _wait_for_model("The linked AI model stopped answering during a run, so the run was stopped."):
                        break
                elif out == "stop":
                    break
            else:
                STATE["passes"] += 1
                _save()
                if not p.get("repeat", True):       # run once: one turn for every deck, or one run in the single-deck modes
                    break
    except Exception as ex:
        STATE["error"] = f"{type(ex).__name__}: {str(ex)[:200]}"
    finally:
        timed = bool(STATE["deadline"] and time.time() >= STATE["deadline"] and not STATE["stop"])
        STATE.update(running=False, phase="idle", current=None, wait_until=None, finished=time.time(),
                     message="Reached the time limit." if timed else ("Stopped." if STATE["stop"] else (STATE["error"] or "Finished.")))
        _save()


def start(params: dict) -> dict:
    with _lock:
        if STATE["running"]:
            return status()
        hours = float(params.get("hours") or 0)
        STATE.update(running=True, phase="starting", message="Starting.", params=params, started=time.time(),
                     deadline=(time.time() + hours * 3600) if hours > 0 else None, finished=None, passes=0, runs=0, games=0,
                     current=None, wait_until=None, outages=0, stop=None, log=[], error=None)
        _save()
        threading.Thread(target=_loop, daemon=True).start()
    return status()


def stop(now: bool = False) -> dict:
    if STATE["running"]:
        STATE["stop"] = "now" if now else (STATE["stop"] or "after")
        STATE["message"] = "Stopping now; finished games are kept." if now else "Stopping once the current run finishes."
    return status()


def resume_if_interrupted():
    """If the app restarted while a gather was going, carry on with the same settings and time limit."""
    try:
        saved = json.loads(FILE.read_text("utf-8"))
    except Exception:
        return
    if not saved.get("running") or STATE["running"]:
        return
    if saved.get("deadline") and time.time() >= saved["deadline"]:
        saved["running"] = False
        FILE.write_text(json.dumps(saved), "utf-8")
        return
    with _lock:
        STATE.update(running=True, phase="starting", message="Carrying on after the app restarted.", params=saved.get("params") or {},
                     started=saved.get("started"), deadline=saved.get("deadline"), finished=None, passes=saved.get("passes", 0),
                     runs=saved.get("runs", 0), games=saved.get("games", 0), outages=saved.get("outages", 0), log=saved.get("log") or [],
                     current=None, wait_until=None, stop=None, error=None)
        threading.Thread(target=_loop, daemon=True).start()
