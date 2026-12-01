/* EDH Deck Simulator front end (vanilla JS, no build step). */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (x, d = 0) => x == null ? "–" : (x * 100).toFixed(d) + "%";
const app = $("#app");
const S = { status: null, decks: [], precons: [], primary: localStorage.getItem("primary") || "", opponents: JSON.parse(localStorage.getItem("opps") || "[]"), poll: null, sort: { key: "cast", dir: -1 } };

async function api(path, opts = {}) {
  const o = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(opts.body); }
  const r = await fetch(path, o);
  let data = null;
  try { data = await r.json(); } catch (e) { }
  if (!r.ok) {
    const d = data && data.detail;
    const err = new Error(typeof d === "string" ? d : (d && d.error) || ("Request failed (" + r.status + ")"));
    err.detail = d; throw err;
  }
  return data;
}
function toast(msg, ms = 3500) { const t = $("#toast"); t.textContent = msg; t.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(() => t.hidden = true, ms); }
const MANA = { W: "var(--W)", U: "var(--U)", B: "var(--B)", R: "var(--R)", G: "var(--G)" };
function setIdentity(ids) {
  const cols = (ids || []).map(c => MANA[c]).filter(Boolean);
  const g = cols.length ? (cols.length === 1 ? `linear-gradient(90deg,${cols[0]},${cols[0]})` : `linear-gradient(90deg,${cols.map((c, i) => `${c} ${i / cols.length * 100}% ${(i + 1) / cols.length * 100}%`).join(",")})`) : "";
  if (g) document.documentElement.style.setProperty("--id", g); else document.documentElement.style.removeProperty("--id");
}
const banner = (art, inner, right = "") => `<div class="banner" style="${art ? `--art:url(&quot;/api/art?v=art&amp;name=${encodeURIComponent(art)}&quot;)` : ""}"><div class="grow">${inner}</div>${right}<div class="idbar"></div></div>`;
const pagehead = (title, sub) => `<div class="pagehead"><h1>${title}</h1>${sub ? `<p class="sub">${sub}</p>` : ""}</div>`;
const pips = ids => (ids && ids.length ? ids : ["C"]).map(c => `<span class="pip ${c}">${c}</span>`).join("");
const deckName = id => (S.decks.find(d => d.id === id) || S.precons.find(d => d.id === id) || {}).name || id;

async function loadBase() {
  const [st, dk] = await Promise.all([api("/api/status"), api("/api/decks")]);
  S.status = st; S.decks = dk.decks; S.precons = dk.precons; S.scanning = dk.scanning || [];
  const f = st.forge, a = st.ai;
  $("#engineBadge").innerHTML =
    `<span class="badge ok" title="Fast model ready">Fast model ready</span>` +
    `<span class="badge ${f.available ? "ok" : "off"}" title="Forge rules engine">${f.available ? "Forge " + esc(f.version) : "Forge not found"}</span>` +
    `<span class="badge ${a.configured ? "ok" : "off"}" title="Linked AI model">${a.configured ? esc(a.model) : "No AI linked"}</span>`;
}

