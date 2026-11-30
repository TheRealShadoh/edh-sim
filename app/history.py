"""The one store of results. Every run writes, per engine, one row for each deck that sat at a
table (the tested deck and every opponent) plus that deck's per-card numbers. Everything the app
shows about a deck across runs is added up from these rows, so there is a single source of truth,
and deleting a run removes its rows. Stored in SQLite (data/history.db)."""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time

from . import config

_lock = threading.Lock()
REAL = ("forge", "pilot")
_ready = False


def _db() -> sqlite3.Connection:
    global _ready
    con = sqlite3.connect(str(config.DATA_DIR / "history.db"), timeout=30)
    con.row_factory = sqlite3.Row
    if not _ready:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS decks(deck_id TEXT PRIMARY KEY, name TEXT, commanders TEXT, last_run REAL);
            CREATE TABLE IF NOT EXISTS run_decks(run_id TEXT, deck_id TEXT, engine TEXT, role TEXT, games INTEGER, wins INTEGER, created REAL,
                PRIMARY KEY(run_id, deck_id, engine));
            CREATE TABLE IF NOT EXISTS run_cards(run_id TEXT, deck_id TEXT, engine TEXT, card TEXT, plays INTEGER, cast_wins INTEGER, round_sum REAL,
                PRIMARY KEY(run_id, deck_id, engine, card));
            CREATE INDEX IF NOT EXISTS run_decks_deck ON run_decks(deck_id);
            CREATE INDEX IF NOT EXISTS run_cards_deck ON run_cards(deck_id);
        """)
        _migrate(con)
        _backfill(con)
        _add_versions(con)
        con.commit()
        _ready = True
    return con


def _add_versions(con):
    """Each row carries the decklist version (a hash of the card list) that played it. Rows from before versions
    existed are filed under the list each deck has now, which is its first registered version."""
    cols = {r["name"] for r in con.execute("PRAGMA table_info(run_decks)")}
    if "ver" in cols:
        return
    con.execute("ALTER TABLE run_decks ADD COLUMN ver TEXT")
    con.execute("ALTER TABLE run_cards ADD COLUMN ver TEXT")
    try:
        from . import decks as _decks, versions
        for r in con.execute("SELECT DISTINCT deck_id FROM run_decks").fetchall():
            d = _decks.get_deck(r["deck_id"])
            if not d:
                continue
            v, _ = versions.ensure(d)
            con.execute("UPDATE run_decks SET ver=? WHERE deck_id=?", (v["hash"], r["deck_id"]))
            con.execute("UPDATE run_cards SET ver=? WHERE deck_id=?", (v["hash"], r["deck_id"]))
    except Exception:
        pass


def _migrate(con):
    """Earlier versions kept running totals with no run ids. Totals for decks that only ever sat as
    opponents are carried over as one 'earlier' entry; tested decks are rebuilt from their saved runs."""
    old = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='deck_engine'").fetchone()
    if not old:
        return
    cols = {r["name"] for r in con.execute("PRAGMA table_info(decks)")}
    opp_only = [r["deck_id"] for r in con.execute("SELECT deck_id FROM decks WHERE runs_hero=0")] if "runs_hero" in cols else []
    for deck_id in opp_only:
        for e in con.execute("SELECT engine, games, wins FROM deck_engine WHERE deck_id=?", (deck_id,)).fetchall():
            con.execute("INSERT OR IGNORE INTO run_decks(run_id, deck_id, engine, role, games, wins, created) VALUES(?,?,?,?,?,?,?)", ("earlier", deck_id, e["engine"], "opp", e["games"], e["wins"], 0))
        con.execute("INSERT OR IGNORE INTO run_cards(run_id, deck_id, engine, card, plays, cast_wins, round_sum) SELECT 'earlier', deck_id, engine, card, plays, cast_wins, round_sum FROM deck_cards WHERE deck_id=?", (deck_id,))
    con.executescript("DROP TABLE deck_engine; DROP TABLE deck_cards;")
    if "runs_hero" in cols:
        con.executescript("ALTER TABLE decks RENAME TO decks_old; CREATE TABLE decks(deck_id TEXT PRIMARY KEY, name TEXT, commanders TEXT, last_run REAL);"
                          "INSERT INTO decks SELECT deck_id, name, commanders, last_run FROM decks_old; DROP TABLE decks_old;")


def _backfill(con):
    """Make sure every saved run file is in the store (runs saved before the store existed)."""
    have = {r["run_id"] for r in con.execute("SELECT DISTINCT run_id FROM run_decks")}
    for p in config.RUNS_DIR.glob("*.json"):
        try:
            r = json.loads(p.read_text("utf-8"))
        except Exception:
            continue
        rep = r.get("report") or {}
        if r.get("id") in have or not rep.get("deck_id") or not rep.get("sims"):
            continue
        post_round_fix = "replays" in rep
        for eng, s in rep["sims"].items():
            con.execute("INSERT OR IGNORE INTO run_decks(run_id, deck_id, engine, role, games, wins, created) VALUES(?,?,?,?,?,?,?)",
                        (r["id"], rep["deck_id"], eng, "hero", s.get("games", 0), s.get("wins", 0), r.get("created", 0)))
            con.executemany("INSERT OR IGNORE INTO run_cards(run_id, deck_id, engine, card, plays, cast_wins, round_sum) VALUES(?,?,?,?,?,?,?)",
                            [(r["id"], rep["deck_id"], eng, name, c.get("cast", 0), round((c.get("cast_wr") or 0) * c.get("cast", 0)),
                              (c.get("avg_round") or 0) * c.get("cast", 0) if (post_round_fix or eng == "fast") else 0)
                             for name, c in (s.get("cards") or {}).items() if c.get("cast")])
        con.execute("INSERT INTO decks VALUES(?,?,?,?) ON CONFLICT(deck_id) DO UPDATE SET last_run=MAX(last_run, excluded.last_run)",
                    (rep["deck_id"], rep.get("deck_name") or rep["deck_id"], " + ".join((rep.get("stats") or {}).get("commanders", [])), r.get("created", 0)))


def impact(cast: int, cast_wins: int, games: int, wins: int, min_n: int = 8) -> dict | None:
    """Raw gap: how much more (or less) the deck wins in games where the card was cast than in
    games where it was not, with its standard error."""
    other = games - cast
    if cast < min_n or other < min_n or not games:
        return None
    p1, p0 = cast_wins / cast, (wins - cast_wins) / other
    p = wins / games
    se = math.sqrt(max(p * (1 - p), 1e-9) * (1 / cast + 1 / other))
    return {"lift": p1 - p0, "se": se, "wr_cast": round(p1, 4), "wr_not": round(p0, 4)}


def rate_deck(cards: dict[str, dict], games: int, wins: int, lands: set[str] | None = None) -> list[dict]:
    """Rate every card in one deck.

    Almost every card shows a positive raw gap, because a deck that survives longer casts more
    cards AND wins more. So each card is measured against the deck's typical card: `impact` is
    its gap minus the median gap of the deck's cards, and `score` is that in standard errors
    (a solid edge over many games outranks a huge one over a handful). This is correlation from
    game logs, not proof; treat it as a pointer to cards worth a closer look."""
    rows = []
    for name, c in cards.items():
        if lands and name in lands:
            continue
        im = impact(c["cast"], c["cast_wins"], games, wins)
        if im:
            rows.append(dict(im, name=name, cast=c["cast"]))
    if not rows:
        return []
    lifts = sorted(r["lift"] for r in rows)
    median = lifts[len(lifts) // 2]
    for r in rows:
        r["impact"] = round(r["lift"] - median, 4)
        r["score"] = round((r["lift"] - median) / r["se"], 2)
        r["lift"] = round(r["lift"], 4)
        r["se"] = round(r["se"], 4)
    rows.sort(key=lambda r: -r["score"])
    return rows


def rank_cards(cards: dict[str, dict], games: int, wins: int, lands: set[str] | None = None) -> dict:
    rows = rate_deck(cards, games, wins, lands)
    best = [r for r in rows if r["score"] > 0][:8]
    worst = [r for r in reversed(rows) if r["score"] < 0][:8]
    return {"best": best, "worst": worst, "most": best[0] if best else None, "rated": len(rows)}


def record(run_id: str, engine: str, table: dict, meta: dict, hero_id: str):
    """table: {deck_id: {"g", "w", "cast": {card: n}, "cast_w": {card: n}, "round": {card: sum}}}"""
    if not table:
        return
    with _lock:
        con = _db()
        try:
            now = time.time()
            for deck_id, d in table.items():
                m = meta.get(deck_id, {})
                con.execute("INSERT INTO decks(deck_id, name, commanders, last_run) VALUES(?,?,?,?) "
                            "ON CONFLICT(deck_id) DO UPDATE SET name=excluded.name, commanders=excluded.commanders, last_run=excluded.last_run",
                            (deck_id, m.get("name", deck_id), " + ".join(m.get("commanders", [])), now))
                ver = m.get("ver")
                con.execute("INSERT OR REPLACE INTO run_decks(run_id, deck_id, engine, role, games, wins, created, ver) VALUES(?,?,?,?,?,?,?,?)",
                            (run_id, deck_id, engine, "hero" if deck_id == hero_id else "opp", d["g"], d["w"], now, ver))
                con.executemany("INSERT OR REPLACE INTO run_cards(run_id, deck_id, engine, card, plays, cast_wins, round_sum, ver) VALUES(?,?,?,?,?,?,?,?)",
                                [(run_id, deck_id, engine, card, n, d["cast_w"].get(card, 0), d["round"].get(card, 0), ver) for card, n in d["cast"].items()])
            con.commit()
        finally:
            con.close()


def delete_run(run_id: str):
    with _lock:
        con = _db()
        try:
            con.execute("DELETE FROM run_decks WHERE run_id=?", (run_id,))
            con.execute("DELETE FROM run_cards WHERE run_id=?", (run_id,))
            con.commit()
        finally:
            con.close()


def delete_engine(run_id: str, engine: str):
    """Remove one engine's games from a run, for every deck that was in it."""
    with _lock:
        con = _db()
        try:
            con.execute("DELETE FROM run_decks WHERE run_id=? AND engine=?", (run_id, engine))
            con.execute("DELETE FROM run_cards WHERE run_id=? AND engine=?", (run_id, engine))
            con.commit()
        finally:
            con.close()


