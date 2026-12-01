import java.io.File;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.ArrayList;
import java.util.EnumSet;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

import forge.LobbyPlayer;
import forge.ai.AiPlayDecision;
import forge.ai.ComputerUtil;
import forge.game.ability.ApiType;
import forge.ai.ComputerUtilAbility;
import forge.ai.ComputerUtilCost;
import forge.ai.LobbyPlayerAi;
import forge.ai.PlayerControllerAi;
import forge.deck.Deck;
import forge.deck.io.DeckSerializer;
import forge.game.Game;
import forge.game.GameEntity;
import forge.game.GameObject;
import forge.game.combat.Combat;
import forge.game.combat.CombatUtil;
import forge.game.player.PlayerController;
import forge.game.spellability.SpellAbilityStackInstance;
import java.util.LinkedHashMap;
import java.util.Map;
import forge.game.GameRules;
import forge.game.GameType;
import forge.game.Match;
import forge.game.card.Card;
import forge.card.CardStateName;
import forge.game.card.CardCollection;
import forge.game.card.CardState;
import forge.game.phase.PhaseHandler;
import forge.game.phase.PhaseType;
import forge.game.player.Player;
import forge.game.player.RegisteredPlayer;
import forge.game.spellability.SpellAbility;
import forge.game.spellability.TargetRestrictions;
import forge.game.zone.ZoneType;
import forge.model.FModel;
import forge.player.GamePlayerUtil;
import forge.view.SimulateMatch;

/**
 * Runs Forge Commander games in which one seat is piloted by an outside decision-maker (an LLM
 * behind an HTTP endpoint). Forge still enforces every rule. The pilot decides: mulligans, and
 * which spell or ability to play in its own main phases. Everything else (land drops, targets,
 * payments) stays with Forge's built-in AI unless the pilot changes it: in every hook the engine's AI chooses first
 * and the pilot is shown that choice. The pilot decides plays in any phase (its main phases, in response to an
 * opponent's spell, the end step before its turn), single targets of plays and triggers, what to sacrifice,
 * attacks and blocks. It can also ask for a loop: a mana source plus an untap ability is run activation by
 * activation, and any other sequence of plays is repeated while it stays legal and keeps gaining ground. If the endpoint fails or is slow,
 * the built-in AI's choice is used.
 *
 * Usage: ForgePilot --dir DIR --decks a.dck b.dck ... --hero SEAT [--pilots 1,3] --games N --clock SECONDS --url URL --session ID
 * Every seat in --pilots is piloted. The hero seat's session id is ID; any other piloted seat uses ID + "/s" + seat.
 */
