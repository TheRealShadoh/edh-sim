"""Paths, environment and persisted settings."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("MTGSIM_DATA", ROOT / "data"))
DECKS_DIR = DATA_DIR / "decks"
RUNS_DIR = DATA_DIR / "runs"
PRECON_DIR = ROOT / "precons"
WEB_DIR = ROOT / "web"
for d in (DATA_DIR, DECKS_DIR, RUNS_DIR):
    d.mkdir(parents=True, exist_ok=True)

SELF_URL = os.environ.get("MTGSIM_SELF_URL", "http://127.0.0.1:" + os.environ.get("MTGSIM_PORT", "8080"))
USER_AGENT = "mtg-edh-simulator/1.0 (self-hosted)"
ALLOW_NETWORK = os.environ.get("MTGSIM_OFFLINE", "") not in ("1", "true", "yes")

DEFAULT_SETTINGS = {
    "ai_base_url": os.environ.get("AI_BASE_URL", ""),
    "ai_api_key": os.environ.get("AI_API_KEY", ""),
    "ai_model": os.environ.get("AI_MODEL", ""),
    "forge_dir": os.environ.get("FORGE_DIR", ""),
    "forge_heap_mb": int(os.environ.get("FORGE_HEAP_MB", "3072")),
    "forge_game_timeout": int(os.environ.get("FORGE_GAME_TIMEOUT", "300")),
    "pilot_game_timeout": int(os.environ.get("PILOT_GAME_TIMEOUT", "5400")),
    "lessons_keep": int(os.environ.get("LESSONS_KEEP", "100")),      # lessons kept per deck
    "lessons_mode": os.environ.get("LESSONS_MODE", "auto"),          # lessons from game reviews: auto (after a rules check), approve (held for the owner) or off
    "policy_min": int(os.environ.get("POLICY_MIN", "3")),            # identical answers before the pilot reuses one without asking (0 = never)
}


def load_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    p = DATA_DIR / "settings.json"
    if p.exists():
        try:
            s.update({k: v for k, v in json.loads(p.read_text("utf-8")).items() if k in DEFAULT_SETTINGS})
        except Exception:
            pass
    return s


def save_settings(new: dict) -> dict:
    s = load_settings()
    for k, v in new.items():
        if k in DEFAULT_SETTINGS:
            s[k] = type(DEFAULT_SETTINGS[k])(v) if v not in (None, "") or isinstance(DEFAULT_SETTINGS[k], str) else s[k]
    (DATA_DIR / "settings.json").write_text(json.dumps(s, indent=2), "utf-8")
    return s


def forge_dir() -> Path | None:
    """Locate a Forge install: setting/env first, then a few conventional places."""
    cands = [load_settings().get("forge_dir"), "/opt/forge", str(ROOT / "forge"), str(ROOT.parent / "forge")]
    for c in cands:
        if c and Path(c).is_dir() and forge_jar(Path(c)):
            return Path(c)
    return None


def forge_jar(d: Path | None = None) -> Path | None:
    d = d or forge_dir()
    if not d:
        return None
    jars = sorted(d.glob("forge-gui-desktop-*-jar-with-dependencies.jar"))
    return jars[-1] if jars else None


def forge_cards_zip() -> Path | None:
    d = forge_dir()
    if not d:
        return None
    p = d / "res" / "cardsfolder" / "cardsfolder.zip"
    return p if p.exists() else None


def java_bin() -> str | None:
    return os.environ.get("JAVA_BIN") or shutil.which("java")


def forge_available() -> bool:
    return bool(forge_jar() and java_bin())
