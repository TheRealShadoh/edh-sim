"""Optional AI analyst over any OpenAI-compatible chat endpoint.

Works with xAI Grok (https://api.x.ai/v1), Ollama (http://host:11434/v1), vLLM (http://host:8000/v1),
LM Studio, OpenRouter, OpenAI and anything else that speaks POST /chat/completions.
"""
from __future__ import annotations

import json

from . import config

SYSTEM = (
    "You are an expert Magic: The Gathering Commander deck analyst writing for the deck's owner. You are given the list with each card's "
    "mana value and type (card_facts), the deck's statistics, its simulation record and rule-based findings. Hard rules: every number you "
    "state must be copied from the data, never estimated or recalled; take mana values only from card_facts; name only real cards, and for "
    "cuts only cards in card_facts; never recommend a card in do_not_add or in owner_declined (the owner has turned those down, with reasons). "
    "impact_caveat explains that cheap cards and expensive cards have misleading win-rate numbers: do not call a cheap staple weak or an "
    "expensive card strong on those numbers alone, and never suggest cutting cheap ramp, removal or card draw because of them. "
    "When deckcheck_second_opinion or deck_scan is present, use it as an outside read and say where the record agrees or disagrees. "
    "When all_runs_record is present it is the deck's whole history: base conclusions on it and state how many games it covers.\n"
    "Write in Markdown with exactly these sections:\n"
    "## What the numbers say\n3-5 bullets: the findings that matter most, each with its numbers (commander dependence, who beats it and "
    "whether wins come against precons or the owner's decks, what the hand and mana numbers show). Say which numbers not to trust and why.\n"
    "## Suggested swaps\nUp to 8 lines, each exactly: '- Cut <card> -> Add <card>: <why this swap serves the owner's strategy>'. "
    "Equal cuts and adds unless the deck is short of 100 cards. Prefer cuts with no role in the plan.\n"
    "## Bigger decisions\n2-4 bullets on structural choices (win conditions that don't fit the list, colours and lands, card draw).\n"
    "## Pilot lessons to fix\nOnly if pilot_lessons is present: quote lessons that are wrong about a card (check card_facts and deck_scan), "
    "contradict the strategy, or contradict each other, and say what the lesson should be. Otherwise omit the section.\n"
    "Be direct and specific. Under 650 words. No preamble."
)

VERIFY = (
    "You fact-check a deck analysis against the data it was written from. Find statements the data contradicts: a wrong mana value, a wrong "
    "win rate or count, a card called uncast when the data shows casts, a card not in the list named as in it, a card recommended that is in "
    "do_not_add or owner_declined. If there are none, reply with exactly OK. Otherwise reply with the full analysis rewritten with only those "
    "statements corrected or removed, same sections and format, nothing else."
)


def configured() -> bool:
    s = config.load_settings()
    return bool(s.get("ai_base_url") and s.get("ai_model"))


# Per server and model: the lightest reasoning setting it accepts ("none", "low", or "" for none at all).
_effort: dict[str, str] = {}


