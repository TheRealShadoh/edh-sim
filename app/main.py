"""EDH deck simulator: web API."""
from __future__ import annotations

import re

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import agent, analysis, art, autofill, brackets, cards, compiled, config, deckcheck, decks, forge, gather, history, ignored, jobs, llm, pilot, scan, versions

app = FastAPI(title="EDH Deck Simulator")


@app.get("/api/status")
def status():
    s = config.load_settings()
    return {"forge": forge.info(), "cpus": jobs.cpu_count(),
            "default_parallel": {"fast": jobs.default_parallel("fast"), "forge": jobs.default_parallel("forge"), "pilot": jobs.default_parallel("pilot")},
            "ai": {"configured": llm.configured(), "model": s["ai_model"], "base_url": s["ai_base_url"]},
            "online": config.ALLOW_NETWORK, "precons": len(decks.list_precons()),
            "pilot": {"available": pilot.available(), "jar": bool(pilot.jar_path())}}


# ------------------------------------------------------------ decks
@app.get("/api/decks")
def list_decks():
    mine, pre = decks.list_decks(), decks.list_precons()
    for d in mine:                      # scan state for the Decks page: "ok", "stale" (list changed since), or absent
        try:
            full = decks.get_deck(d["id"])
            sv = scan.view(full) if full else None
            d["scan"] = ("stale" if sv.get("stale") else "ok") if sv else ""
        except Exception:
            d["scan"] = ""
    have = {p.stem for p in scan.DIR.glob("*.json")} if scan.DIR.exists() else set()
    for d in pre:
        d["scan"] = "ok" if re.sub(r"[^\w.-]+", "_", d["id"]) in have else ""
    st = scan.status()
    return {"decks": mine, "precons": pre, "scanning": [st["deck"]] + st["queued"] if st["running"] else []}


@app.post("/api/decks")
def create_deck(body: dict = Body(...)):
    text, url = (body.get("text") or "").strip(), (body.get("url") or "").strip()
    try:
        if url:
            d = decks.import_url(url)
        elif text:
            d = decks.parse_text(text)
        else:
            raise ValueError("Paste a decklist, upload a file, or give a link.")
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    except Exception as ex:
        raise HTTPException(502, f"Couldn't fetch that link ({type(ex).__name__}). Try pasting the exported list instead.")
    if not d["cards"]:
        raise HTTPException(400, "No cards were found in that list.")
    try:
        typed = decks.split_commanders(body.get("commander") or "")
        if typed:                                   # the commander field wins over anything marked in the list
            d["commanders"] = typed
            have = {c["name"].split(" // ")[0].lower() for c in d["cards"]}
            d["cards"] = [{"name": n, "qty": 1} for n in typed if n.split(" // ")[0].lower() not in have] + d["cards"]
        if d.get("commanders"):
            d["commanders"] = decks.check_commanders(d["commanders"])
        else:
            d["commanders"] = decks.guess_commander(d)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    generic = (d.get("name") or "").strip().lower() in ("", "untitled deck", "deck", "pasted deck", "my deck", "new deck")
    if body.get("name"):
        d["name"] = body["name"]
    elif generic and d.get("commanders"):
        d["name"] = " and ".join(c.split(" // ")[0].split(",")[0] for c in d["commanders"])
    d["theme"] = body.get("theme", "")
    d["strategy"] = body.get("strategy", "")
    saved = decks.save_deck(d)
    if saved.get("deckcheck_url"):
        try:
            deckcheck.refresh(saved["id"], saved["deckcheck_url"])
        except Exception:
            pass
    if d["strategy"] or d["theme"]:
        agent.save(saved["id"], saved["name"], strategy=d["strategy"], theme=d["theme"])
    return deck_detail(saved["id"])


