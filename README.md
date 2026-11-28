# EDH Deck Simulator

A self-hosted web app for testing Commander decks. Load a deck, pick the decks it should play
against, run a batch of games in parallel, and get a report: win rate, matchups, mana curve and
the rest of the numbers, strengths and weaknesses, and suggested cuts and additions.

## Quick start (Docker)

```
docker compose up -d --build
```

Then open http://localhost:8080. The first build downloads Forge (about 300 MB). Decks, runs
and settings are kept in `./data`.

The image builds for both x86-64 (a desktop PC) and arm64 (DGX Spark), so moving it later is the
same command on the other machine; copy the `data` folder across to keep your decks.

### Without Docker

`./run.sh` or `.\run.ps1` (Python 3.10+). The fast model works on its own. For the Forge engine,
install Java 17+ and unpack a Forge release, then enter its folder under Settings.

## What it does

- **Decks**: paste a list, upload a file (`.txt`, `.dck`, `.dec`), or import from a link
  (Archidekt, Moxfield, MTGGoldfish, TappedOut, Deckstats). 184 Commander precons are preloaded.
- **Simulate**: one deck under test against a pool of opponents. Every game seats your deck with
  opponents drawn at random from the pool (2 to 4 players), in random seat order.
- **Random opponents each game**: tick it on Simulate and every game draws fresh opponents from
  all precons and your other decks (repeats allowed). With Forge that means one game per start-up.
- **Theme**: tell it the theme the deck should follow ("dragons", "+1/+1 counters",
  "spellslinger"). Cuts spare on-theme cards and additions lean toward the theme.
- **Combo rule**: "no infinite combos of N cards or fewer". Combos already in the deck that break
  the rule are flagged and a piece is put on the cut list; cards that would complete such a combo
  are kept out of the suggestions. Combo data comes from Commander Spellbook.
- **Report**: win rate with a 95% range, win rate by opponent, who beat you, game length,
  mulligan and mana-screw rates, mana curve, colour balance (costs against land sources),
  role counts against typical ranges, exact opening-hand and land-drop odds, per-card win rate
  when cast, and add/cut recommendations.

## Watching games

- **While a run is going**: each Forge worker shows a table that plays back its most recently
  finished game (life totals, lands, permanents, a move feed, card art). Forge only prints a
  game's log once the game ends, so this is a replay of the game that just finished, not a
  move-by-move live feed.
- **Afterwards**: the report's Replays tab keeps the first 24 games with play, pause, step,
  next-round and speed controls. The battlefield is rebuilt from the log and is approximate:
  it shows permanents each player cast; tokens and stolen or copied cards aren't tracked.
- **Card art** comes from Scryfall and is cached in `data/art_cache.json`. Hover (or tap) a card
  name anywhere in the app to see the card.
- **Rounds**: game length is counted in rounds. Round 1 is every player's first turn.

## Strategy and the AI pilot

