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
import forge.ai.ComputerUtilAbility;
import forge.ai.ComputerUtilCost;
import forge.ai.LobbyPlayerAi;
import forge.ai.PlayerControllerAi;
import forge.deck.Deck;
import forge.deck.io.DeckSerializer;
import forge.game.Game;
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
import forge.game.zone.ZoneType;
import forge.model.FModel;
import forge.player.GamePlayerUtil;
import forge.view.SimulateMatch;

/**
 * Runs Forge Commander games in which one seat is piloted by an outside decision-maker (an LLM
 * behind an HTTP endpoint). Forge still enforces every rule. The pilot decides: mulligans, and
 * which spell or ability to play in its own main phases. Everything else (land drops, targets,
 * payments, combat, responses) stays with Forge's built-in AI. If the endpoint fails or is slow,
 * the built-in AI's choice is used.
 *
 * Usage: ForgePilot --dir DIR --decks a.dck b.dck ... --hero SEAT [--pilots 1,3] --games N --clock SECONDS --url URL --session ID
 * Every seat in --pilots is piloted. The hero seat's session id is ID; any other piloted seat uses ID + "/s" + seat.
 */
public class ForgePilot {
    static String url, session;
    static int gameNo = 0;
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
                if (asksThisTurn >= 12) return aiChoice;

                CardCollection cards = ComputerUtilAbility.getAvailableCards(game, me);
                List<SpellAbility> all = ComputerUtilAbility.getOriginalAndAltCostAbilities(
                        ComputerUtilAbility.getSpellAbilities(cards, me), me);
                List<SpellAbility> opts = new ArrayList<>();
                List<Boolean> aiWould = new ArrayList<>();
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
                        }
                        continue;
                    }
                    if (triedThisTurn.contains(key) || !seen.add(key)) continue;
                    sa.setActivatingPlayer(me);
                    boolean would;
                    try {
                        if (!sa.canPlay()) continue;
                        would = getAi().canPlaySa(sa) == AiPlayDecision.WillPlay;   // also sets targets for the AI's line
                        if (!ComputerUtilCost.canPayCost(sa, me, false)) continue;
                    } catch (RuntimeException e) {
                        continue;
                    }
                    // Plays the built-in AI would not make are offered only when they need no targets,
                    // because target selection stays with Forge.
                    if (!would && sa.usesTargeting()) continue;
                    opts.add(sa);
                    aiWould.add(would);
                    if (opts.size() >= 16) break;
                }
                if (aiSa != null && aiIndex < 0) {
                    aiIndex = opts.size();
                    opts.add(aiSa);
                    aiWould.add(true);
                }
                if (opts.isEmpty()) return aiChoice;

                StringBuilder b = new StringBuilder("{\"type\":\"play\",").append(state()).append(",\"ai_pick\":").append(aiIndex).append(",\"options\":[");
                for (int i = 0; i < opts.size(); i++) {
                    SpellAbility sa = opts.get(i);
                    if (i > 0) b.append(',');
                    String cost = sa.getPayCosts() == null ? "" : String.valueOf(sa.getPayCosts());
                    b.append("{\"i\":").append(i).append(",\"card\":").append(q(sa.getHostCard().getName()))
                     .append(",\"kind\":").append(q(sa.isSpell() ? "cast" : "activate"))
                     .append(",\"cost\":").append(q(cost)).append(",\"text\":").append(q(String.valueOf(sa)))
                     .append(",\"ai_would\":").append(aiWould.get(i)).append('}');
                }
                b.append("]}");
                asksThisTurn++;
                String r = post(b.toString(), 240);
                if (r == null || r.startsWith("ai")) return aiChoice;
                if (r.startsWith("pass")) return null;
                int pick = Integer.parseInt(r.split("\\s+")[0]);
                if (pick < 0 || pick >= opts.size()) return aiChoice;
                SpellAbility chosen = opts.get(pick);
                triedThisTurn.add(chosen.getHostCard().getName() + "|" + chosen);
                if (chosen == aiSa) return aiChoice;
                List<SpellAbility> out = new ArrayList<>();
                out.add(chosen);
                return out;
            } catch (RuntimeException e) {
                return aiChoice;
            }
        }
    }
}