def chat(messages: list[dict], max_tokens: int = 1400, timeout: int = 180, temperature: float = 0.4, think: bool = True) -> str:
    """One chat completion. Many local models "think" before answering and the thinking counts
    against max_tokens. With think=False we ask the server to keep it to a minimum: reasoning_effort
    "none" (Ollama and others), falling back to "low" (gpt-oss on vLLM rejects "none"), and to no
    setting at all for servers that reject the field. Whenever the model may still think, the budget
    gets headroom, and an answer that comes back empty because the thinking used the whole budget is
    retried once with more room."""
    import requests

    s = config.load_settings()
    base = s["ai_base_url"].rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    headers = {"Content-Type": "application/json"}
    if s.get("ai_api_key"):
        headers["Authorization"] = f"Bearer {s['ai_api_key']}"
    key = base + "|" + s["ai_model"]

    def call(effort: str, budget: int):
        body = {"model": s["ai_model"], "messages": messages, "temperature": temperature, "max_tokens": budget}
        if effort:
            body["reasoning_effort"] = effort
        return requests.post(f"{base}/chat/completions", headers=headers, timeout=timeout, json=body)

    room = {"none": 0, "low": 700, "": 2500}
    if think:
        r = call("", max_tokens + 2500)
    else:
        order = ["none", "low", ""]
        order = order[order.index(_effort[key]):] if key in _effort else order
        for effort in order:
            r = call(effort, max_tokens + room[effort])
            if r.status_code != 400 or not effort:
                _effort[key] = effort
                break
    if r.status_code >= 400:
        raise RuntimeError(f"AI endpoint returned HTTP {r.status_code}: {r.text[:300]}")
    msg = r.json()["choices"][0]["message"]
    content = (msg.get("content") or "").strip()
    if not content and (msg.get("reasoning") or msg.get("reasoning_content")):
        r = call(_effort.get(key, "") if not think else "", max_tokens + 6000)
        if r.status_code < 400:
            content = (r.json()["choices"][0]["message"].get("content") or "").strip()
    return content


def list_models() -> list[str]:
    import requests

    s = config.load_settings()
    base = s["ai_base_url"].rstrip("/")
    headers = {"Authorization": f"Bearer {s['ai_api_key']}"} if s.get("ai_api_key") else {}
    r = requests.get(f"{base}/models", headers=headers, timeout=15)
    r.raise_for_status()
    return sorted(m.get("id", "") for m in r.json().get("data", []))