- **Strategy**: each deck has a free-text strategy ("make eggs and changelings, get them
  sacrificed so Atla Palani flips them into big creatures; if it finds Primal Surge, cast it and
  win"). The app turns it into a plan: win cards, key pieces and enablers picked from the list
  (by the linked AI, or by matching your wording against card names, types and text). The fast
  model plays to the plan, plan cards are kept off the cut list, and the report shows how often
  each plan card was cast, in which round, and the win rate when it was.
- **AI pilot** (engine option): Forge runs the rules and your linked AI plays your deck's seat.
  It decides mulligans and which legal spell or ability to play in its own main phases, with your
  strategy and its own notes in front of it. Forge's built-in AI still handles land drops,
  targets, payments, combat, responses and the other seats, and takes over whenever the model
  fails to answer. It is slow (one model call per decision), so run a handful of games.
- **Post-game review**: after each AI-pilot game (and the first three games of a Forge run) the
  linked AI reads the move log, lists mistakes and better plays, and flags anything that looks
  like the engine mishandled a card. Forge enforces the rules, so illegal plays can't happen.
  The reviewer is an AI and can be wrong.
- **Learning**: lessons from AI-pilot reviews are saved to `data/pilot/soul.md` (general) and
  `data/pilot/decks/<deck>.md` (per deck). The pilot reads both before every game. They are plain
  text; edit them in the report's AI pilot tab or on disk.
- The pilot hook is a small Java add-on (`pilot/forge-pilot.jar`, source in `pilot/src`) built
  against Forge 2.0.16. Rebuild it if you change the Forge version:
  `javac --release 17 -cp <forge jar> -d classes pilot/src/ForgePilot.java && jar cf pilot/forge-pilot.jar -C classes .`

- **Spell/land cards** (Turntimber Symbiosis and the like) count toward the land total and the
  opening-hand odds, the fast model plays them as a land when it has no other land drop, and
  they are never suggested as cuts.
- **Combos**: the Recommendations tab explains each combo in the deck (cards, what it needs,
  the steps, the result) and lists combos that are one card away.

## Deck agents

Every deck has its own Markdown file, `data/agents/<deck>.md`, that works as the deck's memory:

- **Strategy** and **Theme**: what you told it. Set them on the deck page or on Simulate (a
  strategy typed there is saved to the deck when you run). Precons and opponents can have them too.
- **Plan**: the win cards, key pieces and enablers read from the strategy.
- **Lessons learned**: added by reviews of AI-pilot games; the pilot reads them before each game.
  They stay short: past about 14 lessons the AI merges them down to the 10 that matter most
  (there is also a Tidy lessons button).
- **Track record**: runs, win rates per engine, best and worst cards, refreshed after every run.

Decks with no strategy or theme get one written automatically (by the linked AI, or a plainer
built-in description) when they sit down as the tested deck or a chosen opponent, and Settings
has a button to write every missing one in one pass. Automatic ones are marked and never
overwrite yours.

Pick the deck again later and all of it is already there. Strategy, Theme and Lessons are yours
to edit, in the app or in the file; the app rewrites Plan and Track record.

## Impact and history

- **Most impactful card**: every report ranks the deck's cards by how much more it won in games
  where the card was cast than in games where it wasn't, measured against the deck's typical
  card. A card needs 8 games on each side to be rated. It is a correlation from game logs, not
  proof.
- **One page per deck, one source of truth**: every run writes its results to one store
  (`data/history.db`): a row for each deck at the table, tested deck and opponents alike, with
  per-card numbers. The deck's results page (reached from History, Results, a deck or a report)
  adds those up across all runs: win rate, card impact, matchups, game length, review findings.
  Filter by engine (real games, Forge, AI pilot, fast model, everything) and by role (tested
  deck, opponent, both). Deleting a run removes it from every deck's numbers.
- **Report (PDF)**: the deck's results page has a Report button. It opens a print-ready version
  (results, strategy, strengths and weaknesses, card impact, suggested removals and additions,
  combos with their steps, matchups, the build, lessons, and a glossary of every term) and
  Save as PDF uses the browser's print window. It follows the engine and role filters.
- **History** (top menu): the list of every deck in the store, plus a ranking of cards across
  all decks.

## The two engines

| | Fast model | Forge rules engine |
|---|---|---|
| What plays | A statistical model. Each card is reduced to its role (land, ramp, draw, removal, wipe, counter, threat, tokens, finisher), cost, colours and power | [Forge](https://github.com/Card-Forge/forge): the real rules, with Forge's AI piloting every seat |
| Speed | Several hundred games per second per core | Roughly 30-90 seconds per four-player game per worker |
| Good for | Consistency: mulligans, land drops, colour problems, curve, mana use | Actual win rates and matchups |
| Blind to | Specific card synergies and combos; win rates are rough | Cards Forge hasn't implemented (swapped for basic lands and listed in the report); the AI pilots some cards badly (tagged "AI-weak") and doesn't knowingly assemble combos |

"Auto" uses Forge when it is installed and the fast model otherwise. "Both" runs Forge for the
win rate and the fast model for the hand and mana statistics the Forge log doesn't expose.

Games run on the CPU. Each Forge worker is one Java process using about 3 GB of RAM and up to two
cores; the default is half the CPU threads, capped at 8. Change it per run or in Settings.

A note on sample size: 40 Forge games gives a win rate that is only good to about plus or minus
13 points. The report always shows the 95% range. Leave a few hundred games running overnight
for numbers worth acting on.

## Linking an AI

Settings takes any OpenAI-compatible chat endpoint. The AI reads the deck, the statistics and the
simulation results and writes the analysis. It does not play the games.

| Provider | Base URL |
|---|---|
| xAI Grok | `https://api.x.ai/v1` (needs an API key) |
| Ollama on the same PC | `http://host.docker.internal:11434/v1` |
| vLLM on the same PC | `http://host.docker.internal:8000/v1` |
| Another machine (e.g. DGX Spark) | `http://<its-address>:<port>/v1` |

Use "List models" to see the model names the server offers. Subscription chat plans (as opposed
to API keys) generally don't expose an API, so a cloud provider needs an API key. Without an AI
linked, the report still has rule-based strengths, weaknesses and recommendations.

The key is stored in plain text in `data/settings.json` on your machine. The app has no login, so
keep it on your home network rather than exposing it to the internet.

## Where the data comes from

- Card rules text, costs and types: Forge's card scripts when Forge is installed (works offline);
  Scryfall otherwise.
- Suggested additions: Scryfall search ranked by EDHREC popularity. Offline, it falls back to
  cards that appear across many precons.
- Combos: Commander Spellbook.
- Precon lists: the Commander precons shipped with Forge.

## Layout

```
app/        Python backend (FastAPI)
  cards.py     card database      decks.py   parsing, import, storage
  analysis.py  stats, insights, recommendations
  fastsim.py   fast model         forge.py   Forge runner and log parser
  combos.py    Commander Spellbook  llm.py   AI link
  plan.py      strategy -> plan   pilot.py   AI pilot, reviews, notes
  history.py   deck/card history  art.py     card art
  agent.py     per-deck agent files (strategy, plan, lessons, record)
  jobs.py      run manager        main.py    web API
pilot/      Forge add-on that lets the AI pilot a seat
web/        front end (plain HTML/CSS/JS, no build step)
precons/    184 Commander precon lists
data/       your decks, runs, settings, card cache (created on first run)
```

Not affiliated with Wizards of the Coast. Forge is GPL-3.0 and is downloaded at build time.
