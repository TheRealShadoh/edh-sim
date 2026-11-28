"""Everything about one deck across all its runs, for the single deck-results page.

Totals, win rates and per-card numbers come from the results store (history.py), which holds one
row per run, engine and deck. For runs where the deck was the one under test, the saved run
reports add detail the store doesn't keep: matchups, game length, hand and mana numbers, and
review findings. Both are keyed by run, so they always describe the same set of runs."""
from __future__ import annotations

import json

from . import analysis, config, decks, history, jobs

ENGINES = {"real": ("forge", "pilot"), "forge": ("forge",), "pilot": ("pilot",), "fast": ("fast",), "all": ("forge", "pilot", "fast")}


def _run(run_id: str) -> dict | None:
    p = config.RUNS_DIR / f"{run_id}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return None


MIN_REAL = 20      # below this many real games, the pooled view leans on fast-model games too


def pooled(deck_id: str, res: dict | None = None, st: dict | None = None, base: dict | None = None) -> dict | None:
    """Strengths, weaknesses and cuts worked out from the deck's whole record instead of one run.

    Real games (Forge and AI pilot) are used when there are at least MIN_REAL of them; otherwise every
    engine is pooled. Hand and mana numbers only the fast model measures are always taken from it.
    `base` is the newest run report: its combo check and plan (which depend on the list, not on results) carry over."""
    deck = decks.get_deck(deck_id)
    if not deck:
        return None
    res = res or decks.resolve(deck)
    theme = deck.get("theme", "")
    st = st or analysis.deck_stats(res, theme)
    real = compile_deck(deck_id, "real", "all", _pooled=False)
    everything = compile_deck(deck_id, "all", "all", _pooled=False)
    use_real = bool(real and real["games"] >= MIN_REAL)
    C = real if use_real else everything
    if not C or not C["games"]:
        return None
    metrics = dict((everything or {}).get("metrics") or {})
    metrics.update(C.get("metrics") or {})
    sim = {"engine": "pooled", "games": C["games"], "wins": C["wins"], "win_rate": C["win_rate"], "ci": C["ci"],
           "avg_pod_size": C["avg_pod_size"], "avg_turns": C["avg_turns"], "avg_win_turn": C["avg_win_turn"], "metrics": metrics,
           "by_opponent": {o["name"]: o for o in C["by_opponent"]}, "lost_to": C["lost_to"],
           "cards": {c["name"]: {"cast": c["cast"], "seen": c["cast"], "cast_wr": c["wr_cast"], "avg_round": c["avg_round"], "impact": c["impact"]}
                     for c in C["cards"]}}
    ins = analysis.insights(st, sim)
    combos = (base or {}).get("combos") or {}
    plan = (base or {}).get("plan") or {}
    for v in (combos.get("violations") or [])[:1]:
        ins["weaknesses"].insert(0, {"title": f"{len(combos['violations'])} infinite combo(s) break your {combos.get('max_cards')}-card rule",
                                     "detail": "; ".join(" + ".join(x["cards"]) for x in combos["violations"][:4])})
    pieces = {}
    for v in combos.get("violations") or []:
        for n in v.get("cards", []):
            pieces.setdefault(n, "part of an infinite combo that breaks your rule: " + " + ".join(v["cards"]))
    cuts = analysis.suggest_cuts(res, st, sim, theme, pieces)
    protected = {r["name"] for r in plan.get("cards") or []}
    cuts = [c for c in cuts if c["name"] not in protected or c["name"] in pieces]
    eng = (real if use_real else everything)["per_engine"]
    return {"sim": sim, "insights": ins, "cuts": cuts,
            "basis": {"games": C["games"], "wins": C["wins"], "real_only": use_real, "runs_hero": C["runs_hero"], "runs_opp": C["runs_opp"],
                      "engines": {k: v["games"] for k, v in eng.items()}, "rated_cards": (C.get("impact") or {}).get("rated", 0)}}


def _run_report(run_id: str) -> dict:
    return ((_run(run_id) or {}).get("report")) or {}