/* ------------------------------------------------------------------ router */
const views = {};
async function route() {
  clearInterval(S.poll); clearInterval(S.tick); clearInterval(S.fillT); if (typeof stopReplay === "function") stopReplay();
  setIdentity(null); document.body.classList.remove("paper", "report");
  const [v, arg] = (location.hash.slice(1) || "decks").split("=");
  const navOf = { deck: "decks", run: "results", hdeck: "dresults", all: "dresults", report: "dresults" };
  $$("#nav a").forEach(a => a.classList.toggle("on", a.dataset.v === (navOf[v] || v)));
  try { await (views[v] || views.decks)(arg ? decodeURIComponent(arg) : null); }
  catch (e) { app.innerHTML = `<div class="card"><h2>Something went wrong</h2><p>${esc(e.message)}</p></div>`; }
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", route);

/* ------------------------------------------------------------------ charts */
function curveChart(curve) {
  const max = Math.max(1, ...Object.values(curve).map(v => v.creature + v.other));
  return `<div class="bars">${Object.entries(curve).map(([k, v]) => {
    const t = v.creature + v.other;
    return `<div class="col"><div class="n">${t || ""}</div>
      <div class="seg" style="height:${v.other / max * 100}%;background:var(--info)"></div>
      <div class="seg" style="height:${v.creature / max * 100}%;background:var(--accent)"></div>
      <div class="x">${k === "7" ? "7+" : k}</div></div>`;
  }).join("")}</div><div class="legend"><span><i style="background:var(--accent)"></i>Creatures</span><span><i style="background:var(--info)"></i>Other spells</span></div>`;
}
function histChart(hist, color = "var(--accent)") {
  const ks = Object.keys(hist).map(Number); if (!ks.length) return "";
  const e = []; for (let k = Math.min(...ks); k <= Math.max(...ks); k++) e.push([k, hist[k] || 0]);
  const max = Math.max(...e.map(x => x[1]));
  return `<div class="bars">${e.map(([k, v]) => `<div class="col"><div class="seg" title="${v} games" style="height:${v / max * 100}%;background:${color}"></div><div class="x">${k}</div></div>`).join("")}</div>`;
}
function meter(label, n, lo, hi) {
  const scale = Math.max(hi * 1.5, n * 1.1, 1), cls = n < lo ? "low" : n <= hi + 1 ? "ok" : "";
  return `<div class="meter"><div class="lab"><span>${esc(label)}</span><span><b>${n}</b> <span class="mute small">typical ${lo}–${hi}</span></span></div>
    <div class="track"><div class="range" style="left:${lo / scale * 100}%;width:${(hi - lo) / scale * 100}%"></div><div class="fill ${cls}" style="width:${Math.min(100, n / scale * 100)}%"></div></div></div>`;
}
function hbar(label, value, max, text, color = "var(--accent)") {
  return `<div class="hbar"><span>${label}</span><div class="track"><div class="fill" style="width:${Math.min(100, value / (max || 1) * 100)}%;background:${color}"></div></div><span class="right">${text}</span></div>`;
}
/* Decklist versions: each distinct list is a version with its own results */
function changeNote(c) {
  if (!c) return "";
  return `The list changed, so this is now version ${c.version}. Results from version ${c.previous} are archived, not mixed in.`
    + (c.removed.length ? ` Out: ${c.removed.slice(0, 6).join(", ")}${c.removed.length > 6 ? "…" : ""}.` : "") + (c.added.length ? ` In: ${c.added.slice(0, 6).join(", ")}${c.added.length > 6 ? "…" : ""}.` : "")
    + (c.lessons_dropped ? ` ${c.lessons_dropped} lesson${c.lessons_dropped === 1 ? "" : "s"} about removed cards dropped.` : "") + (c.scan ? " Rescanning." : "") + (c.test_run ? " A quick 3,000-game test is running for hand and mana numbers." : "");
}
function versionsCard(vs, id) {
  const cur = vs[0], prev = vs[1];
  const f = (v, k) => v && v.fast && v.fast[k] != null ? v.fast[k] : null;
  const delta = (a, b, fmt, goodDown) => a == null || b == null ? "" : (() => { const d = a - b; if (Math.abs(d) < 1e-9) return ' <span class="mute small">no change</span>'; const good = goodDown ? d < 0 : d > 0; return ` <span class="small" style="color:${good ? "var(--good)" : "var(--bad)"}">${d > 0 ? "+" : ""}${fmt(d)}</span>`; })();
  const pp = d => (d * 100).toFixed(1) + " pts";
  const cmp = prev ? `<h3>Version ${cur.n} against version ${prev.n}</h3>
    <div class="kpis">
      <div class="kpi"><b>${cur.stats.lands ?? "–"}${delta(cur.stats.lands, prev.stats.lands, d => d, false).replace(/color:[^"]+/, "color:var(--mute)")}</b><span>lands (was ${prev.stats.lands ?? "–"})</span></div>
      <div class="kpi"><b>${cur.stats.avg_cmc ?? "–"}${delta(cur.stats.avg_cmc, prev.stats.avg_cmc, d => d.toFixed(2), true)}</b><span>average mana value (was ${prev.stats.avg_cmc ?? "–"})</span></div>
      <div class="kpi"><b>${f(cur, "screw_rate") != null ? pct(f(cur, "screw_rate")) : "–"}${delta(f(cur, "screw_rate"), f(prev, "screw_rate"), pp, true)}</b><span>under 3 lands on turn 4${f(prev, "screw_rate") != null ? ` (was ${pct(f(prev, "screw_rate"))})` : ""}</span></div>
      <div class="kpi"><b>${f(cur, "color_screw_rate") != null ? pct(f(cur, "color_screw_rate")) : "–"}${delta(f(cur, "color_screw_rate"), f(prev, "color_screw_rate"), pp, true)}</b><span>colour-screwed${f(prev, "color_screw_rate") != null ? ` (was ${pct(f(prev, "color_screw_rate"))})` : ""}</span></div>
      <div class="kpi"><b>${f(cur, "flood_rate") != null ? pct(f(cur, "flood_rate")) : "–"}${delta(f(cur, "flood_rate"), f(prev, "flood_rate"), pp, true)}</b><span>flooded${f(prev, "flood_rate") != null ? ` (was ${pct(f(prev, "flood_rate"))})` : ""}</span></div>
      <div class="kpi"><b>${f(cur, "win_rate") != null ? pct(f(cur, "win_rate")) : "–"}${delta(f(cur, "win_rate"), f(prev, "win_rate"), pp, false)}</b><span>fast-model win rate${f(prev, "win_rate") != null ? ` (was ${pct(f(prev, "win_rate"))})` : ""}</span></div>
    </div>
    <p class="mute small">Hand and mana numbers come from the fast model, which plays a quick test whenever the list changes${cur.fast ? "" : "; the test for this version hasn't finished yet"}. They are comparable between versions only roughly, since the opponents can differ.</p>` : "";
  return `<div class="card" style="margin-top:1rem"><h2>Versions <span class="mute small">results are kept per decklist</span></h2>
    <p class="mute small">Changing the card list starts a new version. Its results, recommendations and card numbers start fresh, so cards that have left the deck don't colour them; earlier versions are archived with their results and can be opened from the deck's results page.</p>
    ${cmp}
    <div class="scroll" style="max-height:300px;margin-top:.6rem"><table><thead><tr><th>Version</th><th>From</th><th>Change</th><th class="num">Cards</th><th class="num">AI piloted</th><th class="num">Forge</th><th></th></tr></thead><tbody>
    ${vs.map(v => `<tr><td>v${v.n}${v.current ? ' <span class="tag theme">current</span>' : ""}</td><td class="small">${new Date(v.created * 1000).toLocaleDateString([], { dateStyle: "medium" })}</td>
      <td class="small">${v.removed.length || v.added.length ? `${v.removed.length ? "out: " + v.removed.slice(0, 5).map(esc).join(", ") + (v.removed.length > 5 ? "…" : "") : ""}${v.removed.length && v.added.length ? " · " : ""}${v.added.length ? "in: " + v.added.slice(0, 5).map(esc).join(", ") + (v.added.length > 5 ? "…" : "") : ""}` : '<span class="mute">first list</span>'}${v.same_as ? ` <span class="mute">(same list as v${v.same_as})</span>` : ""}</td>
      <td class="num">${v.count}</td>${["pilot", "forge"].map(k => `<td class="num">${v[k] && v[k].games ? `${pct(v[k].win_rate, 1)} <span class="mute small">of ${v[k].games.toLocaleString()}</span>` : "–"}</td>`).join("")}
      <td class="right"><a href="#all=${encodeURIComponent(id)}" data-ver="${v.current ? "current" : v.n}">Results</a></td></tr>`).join("")}</tbody></table></div></div>`;
}

/* Deck scan: our own written read of a deck (archetype, primer, weaknesses, key cards) */
function scanBlock(sc, opts = {}) {
  const head = `<div class="row"><h2 class="grow" style="margin:0">Deck scan${sc && sc.archetype ? ` <span class="mute small">${esc(sc.archetype)}</span>` : ""}</h2>${opts.button || ""}</div>`;
  if (!sc) return `<div class="card">${head}<p class="mute small">A scan has the linked AI read the whole list, card text included, together with the deck's record, and write up how it plays: game plan, mulligans, tips, weaknesses and key cards. The AI pilot reads the game plan before every game.</p><div id="scanMsg" class="mute small"></div></div>`;
  const sp = sc.speed || {}, w = sc.weaknesses || {}, li = xs => (xs || []).map(x => `<li>${esc(x)}</li>`).join("");
  const sev = (label, xs, cls) => (xs || []).length ? `<h4>${label}</h4>` + xs.map(x => `<div class="sw ${cls}"><span class="dot"></span><div><span class="small">${esc(x)}</span></div></div>`).join("") : "";
  return `<div class="card">${head}
    <p class="mute small">Written by ${esc(sc.model || "the linked AI")} on ${new Date(sc.t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })} from the list${sc.record ? ` and ${sc.record.games.toLocaleString()} recorded games` : ""}. Card names are checked against the list${sc.checked ? `, and a second pass checked ${sc.checked.statements || 0} statements against the cards' rules text${(sc.checked.removed || []).length ? ` and removed ${sc.checked.removed.length} that misdescribed a card` : ""}` : ""}. A scan can still state details wrongly.${sc.stale ? ' <b style="color:var(--bad)">The list has changed since this scan: rescan.</b>' : ""}</p>
    <p>${esc(sc.overview)}</p>
    ${sp.engine_turn || sp.threat_turn || sp.win_turn ? `<div class="kpis">${sp.engine_turn ? `<div class="kpi"><b>${sp.engine_turn}</b><span>turn the engine is online</span></div>` : ""}${sp.threat_turn ? `<div class="kpi"><b>${sp.threat_turn}</b><span>turn of the first must-answer threat</span></div>` : ""}${sp.win_turn ? `<div class="kpi"><b>${sp.win_turn}</b><span>typical winning turn</span></div>` : ""}${sc.bracket ? bracketChip(sc.bracket) : ""}</div>` : ""}
    <div class="grid g2" style="margin-top:.8rem"><div><h3>Game plan</h3><ol class="small">${li(sc.core_strategy)}</ol>
        <h3>Mulligans</h3><p class="small"><b>Keep:</b> ${esc((sc.mulligan || {}).keep || "")}</p><p class="small"><b>Send back:</b> ${esc((sc.mulligan || {}).avoid || "")}</p>
        <h3>Tips</h3><ul class="small">${li(sc.key_tips)}</ul></div>
      <div><h3>Weaknesses</h3>${sev("Critical", w.critical, "w")}${sev("Moderate", w.moderate, "w")}${sev("Minor", w.minor, "")}
        <h3>Key cards</h3>${(sc.key_cards || []).map(k => `<div class="sw s">${thumb(k.card)}<div><b>${cardLink(k.card)}</b><span class="mute small">${esc(k.why)}</span></div></div>`).join("")}
        ${(() => { const P = sc.packages || {}, G = Object.values(P.groups || {}).filter(g => g.defining), W = (sc.win_lines && sc.win_lines.length ? sc.win_lines : (sc.confirmed_win_lines || []).map(l => ({ cards: l.cards, how: l.does })));
          return (G.length ? `<h3>What the list is built on</h3>${G.map(g => `<p class="small" style="margin:.2rem 0"><b>${esc(g.label)}</b> <span class="mute">(${g.cards.length})</span>: ${g.cards.slice(0, 12).map(cardLink).join(", ")}${g.cards.length > 12 ? "…" : ""}</p>`).join("")}` : "")
            + (P.parity_breakers && P.parity_breakers.length && P.is_stax ? `<p class="small mute">Ways to stay ahead under its own locks: ${P.parity_breakers.map(cardLink).join(", ")}</p>` : "")
            + (W.length ? `<h3>Ways to win outright</h3>${W.slice(0, 6).map(l => `<p class="small" style="margin:.2rem 0"><b>${l.cards.map(cardLink).join(" + ")}</b>${l.how ? `: <span class="mute">${esc(l.how)}</span>` : ""}</p>`).join("")}<p class="small mute">Combos are confirmed against Commander Spellbook; the pilot is told to assemble them.</p>` : ""); })()}</div></div>
    <div id="scanMsg" class="mute small"></div></div>`;
}
async function runScan(id, after) {
  const msg = () => $("#scanMsg");
  try { await api("/api/scan?id=" + encodeURIComponent(id), { method: "POST" }); } catch (e) { return toast(e.message, 7000); }
  if (msg()) msg().textContent = "Scanning: the model is reading the whole list. This takes a few minutes; you can leave the page.";
  const t = setInterval(async () => {
    const st = await api("/api/scan"); if (!msg()) return clearInterval(t);
    if (!st.running) { clearInterval(t); const last = st.done.filter(x => x.deck === id).pop(); if (last && !last.ok) { msg().textContent = ""; toast("Scan failed: " + last.error, 8000); } else after(); }
  }, 5000);
}
/* Ignore a recommendation with a reason; show what has been ignored */
function decorateRecs(root, deckId, ign, refresh) {
  if (!root || !deckId) return;
  const gone = k => new Set((ign || []).filter(x => x.kind === k).map(x => x.card));
  root.querySelectorAll(".card").forEach(card => {
    const h = card.querySelector("h2"); if (!h) return;
    const kind = h.textContent.startsWith("Suggested cuts") ? "cut" : h.textContent.startsWith("Suggested additions") ? "add" : null; if (!kind) return;
    const skip = gone(kind);
    card.querySelectorAll(".sw").forEach(row => {
      const el = row.querySelector(".cardname"); if (!el) return; const name = el.dataset.card;
      if (skip.has(name)) return row.remove();
      const b = document.createElement("button"); b.className = "sm"; b.textContent = "Ignore"; b.style.marginLeft = "auto"; b.title = "Stop suggesting this, and say why";
      b.onclick = async () => { const reason = prompt(`Why ignore "${kind === "cut" ? "cut" : "add"} ${name}"? (the AI analysis is told your reason)`, ""); if (reason === null) return;
        await api("/api/ignored", { method: "POST", body: { deck: deckId, kind, card: name, reason } }); toast("Ignored. New suggestions take its place after the next run."); refresh(); };
      row.appendChild(b);
    });
  });
}
function ignoredBlock(ign) {
  if (!(ign || []).length) return "";
  return `<div class="card" style="margin-top:1rem"><details><summary><b>Ignored recommendations (${ign.length})</b></summary>
    <table style="margin-top:.5rem"><thead><tr><th>Suggestion</th><th>Your reason</th><th>When</th><th></th></tr></thead><tbody>
    ${ign.slice().sort((a, b) => b.t - a.t).map(x => `<tr><td>${x.kind === "cut" ? "Cut" : "Add"} ${cardLink(x.card)}</td><td class="small">${esc(x.reason || "no reason given")}</td><td class="small mute">${new Date(x.t * 1000).toLocaleDateString([], { dateStyle: "medium" })}</td><td class="right"><button class="sm" data-unignore="${esc(x.kind)}|${esc(x.card)}">Restore</button></td></tr>`).join("")}
    </tbody></table></details></div>`;
}
function bindIgnored(root, deckId, refresh) {
  if (!root) return;
  root.querySelectorAll("[data-unignore]").forEach(b => b.onclick = async () => { const [kind, ...rest] = b.dataset.unignore.split("|");
    await api(`/api/ignored?deck=${encodeURIComponent(deckId)}&kind=${kind}&card=${encodeURIComponent(rest.join("|"))}`, { method: "DELETE" }); toast("Restored."); refresh(); });
}

/* DeckCheck (deckcheck.co): an outside analyser used as a second opinion */
function deckcheckBlock(dc, opts = {}) {
  if (!dc) return "";
  const when = dc.fetched ? new Date(dc.fetched * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";
  const groups = {}; (dc.tiers || []).forEach(t => (groups[t.group] = groups[t.group] || []).push(t));
  const tierColor = t => ({ S: "var(--good)", A: "var(--good)", B: "var(--info)", C: "var(--warn, #c9a227)", D: "var(--bad)", F: "var(--bad)" }[t] || "var(--mute)");
  return `<div class="card"><div class="row"><h2 class="grow" style="margin:0">DeckCheck's read</h2><a class="small" href="${esc(dc.url)}" target="_blank" rel="noopener">Open on DeckCheck</a></div>
    <p class="mute small">A second opinion from deckcheck.co, fetched ${when}. The AI analysis is given this too.</p>
    ${dc.scanned ? `<div class="kpis"><div class="kpi"><b>${dc.score ?? "–"}<span class="mute" style="font-size:.8rem"> / ${dc.max_score}</span></b><span>Threat Index</span></div><div class="kpi"><b>${dc.bracket ?? "–"}</b><span>bracket</span></div>
      ${Object.entries(groups).map(([g, ts]) => `<div class="kpi"><b>${ts.map(t => `<span style="color:${tierColor(t.tier)}" title="${t.code}">${t.tier}</span>`).join(" ")}</b><span>${g} (${ts.map(t => t.code).join(", ")})</span></div>`).join("")}</div>
      ${opts.analysis && dc.analysis ? `<details style="margin-top:.7rem" ${opts.open ? "open" : ""}><summary>DeckCheck's written analysis</summary><div class="md small">${md(dc.analysis)}</div></details>` : ""}`
      : `<div class="note">This deck hasn't had a Threat Index scan on DeckCheck yet, so there is no score or written analysis to bring in. Run "Get your deck's power level" there, then refresh here.</div>`}
    ${(dc.only_there || []).length || (dc.only_here || []).length ? `<div class="note warn" style="margin-top:.7rem">The list on DeckCheck (${dc.count} cards) differs from this one.${dc.only_there.length ? ` Only on DeckCheck: ${dc.only_there.slice(0, 12).map(cardLink).join(", ")}${dc.only_there.length > 12 ? "…" : ""}.` : ""}${dc.only_here.length ? ` Only here: ${dc.only_here.slice(0, 12).map(cardLink).join(", ")}${dc.only_here.length > 12 ? "…" : ""}.` : ""}</div>` : ""}
    ${(dc.considering || []).length ? `<p class="small" style="margin-top:.6rem"><b>On your DeckCheck "Considering" list:</b> ${dc.considering.slice(0, 30).map(cardLink).join(", ")}</p>` : ""}
    ${opts.controls || ""}</div>`;
}
function bracketChip(b) {
  return b ? `<div class="kpi" title="${esc(b.reasons.join(". ") + ". " + b.note)}"><b>${b.bracket} <span class="mute" style="font-size:.8rem">${b.label}</span></b><span>bracket estimate: ${esc(b.reasons[0])}</span></div>` : "";
}
/* chance of at least one of `hits` cards among the first 7 + turn - 1 cards of a 99-card library */
function drawOdds(hits, turn, deck = 99) {
  const seen = Math.min(deck, 7 + Math.max(0, turn - 1)); let miss = 1;
  for (let i = 0; i < seen; i++) miss *= Math.max(0, deck - hits - i) / (deck - i);
  return 1 - miss;
}
function oddsCalc(st) {
  const rc = st.role_counts, groups = [["Lands", st.lands + (st.flex_lands || 0)], ["Ramp", rc.ramp], ["Card draw", rc.draw], ["Targeted removal", rc.removal], ["Board wipes", rc.wipe], ["Tutors", rc.tutor], ["Theme cards", (st.theme_cards || []).length]].filter(g => g[1] > 0);
  return `<div class="card" style="margin-top:1rem"><h2>Draw odds</h2><p class="mute small">Chance of having drawn at least one of a group of cards by a given turn, from a 7-card hand and one draw a turn.</p>
    <div class="row"><select id="oddsGroup" style="width:auto">${groups.map(g => `<option value="${g[1]}">${g[0]} (${g[1]})</option>`).join("")}<option value="1">One specific card (1)</option></select>
      <label class="small" style="margin:0">or a number of cards</label><input id="oddsN" type="number" min="1" max="99" style="width:5rem" placeholder="n"></div>
    <div id="oddsOut" style="margin-top:.6rem"></div></div>`;
}
function bindOdds() {
  if (!$("#oddsGroup")) return;
  const paint = () => { const n = +$("#oddsN").value || +$("#oddsGroup").value;
    $("#oddsOut").innerHTML = [1, 2, 3, 4, 5, 6, 8, 10].map(t => hbar(`by turn ${t}`, drawOdds(n, t), 1, pct(drawOdds(n, t)), "var(--info)")).join(""); };
  $("#oddsGroup").onchange = () => { $("#oddsN").value = ""; paint(); }; $("#oddsN").oninput = paint; paint();
}

function statsBlock(st) {
  const rc = st.role_counts, b = st.bench, o = st.odds;
  const colors = Object.entries(st.color_balance).map(([c, v]) =>
    `<div class="hbar"><span>${pips([c])} costs ${pct(v.pip_share)}</span><div class="track"><div class="fill" style="width:${v.pip_share * 100}%;background:var(--${c})"></div></div><span class="right small">${v.pips} pips</span></div>
     <div class="hbar"><span class="mute">&nbsp;&nbsp;&nbsp;&nbsp; lands ${pct(v.source_share)}</span><div class="track"><div class="fill" style="width:${v.source_share * 100}%;background:var(--${c});opacity:.55"></div></div><span class="right small">${v.sources} src</span></div>`).join("");
  const hand = Object.entries(st.opening_hand_lands || {});
  const hmax = Math.max(0.01, ...hand.map(x => x[1]));
  const other = ["counter", "tutor", "protection", "recursion", "tokens", "wincon", "threat"].map(k => `<span class="chip">${esc(st.role_labels[k])} <b>${rc[k]}</b></span>`).join("");
  return `
  <div class="grid g2">
    <div class="card"><h2>Mana curve</h2>${curveChart(st.curve)}
      <div class="kpis" style="margin-top:.8rem">
        <div class="kpi"><b>${st.avg_cmc}</b><span>avg mana value (nonland)</span></div>
        <div class="kpi"><b>${st.lands}${st.flex_lands ? " + " + st.flex_lands : ""}</b><span>lands (${st.basics} basic, ${st.tapped_lands} always tapped)${st.flex_lands ? `, plus ${st.flex_lands} spell/land card${st.flex_lands > 1 ? "s" : ""} counted as lands: ${esc(st.flex_land_names.join(", "))}` : ""}</span></div>
        <div class="kpi"><b>${st.total}</b><span>cards</span></div>
      </div></div>
    <div class="card"><h2>Deck composition</h2>
      ${meter("Lands", rc.lands, ...b.lands)}${meter("Ramp", rc.ramp, ...b.ramp)}${meter("Card draw", rc.draw, ...b.draw)}${meter("Targeted removal", rc.removal, ...b.removal)}${meter("Board wipes", rc.wipe, ...b.wipe)}
      <div style="margin-top:.6rem">${other}</div>
      <h3>Card types</h3>${Object.entries(st.types).map(([k, v]) => `<span class="chip">${k} <b>${v}</b></span>`).join("")}</div>
    <div class="card"><h2>Colour balance</h2><p class="mute small">Share of coloured mana symbols in costs against the share of lands that make each colour.</p>${colors || '<p class="mute">Colourless deck.</p>'}
      ${st.colorless_sources ? `<p class="mute small">${st.colorless_sources} lands make only colourless mana.</p>` : ""}</div>
    <div class="card"><h2>Opening hand and land drops</h2>
      <p class="mute small">Exact odds from the 99 (hypergeometric), before mulligans.</p>
      <div class="bars" style="height:100px">${hand.map(([k, v]) => `<div class="col"><div class="n">${(v * 100).toFixed(0)}%</div><div class="seg" style="height:${v / hmax * 100}%;background:${k >= 2 && k <= 4 ? "var(--good)" : "var(--bad)"}"></div><div class="x">${k}</div></div>`).join("")}</div>
      <div class="legend"><span>Lands in the opening seven</span></div>
      <div class="kpis" style="margin-top:.7rem">
        <div class="kpi"><b>${pct(o.keepable_7)}</b><span>hands with 2–4 lands</span></div>
        <div class="kpi"><b>${pct(o.land_drop_t4)}</b><span>hit 4 lands by turn 4</span></div>
        <div class="kpi"><b>${pct(o.early_ramp_t2)}</b><span>ramp (≤2 mana) by turn 2</span></div>
        <div class="kpi"><b>${o.expected_lands_t5}</b><span>lands expected by turn 5</span></div>
      </div></div>
  </div>`;
}
function swList(ins) {
  const f = (arr, cls) => arr.map(x => `<div class="sw ${cls}"><span class="dot"></span><div><b>${esc(x.title)}</b><span class="mute small">${esc(x.detail)}</span></div></div>`).join("") || '<p class="mute">Nothing stood out.</p>';
  return `<div class="grid g2"><div class="card"><h2>Strengths</h2>${f(ins.strengths, "s")}</div><div class="card"><h2>Weaknesses</h2>${f(ins.weaknesses, "w")}</div></div>`;
}
function md(text) {
  const out = []; let list = false, table = null;
  const inline = t => esc(t).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/(^|\s)\*(.+?)\*/g, "$1<i>$2</i>").replace(/`([^`]+)`/g, "<code>$1</code>");
  const cells = l => l.trim().replace(/^\||\|$/g, "").split("|").map(c => c.trim());
  const flushTable = () => {
    if (!table) return;
    const [head, ...rows] = table;
    out.push('<div class="scroll"><table><thead><tr>' + head.map(c => "<th>" + inline(c) + "</th>").join("") + "</tr></thead><tbody>"
      + rows.map(r => "<tr>" + head.map((_, i) => "<td>" + inline(r[i] || "") + "</td>").join("") + "</tr>").join("") + "</tbody></table></div>");
    table = null;
  };
  for (const raw of String(text).split("\n")) {
    if (/^\s*\|.*\|\s*$/.test(raw)) {                       // a Markdown table row
      if (list) { out.push("</ul>"); list = false; }
      if (/^\s*\|[\s:|-]+\|\s*$/.test(raw)) continue;      // the |---|---| divider
      (table = table || []).push(cells(raw)); continue;
    }
    flushTable();
    const l = inline(raw);
    const h = l.match(/^#{1,4}\s+(.*)/), li = l.match(/^\s*(?:[-*•]|\d+\.)\s+(.*)/);
    if (li) { if (!list) { out.push("<ul>"); list = true; } out.push("<li>" + li[1] + "</li>"); continue; }
    if (list) { out.push("</ul>"); list = false; }
    if (h) out.push("<h4>" + h[1] + "</h4>"); else if (/^\s*-{3,}\s*$/.test(raw)) out.push("<hr>"); else if (l.trim()) out.push("<p>" + l + "</p>");
  }
  flushTable();
  if (list) out.push("</ul>");
  return out.join("");
}

/* ------------------------------------------------------------------ decks view */
views.decks = async () => {
  await loadBase();
  const scanning = S.scanning;
  const scanClick = async e => {          // "Scan" next to Open: start it and refresh the labels when it finishes
    const id = e.target.dataset.scan; if (!id) return false;
    e.target.disabled = true; e.target.textContent = "Scanning…";
    try { await api("/api/scan?id=" + encodeURIComponent(id), { method: "POST" }); } catch (err) { toast(err.message, 7000); return true; }
    toast("Scanning. It takes a few minutes; the label appears when it's done.");
    clearInterval(S.tick); S.tick = setInterval(async () => { const st = await api("/api/scan"); if (!st.running) { clearInterval(S.tick); const bad = st.done.filter(x => !x.ok).pop(); if (bad) toast("Scan failed: " + bad.error, 8000); if (location.hash.slice(1).split("=")[0] === "decks" || location.hash === "") route(); } }, 6000);
    return true;
  };
  app.innerHTML = pagehead("Decks", "Your lists and every Commander precon, ready to shuffle up.") + `
  <div class="grid g2">
    <div class="card"><h2>Add a deck</h2>
      <div class="tabs" id="addTabs"><button class="on" data-t="paste">Paste list</button><button data-t="file">Upload file</button><button data-t="link">From a link</button></div>
      <div id="addBody"></div>
      <label>Commander <span class="mute">(optional: paste the name; for two partners put one per line or join with " + ")</span></label><input id="dCmd" placeholder="Read from the list if a card is marked (Commander), *CMDR* or sits under a Commander heading">
      <div class="cols2"><div><label>Deck name (optional)</label><input id="dName" placeholder="Taken from the commander if blank"></div>
      <div><label>Theme (optional)</label><input id="dTheme" placeholder="e.g. dragons, +1/+1 counters, artifacts"></div></div>
      <label>Strategy (optional)</label><textarea id="dStrat" class="prose" placeholder="How the deck wants to play, in your own words. e.g. Make eggs and changelings, get them sacrificed or killed so Atla Palani flips them into big creatures. If it finds Primal Surge, cast it and win that way."></textarea>
      <div class="row" style="margin-top:.8rem"><button class="primary" id="addBtn">Add deck</button><span class="mute small" id="addMsg"></span></div>
    </div>
    <div class="card"><h2>My decks</h2>
      <div class="list" id="myDecks">${S.decks.length ? S.decks.map(d => `
        <div class="item"><div class="grow"><div class="t">${esc(d.name)} ${scanning.includes(d.id) ? '<span class="tag">scanning…</span>' : d.scan === "ok" ? '<span class="tag theme">scanned</span>' : d.scan === "stale" ? '<span class="tag bad" title="The list changed since the scan">scan out of date</span>' : ""}</div><div class="mute small">${esc((d.commanders || []).join(" + ") || "no commander set")} · ${d.count} cards${d.theme ? " · " + esc(d.theme) : ""}</div></div>
        <button class="sm" data-view="${esc(d.id)}">Open</button><button class="sm" data-scan="${esc(d.id)}" ${S.status.ai.configured && !scanning.includes(d.id) ? "" : "disabled"} title="Have the linked AI read the list and write up how it plays">${d.scan ? "Rescan" : "Scan"}</button><button class="sm" data-test="${esc(d.id)}">Test</button><button class="sm danger ghost" data-del="${esc(d.id)}">✕</button></div>`).join("")
      : '<div class="item mute">No decks yet. Add one on the left, or open a precon below.</div>'}</div>
    </div>
  </div>
  <div class="card" style="margin-top:1rem"><div class="row"><h2 class="grow" style="margin:0">Preconstructed Commander decks <span class="mute small">(${S.precons.length} preloaded)</span></h2>
    <input id="pSearch" placeholder="Search by name, set code or year" style="max-width:300px"></div>
    <div class="list" id="pList" style="margin-top:.7rem"></div></div>`;
  let tab = "paste";
  const body = () => {
    $("#addBody").innerHTML = tab === "paste" ? `<label>Decklist</label><textarea id="dText" placeholder="1 Atraxa, Praetors' Voice&#10;1 Sol Ring&#10;1 Command Tower&#10;...&#10;&#10;Works with Moxfield, Archidekt, MTGO, Arena and Forge .dck exports."></textarea>`
      : tab === "file" ? `<label>Decklist file (.txt, .dck, .dec)</label><input type="file" id="dFile" accept=".txt,.dck,.dec,.csv,text/plain">`
      : `<label>Deck link</label><input id="dUrl" placeholder="https://archidekt.com/decks/123456/..."><p class="mute small">Archidekt, Moxfield, MTGGoldfish, TappedOut and Deckstats links. Moxfield often blocks automated requests; if it does, paste the exported list instead.</p>`;
  };
  body();
  $("#addTabs").onclick = e => { if (e.target.dataset.t) { tab = e.target.dataset.t; $$("#addTabs button").forEach(b => b.classList.toggle("on", b === e.target)); body(); } };
  $("#addBtn").onclick = async () => {
    const payload = { name: $("#dName").value.trim(), commander: $("#dCmd").value.trim(), theme: $("#dTheme").value.trim(), strategy: $("#dStrat").value.trim() };
    if (tab === "paste") payload.text = $("#dText").value;
    else if (tab === "link") payload.url = $("#dUrl").value.trim();
    else { const f = $("#dFile").files[0]; if (!f) return toast("Choose a file first."); payload.text = await f.text(); if (!payload.name) payload.name = f.name.replace(/\.\w+$/, ""); }
    $("#addBtn").disabled = true; $("#addMsg").textContent = "Reading cards…";
    try { const d = await api("/api/decks", { method: "POST", body: payload }); location.hash = "deck=" + encodeURIComponent(d.deck.id); }
    catch (e) { $("#addMsg").textContent = ""; toast(e.message, 7000); }
    $("#addBtn").disabled = false;
  };
  $("#myDecks").onclick = async e => {
    if (await scanClick(e)) return;
    const b = e.target.dataset;
    if (b.view) location.hash = "deck=" + encodeURIComponent(b.view);
    if (b.test) { setPrimary(b.test); location.hash = "simulate"; }
    if (b.del) { await api("/api/deck?id=" + encodeURIComponent(b.del), { method: "DELETE" }); route(); }
  };
  const renderP = () => {
    const q = $("#pSearch").value.toLowerCase();
    $("#pList").innerHTML = S.precons.filter(p => !q || (p.name + " " + p.set + " " + p.year).toLowerCase().includes(q)).map(p => `
      <div class="item"><div class="grow"><div class="t">${esc(p.name)} ${scanning.includes(p.id) ? '<span class="tag">scanning…</span>' : p.scan ? '<span class="tag theme">scanned</span>' : ""}</div><div class="mute small">${esc(p.set)} · ${p.year}</div></div>
      <button class="sm" data-view="${esc(p.id)}">Open</button><button class="sm" data-scan="${esc(p.id)}" ${S.status.ai.configured && !scanning.includes(p.id) ? "" : "disabled"}>${p.scan ? "Rescan" : "Scan"}</button><button class="sm" data-test="${esc(p.id)}">Test</button><button class="sm" data-opp="${esc(p.id)}">+ Opponent</button></div>`).join("");
  };
  renderP(); $("#pSearch").oninput = renderP;
  $("#pList").onclick = async e => {
    if (await scanClick(e)) return;
    const b = e.target.dataset;
    if (b.view) location.hash = "deck=" + encodeURIComponent(b.view);
    if (b.test) { setPrimary(b.test); location.hash = "simulate"; }
    if (b.opp) { addOpp(b.opp); toast("Added to opponents: " + deckName(b.opp)); }
  };
};
function setPrimary(id) { S.primary = id; localStorage.setItem("primary", id); }
function addOpp(id) { if (!S.opponents.includes(id)) S.opponents.push(id); localStorage.setItem("opps", JSON.stringify(S.opponents)); }

views.deck = async id => {
  await loadBase();
  const d = await api("/api/deck?id=" + encodeURIComponent(id));
  const st = d.stats, own = !d.deck.precon;
  setIdentity(st.identity);
  app.innerHTML = banner(st.commanders[0], `<div class="crumbs"><a href="#decks">Decks</a></div><h1>${esc(d.deck.name)}</h1>
      <div class="sub">${pips(st.identity)} ${esc(st.commanders.join(" and ") || "No commander set")}</div>`,
    `<div class="row"><button class="primary" id="testBtn">Test this deck</button><button id="oppBtn">Use as opponent</button><a href="#all=${encodeURIComponent(id)}"><button type="button">All results</button></a>${own ? "" : '<button id="copyBtn">Save an editable copy</button>'}</div>`) + `
  <div class="card">
    ${st.issues.map(i => `<div class="note warn">${esc(i)}</div>`).join("")}
    ${st.not_in_forge.length && S.status.forge.available ? `<div class="note">Not implemented in Forge (${st.not_in_forge.length}): ${esc(st.not_in_forge.slice(0, 15).join(", "))}. Engine games swap these for basic lands.</div>` : ""}
    ${own ? `<div class="cols2"><div><label>Commander</label><select id="cmdSel"><option value="">— choose —</option>${d.legends.map(n => `<option ${st.commanders.includes(n) ? "selected" : ""}>${esc(n)}</option>`).join("")}</select></div>
      <div><label>Partner / second commander</label><select id="cmdSel2"><option value="">— none —</option>${d.legends.map(n => `<option ${st.commanders[1] === n ? "selected" : ""}>${esc(n)}</option>`).join("")}</select></div>
      <div><label>Name</label><input id="eName" value="${esc(d.deck.name)}"></div>
      ${d.two_sided && d.two_sided.length ? `<div><label>Two-sided commander: which side to cast</label><select id="cmdFace"><option value="">Either side (the pilot decides)</option><option value="front" ${d.deck.commander_face === "front" ? "selected" : ""}>Front side only: ${esc(d.two_sided[0])}</option><option value="back" ${d.deck.commander_face === "back" ? "selected" : ""}>Back side only</option></select></div>` : ""}
      </div>
      <details style="margin-top:.7rem"><summary class="mute">Edit decklist</summary><textarea id="eText">${esc(d.text)}</textarea></details>
      <div class="row" style="margin-top:.7rem"><button id="saveBtn">Save changes</button></div>` : ""}
  </div>
  <div style="margin-top:1rem">${agentCard(d.agent, id)}</div>
  <div style="margin-top:1rem">${scanBlock(d.scan, { button: S.status.ai && S.status.ai.configured ? `<button id="scanBtn" class="${d.scan && !d.scan.stale ? "" : "primary"}">${d.scan ? "Rescan" : "Scan this deck"}</button>` : "" })}</div>
  ${own ? `<div style="margin-top:1rem">${deckcheckBlock(d.deckcheck, { analysis: true, controls: "" }) || ""}<div class="card" ${d.deckcheck ? 'style="margin-top:.6rem"' : ""}>
    ${d.deckcheck ? "" : `<h2>DeckCheck</h2><p class="mute small">Link this deck's page on deckcheck.co to bring in its Threat Index, bracket and written analysis as a second opinion, and to keep the two lists in step.</p>`}
    <div class="row"><input id="dcUrl" class="grow" placeholder="https://deckcheck.co/app/builder/…" value="${esc(d.deck.deckcheck_url || "")}"><button id="dcSave">${d.deck.deckcheck_url ? "Refresh from DeckCheck" : "Link"}</button>
      ${d.deckcheck && (d.deckcheck.only_there.length || d.deckcheck.only_here.length) ? `<button id="dcSync">Replace this list with DeckCheck's</button>` : ""}</div></div></div>` : ""}
  ${(d.versions || []).length ? versionsCard(d.versions, id) : ""}
  ${d.bracket ? `<div class="card" style="margin-top:1rem"><h2>Bracket estimate</h2><div class="kpis">${bracketChip(d.bracket)}${d.deckcheck && d.deckcheck.bracket ? `<div class="kpi"><b>${d.deckcheck.bracket}</b><span>DeckCheck's bracket</span></div>` : ""}</div>
    <ul class="small" style="margin:.6rem 0 0">${d.bracket.reasons.map(r => `<li>${esc(r)}</li>`).join("")}</ul><p class="mute small">${esc(d.bracket.note)}</p></div>` : ""}
  <div style="margin-top:1rem">${statsBlock(st)}</div>${oddsCalc(st)}
  <div style="margin-top:1rem">${swList(d.insights)}</div>
  <div class="card" style="margin-top:1rem"><h2>Cards</h2>${st.theme ? `<p class="mute small">${st.theme_cards.length} nonland cards match the theme "${esc(st.theme)}" (${pct(st.theme_share)}).</p>` : ""}
    <div class="scroll"><table><thead><tr><th>Card</th><th>Type</th><th class="num">MV</th><th>Roles</th></tr></thead><tbody>
    ${st.cards.map(c => `<tr><td>${c.qty > 1 ? c.qty + "× " : ""}${cardLink(c.name)} ${c.commander ? '<span class="tag theme">commander</span>' : ""}</td><td>${c.type}</td><td class="num">${c.type === "Land" ? "" : c.cmc}</td>
      <td>${c.roles.map(r => `<span class="tag">${r}</span>`).join("")}${c.theme ? '<span class="tag theme">theme</span>' : ""}${c.ai_weak ? '<span class="tag bad" title="Forge AI plays this card poorly">AI-weak</span>' : ""}</td></tr>`).join("")}
    </tbody></table></div></div>`;
  bindAgent(id); bindOdds();
  $$("a[data-ver]").forEach(a => a.onclick = () => { S.cVer = a.dataset.ver; S.cVerDeck = id; });
  if ($("#scanBtn")) $("#scanBtn").onclick = () => { $("#scanBtn").disabled = true; runScan(id, route); };
  if ($("#dcSave")) $("#dcSave").onclick = async () => {
    const url = $("#dcUrl").value.trim(), enc = encodeURIComponent(id);
    try { await api("/api/deck?id=" + enc, { method: "PUT", body: { deckcheck_url: url } });
      if (url) await api("/api/deckcheck/refresh?id=" + enc, { method: "POST" });
      toast(url ? "Fetched from DeckCheck." : "DeckCheck link removed."); route(); } catch (e) { toast(e.message, 7000); }
  };
  if ($("#dcSync")) $("#dcSync").onclick = async () => {
    if (!confirm("Replace this deck's card list with the one on DeckCheck? Strategy, lessons and results are kept.")) return;
    try { const r = await api("/api/deckcheck/sync?id=" + encodeURIComponent(id), { method: "POST" }); toast(changeNote(r.list_change) || "List updated from DeckCheck.", 12000); route(); } catch (e) { toast(e.message, 7000); }
  };
  $("#testBtn").onclick = () => { setPrimary(id); location.hash = "simulate"; };
  $("#oppBtn").onclick = () => { addOpp(id); toast("Added to opponents."); };
  if (!own) $("#copyBtn").onclick = async () => { const c = await api("/api/deck/copy?id=" + encodeURIComponent(id), { method: "POST" }); location.hash = "deck=" + encodeURIComponent(c.deck.id); };
  if (own) $("#saveBtn").onclick = async () => {
    const body = { name: $("#eName").value.trim(), commanders: [$("#cmdSel").value, $("#cmdSel2").value].filter(Boolean) };
    if ($("#cmdFace")) body.commander_face = $("#cmdFace").value;
    if ($("#eText").value.trim() !== d.text.trim()) body.text = $("#eText").value;
    try { const r = await api("/api/deck?id=" + encodeURIComponent(id), { method: "PUT", body }); toast(changeNote(r.list_change) || "Saved.", r.list_change ? 12000 : 3000); route(); } catch (e) { toast(e.message, 6000); }
  };
};

/* ------------------------------------------------------------------ simulate view */
views.simulate = async () => {
  await loadBase();
  const f = S.status.forge, all = [...S.decks, ...S.precons];
  S.opponents = S.opponents.filter(id => all.some(d => d.id === id));
  if (!all.some(d => d.id === S.primary)) S.primary = (S.decks[0] || {}).id || "";
  const opt = d => `<option value="${esc(d.id)}" ${d.id === S.primary ? "selected" : ""}>${esc(d.name)}${d.set ? " (" + esc(d.set) + " " + d.year + ")" : ""}</option>`;
  const sv = JSON.parse(localStorage.getItem("simMode") || "{}");
  app.innerHTML = pagehead("Simulate", "Seat the table, pick an engine, and run it once or leave it running to keep gathering data.") + `
  <div id="gatherArea" style="margin-bottom:1rem"></div>
  <div class="card" style="margin-bottom:1rem"><h2>Who plays</h2>
    <div class="cols2"><div><label>Table</label><select id="sMode">
        <option value="chosen">One deck against opponents I pick</option>
        <option value="main">One main deck against three of my other decks, drawn at random</option>
        <option value="rotate">Every one of my decks takes a turn as the tested deck</option>
        <option value="random">Every seat drawn at random from my decks</option></select></div>
      <div id="gPreBox" hidden><label>Precon seat</label><select id="gPre"><option value="none">None: only my decks</option><option value="random">One random precon, redrawn each run</option><option value="pick">One precon I choose</option></select></div>
      <div id="gPickBox" hidden><label>Which precon</label><input id="gPick" list="gPreList" placeholder="Start typing a precon name" value="${esc(sv.pick || "")}"><datalist id="gPreList">${S.precons.map(p => `<option value="${esc(p.name + " [" + p.set + " " + p.year + "]")}">`).join("")}</datalist></div></div>
    <p class="mute small" id="modeHint" style="margin-bottom:0"></p></div>
  <div class="grid g2">
    <div class="card" id="deckCard"><h2>1. Deck to test</h2>
      <select id="primary"><option value="">— choose a deck —</option><optgroup label="My decks">${S.decks.map(opt).join("")}</optgroup><optgroup label="Precons">${S.precons.map(opt).join("")}</optgroup></select>
      <label>Theme the deck should follow (optional)</label><input id="theme" placeholder="e.g. dragons, +1/+1 counters, spellslinger">
      <label>Strategy the deck should play to <span class="mute">(remembered with the deck; change it here and it's saved when you run)</span></label><textarea id="strategy" class="prose" placeholder="How the deck wants to play, in your own words. e.g. Make eggs and changelings, get them sacrificed or killed so Atla Palani flips them into big creatures. If it finds Primal Surge, cast it and win that way."></textarea>
      <div class="cols2"><div><label>No infinite combos of this many cards or fewer</label>
        <select id="combo"><option value="0">No combo restriction</option><option value="2">2 cards or fewer</option><option value="3">3 cards or fewer</option><option value="4">4 cards or fewer</option><option value="5">5 cards or fewer</option></select></div>
      <div><label>Max price per suggested card, USD (optional)</label><input id="budget" type="number" min="0" step="1" placeholder="no limit"></div></div>
    </div>
    <div class="card" id="oppCard"><h2>2. Decks to play against</h2>
      <div class="checkrow" style="margin:0 0 .7rem"><input type="checkbox" id="randOpp" ${localStorage.getItem("randOpp") === "1" ? "checked" : ""}><label for="randOpp">Random opponents each game <span class="mute">(drawn fresh every game from all ${S.precons.length} precons and your other decks; repeats allowed)</span></label></div>
      <div id="oppPick">
      <div id="oppChips"></div>
      <div class="row" style="margin:.5rem 0"><input id="oSearch" class="grow" placeholder="Search decks and precons"><button class="sm" id="rand3">Random 3 precons</button><button class="sm ghost" id="clearO">Clear</button></div>
      <div class="list" id="oList" style="max-height:480px"></div>
      <p class="mute small">Each game seats your deck with opponents drawn at random from this pool, so a bigger pool tests it against a wider field.</p>
      </div>
      <p class="mute small" id="randNote" hidden>Every game gets a new table. With the Forge engine that means one game per start-up, which adds a few seconds to each game.</p>
    </div>
    <div class="card">
      <h2>3. Simulation</h2>
      <div class="cols2"><div><label>Engine</label><select id="engine">
          <option value="auto">Auto (${f.available ? "Forge" : "fast model"})</option>
          <option value="fast">Fast model: thousands of games in seconds</option>
          <option value="forge" ${f.available ? "" : "disabled"}>Forge rules engine: full games, Forge's own AI${f.available ? "" : " (not installed)"}</option>
          <option value="all" ${f.available ? "" : "disabled"}>All: Forge, AI pilot and fast model${f.available ? "" : " (needs Forge)"}</option>
          <option value="pilot" ${S.status.pilot.available ? "" : "disabled"}>AI pilot: your linked AI plays your deck${S.status.pilot.available ? "" : (f.available ? " (link an AI first)" : " (needs Forge)")}</option></select></div>
        <div id="gamesBox"><label>Games</label><input id="games" type="number" min="1" value="${f.available ? 40 : 2000}"></div>
        <div><label>Players per game</label><select id="pod"><option>4</option><option>3</option><option>2</option></select></div>
        <div id="parBox"><label>Simultaneous workers</label><input id="parallel" type="number" min="1" max="64" placeholder="auto"></div></div>
      <div id="allBox" hidden style="margin-top:.7rem"><table><thead><tr><th>Engine</th><th class="num">Games</th><th class="num">Simultaneous workers</th></tr></thead><tbody>
        ${[["forge", "Forge rules engine", 40, S.status.default_parallel.forge, true], ["pilot", "AI pilot", 5, S.status.default_parallel.pilot || 1, S.status.pilot.available], ["fast", "Fast model", 2000, S.status.default_parallel.fast, true]].map(([k, label, g, w, ok]) =>
          `<tr><td>${label}${ok ? "" : ' <span class="mute small">(skipped: link an AI in Settings)</span>'}</td><td class="num"><input id="g_${k}" type="number" min="0" value="${localStorage.getItem("allg_" + k) || g}" style="width:7rem" ${ok ? "" : "disabled"}></td><td class="num"><input id="w_${k}" type="number" min="1" max="64" placeholder="auto (${w})" value="${localStorage.getItem("allw_" + k) || ""}" style="width:7rem" ${ok ? "" : "disabled"}></td></tr>`).join("")}
      </tbody></table><p class="mute small">The three run one after another: fast model, then Forge, then the AI pilot. Set an engine's games to 0 to leave it at its default.</p></div>
      <p class="mute small" id="agentHint"></p>
      <div class="checkrow"><input type="checkbox" id="useAi" ${S.status.ai.configured ? "checked" : "disabled"}><label for="useAi">Have the linked AI write the analysis ${S.status.ai.configured ? "(" + esc(S.status.ai.model) + ")" : '(<a href="#settings">link one in Settings</a>)'}</label></div>
      <p class="mute small" id="engHint"></p>
      <div class="cols2"><div class="checkrow" style="margin:0"><input type="checkbox" id="sRepeat"><label for="sRepeat">Keep repeating until I stop it <span class="mute">(each round is saved, analysed and learned from before the next)</span></label></div>
        <div id="sHoursBox" hidden><label>Time limit in hours <span class="mute">(blank for no limit)</span></label><input id="sHours" type="number" min="0" step="0.5" placeholder="no limit" value="${sv.hours || ""}"></div></div>
      <div class="row" style="margin-top:.6rem"><button class="primary" id="runBtn">Run simulation</button><span class="mute small" id="runBusy" hidden>A repeating run is going. Stop it above to start another.</span></div>
    </div>
  </div>`;
  const cur = all.find(d => d.id === S.primary); if (cur && cur.theme) $("#theme").value = cur.theme; if (cur && cur.strategy) $("#strategy").value = cur.strategy;
  const hint = () => {
    const e = $("#engine").value, eff = e === "auto" ? (f.available ? "forge" : "fast") : e, p = S.status.default_parallel;
    $("#engHint").textContent = eff === "pilot" ? `Forge runs the rules and your linked AI (${S.status.ai.model || "none"}) decides for your deck: mulligans and which spell or ability to play, following the strategy above and its own notes. Forge's AI still handles land drops, targets and combat. Any of your own decks seated as opponents are AI-piloted the same way, from their own strategy and lessons; precons are played by Forge's AI. Each game is reviewed afterwards for every one of your decks at the table and the lessons are saved. Slow: expect minutes per game. Auto plays ${p.pilot || 1} tables at once, since the model server answers several tables together.`
      : eff === "fast" ? `Fast model treats each card by role (ramp, draw, removal, threat) and cost. Good for consistency and speed numbers, rough for win rates. Auto uses ${p.fast} worker(s).`
      : `Forge plays full games with the complete rules and its own built-in AI in every seat: roughly 30–90 seconds per four-player game per worker. Auto uses ${p.forge} worker(s) of about 3 GB each.` + (eff === "all" ? " With All, the fast model also runs for hand and mana statistics, and the AI pilot plays its own games with your linked model, each reviewed afterwards." : "");
    const allOn = e === "all"; $("#allBox").hidden = !allOn; $("#gamesBox").style.display = allOn ? "none" : ""; $("#parBox").style.display = allOn ? "none" : "";
  };
  $("#engine").onchange = () => { const e = $("#engine").value; $("#games").value = e === "pilot" ? 5 : (e === "fast" || (e === "auto" && !f.available)) ? 2000 : 40; hint(); }; hint();
  if (sv.mode) $("#sMode").value = sv.mode; if (sv.pre) $("#gPre").value = sv.pre; $("#sRepeat").checked = !!sv.repeat;
  const modeUI = () => {
    const m = $("#sMode").value, n = S.decks.length, rep = $("#sRepeat").checked, pre = $("#gPre").value;
    $("#deckCard").style.display = m === "chosen" || m === "main" ? "" : "none";
    $("#oppCard").style.display = m === "chosen" ? "" : "none";
    $("#gPreBox").hidden = m !== "rotate"; $("#gPickBox").hidden = m !== "rotate" || pre !== "pick";
    $("#sHoursBox").hidden = !rep;
    $$("#primary optgroup")[1].hidden = m === "main"; if (m === "main" && !S.decks.some(d => d.id === $("#primary").value)) { $("#primary").value = (S.decks[0] || {}).id || ""; setPrimary($("#primary").value); }
    $("#modeHint").textContent = (m === "chosen" ? "The classic set-up: your deck against the pool you tick below, or a fresh random table every game."
      : m === "main" ? "The deck you choose is the tested deck in every run. Its opponents are redrawn from your other decks each run, never precons."
      : m === "rotate" ? `Each of your ${n} decks takes a turn as the tested deck against your other decks${pre === "none" ? "" : ", with a precon in one seat"}. Empty seats stay empty unless you add a random precon seat.`
      : "Each run draws the tested deck and its opponents at random from your decks, never precons.")
      + (rep ? " It repeats until you stop it or the time limit passes; if the AI model stops answering it waits 15 minutes and tries again." : m === "rotate" ? " Run once gives every deck one turn." : "");
    $("#runBtn").textContent = rep ? "Start and keep repeating" : m === "rotate" ? "Run one turn for every deck" : "Run simulation";
  };
  ["sMode", "gPre", "sRepeat"].forEach(i => $("#" + i).onchange = modeUI); modeUI();
  gatherPanel();
  const agentHint = async () => {
    const el = $("#agentHint"); if (!el) return; el.textContent = "";
    if (!S.primary) return;
    try { const a = await api("/api/agent?deck=" + encodeURIComponent(S.primary)); if (!$("#agentHint")) return;
      const n = (a.lessons.match(/^- /gm) || []).length;
      el.innerHTML = a.exists ? `This deck's agent file has ${a.strategy ? "a saved strategy" : "no strategy yet"}${a.theme ? ", a theme" : ""} and ${n} lesson${n === 1 ? "" : "s"} from earlier games. <a href="#deck=${encodeURIComponent(S.primary)}">Open it</a>` : "This deck has no agent file yet. One is created when you give it a strategy or run it.";
    } catch (e) { }
  };
  agentHint();
  $("#primary").onchange = e => { setPrimary(e.target.value); agentHint(); const d = all.find(x => x.id === S.primary); $("#theme").value = (d && d.theme) || ""; $("#strategy").value = (d && d.strategy) || ""; renderO(); };
  const saveO = () => localStorage.setItem("opps", JSON.stringify(S.opponents));
  const renderO = () => {
    $("#oppChips").innerHTML = S.opponents.length ? S.opponents.map(id => `<span class="chip">${esc(deckName(id))}<button data-rm="${esc(id)}">✕</button></span>`).join("") : '<span class="mute small">None selected yet.</span>';
    const q = $("#oSearch").value.toLowerCase();
    $("#oList").innerHTML = all.filter(d => d.id !== S.primary && (!q || (d.name + " " + (d.set || "") + " " + (d.year || "")).toLowerCase().includes(q))).slice(0, 250).map(d => `
      <label class="item" style="margin:0;color:var(--text);font-size:.9rem"><input type="checkbox" value="${esc(d.id)}" ${S.opponents.includes(d.id) ? "checked" : ""}>
      <span class="grow t">${esc(d.name)}</span><span class="mute small">${d.precon ? esc(d.set) + " " + d.year : "my deck"}</span></label>`).join("");
  };
  renderO();
  const randUI = () => { const on = $("#randOpp").checked; localStorage.setItem("randOpp", on ? "1" : "0"); $("#oppPick").style.display = on ? "none" : ""; $("#randNote").hidden = !on; };
  $("#randOpp").onchange = randUI; randUI();
  $("#oSearch").oninput = renderO;
  $("#oList").onchange = e => { const id = e.target.value; if (e.target.checked) S.opponents.push(id); else S.opponents = S.opponents.filter(x => x !== id); saveO(); renderO(); };
  $("#oppChips").onclick = e => { if (e.target.dataset.rm) { S.opponents = S.opponents.filter(x => x !== e.target.dataset.rm); saveO(); renderO(); } };
  $("#clearO").onclick = () => { S.opponents = []; saveO(); renderO(); };
  $("#rand3").onclick = () => { const pool = S.precons.filter(p => p.id !== S.primary && !S.opponents.includes(p.id)); for (let i = 0; i < 3 && pool.length; i++) S.opponents.push(pool.splice(Math.floor(Math.random() * pool.length), 1)[0].id); saveO(); renderO(); };
  $("#runBtn").onclick = async () => {
    const mode = $("#sMode").value, repeat = $("#sRepeat").checked, pre = mode === "rotate" ? $("#gPre").value : "none";
    if ((mode === "chosen" || mode === "main") && !S.primary) return toast("Choose the deck to test.");
    const rand = $("#randOpp").checked;
    if (mode === "chosen" && !rand && !S.opponents.length) return toast("Pick at least one deck to play against, or tick random opponents.");
    let precon = pre;
    if (pre === "pick") { const p = S.precons.find(p => (p.name + " [" + p.set + " " + p.year + "]") === $("#gPick").value.trim()); if (!p) return toast("Choose a precon from the list."); precon = p.id; }
    localStorage.setItem("simMode", JSON.stringify({ mode, pre, repeat, hours: $("#sHours").value, pick: $("#gPick").value }));
    const body = { primary: S.primary, opponents: rand ? [] : S.opponents, random_opponents: rand, games: +$("#games").value || 100, engine: $("#engine").value, pod_size: +$("#pod").value,
      engines: $("#engine").value === "all" ? Object.fromEntries(["forge", "pilot", "fast"].map(k => { localStorage.setItem("allg_" + k, $("#g_" + k).value); localStorage.setItem("allw_" + k, $("#w_" + k).value); return [k, { games: +$("#g_" + k).value || 0, parallel: +$("#w_" + k).value || 0 }]; })) : undefined,
      parallel: +$("#parallel").value || 0, theme: $("#theme").value.trim(), strategy: $("#strategy").value.trim(), combo_max: +$("#combo").value, budget: $("#budget").value, use_ai: $("#useAi").checked };
    if (mode === "chosen" && !repeat) {          // a single run of one deck: straight to its live page
      try { const r = await api("/api/runs", { method: "POST", body }); location.hash = "run=" + r.id; } catch (e) { toast(e.message, 6000); }
      return;
    }
    Object.assign(body, { mode, repeat, hours: repeat ? (+$("#sHours").value || 0) : 0, precon, main_deck: mode === "main" ? S.primary : "" });
    try { await api("/api/gather/start", { method: "POST", body }); gatherPanel.sig = null; window.scrollTo({ top: 0, behavior: "smooth" }); toast(repeat ? "Started. It keeps going until you stop it." : "Started."); }
    catch (e) { toast(e.message, 7000); }
  };
};

/* ------------------------------------------------------------------ data gather for my decks */
/* The repeating runner's live panel and log, shown on the Simulate page */
async function gatherPanel() {
  const box = () => $("#gatherArea");
  const el = { pilot: "AI pilot", forge: "Forge engine", fast: "Fast model", all: "All three", auto: "Auto" };
  const when = t => new Date(t * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  const span = s => { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return h ? `${h} h ${m} min` : m ? `${m} min` : `${s} s`; };
  const live = g => { const c = g.current, p = g.params || {}, pr = c && c.progress;
    return `<div class="card"><div class="row"><h2 class="grow" style="margin:0">${g.phase === "waiting" ? "Waiting for the AI model" : g.phase === "scanning" ? "Scanning a deck" : (g.params || {}).repeat === false ? "Running" : "Running on repeat"}</h2>
      <button id="gStopAfter" ${g.stop ? "disabled" : ""}>Stop after this run</button><button class="danger" id="gStopNow" ${g.stop === "now" ? "disabled" : ""}>Stop now</button></div>
    <p>${esc(g.message || "")}</p>
    ${c ? `<p class="small"><a href="#run=${c.run}"><b>${esc(c.deck)}</b></a> <span class="mute">against ${esc(c.opponents.join(", "))}</span></p>
      ${pr && pr.total ? `<div class="progress"><div style="width:${pr.done / pr.total * 100}%"></div></div>` : ""}<p class="mute small">${esc((pr && pr.message) || "")}${pr && pr.total ? ` (${pr.done} of ${pr.total} games)` : ""}</p>` : ""}
    ${g.phase === "waiting" && g.wait_until ? `<div class="note warn">Next try in ${span(g.wait_until - g.now)}. Stop now if you'd rather not wait.</div>` : ""}
    <p class="mute small">${p.mode === "main" ? `Main deck ${esc(deckName(p.main_deck))} against random decks of yours` : p.mode === "random" ? "Every seat random from your decks" : "Every deck takes a turn"}. ${el[p.engine || "pilot"]}, ${p.games || 5} games per deck each turn, ${p.pod_size || 4} players, precon seat: ${p.precon === "random" ? "one random" : p.precon && p.precon !== "none" ? esc(deckName(p.precon)) : "none"}.
      Started ${when(g.started)}; ${g.deadline ? `stops by ${when(g.deadline)} (${span(g.deadline - g.now)} left)` : "no time limit"}.</p></div>`; };
  const draw = async () => {
    if (!box()) return false;
    const g = await api("/api/gather"); if (!box()) return false;
    const runs = g.log.filter(x => x.kind === "run");
    const sig = [g.running, g.phase, g.stop, g.log.length, g.current && g.current.run].join("|");
    if (gatherPanel.sig === sig && box().dataset.drawn) { if (g.running && $("#gLive")) { $("#gLive").innerHTML = live(g); bind(); } return g.running; }
    gatherPanel.sig = sig; box().dataset.drawn = "1";
    box().innerHTML = (g.running ? `<div id="gLive">${live(g)}</div>` : "") + `
    ${g.started ? `<div class="card" style="margin-top:1rem"><h2>${g.running ? "So far" : "Last repeating run"}</h2>
      <div class="kpis"><div class="kpi"><b>${g.passes}</b><span>${(g.params || {}).mode && g.params.mode !== "rotate" ? "rounds completed" : "full turns through every deck"}</span></div><div class="kpi"><b>${g.runs}</b><span>runs</span></div><div class="kpi"><b>${g.games.toLocaleString()}</b><span>games played</span></div>
        <div class="kpi"><b>${g.outages}</b><span>pauses waiting for the AI model</span></div><div class="kpi"><b>${span((g.running ? g.now : g.finished || g.now) - g.started)}</b><span>${g.running ? "running" : "ran for"}</span></div></div>
      ${!g.running && g.message ? `<p class="small" style="margin-top:.7rem">${esc(g.message)}</p>` : ""}
      ${g.log.length ? `<div class="scroll" style="max-height:420px;margin-top:.8rem"><table><thead><tr><th>When</th><th>Deck</th><th>Against</th><th>Engine</th><th class="num">Games</th><th class="num">Wins</th><th class="num">Took</th><th class="num">New lessons</th><th></th></tr></thead><tbody>
        ${g.log.slice().reverse().map(x => x.kind === "run" ? `<tr><td>${when(x.t)}</td><td><a href="#all=${encodeURIComponent(x.deck_id)}">${esc(x.deck)}</a></td><td class="small mute">${esc(x.opponents.join(", "))}</td><td>${el[x.engine] || x.engine}${x.status === "cancelled" ? ' <span class="tag">stopped early</span>' : x.status === "error" ? ' <span class="tag bad">failed</span>' : ""}</td><td class="num">${x.games}</td><td class="num">${x.wins}</td><td class="num">${took(x.secs)}</td><td class="num">${x.lessons || "–"}</td><td class="right"><a href="#run=${x.run}">Open</a></td></tr>`
          : `<tr><td>${when(x.t)}</td><td colspan="8" class="small" style="color:${x.kind === "wait" ? "var(--bad)" : "var(--good)"}">${esc(x.text)}</td></tr>`).join("")}</tbody></table></div>` : ""}</div>` : ""}`;
    bind();
    if ($("#runBtn")) { $("#runBtn").disabled = g.running; $("#runBusy").hidden = !g.running; }
    return g.running;
  };
  const bind = () => {
    if ($("#gStopAfter")) $("#gStopAfter").onclick = async () => { await api("/api/gather/stop", { method: "POST" }); gatherPanel.sig = null; draw(); };
    if ($("#gStopNow")) $("#gStopNow").onclick = async () => { await api("/api/gather/stop?now=true", { method: "POST" }); gatherPanel.sig = null; draw(); };
  };
  gatherPanel.sig = null;
  await draw();
  S.poll = setInterval(draw, 3000);
}
views.gather = async () => { location.hash = "simulate"; };

/* ------------------------------------------------------------------ results */
views.results = async () => {
  await loadBase();
  const { runs } = await api("/api/runs");
  const comp = (await api("/api/history/decks?engines=all")).decks.filter(c => c.runs_hero);
  app.innerHTML = pagehead("Results", "Every run so far, newest first.") + (comp.length ? `<div class="card" style="margin-bottom:1rem"><h2>By deck, all runs together</h2><div class="row">${comp.map(c => `<a href="#all=${encodeURIComponent(c.deck_id)}"><button type="button">${esc(c.name)} <span class="mute">${c.runs_hero} run${c.runs_hero === 1 ? "" : "s"}</span></button></a>`).join("")}</div></div>` : "") + `<div class="card"><h2>Simulation runs</h2>${runs.length ? `<div class="scroll"><table><thead><tr><th>When</th><th>Deck</th><th>Engine</th><th class="num">Games</th><th class="num">Win rate</th><th class="num">Took</th><th></th></tr></thead><tbody>
    ${runs.map(r => `<tr><td>${new Date(r.created * 1000).toLocaleString()}</td><td><a href="#run=${r.id}">${esc(r.deck || "—")}</a>${r.deck_id ? ` <a class="small mute" href="#all=${encodeURIComponent(r.deck_id)}">all runs</a>` : ""}</td><td>${esc(r.engine || "")}</td><td class="num">${r.games ?? ""}</td>
      <td class="num">${r.status === "running" ? "running…" : r.status === "error" ? "failed" : pct(r.win_rate, 1)}</td><td class="num">${took(r.secs)}</td><td class="right"><button class="sm ghost danger" data-del="${r.id}">✕</button></td></tr>`).join("")}
    </tbody></table></div>` : '<p class="mute">No runs yet. Set one up under Simulate.</p>'}</div>`;
  app.onclick = async e => { if (e.target.dataset.del) { await api("/api/run?id=" + e.target.dataset.del, { method: "DELETE" }); app.onclick = null; route(); } };
};

views.run = async id => {
  await loadBase(); app.onclick = null; stopReplay();
  let shell = false; const seen = {};
  const draw = async () => {
    const r = await api("/api/run?id=" + encodeURIComponent(id));
    if (r.status === "running") {
      if (!shell) {
        app.innerHTML = `<div class="card"><h2>Running: ${esc(deckName(r.params.primary))}</h2><p id="pMsg"></p>
          <div class="progress" id="pBar"><div></div></div><p class="mute" id="pInfo"></p>
          <button id="cancelBtn" class="danger">Stop and report what's finished</button></div>
          <div id="live" class="grid g2" style="margin-top:1rem"></div>`;
        $("#cancelBtn").onclick = () => api("/api/run/cancel?id=" + id, { method: "POST" });
        shell = true;
      }
      const p = r.progress, frac = p.total ? p.done / p.total : 0, el = (Date.now() / 1000 - r.created);
      const eta = p.total && p.done ? Math.max(0, el / p.done * (p.total - p.done)) : null;
      $("#pMsg").textContent = p.message;
      $("#pBar").className = "progress " + (p.total ? "" : "ind"); $("#pBar div").style.width = frac * 100 + "%";
      $("#pInfo").textContent = (p.total ? `${p.done} of ${p.total} games` : "") + (eta != null ? ` · about ${eta > 90 ? Math.round(eta / 60) + " min" : Math.round(eta) + " s"} left` : "") + ` · ${Math.round(el)} s elapsed`;
      if (p.phase === "forge" || p.phase === "pilot") {
        const lv = await api("/api/run/live?id=" + encodeURIComponent(id));
        if (p.phase === "pilot") {
          let dq = $("#pilotFeed");
          if (!dq) { dq = document.createElement("div"); dq.id = "pilotFeed"; dq.className = "card"; $("#live").before(dq); dq.style.marginTop = "1rem"; }
          const sig = JSON.stringify(lv.decisions.slice(-1)) + lv.decisions.length;
          if (dq.dataset.sig !== sig) { dq.dataset.sig = sig; dq.innerHTML = `<h2>The AI pilot's decisions, live</h2>` + (lv.decisions.length ? decisionList(lv.decisions.slice().reverse()) : '<p class="mute">Waiting for the first decision…</p>'); }
        }
        const host = $("#live"), keep = new Set();
        for (const t of lv.tables) {
          const key = "t" + t.table; keep.add(key);
          let el2 = $("#" + key, host);
          if (!el2) { el2 = document.createElement("div"); el2.id = key; el2.className = "card tbl"; host.appendChild(el2); }
          const st = seen[key] || (seen[key] = { game: -1, pos: 0 });
          if (!t.events) { if (st.game !== 0) { st.game = 0; el2.innerHTML = `<h2>Table ${t.table}</h2><p class="mute">${esc(t.seats.map(x => x.name).join(" · "))}</p><p class="mute small">First game in progress. Forge releases a game's move-by-move log when the game ends, so the replay starts then.</p>`; } continue; }
          if (st.game !== t.game) { st.game = t.game; st.pos = 0; st.t = t; }
        }
        $$(".tbl", host).forEach(x => { if (!keep.has(x.id)) { x.remove(); delete seen[x.id]; } });
      } else if ($("#live")) $("#live").innerHTML = "";
      return false;
    }
    clearInterval(S.poll);
    if (r.status === "error") { app.innerHTML = `<div class="card"><h2>Run failed</h2><div class="note err">${esc(r.error)}</div><pre class="small mute" style="white-space:pre-wrap">${esc(r.trace || "")}</pre></div>`; return true; }
    renderReport(r); return true;
  };
  if (!(await draw())) S.poll = setInterval(draw, 1500);
  clearInterval(S.tick);
  S.tick = setInterval(() => {
    if (!$("#live")) return clearInterval(S.tick);
    for (const [key, st] of Object.entries(seen)) {
      const el2 = $("#" + key); if (!el2 || !st.t || st.pos >= st.t.events.length) continue;
      st.pos = Math.min(st.t.events.length, st.pos + Math.max(1, Math.ceil(st.t.events.length / 150)));
      el2.innerHTML = tableHTML(st.t, st.pos, st.t.of === 1 ? `Replaying the game that just finished` : `Table ${st.t.table} · replaying game ${st.t.game} of ${st.t.of}${st.t.running ? " · next game in progress" : ""}`);
    }
  }, 300);
};

/* ------------------------------------------------------------------ card art + game tables */
const artUrl = (name, v = "art") => "/api/art?v=" + v + "&name=" + encodeURIComponent(name);
const cardLink = name => `<span class="cardname" data-card="${esc(name)}">${esc(name)}</span>`;
const thumb = name => `<img class="thumb" data-card="${esc(name)}" loading="lazy" src="${artUrl(name)}" alt="" onerror="this.style.visibility='hidden'">`;
(function hoverArt() {
  const box = document.createElement("img"); box.id = "cardPrev"; box.hidden = true; document.body.appendChild(box);
  const place = e => { const w = 250, h = 349; let x = e.clientX + 18, y = e.clientY - h / 2; if (x + w > innerWidth) x = e.clientX - w - 18; if (x < 4) x = 4; y = Math.max(4, Math.min(innerHeight - h - 4, y)); box.style.left = x + "px"; box.style.top = y + "px"; };
  const show = e => { const t = e.target.closest && e.target.closest("[data-card]"); if (!t) { box.hidden = true; return; } const u = artUrl(t.dataset.card, "normal"); if (box.dataset.u !== u) { box.dataset.u = u; box.src = u; } box.hidden = false; place(e); };
  document.addEventListener("mouseover", show); document.addEventListener("mousemove", e => { if (!box.hidden) place(e); });
  document.addEventListener("click", e => { if (e.target.closest && e.target.closest("[data-card]")) show(e); else box.hidden = true; });
  box.onerror = () => { box.hidden = true; };
})();

function gameState(g, upto) {
  const P = g.seats.map((s, i) => ({ seat: i + 1, name: s.name, cmd: (s.commanders || [])[0], life: 40, lands: 0, board: [], mull: null, lost: null, won: false, turns: 0 }));
  const st = { players: P, round: 0, active: 0, feed: [], attack: null };
  const nm = k => (P[k - 1] || {}).name || "a player";
  const push = (seat, text, card) => st.feed.push({ seat, text, card });
  const tgt = t => (t || "").replace(/seat(\d+)/g, (_, k) => nm(+k));
  const ensure = (k, card) => {           // a card acting under seat k's control belongs on k's board
    const p = P[k - 1]; if (!p || p.board.includes(card)) return;
    const from = P.find(q => q !== p && q.board.includes(card));
    if (from && !card.endsWith(" Token")) from.board.splice(from.board.indexOf(card), 1);
    p.board.push(card);
  };
  for (let i = 0; i < Math.min(upto, g.events.length); i++) {
    const e = g.events[i], k = e[1], p = P[k - 1];
    switch (e[0]) {
      case "t": st.active = k; st.round = e[2]; st.attack = null; if (p) p.turns = e[2]; break;
      case "m": if (p) { p.mull = e[2]; push(k, `mulligans to ${e[2]}`); } break;
      case "l": if (p) { p.lands++; push(k, `plays ${e[2]}`, e[2]); } break;
      case "c": if (p) { if (e[3]) p.board.push(e[2]); push(k, `casts ${e[2]}`, e[2]); } break;
      case "g": if (p) { if (!e[2].endsWith(" Token") && e[3]) { /* triggers come from permanents already tracked or revealed by "e" */ } push(k, `${e[3] ? "trigger" : "ability"}: ${e[2]}${e[4] ? " → " + tgt(e[4]) : ""}`, e[2]); } break;
      case "e": if (p) { ensure(k, e[2]); push(k, e[3] ? `takes ${e[2]} from ${nm(e[3])}` : `puts ${e[2]} onto the battlefield without casting it`, e[2]); } break;
      case "b": if (p) { e[2].forEach(c => ensure(k, c)); push(k, `blocks ${e[3]} with ${e[2].slice(0, 3).join(", ")}`, e[2][0]); } break;
      case "a": e[2].forEach(c => ensure(k, c)); st.attack = { from: k, to: e[3] }; push(k, `attacks ${e[3] ? nm(e[3]) : "a planeswalker"} with ${e[2].slice(0, 4).join(", ")}${e[2].length > 4 ? " +" + (e[2].length - 4) : ""}`, e[2][0]); break;
      case "d": push(0, `${e[1]} deals ${e[2]} to ${nm(e[3])}`, e[1]); break;
      case "h": if (p) p.life = e[3]; break;
      case "z": { const o = P.find(q => q.board.includes(e[1])); if (o) { o.board.splice(o.board.indexOf(e[1]), 1); push(o.seat, `${e[1]} leaves the battlefield`, e[1]); } break; }
      case "x": if (p) { p.lost = e[2] || "lost"; push(k, `is out: ${p.lost}`); } break;
      case "w": if (p) { p.won = true; push(k, "wins the game"); } break;
    }
  }
  return st;
}
function tableHTML(g, upto, title) {
  const st = gameState(g, upto);
  const seats = st.players.map(p => {
    const hero = p.seat === g.hero_seat, cls = ["seat", hero ? "hero" : "", p.seat === st.active && !p.lost ? "active" : "", p.lost ? "lost" : "", p.won ? "won" : "", st.attack && st.attack.to === p.seat ? "hit" : ""].join(" ");
    const show = p.board.slice(-9);
    return `<div class="${cls}">${p.cmd ? `<img class="cmdart" data-card="${esc(p.cmd)}" src="${artUrl(p.cmd)}" alt="" onerror="this.style.visibility='hidden'">` : ""}
      <div class="sinfo"><div class="sname">${hero ? "★ " : ""}${esc(p.name)}</div><div class="mute small">${esc(p.cmd || "")}</div>
      <div class="lifeline"><b class="life">${p.won ? "Winner" : p.lost ? "Out" : p.life}</b><div class="track"><div class="fill" style="width:${Math.max(0, Math.min(100, p.life / 40 * 100))}%;background:${p.life > 20 ? "var(--good)" : p.life > 8 ? "var(--accent)" : "var(--bad)"}"></div></div><span class="mute small">${p.lands} lands</span></div></div>
      <div class="board">${show.map(c => `<img data-card="${esc(c)}" src="${artUrl(c)}" alt="${esc(c)}" title="${esc(c)}" onerror="artFail(this)">`).join("")}${p.board.length > show.length ? `<span class="tile more">+${p.board.length - show.length}</span>` : ""}</div></div>`;
  }).join("");
  const feed = st.feed.slice(-7).reverse().map(f => `<div class="fe">${f.card ? `<img data-card="${esc(f.card)}" src="${artUrl(f.card)}" alt="" onerror="this.style.visibility='hidden'">` : '<span class="noimg"></span>'}<span>${f.seat ? `<b>${esc((st.players[f.seat - 1] || {}).name || "")}</b> ` : ""}${esc(f.text)}</span></div>`).join("");
  return `<div class="row"><h2 class="grow" style="margin:0">${esc(title)}</h2><span class="badge-pill">Round ${st.round || 1}</span></div>
    <div class="seats n${st.players.length}">${seats}</div><div class="feed">${feed || '<span class="mute small">Shuffling up…</span>'}</div>`;
}
window.artFail = el => { const t = document.createElement("span"); t.className = "tile"; t.dataset.card = el.dataset.card; t.textContent = el.dataset.card; el.replaceWith(t); };
const RP = { timer: null };
function stopReplay() { clearInterval(RP.timer); RP.timer = null; }
async function openReplay(runId, n) {
  stopReplay();
  const g = await api(`/api/run/replay?id=${encodeURIComponent(runId)}&n=${n}`);
  const body = $("#rpBody"); if (!body) return;
  $$("#rpList button").forEach(b => b.classList.toggle("on", +b.dataset.rp === n));
  let pos = 0, speed = 1;
  body.innerHTML = `<div class="card tbl"><div id="rpTable"></div>
    <div class="row" style="margin-top:.8rem"><button id="rpPrev" class="sm">◀ Step</button><button id="rpPlay" class="primary sm">▶ Play</button><button id="rpNext" class="sm">Step ▶</button><button id="rpRound" class="sm">Next round ⏭</button>
      <select id="rpSpeed" style="width:auto"><option value="0.5">0.5×</option><option value="1" selected>1×</option><option value="2">2×</option><option value="5">5×</option><option value="15">15×</option></select>
      <input id="rpPos" type="range" min="0" max="${g.events.length}" value="0" class="grow" style="padding:0"></div></div>`;
  const visible = i => { const t = g.events[i - 1]; return !t || (t[0] !== "h" && t[0] !== "t" && t[0] !== "d"); };
  const paint = () => { $("#rpTable").innerHTML = tableHTML(g, pos, `Game ${n + 1} · ${g.engine === "forge" ? "Forge engine" : g.engine === "pilot" ? "AI pilot" : "Fast model"} · ${g.won ? "your deck won" : "your deck lost"}`); $("#rpPos").value = pos; };
  const step = d => { do { pos = Math.max(0, Math.min(g.events.length, pos + d)); } while (pos > 0 && pos < g.events.length && !visible(pos)); paint(); if (pos >= g.events.length) pause(); };
  const pause = () => { stopReplay(); const b = $("#rpPlay"); if (b) b.textContent = "▶ Play"; };
  const play = () => { if (pos >= g.events.length) pos = 0; stopReplay(); RP.timer = setInterval(() => { if (!$("#rpTable")) return stopReplay(); step(1); }, 700 / speed); $("#rpPlay").textContent = "⏸ Pause"; };
  $("#rpPlay").onclick = () => RP.timer ? pause() : play();
  $("#rpPrev").onclick = () => { pause(); step(-1); }; $("#rpNext").onclick = () => { pause(); step(1); };
  $("#rpRound").onclick = () => { pause(); const cur = gameState(g, pos).round; while (pos < g.events.length && gameState(g, pos).round <= cur) pos++; paint(); };
  $("#rpSpeed").onchange = e => { speed = +e.target.value; if (RP.timer) play(); };
  $("#rpPos").oninput = e => { pause(); pos = +e.target.value; paint(); };
  if (g.decisions && g.decisions.length) body.insertAdjacentHTML("beforeend", `<div class="card" style="margin-top:1rem"><h2>The AI pilot's decisions in this game</h2><div class="scroll">${decisionList(g.decisions)}</div></div>`);
  paint(); play();
}

const STRAT_PH = "How the deck wants to play, in your own words. e.g. Make eggs and changelings, get them sacrificed or killed so Atla Palani flips them into big creatures. If it finds Primal Surge, cast it and win that way.";
const pendingBlock = p => !(p && p.length) ? "" : `<div class="note" style="margin-top:.6rem"><b>${p.length} proposed lesson${p.length === 1 ? "" : "s"} waiting for you.</b> They passed the rules check; nothing is used by the pilot until you accept it.
  <div class="row" style="margin:.4rem 0;gap:.4rem"><button class="sm" data-pend-all="1">Accept all</button><button class="sm ghost danger" data-pend-all="0">Reject all</button></div>
  <table><tbody>${p.map((x, i) => `<tr><td class="small">${esc(x.lesson)}<div class="mute">${esc(x.when || "")}</div></td><td class="right" style="white-space:nowrap"><button class="sm" data-pend="${i}" data-ok="1">Accept</button> <button class="sm ghost danger" data-pend="${i}" data-ok="0">Reject</button></td></tr>`).join("")}</tbody></table></div>`;
function agentCard(a, id, readOnly) {
  if (!a) return "";
  const mdBlock = t => t ? `<div class="md small">${md(t)}</div>` : '<p class="mute small">Nothing yet.</p>';
  return `<div class="card"><h2>Deck agent <span class="mute small">this deck's memory</span></h2>
    <p class="mute small">Saved with the deck and used every time it plays: the fast model and the AI pilot follow the strategy, and the AI pilot reads the lessons before each game. Kept as a Markdown file you can also edit on disk: <code>${esc(a.file.replace(/^.*[\\/]data[\\/]/, "data/"))}</code></p>
    <div class="grid g2">
      <div>${a.auto ? `<div class="note">The strategy was written automatically from the decklist by ${esc(a.auto)}. Edit it if it misses the point. A theme is only ever set by you; leave it empty for no theme.</div>` : ""}<label>Strategy: how this deck wants to play</label><textarea id="aStrat" class="prose" style="min-height:110px" placeholder="${STRAT_PH}" ${readOnly ? "readonly" : ""}>${esc(a.strategy)}</textarea>
        <label>Theme</label><input id="aTheme" value="${esc(a.theme)}" placeholder="e.g. dragons, tokens, lifegain" ${readOnly ? "readonly" : ""}>
        <label>Lessons learned from playing <span class="mute">(added by post-game reviews; edit freely)</span></label><textarea id="aLessons" class="prose" style="min-height:150px" placeholder="Reviews of AI-pilot games add lessons here." ${readOnly ? "readonly" : ""}>${esc(a.lessons)}</textarea>
        ${readOnly ? `<p class="small"><a href="#deck=${encodeURIComponent(id)}">Edit on the deck page</a></p>` : `<div class="row" style="margin-top:.6rem"><button class="primary sm" id="aSave">Save strategy, theme and lessons</button><button class="sm" id="aAudit" title="Have the linked AI delete lessons that are wrong about a card, contradict your strategy or contradict each other">Audit lessons</button><button class="sm" id="aTidy" title="Have the linked AI merge and shorten the lessons">Tidy lessons</button><span class="mute small" id="aMsg"></span></div>
          <div class="row" style="margin-top:.6rem;align-items:center;gap:.5rem;flex-wrap:wrap"><label style="margin:0">New lessons from game reviews</label>
            <select id="aMode" style="width:auto">${[["auto", "Add after a rules check"], ["approve", "Hold for my approval"], ["off", "Don't add any"]].map(([k, n]) => `<option value="${k}" ${a.lesson_mode === k ? "selected" : ""}>${n}</option>`).join("")}</select></div>
          <div id="aPending">${pendingBlock(a.pending)}</div>
          <p class="mute small">Each deck keeps up to the number of lessons set under Settings (100 by default); past that, the AI merges duplicates and trims back down. Start a lesson with <code>[keep]</code> to mark it as yours: it is never removed and audits treat it as true.</p><div id="aRemoved"></div>`}</div>
      <div><h3 style="margin-top:.6rem">Plan</h3>${mdBlock(a.plan)}<h3>Track record</h3>${mdBlock(a.record)}</div>
    </div></div>`;
}
function bindAgent(id) {
  const b = $("#aSave"); if (!b) return;
  b.onclick = async () => {
    try { await api("/api/agent?deck=" + encodeURIComponent(id), { method: "PUT", body: { strategy: $("#aStrat").value, theme: $("#aTheme").value, lessons: $("#aLessons").value } }); $("#aMsg").textContent = "Saved."; await loadBase(); }
    catch (e) { toast(e.message, 6000); }
  };
  const bindPending = list => {
    const box = $("#aPending"); if (!box) return;
    box.innerHTML = pendingBlock(list);
    const send = async (lessons, approve) => {
      const r = await api("/api/lessons/pending", { method: "POST", body: { deck: id, approve, ...(lessons ? { lessons } : {}) } });
      if (approve) { toast("Added to this deck's lessons."); await loadBase(); return route(); }
      bindPending(r.pending);
    };
    $$("[data-pend]", box).forEach(b => b.onclick = () => send([list[+b.dataset.pend].lesson], b.dataset.ok === "1"));
    $$("[data-pend-all]", box).forEach(b => b.onclick = () => { if (b.dataset.pendAll === "1" || confirm("Reject all proposed lessons?")) send(null, b.dataset.pendAll === "1"); });
  };
  if ($("#aMode")) {
    $("#aMode").onchange = async e => { const r = await api("/api/lessons/mode", { method: "POST", body: { deck: id, mode: e.target.value } }); toast("Saved."); bindPending(r.pending); };
    api("/api/agent?deck=" + encodeURIComponent(id)).then(r => bindPending(r.pending)).catch(() => {});
  }
  const removedBox = async () => {
    const box = $("#aRemoved"); if (!box) return;
    const r = (await api("/api/lessons/removed?deck=" + encodeURIComponent(id))).removed;
    box.innerHTML = r.length ? `<details><summary class="small">Lessons removed by audits (${r.length})</summary><table><tbody>${r.slice().reverse().map((x, i) => `<tr><td class="small">${esc(x.lesson)}<div class="mute">${esc(x.why || "")}</div></td><td class="right"><button class="sm" data-restore="${r.length - 1 - i}">Put back</button></td></tr>`).join("")}</tbody></table></details>` : "";
    box.querySelectorAll("[data-restore]").forEach(b => b.onclick = async () => { await api("/api/lessons/restore", { method: "POST", body: { deck: id, lesson: r[+b.dataset.restore].lesson } });
      const a = await api("/api/agent?deck=" + encodeURIComponent(id)); $("#aLessons").value = a.lessons; removedBox(); });
  };
  removedBox();
  if ($("#aAudit")) $("#aAudit").onclick = async () => {
    $("#aMsg").textContent = "Auditing: each lesson is checked against the rules text of the cards it names. A lesson is only removed when the proof can be quoted from the card or from your strategy. This takes a few minutes…";
    try { await api("/api/agent?deck=" + encodeURIComponent(id), { method: "PUT", body: { lessons: $("#aLessons").value } });
      const r = await api("/api/lessons/audit?deck=" + encodeURIComponent(id), { method: "POST" });
      const a = await api("/api/agent?deck=" + encodeURIComponent(id)); $("#aLessons").value = a.lessons;
      const note = r.untrusted_batches ? ` ${r.untrusted_batches} of ${r.batches} batches were ignored because the model failed a control question.` : "";
      $("#aMsg").innerHTML = r.dropped.length ? `Removed ${r.dropped.length} of ${r.before} lessons (listed below with the proof; any can be put back).${note}` : `All ${r.before} lessons passed.${note}`; removedBox(); }
    catch (e) { $("#aMsg").textContent = ""; toast(e.message, 7000); }
  };
  if ($("#aTidy")) $("#aTidy").onclick = async () => {
    $("#aMsg").textContent = "Tidying…";
    try { await api("/api/agent?deck=" + encodeURIComponent(id), { method: "PUT", body: { lessons: $("#aLessons").value } });
      const r = await api("/api/agent/condense?deck=" + encodeURIComponent(id), { method: "POST" });
      $("#aLessons").value = r.lessons; $("#aMsg").textContent = `Lessons: ${r.condensed.before} lines down to ${r.condensed.after}.`; }
    catch (e) { $("#aMsg").textContent = ""; toast(e.message, 6000); }
  };
}
function comboHTML(v, near) {
  const steps = (v.description || "").split("\n").map(x => x.trim()).filter(Boolean);
  const miss = new Set(v.missing || []);
  return `<details class="combo"><summary>${v.breaks_rule ? '<span class="tag bad">breaks your rule</span> ' : ""}${near && miss.size ? `<span class="tag theme">add ${esc([...miss].join(" + "))}</span> ` : ""}
      ${v.cards.map(n => miss.has(n) ? `<b>${cardLink(n)}</b>` : cardLink(n)).join(" + ")}
      <div class="mute small">${esc(v.results.slice(0, 5).join(" · ")) || "Combo"}</div></summary>
    <div class="row" style="margin:.5rem 0">${v.cards.map(n => thumb(n)).join("")}</div>
    ${v.prerequisites ? `<p class="small"><span class="mute">Needs first:</span> ${esc(v.prerequisites)}</p>` : ""}
    ${steps.length ? `<p class="small mute" style="margin-bottom:.2rem">How it works:</p><ol class="small">${steps.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : ""}
    <p class="small"><span class="mute">Result:</span> ${esc(v.results.join(", "))}</p></details>`;
}
function decisionList(ds) {
  return ds.map(d => d.type === "mulligan"
    ? `<div class="sw ${d.by === "pilot" ? "s" : ""}"><span class="dot"></span><div><b>Opening hand: ${d.pick === "keep" ? "keep" : "mulligan"}</b><span class="mute small">${esc(d.hand.join(", "))}${d.why ? " · " + esc(d.why) : ""}</span></div></div>`
    : `<div class="sw ${d.by === "pilot" ? "s" : ""}">${d.pick.startsWith("(") ? '<span class="dot"></span>' : thumb(d.pick)}<div><b>Round ${d.turn}: ${d.pick.startsWith("(") ? "pass" : cardLink(d.pick)}</b>${d.engine !== d.pick ? ` <span class="tag theme">engine AI wanted ${esc(d.engine.replace(/[()]/g, ""))}</span>` : ""}${d.by !== "pilot" ? ' <span class="tag">engine fallback</span>' : ""}
        <span class="mute small">${d.why ? esc(d.why) + " · " : ""}options: ${esc(d.options.join(", "))}</span></div></div>`).join("");
}
function impactBlock(R) {
  const I = R.impact; if (!I || (!I.best.length && !I.worst.length)) return "";
  const row = (c, cls) => `<div class="sw ${cls}">${thumb(c.name)}<div><b>${cardLink(c.name)} <span class="mute small">${c.impact > 0 ? "+" : ""}${(c.impact * 100).toFixed(0)} pts vs the deck's typical card</span></b><span class="mute small">won ${pct(c.wr_cast)} of the ${c.cast} games it was cast in, ${pct(c.wr_not)} of the games it wasn't</span></div></div>`;
  return `<div class="grid g2" style="margin-bottom:1rem"><div class="card"><h2>Most impactful cards</h2>${I.best.slice(0, 5).map(c => row(c, "s")).join("") || '<p class="mute">Not enough games yet.</p>'}</div>
    <div class="card"><h2>Least impactful cards</h2>${I.worst.slice(0, 5).map(c => row(c, "w")).join("") || '<p class="mute">Not enough games yet.</p>'}</div></div>
    <p class="mute small" style="margin:-.4rem 0 1rem">Impact compares the deck's win rate in games where a card was played (cast, or put onto the battlefield some other way in engine games) against games where it wasn't, measured against the deck's typical card (almost every card looks good raw, because longer games mean more cards cast and more wins). A card needs at least 8 games on each side to be rated. Reactive cards such as board wipes tend to be cast when you're already behind, so they can rate worse than they deserve. It's a correlation from the game logs, so use it as a pointer, not a verdict.</p>`;
}
function planBlock(R) {
  const P = R.plan; if (!P) return "";
  const role = { win: "Win card", key: "Key piece", enabler: "Enabler" };
  const rows = P.cards.filter(c => c.role !== "enabler" || c.cast > 0);
  return `<div class="card" style="margin-bottom:1rem"><h2>Game plan</h2>
    <p class="small"><span class="mute">Your strategy:</span> ${esc(P.strategy)}</p>
    ${P.summary ? `<p class="small"><span class="mute">Read as:</span> ${esc(P.summary)}</p>` : ""}
    <p class="mute small">${P.source === "ai" ? "The linked AI picked out the plan's cards from your deck." : "Plan cards were picked by matching your wording against card names, types and text."}
      ${P.engine === "pilot" ? "The AI pilot was given this strategy and these plan cards for every decision." : P.engine === "forge" ? "Forge's AI pilot can't be given a strategy, so these numbers show how often the plan came together on its own." : "The fast model prioritised these cards: it casts them first, tutors for them, and treats win cards as finishers."}</p>
    <div class="scroll" style="max-height:340px"><table><thead><tr><th>Card</th><th>Role</th><th class="num">Games cast</th><th class="num">Avg round cast</th><th class="num">Win rate when cast</th></tr></thead><tbody>
    ${rows.map(c => `<tr><td>${cardLink(c.name)}</td><td><span class="tag ${c.role === "enabler" ? "" : "theme"}">${role[c.role]}</span></td><td class="num">${pct(c.cast_rate)}</td><td class="num">${c.avg_round ?? "–"}</td><td class="num">${c.cast ? pct(c.cast_wr) : "–"}</td></tr>`).join("")}
    </tbody></table></div></div>`;
}

function renderReport(r) {
  const R = r.report, sim = R.sim, st = R.stats;
  if (!sim) { app.innerHTML = `<div class="card"><h2>${esc(R.deck_name)}</h2><p>No games finished.</p>${R.notes.map(n => `<div class="note warn">${esc(n)}</div>`).join("")}</div>`; return; }
  const fair = 1 / sim.avg_pod_size, m = sim.metrics, col = sim.ci[0] > fair ? "var(--good)" : sim.ci[1] < fair ? "var(--bad)" : "var(--text)";
  const engLabel = { fast: "Fast statistical model", forge: "Forge rules engine", pilot: "AI pilot on Forge rules" };
  const top = R.impact && R.impact.most;
  const simCard = s => `<div class="kpi"><b>${pct(s.win_rate, 1)}</b><span>${engLabel[s.engine]} · ${s.games} games · 95% range ${pct(s.ci[0])}–${pct(s.ci[1])}</span></div>`;
  const opp = Object.values(sim.by_opponent).sort((a, b) => a.wins / a.games - b.wins / b.games);
  const lost = Object.entries(sim.lost_to), lostMax = Math.max(1, ...lost.map(x => x[1]));
  const kp = (v, label) => v == null ? "" : `<div class="kpi"><b>${v}</b><span>${label}</span></div>`;
  setIdentity(st.identity);
  app.innerHTML = banner(st.commanders[0], `<div class="crumbs"><a href="#results">Results</a> / ${esc(engLabel[sim.engine])}, ${sim.games} games${r.status === "cancelled" ? " (stopped early)" : ""}</div>
      <h1>${esc(R.deck_name)}</h1><div class="sub"><a href="#all=${encodeURIComponent(R.deck_id)}">Every run of this deck</a> &nbsp; <a href="#report=${encodeURIComponent(R.deck_id)}" id="pdfFromRun">Report (PDF)</a>${r.finished && r.created ? ` &nbsp; <span class="mute">Run took ${took(r.finished - r.created)}</span>` : ""}</div>
    ${R.learned_use && R.learned_use.some(x => x.answered) ? `<div class="note" style="margin:.6rem 0">Forge games used answers learned from AI-piloted games: ${R.learned_use.filter(x => x.answered).map(x => `${esc(x.deck)} ${x.answered.toLocaleString()} decisions (${x.left_to_forge.toLocaleString()} new situations left to Forge's AI)`).join("; ")}. No model was called.</div>` : ""}<div class="sub">${pips(st.identity)} ${esc(st.commanders.join(" and "))}${R.theme ? ", " + esc(R.theme.length > 48 ? R.theme.slice(0, 46) + "…" : R.theme) : ""}</div>`,
    `<div class="right"><div class="big" style="color:${col}">${pct(sim.win_rate, 1)}</div><div class="sub" style="font-size:.95rem">win rate; an even share is ${pct(fair)}<br>95% range ${pct(sim.ci[0])} to ${pct(sim.ci[1])}</div></div>`) + `
  <div class="card">
    <div class="kpis" style="margin-top:.9rem">
      ${Object.keys(R.sims).length > 1 ? ["forge", "pilot", "fast"].filter(k => R.sims[k]).map(k => simCard(R.sims[k])).join("") : ""}
      ${top ? `<div class="kpi"><b style="font-size:1rem">${cardLink(top.name)}</b><span>most impactful card this run</span></div>` : ""}
      ${kp(sim.avg_win_turn, "average round of its wins")}${kp(sim.avg_turns, "average game length (rounds)")}
      ${kp(pct(m.mull_rate), "games with a mulligan")}${kp(pct(m.screw_rate), "under 3 lands on its 4th turn")}
      ${m.color_screw_rate != null ? kp(pct(m.color_screw_rate), "games colour-screwed") + kp(pct(m.flood_rate), "games flooded") + kp(pct(m.mana_efficiency), "mana used, rounds 1–8") + kp(m.avg_commander_turn, "avg round commander first cast") : ""}
      ${sim.draws ? kp(sim.draws, "draws / timed out") : ""}
    </div>
    ${sim.games < 100 ? `<div class="note warn">Only ${sim.games} games: the win rate could plausibly be anywhere from ${pct(sim.ci[0])} to ${pct(sim.ci[1])}. Per-card and per-opponent numbers need a few hundred games to mean much.</div>` : ""}
    ${sim.engine === "fast" ? `<div class="note">The fast model scores cards by role and cost and knows nothing about specific synergies or combos, so treat this win rate as a rough read on speed and consistency. Run the Forge engine for games played with the real rules.</div>` : ""}
    ${R.notes.map(n => `<div class="note warn">${esc(n)}</div>`).join("")}
  </div>
  <div class="tabs" id="rTabs" style="margin-top:1rem"><button class="on" data-t="over">Overview</button><button data-t="recs">Recommendations</button><button data-t="match">Matchups</button><button data-t="stats">Deck stats</button><button data-t="cards">Card performance</button>${R.replays && R.replays.length ? '<button data-t="replay">Replays</button>' : ""}${(R.reviews && R.reviews.length) || (R.opp_reviews && R.opp_reviews.length) ? '<button data-t="reviews">Game reviews</button>' : ""}${R.pilot ? '<button data-t="pilot">AI pilot</button>' : ""}${R.ai || R.ai_error ? '<button data-t="ai">AI analysis</button>' : ""}</div>
  <div id="rBody"></div>`;
  const tabs = {
    over: () => impactBlock(R) + planBlock(R) + swList(R.insights) + `<div class="card" style="margin-top:1rem"><h2>Game length</h2><p class="mute small">Round in which each game ended. A round is one turn for every player: round 1 is everyone's first turn.</p>${histChart(sim.turn_hist)}</div>`,
    recs: () => {
      const c = R.combos;
      return `<div class="grid g2">
      <div class="card"><h2>Suggested cuts</h2>${R.pooled ? `<p class="mute small">Based on this deck's whole record: ${R.pooled.games.toLocaleString()} ${basisTxt(R.pooled)} across every run, this one included${basisWhy(R.pooled)}.</p>` : ""}${R.cuts.length ? R.cuts.map(x => `<div class="sw w"><span class="dot"></span>${thumb(x.name)}<div><b>${cardLink(x.name)} <span class="mute small">MV ${x.cmc}</span></b><span class="mute small">${esc(x.reasons.join("; "))}</span></div></div>`).join("") : '<p class="mute">No clear cuts found.</p>'}</div>
      <div class="card"><h2>Suggested additions</h2>${R.adds.length ? Object.entries(R.adds.reduce((a, x) => ((a[x.reason] = a[x.reason] || []).push(x), a), {})).map(([reason, xs]) => `<h3>${esc(reason)}</h3>` + xs.map(x =>
        `<div class="sw s"><span class="dot"></span>${thumb(x.name)}<div><b>${cardLink(x.name)} <span class="mute small">MV ${x.cmc}</span>${x.theme ? ' <span class="tag theme">theme</span>' : ""}</b><span class="mute small">${esc(x.type)}${x.note ? " · " + esc(x.note) : ""}${x.forge ? "" : " · not in Forge"}</span></div></div>`).join("")).join("") : '<p class="mute">No additions suggested.</p>'}</div></div>
      <div class="card" style="margin-top:1rem"><h2>Combos in the deck</h2>
        ${!c.checked ? '<p class="mute">Combo check was unavailable for this run (it needs internet access to Commander Spellbook).</p>' :
          (c.max_cards ? `<p>Your rule: no infinite combos of ${c.max_cards} cards or fewer. ${c.violations.length ? `<b style="color:var(--bad)">${c.violations.length} in the deck break it.</b>` : '<b style="color:var(--good)">Nothing in the deck breaks it.</b>'}</p>` : "") +
          (c.included.length ? c.included.map(v => comboHTML(v)).join("") : '<p class="mute">No known combos found in the deck.</p>')}
      </div>
      ${c.checked && c.almost.length ? `<div class="card" style="margin-top:1rem"><h2>One card away</h2>
        <p class="mute small">Combos the deck would have if it added the missing card. ${c.max_cards ? `Ones marked "breaks your rule" are kept out of the suggested additions.` : "Set a combo limit under Simulate to keep these out of the suggestions."}</p>
        ${c.almost.slice(0, 12).map(v => comboHTML(v, true)).join("")}</div>` : ""}`;
    },
    match: () => `<div class="grid g2"><div class="card"><h2>Win rate by opponent at the table</h2>${R.random_opponents ? `<p class="mute small">Opponents were drawn at random each game from ${R.random_opponents} decks${opp.length > 24 ? "; showing the 12 toughest and 12 easiest of the " + opp.length + " it met" : ""}.</p>` : ""}${(opp.length > 24 ? opp.slice(0, 12).concat(opp.slice(-12)) : opp).map(o => hbar(esc(o.name), o.wins / o.games, 1, pct(o.wins / o.games), o.wins / o.games >= fair ? "var(--good)" : "var(--bad)") + `<div class="mute small" style="margin:-.2rem 0 .4rem">${o.wins} wins in ${o.games} games</div>`).join("")}</div>
      <div class="card"><h2>Who won when it lost</h2>${lost.length ? lost.map(([n, v]) => hbar(esc(n), v, lostMax, v, "var(--info)")).join("") : '<p class="mute">It never lost.</p>'}
      ${m.first_player_wr != null ? `<p class="mute small" style="margin-top:.8rem">Going first: ${pct(m.first_player_wr)} win rate over ${m.first_player_games} games.</p>` : ""}</div></div>`,
    stats: () => statsBlock(st),
    cards: () => {
      const rows = Object.entries(sim.cards).map(([n, v]) => ({ name: n, ...v, delta: v.cast_wr == null ? null : v.cast_wr - sim.win_rate }));
      const { key, dir } = S.sort;
      rows.sort((a, b) => key === "name" ? dir * a.name.localeCompare(b.name) : dir * ((a[key] ?? -9) - (b[key] ?? -9)));
      const th = (k, label, num = true) => `<th class="sort ${num ? "num" : ""}" data-k="${k}">${label}${key === k ? (dir < 0 ? " ▾" : " ▴") : ""}</th>`;
      return `<div class="card"><h2>Card performance</h2><p class="mute small">Win rate in games where the card was cast, against the deck's overall ${pct(sim.win_rate, 1)}. This is correlation: cards cast late show up more in long games. ${sim.engine !== "fast" ? "From the Forge game logs." : "From the fast model, which sees only each card's role and cost."}</p>
        <div class="scroll"><table><thead><tr>${th("name", "Card", false)}${th("cast", "Games cast")}${th("cast_wr", "Win rate when cast")}${th("delta", "vs overall")}${sim.engine === "fast" ? th("seen", "Games drawn") + th("stuck_rate", "Left in hand") : ""}</tr></thead><tbody>
        ${rows.map(c => `<tr><td>${cardLink(c.name)}</td><td class="num">${c.cast}</td><td class="num">${pct(c.cast_wr)}</td><td class="num" style="color:${c.delta == null ? "" : c.delta > 0.03 ? "var(--good)" : c.delta < -0.03 ? "var(--bad)" : ""}">${c.delta == null ? "–" : (c.delta > 0 ? "+" : "") + (c.delta * 100).toFixed(0)}</td>${sim.engine === "fast" ? `<td class="num">${c.seen}</td><td class="num">${pct(c.stuck_rate)}</td>` : ""}</tr>`).join("")}
        </tbody></table></div></div>`;
    },
    replay: () => `<div class="card"><h2>Game replays</h2><p class="mute small">The first ${R.replays.length} games of this run, saved move by move. ${R.replays.some(x => x.engine !== "fast") ? "Forge games are rebuilt from the engine's game log. The feed shows casts, triggered and activated abilities, attacks and blocks. The battlefield shows permanents each player cast, plus tokens and creatures that were cheated in or taken once they do something (attack, block, trigger or die); it is still approximate." : "Fast-model games show what the model played; it has no real rules."}</p>
      <div id="rpList">${R.replays.map(x => `<button class="sm ${x.won ? "won" : ""}" data-rp="${x.n}">Game ${x.n + 1} · ${x.engine === "forge" ? "Forge" : x.engine === "pilot" ? "AI pilot" : "Fast"} · ${x.won ? "Won" : x.winner ? "Lost" : "Draw"} · ${x.rounds} rounds</button>`).join(" ")}</div></div><div id="rpBody" style="margin-top:1rem"></div>`,
    reviews: () => `<p class="mute small">After each game the linked AI reads the move log and looks for mistakes. Forge enforces the rules, so illegal plays can't happen; "rules flags" are places the reviewer thinks the engine may have mishandled a card. The reviewer can be wrong: treat these as suggestions.${R.pilot ? " Lessons from these reviews were saved to the pilot's notes." : " In these games Forge's own AI was the pilot and hands aren't in the log, so the reviewer can't tell a missed play from a card that was never drawn."}</p>` +
      R.reviews.map(v => `<div class="card" style="margin-bottom:1rem"><div class="row"><h2 class="grow" style="margin:0">Game ${v.game} · ${v.won ? "won" : "lost"} in round ${v.rounds}</h2>${v.replay != null ? `<button class="sm" data-goreplay="${v.replay}">Watch replay</button>` : ""}</div>
        ${v.error ? `<div class="note err">Review failed: ${esc(v.error)}</div>` : `<p>${esc(v.summary)}</p>
        ${v.mistakes.length ? "<h3>Mistakes</h3>" + v.mistakes.map(m => `<div class="sw w"><span class="dot"></span><div><b>${m.round != null ? "Round " + esc(m.round) + ": " : ""}${esc(m.what)}</b><span class="mute small">Better: ${esc(m.better)}</span></div></div>`).join("") : '<p class="mute small">No clear mistakes found.</p>'}
        ${v.rules_flags.length ? "<h3>Rules flags</h3>" + v.rules_flags.map(x => `<div class="note warn">${esc(x)}</div>`).join("") : ""}
        ${v.lessons_deck.length || v.lessons_general.length ? "<h3>Lessons</h3><ul class='small'>" + v.lessons_deck.concat(v.lessons_general).map(x => `<li>${esc(x)}</li>`).join("") + "</ul>" : ""}`}</div>`).join("") +
      ((R.opp_reviews || []).length ? `<h2 style="margin:1.2rem 0 .6rem">Your other decks at the table</h2><p class="mute small">They were AI-piloted with their own strategy and lessons, and each game was reviewed from their seat. The lessons were saved to their files.</p>` +
        R.opp_reviews.map(v => `<div class="card" style="margin-bottom:1rem"><div class="row"><h2 class="grow" style="margin:0"><a href="#all=${encodeURIComponent(v.deck_id)}">${esc(v.deck)}</a> · game ${v.game} · ${v.won ? "won" : "lost"}</h2>${v.replay != null ? `<button class="sm" data-goreplay="${v.replay}">Watch replay</button>` : ""}</div>
          ${v.error ? `<div class="note err">Review failed: ${esc(v.error)}</div>` : `<p>${esc(v.summary)}</p>${(v.mistakes || []).map(m => `<div class="sw w"><span class="dot"></span><div><b>${m.round != null ? "Round " + esc(m.round) + ": " : ""}${esc(m.what)}</b><span class="mute small">Better: ${esc(m.better)}</span></div></div>`).join("")}
          ${(v.lessons_deck || []).length ? "<h3>Lessons</h3><ul class='small'>" + v.lessons_deck.map(x => `<li>${esc(x)}</li>`).join("") + "</ul>" : ""}`}</div>`).join("") : ""),
    pilot: () => { const P = R.pilot; return `<div class="card"><h2>AI pilot <span class="mute small">${esc(P.model)}</span></h2>
        <div class="kpis"><div class="kpi"><b>${P.decisions}</b><span>decisions asked</span></div><div class="kpi"><b>${P.overrides}</b><span>times it chose differently from Forge's AI</span></div>
        <div class="kpi"><b>${P.fallbacks}</b><span>times the model failed and Forge's AI decided</span></div><div class="kpi"><b>${P.avg_seconds ?? "–"} s</b><span>average per decision</span></div></div>
        <p class="mute small" style="margin-top:.7rem">The pilot decides mulligans, plays in any phase, single targets, sacrifices, attacks, blocks and loops; Forge's AI proposes first, and handles land drops and payments.</p>
        ${(R.opp_pilots || []).length ? `<p class="small">Your other decks at the table were AI-piloted too, each from its own strategy and lessons: ${R.opp_pilots.map(o => `${esc(o.deck)} (${o.decisions} decisions, ${o.overrides} against Forge's AI)`).join("; ")}.</p>` : ""}</div>
      <div class="grid g2" style="margin-top:1rem"><div class="card"><h2>This deck's lessons</h2><p class="mute small">The "Lessons learned" section of the deck's agent file. The pilot reads these before every game. Edit freely.</p><textarea id="nDeck" style="min-height:260px">${esc(P.notes.deck || "")}</textarea><div class="row" style="margin-top:.5rem"><button class="sm" id="saveNDeck">Save</button></div></div>
      <div class="card"><h2>General pilot notes (soul.md)</h2><p class="mute small">Lessons that apply to every deck.</p><textarea id="nSoul" style="min-height:260px">${esc(P.notes.soul || "")}</textarea><div class="row" style="margin-top:.5rem"><button class="sm" id="saveNSoul">Save</button></div></div></div>`; },
    ai: () => `<div class="card"><h2>AI analysis ${R.ai_model ? `<span class="mute small">${esc(R.ai_model)}</span>` : ""}</h2>${R.pooled ? `<p class="mute small">Written from the deck's whole record (${R.pooled.games.toLocaleString()} games across every run) plus this run.</p>` : ""}${R.ai ? `<div class="md">${md(R.ai)}</div>` : `<div class="note err">The AI call failed: ${esc(R.ai_error)}</div>`}</div>`,
  };
  let cur = "over";
  const refreshIgn = async () => { r.ignored = (await api("/api/ignored?deck=" + encodeURIComponent(R.deck_id))).ignored; show(); };
  const show = () => { $("#rBody").innerHTML = tabs[cur]() + (cur === "recs" ? ignoredBlock(r.ignored) : "");
    if (cur === "recs") { decorateRecs($("#rBody"), R.deck_id, r.ignored, refreshIgn); bindIgnored($("#rBody"), R.deck_id, refreshIgn); } };
  $("#rTabs").onclick = e => { if (e.target.dataset.t) { cur = e.target.dataset.t; $$("#rTabs button").forEach(b => b.classList.toggle("on", b === e.target)); show(); } };
  $("#rBody").onclick = async e => { if (e.target.dataset.rp != null) return openReplay(r.id, +e.target.dataset.rp);
    if (e.target.dataset.goreplay != null) { cur = "replay"; $$("#rTabs button").forEach(b => b.classList.toggle("on", b.dataset.t === "replay")); show(); return openReplay(r.id, +e.target.dataset.goreplay); }
    if (e.target.id === "saveNDeck") { await api("/api/pilot/notes", { method: "PUT", body: { deck: R.deck_id, text: $("#nDeck").value } }); return toast("Deck notes saved."); }
    if (e.target.id === "saveNSoul") { await api("/api/pilot/notes", { method: "PUT", body: { text: $("#nSoul").value } }); return toast("General notes saved."); } const k = e.target.dataset.k; if (k) { S.sort = { key: k, dir: S.sort.key === k ? -S.sort.dir : (k === "name" ? 1 : -1) }; show(); } };
  show();
}

/* ------------------------------------------------------------------ compiled deck results */
views.all = async id => {
  await loadBase();
  let eng = S.cEng || "pilot"; const role = S.cRole || "all";
  if (S.cVerDeck !== id) { S.cVer = "current"; S.cVerDeck = id; }
  const ver = S.cVer || "current";
  const get = e => api(`/api/compiled?id=${encodeURIComponent(id)}&engines=${e}&role=${role}&ver=${ver}`);
  let d = await get(eng);
  if (!d.games && d.available.length) { eng = ENG_ORDER.find(k => d.available.includes(k)) || "all"; d = await get(eng); }   // no AI-piloted games yet: open on the next best engine
  setIdentity(d.identity);
  const el = { forge: "Forge engine", pilot: "AI pilot", fast: "Fast model" };
  const filters = [["pilot", "AI piloted"], ["forge", "Forge engine"], ["fast", "Fast model"], ["all", "Everything"]]
    .filter(([k]) => k === "all" || k === eng ? true : d.available.includes(k));
  const fair = d.avg_pod_size ? 1 / d.avg_pod_size : .25, m = d.metrics || {};
  const col = !d.games ? "var(--mute)" : d.ci[0] > fair ? "var(--good)" : d.ci[1] < fair ? "var(--bad)" : "var(--text)";
  const kp = (v, label) => v == null ? "" : `<div class="kpi"><b>${v}</b><span>${label}</span></div>`;
  const opp = d.by_opponent, lost = Object.entries(d.lost_to), lostMax = Math.max(1, ...lost.map(x => x[1]));
  const roleSel = `<select id="cRole" style="width:auto"><option value="all">Tested deck and as an opponent</option><option value="hero">Only as the tested deck</option><option value="opp">Only as an opponent</option></select>`;
  const heroDetail = role !== "opp" && d.runs.length;
  const L = d.latest;
  const tabList = [["over", "Overview"], ["recs", "Recommendations"], ["match", "Matchups"], ["stats", "Deck stats"], ["cards", "Card performance"]]
    .concat(d.replays.length ? [["replay", "Replays"]] : [], d.reviews.length ? [["reviews", "Game reviews"]] : [], d.pilot ? [["pilot", "AI pilot"]] : [], L && (L.ai || L.ai_error) ? [["ai", "AI analysis"]] : []);
  let cur = tabList.some(t => t[0] === S.cTab) ? S.cTab : "over";
  const engSelect = `<select id="cEng" style="width:auto">${filters.map(([k, label]) => `<option value="${k}">${label}${d.per_engine[k] ? ` (${d.per_engine[k].games} games)` : ""}</option>`).join("")}</select>`;
  app.innerHTML = banner(d.commanders[0], `<div class="crumbs"><a href="#dresults">Deck results</a> / every run of this deck</div><h1>${esc(d.name)}</h1>
      <div class="sub">${pips(d.identity)} ${esc(d.commanders.join(" and "))}</div>`,
    d.games ? `<div class="right"><div class="big" style="color:${col}">${pct(d.win_rate, 1)}</div><div class="sub" style="font-size:.95rem">${d.wins} wins in ${d.games} games<br>95% range ${pct(d.ci[0])} to ${pct(d.ci[1])}; an even share is ${pct(fair)}</div></div>` : "") + `
  <div class="row" style="align-items:flex-end;margin-bottom:1rem"><div class="grow mute small">Showing every run of this deck. Filter by engine or by the seat it played:</div>${(d.versions || []).length > 1 ? `<select id="cVer" style="width:auto" title="Which decklist version's results to show">${d.versions.map((v, i) => `<option value="${i === 0 ? "current" : v.n}">v${v.n}${i === 0 ? " (current list)" : ""}</option>`).join("")}<option value="all">All versions together</option></select>` : ""}${engSelect}${roleSel}<a href="#report=${encodeURIComponent(id)}"><button type="button" class="primary">Report (PDF)</button></a></div>
  ${!d.games ? `<div class="card"><p>No games recorded for this deck with these filters. <a href="#simulate">Set up a run</a>.</p></div>` : `
  <div class="card"><div class="kpis">
      ${Object.entries(d.per_engine).map(([k, v]) => `<div class="kpi"><b>${pct(v.games ? v.wins / v.games : null, 1)}</b><span>${el[k] || k}: ${v.wins} of ${v.games} games, ${v.runs} run${v.runs === 1 ? "" : "s"}</span></div>`).join("")}
      ${d.by_role.hero.games && d.by_role.opp.games ? kp(pct(d.by_role.hero.wins / d.by_role.hero.games, 1), `as the tested deck: ${d.by_role.hero.games} games`) + kp(pct(d.by_role.opp.wins / d.by_role.opp.games, 1), `as an opponent: ${d.by_role.opp.games} games`) : ""}
      ${kp(d.runs_hero + d.runs_opp, `runs in total (${d.runs_hero} tested, ${d.runs_opp} as opponent)`)}
      ${d.impact && d.impact.most ? `<div class="kpi"><b style="font-size:1rem">${cardLink(d.impact.most.name)}</b><span>most impactful card across these runs</span></div>` : ""}
      ${kp(d.avg_win_turn, "average round of its wins")}${kp(d.avg_turns, "average game length (rounds)")}
      ${kp(m.mull_rate != null ? pct(m.mull_rate) : null, "games with a mulligan")}${kp(m.screw_rate != null ? pct(m.screw_rate) : null, "under 3 lands on its 4th turn")}
      ${kp(m.color_screw_rate != null ? pct(m.color_screw_rate) : null, "games colour-screwed (fast model)")}${kp(m.flood_rate != null ? pct(m.flood_rate) : null, "games flooded (fast model)")}${kp(m.mana_efficiency != null ? pct(m.mana_efficiency) : null, "mana used, rounds 1–8 (fast model)")}${kp(m.avg_commander_turn, "avg round commander first cast")}
      ${d.draws ? kp(d.draws, "draws / timed out") : ""}
    </div>
    ${d.games < 100 ? `<div class="note warn">Only ${d.games} games so far: the win rate could plausibly be anywhere from ${pct(d.ci[0])} to ${pct(d.ci[1])}.</div>` : ""}
  </div>`}
  <div class="tabs" id="aTabs" style="margin-top:1rem">${tabList.map(([k, label]) => `<button data-t="${k}" class="${k === cur ? "on" : ""}">${label}</button>`).join("")}</div>
  <div id="aBody"></div>
  <div class="card" style="margin-top:1.2rem"><h2>Clear this deck's data</h2>
    <p class="small mute">Removes the runs this deck took part in, as the tested deck or in another seat, for one kind of run or all of them. The same games are removed from every other deck that played in them, so no deck keeps half a game. Lessons, strategy, scan and decklist are kept. You will be shown what goes and asked to type "delete".</p>
    <div class="row" id="clearDeck" style="flex-wrap:wrap;gap:.4rem">${clearButtons(d.available)}</div></div>`;
  $$("#clearDeck [data-clear]").forEach(b => b.onclick = async () => { if (await clearData(id, d.name, b.dataset.clear)) { S.cEng = null; route(); } });
  const PB = L && L.pooled;
  const poolTxt = PB ? `Strengths, weaknesses and cuts are worked out from this deck's whole record: ${PB.games.toLocaleString()} ${basisTxt(PB)}${basisWhy(PB)}, ${PB.rated_cards} cards with enough games to rate. They update with every run.` : "";
  const recNote = !L ? "" : L.run ? `<p class="mute small">${poolTxt} Additions and the combo check depend on the list, not on results, and come from the newest run that tested the deck (<a href="#run=${L.run}">${new Date(L.created * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</a>).</p>`
    : `<p class="mute small">${poolTxt || "This deck has no games yet, so these come from reading the list."} It has never been the tested deck: run it as one to get suggested additions and a combo check.</p>`;
  const aiNote = L && L.run ? `<p class="mute small">${L.ai_pooled ? "Written from the deck's whole record as it stood" : "Written from one run only (before analyses pooled every run)"} on <a href="#run=${L.run}">${new Date(L.created * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</a>. The next run rewrites it.</p>` : "";
  const tabs = {
    over: () => (d.games ? impactBlock({ impact: d.impact }) : "") + (L && L.plan ? planBlock({ plan: L.plan }) : "") + (PB ? `<p class="mute small" style="margin:0 0 .6rem">Strengths and weaknesses below are worked out from all ${PB.games.toLocaleString()} ${basisTxt(PB)} in this deck's record.</p>` : "") + (L && L.insights ? swList(L.insights) : "") + `
      <div class="grid g2" style="margin-top:1rem">
        ${heroDetail ? `<div class="card"><h2>Runs as the tested deck</h2><div class="scroll" style="max-height:340px"><table><thead><tr><th>When</th><th>Engine</th><th class="num">Games</th><th class="num">Win rate</th><th class="num">Run took</th><th></th></tr></thead><tbody>
          ${d.runs.map(r => r.engines.map(e => `<tr><td><a href="#run=${r.id}">${new Date(r.created * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</a></td><td>${el[e.engine] || e.engine}${r.random_opponents ? ' <span class="tag">random opponents</span>' : ""}</td><td class="num">${e.games}</td><td class="num">${pct(e.win_rate, 1)}</td><td class="num">${took(r.secs)}</td><td class="right"><a href="#run=${r.id}">Open</a></td></tr>`).join("")).join("")}
          </tbody></table></div></div>
        <div class="card"><h2>Game length</h2><p class="mute small">Round in which each game ended, all runs together. A round is one turn for every player.</p>${Object.keys(d.turn_hist).length ? histChart(d.turn_hist) : '<p class="mute">No round data for this filter.</p>'}</div>` : ""}
      </div>
      <p class="mute small" style="margin-top:.7rem">Every number on this page is added up from the same saved runs. Win rates and card numbers cover every game the deck has sat in under the filters above; matchups, game length, hand numbers, replays and reviews come from the runs where it was the deck under test. Deleting a run under Results removes it from here. If the list changed between runs, the versions are mixed together.</p>
      <div style="margin-top:1rem">${agentCard(d.agent, id, true)}</div>`,
    recs: () => {
      if (!L && d.deckcheck) return deckcheckBlock(d.deckcheck, { analysis: true, open: true });
      if (!L) return '<div class="card"><p class="mute">No recommendations yet. Run this deck as the tested deck.</p></div>';
      const c = L.combos, cuts = L.cuts || [], adds = L.adds || [];
      return recNote + (d.scan ? `<div style="margin-bottom:1rem">${scanBlock(d.scan)}</div>` : "") + (d.deckcheck ? `<div style="margin-bottom:1rem">${deckcheckBlock(d.deckcheck, { analysis: true })}</div>` : "") + `<div class="grid g2">
      <div class="card"><h2>Suggested cuts</h2>${cuts.length ? cuts.map(x => `<div class="sw w"><span class="dot"></span>${thumb(x.name)}<div><b>${cardLink(x.name)} <span class="mute small">MV ${x.cmc}</span></b><span class="mute small">${esc(x.reasons.join("; "))}</span></div></div>`).join("") : '<p class="mute">No clear cuts found.</p>'}</div>
      <div class="card"><h2>Suggested additions</h2>${adds.length ? Object.entries(adds.reduce((a, x) => ((a[x.reason] = a[x.reason] || []).push(x), a), {})).map(([reason, xs]) => `<h3>${esc(reason)}</h3>` + xs.map(x =>
        `<div class="sw s"><span class="dot"></span>${thumb(x.name)}<div><b>${cardLink(x.name)} <span class="mute small">MV ${x.cmc}</span>${x.theme ? ' <span class="tag theme">theme</span>' : ""}</b><span class="mute small">${esc(x.type)}${x.note ? " · " + esc(x.note) : ""}${x.forge ? "" : " · not in Forge"}</span></div></div>`).join("")).join("") : `<p class="mute">${L.run ? "No additions suggested." : "Run it as the tested deck to get additions."}</p>`}</div></div>
      ${c ? `<div class="card" style="margin-top:1rem"><h2>Combos in the deck</h2>
        ${!c.checked ? '<p class="mute">Combo check was unavailable for that run (it needs internet access to Commander Spellbook).</p>' :
          (c.max_cards ? `<p>Your rule: no infinite combos of ${c.max_cards} cards or fewer. ${c.violations.length ? `<b style="color:var(--bad)">${c.violations.length} in the deck break it.</b>` : '<b style="color:var(--good)">Nothing in the deck breaks it.</b>'}</p>` : "") +
          (c.included.length ? c.included.map(v => comboHTML(v)).join("") : '<p class="mute">No known combos found in the deck.</p>')}</div>
      ${c.checked && c.almost.length ? `<div class="card" style="margin-top:1rem"><h2>One card away</h2><p class="mute small">Combos the deck would have if it added the missing card.</p>${c.almost.slice(0, 12).map(v => comboHTML(v, true)).join("")}</div>` : ""}` : ""}`;
    },
    match: () => !heroDetail ? '<div class="card"><p class="mute">Matchups are recorded for runs where this deck was the one under test. None under these filters.</p></div>' : `<div class="grid g2">
      <div class="card"><h2>Win rate by opponent at the table</h2>${opp.length > 24 ? `<p class="mute small">Showing the 12 toughest and 12 easiest of the ${opp.length} opponents it has met.</p>` : ""}
        ${(opp.length > 24 ? opp.slice(0, 12).concat(opp.slice(-12)) : opp).map(o => hbar(esc(o.name), o.wins / o.games, 1, pct(o.wins / o.games), o.wins / o.games >= fair ? "var(--good)" : "var(--bad)") + `<div class="mute small" style="margin:-.2rem 0 .4rem">${o.wins} wins in ${o.games} games</div>`).join("") || '<p class="mute">No opponent data.</p>'}</div>
      <div class="card"><h2>Who won when it lost</h2>${lost.length ? lost.map(([n, v]) => hbar(esc(n), v, lostMax, v, "var(--info)")).join("") : '<p class="mute">It never lost.</p>'}</div></div>`,
    stats: () => d.stats ? (d.bracket ? `<div class="card" style="margin-bottom:1rem"><h2>Bracket estimate</h2><div class="kpis">${bracketChip(d.bracket)}${d.deckcheck && d.deckcheck.bracket ? `<div class="kpi"><b>${d.deckcheck.bracket}</b><span>DeckCheck's bracket</span></div>` : ""}</div><ul class="small" style="margin:.6rem 0 0">${d.bracket.reasons.map(r => `<li>${esc(r)}</li>`).join("")}</ul></div>` : "") + statsBlock(d.stats) + oddsCalc(d.stats) : '<div class="card"><p class="mute">The decklist is no longer saved, so there are no deck stats.</p></div>',
    cards: () => {
      const rows = d.cards.slice(); const { key, dir } = S.csort || (S.csort = { key: "impact", dir: -1 });
      rows.sort((x, y) => key === "name" ? dir * x.name.localeCompare(y.name) : dir * ((x[key] ?? -9) - (y[key] ?? -9)));
      const th = (k, label, num = true) => `<th class="sort ${num ? "num" : ""}" data-k="${k}">${label}${key === k ? (dir < 0 ? " ▾" : " ▴") : ""}</th>`;
      return `<div class="card"><h2>Card performance</h2><p class="mute small">Every game this deck has sat in under the filters above. "Played" means cast, or put onto the battlefield another way in engine games. Impact is measured against the deck's typical card and needs 8 games on each side. It is correlation from the game logs. Cards tagged <span class="tag">early</span> are cheap and cast in most games, win or lose, so their numbers look worse than the cards are; cards tagged <span class="tag">late</span> are only cast in games that went long, so theirs look better. Neither is used for or against a card in the recommendations.</p>
        <div class="scroll"><table><thead><tr>${th("name", "Card", false)}${th("impact", "Impact (pts)")}${th("cast", "Games played")}${th("cast_rate", "Played in")}${th("wr_cast", "Win rate when played")}${th("avg_round", "Avg round")}</tr></thead><tbody>
        ${rows.map(c => `<tr><td>${cardLink(c.name)}${c.bias ? ` <span class="tag" title="${c.bias === "early" ? "Cheap or cast in most games: the number understates it" : "Only cast in long games: the number overstates it"}">${c.bias}</span>` : ""}</td><td class="num">${impactCell(c.impact)}</td><td class="num">${c.cast}</td><td class="num">${pct(c.cast_rate)}</td><td class="num">${pct(c.wr_cast)}</td><td class="num">${c.avg_round ?? "–"}</td></tr>`).join("") || '<tr><td colspan="6" class="mute">No games yet.</td></tr>'}</tbody></table></div></div>`;
    },
    replay: () => `<div class="card"><h2>Game replays</h2><p class="mute small">Saved games from every run that tested this deck, newest run first. Engine games are rebuilt from the game log: the feed shows casts, triggered and activated abilities, attacks and blocks, and the battlefield is approximate.</p>
      <div id="rpList">${d.replays.map(x => `<button class="sm ${x.won ? "won" : ""}" data-run="${x.run}" data-rp="${x.n}" title="${new Date((x.created || 0) * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}">${new Date((x.created || 0) * 1000).toLocaleDateString([], { month: "short", day: "numeric" })} · game ${x.n + 1} · ${x.engine === "forge" ? "Forge" : x.engine === "pilot" ? "AI pilot" : "Fast"} · ${x.won ? "Won" : x.winner ? "Lost" : "Draw"} · ${x.rounds} rounds</button>`).join(" ")}</div></div><div id="rpBody" style="margin-top:1rem"></div>`,
    reviews: () => `<p class="mute small">After each game the linked AI reads the move log and looks for mistakes. Forge enforces the rules, so "rules flags" are places the reviewer thinks the engine may have mishandled a card. The reviewer can be wrong.</p>` +
      (d.mistakes.length ? `<div class="card" style="margin-bottom:1rem"><h2>Mistakes the reviews keep finding</h2>${d.mistakes.map(x => `<div class="sw w"><span class="dot"></span><div><b>${esc(x.what)}</b><span class="mute small">Better: ${esc(x.better)} <a href="#run=${x.run}">(${el[x.engine] || x.engine}, game ${x.game})</a></span></div></div>`).join("")}</div>` : "") +
      d.reviews.map(v => `<div class="card" style="margin-bottom:1rem"><div class="row"><h2 class="grow" style="margin:0">${new Date((v.created || 0) * 1000).toLocaleDateString([], { month: "short", day: "numeric" })}, game ${v.game} · ${v.won ? "won" : "lost"} in round ${v.rounds}${v.as_opponent ? ' <span class="tag">as an opponent</span>' : ""}</h2>${v.replay != null ? `<button class="sm" data-run="${v.run}" data-goreplay="${v.replay}">Watch replay</button>` : ""}<a href="#run=${v.run}" class="small">Open run</a></div>
        ${v.error ? `<div class="note err">Review failed: ${esc(v.error)}</div>` : `<p>${esc(v.summary)}</p>
        ${(v.mistakes || []).length ? "<h3>Mistakes</h3>" + v.mistakes.map(x => `<div class="sw w"><span class="dot"></span><div><b>${x.round != null ? "Round " + esc(x.round) + ": " : ""}${esc(x.what)}</b><span class="mute small">Better: ${esc(x.better)}</span></div></div>`).join("") : '<p class="mute small">No clear mistakes found.</p>'}
        ${(v.rules_flags || []).length ? "<h3>Rules flags</h3>" + v.rules_flags.map(x => `<div class="note warn">${esc(x)}</div>`).join("") : ""}
        ${(v.lessons_deck || []).length || (v.lessons_general || []).length ? "<h3>Lessons</h3><ul class='small'>" + (v.lessons_deck || []).concat(v.lessons_general || []).map(x => `<li>${esc(x)}</li>`).join("") + "</ul>" : ""}`}</div>`).join(""),
    pilot: () => { const P = d.pilot; return `<div class="card"><h2>AI pilot <span class="mute small">${esc(P.model)}</span></h2>
        <div class="kpis"><div class="kpi"><b>${P.runs}</b><span>AI-pilot runs</span></div><div class="kpi"><b>${P.decisions}</b><span>decisions asked</span></div><div class="kpi"><b>${P.overrides}</b><span>times it chose differently from Forge's AI</span></div>
        <div class="kpi"><b>${P.fallbacks}</b><span>times the model failed and Forge's AI decided</span></div><div class="kpi"><b>${P.avg_seconds ?? "–"} s</b><span>average per decision</span></div>
        <div class="kpi"><b>${(P.from_table || 0).toLocaleString()}</b><span>answered from what it has learned, without asking</span></div></div>
        <p class="mute small" style="margin-top:.7rem">The pilot decides mulligans, plays in any phase, single targets, sacrifices, attacks, blocks and loops; Forge's AI proposes first, and handles land drops and payments.</p></div>
      ${P.learned ? `<div class="card" style="margin-top:1rem"><h2>Learned answers</h2>
        ${P.learned.on ? `<p class="small">When the model has answered the exact same situation the same way ${P.learned.min_repeats} times, later games reuse that answer instead of asking. Anything new still goes to the model.</p>
        <div class="kpis"><div class="kpi"><b>${P.learned.situations.toLocaleString()}</b><span>situations seen</span></div><div class="kpi"><b>${P.learned.ready.toLocaleString()}</b><span>now answered without asking</span></div>
          <div class="kpi"><b>${P.learned.hits.toLocaleString()}</b><span>decisions answered that way</span></div><div class="kpi"><b>${P.learned.asks.toLocaleString()}</b><span>decisions put to the model</span></div>
          <div class="kpi"><b>${P.learned.audits ? pct(P.learned.audit_agree / P.learned.audits, 0) : "–"}</b><span>spot checks where the model agreed (${P.learned.audits})</span></div></div>
        <p class="small" style="margin-top:.6rem">Forge-engine runs use these answers too, with no model: a known situation is answered from this table and anything else is left to Forge's own AI.</p>
        <p class="mute small" style="margin-top:.6rem">A situation is the same only if the phase, your hand, board and mana, every opponent's board, the stack and the options all match. The table starts again whenever this deck's list or strategy changes. One answer in twenty is still put to the model as a spot check.</p>
        <button class="sm ghost danger" id="forgetPol">Forget learned answers</button>` : `<p class="small mute">Switched off in Settings.</p>`}</div>` : ""}
      <div class="card" style="margin-top:1rem"><h2>This deck's lessons</h2><p class="mute small">The pilot reads these before every game. Edit them on the <a href="#deck=${encodeURIComponent(id)}">deck page</a>.</p><div class="md small">${md((d.agent && d.agent.lessons) || "Nothing yet.")}</div></div>`; },
    ai: () => `<div class="card"><h2>AI analysis ${L.ai_model ? `<span class="mute small">${esc(L.ai_model)}</span>` : ""}</h2>${aiNote}${L.ai ? `<div class="md">${md(L.ai)}</div>` : `<div class="note err">The AI call failed: ${esc(L.ai_error)}</div>`}</div>`,
  };
  const refreshIgn = async () => { d.ignored = (await api("/api/ignored?deck=" + encodeURIComponent(id))).ignored; show(); };
  const show = () => { $("#aBody").innerHTML = tabs[cur]() + (cur === "recs" ? ignoredBlock(d.ignored) : ""); bindOdds();
    if (cur === "recs") { decorateRecs($("#aBody"), id, d.ignored, refreshIgn); bindIgnored($("#aBody"), id, refreshIgn); }
    if (cur === "pilot" && $("#forgetPol")) $("#forgetPol").onclick = async () => {
      if (!confirm("Forget every learned answer for this deck? The pilot will ask the model about everything again.")) return;
      await api("/api/policy?deck=" + encodeURIComponent(id), { method: "DELETE" }); toast("Forgotten."); route(); }; };
  $("#aTabs").onclick = e => { if (e.target.dataset.t) { stopReplay(); cur = S.cTab = e.target.dataset.t; $$("#aTabs button").forEach(x => x.classList.toggle("on", x === e.target)); show(); } };
  const markRp = (run, n) => $$("#rpList button").forEach(x => x.classList.toggle("on", x.dataset.run === run && +x.dataset.rp === n));
  $("#aBody").onclick = async e => {
    const t = e.target;
    if (t.dataset.rp != null) { await openReplay(t.dataset.run, +t.dataset.rp); return markRp(t.dataset.run, +t.dataset.rp); }
    if (t.dataset.goreplay != null) { cur = S.cTab = "replay"; $$("#aTabs button").forEach(x => x.classList.toggle("on", x.dataset.t === "replay")); show(); await openReplay(t.dataset.run, +t.dataset.goreplay); return markRp(t.dataset.run, +t.dataset.goreplay); }
    const k = t.dataset.k; if (k) { S.csort = { key: k, dir: S.csort.key === k ? -S.csort.dir : (k === "name" ? 1 : -1) }; show(); }
  };
  show();
  $("#cRole").value = role; $("#cEng").value = eng;
  $("#cRole").onchange = e => { S.cRole = e.target.value; route(); };
  $("#cEng").onchange = e => { S.cEng = e.target.value; route(); };
  if ($("#cVer")) { $("#cVer").value = ver; $("#cVer").onchange = e => { S.cVer = e.target.value; route(); }; }
};
views.hdeck = views.all;      // old links land on the same page

/* ------------------------------------------------------------------ printable deck report (Save as PDF) */
const GLOSSARY = [
  ["Win rate", "Share of games the deck won. In a four-player game an even share is 25%, so 30% is good and 20% is below par."],
  ["95% range", "With this many games, the true win rate is very likely somewhere in this range. Few games give a wide range; hundreds give a narrow one."],
  ["Round", "One turn for every player. Round 1 is everyone's first turn. Game length and \"average round\" figures count rounds."],
  ["Forge engine", "Full games played by Forge, an open-source Magic rules engine. The full rules are enforced and Forge's built-in AI plays every seat. Its AI plays some decks poorly, so these count as their own thing, below AI-piloted games."],
  ["AI piloted", "The closest thing here to a real game, and what pages open on. Forge still runs the rules, but your linked AI model decides for your deck: mulligans and which spell or ability to play. Forge's AI handles land drops, targets, combat and the other seats."],
  ["Fast model", "A statistical shortcut, not real Magic. Each card is reduced to its role, cost, colours and power. Good for consistency numbers (lands, colours, curve); rough for win rates."],
  ["Tested deck / opponent", "The tested deck is the one a run was set up to study. Every other deck at the table is an opponent. A deck's record can include games in both roles."],
  ["Random opponents", "Each game drew its opponents afresh from every precon and every other saved deck."],
  ["Impact (pts)", "How much more the deck won in games where the card was cast than in games where it wasn't, compared with the deck's typical card, in percentage points. +10 means ten points better than typical. It is a correlation from game logs, not proof, and a card needs 8 games on each side to be rated."],
  ["Games played / played in", "How many games the card was cast in or put onto the battlefield another way (for example flipped from an Egg), and that as a share of all games."],
  ["Win rate when played", "The deck's win rate in just the games where that card was cast or put onto the battlefield."],
  ["Avg round", "The average round in which the card was first cast."],
  ["Mulligan", "Throwing back an opening hand for a new one. \"Games with a mulligan\" is how often the deck had to."],
  ["Under 3 lands on its 4th turn", "Mana screw: the deck missed early land drops."],
  ["Colour-screwed", "Fast model only: the deck had enough mana for a spell but not the right colours."],
  ["Flooded", "Fast model only: the deck had mana to spare and nothing left to cast."],
  ["Mana used", "Fast model only: share of available mana actually spent over the first eight rounds."],
  ["MV", "Mana value: the total cost of a card."],
  ["Ramp, card draw, targeted removal, board wipes", "The roles most Commander decks need. \"Typical\" ranges are what most 100-card lists run: 35 to 38 lands, 9 to 13 ramp, 9 to 13 card draw, 6 to 10 targeted removal, 2 to 4 board wipes."],
  ["Spell/land card", "A card with a spell on one side and a land on the other. It counts toward the land total because it can be the land drop when one is needed."],
  ["Strategy, plan, win cards, key pieces, enablers", "The strategy is your description of how the deck wants to play. The plan is the cards picked out from it: win cards end the game, key pieces are the engines, enablers feed them."],
  ["Suggested cuts and additions", "Cuts are cards with no clear role, a high cost, weak results, or off-theme. Additions fill roles the deck is short on, ranked by how widely they are played, within the commander's colours."],
  ["Infinite combo", "A set of cards that loops without end (unbounded mana, damage, tokens and so on). \"One card away\" means the deck holds all but one piece. \"Breaks your rule\" means it is at or under the combo size you said to avoid."],
  ["Lessons learned", "Short notes written by the AI reviewer after AI-pilot games. The pilot reads them before its next game."],
];
views.report = async id => {
  await loadBase();
  const eng = S.cEng || "pilot", role = S.cRole || "all";
  let d = await api(`/api/compiled?id=${encodeURIComponent(id)}&engines=${eng}&role=${role}`);
  let engUsed = eng;
  if (!d.games && d.available.length) { engUsed = ENG_ORDER.find(k => d.available.includes(k)) || "all"; d = await api(`/api/compiled?id=${encodeURIComponent(id)}&engines=${engUsed}&role=${role}`); }
  const runId = S.reportRun && d.runs.some(r => r.id === S.reportRun) ? S.reportRun : (d.runs[0] || {}).id;
  let R = null;
  if (runId) { try { R = (await api("/api/run?id=" + runId)).report; } catch (e) { } }
  if (!R) { try { const all = await api(`/api/compiled?id=${encodeURIComponent(id)}&engines=all&role=hero`); if (all.runs[0]) R = (await api("/api/run?id=" + all.runs[0].id)).report; } catch (e) { } }
  const PBr = d.latest && d.latest.pooled;
  if (R && PBr) R = { ...R, insights: d.latest.insights, cuts: d.latest.cuts };     // strengths, weaknesses and cuts from every run pooled
  const poolLine = PBr ? `Worked out from the deck's whole record: ${PBr.games.toLocaleString()} ${basisTxt(PBr)} across all runs.` : "";
  const el = { forge: "Forge engine", pilot: "AI pilot", fast: "Fast model" };
  const engName = ENG_GAMES[engUsed];
  const roleName = { all: "as the tested deck and as an opponent", hero: "as the tested deck only", opp: "as an opponent only" }[role];
  const fair = d.avg_pod_size ? 1 / d.avg_pod_size : .25, m = d.metrics || {}, a = d.agent || {};
  const kp = (v, label) => v == null ? "" : `<div class="kpi"><b>${v}</b><span>${label}</span></div>`;
  const li = t => (t || "").split("\n").map(x => x.trim()).filter(Boolean).map(x => `<li>${esc(x.replace(/^[-•*]\s*/, ""))}</li>`).join("");
  const impRow = c => `<tr><td>${esc(c.name)}</td><td class="num">${impactCell(c.impact)}</td><td class="num">${pct(c.wr_cast)}</td><td class="num">${pct(c.wr_not)}</td><td class="num">${c.cast}</td></tr>`;
  const impHead = `<thead><tr><th>Card</th><th class="num">Impact (pts)</th><th class="num">Win rate when cast</th><th class="num">When not cast</th><th class="num">Games cast</th></tr></thead>`;
  const combo = v => { const steps = (v.description || "").split("\n").map(x => x.trim()).filter(Boolean); const miss = new Set(v.missing || []);
    return `<div class="pcombo"><b>${v.cards.map(n => miss.has(n) ? esc(n) + " (not in the deck)" : esc(n)).join(" + ")}</b>${v.breaks_rule ? ' <span class="tag bad">breaks your rule</span>' : ""}
      <div class="small">Result: ${esc(v.results.join(", "))}</div>${v.prerequisites ? `<div class="small">Needs first: ${esc(v.prerequisites)}</div>` : ""}
      ${steps.length ? `<ol class="small">${steps.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : ""}</div>`; };
  const opp = d.by_opponent, st = R && R.stats, C = R && R.combos;
  setIdentity(d.identity);
  document.body.classList.add("report");
  if (S.reportPaper) document.body.classList.add("paper");
  const colr = !d.games ? "var(--mute)" : d.ci[0] > fair ? "var(--good)" : d.ci[1] < fair ? "var(--bad)" : "var(--text)";
  const pic = n => `<img class="thumb" src="${artUrl(n)}" alt="" onerror="this.style.visibility='hidden'">`;
  app.innerHTML = `
  <div class="noprint ptools"><button class="primary" id="pdfBtn">Save as PDF</button>
    <button type="button" id="paperBtn">${S.reportPaper ? "Use the app's dark look" : "Switch to a light, ink-saving look"}</button>
    <a href="#all=${encodeURIComponent(id)}"><button type="button">Back to the deck's results</button></a>
    <span class="mute small">Opens your browser's print window: choose "Save as PDF" as the printer. It uses the engine and role filters set on the results page.</span></div>
  <table class="pframe"><thead><tr><td><div class="pspace"></div></td></tr></thead><tfoot><tr><td><div class="pspace"></div></td></tr></tfoot><tbody><tr><td>
  ${banner(d.commanders[0], `<div class="crumbs">Deck report, ${new Date().toLocaleDateString([], { dateStyle: "long" })}</div><h1>${esc(d.name)}</h1>
      <div class="sub">${pips(d.identity)} ${esc(d.commanders.join(" and "))}</div>
      <div class="sub" style="font-size:.95rem">${d.games.toLocaleString()} ${engUsed === "all" ? "games" : ENG_GAMES[engUsed]}, ${roleName}</div>`,
    d.games ? `<div class="right"><div class="big" style="color:${colr}">${pct(d.win_rate, 1)}</div><div class="sub" style="font-size:.95rem">${d.wins} wins in ${d.games.toLocaleString()} games<br>95% range ${pct(d.ci[0])} to ${pct(d.ci[1])}</div></div>` : "")}
  <article class="preport">
    <p class="small pcover">Covers ${engName}, ${roleName}: ${d.games.toLocaleString()} games from ${d.runs_hero} run${d.runs_hero === 1 ? "" : "s"} as the tested deck${d.runs_opp ? ` and ${d.runs_opp} as an opponent` : ""}.</p>

    <section><h2>Result</h2>
      ${d.games ? `<p class="pbig"><b>${pct(d.win_rate, 1)}</b> win rate: ${d.wins} wins in ${d.games.toLocaleString()} games. 95% range ${pct(d.ci[0])} to ${pct(d.ci[1])}. An even share at this table size is ${pct(fair)}.</p>
      <div class="kpis">${Object.entries(d.per_engine).map(([k, v]) => `<div class="kpi"><b>${pct(v.games ? v.wins / v.games : null, 1)}</b><span>${el[k] || k}: ${v.wins} of ${v.games} games</span></div>`).join("")}
        ${kp(d.avg_win_turn, "average round of its wins")}${kp(d.avg_turns, "average game length (rounds)")}
        ${kp(m.mull_rate != null ? pct(m.mull_rate) : null, "games with a mulligan")}${kp(m.screw_rate != null ? pct(m.screw_rate) : null, "under 3 lands on its 4th turn")}
        ${kp(m.color_screw_rate != null ? pct(m.color_screw_rate) : null, "games colour-screwed (fast model)")}${kp(m.flood_rate != null ? pct(m.flood_rate) : null, "games flooded (fast model)")}${kp(m.mana_efficiency != null ? pct(m.mana_efficiency) : null, "mana used (fast model)")}</div>` : "<p>No games recorded with these filters.</p>"}
    </section>

    <section><h2>What the deck is trying to do</h2>
      <p><b>Strategy.</b> ${esc(a.strategy) || "None saved."}</p><p><b>Theme.</b> ${esc(a.theme) || "None saved."}</p>
      ${a.plan ? `<div class="md small">${md(a.plan)}</div>` : ""}</section>

    ${R ? `<section><h2>Strengths and weaknesses</h2><p class="small mute">From the most recent run of this deck (${esc(el[R.sim && R.sim.engine] || "")}, ${R.sim ? R.sim.games : 0} games).</p>
      ${poolLine ? `<p class="small mute">${poolLine}</p>` : ""}<div class="pcols"><div><h3>Strengths</h3>${R.insights.strengths.map(x => `<div class="sw s"><span class="dot"></span><div><b>${esc(x.title)}</b><span class="mute small">${esc(x.detail)}</span></div></div>`).join("") || "<p>Nothing stood out.</p>"}</div>
      <div><h3>Weaknesses</h3>${R.insights.weaknesses.map(x => `<div class="sw w"><span class="dot"></span><div><b>${esc(x.title)}</b><span class="mute small">${esc(x.detail)}</span></div></div>`).join("") || "<p>Nothing stood out.</p>"}</div></div></section>` : ""}

    <section><h2>Most and least impactful cards</h2>
      ${d.impact.best.length || d.impact.worst.length ? `<div class="pcols"><div><h3>Most impactful</h3><table>${impHead}<tbody>${d.impact.best.map(impRow).join("")}</tbody></table></div>
      <div><h3>Least impactful</h3><table>${impHead}<tbody>${d.impact.worst.map(impRow).join("")}</tbody></table></div></div>` : "<p>Not enough games yet to rate cards.</p>"}</section>

    ${R ? `<section><h2>Recommended changes</h2>
      <div class="pcols"><div><h3>Suggested removals</h3>${R.cuts.length ? R.cuts.map(x => `<div class="sw w">${pic(x.name)}<div><b>${esc(x.name)} <span class="mute small">MV ${x.cmc}</span></b><span class="mute small">${esc(x.reasons.join("; "))}</span></div></div>`).join("") : "<p>No clear cuts found.</p>"}</div>
      <div><h3>Suggested additions</h3>${R.adds.length ? Object.entries(R.adds.reduce((acc, x) => ((acc[x.reason] = acc[x.reason] || []).push(x), acc), {})).map(([reason, xs]) => `<h3>${esc(reason)}</h3>` + xs.map(x => `<div class="sw s">${pic(x.name)}<div><b>${esc(x.name)} <span class="mute small">MV ${x.cmc}</span></b><span class="mute small">${esc(x.type)}${x.note ? ", " + esc(x.note) : ""}</span></div></div>`).join("")).join("") : "<p>No additions suggested.</p>"}</div></div></section>

    <section><h2>Combos</h2>
      ${!C || !C.checked ? "<p>The combo check was not available for the most recent run.</p>" : `
      ${C.max_cards ? `<p>Rule set for this deck: no infinite combos of ${C.max_cards} cards or fewer. ${C.violations.length ? C.violations.length + " in the deck break it." : "Nothing in the deck breaks it."}</p>` : "<p>No combo-size rule was set.</p>"}
      <h3>In the deck</h3>${C.included.length ? C.included.map(combo).join("") : "<p>No known combos found.</p>"}
      ${C.almost.length ? `<h3>One card away</h3>${C.almost.slice(0, 6).map(combo).join("")}` : ""}`}</section>` : ""}

    ${opp.length ? `<section><h2>Matchups</h2><div class="pcols"><div><h3>Win rate by opponent at the table</h3><table><thead><tr><th>Opponent</th><th class="num">Win rate</th><th class="num">Games</th></tr></thead><tbody>
      ${(opp.length > 30 ? opp.slice(0, 15).concat(opp.slice(-15)) : opp).map(o => `<tr><td>${esc(o.name)}</td><td class="num">${pct(o.wins / o.games)}</td><td class="num">${o.games}</td></tr>`).join("")}</tbody></table>${opp.length > 30 ? `<p class="small mute">The 15 toughest and 15 easiest of ${opp.length} opponents.</p>` : ""}</div>
      <div><h3>Who won when it lost</h3><table><thead><tr><th>Deck</th><th class="num">Games won</th></tr></thead><tbody>${Object.entries(d.lost_to).map(([n, v]) => `<tr><td>${esc(n)}</td><td class="num">${v}</td></tr>`).join("")}</tbody></table></div></div></section>` : ""}

    ${st ? `<section><h2>How the deck is built</h2>
      <div class="kpis">${kp(st.lands + (st.flex_lands ? " + " + st.flex_lands : ""), "lands" + (st.flex_lands ? " (plus spell/land cards)" : ""))}${kp(st.avg_cmc, "average MV of nonland cards")}
        ${["ramp", "draw", "removal", "wipe"].map(k => kp(st.role_counts[k], `${st.role_labels[k].toLowerCase()} (typical ${st.bench[k][0]} to ${st.bench[k][1]})`)).join("")}
        ${kp(pct(st.odds.keepable_7), "opening hands with 2 to 4 lands")}${kp(pct(st.odds.land_drop_t4), "hit 4 lands by turn 4")}</div>
      <table style="margin-top:.6rem"><thead><tr><th>Mana value</th>${Object.keys(st.curve).map(k => `<th class="num">${k === "7" ? "7+" : k}</th>`).join("")}</tr></thead>
        <tbody><tr><td>Creatures</td>${Object.values(st.curve).map(v => `<td class="num">${v.creature}</td>`).join("")}</tr><tr><td>Other spells</td>${Object.values(st.curve).map(v => `<td class="num">${v.other}</td>`).join("")}</tr></tbody></table>
      ${st.issues.length ? `<p class="small"><b>Notes on the list.</b> ${esc(st.issues.join(" "))}</p>` : ""}</section>` : ""}

    ${a.lessons || d.mistakes.length ? `<section><h2>Lessons and review findings</h2>
      ${a.lessons ? `<h3>Lessons learned</h3><ul>${li(a.lessons)}</ul>` : ""}
      ${d.mistakes.length ? `<h3>Mistakes found by post-game reviews</h3><ul>${d.mistakes.slice(0, 10).map(x => `<li><b>${esc(x.what)}</b> Better: ${esc(x.better)}</li>`).join("")}</ul><p class="small mute">The reviewer is an AI and can be wrong.</p>` : ""}</section>` : ""}

    ${R && R.ai ? `<section><h2>AI analysis</h2><p class="small mute">Written by ${esc(R.ai_model || "the linked AI")} ${R.pooled ? "from the deck's whole record as of its most recent run" : "from the most recent run's data"}.</p><div class="md">${md(R.ai)}</div></section>` : ""}

    <section><h2>Every card</h2><table><thead><tr><th>Card</th><th class="num">Impact (pts)</th><th class="num">Games played</th><th class="num">Played in</th><th class="num">Win rate when played</th><th class="num">Avg round</th></tr></thead><tbody>
      ${d.cards.map(c => `<tr><td>${esc(c.name)}</td><td class="num">${impactCell(c.impact)}</td><td class="num">${c.cast}</td><td class="num">${pct(c.cast_rate)}</td><td class="num">${pct(c.wr_cast)}</td><td class="num">${c.avg_round ?? "–"}</td></tr>`).join("")}</tbody></table></section>

    ${d.runs.length ? `<section><h2>Runs included</h2><table><thead><tr><th>When</th><th>Engine</th><th class="num">Games</th><th class="num">Win rate</th></tr></thead><tbody>
      ${d.runs.map(r => r.engines.map(e => `<tr><td>${new Date(r.created * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</td><td>${el[e.engine] || e.engine}${r.random_opponents ? ", random opponents" : ""}</td><td class="num">${e.games}</td><td class="num">${pct(e.win_rate, 1)}</td></tr>`).join("")).join("")}</tbody></table></section>` : ""}

    <section><h2>How to read this report</h2><dl class="gloss">${GLOSSARY.map(([t, x]) => `<dt>${t}</dt><dd>${x}</dd>`).join("")}</dl></section>
  </article></td></tr></tbody></table>`;
  $("#paperBtn").onclick = () => { S.reportPaper = !S.reportPaper; route(); };
  $("#pdfBtn").onclick = () => window.print();
};

/* ------------------------------------------------------------------ deck results index */
views.dresults = async () => {
  await loadBase();
  // Same numbers as each deck's page opens with: AI-piloted games, else Forge, else the fast model, and it says which.
  const lists = await Promise.all(["fast", "forge", "pilot"].map(e => api("/api/history/decks?engines=" + e)));
  const rec = {};
  ["fast", "forge", "pilot"].forEach((e, i) => lists[i].decks.forEach(x => { if (x.games) rec[x.deck_id] = { ...x, eng: e, last_run: Math.max(x.last_run || 0, (rec[x.deck_id] || {}).last_run || 0) }; }));
  const row = d => { const r = rec[d.id];
    return `<a class="item" href="#all=${encodeURIComponent(d.id)}" style="text-decoration:none;color:inherit"><div class="grow"><div class="t">${esc(d.name)}${d.set ? ` <span class="mute small">${esc(d.set)} ${d.year || ""}</span>` : ""}</div>
      <div class="mute small">${esc((d.commanders || []).join(" + ") || "no commander set")}${d.theme ? " · " + esc(d.theme.length > 60 ? d.theme.slice(0, 58) + "…" : d.theme) : ""}</div></div>
      ${r ? `<div class="right small"><b>${pct(r.win_rate, 1)}</b> win rate<div class="mute">${r.games.toLocaleString()} ${ENG_GAMES[r.eng]} · ${r.runs_hero} tested, ${r.runs_opp} as opponent</div></div>` : '<div class="right mute small">no runs yet</div>'}</a>`; };
  const match = (d, q) => !q || (d.name + " " + (d.commanders || []).join(" ") + " " + (d.theme || "") + " " + (d.set || "") + " " + (d.year || "")).toLowerCase().includes(q);
  const sortRuns = xs => xs.slice().sort((a, b) => ((rec[b.id] || {}).last_run || 0) - ((rec[a.id] || {}).last_run || 0));
  app.innerHTML = pagehead("Deck results", "Open any deck to see every run it has played in. Win rates here count AI-piloted games, the same as each deck's page opens with. A deck with none yet shows its Forge games, or failing that its fast-model games, and says which.") + `
  <div class="row" style="margin-bottom:1rem"><input id="drSearch" type="search" class="grow" placeholder="Search decks by name, commander, theme or set" value="${esc(S.drQ || "")}"><label class="small" style="margin:0;white-space:nowrap"><input type="checkbox" id="drPlayed" ${S.drPlayed ? "checked" : ""} style="width:auto"> only decks with runs</label></div>
  <div class="grid g2"><div class="card"><h2>My decks <span class="mute small" id="drN1"></span></h2><div class="list" id="drMine"></div></div>
    <div class="card"><h2>Precons <span class="mute small" id="drN2"></span></h2><div class="list scroll" id="drPre" style="max-height:70vh"></div></div></div>`;
  const paint = () => {
    const q = (S.drQ = $("#drSearch").value).trim().toLowerCase(), played = S.drPlayed = $("#drPlayed").checked;
    const f = xs => sortRuns(xs).filter(d => match(d, q) && (!played || rec[d.id]));
    const a = f(S.decks), b = f(S.precons);
    $("#drMine").innerHTML = a.map(row).join("") || '<div class="item mute">No decks match.</div>';
    $("#drPre").innerHTML = b.map(row).join("") || '<div class="item mute">No precons match.</div>';
    $("#drN1").textContent = `${a.length} of ${S.decks.length}`; $("#drN2").textContent = `${b.length} of ${S.precons.length}`;
  };
  $("#drSearch").oninput = paint; $("#drPlayed").onchange = paint; paint();
};

/* ------------------------------------------------------------------ history */
const took = s => { if (s == null) return "–"; s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return h ? `${h} h ${m} min` : m ? `${m} min ${s % 60} s` : `${s} s`; };
// Clearing results: show what goes, then require the word "delete".
async function clearData(deckId, deckName, which) {
  const label = which === "all" ? "every kind of run" : ENG_GAMES[which];
  const p = await api(`/api/data/clear?which=${which}${deckId ? "&deck=" + encodeURIComponent(deckId) : ""}`);
  const total = Object.values(p.games).reduce((a, b) => a + b, 0);
  if (!p.runs) { toast("Nothing to clear."); return false; }
  const parts = Object.entries(p.games).filter(([, g]) => g).map(([e, g]) => `${g.toLocaleString()} ${ENG_GAMES[e]}`).join(", ");
  const others = (p.other_decks || []).slice(0, 8).map(x => `${x.deck} (${x.games.toLocaleString()})`).join(", ");
  const msg = (deckId ? `Clear ${label} for ${deckName}?\n\n${p.runs} run(s) go: ${parts || total + " games"}.`
      + (others ? `\n\nThese games are also removed from the other decks that played in them: ${others}${p.other_decks.length > 8 ? ", and more" : ""}.` : "")
    : `Delete ${label} for ALL decks?\n\n${p.runs} run(s) go: ${parts || total + " games"}.`)
    + `\n\nLessons, strategies, scans and decklists are kept. This cannot be undone.\n\nType delete to confirm.`;
  const typed = prompt(msg);
  if (typed === null) return false;
  if (typed.trim().toLowerCase() !== "delete") { toast('Nothing was cleared: you have to type "delete".'); return false; }
  const r = await api("/api/data/clear", { method: "POST", body: { deck: deckId || "", which, confirm: typed.trim() } });
  toast(`Cleared ${r.deleted} run(s)` + (r.trimmed ? `, trimmed ${r.trimmed}` : "") + (r.busy ? `; ${r.busy} still playing were left alone` : "") + ".");
  return true;
}
const clearButtons = (avail) => [["pilot", "AI piloted"], ["forge", "Forge engine"], ["fast", "Fast model"], ["all", "All of it"]]
  .filter(([k]) => !avail || k === "all" || avail.includes(k))
  .map(([k, n]) => `<button class="sm ghost danger" data-clear="${k}">Clear ${n}</button>`).join(" ");
const ENG_NAME = { pilot: "AI piloted", forge: "Forge engine", fast: "Fast model", all: "Everything", real: "AI piloted + Forge" };
const ENG_GAMES = { pilot: "AI-piloted games", forge: "Forge engine games", fast: "fast-model games", all: "games on every engine", real: "AI-piloted and Forge games" };
const ENG_ORDER = ["pilot", "forge", "fast"];      // most to least like a real game
const basisTxt = b => b.label || (b.real_only ? "AI-piloted and Forge games" : "games on every engine");
const basisWhy = b => b.kind === "pilot" ? "" : b.kind === "real" ? " (Forge games count until there are 20 AI-piloted ones)" : " (fast-model games count until there are 20 AI-piloted or Forge ones)";
const engSel = () => `<select id="hEng" style="width:auto"><option value="pilot">AI piloted</option><option value="forge">Forge engine</option><option value="fast">Fast model</option><option value="all">Everything</option></select>`;
const impactCell = c => c == null ? "–" : `<span style="color:${c > 0.02 ? "var(--good)" : c < -0.02 ? "var(--bad)" : ""}">${c > 0 ? "+" : ""}${(c * 100).toFixed(0)}</span>`;
views.history = async () => {
  await loadBase();
  const eng = S.hEng || "pilot";
  const [dk, cards] = await Promise.all([api("/api/history/decks?engines=" + eng), api("/api/history/cards?engines=" + eng)]);
  const cardRows = xs => xs.slice(0, 15).map(c => `<tr><td>${cardLink(c.name)}</td><td class="num">${impactCell(c.impact)}</td><td class="num">${c.cast}</td><td class="num">${c.decks}</td></tr>`).join("");
  const head = `<thead><tr><th>Card</th><th class="num">Impact (pts)</th><th class="num">Games cast</th><th class="num">Decks</th></tr></thead>`;
  app.innerHTML = pagehead("History", "Every deck that has sat at the table, and the cards that carried them.") + `
  <div class="card"><div class="row"><h2 class="grow" style="margin:0">Deck history</h2>${engSel()}</div>
    <p class="mute small">Every deck that has sat at a table, as the deck under test or as an opponent. ${cards.decks} decks, ${cards.games.toLocaleString()} deck-games. The fast model is kept separate because it only knows each card's role and cost.</p>
    ${dk.decks.length ? `<div class="scroll"><table><thead><tr><th>Deck</th><th class="num">Runs</th><th class="num">Games</th><th class="num">Win rate</th><th>Most impactful card</th><th>Worst card</th></tr></thead><tbody>
    ${dk.decks.map(d => `<tr><td><a href="#all=${encodeURIComponent(d.deck_id)}">${esc(d.name)}</a><div class="mute small">${esc(d.commanders || "")}</div></td><td class="num" title="${d.runs_hero} as the tested deck, ${d.runs_opp} as an opponent">${d.runs}</td><td class="num">${d.games}</td><td class="num">${pct(d.win_rate, 1)}</td>
      <td>${d.best ? cardLink(d.best.name) : '<span class="mute">needs more games</span>'}</td><td>${d.worst ? cardLink(d.worst.name) : ""}</td></tr>`).join("")}</tbody></table></div>` : '<p class="mute">Nothing recorded for this engine yet. Run a simulation first.</p>'}</div>
  <div class="grid g2" style="margin-top:1rem">
    <div class="card"><h2>Most impactful cards overall</h2><p class="mute small">Across every deck each card has appeared in, weighted by how many games back it up.</p>${cards.best.length ? `<div class="scroll"><table>${head}<tbody>${cardRows(cards.best)}</tbody></table></div>` : '<p class="mute">Not enough games yet.</p>'}</div>
    <div class="card"><h2>Least impactful cards overall</h2><p class="mute small">Cards whose decks won less often in the games they were cast.</p>${cards.worst.length ? `<div class="scroll"><table>${head}<tbody>${cardRows(cards.worst)}</tbody></table></div>` : '<p class="mute">Not enough games yet.</p>'}</div>
  </div>`;
  $("#hEng").value = eng; $("#hEng").onchange = e => { S.hEng = e.target.value; route(); };
};
/* ------------------------------------------------------------------ settings */
views.settings = async () => {
  await loadBase();
  const s = await api("/api/settings"), f = S.status.forge;
  const presets = { "": ["", ""], grok: ["https://api.x.ai/v1", ""], ollama: ["http://host.docker.internal:11434/v1", ""], vllm: ["http://host.docker.internal:8000/v1", ""], lmstudio: ["http://host.docker.internal:1234/v1", ""], openrouter: ["https://openrouter.ai/api/v1", ""], openai: ["https://api.openai.com/v1", ""] };
  app.innerHTML = pagehead("Settings", "The AI link, the rules engine, and this machine.") + `
  <div class="grid g2">
    <div class="card"><h2>Deck strategies and themes</h2><div id="fillBox"><p class="mute">Checking…</p></div></div>
    <div class="card"><h2>Lessons per deck</h2><p class="small mute">How many lessons each deck keeps from its game reviews. The AI pilot reads all of them before every decision. Past about 15% over this number, the linked AI merges duplicates and trims back down to it.</p>
      <div class="row"><input id="lKeep" type="number" min="5" max="400" value="${s.lessons_keep || 100}" style="width:8rem"><button class="primary" id="saveL">Save</button></div></div>
    <div class="card" style="margin-top:1rem"><h2>Delete data for all decks</h2>
      <p class="small mute">Removes results for every deck, yours and the precons: runs, win rates, card stats, replays and game reviews. Pick one kind of run or all of them. Decklists, strategies, lessons, scans and learned answers are kept. You will be shown what goes and asked to type "delete".</p>
      <div class="row" id="clearAll" style="flex-wrap:wrap;gap:.4rem">${clearButtons(null)}</div></div>
    <div class="card" style="margin-top:1rem"><h2>Lessons from game reviews</h2>
      <p class="small mute">After each AI-piloted game a review proposes lessons for the deck. Every proposal is first checked against the cards' rules text and the deck's strategy; what fails is dropped (and listed under the deck's removed lessons). This sets what happens to the rest, for decks that have not chosen for themselves.</p>
      <div class="row"><select id="lMode" style="width:auto">${[["auto", "Add them to the deck"], ["approve", "Hold them for my approval"], ["off", "Don't add any"]].map(([k, n]) => `<option value="${k}" ${(s.lessons_mode || "auto") === k ? "selected" : ""}>${n}</option>`).join("")}</select><button class="primary" id="saveLM">Save</button></div></div>
    <div class="card" style="margin-top:1rem"><h2>Learned answers</h2>
      <p class="small mute">The AI pilot reuses its own answer, without asking the model again, once it has given the same answer to the exact same situation this many times. Higher is more cautious; 0 always asks.</p>
      <div class="row"><input id="polMin" type="number" min="0" max="50" value="${s.policy_min ?? 3}" style="width:8rem"><button class="primary" id="savePol">Save</button></div></div>
    <div class="card"><h2>AI analyst</h2><p class="mute small">Any OpenAI-compatible chat endpoint works: Grok, Ollama, vLLM, LM Studio, OpenRouter. The AI reads the simulation data and writes the analysis; it doesn't play the games.</p>
      <label>Preset</label><select id="preset"><option value="">Custom</option><option value="grok">xAI Grok (cloud)</option><option value="ollama">Ollama (local)</option><option value="vllm">vLLM (local)</option><option value="lmstudio">LM Studio (local)</option><option value="openrouter">OpenRouter (cloud)</option><option value="openai">OpenAI (cloud)</option></select>
      <label>Base URL</label><input id="aiUrl" value="${esc(s.ai_base_url)}" placeholder="https://api.x.ai/v1">
      <label>Model</label><input id="aiModel" value="${esc(s.ai_model)}" placeholder="model name as the server lists it" list="modelList"><datalist id="modelList"></datalist>
      <label>API key ${s.ai_key_set ? `<span class="mute">(saved ${esc(s.ai_key_hint)}; leave blank to keep)</span>` : "(leave blank for local servers)"}</label><input id="aiKey" type="password" autocomplete="off" placeholder="${s.ai_key_set ? "••••••••" : ""}">
      <div class="row" style="margin-top:.8rem"><button class="primary" id="saveAi">Save</button><button id="testAi">Save and test</button><button id="listModels" class="ghost">List models</button></div>
      <p class="small mute" id="aiMsg"></p>
      <p class="small mute">Running in Docker, "localhost" means the container. Use <code>host.docker.internal</code> to reach Ollama or vLLM on this PC, or the machine's LAN address for another box. The key is stored in <code>data/settings.json</code> on this machine only.</p>
    </div>
    <div class="card"><h2>Forge rules engine</h2>
      <p>${f.available ? `<b style="color:var(--good)">Ready.</b> Forge ${esc(f.version)} with ${f.cards.toLocaleString()} cards.` : `<b style="color:var(--accent)">Not found.</b> The fast model is being used. Forge needs Java 17+ and a Forge install folder.`}</p>
      <label>Forge folder (blank = auto-detect)</label><input id="fDir" value="${esc(s.forge_dir)}" placeholder="/opt/forge or C:\\Forge">
      <div class="cols2"><div><label>Memory per Forge worker (MB)</label><input id="fHeap" type="number" value="${s.forge_heap_mb}"></div>
      <div><label>Per-game time limit (seconds)</label><input id="fTime" type="number" value="${s.forge_game_timeout}"></div></div>
      <div class="row" style="margin-top:.8rem"><button class="primary" id="saveF">Save</button></div>
      <h3>This machine</h3><p class="small mute">${S.status.cpus} CPU threads. Default workers: ${S.status.default_parallel.fast} for the fast model, ${S.status.default_parallel.forge} for Forge. Games run on the CPU; a GPU only matters for a local AI model.</p>
    </div>
  </div>`;
  const fillBox = async (kick) => {
    const host = $("#fillBox"); if (!host) return clearInterval(S.fillT);
    let r;
    try { r = kick ? await api("/api/autofill", { method: "POST", body: kick }) : await api("/api/autofill"); } catch (e) { host.innerHTML = `<div class="note err">${esc(e.message)}</div>`; return; }
    const st = r.state, c = r.counts, miss = c.mine_missing + c.precons_missing;
    host.innerHTML = `<p>${c.mine - c.mine_missing} of your ${c.mine} decks and ${c.precons - c.precons_missing} of ${c.precons} precons have a strategy saved.</p>` +
      (st.running ? `<p>Writing ${esc(st.current || "…")} <span class="mute">(${st.done} of ${st.total})</span></p><div class="progress"><div style="width:${st.total ? st.done / st.total * 100 : 0}%"></div></div><button class="sm danger" id="fillStop">Stop</button>`
        : `<div class="row"><button class="primary" id="fillGo" ${miss ? "" : "disabled"}>Write the ${miss} missing</button><select id="fillScope" style="width:auto"><option value="all">all decks</option><option value="mine">my decks only</option><option value="precons">precons only</option></select></div>
           ${st.finished ? `<p class="mute small">Last pass wrote ${st.filled} of ${st.total}${st.source === "rules" ? " using the built-in description (no AI linked)" : ""}.${st.error ? " One failed: " + esc(st.error) : ""}</p>` : ""}`) +
      `<p class="mute small">${c.ai ? `Written by ${esc(S.status.ai.model)} from each commander and list, a few seconds per deck.` : "No AI is linked, so a plainer description is built from the commander's text and what the deck is made of."} Decks get theirs written automatically when they play: opponents you pick at the start of a run, and random opponents the first time each one is drawn. This button fills in the rest ahead of time. Nothing you wrote yourself is overwritten.</p>`;
    if ($("#fillGo")) $("#fillGo").onclick = () => fillBox({ scope: $("#fillScope").value });
    if ($("#fillStop")) $("#fillStop").onclick = () => fillBox({ cancel: true });
    clearInterval(S.fillT); if (st.running) S.fillT = setInterval(() => fillBox(), 2000);
  };
  fillBox();
  $("#preset").onchange = e => { const [u, mdl] = presets[e.target.value]; if (u) $("#aiUrl").value = u; if (mdl) $("#aiModel").value = mdl; };
  const save = async () => { const body = { ai_base_url: $("#aiUrl").value.trim(), ai_model: $("#aiModel").value.trim() }; if ($("#aiKey").value) body.ai_api_key = $("#aiKey").value; await api("/api/settings", { method: "PUT", body }); await loadBase(); };
  $("#saveAi").onclick = async () => { await save(); toast("Saved."); };
  $("#testAi").onclick = async () => {
    await save(); $("#aiMsg").textContent = "Testing…";
    try { const r = await api("/api/settings/test-ai", { method: "POST" }); $("#aiMsg").innerHTML = `<b style="color:var(--good)">Connected.</b> Model replied: ${esc(r.reply)}`; }
    catch (e) { const d = e.detail || {}; $("#aiMsg").innerHTML = `<b style="color:var(--bad)">Failed:</b> ${esc(d.error || e.message)}${d.models && d.models.length ? "<br>Models on that server: " + esc(d.models.join(", ")) : ""}`; }
  };
  $("#listModels").onclick = async () => { await save(); try { const r = await api("/api/settings/models"); $("#modelList").innerHTML = r.models.map(x => `<option value="${esc(x)}">`).join(""); $("#aiMsg").textContent = "Models: " + r.models.join(", "); } catch (e) { $("#aiMsg").textContent = "Couldn't list models: " + e.message; } };
  $("#saveF").onclick = async () => { await api("/api/settings", { method: "PUT", body: { forge_dir: $("#fDir").value.trim(), forge_heap_mb: +$("#fHeap").value, forge_game_timeout: +$("#fTime").value } }); toast("Saved."); route(); };
  $$("#clearAll [data-clear]").forEach(b => b.onclick = async () => { if (await clearData(null, null, b.dataset.clear)) route(); });
  if ($("#saveLM")) $("#saveLM").onclick = async () => { await api("/api/settings", { method: "PUT", body: { lessons_mode: $("#lMode").value } }); toast("Saved."); };
  if ($("#savePol")) $("#savePol").onclick = async () => { await api("/api/settings", { method: "PUT", body: { policy_min: Math.max(0, +$("#polMin").value || 0) } }); toast("Saved."); route(); };
  if ($("#saveL")) $("#saveL").onclick = async () => { await api("/api/settings", { method: "PUT", body: { lessons_keep: +$("#lKeep").value || 100 } }); toast("Saved."); route(); };
};

route();