@app.get("/api/deck")
def deck_detail(id: str, theme: str | None = None):
    d = decks.get_deck(id)
    if not d:
        raise HTTPException(404, "Deck not found")
    res = decks.resolve(d)
    stats = analysis.deck_stats(res, theme if theme is not None else d.get("theme", ""))
    legends = [e["name"] for e in res["entries"]
               if "Legendary" in e["card"]["supertypes"] and ("Creature" in e["card"]["types"] or "can be your commander" in e["card"]["oracle"].lower())]
    return {"deck": {k: d.get(k) for k in ("id", "name", "commanders", "theme", "strategy", "source", "precon", "commander_face", "deckcheck_url")},
            "deckcheck": deckcheck.view(d), "bracket": brackets.estimate(res, allow_network=config.ALLOW_NETWORK),
            "scan": scan.view(d), "ignored": ignored.load(id), "versions": versions.history(id),
            "two_sided": [e["name"] for e in res["entries"] if e["commander"] and "\n//\n" in (e["card"].get("oracle") or "")],
            "stats": stats, "legends": legends, "agent": _agent_view(id, d),
            "insights": analysis.insights(stats, None),
            "text": "\n".join(f"{c['qty']} {c['name']}" for c in d["cards"])}


def _agent_view(deck_id: str, d: dict) -> dict:
    sec = agent.load(deck_id, d)
    return {"strategy": sec["Strategy"], "theme": sec["Theme"], "plan": sec["Plan"], "lessons": sec["Lessons learned"],
            "record": sec["Track record"], "file": str(agent.path(deck_id)), "exists": bool(sec.get("exists")),
            "auto": sec.get("auto", ""), "lesson_mode": agent.lesson_mode(deck_id), "pending": agent.pending_lessons(deck_id)}


@app.get("/api/agent")
def get_agent(deck: str):
    d = decks.get_deck(deck)
    if not d:
        raise HTTPException(404, "Deck not found")
    return dict(_agent_view(deck, d), name=d["name"], markdown=agent.raw(deck))


@app.post("/api/agent/condense")
def condense_agent(deck: str):
    d = decks.get_deck(deck)
    if not d:
        raise HTTPException(404, "Deck not found")
    out = agent.condense_now(deck, d["name"])
    return dict(get_agent(deck), condensed=out)


@app.put("/api/agent")
def put_agent(deck: str, body: dict = Body(...)):
    """Save strategy, theme and/or lessons for any deck (precons included), or the whole file as markdown."""
    d = decks.get_deck(deck)
    if not d:
        raise HTTPException(404, "Deck not found")
    if body.get("markdown") is not None:
        agent.save_raw(deck, d["name"], body["markdown"])
    else:
        agent.save(deck, d["name"], strategy=body.get("strategy"), theme=body.get("theme"), lessons=body.get("lessons"))
    return get_agent(deck)


@app.put("/api/deck")
def update_deck(id: str, body: dict = Body(...)):
    d = decks._get_deck(id)
    if not d or d.get("precon"):
        raise HTTPException(404, "Deck not found (precons are read-only; save a copy first)")
    versions.ensure(d)                      # make sure the list as it stands is on record before it changes
    if body.get("text"):
        parsed = decks.parse_text(body["text"])
        d["cards"] = parsed["cards"]
        if parsed["commanders"]:
            d["commanders"] = parsed["commanders"]
    for k in ("name", "theme", "strategy", "commander_face", "deckcheck_url"):
        if k in body:
            d[k] = body[k]
    if "deckcheck_url" in body and not (body["deckcheck_url"] or "").strip():
        deckcheck.forget(d["id"])
    if "commanders" in body:
        d["commanders"] = [c for c in body["commanders"] if c]
    decks.save_deck(d)
    if "theme" in body or "strategy" in body or "lessons" in body:
        agent.save(id, d["name"], strategy=body.get("strategy"), theme=body.get("theme"), lessons=body.get("lessons"))
    changed = _list_changed(id)
    out = deck_detail(id)
    out["list_change"] = changed
    return out


def _list_changed(deck_id: str) -> dict | None:
    """After a save: if the card list is different, start a new version (old results are archived under the old one),
    drop what referred to removed cards, rescan and play a quick test."""
    d = decks.get_deck(deck_id)
    if not d:
        return None
    cur, prev = versions.ensure(d)
    if not prev:
        return None
    info = versions.on_change(deck_id, prev, cur)
    return dict(info, version=cur["n"], previous=prev["n"])


@app.post("/api/deck/copy")
def copy_deck(id: str):
    d = decks.get_deck(id)
    if not d:
        raise HTTPException(404, "Deck not found")
    new = {"name": d["name"] + (" (copy)" if not d.get("precon") else ""), "commanders": d.get("commanders", []),
           "cards": d["cards"], "theme": d.get("theme", ""), "strategy": d.get("strategy", ""), "source": d.get("source", "")}
    return deck_detail(decks.save_deck(new)["id"])