def run_engines(deck_id: str | None, engines: tuple[str, ...]) -> dict[tuple[str, str], dict]:
    """{(run_id, engine): {"games": games in that run on that engine, "decks": {deck_id: games}}} for the runs
    this deck took part in on these engines (as the tested deck or in any other seat); every run when deck_id is None."""
    marks = ",".join("?" * len(engines))
    with _lock:
        con = _db()
        try:
            if deck_id:
                keys = con.execute(f"SELECT DISTINCT run_id, engine FROM run_decks WHERE deck_id=? AND engine IN ({marks})", (deck_id, *engines)).fetchall()
            else:
                keys = con.execute(f"SELECT DISTINCT run_id, engine FROM run_decks WHERE engine IN ({marks})", engines).fetchall()
            out = {}
            for rid, eng in keys:
                rows = con.execute("SELECT deck_id, games FROM run_decks WHERE run_id=? AND engine=?", (rid, eng)).fetchall()
                out[(rid, eng)] = {"games": max((g for _, g in rows), default=0), "decks": {d: g for d, g in rows}}
            return out
        finally:
            con.close()


def _engines(which: str) -> tuple[str, ...]:
    return {"real": REAL, "forge": ("forge",), "pilot": ("pilot",), "fast": ("fast",)}.get(which, REAL + ("fast",))


