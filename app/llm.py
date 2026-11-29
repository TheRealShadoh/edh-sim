"""Optional AI analyst over any OpenAI-compatible chat endpoint.

Works with xAI Grok (https://api.x.ai/v1), Ollama (http://host:11434/v1), vLLM (http://host:8000/v1),
LM Studio, OpenRouter, OpenAI and anything else that speaks POST /chat/completions.
"""
from __future__ import annotations

import json

from . import config

SYSTEM = (
    "You are an expert Magic: The Gathering Commander (EDH) deck analyst. You are given a decklist, "
    "computed deck statistics, simulation results and rule-based findings as JSON. Write a clear, specific "
    "report for the deck's owner with these sections, using plain markdown headings: "
    "Verdict, Strengths, Weaknesses, Cuts, Additions, Game plan notes. "
    "Rules: ground every claim in the data provided; name specific cards; keep to the commander's colour "
    "identity; respect the owner's stated theme; judge the deck against the owner's stated strategy and say, from "
    "plan_execution, how often that plan actually came together and what would make it more reliable; "
    " never recommend adding a card that would create an "
    "infinite combo at or under the owner's combo-size limit; pair each addition with a named cut so the "
    "deck stays at 100 cards; say plainly when the sample size is too small to trust a number. "
    "When deckcheck_second_opinion is present, treat it as an outside reviewer's read: use its weaknesses and key cards as ideas, "
    "check them against the simulation record, and say briefly where the two agree or disagree. "
    "When all_runs_record is present it is the deck's whole history across every saved run: base the verdict, "
    "strengths, weaknesses and cuts on it, state how many games it covers, and mention this run only where it differs. "
    "Be direct and concise: under 600 words."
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
            "covers": "Forge and AI-pilot games only" if b["real_only"] else "every engine, including the fast statistical model",
            "runs_as_tested_deck": b["runs_hero"], "runs_as_opponent": b["runs_opp"],
            **{k: ps.get(k) for k in ("win_rate", "ci", "avg_pod_size", "avg_turns", "avg_win_turn", "metrics", "lost_to")},
            "by_opponent": dict(list(ps["by_opponent"].items())[:8] + list(ps["by_opponent"].items())[-8:]),
            "most_impactful_cards": [{"card": n, "impact": v["impact"], "games_played": v["cast"]} for n, v in rated[:10]],
            "least_impactful_cards": [{"card": n, "impact": v["impact"], "games_played": v["cast"]} for n, v in rated[-10:]],
            "strengths": pooled["insights"]["strengths"], "weaknesses": pooled["insights"]["weaknesses"],
        }
        payload["rule_based_cuts"] = pooled["cuts"]
    return chat([{"role": "system", "content": SYSTEM},
                 {"role": "user", "content": json.dumps(payload, default=str)}])