def compile_deck(deck_id: str, which: str = "real", role: str = "all", _pooled: bool = True) -> dict | None:
    engines = ENGINES.get(which, ENGINES["real"])
    role = role if role in ("all", "hero", "opp") else "all"
    base = history.deck(deck_id, which, role)
    deck = decks.get_deck(deck_id)
    if not base and not deck:
        return None
    if not base:
        base = {"deck_id": deck_id, "name": deck["name"], "commanders": " + ".join(deck.get("commanders", [])), "runs_hero": 0, "runs_opp": 0,
                "engines": [], "hero_run_ids": [], "games": 0, "wins": 0, "win_rate": None, "cards": [],
                "impact": {"best": [], "worst": [], "most": None, "rated": 0}}
    per_engine: dict[str, dict] = {}
    for e in base["engines"]:
        if role != "all" and e["role"] != role:
            continue
        pe = per_engine.setdefault(e["engine"], {"games": 0, "wins": 0, "runs": 0})
        pe["games"] += e["games"]; pe["wins"] += e["wins"]; pe["runs"] += e["runs"]
    by_role = {"hero": {"games": 0, "wins": 0}, "opp": {"games": 0, "wins": 0}}
    for e in base["engines"]:
        if e["engine"] in engines:
            by_role[e["role"]]["games"] += e["games"]; by_role[e["role"]]["wins"] += e["wins"]

    # detail from the saved reports of runs where this deck was under test
    tot = {"turns": 0.0, "turn_games": 0, "win_turns": 0.0, "win_turn_games": 0, "pod": 0.0, "pod_games": 0, "draws": 0}
    weighted: dict[str, list[float]] = {}
    by_opp: dict[str, dict] = {}
    lost_to: dict[str, int] = {}
    hist: dict[str, int] = {}
    run_rows, mistakes = [], []
    replays, reviews, latest = [], [], None
    pil = {"decisions": 0, "overrides": 0, "fallbacks": 0, "secs": 0.0, "model": "", "runs": 0}
    newest = 0
    for run_id in base["hero_run_ids"]:        # recommendations come from the newest run that tested this deck, whatever the filter
        r = _run(run_id)
        rep_ = (r or {}).get("report") or {}
        if rep_.get("sims") and (r.get("created") or 0) >= newest:
            newest = r.get("created") or 0
            latest = {"run": r["id"], "created": r.get("created"), "engine": (rep_.get("sim") or {}).get("engine"),
                      "games": (rep_.get("sim") or {}).get("games"),
                      "ai_pooled": bool(rep_.get("pooled")),
                      **{k: rep_.get(k) for k in ("insights", "cuts", "adds", "combos", "plan", "ai", "ai_model", "ai_error")}}
    if role in ("all", "hero"):
        for run_id in base["hero_run_ids"]:
            r = _run(run_id)
            rep = (r or {}).get("report") or {}
            if not rep.get("sims"):
                continue
            post_round_fix = "replays" in rep
            row = {"id": r["id"], "created": r.get("created"), "engines": [], "random_opponents": rep.get("random_opponents", 0)}
            for eng, s in rep["sims"].items():
                if eng not in engines:
                    continue
                g = s["games"]
                row["engines"].append({"engine": eng, "games": g, "wins": s["wins"], "win_rate": s["win_rate"]})
                tot["draws"] += s.get("draws", 0)
                tot["pod"] += (s.get("avg_pod_size") or 4) * g; tot["pod_games"] += g
                if post_round_fix or eng == "fast":
                    tot["turns"] += (s.get("avg_turns") or 0) * g; tot["turn_games"] += g
                    if s.get("avg_win_turn") and s["wins"]:
                        tot["win_turns"] += s["avg_win_turn"] * s["wins"]; tot["win_turn_games"] += s["wins"]
                    for k, v in (s.get("turn_hist") or {}).items():
                        hist[k] = hist.get(k, 0) + v
                for k, v in (s.get("metrics") or {}).items():
                    if v is not None and isinstance(v, (int, float)) and (k.endswith(("_rate", "_efficiency")) or k in ("avg_commander_turn", "avg_lands_t4")):
                        w = weighted.setdefault(k, [0.0, 0.0])
                        w[0] += v * g; w[1] += g
                for o in (s.get("by_opponent") or {}).values():
                    b = by_opp.setdefault(o["name"], {"name": o["name"], "games": 0, "wins": 0})
                    b["games"] += o["games"]; b["wins"] += o["wins"]
                for name, n in (s.get("lost_to") or {}).items():
                    lost_to[name] = lost_to.get(name, 0) + n
            if row["engines"]:
                run_rows.append(row)
                for x in rep.get("replays") or []:
                    if x.get("engine") in engines:
                        replays.append(dict(x, run=r["id"], created=r.get("created")))
                for v in rep.get("reviews") or []:
                    if v.get("engine", "pilot" if rep.get("pilot") else "forge") in engines:
                        reviews.append(dict(v, run=r["id"], created=r.get("created")))
                P = rep.get("pilot")
                if P and "pilot" in engines:
                    pil["runs"] += 1; pil["model"] = pil["model"] or P.get("model", "")
                    for k in ("decisions", "overrides", "fallbacks"):
                        pil[k] += P.get(k) or 0
                    pil["secs"] += (P.get("avg_seconds") or 0) * (P.get("decisions") or 0)
                for v in rep.get("reviews") or []:
                    if v.get("engine") in engines:
                        for m in v.get("mistakes") or []:
                            mistakes.append(dict(m, run=r["id"], game=v.get("game"), engine=v.get("engine"), created=r.get("created")))
    if role in ("all", "opp"):       # reviews written from this deck's seat when it sat as an AI-piloted opponent
        for run_id in base.get("opp_run_ids") or []:
            r = _run(run_id)
            rep = (r or {}).get("report") or {}
            for v in rep.get("opp_reviews") or []:
                if v.get("deck_id") == deck_id and v.get("engine") in engines:
                    reviews.append(dict(v, run=r["id"], created=r.get("created"), as_opponent=True))
                    for m in v.get("mistakes") or []:
                        mistakes.append(dict(m, run=r["id"], game=v.get("game"), engine=v.get("engine"), created=r.get("created")))
    run_rows.sort(key=lambda r: -(r["created"] or 0))
    identity, commanders = [], [c for c in (base.get("commanders") or "").split(" + ") if c]
    st = None
    if deck:
        res = decks.resolve(deck)
        st = analysis.deck_stats(res, deck.get("theme", ""))
        identity, commanders = st["identity"], st["commanders"] or commanders
        if _pooled:
            try:
                pv = pooled(deck_id, res, st, _run_report(latest["run"]) if latest and latest.get("run") else None)
            except Exception:
                pv = None
            if pv:      # strengths, weaknesses and cuts come from the whole record, not one run
                latest = dict(latest or {"run": None, "adds": [], "combos": None, "plan": None},
                              insights=pv["insights"], cuts=pv["cuts"], pooled=pv["basis"])
        if not latest:      # never run as the tested deck: read the list itself
            try:
                latest = {"run": None, "insights": analysis.insights(st, None),
                          "cuts": analysis.suggest_cuts(res, st, None, deck.get("theme", ""), {}), "adds": [], "combos": None, "plan": None}
            except Exception:
                latest = None
    replays.sort(key=lambda x: (-(x.get("created") or 0), x.get("n", 0)))
    reviews.sort(key=lambda x: (-(x.get("created") or 0), x.get("game", 0)))
    g = base["games"]
    return {
        "deck_id": deck_id, "name": (deck or {}).get("name") or base["name"], "filter": which, "role": role,
        "available": sorted({e["engine"] for e in base["engines"]}), "per_engine": per_engine, "by_role": by_role,
        "runs_hero": base["runs_hero"], "runs_opp": base["runs_opp"],
        "identity": identity, "commanders": commanders,
        "games": g, "wins": base["wins"], "win_rate": base["win_rate"], "ci": jobs.wilson(base["wins"], g) if g else None,
        "impact": base["impact"], "cards": base["cards"],
        "runs": run_rows, "draws": tot["draws"],
        "avg_pod_size": round(tot["pod"] / tot["pod_games"], 2) if tot["pod_games"] else 4,
        "avg_turns": round(tot["turns"] / tot["turn_games"], 1) if tot["turn_games"] else None,
        "avg_win_turn": round(tot["win_turns"] / tot["win_turn_games"], 1) if tot["win_turn_games"] else None,
        "metrics": {k: round(v[0] / v[1], 4) for k, v in weighted.items() if v[1]},
        "by_opponent": sorted(by_opp.values(), key=lambda o: o["wins"] / o["games"] if o["games"] else 0),
        "lost_to": dict(sorted(lost_to.items(), key=lambda t: -t[1])[:15]),
        "turn_hist": dict(sorted(hist.items(), key=lambda t: int(t[0]))),
        "stats": st, "latest": latest, "replays": replays[:60], "reviews": reviews[:40],
        "pilot": ({"model": pil["model"], "runs": pil["runs"], "decisions": pil["decisions"], "overrides": pil["overrides"], "fallbacks": pil["fallbacks"],
                   "avg_seconds": round(pil["secs"] / pil["decisions"], 1) if pil["decisions"] else None} if pil["runs"] else None),
        "mistakes": sorted(mistakes, key=lambda m: -(m.get("created") or 0))[:20],
    }