def analyse(report: dict, pooled: dict | None = None) -> str:
    stats = report["stats"]
    sim = report.get("sim") or {}
    cards_by_type: dict[str, list[str]] = {}
    for c in stats["cards"]:
        cards_by_type.setdefault(c["type"], []).append(c["name"])
    top_cards = sorted(((n, v) for n, v in (sim.get("cards") or {}).items() if v.get("cast", 0) >= 10),
                       key=lambda t: -(t[1].get("cast_wr") or 0))
    payload = {
        "deck": report["deck_name"], "commander": stats["commanders"], "colour_identity": stats["identity"],
        "owner_theme": report.get("theme") or "none given",
        "owner_strategy": report.get("strategy") or "none given",
        "plan_execution": [{"card": r["name"], "role": r["role"], "share_of_games_cast": r["cast_rate"],
                            "avg_round_cast": r["avg_round"], "win_rate_when_cast": r["cast_wr"]}
                           for r in ((report.get("plan") or {}).get("cards") or [])[:25]],
        "combo_rule": f"no infinite combos of {report['combo_max']} cards or fewer" if report.get("combo_max") else "no combo restriction",
        "decklist_by_type": cards_by_type,
        "stats": {k: stats[k] for k in ("lands", "avg_cmc", "role_counts", "odds", "color_balance", "theme_share", "issues")},
        "typical_ranges": stats["bench"],
        "simulation": {k: sim.get(k) for k in ("engine", "games", "win_rate", "ci", "avg_pod_size", "avg_turns", "avg_win_turn", "metrics", "by_opponent", "lost_to")},
        "cards_best_when_cast": [{"card": n, "win_rate_when_cast": v["cast_wr"], "games": v["cast"]} for n, v in top_cards[:10]],
        "cards_worst_when_cast": [{"card": n, "win_rate_when_cast": v["cast_wr"], "games": v["cast"]} for n, v in top_cards[-10:]],
        "rule_based_strengths": report["insights"]["strengths"], "rule_based_weaknesses": report["insights"]["weaknesses"],
        "rule_based_cuts": report["cuts"], "rule_based_additions": report["adds"],
        "combos_in_deck": [{"cards": v["cards"], "results": v["results"]} for v in report["combos"].get("included", [])[:12]],
        "combo_rule_violations": [v["cards"] for v in report["combos"].get("violations", [])],
        "do_not_add": list(report["combos"].get("blocked_adds", {}).keys()),
    }
    try:
        from . import deckcheck, decks as _decks
        dk = _decks.get_deck(report.get("deck_id") or "")
        dc = deckcheck.for_ai(dk) if dk else None
        if dc:
            payload["deckcheck_second_opinion"] = dc
    except Exception:
        pass
    if report.get("bracket"):
        payload["bracket_estimate"] = {k: report["bracket"][k] for k in ("bracket", "label", "reasons")}
    if pooled:
        ps, b = pooled["sim"], pooled["basis"]
        rated = sorted(((n, v) for n, v in ps["cards"].items() if v.get("impact") is not None), key=lambda t: -t[1]["impact"])
        payload["all_runs_record"] = {
            "note": "The deck's whole record across every saved run, this one included. Base your conclusions on this; use 'simulation' (this run alone) only to say what was different this time. 'impact' is win-rate lift against the deck's typical card.",
            "games": b["games"], "wins": b["wins"], "games_by_engine": b["engines"],
            "covers": {"pilot": "AI-piloted games only (the closest thing to real play)", "real": "AI-piloted and Forge games"}.get(b.get("kind"), "every engine, including the fast statistical model"),
            "runs_as_tested_deck": b["runs_hero"], "runs_as_opponent": b["runs_opp"],
            **{k: ps.get(k) for k in ("win_rate", "ci", "avg_pod_size", "avg_turns", "avg_win_turn", "metrics", "lost_to")},
            "by_opponent": dict(list(ps["by_opponent"].items())[:8] + list(ps["by_opponent"].items())[-8:]),
            "most_impactful_cards": [{"card": n, "impact": v["impact"], "games_played": v["cast"]} for n, v in rated[:10]],
            "least_impactful_cards": [{"card": n, "impact": v["impact"], "games_played": v["cast"]} for n, v in rated[-10:]],
            "strengths": pooled["insights"]["strengths"], "weaknesses": pooled["insights"]["weaknesses"],
        }
        payload["rule_based_cuts"] = pooled["cuts"]
    try:
        from . import agent, ignored, scan as _scan, decks as _dk
        did = report.get("deck_id") or ""
        dk = _dk.get_deck(did)
        if dk:
            res = _dk.resolve(dk)
            payload["card_facts"] = [{k: v for k, v in f.items() if k != "text" and v is not None} for f in _scan.card_facts(res)]
            sc = _scan.load(did)
            if sc:
                payload["deck_scan"] = {k: sc.get(k) for k in ("archetype", "core_strategy", "key_tips", "weaknesses", "speed")}
                payload["deck_scan"]["key_cards"] = [k["card"] for k in sc.get("key_cards") or []]
            lessons = [l[2:] for l in (agent.load(did).get("Lessons learned") or "").splitlines() if l.startswith("- ")]
            if lessons:
                payload["pilot_lessons"] = lessons[:60]
            dec = ignored.load(did)
            if dec:
                payload["owner_declined"] = [{"kind": x["kind"], "card": x["card"], "reason": x["reason"]} for x in dec]
            src = (pooled or {}).get("sim") or sim
            dep = (pooled or {}).get("commander_dependence") or _scan.commander_dependence(src, stats["commanders"])
            if dep:
                payload["commander_dependence"] = dep
    except Exception:
        pass
    payload["impact_caveat"] = ("Win rate 'when cast' is biased by timing. Cheap cards (mana value 2 or less) are cast in almost every game, "
                                "including the losses, so they look weak. Cards costing 6 or more are only cast in games the deck was already "
                                "surviving, so they look strong. Cards marked bias in the data are affected; judge them by role, not by that number.")
    data = json.dumps(payload, default=str)
    draft = chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": data}], max_tokens=1700, temperature=0.2)
    try:        # second pass: check the draft's numbers and card facts against the same data
        checked = chat([{"role": "system", "content": VERIFY},
                        {"role": "user", "content": "DATA:\n" + data + "\n\nANALYSIS:\n" + draft}], max_tokens=1900, temperature=0.0, think=False)
        if checked and checked.strip() != "OK" and len(checked) > 0.5 * len(draft) and "##" in checked:
            return checked.strip()
    except Exception:
        pass
    return draft