_land_cache: set[str] | None = None


def _lands() -> set[str]:
    global _land_cache
    if _land_cache is None:
        from . import cards
        _land_cache = {c["name"] for c in cards.all_forge_cards() if c["is_land"]} | {c["front"] for c in cards.all_forge_cards() if c["is_land"]}
    return _land_cache


def _load(con, eng, role: str = "all", deck_id: str | None = None, vers: list[str] | None = None) -> dict[str, dict]:
    """{deck_id: {row, games, wins, cards}} added up over the chosen engines and role (hero/opp/all),
    and, for one deck, over the chosen decklist versions."""
    ph = ",".join("?" * len(eng))
    vfil = (" AND ver IN (" + ",".join("?" * len(vers)) + ")") if vers else ""
    where = f"engine IN ({ph})" + ("" if role == "all" else " AND role=?") + ("" if deck_id is None else " AND deck_id=?") + vfil
    args = tuple(eng) + (() if role == "all" else (role,)) + (() if deck_id is None else (deck_id,)) + tuple(vers or ())
    names = {r["deck_id"]: r for r in con.execute("SELECT * FROM decks")}
    out = {}
    for r in con.execute(f"SELECT deck_id, SUM(games) g, SUM(wins) w FROM run_decks WHERE {where} GROUP BY deck_id", args):
        if r["g"]:
            out[r["deck_id"]] = {"row": names.get(r["deck_id"]), "games": r["g"], "wins": r["w"], "cards": {}}
    cw = where.replace("role=?", "run_id || deck_id || engine IN (SELECT run_id || deck_id || engine FROM run_decks WHERE role=?)")
    for c in con.execute(f"SELECT deck_id, card, SUM(plays) n, SUM(cast_wins) cw, SUM(round_sum) rs FROM run_cards WHERE {cw} GROUP BY deck_id, card", args):
        if c["deck_id"] in out:
            out[c["deck_id"]]["cards"][c["card"]] = {"cast": c["n"], "cast_wins": c["cw"], "rs": c["rs"]}
    return out