public class ForgePilot {
    static String url, session;
    static int gameNo = 0;
    static final boolean DEBUG = System.getenv("PILOT_DEBUG") != null;
    static final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(10)).build();

    public static void main(String[] args) {
        String dir = ".";
        List<String> decks = new ArrayList<>();
        int hero = 1, games = 1, clock = 3600;
        Set<Integer> pilots = new HashSet<>();
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--dir": dir = args[++i]; break;
                case "--hero": hero = Integer.parseInt(args[++i]); break;
                case "--games": games = Integer.parseInt(args[++i]); break;
                case "--clock": clock = Integer.parseInt(args[++i]); break;
                case "--url": url = args[++i]; break;
                case "--session": session = args[++i]; break;
                case "--pilots":
                    for (String x : args[++i].split(",")) { if (!x.trim().isEmpty()) pilots.add(Integer.parseInt(x.trim())); }
                    break;
                case "--decks":
                    while (i + 1 < args.length && !args[i + 1].startsWith("--")) decks.add(args[++i]);
                    break;
                default: break;
            }
        }
        pilots.add(hero);
        List<String> sessions = new ArrayList<>();
        System.setProperty("java.awt.headless", "true");
        forge.gui.GuiBase.setInterface(new forge.GuiDesktop());
        FModel.initialize(null, null);
        GameType type = GameType.Commander;
        GameRules rules = new GameRules(type);
        rules.setAppliedVariants(EnumSet.of(type));
        rules.setSimTimeout(clock);
        List<RegisteredPlayer> pp = new ArrayList<>();
        for (int i = 1; i <= decks.size(); i++) {
            Deck d = DeckSerializer.fromFile(new File(dir, decks.get(i - 1)));
            if (d == null) {
                System.out.println("Could not load deck - " + decks.get(i - 1));
                System.exit(2);
            }
            String name = "Ai(" + i + ")-" + d.getName();
            RegisteredPlayer rp = RegisteredPlayer.forCommander(d);
            if (pilots.contains(i)) {
                String sess = i == hero ? session : session + "/s" + i;
                sessions.add(sess);
                PilotLobby lp = new PilotLobby(name, sess);
                lp.setAiProfile("Default");
                rp.setPlayer(lp);
            } else {
                rp.setPlayer(GamePlayerUtil.createAiPlayer(name, i - 1, ""));
            }
            pp.add(rp);
        }
        System.out.println("Pilot mode: seats " + pilots + " are piloted");
        Match mc = new Match(rules, pp, "Test");
        for (int g = 0; g < games; g++) {
            gameNo = g + 1;
            for (String sess : sessions) post("{\"session\":" + q(sess) + ",\"type\":\"start\",\"game\":" + gameNo + "}", 20);
            SimulateMatch.simulateSingleMatch(mc, g, true);
            System.out.flush();
        }
        System.exit(0);
    }

    /** POST JSON, return the body or null on any failure. */
    static String post(String json, int timeoutSeconds) {
        try {
            HttpRequest req = HttpRequest.newBuilder(URI.create(url)).timeout(Duration.ofSeconds(timeoutSeconds))
                    .header("Content-Type", "application/json").POST(HttpRequest.BodyPublishers.ofString(json)).build();
            HttpResponse<String> r = http.send(req, HttpResponse.BodyHandlers.ofString());
            return r.statusCode() == 200 ? r.body().trim() : null;
        } catch (Exception e) {
            return null;
        }
    }

    static String q(String s) {
        if (s == null) return "\"\"";
        StringBuilder b = new StringBuilder("\"");
        for (char c : s.toCharArray()) {
            switch (c) {
                case '"': b.append("\\\""); break;
                case '\\': b.append("\\\\"); break;
                case '\n': b.append("\\n"); break;
                case '\r': break;
                case '\t': b.append(' '); break;
                default: if (c < 32) b.append(' '); else b.append(c);
            }
        }
        return b.append('"').toString();
    }

    static String names(Iterable<Card> cards) {
        StringBuilder b = new StringBuilder("[");
        boolean first = true;
        for (Card c : cards) {
            if (!first) b.append(',');
            first = false;
            b.append(q(c.getName()));
        }
        return b.append(']').toString();
    }

    static class PilotLobby extends LobbyPlayerAi {
        final String sess;
        PilotLobby(String name, String sess) { super(name, null); this.sess = sess; }

        @Override
        public Player createIngamePlayer(Game game, final int id) {
            Player ai = new Player(getName(), game, id);
            ai.setFirstController(new PilotController(game, ai, this, sess));
            return ai;
        }
    }

    static class PilotController extends PlayerControllerAi {
        private final Game game;
        private final Player me;
        private final String session;
        private int lastTurn = -1, asksThisTurn = 0, myTurns = 0, lastOwnTurn = -1;
        private final Set<String> triedThisTurn = new HashSet<>();
        private final Set<Integer> heldLands = new HashSet<>();
        private boolean loopedThisTurn = false;
        private int searchAsks = 0;
        private String loopKey = null;               // the untap ability the mana loop used this turn: no use activating it again by hand
        private int offAsks = 0, sideAsks = 0;       // asks outside my main phases; asks about attacks, blocks and trigger targets
        private String passedAt = "";
        private final Set<String> vetoed = new HashSet<>();      // plays the pilot turned down this turn when the engine's AI wanted them
        private List<String> seq = null;             // a sequence of plays the pilot asked to repeat
        private List<String> seqTargets = null, seqSacs = null;
        private final List<Card> sacMarked = new ArrayList<>();
        private final Map<String, String> trigChoice = new java.util.HashMap<>();
        private final Map<Integer, GameObject> trigAnswered = new java.util.HashMap<>();
        private final Map<String, GameObject> trigEcho = new java.util.HashMap<>();
        private int seqIdx = 0, seqCycles = 0;
        private long seqMetric = 0;
        private SpellAbility repeating = null;      // after a loop: an ability being repeated without asking again
        private int repeats = 0;

        /** An activated ability on my board that untaps a permanent of mine which also taps for mana. */
        private SpellAbility[] findLoop() {
            for (Card c : me.getCardsIn(ZoneType.Battlefield)) {
                for (SpellAbility sa : c.getSpellAbilities()) {
                    try {
                        if (sa == null || !sa.isActivatedAbility() || sa.isManaAbility() || sa.getApi() != ApiType.Untap || sa.usesTargeting()) continue;
                        String def = sa.hasParam("Defined") ? sa.getParam("Defined") : "Self";
                        Card src = "Self".equals(def) ? c : "Enchanted".equals(def) ? c.getEnchantingCard() : "Equipped".equals(def) ? c.getEquipping() : null;
                        if (src == null || src.getController() != me || !src.isInZone(ZoneType.Battlefield)) continue;
                        SpellAbility mana = manaOf(src);
                        if (mana == null && !src.isTapped()) continue;       // can't tap for mana now (summoning sick or switched off)
                        if (src.getManaAbilities().isEmpty()) continue;
                        if (src.isCreature() && src.isSick()) continue;      // came in this turn: it cannot tap for mana yet
                        int makes = 0;
                        for (SpellAbility m : src.getManaAbilities()) {
                            try {
                                m.setActivatingPlayer(me);
                                String prod = m.hasParam("Produced") ? m.getParam("Produced") : "";
                                String amt = m.hasParam("Amount") ? m.getParam("Amount") : "1";
                                // an amount that depends on the board (Bloom Tender, Sanctum Weaver) cannot be read off the card: let the loop itself find out
                                boolean varies = prod.startsWith("Special") || !amt.matches("\\d+");
                                makes = Math.max(makes, varies ? 99 : m.amountOfManaGenerated(true));
                            } catch (RuntimeException e) { /* next */ }
                        }
                        int costs = 0;
                        try { if (sa.getPayCosts() != null && sa.getPayCosts().getTotalMana() != null) costs = sa.getPayCosts().getTotalMana().getCMC(); } catch (RuntimeException e) { /* free */ }
                        if (DEBUG) System.out.println("DBG loopcheck " + src + " makes=" + makes + " costs=" + costs + " sick=" + src.isSick());
                        if (makes <= costs) continue;                        // each round would not gain mana: not a loop
                        boolean safe = true;
                        if (sa.getPayCosts() != null) {
                            for (forge.game.cost.CostPart part : sa.getPayCosts().getCostParts()) {
                                if (part instanceof forge.game.cost.CostPartMana) continue;
                                if (part instanceof forge.game.cost.CostPutCounter && !src.isCreature()) continue;   // Devoted Druid as a Vehicle
                                safe = false;
                            }
                        }
                        if (!safe) continue;
                        sa.setActivatingPlayer(me);
                        if (!sa.canPlay()) continue;
                        return new SpellAbility[] { sa, mana };
                    } catch (RuntimeException e) { /* try the next ability */ }
                }
            }
            return null;
        }

        /** Legal targets of a play that needs exactly one, so the pilot can pick it; null otherwise. */
        private List<GameObject> candidates(SpellAbility sa) {
            try {
                if (!sa.usesTargeting()) return null;
                TargetRestrictions tr = sa.getTargetRestrictions();
                if (tr == null || tr.getMinTargets(sa.getHostCard(), sa) != 1 || tr.getMaxTargets(sa.getHostCard(), sa) != 1) { if (DEBUG) System.out.println("DBG cand minmax " + sa.getHostCard() + " " + (tr == null ? "null" : tr.getMinTargets() + "/" + tr.getMaxTargets())); return null; }
                List<GameObject> all = new ArrayList<>(tr.getAllCandidates(sa, true));
                if (all.isEmpty()) {            // Auras: Forge lists no candidates this way, so check what can legally be enchanted
                    for (Card c : game.getCardsIn(ZoneType.Battlefield)) { if (sa.canTarget(c)) all.add(c); }
                }
                for (SpellAbilityStackInstance si : game.getStack()) {      // counterspells and the like
                    try { if (si.getSpellAbility() != sa && sa.canTarget(si.getSpellAbility())) all.add(si.getSpellAbility()); } catch (RuntimeException e) { /* skip */ }
                }
                if (all.isEmpty()) return null;
                List<GameObject> mine = new ArrayList<>(), rest = new ArrayList<>();
                for (GameObject e : all) {
                    boolean own = e == me || (e instanceof Card && ((Card) e).getController() == me) || (e instanceof SpellAbility && ((SpellAbility) e).getActivatingPlayer() == me);
                    (own ? mine : rest).add(e);
                }
                List<GameObject> out = new ArrayList<>();
                for (int i = 0; i < Math.max(mine.size(), rest.size()) && out.size() < 18; i++) {     // keep both sides represented
                    if (i < mine.size()) out.add(mine.get(i));
                    if (i < rest.size() && out.size() < 18) out.add(rest.get(i));
                }
                return out;
            } catch (RuntimeException e) {
                if (DEBUG) System.out.println("DBG cand ex " + e);
                return null;
            }
        }

        /** What could be sacrificed to pay this play's cost, when the cost is "sacrifice a <something>" (not the card itself). */
        private List<Card> sacChoices(SpellAbility sa) {
            try {
                if (sa.getPayCosts() == null) return null;
                for (forge.game.cost.CostPart part : sa.getPayCosts().getCostParts()) {
                    if (!(part instanceof forge.game.cost.CostSacrifice) || part.payCostFromSource()) continue;
                    List<Card> out = new ArrayList<>();
                    for (Card c : me.getCardsIn(ZoneType.Battlefield)) {
                        if (c.isValid(part.getType().split(";"), me, sa.getHostCard(), sa) && out.size() < 16) out.add(c);
                    }
                    return out.size() < 2 ? null : out;
                }
            } catch (RuntimeException e) { /* none */ }
            return null;
        }

        private boolean hasSacCost(SpellAbility sa) {
            try {
                if (sa.getPayCosts() == null) return false;
                for (forge.game.cost.CostPart part : sa.getPayCosts().getCostParts()) { if (part instanceof forge.game.cost.CostSacrifice) return true; }
            } catch (RuntimeException e) { /* no */ }
            return false;
        }

        /** Steers the engine's own choice of what to sacrifice for the next payment. */
        private void markSac(Card c) {
            if (c == null) return;
            sacMarked.add(c);
            c.setSVar("SacMe", "6");
        }

        private void clearSacMarks() {
            for (Card c : sacMarked) { try { c.removeSVar("SacMe"); } catch (RuntimeException e) { /* gone */ } }
            sacMarked.clear();
        }

        /** For a play with X in its cost: fix X at the largest value that can really be paid, so the payment cannot fail. */
        private void settleX(SpellAbility sa) {
            try {
                if (!sa.costHasManaX() || sa.getPayCosts() == null || sa.getPayCosts().getCostMana() == null) return;
                int per = sa.getPayCosts().getCostMana().getAmountOfX();
                if (per <= 0) return;
                sa.setXManaCostPaid(0);
                int x = Math.max(0, forge.ai.ComputerUtilMana.determineLeftoverMana(sa, me, false) / per);
                for (; x > 0; x--) {
                    sa.setXManaCostPaid(x);
                    if (ComputerUtilCost.canPayCost(sa, me, false)) break;
                }
                // the engine's estimate stops at 99 mana; with a mana loop's output in the pool, look higher
                int fixed = sa.getPayCosts().getTotalMana() == null ? 0 : sa.getPayCosts().getTotalMana().getCMC();
                int hi = Math.min(400, (forge.ai.ComputerUtilMana.getAvailableManaEstimate(me) + me.getManaPool().totalMana() - fixed) / per);
                int lo = x;
                while (hi > lo) {
                    int mid = (lo + hi + 1) / 2;
                    sa.setXManaCostPaid(mid);
                    if (ComputerUtilCost.canPayCost(sa, me, false)) lo = mid; else hi = mid - 1;
                }
                x = lo;
                sa.setXManaCostPaid(Math.max(0, x));
                if (DEBUG) System.out.println("DBG settleX " + sa.getHostCard() + " X=" + x);
            } catch (RuntimeException e) { /* leave X to the engine */ }
        }

        /** Plays a chosen ability. A mana ability (a sacrifice outlet that makes mana) resolves at once, off the stack. */
        private List<SpellAbility> play(SpellAbility sa) {
            List<SpellAbility> out = new ArrayList<>();
            settleX(sa);
            if (sa.isManaAbility()) {
                ComputerUtil.playNoStack(me, sa, game, false);
                clearSacMarks();
                return out;                 // nothing for the engine to play; it comes back after any triggers
            }
            out.add(sa);
            return out;
        }

        private int aiTargetIndex(SpellAbility sa, List<GameObject> tc) {
            try {
                if (tc == null || sa.getTargets() == null) return -1;
                int i = tc.indexOf(sa.getTargets().getFirstTargetedCard());
                if (i < 0) i = tc.indexOf(sa.getTargets().getFirstTargetedPlayer());
                if (i < 0) i = tc.indexOf(sa.getTargets().getFirstTargetedSpell());
                return i;
            } catch (RuntimeException e) {
                return -1;
            }
        }

        private String label(GameObject e) {
            if (e instanceof SpellAbility) {
                SpellAbility t = (SpellAbility) e;
                return "the spell " + (t.getHostCard() == null ? "?" : t.getHostCard().getName()) + " on the stack (" + (t.getActivatingPlayer() == me ? "yours" : strip(t.getActivatingPlayer()) + "'s") + ")";
            }
            if (e instanceof Card) {
                Card c = (Card) e;
                String who = c.getController() == me ? "yours" : c.getController().getName().replaceFirst("^Ai.[0-9]+.-", "") + "'s";
                return c.getName() + (c.isCreature() ? " " + c.getNetPower() + "/" + c.getNetToughness() : "") + (c.isTapped() ? ", tapped" : "") + " (" + who + ")";
            }
            if (e instanceof Player) return e == me ? "you" : "player " + ((Player) e).getName().replaceFirst("^Ai.[0-9]+.-", "");
            return String.valueOf(e);
        }

        private SpellAbility manaOf(Card src) {
            for (SpellAbility m : src.getManaAbilities()) {
                try {
                    m.setActivatingPlayer(me);
                    if (m.canPlay()) return m;
                } catch (RuntimeException e) { /* next */ }
            }
            return null;
        }

        /** Carries the loop out for real, one activation at a time. Returns the mana gained (0 if it isn't a loop). */
        private int runLoop(SpellAbility untap, int want) {
            String def = untap.hasParam("Defined") ? untap.getParam("Defined") : "Self";
            Card host = untap.getHostCard();
            Card src = "Self".equals(def) ? host : "Enchanted".equals(def) ? host.getEnchantingCard() : host.getEquipping();
            int start = me.getManaPool().totalMana(), last = start;
            for (int i = 0; i < 700 && me.getManaPool().totalMana() - start < want; i++) {
                SpellAbility mana = manaOf(src);
                if (mana != null) ComputerUtil.playNoStack(me, mana, game, false);
                untap.setActivatingPlayer(me);
                if (!untap.canPlay() || !ComputerUtilCost.canPayCost(untap, me, false)) { if (DEBUG) System.out.println("DBG loop stop cantplay i=" + i + " canPlay=" + untap.canPlay()); break; }
                ComputerUtil.playNoStack(me, untap, game, false);
                game.getAction().checkStateEffects(true);
                if (!src.isInZone(ZoneType.Battlefield) || src.isTapped()) { if (DEBUG) System.out.println("DBG loop stop src i=" + i + " tapped=" + src.isTapped()); break; }
                int now = me.getManaPool().totalMana();
                if (DEBUG && i < 4) System.out.println("DBG loop i=" + i + " pool=" + now + " mana=" + mana);
                if (now <= last && !(i == 0 && mana == null)) { if (DEBUG) System.out.println("DBG loop stop nogain i=" + i); break; }            // a round that gains no mana: not a loop
                last = now;
            }
            SpellAbility mana = manaOf(src);
            if (mana != null) ComputerUtil.playNoStack(me, mana, game, false);
            return me.getManaPool().totalMana() - start;
        }

        /** The non-land side of a two-sided spell/land card, or null if the card isn't one. */
        private CardState spellSide(Card c) {
            if (c == null || !c.isModal()) return null;
            try {
                CardState a = c.getState(CardStateName.Original), b = c.getState(CardStateName.Backside);
                if (a == null || b == null) return null;
                boolean al = a.getType().isLand(), bl = b.getType().isLand();
                if (al == bl) return null;
                return al ? b : a;
            } catch (RuntimeException e) {
                return null;
            }
        }

        PilotController(Game game, Player p, LobbyPlayer lp, String sess) {
            super(game, p, lp);
            this.session = sess;
            this.game = game;
            this.me = p;
            try {
                // Triggered abilities are decided and targeted inside the engine's AI; wrap it so the pilot can choose the target.
                final PilotController self = this;
                forge.ai.AiController brains = new forge.ai.AiController(p, game) {
                    @Override
                    public boolean doTrigger(SpellAbility sa, boolean mandatory) {
                        return self.askTarget(sa, super.doTrigger(sa, mandatory));
                    }
                };
                java.lang.reflect.Field f = PlayerControllerAi.class.getDeclaredField("brains");
                f.setAccessible(true);
                f.set(this, brains);
            } catch (Throwable e) {
                System.out.println("Pilot: trigger targets stay with the engine (" + e + ")");
            }
        }

        private String board(Player p) {
            StringBuilder b = new StringBuilder("[");
            boolean first = true;
            for (Card c : p.getCardsIn(ZoneType.Battlefield)) {
                if (c.isLand()) continue;
                if (!first) b.append(',');
                first = false;
                String label = c.getName() + (c.isCreature() ? " " + c.getNetPower() + "/" + c.getNetToughness() : "")
                        + (c.isTapped() ? " (tapped)" : "");
                b.append(q(label));
            }
            return b.append(']').toString();
        }

        private List<Card> commanders(Player p) {
            List<Card> out = new ArrayList<>();
            for (Card c : p.getCardsIn(ZoneType.Command)) {
                if (c.isCommander()) out.add(c);
            }
            return out;
        }

        private int lands(Player p, boolean untappedOnly) {
            int n = 0;
            for (Card c : p.getCardsIn(ZoneType.Battlefield)) {
                if (c.isLand() && (!untappedOnly || !c.isTapped())) n++;
            }
            return n;
        }

        private static String strip(Player p) { return p == null ? "" : p.getName().replaceFirst("^Ai.[0-9]+.-", ""); }

        private String stackJson() {
            StringBuilder b = new StringBuilder("[");
            boolean first = true;
            for (SpellAbilityStackInstance si : game.getStack()) {
                if (!first) b.append(',');
                first = false;
                Player who = si.getActivatingPlayer();
                b.append(q((si.getSourceCard() == null ? "ability" : si.getSourceCard().getName()) + " (" + (who == me ? "yours" : strip(who) + "'s") + ")"));
            }
            return b.append(']').toString();
        }

        /** Counters that are per turn are reset here, whichever hook runs first in a turn. */
        private void tick() {
            PhaseHandler ph = game.getPhaseHandler();
            if (ph.getTurn() != lastTurn) {
                lastTurn = ph.getTurn();
                asksThisTurn = 0;
                offAsks = 0;
                sideAsks = 0;
                searchAsks = 0;
                loopKey = null;
                passedAt = "";
                vetoed.clear();
                trigChoice.clear();
                trigAnswered.clear();
                trigEcho.clear();
                triedThisTurn.clear();
                heldLands.clear();
                loopedThisTurn = false;
                repeating = null;
                repeats = 0;
                seq = null;
            }
        }

        /** Rough measure of how far ahead this seat is; a repeated sequence must keep raising it to count as a loop. */
        private long metric() {
            long m = me.getManaPool().totalMana() + me.getLife() + me.getCardsIn(ZoneType.Hand).size() * 2L + me.getCardsIn(ZoneType.Battlefield).size();
            for (Card c : me.getCardsIn(ZoneType.Battlefield)) { if (c.isCreature()) m += Math.max(0, c.getNetPower()); }
            for (Player o : game.getPlayers()) {
                if (o == me) continue;
                m -= Math.max(0, o.getLife());
                m -= o.getCardsIn(ZoneType.Library).size();
                m -= o.getCardsIn(ZoneType.Battlefield).size();
                m += o.getPoisonCounters();
            }
            return m;
        }

        private String state() {
            PhaseHandler ph = game.getPhaseHandler();
            StringBuilder b = new StringBuilder();
            b.append("\"session\":").append(q(session)).append(",\"game\":").append(gameNo)
             .append(",\"turn\":").append(ph.getTurn()).append(",\"round\":").append(Math.max(1, myTurns)).append(",\"phase\":").append(q(String.valueOf(ph.getPhase())))
             .append(",\"active\":").append(q(ph.getPlayerTurn() == me ? "you" : strip(ph.getPlayerTurn())))
             .append(",\"stack\":").append(stackJson())
             .append(",\"me\":{\"life\":").append(me.getLife()).append(",\"pool\":").append(me.getManaPool().totalMana())
             .append(",\"hand\":").append(names(me.getCardsIn(ZoneType.Hand)))
             .append(",\"command\":").append(names(commanders(me)))
             .append(",\"board\":").append(board(me))
             .append(",\"lands\":").append(lands(me, false)).append(",\"lands_untapped\":").append(lands(me, true))
             .append(",\"graveyard\":").append(me.getCardsIn(ZoneType.Graveyard).size())
             .append(",\"library\":").append(me.getCardsIn(ZoneType.Library).size()).append("},\"opponents\":[");
            boolean first = true;
            for (Player o : game.getPlayers()) {
                if (o == me) continue;
                if (!first) b.append(',');
                first = false;
                b.append("{\"name\":").append(q(o.getName())).append(",\"life\":").append(o.getLife())
                 .append(",\"hand\":").append(o.getCardsIn(ZoneType.Hand).size())
                 .append(",\"lands\":").append(lands(o, false)).append(",\"board\":").append(board(o)).append('}');
            }
            return b.append(']').toString();
        }

        @Override
        public void declareAttackers(Player attacker, Combat combat) {
            super.declareAttackers(attacker, combat);
            if (attacker != me) return;
            Map<Card, GameEntity> ai = new LinkedHashMap<>();
            try {
                tick();
                for (Card c : combat.getAttackers()) ai.put(c, combat.getDefenderByAttacker(c));
                List<Card> can = new ArrayList<>();
                for (Card c : me.getCardsIn(ZoneType.Battlefield)) { if (c.isCreature() && CombatUtil.canAttack(c)) can.add(c); }
                if (can.isEmpty() || sideAsks >= 10) return;
                List<GameEntity> defs = new ArrayList<>(combat.getDefenders());
                StringBuilder b = new StringBuilder("{\"type\":\"attack\",").append(state()).append(",\"defenders\":[");
                for (int i = 0; i < defs.size(); i++) { if (i > 0) b.append(','); b.append(q(label(defs.get(i)))); }
                b.append("],\"attackers\":[");
                for (int i = 0; i < can.size() && i < 24; i++) {
                    if (i > 0) b.append(',');
                    b.append("{\"i\":").append(i).append(",\"card\":").append(q(label(can.get(i)))).append(",\"ai\":").append(defs.indexOf(ai.get(can.get(i)))).append('}');
                }
                b.append("]}");
                sideAsks++;
                String r = post(b.toString(), 240);
                if (r == null || r.startsWith("ai")) return;
                combat.clearAttackers();
                if (!r.startsWith("none")) {
                    for (String tok : r.trim().split("\\s+")) {
                        String[] it = tok.split(":");
                        if (it.length != 2 || !it[0].matches("\\d+") || !it[1].matches("\\d+")) continue;
                        int a = Integer.parseInt(it[0]), d = Integer.parseInt(it[1]);
                        if (a >= can.size() || d >= defs.size() || combat.isAttacking(can.get(a))) continue;
                        if (CombatUtil.canAttack(can.get(a), defs.get(d))) combat.addAttacker(can.get(a), defs.get(d));
                    }
                }
                if (!CombatUtil.validateAttackers(combat)) throw new IllegalStateException("illegal attack");
            } catch (RuntimeException e) {
                try {                                   // anything wrong: back to the engine's own attack
                    combat.clearAttackers();
                    for (Map.Entry<Card, GameEntity> en : ai.entrySet()) combat.addAttacker(en.getKey(), en.getValue());
                } catch (RuntimeException e2) { /* leave it */ }
            }
        }

        @Override
        public void declareBlockers(Player defender, Combat combat) {
            super.declareBlockers(defender, combat);
            if (defender != me) return;
            List<Card[]> ai = new ArrayList<>();
            try {
                tick();
                List<Card> atk = new ArrayList<>();
                for (Card a : combat.getAttackers()) {
                    GameEntity d = combat.getDefenderByAttacker(a);
                    if (d == me || (d instanceof Card && ((Card) d).getController() == me)) atk.add(a);
                }
                List<Card> can = new ArrayList<>();
                for (Card c : me.getCardsIn(ZoneType.Battlefield)) { if (c.isCreature() && CombatUtil.canBlock(c, combat)) can.add(c); }
                for (Card a : atk) { for (Card bl : combat.getBlockers(a)) { if (bl.getController() == me) ai.add(new Card[] { a, bl }); } }
                if (atk.isEmpty() || can.isEmpty() || sideAsks >= 10) return;
                StringBuilder b = new StringBuilder("{\"type\":\"block\",").append(state()).append(",\"attackers\":[");
                for (int i = 0; i < atk.size() && i < 24; i++) {
                    if (i > 0) b.append(',');
                    GameEntity d = combat.getDefenderByAttacker(atk.get(i));
                    b.append("{\"i\":").append(i).append(",\"card\":").append(q(label(atk.get(i)) + (d == me ? "" : ", attacking your " + d))).append('}');
                }
                b.append("],\"blockers\":[");
                for (int j = 0; j < can.size() && j < 24; j++) {
                    if (j > 0) b.append(',');
                    int aiA = -1;
                    for (Card[] pr : ai) { if (pr[1] == can.get(j)) aiA = atk.indexOf(pr[0]); }
                    b.append("{\"j\":").append(j).append(",\"card\":").append(q(label(can.get(j)))).append(",\"ai\":").append(aiA).append('}');
                }
                b.append("]}");
                sideAsks++;
                String r = post(b.toString(), 240);
                if (r == null || r.startsWith("ai")) return;
                for (Card[] pr : ai) combat.removeBlockAssignment(pr[0], pr[1]);
                if (!r.startsWith("none")) {
                    Set<Card> used = new HashSet<>();
                    for (String tok : r.trim().split("\\s+")) {
                        String[] it = tok.split(":");
                        if (it.length != 2 || !it[0].matches("\\d+") || !it[1].matches("\\d+")) continue;
                        int j = Integer.parseInt(it[0]), a = Integer.parseInt(it[1]);
                        if (j >= can.size() || a >= atk.size() || !used.add(can.get(j))) continue;
                        if (CombatUtil.canBlock(atk.get(a), can.get(j), combat)) combat.addBlocker(atk.get(a), can.get(j));
                    }
                }
                if (CombatUtil.validateBlocks(combat, me) != null) throw new IllegalStateException("illegal block");
            } catch (RuntimeException e) {
                try {
                    for (Card a : new ArrayList<>(combat.getAttackers())) {
                        for (Card bl : new ArrayList<>(combat.getBlockers(a))) { if (bl.getController() == me) combat.removeBlockAssignment(a, bl); }
                    }
                    for (Card[] pr : ai) combat.addBlocker(pr[0], pr[1]);
                } catch (RuntimeException e2) { /* leave it */ }
            }
        }

        /** After the engine's AI has picked (or declined) a single target, the pilot may choose it. True if a target is set. */
        private boolean askTarget(SpellAbility sa, boolean ok) {
            try {
                tick();
                if (sa == null || sa.getHostCard() == null || sa.getActivatingPlayer() != me) return ok;
                GameObject again = trigAnswered.get(sa.getId());                 // the engine asks about the same trigger more than once
                if (again != null) {
                    try { if (sa.canTarget(again)) { sa.resetTargets(); sa.getTargets().add(again); return true; } } catch (RuntimeException e) { /* ask the AI's */ }
                    return ok;
                }
                List<GameObject> tc = candidates(sa);
                if (tc != null && sa.getApi() == ApiType.TapOrUntap) {
                    List<GameObject> mineMana = new ArrayList<>(), mineOther = new ArrayList<>(), theirs = new ArrayList<>(), locks = new ArrayList<>();
                    for (Card c : game.getCardsIn(ZoneType.Battlefield)) {
                        try {
                            if (!sa.canTarget(c)) continue;
                            if (c.getController() == me) {
                                if (c.isTapped()) (c.getManaAbilities().isEmpty() ? mineOther : mineMana).add(c);
                                else if (String.valueOf(c.getOracleText()).contains("is untapped")) locks.add(c);
                            } else if (!c.isTapped() && (c.isLand() || c.isCreature() || c.isArtifact())) theirs.add(c);
                        } catch (RuntimeException e) { /* skip */ }
                    }
                    tc = new ArrayList<>();
                    for (GameObject o : mineMana) { if (tc.size() < 8) tc.add(o); }
                    for (GameObject o : mineOther) { if (tc.size() < 10) tc.add(o); }
                    for (GameObject o : locks) { if (tc.size() < 12) tc.add(o); }
                    for (GameObject o : theirs) { if (tc.size() < 22) tc.add(o); }
                    if (tc.isEmpty()) return ok;
                    if (tc.size() == 1) { sa.resetTargets(); sa.getTargets().add(tc.get(0)); trigAnswered.put(sa.getId(), tc.get(0)); return true; }
                }
                if (tc == null || tc.size() < 2) return ok;
                int aiT = ok ? aiTargetIndex(sa, tc) : -1;
                String src = sa.getHostCard().getName() + "|" + sa.getApi();      // not the ability's text: that changes once a target is set
                GameObject echo = trigEcho.remove(src);               // the engine comes back once with the target just chosen: not a new question
                if (echo != null && aiT >= 0 && tc.get(aiT).equals(echo)) return ok;
                if (seq != null || repeating != null || sideAsks >= 10) {
                    String want = trigChoice.get(src);           // same trigger again in a loop: same answer, no new question
                    if (want != null) {
                        for (GameObject o : tc) {
                            if (label(o).startsWith(want) && !(o instanceof Player && ((Player) o).hasLost())) { sa.resetTargets(); sa.getTargets().add(o); return true; }
                        }
                    }
                    return ok;
                }
                boolean tapUntap = sa.getApi() == ApiType.TapOrUntap;
                StringBuilder b = new StringBuilder("{\"type\":\"target\",").append(state()).append(",\"card\":").append(q(sa.getHostCard().getName()))
                        .append(",\"text\":").append(q(String.valueOf(sa))).append(",\"tap_untap\":").append(tapUntap).append(",\"ai_target\":").append(aiT).append(",\"targets\":[");
                for (int t = 0; t < tc.size(); t++) {
                    if (t > 0) b.append(',');
                    String lab = label(tc.get(t));
                    if (tapUntap && tc.get(t) instanceof Card) {
                        Card c = (Card) tc.get(t);
                        lab = (c.getController() != me ? "TAP " : c.isTapped() ? "UNTAP " : "TAP (switch off) ") + lab;
                    }
                    b.append(q(lab));
                }
                b.append("]}");
                sideAsks++;
                String r = post(b.toString(), 240);
                if (r == null || !r.trim().matches("\\d+")) return ok;
                int t = Integer.parseInt(r.trim());
                if (t < 0 || t >= tc.size()) return ok;
                trigAnswered.put(sa.getId(), tc.get(t));
                trigEcho.put(src, tc.get(t));
                String lab = label(tc.get(t));
                trigChoice.put(src, lab.matches("^.* [0-9-]+/[0-9-]+.*$") ? lab.replaceFirst(" [0-9-]+/[0-9-]+.*$", "") : lab);
                if (t == aiT) return ok;
                sa.resetTargets();
                sa.getTargets().add(tc.get(t));
                return true;
            } catch (RuntimeException e) {
                return ok;
            }
        }

        /** Searching a library (tutors) or picking a card to move: the engine's AI picks, then the pilot may choose. */
        @Override
        public Card chooseSingleCardForZoneChange(ZoneType destination, List<ZoneType> origin, SpellAbility sa, forge.game.card.CardCollection fetchList,
                forge.game.player.DelayedReveal delayedReveal, String selectPrompt, boolean isOptional, Player decider) {
            Card ai = super.chooseSingleCardForZoneChange(destination, origin, sa, fetchList, delayedReveal, selectPrompt, isOptional, decider);
            try {
                tick();
                if (decider != me || sa == null || sa.getHostCard() == null || fetchList == null || fetchList.size() < 2 || searchAsks >= 6) return ai;
                Map<String, Card> byName = new LinkedHashMap<>();
                for (Card c : fetchList) { if (byName.size() < 80) byName.putIfAbsent(c.getName(), c); }
                if (byName.size() < 2) return ai;
                List<String> names = new ArrayList<>(byName.keySet());
                StringBuilder b = new StringBuilder("{\"type\":\"search\",").append(state()).append(",\"card\":").append(q(sa.getHostCard().getName()))
                        .append(",\"text\":").append(q(String.valueOf(sa))).append(",\"to\":").append(q(String.valueOf(destination)))
                        .append(",\"from\":").append(q(origin == null ? "" : String.valueOf(origin)))
                        .append(",\"optional\":").append(isOptional).append(",\"ai\":").append(ai == null ? -1 : names.indexOf(ai.getName())).append(",\"choices\":[");
                for (int i = 0; i < names.size(); i++) {
                    Card c = byName.get(names.get(i));
                    if (i > 0) b.append(',');
                    b.append("{\"name\":").append(q(c.getName())).append(",\"cost\":").append(q(c.getManaCost() == null ? "" : c.getManaCost().toString()))
                     .append(",\"type\":").append(q(String.valueOf(c.getType()))).append('}');
                }
                b.append("]}");
                searchAsks++;
                String r = post(b.toString(), 240);
                if (r == null || !r.trim().matches("\\d+")) return ai;
                int i = Integer.parseInt(r.trim());
                return i >= 0 && i < names.size() ? byName.get(names.get(i)) : ai;
            } catch (RuntimeException e) {
                return ai;
            }
        }

        /** Tap or untap (Derevi and the like): untap my own tapped permanent, tap anything else. */
        @Override
        public boolean chooseBinary(SpellAbility sa, String question, PlayerController.BinaryChoiceType kindOfChoice, Boolean defaultVal) {
            try {
                if (kindOfChoice == PlayerController.BinaryChoiceType.TapOrUntap && sa != null && sa.getTargets() != null) {
                    Card t = sa.getTargets().getFirstTargetedCard();
                    if (t != null) {                                                       // true = tap
                        if (t.getController() != me) return true;
                        if (t.isTapped()) return false;
                        return String.valueOf(t.getOracleText()).contains("is untapped");   // our own Orb or Trinisphere: tapping it switches it off
                    }
                }
            } catch (RuntimeException e) { /* fall through */ }
            return super.chooseBinary(sa, question, kindOfChoice, defaultVal);
        }

        @Override
        public boolean mulliganKeepHand(Player firstPlayer, int cardsToReturn) {
            boolean ai = super.mulliganKeepHand(firstPlayer, cardsToReturn);
            String r = post("{\"type\":\"mulligan\"," + state() + ",\"cards_to_return\":" + cardsToReturn
                    + ",\"ai_keep\":" + ai + "}", 180);
            if (r == null) return ai;
            if (r.startsWith("keep")) return true;
            if (r.startsWith("mull")) return false;
            return ai;
        }

        @Override
        public List<SpellAbility> chooseSpellAbilityToPlay() {
            List<SpellAbility> aiChoice = super.chooseSpellAbilityToPlay();
            try {
                PhaseHandler ph = game.getPhaseHandler();
                if (ph.isPlayerTurn(me) && ph.getTurn() != lastOwnTurn) {
                    lastOwnTurn = ph.getTurn();
                    myTurns++;                 // rounds: this seat's own turn count
                }
                boolean myMain = ph.isPlayerTurn(me) && (ph.is(PhaseType.MAIN1) || ph.is(PhaseType.MAIN2)) && game.getStack().isEmpty();
                SpellAbility aiSa = (aiChoice == null || aiChoice.isEmpty()) ? null : aiChoice.get(0);
                tick();
                clearSacMarks();
                boolean offTurn = !myMain;
                if (offTurn) {
                    // Outside my own main phases the pilot is asked when the engine's AI wants to act, when an opponent has
                    // something on the stack, and in the end step just before my turn.
                    if (aiSa != null && aiSa.isLandAbility()) return aiChoice;
                    if (aiSa != null && aiSa.getHostCard() != null && vetoed.contains(aiSa.getHostCard().getName() + "|" + aiSa)) return null;
                    boolean oppStack = !game.getStack().isEmpty() && game.getStack().peek().getActivatingPlayer() != me;
                    boolean lastEnd = ph.is(PhaseType.END_OF_TURN) && !ph.isPlayerTurn(me) && game.getStack().isEmpty()
                            && game.getNextPlayerAfter(ph.getPlayerTurn()) == me;
                    if (!(aiSa != null || oppStack || lastEnd) || offAsks >= 3) return aiChoice;
                    String at = ph.getTurn() + "/" + ph.getPhase() + "/" + game.getStack().size();
                    if (at.equals(passedAt)) return aiChoice;
                    passedAt = at;
                }
                if (aiSa != null && aiSa.isLandAbility()) {
                    // Land drops stay with Forge, except a spell/land card: the pilot says whether to spend it as a land.
                    Card h = aiSa.getHostCard();
                    CardState spell = spellSide(h);
                    if (spell == null) return aiChoice;
                    boolean hold = heldLands.contains(h.getId());
                    if (!hold) {
                        int otherLands = 0;
                        for (Card c : me.getCardsIn(ZoneType.Hand)) { if (c != h && c.isLand() && spellSide(c) == null) otherLands++; }
                        String r = post("{\"type\":\"land\"," + state() + ",\"card\":" + q(h.getName())
                                + ",\"spell_side\":" + q(spell.getName()) + ",\"spell_cost\":" + q(String.valueOf(spell.getManaCost()))
                                + ",\"spell_text\":" + q(String.valueOf(spell.getOracleText())) + ",\"other_lands_in_hand\":" + otherLands + "}", 240);
                        hold = r != null && r.startsWith("hold");
                        if (hold) heldLands.add(h.getId());
                    }
                    if (!hold) return aiChoice;
                    // Held for its spell: play an ordinary land from hand instead if there is one, else go on to spells.
                    for (SpellAbility sa : ComputerUtilAbility.getSpellAbilities(ComputerUtilAbility.getAvailableCards(game, me), me)) {
                        if (sa == null || !sa.isLandAbility() || sa.getHostCard() == null) continue;
                        Card c = sa.getHostCard();
                        if (c == h || heldLands.contains(c.getId()) || spellSide(c) != null || !c.isInZone(ZoneType.Hand)) continue;
                        sa.setActivatingPlayer(me);
                        try { if (!sa.canPlay()) continue; } catch (RuntimeException e) { continue; }
                        List<SpellAbility> land = new ArrayList<>();
                        land.add(sa);
                        return land;
                    }
                    aiChoice = null;
                    aiSa = null;
                }
                // After a loop, an ability the pilot chose (a mana sink such as Walking Ballista) is repeated while the engine's
                // own AI still wants it, without asking each time.
                if (repeating != null) {
                    try {
                        repeating.setActivatingPlayer(me);
                        if (repeats < 400 && repeating.getHostCard() != null && repeating.getHostCard().isInZone(ZoneType.Battlefield) && repeating.canPlay()
                                && getAi().canPlaySa(repeating) == AiPlayDecision.WillPlay && ComputerUtilCost.canPayCost(repeating, me, false)) {
                            repeats++;
                            List<SpellAbility> again = new ArrayList<>();
                            again.add(repeating);
                            return again;
                        }
                    } catch (RuntimeException e) { /* fall through and ask */ }
                    repeating = null;
                }
                // A sequence the pilot asked to repeat: play the next step while it stays legal and each full round gets somewhere.
                if (seq != null && !offTurn) {
                    if (seqIdx == 0) {
                        long m = metric();
                        boolean alive = false;
                        for (Player o : game.getPlayers()) { if (o != me && !o.hasLost()) alive = true; }
                        if ((seqCycles > 0 && m <= seqMetric) || seqCycles >= 300 || !alive) {
                            System.out.println("Pilot loop: " + me.getName() + " repeated a sequence " + seqCycles + " times");
                            post("{\"type\":\"loop\",\"session\":" + q(session) + ",\"game\":" + gameNo + ",\"rounds\":" + seqCycles + "}", 20);
                            seq = null;
                        }
                        seqMetric = m;
                    }
                    if (seq != null) {
                        SpellAbility next = null;
                        String key = seq.get(seqIdx), want = seqTargets.get(seqIdx);
                        for (SpellAbility sa : ComputerUtilAbility.getOriginalAndAltCostAbilities(
                                ComputerUtilAbility.getSpellAbilities(ComputerUtilAbility.getAvailableCards(game, me), me), me)) {
                            if (sa == null || sa.getHostCard() == null || sa.isLandAbility()) continue;
                            if (!key.equals(sa.getHostCard().getName() + "|" + sa)) continue;
                            try {
                                sa.setActivatingPlayer(me);
                                if (!sa.canPlay()) continue;
                                boolean would = !sa.isManaAbility() && getAi().canPlaySa(sa) == AiPlayDecision.WillPlay;
                                if (!ComputerUtilCost.canPayCost(sa, me, false)) continue;
                                if (sa.usesTargeting()) {
                                    List<GameObject> tc = candidates(sa);
                                    GameObject t = null;
                                    if (tc != null && want != null) { for (GameObject o : tc) { if (label(o).startsWith(want)) { t = o; break; } } }
                                    if (t != null) { sa.resetTargets(); sa.getTargets().add(t); }
                                    else if (!would) continue;
                                }
                                next = sa;
                                break;
                            } catch (RuntimeException e) { /* next */ }
                        }
                        if (next == null) {
                            System.out.println("Pilot loop: " + me.getName() + " repeated a sequence " + seqCycles + " times");
                            post("{\"type\":\"loop\",\"session\":" + q(session) + ",\"game\":" + gameNo + ",\"rounds\":" + seqCycles + "}", 20);
                            seq = null;
                        } else {
                            String sacName = seqSacs.get(seqIdx);
                            if (sacName != null && hasSacCost(next)) {
                                for (Card c : me.getCardsIn(ZoneType.Battlefield)) { if (c.getName().equals(sacName)) { markSac(c); break; } }
                            }
                            seqIdx = (seqIdx + 1) % seq.size();
                            if (seqIdx == 0) seqCycles++;
                            return play(next);
                        }
                    }
                }
                if (offTurn ? offAsks >= 3 : asksThisTurn >= (loopedThisTurn ? 30 : 16)) return aiChoice;
                SpellAbility[] loop = (loopedThisTurn || offTurn) ? null : findLoop();

                CardCollection cards = ComputerUtilAbility.getAvailableCards(game, me);
                List<SpellAbility> all = ComputerUtilAbility.getOriginalAndAltCostAbilities(
                        ComputerUtilAbility.getSpellAbilities(cards, me), me);
                List<SpellAbility> opts = new ArrayList<>();
                List<Boolean> aiWould = new ArrayList<>();
                List<List<GameObject>> targetsOf = new ArrayList<>();
                List<Integer> aiTarget = new ArrayList<>();
                Set<String> seen = new HashSet<>();
                int aiIndex = -1;
                String aiKey = aiSa == null || aiSa.getHostCard() == null ? null : aiSa.getHostCard().getName() + "|" + aiSa;
                List<List<Card>> sacOf = new ArrayList<>();
                List<SpellAbility> pool = new ArrayList<>(all);
                if (!offTurn) {
                    for (Card c : me.getCardsIn(ZoneType.Battlefield)) {       // sacrifice outlets that make mana are not ordinary plays to Forge
                        for (SpellAbility m : c.getManaAbilities()) { if (hasSacCost(m)) pool.add(m); }
                    }
                }
                for (SpellAbility sa : pool) {
                    if (sa == null || sa.isLandAbility() || sa.getHostCard() == null) continue;
                    if (sa.isManaAbility() && !hasSacCost(sa)) continue;
                    String key = sa.getHostCard().getName() + "|" + sa;
                    if (key.equals(aiKey)) {            // keep the engine's own prepared choice as the option
                        if (seen.add(key)) {
                            aiIndex = opts.size();
                            opts.add(aiSa);
                            aiWould.add(true);
                            List<GameObject> tc = candidates(aiSa);
                            targetsOf.add(tc);
                            aiTarget.add(aiTargetIndex(aiSa, tc));
                            sacOf.add(sacChoices(aiSa));
                        }
                        continue;
                    }
                    if (key.equals(loopKey) || !seen.add(key)) continue;
                    // a bare "untap this" ability is only worth anything inside a mana loop, which is offered on its own line
                    if (sa.isActivatedAbility() && sa.getApi() == ApiType.Untap && !sa.usesTargeting()) continue;
                    boolean again = triedThisTurn.contains(key);          // tried already this turn: offered again only after a loop, and only if the AI still wants it
                    if (again && !(loopedThisTurn && sa.isActivatedAbility())) continue;
                    sa.setActivatingPlayer(me);
                    boolean would;
                    try {
                        if (!sa.canPlay()) continue;
                        would = !sa.isManaAbility() && getAi().canPlaySa(sa) == AiPlayDecision.WillPlay;   // also sets targets for the AI's line
                        if (!ComputerUtilCost.canPayCost(sa, me, false)) continue;
                    } catch (RuntimeException e) {
                        continue;
                    }
                    // A play that needs exactly one target is offered with its legal targets so the pilot can choose;
                    // other targeted plays are offered only when the built-in AI would make them (with its targets).
                    if (again && !would) continue;
                    List<GameObject> tc = candidates(sa);
                    if (!would && sa.usesTargeting() && tc == null) continue;
                    opts.add(sa);
                    aiWould.add(would);
                    targetsOf.add(tc);
                    aiTarget.add(would ? aiTargetIndex(sa, tc) : -1);
                    sacOf.add(sacChoices(sa));
                    if (opts.size() >= 16) break;
                }
                if (aiSa != null && aiIndex < 0) {
                    aiIndex = opts.size();
                    opts.add(aiSa);
                    aiWould.add(true);
                    targetsOf.add(null);
                    aiTarget.add(-1);
                    sacOf.add(null);
                }
                if (opts.isEmpty() && loop == null) return aiChoice;

                StringBuilder b = new StringBuilder("{\"type\":\"play\",").append(state()).append(",\"ai_pick\":").append(aiIndex).append(",\"options\":[");
                for (int i = 0; i < opts.size(); i++) {
                    SpellAbility sa = opts.get(i);
                    if (i > 0) b.append(',');
                    String cost = sa.getPayCosts() == null ? "" : String.valueOf(sa.getPayCosts());
                    b.append("{\"i\":").append(i).append(",\"card\":").append(q(sa.getHostCard().getName()))
                     .append(",\"kind\":").append(q(sa.isSpell() ? "cast" : "activate"))
                     .append(",\"cost\":").append(q(cost)).append(",\"text\":").append(q(String.valueOf(sa)))
                     .append(",\"ai_would\":").append(aiWould.get(i));
                    try {
                        if (sa.costHasManaX() && sa.getPayCosts() != null && sa.getPayCosts().getCostMana() != null && sa.getPayCosts().getCostMana().getAmountOfX() > 0) {
                            int left = forge.ai.ComputerUtilMana.determineLeftoverMana(sa, me, false);
                            b.append(",\"x\":").append(Math.max(0, left / sa.getPayCosts().getCostMana().getAmountOfX()));
                        }
                    } catch (RuntimeException e) { /* no X shown */ }
                    List<GameObject> tc = targetsOf.get(i);
                    if (tc != null) {
                        b.append(",\"ai_target\":").append(aiTarget.get(i)).append(",\"targets\":[");
                        for (int t = 0; t < tc.size(); t++) { if (t > 0) b.append(','); b.append(q(label(tc.get(t)))); }
                        b.append(']');
                    }
                    List<Card> sc = sacOf.get(i);
                    if (sc != null) {
                        b.append(",\"sacrifice\":[");
                        for (int t = 0; t < sc.size(); t++) { if (t > 0) b.append(','); b.append(q(label(sc.get(t)))); }
                        b.append(']');
                    }
                    b.append('}');
                }
                if (loop != null) {
                    Card h = loop[0].getHostCard();
                    String def = loop[0].hasParam("Defined") ? loop[0].getParam("Defined") : "Self";
                    Card src = "Self".equals(def) ? h : "Enchanted".equals(def) ? h.getEnchantingCard() : h.getEquipping();
                    if (!opts.isEmpty()) b.append(',');
                    b.append("{\"i\":").append(opts.size()).append(",\"card\":").append(q(src.getName())).append(",\"kind\":\"loop\"")
                     .append(",\"cost\":\"\",\"text\":").append(q("Mana loop: tap " + src.getName() + " for mana, untap it with " + h.getName()
                             + " (" + String.valueOf(loop[0].getPayCosts()) + "), repeat"))
                     .append(",\"ai_would\":false}");
                }
                b.append("]}");
                if (offTurn) offAsks++; else asksThisTurn++;
                String r = post(b.toString(), 240);
                if (r == null || r.startsWith("ai")) return aiChoice;
                if (r.startsWith("pass")) {
                    if (aiSa != null && aiSa.getHostCard() != null) vetoed.add(aiSa.getHostCard().getName() + "|" + aiSa);
                    return null;
                }
                if (r.startsWith("loop") && !offTurn) {
                    // "loop 2 5:1 3": repeat these options in this order (i, or i:target) for as long as it keeps working
                    List<String> keys = new ArrayList<>(), tgts = new ArrayList<>(), sacs = new ArrayList<>();
                    for (String tok : r.substring(4).trim().split("\\s+")) {
                        String[] it = tok.split(":");
                        if (!it[0].matches("\\d+")) continue;
                        int i = Integer.parseInt(it[0]);
                        if (i < 0 || i >= opts.size()) continue;
                        SpellAbility sa = opts.get(i);
                        keys.add(sa.getHostCard().getName() + "|" + sa);
                        List<GameObject> tc = targetsOf.get(i);
                        String lab = null, sacName = null;
                        String tTok = null;
                        for (int k = 1; k < it.length; k++) {
                            if (it[k].matches("s\\d+")) {
                                List<Card> sc = sacOf.get(i);
                                int si = Integer.parseInt(it[k].substring(1));
                                if (sc != null && si < sc.size()) sacName = sc.get(si).getName();
                            } else if (it[k].matches("\\d+")) tTok = it[k];
                        }
                        sacs.add(sacName);
                        if (tc != null && tTok != null && Integer.parseInt(tTok) < tc.size()) {
                            lab = label(tc.get(Integer.parseInt(tTok)));
                            int cut = lab.indexOf(" (");                 // keep the name and whose it is loose enough to match next round
                            if (lab.matches("^.* [0-9-]+/[0-9-]+.*$")) lab = lab.replaceFirst(" [0-9-]+/[0-9-]+.*$", "");
                            else if (cut > 0) lab = lab.substring(0, cut);
                        }
                        tgts.add(lab);
                    }
                    if (keys.isEmpty()) return aiChoice;
                    String recast = null;
                    for (String tok : r.substring(4).trim().split("\\s+")) {
                        String[] it = tok.split(":");
                        if (it[0].matches("\\d+") && Integer.parseInt(it[0]) < opts.size() && opts.get(Integer.parseInt(it[0])).isSpell()
                                && opts.get(Integer.parseInt(it[0])).getHostCard().isPermanent()) recast = opts.get(Integer.parseInt(it[0])).getHostCard().getName();
                    }
                    for (int k = 0; k < sacs.size(); k++) { if (sacs.get(k) == null) sacs.set(k, recast); }   // unless told otherwise, sacrifice what the loop brings back
                    seq = keys; seqTargets = tgts; seqSacs = sacs; seqIdx = 0; seqCycles = 0; seqMetric = metric();
                    loopedThisTurn = true;
                    return chooseSpellAbilityToPlay();
                }
                if (loop != null && Integer.parseInt(r.split("\\s+")[0]) == opts.size()) {
                    int life = 0;
                    for (Player o : game.getPlayers()) { if (o != me) life += Math.max(0, o.getLife()); }
                    int got = runLoop(loop[0], Math.min(600, 2 * life + 30));
                    loopedThisTurn = true;
                    loopKey = loop[0].getHostCard().getName() + "|" + loop[0];
                    System.out.println("Pilot loop: " + me.getName() + " made " + got + " mana with " + loop[0].getHostCard().getName());
                    post("{\"type\":\"loop\",\"session\":" + q(session) + ",\"game\":" + gameNo + ",\"mana\":" + got + "}", 20);
                    return chooseSpellAbilityToPlay();        // now spend it
                }
                String[] parts = r.split("\\s+");
                int pick = Integer.parseInt(parts[0]);
                if (pick < 0 || pick >= opts.size()) return aiChoice;
                SpellAbility chosen = opts.get(pick);
                boolean retargeted = false;
                List<GameObject> tc = targetsOf.get(pick);
                for (int k = 1; k < parts.length; k++) {
                    if (parts[k].matches("s\\d+") && sacOf.get(pick) != null && Integer.parseInt(parts[k].substring(1)) < sacOf.get(pick).size())
                        markSac(sacOf.get(pick).get(Integer.parseInt(parts[k].substring(1))));
                }
                if (tc != null) {
                    int t = parts.length > 1 && parts[1].matches("\\d+") ? Integer.parseInt(parts[1]) : -1;
                    if (t >= 0 && t < tc.size() && t != aiTarget.get(pick)) {
                        chosen.resetTargets();
                        chosen.getTargets().add(tc.get(t));
                        retargeted = true;
                    } else if (!aiWould.get(pick) && aiTarget.get(pick) < 0 && !(t >= 0 && t < tc.size())) {
                        return aiChoice;          // no usable target named for a play the engine's AI has no target for
                    }
                }
                triedThisTurn.add(chosen.getHostCard().getName() + "|" + chosen);
                if (loopedThisTurn && chosen.isActivatedAbility()) { repeating = chosen; repeats = 0; }
                if (chosen == aiSa && !retargeted && !chosen.costHasManaX()) return aiChoice;
                return play(chosen);
            } catch (RuntimeException e) {
                if (DEBUG) { System.out.println("DBG choose ex " + e); e.printStackTrace(System.out); }
                return aiChoice;
            }
        }
    }
}
