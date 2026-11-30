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
 * payments, combat, responses) stays with Forge's built-in AI. One exception: when the board holds a mana
 * source and an ability that untaps it (an infinite-mana loop), the pilot may ask for the loop and the engine
 * carries it out activation by activation, stopping if it turns out not to gain mana. If the endpoint fails or is slow,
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
        private List<GameEntity> candidates(SpellAbility sa) {
            try {
                if (!sa.usesTargeting()) return null;
                TargetRestrictions tr = sa.getTargetRestrictions();
                if (tr == null || tr.getMinTargets(sa.getHostCard(), sa) != 1 || tr.getMaxTargets(sa.getHostCard(), sa) != 1) { if (DEBUG) System.out.println("DBG cand minmax " + sa.getHostCard() + " " + (tr == null ? "null" : tr.getMinTargets() + "/" + tr.getMaxTargets())); return null; }
                List<GameEntity> all = new ArrayList<>(tr.getAllCandidates(sa, true));
                if (all.isEmpty()) {            // Auras: Forge lists no candidates this way, so check what can legally be enchanted
                    for (Card c : game.getCardsIn(ZoneType.Battlefield)) { if (sa.canTarget(c)) all.add(c); }
                }
                if (all.isEmpty()) return null;
                List<GameEntity> mine = new ArrayList<>(), rest = new ArrayList<>();
                for (GameEntity e : all) {
                    boolean own = e == me || (e instanceof Card && ((Card) e).getController() == me);
                    (own ? mine : rest).add(e);
                }
                List<GameEntity> out = new ArrayList<>();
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

        private String label(GameEntity e) {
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
                if (now <= last) { if (DEBUG) System.out.println("DBG loop stop nogain i=" + i); break; }            // a round that gains no mana: not a loop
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

        private String state() {
            PhaseHandler ph = game.getPhaseHandler();
            StringBuilder b = new StringBuilder();
            b.append("\"session\":").append(q(session)).append(",\"game\":").append(gameNo)
             .append(",\"turn\":").append(ph.getTurn()).append(",\"round\":").append(Math.max(1, myTurns)).append(",\"phase\":").append(q(String.valueOf(ph.getPhase())))
             .append(",\"me\":{\"life\":").append(me.getLife())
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
                if (!myMain) return aiChoice;
                SpellAbility aiSa = (aiChoice == null || aiChoice.isEmpty()) ? null : aiChoice.get(0);
                if (ph.getTurn() != lastTurn) {
                    lastTurn = ph.getTurn();
                    asksThisTurn = 0;
                    triedThisTurn.clear();
                    heldLands.clear();
                    loopedThisTurn = false;
                    repeating = null;
                    repeats = 0;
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
                if (asksThisTurn >= (loopedThisTurn ? 30 : 16)) return aiChoice;
                SpellAbility[] loop = loopedThisTurn ? null : findLoop();

                CardCollection cards = ComputerUtilAbility.getAvailableCards(game, me);
                List<SpellAbility> all = ComputerUtilAbility.getOriginalAndAltCostAbilities(
                        ComputerUtilAbility.getSpellAbilities(cards, me), me);
                List<SpellAbility> opts = new ArrayList<>();
                List<Boolean> aiWould = new ArrayList<>();
                List<List<GameEntity>> targetsOf = new ArrayList<>();
                List<Integer> aiTarget = new ArrayList<>();
                Set<String> seen = new HashSet<>();
                int aiIndex = -1;
                String aiKey = aiSa == null || aiSa.getHostCard() == null ? null : aiSa.getHostCard().getName() + "|" + aiSa;
                for (SpellAbility sa : all) {
                    if (sa == null || sa.isLandAbility() || sa.isManaAbility() || sa.getHostCard() == null) continue;
                    String key = sa.getHostCard().getName() + "|" + sa;
                    if (key.equals(aiKey)) {            // keep the engine's own prepared choice as the option
                        if (seen.add(key)) {
                            aiIndex = opts.size();
                            opts.add(aiSa);
                            aiWould.add(true);
                            List<GameEntity> tc = candidates(aiSa);
                            targetsOf.add(tc);
                            aiTarget.add(tc == null || aiSa.getTargets() == null ? -1 : Math.max(tc.indexOf(aiSa.getTargets().getFirstTargetedCard()), tc.indexOf(aiSa.getTargets().getFirstTargetedPlayer())));
                        }
                        continue;
                    }
                    if ((triedThisTurn.contains(key) && !(loopedThisTurn && sa.isActivatedAbility())) || !seen.add(key)) continue;
                    sa.setActivatingPlayer(me);
                    boolean would;
                    try {
                        if (!sa.canPlay()) continue;
                        would = getAi().canPlaySa(sa) == AiPlayDecision.WillPlay;   // also sets targets for the AI's line
                        if (!ComputerUtilCost.canPayCost(sa, me, false)) continue;
                    } catch (RuntimeException e) {
                        continue;
                    }
                    // A play that needs exactly one target is offered with its legal targets so the pilot can choose;
                    // other targeted plays are offered only when the built-in AI would make them (with its targets).
                    List<GameEntity> tc = candidates(sa);
                    if (!would && sa.usesTargeting() && tc == null) continue;
                    opts.add(sa);
                    aiWould.add(would);
                    targetsOf.add(tc);
                    aiTarget.add(!would || tc == null || sa.getTargets() == null ? -1 : Math.max(tc.indexOf(sa.getTargets().getFirstTargetedCard()), tc.indexOf(sa.getTargets().getFirstTargetedPlayer())));
                    if (opts.size() >= 16) break;
                }
                if (aiSa != null && aiIndex < 0) {
                    aiIndex = opts.size();
                    opts.add(aiSa);
                    aiWould.add(true);
                    targetsOf.add(null);
                    aiTarget.add(-1);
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
                    List<GameEntity> tc = targetsOf.get(i);
                    if (tc != null) {
                        b.append(",\"ai_target\":").append(aiTarget.get(i)).append(",\"targets\":[");
                        for (int t = 0; t < tc.size(); t++) { if (t > 0) b.append(','); b.append(q(label(tc.get(t)))); }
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
                asksThisTurn++;
                String r = post(b.toString(), 240);
                if (r == null || r.startsWith("ai")) return aiChoice;
                if (r.startsWith("pass")) return null;
                if (loop != null && Integer.parseInt(r.split("\\s+")[0]) == opts.size()) {
                    int life = 0;
                    for (Player o : game.getPlayers()) { if (o != me) life += Math.max(0, o.getLife()); }
                    int got = runLoop(loop[0], Math.min(600, 2 * life + 30));
                    loopedThisTurn = true;
                    System.out.println("Pilot loop: " + me.getName() + " made " + got + " mana with " + loop[0].getHostCard().getName());
                    post("{\"type\":\"loop\",\"session\":" + q(session) + ",\"game\":" + gameNo + ",\"mana\":" + got + "}", 20);
                    return chooseSpellAbilityToPlay();        // now spend it
                }
                String[] parts = r.split("\\s+");
                int pick = Integer.parseInt(parts[0]);
                if (pick < 0 || pick >= opts.size()) return aiChoice;
                SpellAbility chosen = opts.get(pick);
                boolean retargeted = false;
                List<GameEntity> tc = targetsOf.get(pick);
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
                if (chosen == aiSa && !retargeted) return aiChoice;
                List<SpellAbility> out = new ArrayList<>();
                out.add(chosen);
                return out;
            } catch (RuntimeException e) {
                return aiChoice;
            }
        }
    }
}