def _run_counts(con) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in con.execute("SELECT deck_id, role, COUNT(DISTINCT run_id) n FROM run_decks GROUP BY deck_id, role"):
        out.setdefault(r["deck_id"], {"hero": 0, "opp": 0})[r["role"]] = r["n"]
    return out


def _commanders(deck_id: str) -> str:
    """Commander names from the deck itself, for rows recorded before the deck's commander was known."""
    try:
        from . import decks as _decks
        d = _decks.get_deck(deck_id)
        return " + ".join((d or {}).get("commanders") or [])
    except Exception:
        return ""


def decks(which: str = "real") -> list[dict]:
    """Every deck with results. The owner's decks show their current decklist version only."""
    con = _db()
    try:
        data = _load(con, _engines(which))
        counts = _run_counts(con)
        try:
            from . import decks as _decks, versions
            for d in _decks.list_decks():
                h = versions.current_hash(d["id"])
                if not h or d["id"] not in data:
                    continue
                cur = _load(con, _engines(which), "all", d["id"], [h]).get(d["id"])
                if cur:
                    data[d["id"]] = cur
                else:
                    data.pop(d["id"], None)
                c = {"hero": 0, "opp": 0}
                for r in con.execute("SELECT role, COUNT(DISTINCT run_id) n FROM run_decks WHERE deck_id=? AND ver=? GROUP BY role", (d["id"], h)):
                    c[r["role"]] = r["n"]
                counts[d["id"]] = c
        except Exception:
            pass
    finally:
        con.close()
    lands = _lands()
    out = []
    for deck_id, d in data.items():
        r = d["row"]
        rk = rank_cards(d["cards"], d["games"], d["wins"], lands)
        c = counts.get(deck_id, {"hero": 0, "opp": 0})
        out.append({"deck_id": deck_id, "name": r["name"] if r else deck_id, "commanders": (r["commanders"] if r else "") or _commanders(deck_id),
                    "runs": c["hero"] + c["opp"], "runs_hero": c["hero"], "runs_opp": c["opp"], "games": d["games"], "wins": d["wins"],
                    "win_rate": round(d["wins"] / d["games"], 4), "last_run": r["last_run"] if r else 0,
                    "best": rk["most"], "worst": rk["worst"][0] if rk["worst"] else None})
    out.sort(key=lambda x: -x["games"])
    return out


