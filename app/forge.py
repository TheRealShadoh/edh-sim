"""Runs real games through Forge (https://github.com/Card-Forge/forge) in headless sim mode.

Forge enforces the actual rules and its AI pilots every seat. We launch
`java -jar forge-gui-desktop-*.jar sim -d <decks> -D <dir> -n <games> -f commander`
and parse the game log it prints.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

from . import cards, config

BASIC_FOR = {"W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest"}
RE_SEAT = r"Ai\((\d+)\)-\S+"
RE_TURN = re.compile(rf"^Turn: Turn \d+ \({RE_SEAT}\)")
RE_MULL = re.compile(rf"^Mulligan: {RE_SEAT} has mulliganed down to (\d+)")
RE_LAND = re.compile(rf"^Land: {RE_SEAT} played (.+?) \(\d+\)")
RE_CAST = re.compile(rf"^Add To Stack: {RE_SEAT} cast (.+?)(?: targeting .*| \(\d+\).*)?$")
RE_ROUND = re.compile(r"^Game Outcome: Turn (\d+)")
RE_OUTCOME = re.compile(rf"^Game Outcome: {RE_SEAT} has (won|lost)(?: because (.*))?")
RE_ATTACK = re.compile(rf"^Combat: {RE_SEAT} assigned (.+) to attack (?:Ai\((\d+)\)-\S+|.+?)\.?$")
RE_DAMAGE = re.compile(r"^Damage: (.+?) \(\d+\) deals (\d+) (?:combat |non-combat )?damage to Ai\((\d+)\)")
RE_LIFE = re.compile(rf"^Life: Life: {RE_SEAT} (-?\d+) > (-?\d+)")
RE_ZONE = re.compile(r"^Zone Change: (.+?) \(\d+\) was put into (\w+) from Battlefield")
RE_ABILITY = re.compile(rf"^Add To Stack: {RE_SEAT} (triggered|activated) (.+?)(?: targeting \[?(.*?)\]?)?$")
RE_BLOCK = re.compile(rf"^(?:Combat: )?{RE_SEAT} assigned (.+) to block (.+?)\.?$")
RE_RESULT = re.compile(r"^Game Result: Game (\d+) ended in (\d+) ms\.(.*)$")


def write_dck(resolved: dict, path: Path, label: str) -> list[str]:
    """Write a Forge deck file. Cards Forge doesn't implement are swapped for a basic land so
    the deck stays at 100 cards; their names are returned."""
    cmd_lines, main_lines, swapped = [], [], []
    ident = [c for e in resolved["entries"] if e["commander"] for c in e["card"]["identity"]]
    filler = BASIC_FOR.get(ident[0], "Wastes") if ident else "Wastes"
    fill = 0
    for e in resolved["entries"]:
        fname = cards.forge_name(e["name"])
        if not fname:
            swapped.append(e["name"])
            if not e["commander"]:
                fill += e["qty"]
            continue
        (cmd_lines if e["commander"] else main_lines).append(f"{e['qty']} {fname}")
    fill += len(resolved.get("missing", []))
    if fill:
        main_lines.append(f"{fill} {filler}")
    text = f"[metadata]\nName={label}\n[Commander]\n" + "\n".join(cmd_lines) + "\n[Main]\n" + "\n".join(main_lines) + "\n"
    path.write_text(text, "utf-8")
    return swapped


class ForgeBatch:
    """One JVM playing `games` games with a fixed table of decks (seat order = deck order)."""

    def __init__(self, deck_files: list[str], deck_dir: Path, games: int, hero_seat: int, seats: list[dict] | None = None,
                 pilot_session: str | None = None, pilot_jar: Path | None = None, deck_cards: list[set] | None = None,
                 pilot_seats: list[int] | None = None, rules_only: bool = False):
        self.rules_only = rules_only              # the add-on only enforces deck rules; no model, normal game clock
        self.pilot_session, self.pilot_jar = pilot_session, pilot_jar
        self.pilot_seats = pilot_seats or []      # other seats the AI pilots (the hero seat always is)
        self.deck_cards = deck_cards or []     # card names in each seat's deck, to tell "cheated in" from "taken"
        self.deck_files, self.deck_dir, self.games, self.hero_seat = deck_files, deck_dir, games, hero_seat
        self.seats = seats or []          # [{name, deck_id, commanders}] in seat order, for the live view
        self.current: dict | None = None  # game in progress (events so far)
        self.game_no = 0
        self.last: dict | None = None
        self._perm: dict[str, int] = {}
        self.proc: subprocess.Popen | None = None
        self.tail: list[str] = []

    def command(self) -> list[str]:
        s = config.load_settings()
        if self.pilot_session:
            import os
            cp = os.pathsep.join([str(config.forge_jar()), str(self.pilot_jar)])
            return [config.java_bin(), f"-Xmx{int(s['forge_heap_mb'])}m", "-Djava.awt.headless=true",
                    "-Dio.netty.tryReflectionSetAccessible=true", "-Dfile.encoding=UTF-8", "-cp", cp, "ForgePilot",
                    "--dir", str(self.deck_dir), "--decks", *self.deck_files, "--hero", str(self.hero_seat),
                    "--games", str(self.games), "--clock", str(int(s["forge_game_timeout" if self.rules_only else "pilot_game_timeout"])),
                    "--url", config.SELF_URL + "/api/pilot/decide", "--session", self.pilot_session,
                    *(["--pilots", ",".join(str(x) for x in self.pilot_seats)] if self.pilot_seats else [])]
        return [config.java_bin(), f"-Xmx{int(s['forge_heap_mb'])}m", "-Djava.awt.headless=true",
                "-Dio.netty.tryReflectionSetAccessible=true", "-Dfile.encoding=UTF-8",
                "-jar", str(config.forge_jar()), "sim", "-d", *self.deck_files, "-D", str(self.deck_dir),
                "-n", str(self.games), "-f", "commander", "-c", str(int(s["forge_game_timeout"]))]

    def run(self, on_game, should_stop=lambda: False):
        n = len(self.deck_files)
        self.proc = subprocess.Popen(self.command(), cwd=str(config.forge_dir()), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        g = self._blank(n)
        self.current = g
        done = 0
        try:
            for line in self.proc.stdout:
                line = line.rstrip("\n")
                if should_stop():
                    break
                if not line or line.startswith(("Phase:", "Mana:", "SVar", "Warning")):
                    continue
                self.tail.append(line[:300])
                if len(self.tail) > 25:
                    self.tail.pop(0)
                ev = g["events"]
                m = RE_TURN.match(line)
                if m:
                    k = int(m.group(1))
                    g["turns"][k] += 1
                    g["active"] = k
                    ev.append(["t", k, g["turns"][k]])
                    continue
                m = RE_CAST.match(line)
                if m:
                    k, name = int(m.group(1)), m.group(2).strip()
                    if self._is_perm(name):
                        g["board"].setdefault(k, set()).add(name)
                    g["cast_all"].setdefault(k, {}).setdefault(name, g["turns"][k])
                    if k == self.hero_seat:
                        g["cast"].add(name)
                        g["cast_round"].setdefault(name, g["turns"][k])
                    ev.append(["c", k, name, self._is_perm(name)])
                    continue
                m = RE_LAND.match(line)
                if m:
                    k = int(m.group(1))
                    if k == self.hero_seat and g["turns"][k] <= 4:
                        g["lands_t4"] += 1
                    ev.append(["l", k, m.group(2).strip()])
                    continue
                m = RE_LIFE.match(line)
                if m:
                    ev.append(["h", int(m.group(1)), int(m.group(2)), int(m.group(3))])
                    continue
                m = RE_ABILITY.match(line)
                if m:
                    k, kind, name = int(m.group(1)), m.group(2), m.group(3).strip()
                    self._seen_under(g, k, name)
                    target = re.sub(r" \(\d+\)", "", m.group(4) or "")
                    target = re.sub(r"Ai\((\d+)\)-\S+", lambda x: "seat" + x.group(1), target)[:80]
                    ev.append(["g", k, name, 1 if kind == "triggered" else 0, target])
                    continue
                m = RE_BLOCK.match(line)
                if m:
                    k = int(m.group(1))
                    blockers = [x.strip() for x in re.findall(r"(.+?) \(\d+\)(?:, | and |$)", m.group(2))]
                    for nme in blockers:
                        self._seen_under(g, k, nme)
                    ev.append(["b", k, blockers[:6], re.sub(r" \(\d+\)", "", m.group(3))[:60]])
                    continue
                m = RE_ATTACK.match(line)
                if m:
                    k = int(m.group(1))
                    names = [x.strip() for x in re.findall(r"(.+?) \(\d+\)(?:, | and |$)", m.group(2))]
                    for nme in names:
                        self._seen_under(g, k, nme)
                    ev.append(["a", k, names[:12], int(m.group(3)) if m.group(3) else 0])
                    continue
                m = RE_DAMAGE.match(line)
                if m:
                    ev.append(["d", m.group(1), int(m.group(2)), int(m.group(3))])
                    continue
                m = RE_ZONE.match(line)
                if m:
                    name = m.group(1)
                    holder = next((k for k, b in g["board"].items() if name in b), None)
                    if holder is None and self._is_perm(name):
                        # it was on the battlefield but nobody cast it: credit the one deck that runs it
                        owners = [i + 1 for i, d in enumerate(self.deck_cards) if name in d]
                        if len(owners) == 1:
                            self._seen_under(g, owners[0], name)
                            holder = owners[0]
                    if holder is not None:
                        g["board"][holder].discard(name)
                    ev.append(["z", name, m.group(2)])
                    continue
                m = RE_MULL.match(line)
                if m:
                    if int(m.group(1)) == self.hero_seat:
                        g["mulls"] += 1
                    ev.append(["m", int(m.group(1)), int(m.group(2))])
                    continue
                m = RE_ROUND.match(line)
                if m:
                    g["rounds"] = int(m.group(1))
                    continue
                m = RE_OUTCOME.match(line)
                if m:
                    k = int(m.group(1))
                    if m.group(2) == "won":
                        g["winner"] = k
                        ev.append(["w", k])
                    else:
                        ev.append(["x", k, (m.group(3) or "").strip()])
                        if k == self.hero_seat:
                            g["loss_reason"] = (m.group(3) or "").strip()
                    continue
                m = RE_RESULT.match(line)
                if m:
                    g["ms"] = int(m.group(2))
                    if "Draw" in m.group(3) or "draw" in m.group(3):
                        g["winner"] = None
                    on_game(g)
                    done += 1
                    self.last = g           # Forge prints a game's log only once it ends
                    self.game_no = done
                    g = self._blank(n)
                    self.current = g
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            self.current = None
        return done

    def _seen_under(self, g: dict, k: int, name: str):
        """A card is acting under seat k's control. If k never cast it, it was put onto the
        battlefield some other way (cheated in from the library, reanimated) or taken from an opponent."""
        board = g["board"].setdefault(k, set())
        if name in board or name.endswith(" Token") or not self._is_perm(name):
            return
        board.add(name)
        if name in g["cast_all"].get(k, {}):
            return
        mine = k - 1 < len(self.deck_cards) and name in self.deck_cards[k - 1]
        taken_from = 0
        if not mine:
            taken_from = next((i + 1 for i, d in enumerate(self.deck_cards) if name in d and i + 1 != k), 0)
            if taken_from:
                g["board"].setdefault(taken_from, set()).discard(name)
        else:
            # the deck's own card arrived without being cast: it still counts as played for card impact
            g["cast_all"].setdefault(k, {}).setdefault(name, g["turns"][k])
            if k == self.hero_seat:
                g["cast"].add(name)
                g["cast_round"].setdefault(name, g["turns"][k])
        g["events"].append(["e", k, name, taken_from])

    def _is_perm(self, name: str) -> int:
        if name not in self._perm:
            found, _ = cards.lookup([name], allow_network=False)
            c = found.get(name)
            self._perm[name] = 1 if (c and any(t in c["types"] for t in ("Creature", "Artifact", "Enchantment", "Planeswalker", "Battle"))) else 0
        return self._perm[name]

    def _blank(self, n):
        return {"turns": {k: 0 for k in range(1, n + 1)}, "cast": set(), "lands_t4": 0, "mulls": 0, "rounds": 0,
                "winner": None, "loss_reason": "", "ms": 0, "active": 0, "events": [], "cast_round": {}, "cast_all": {}, "board": {}}

    def kill(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


def info() -> dict:
    jar = config.forge_jar()
    version = ""
    if jar:
        m = re.search(r"forge-gui-desktop-(.+?)-jar", jar.name)
        version = m.group(1) if m else ""
    return {"available": config.forge_available(), "jar": str(jar) if jar else None, "java": config.java_bin(),
            "version": version, "cards": cards.forge_card_count() if jar else 0}