@app.delete("/api/deck")
def remove_deck(id: str):
    if not decks.delete_deck(id):
        raise HTTPException(404, "Deck not found")
    return {"ok": True}


# ------------------------------------------------------------ runs
@app.post("/api/runs")
def start_run(body: dict = Body(...)):
    if not body.get("primary") or not (body.get("opponents") or body.get("random_opponents")):
        raise HTTPException(400, "Choose a primary deck and at least one opposing deck.")
    return jobs.start(body)


@app.get("/api/runs")
def list_runs():
    return {"runs": jobs.history()}


@app.get("/api/run")
def get_run(id: str):
    r = jobs.get(id)
    if not r:
        raise HTTPException(404, "Run not found")
    did = (r.get("report") or {}).get("deck_id")
    if did:
        r = dict(r, ignored=ignored.load(did))      # recommendations the owner has since declined
    return r


@app.get("/api/run/live")
def run_live(id: str):
    return jobs.live(id)


@app.get("/api/run/replay")
def run_replay(id: str, n: int = 0):
    r = jobs.replay(id, n)
    if not r:
        raise HTTPException(404, "Replay not found")
    return r


@app.get("/api/art")
def card_art(name: str, v: str = "art"):
    u = art.url(name, v if v in ("art", "normal", "small") else "art")
    if not u:
        return Response(status_code=404, headers={"Cache-Control": "max-age=600"})
    return RedirectResponse(u, status_code=302, headers={"Cache-Control": "public, max-age=604800"})


@app.post("/api/run/cancel")
def cancel_run(id: str):
    return {"ok": jobs.cancel(id)}


@app.delete("/api/run")
def delete_run(id: str):
    return {"ok": jobs.delete(id)}


# ------------------------------------------------------------ AI pilot + history
@app.post("/api/pilot/decide")
def pilot_decide(body: dict = Body(...)):
    return Response(pilot.decide(body), media_type="text/plain")


@app.get("/api/pilot/notes")
def pilot_notes(deck: str | None = None):
    return pilot.read_notes(deck)


@app.put("/api/pilot/notes")
def pilot_notes_save(body: dict = Body(...)):
    if body.get("deck"):
        dk = decks.get_deck(body["deck"])
        agent.save(body["deck"], dk["name"] if dk else body["deck"], lessons=body.get("text", ""))
    else:
        pilot.write_notes("soul", body.get("text", ""))
    return {"ok": True}


@app.get("/api/compiled")
def compiled_deck(id: str, engines: str = "real", role: str = "all", ver: str = "current"):
    d = compiled.compile_deck(id, engines, role, ver=ver)
    if not d:
        raise HTTPException(404, "No runs for that deck yet")
    dk = decks.get_deck(id)
    d["agent"] = _agent_view(id, dk) if dk else None
    d["deckcheck"] = deckcheck.view(dk) if dk else None
    d["scan"] = scan.view(dk) if dk else None
    d["versions"] = [{k: v.get(k) for k in ("n", "created", "count", "added", "removed")} for v in versions.load(id)][::-1]
    d["ignored"] = ignored.load(id)
    try:
        res = decks.resolve(dk) if dk else None
        d["bracket"] = brackets.estimate(res, (d.get("latest") or {}).get("combos"), allow_network=config.ALLOW_NETWORK) if res else None
    except Exception:
        d["bracket"] = None
    return d


@app.get("/api/scan")
def scan_status():
    return scan.status()


@app.post("/api/scan")
def scan_start(id: str = "", scope: str = ""):
    """Scan one deck, or every deck under My decks (scope=mine), in the background."""
    if not llm.configured():
        raise HTTPException(400, "Link an AI model in Settings first.")
    ids = [x["id"] for x in decks.list_decks()] if scope == "mine" else ([id] if decks.get_deck(id) else [])
    if not ids:
        raise HTTPException(404, "No such deck.")
    return scan.start(ids)


@app.post("/api/lessons/audit")
def lessons_audit(deck: str):
    d = decks.get_deck(deck)
    if not d:
        raise HTTPException(404, "No such deck.")
    if not llm.configured():
        raise HTTPException(400, "Link an AI model in Settings first.")
    return agent.audit_lessons(deck, d["name"])