def deck(deck_id: str, which: str = "real", role: str = "all", vers: list[str] | None = None) -> dict | None:
    """One deck's record. `vers` limits it to those decklist versions (hashes); None means every version."""
    con = _db()
    try:
        row = con.execute("SELECT * FROM decks WHERE deck_id=?", (deck_id,)).fetchone()
        if not row:
            return None
        vfil = (" AND ver IN (" + ",".join("?" * len(vers)) + ")") if vers else ""
        va = tuple(vers or ())
        per = [dict(r) for r in con.execute("SELECT engine, role, SUM(games) games, SUM(wins) wins, COUNT(DISTINCT run_id) runs "
                                            f"FROM run_decks WHERE deck_id=?{vfil} GROUP BY engine, role", (deck_id,) + va)]
        d = _load(con, _engines(which), role, deck_id, vers).get(deck_id)
        counts = {"hero": 0, "opp": 0}
        for r in con.execute(f"SELECT role, COUNT(DISTINCT run_id) n FROM run_decks WHERE deck_id=?{vfil} GROUP BY role", (deck_id,) + va):
            counts[r["role"]] = r["n"]
        run_ids = [r["run_id"] for r in con.execute(f"SELECT DISTINCT run_id FROM run_decks WHERE deck_id=? AND role='hero'{vfil}", (deck_id,) + va)]
        opp_ids = [r["run_id"] for r in con.execute(f"SELECT DISTINCT run_id FROM run_decks WHERE deck_id=? AND role='opp'{vfil}", (deck_id,) + va)]
    finally:
        con.close()
    base = {"deck_id": deck_id, "name": row["name"], "commanders": row["commanders"] or _commanders(deck_id), "runs_hero": counts["hero"],
            "runs_opp": counts["opp"], "engines": per, "hero_run_ids": run_ids, "opp_run_ids": opp_ids}
    if not d:
        return dict(base, games=0, wins=0, win_rate=None, best=[], worst=[], cards=[], impact={"best": [], "worst": [], "most": None, "rated": 0})
    lands = _lands()
    rated = {r["name"]: r for r in rate_deck(d["cards"], d["games"], d["wins"], lands)}
    rows = []
    for name, c in d["cards"].items():
        if name in lands or not c["cast"]:
            continue
        r = rated.get(name)
        rows.append({"name": name, "cast": c["cast"], "cast_rate": round(c["cast"] / d["games"], 4),
                     "wr_cast": round(c["cast_wins"] / c["cast"], 4) if c["cast"] else None,
                     "avg_round": round(c["rs"] / c["cast"], 1) if c["cast"] and c["rs"] else None,
                     "impact": r["impact"] if r else None, "score": r["score"] if r else None})
    rows.sort(key=lambda r: -(r["score"] if r["score"] is not None else -99))
    rk = rank_cards(d["cards"], d["games"], d["wins"], lands)
    return dict(base, games=d["games"], wins=d["wins"], win_rate=round(d["wins"] / d["games"], 4),
                best=rk["best"], worst=rk["worst"], impact=rk, cards=rows)


def overall(which: str = "real", limit: int = 40) -> dict:
    """Cards ranked across every deck they have appeared in: each deck's rating for the card,
    combined with more weight on decks where it has more games behind it."""
    con = _db()
    try:
        data = _load(con, _engines(which))
    finally:
        con.close()
    lands = _lands()
    agg: dict[str, dict] = {}
    for d in data.values():
        for r in rate_deck(d["cards"], d["games"], d["wins"], lands):
            w = 1 / max(r["se"], 1e-6) ** 2
            a = agg.setdefault(r["name"], {"w": 0.0, "wi": 0.0, "cast": 0, "decks": 0})
            a["w"] += w
            a["wi"] += w * r["impact"]
            a["cast"] += r["cast"]
            a["decks"] += 1
    rows = [{"name": n, "decks": a["decks"], "cast": a["cast"], "impact": round(a["wi"] / a["w"], 4),
             "score": round(a["wi"] / math.sqrt(a["w"]), 2)} for n, a in agg.items() if a["w"] > 0]
    rows.sort(key=lambda r: -r["score"])
    return {"best": [r for r in rows if r["score"] > 0][:limit], "worst": [r for r in reversed(rows) if r["score"] < 0][:limit],
            "cards_rated": len(rows), "decks": len(data), "games": sum(d["games"] for d in data.values())}