@app.post("/api/lessons/mode")
def lessons_mode(body: dict = Body(...)):
    """How a deck treats lessons from game reviews: auto, approve or off ("default" follows Settings)."""
    d = decks.get_deck(body.get("deck") or "")
    if not d:
        raise HTTPException(404, "No such deck.")
    return {"mode": agent.set_lesson_mode(d["id"], str(body.get("mode") or "default")), "pending": agent.pending_lessons(d["id"])}


@app.post("/api/lessons/pending")
def lessons_pending(body: dict = Body(...)):
    """Accept or reject lessons held for approval. {"deck", "approve": bool, "lessons": [...] or omitted for all}."""
    d = decks.get_deck(body.get("deck") or "")
    if not d:
        raise HTTPException(404, "No such deck.")
    ls = body.get("lessons")
    return {"pending": agent.resolve_pending(d["id"], d["name"], ls if isinstance(ls, list) else None, bool(body.get("approve")))}


@app.get("/api/lessons/removed")
def lessons_removed(deck: str):
    return {"removed": agent.removed_lessons(deck)}


@app.get("/api/data/clear")
def data_clear_preview(which: str, deck: str = ""):
    """What a clear would remove, for the confirmation step."""
    try:
        plan = jobs.clear_plan(deck or None, which)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    plan.pop("keys", None)
    return plan


@app.post("/api/data/clear")
def data_clear(body: dict = Body(...)):
    """Delete results for one deck (and the same games from every other deck that was in them) or for all decks.
    Needs {"confirm": "delete"}."""
    if str(body.get("confirm", "")).strip().lower() != "delete":
        raise HTTPException(400, 'Type "delete" to confirm.')
    try:
        return jobs.clear_data((body.get("deck") or "").strip() or None, str(body.get("which", "")))
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.get("/api/policy")
def policy_get(deck: str):
    from . import policy
    d = decks.get_deck(deck)
    if not d:
        raise HTTPException(404, "No such deck.")
    return policy.summary(deck, (d.get("strategy") or "").strip())


@app.delete("/api/policy")
def policy_forget(deck: str):
    """Throw away what the pilot has learned to answer without asking for this deck."""
    from . import policy
    policy.forget(deck)
    return {"ok": True}


@app.post("/api/lessons/restore")
def lessons_restore(body: dict = Body(...)):
    d = decks.get_deck(body.get("deck") or "")
    if not d or not body.get("lesson"):
        raise HTTPException(400, "Need a deck and a lesson.")
    return {"removed": agent.restore_lesson(d["id"], d["name"], body["lesson"])}


@app.get("/api/ignored")
def ignored_list(deck: str):
    return {"ignored": ignored.load(deck)}


@app.post("/api/ignored")
def ignored_add(body: dict = Body(...)):
    if not body.get("deck") or body.get("kind") not in ("cut", "add") or not body.get("card"):
        raise HTTPException(400, "Need a deck, a kind (cut or add) and a card.")
    return {"ignored": ignored.add(body["deck"], body["kind"], body["card"], body.get("reason", ""))}


@app.delete("/api/ignored")
def ignored_remove(deck: str, kind: str, card: str):
    return {"ignored": ignored.remove(deck, kind, card)}


@app.post("/api/deckcheck/refresh")
def deckcheck_refresh(id: str):
    """Fetch DeckCheck's current view of a deck (its list, and its Threat Index scan if one has been run there)."""
    d = decks.get_deck(id)
    if not d or not (d.get("deckcheck_url") or "").strip():
        raise HTTPException(400, "Add this deck's DeckCheck link first.")
    try:
        deckcheck.refresh(id, d["deckcheck_url"], force=True)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return deckcheck.view(d)


@app.post("/api/deckcheck/sync")
def deckcheck_sync(id: str):
    """Replace this deck's list with the one on DeckCheck. Strategy, theme, lessons and results stay."""
    d = decks.get_deck(id)
    if not d or d.get("precon") or not (d.get("deckcheck_url") or "").strip():
        raise HTTPException(400, "Add this deck's DeckCheck link first.")
    try:
        dc = deckcheck.refresh(id, d["deckcheck_url"], force=True)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    if not dc.get("cards"):
        raise HTTPException(400, "DeckCheck returned an empty list.")
    raw = decks._get_deck(id)
    versions.ensure(raw)
    raw["cards"] = dc["cards"]
    if dc.get("commanders"):
        raw["commanders"] = dc["commanders"]
    decks.save_deck(raw)
    changed = _list_changed(id)
    out = deck_detail(id)
    out["list_change"] = changed
    return out


@app.get("/api/gather")
def gather_status():
    return gather.status()


@app.post("/api/gather/start")
def gather_start(body: dict = Body(...)):
    mode = body.get("mode") or "rotate"
    if mode == "chosen":
        if not decks.get_deck(body.get("primary") or ""):
            raise HTTPException(400, "Choose the deck to test.")
        if not (body.get("opponents") or body.get("random_opponents")):
            raise HTTPException(400, "Pick at least one deck to play against, or tick random opponents.")
    elif not decks.list_decks():
        raise HTTPException(400, "Add at least one deck under Decks first.")
    elif mode == "main" and not any(d["id"] == body.get("main_deck") for d in decks.list_decks()):
        raise HTTPException(400, "The main deck has to be one of My decks.")
    elif mode in ("main", "random") and len(decks.list_decks()) < 2:
        raise HTTPException(400, "This needs at least two decks under My decks.")
    if body.get("engine") == "auto":
        body["engine"] = "forge" if config.forge_available() else "fast"
    if (body.get("engine") or "pilot") == "pilot" and not pilot.available():
        raise HTTPException(400, "The AI pilot needs Forge and a linked AI model. Link one in Settings, or pick the Forge engine or the fast model.")
    return gather.start(body)


@app.post("/api/gather/stop")
def gather_stop(now: bool = False):
    return gather.stop(now)


@app.on_event("startup")
def _resume_gather():
    try:
        gather.resume_if_interrupted()
    except Exception:
        pass


@app.get("/api/autofill")
def autofill_status():
    return {"state": autofill.STATE, "counts": autofill.counts()}


@app.post("/api/autofill")
def autofill_start(body: dict = Body(default={})):
    if body.get("cancel"):
        autofill.STATE["cancel"] = True
        return {"state": autofill.STATE, "counts": autofill.counts()}
    return {"state": autofill.start(body.get("scope", "all"), bool(body.get("use_ai", True))), "counts": autofill.counts()}


@app.get("/api/history/decks")
def history_decks(engines: str = "real"):
    return {"decks": history.decks(engines)}


@app.get("/api/history/deck")
def history_deck(id: str, engines: str = "real", role: str = "all"):
    return compiled_deck(id, engines, role)        # one page, one source: same data as /api/compiled


@app.get("/api/history/cards")
def history_cards(engines: str = "real"):
    return history.overall(engines)


# ------------------------------------------------------------ settings
def _masked(s: dict) -> dict:
    out = dict(s)
    key = out.get("ai_api_key") or ""
    out["ai_api_key"] = ""
    out["ai_key_set"] = bool(key)
    out["ai_key_hint"] = ("..." + key[-4:]) if len(key) > 8 else ""
    return out


@app.get("/api/settings")
def get_settings():
    return _masked(config.load_settings())


@app.put("/api/settings")
def put_settings(body: dict = Body(...)):
    if not body.get("ai_api_key") and not body.get("clear_key"):
        body.pop("ai_api_key", None)        # blank field means "keep the stored key"
    s = config.save_settings(body)
    cards._forge_index = None if "forge_dir" in body else cards._forge_index
    return _masked(s)


@app.post("/api/settings/test-ai")
def test_ai():
    if not llm.configured():
        raise HTTPException(400, "Set a base URL and model first.")
    try:
        reply = llm.chat([{"role": "user", "content": "Reply with the single word: ready"}], max_tokens=200, timeout=180)
        return {"ok": True, "reply": reply[:120]}
    except Exception as ex:
        models = []
        try:
            models = llm.list_models()[:30]
        except Exception:
            pass
        raise HTTPException(502, {"error": str(ex)[:300], "models": models})


@app.get("/api/settings/models")
def ai_models():
    try:
        return {"models": llm.list_models()}
    except Exception as ex:
        raise HTTPException(502, str(ex)[:300])


# ------------------------------------------------------------ frontend
@app.get("/")
def index():
    # version the script and stylesheet by modification time so browsers never show a stale UI after an update
    html = (config.WEB_DIR / "index.html").read_text("utf-8")
    for name in ("app.js", "style.css"):
        v = int((config.WEB_DIR / name).stat().st_mtime)
        html = html.replace(f"/static/{name}", f"/static/{name}?v={v}")
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=str(config.WEB_DIR)), name="static")
