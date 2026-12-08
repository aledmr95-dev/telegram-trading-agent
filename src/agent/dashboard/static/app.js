"use strict";
// Dashboard dell'agente: legge /api/stato ogni 10 secondi e ridisegna. Nessuna libreria esterna.

const REFRESH_MS = 10000;
const COLORS = ["--s1", "--s2", "--s3"];          // una tinta fissa per strategia, nell'ordine della configurazione
const NAMES = {
  trend_basket: "A · Trend a paniere",
  funding_squeeze: "B · Funding squeeze",
  flow_divergence: "C · Divergenza di flusso",
};
const nf = (d) => new Intl.NumberFormat("it-IT", { minimumFractionDigits: d, maximumFractionDigits: d });
const N0 = nf(0), N2 = nf(2), N4 = nf(4);

let QUOTE = "";
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function money(v, d = 2) { return v == null ? "n.d." : `${(d === 0 ? N0 : N2).format(v)} ${QUOTE}`; }
function price(v) {
  if (v == null) return "n.d.";
  return v >= 100 ? N2.format(v) : v >= 1 ? N4.format(v) : nf(6).format(v);
}
function pct(v, d = 2, sign = true) {
  if (v == null) return "n.d.";
  const s = nf(d).format(v * 100) + "%";
  return sign && v > 0 ? "+" + s : s;
}
function cls(v) { return v == null || v === 0 ? "" : v > 0 ? "pos" : "neg"; }
function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString("it-IT", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
}
function stratName(n) { return NAMES[n] || n; }

// --- intestazione e numeri chiave ---------------------------------------------------------

function pill(dotClass, text) { return `<span class="pill"><span class="dot ${dotClass}"></span>${esc(text)}</span>`; }

function renderHeader(s) {
  const a = s.agent;
  $("exchange").textContent = `dati ${a.exchange} ${a.quote}`;
  $("updated").textContent = new Date(s.now).toLocaleTimeString("it-IT");
  const mode = a.mode === "attivo" ? "good" : a.mode === "in pausa" ? "warning" : "critical";
  const data = a.healthy_pairs === a.pairs ? "good" : a.healthy_pairs === 0 ? "critical" : "warning";
  const alert = { verde: "good", giallo: "warning", rosso: "critical" }[a.alert] || "warning";
  $("pills").innerHTML = [
    pill(mode, `Agente ${a.mode}`),
    pill(a.connected ? "good" : "critical", a.connected ? "Connesso" : "Non connesso"),
    pill(data, `Dati freschi ${a.healthy_pairs} su ${a.pairs}`),
    pill(alert, `Allerta AI ${a.alert}${a.sentinel_active ? "" : " (non attiva)"}`),
  ].join("");
}

function kpi(label, value, delta, deltaClass = "") {
  return `<div class="kpi"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div>` +
    `<div class="delta ${deltaClass}">${esc(delta)}</div></div>`;
}

function renderKpis(s) {
  const p = s.portfolio;
  $("panoramica").innerHTML = [
    kpi("Patrimonio", money(p.equity), `${pct(p.return)} dall'inizio (${money(p.initial, 0)})`, cls(p.return)),
    kpi("Oggi", pct(p.today), "dalla mezzanotte UTC", cls(p.today)),
    kpi("Settimana", pct(p.week), "da lunedi", cls(p.week)),
    kpi("Drawdown", pct(p.drawdown, 2, false), `dal massimo di ${money(p.peak, 0)}`, p.drawdown < 0 ? "neg" : ""),
    kpi("Cassa", money(p.cash), s.positions.length === 1 ? "1 posizione aperta" : `${s.positions.length} posizioni aperte`),
  ].join("");
}

// --- grafici a linee ---------------------------------------------------------------------

function niceTicks(lo, hi, n = 4) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const step0 = (hi - lo) / n;
  const mag = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((x) => x >= step0);
  const ticks = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step) ticks.push(+v.toFixed(10));
  return ticks;
}

// series: [{name, color, points: [{t: Date, v: number|null}]}]; un v null spezza la linea (riavvio).
function lineChart(el, series, fmt, opts = {}) {
  const all = series.flatMap((s) => s.points.filter((p) => p.v != null));
  if (all.length < 2) {
    el.innerHTML = `<div class="empty">${esc(opts.empty || "Servono almeno due ore di dati per il grafico.")}</div>`;
    return;
  }
  const W = el.clientWidth || 600, H = el.clientHeight || 240;
  const m = { l: 64, r: opts.endLabels ? 120 : 12, t: 10, b: 24 };
  const t0 = Math.min(...all.map((p) => +p.t)), t1 = Math.max(...all.map((p) => +p.t));
  let lo = Math.min(...all.map((p) => p.v)), hi = Math.max(...all.map((p) => p.v));
  if (opts.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  const pad = (hi - lo) * 0.08 || Math.abs(hi) * 0.01 || 1;
  lo -= pad; hi += pad;
  const x = (t) => m.l + ((+t - t0) / (t1 - t0 || 1)) * (W - m.l - m.r);
  const y = (v) => m.t + (1 - (v - lo) / (hi - lo)) * (H - m.t - m.b);
  const ticks = niceTicks(lo, hi);
  let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(opts.label || "grafico")}"><g class="axis">`;
  for (const v of ticks) {
    svg += `<line class="gridline" x1="${m.l}" x2="${W - m.r}" y1="${y(v)}" y2="${y(v)}"/>` +
      `<text x="${m.l - 8}" y="${y(v) + 4}" text-anchor="end">${esc(fmt(v))}</text>`;
  }
  const span = t1 - t0, nt = Math.max(2, Math.min(6, Math.floor((W - m.l - m.r) / 110)));
  for (let i = 0; i <= nt; i++) {
    const t = new Date(t0 + (span * i) / nt);
    const label = span > 2 * 86400000 ? t.toLocaleDateString("it-IT", { day: "2-digit", month: "2-digit" })
      : t.toLocaleTimeString("it-IT", { hour: "2-digit", minute: "2-digit" });
    svg += `<text x="${x(t)}" y="${H - 6}" text-anchor="middle">${esc(label)}</text>`;
  }
  svg += `</g>`;
  if (opts.zero) svg += `<line class="zero" x1="${m.l}" x2="${W - m.r}" y1="${y(0)}" y2="${y(0)}"/>`;
  const ends = [];
  for (const s of series) {
    let d = "", pen = false;
    for (const p of s.points) {
      if (p.v == null) { pen = false; continue; }
      d += `${pen ? "L" : "M"}${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`;
      pen = true;
    }
    svg += `<path class="series" d="${d}" stroke="${s.color}"/>`;
    const last = [...s.points].reverse().find((p) => p.v != null);
    if (last && opts.endLabels) ends.push({ y: y(last.v), x: x(last.t), text: `${s.short || s.name} ${fmt(last.v)}` });
  }
  ends.sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 14);  // niente sovrapposizioni
  for (const e of ends) svg += `<text class="endlabel" x="${e.x + 8}" y="${e.y + 4}">${esc(e.text)}</text>`;
  svg += `<line class="crosshair" id="${el.id}-cross" y1="${m.t}" y2="${H - m.b}" visibility="hidden"/>`;
  svg += `<rect x="${m.l}" y="${m.t}" width="${W - m.l - m.r}" height="${H - m.t - m.b}" fill="transparent" class="hit"/></svg>`;
  el.innerHTML = svg;

  const times = [...new Set(all.map((p) => +p.t))].sort((a, b) => a - b);
  const cross = el.querySelector(".crosshair"), tip = $("tooltip"), hit = el.querySelector(".hit");
  const svgEl = el.querySelector("svg");
  const move = (ev) => {
    const r = svgEl.getBoundingClientRect();
    const px = ((ev.clientX - r.left) / r.width) * W;
    const tq = t0 + ((px - m.l) / (W - m.l - m.r)) * (t1 - t0);
    let best = times[0];
    for (const t of times) if (Math.abs(t - tq) < Math.abs(best - tq)) best = t;
    cross.setAttribute("x1", x(best)); cross.setAttribute("x2", x(best)); cross.setAttribute("visibility", "visible");
    const rows = series.map((s) => {
      const p = s.points.find((q) => +q.t === best && q.v != null);
      return p ? `<div class="row"><span><span class="swatch" style="background:${s.color}"></span>${esc(s.name)}</span><b>${esc(fmt(p.v))}</b></div>` : "";
    }).join("");
    tip.innerHTML = `<div>${esc(new Date(best).toLocaleString("it-IT"))}</div>${rows}`;
    tip.hidden = false;
    const tx = Math.min(ev.clientX + 14, window.innerWidth - tip.offsetWidth - 8);
    tip.style.left = `${tx}px`; tip.style.top = `${ev.clientY + 14}px`;
  };
  const leave = () => { cross.setAttribute("visibility", "hidden"); tip.hidden = true; };
  hit.addEventListener("pointermove", move);
  hit.addEventListener("pointerdown", move);
  hit.addEventListener("pointerleave", leave);
}

function renderCharts(s) {
  const pts = s.curve.map((c) => ({ t: new Date(c.ts), c }));
  lineChart($("chart-total"), [{
    name: "Patrimonio", color: css("--total"),
    points: pts.map(({ t, c }) => ({ t, v: c.restart ? null : c.equity })),
  }], (v) => N0.format(v), { label: "Patrimonio totale nel tempo" });

  const legend = [], series = [];
  s.strategies.forEach((st, i) => {
    const color = css(COLORS[i % COLORS.length]);
    legend.push(`<span><span class="swatch" style="background:${color}"></span>${esc(stratName(st.name))}</span>`);
    series.push({
      name: stratName(st.name), short: stratName(st.name).split(" · ")[0], color,
      points: pts.map(({ t, c }) => ({ t, v: c.restart || !c.strategies || c.strategies[st.name] == null
        ? null : c.strategies[st.name] / st.budget - 1 })),
    });
  });
  $("legend-strat").innerHTML = legend.join("");
  lineChart($("chart-strat"), series, (v) => pct(v, 1), { zero: true, endLabels: true, label: "Rendimento delle strategie" });
}

// --- tabelle --------------------------------------------------------------------------------

function table(el, head, rows, empty) {
  const th = head.map(([label, num]) => `<th class="${num ? "num" : ""}">${esc(label)}</th>`).join("");
  const body = rows.length ? rows.join("") : `<tr><td class="empty" colspan="${head.length}">${esc(empty)}</td></tr>`;
  el.innerHTML = `<thead><tr>${th}</tr></thead><tbody>${body}</tbody>`;
}
const td = (v, extra = "") => `<td class="${extra}">${v}</td>`;
const num = (v, c = "") => `<td class="num ${c}">${v}</td>`;

function renderStrategies(s) {
  const rows = s.strategies.map((st, i) => {
    const m = st.metrics;
    const sw = `<span class="swatch" style="background:${css(COLORS[i % COLORS.length])}"></span>`;
    const status = st.exit_only ? `<span class="badge warn">spenta: solo uscite</span>` : !st.active ? `<span class="badge warn">non attiva</span>` : st.paused ? `<span class="badge warn">in pausa</span>` : "";
    let edge = "servono trade con gemello in almeno 2 settimane";
    if (m.twin_edge != null && m.twin_p_value != null) {
      edge = `${pct(m.twin_edge)} a trade · p=${N2.format(m.twin_p_value)} a blocchi settimanali · ${m.paired} coppie in ${m.weeks} settimane`;
    }
    const verdict = m.trades < 25 ? `<span class="badge">${m.trades}/25 trade</span>` : "";
    return `<tr>${td(sw + esc(stratName(st.name)) + status)}${td(esc(st.version || "-"))}` +
      num(money(st.budget, 0)) + num(money(st.equity)) + num(pct(st.return), cls(st.return)) +
      num(`${pct(st.drawdown, 1, false)} / -${pct(s.risk.strategy_drawdown_limit, 0, false)}`) +
      num(`${st.open_positions}/${st.max_positions}`) + num(m.trades) +
      num(m.win_rate == null ? "n.d." : pct(m.win_rate, 0, false)) +
      num(m.profit_factor == null ? "n.d." : N2.format(m.profit_factor)) +
      num(m.trades ? money(m.net_pnl) : "n.d.", cls(m.net_pnl)) + td(esc(edge) + verdict, "wrap") + `</tr>`;
  });
  table($("t-strategies"), [["Strategia"], ["Versione"], ["Budget", 1], ["Patrimonio", 1], ["Rendimento", 1],
    ["Drawdown / limite", 1], ["Posizioni", 1], ["Trade", 1], ["Vinti", 1], ["Profit factor", 1], ["Netto", 1],
    ["Contro i gemelli casuali"]], rows, "Nessuna strategia configurata.");
}

function bp(v) { return v == null ? "n.d." : `${N2.format(v * 10000)} bp`; }

function renderCosts(s) {
  const rows = s.strategies.map((st) => {
    const c = st.metrics.costs;
    if (!st.metrics.trades) return `<tr>${td(esc(stratName(st.name)))}<td class="empty" colspan="5">nessun trade chiuso</td></tr>`;
    const margin = c.breakeven_per_side != null && c.cost_per_side ? c.breakeven_per_side / c.cost_per_side : null;
    return `<tr>${td(esc(stratName(st.name)))}${num(money(c.net), cls(c.net))}${num(money(c.double_fees), cls(c.double_fees))}` +
      num(money(c.double_fees_spread), cls(c.double_fees_spread)) + num(bp(c.cost_per_side)) +
      num(bp(c.breakeven_per_side) + (margin != null && margin > 0 ? ` (${N2.format(margin)}×)` : ""), margin == null ? "" : margin > 1 ? "pos" : "neg") + `</tr>`;
  });
  const spread = s.strategies[0]?.metrics.costs?.extra_spread ?? 0.0005;
  table($("t-costs"), [["Strategia"], ["Netto", 1], ["Commissioni doppie", 1], [`Doppie + spread ${N0.format(spread * 10000)} bp`, 1],
    ["Costo pagato per lato", 1], ["Costo di pareggio per lato", 1]], rows, "Nessuna strategia configurata.");
}

function meter(label, used, limit, note) {
  const ratio = limit ? Math.min(1, used / limit) : 0;
  const level = ratio >= 0.8 ? "critical" : ratio >= 0.5 ? "warning" : "";
  const icon = level === "critical" ? "vicino al limite · " : level === "warning" ? "oltre meta · " : "";
  return `<div class="meter"><div class="head"><span>${esc(label)}</span><span>${esc(icon)}${esc(pct(used, 2, false))} su ${esc(pct(limit, 0, false))}</span></div>` +
    `<div class="track" role="meter" aria-valuemin="0" aria-valuemax="${limit}" aria-valuenow="${used}" aria-label="${esc(label)}">` +
    `<div class="fill ${level}" style="width:${(ratio * 100).toFixed(1)}%"></div></div>` +
    (note ? `<div class="sub">${esc(note)}</div>` : "") + `</div>`;
}

function renderRisk(s) {
  const r = s.risk;
  $("risk").innerHTML =
    meter("Perdita di oggi", r.daily_loss.used, r.daily_loss.limit, "Al limite: nessun nuovo ingresso fino a mezzanotte UTC") +
    meter("Perdita della settimana", r.weekly_loss.used, r.weekly_loss.limit, "Al limite: nessun nuovo ingresso fino a lunedi") +
    meter("Drawdown del portafoglio", r.drawdown.used, r.drawdown.limit, "Al limite: agente in pausa, serve Riprendi") +
    meter("Rischio aperto agli stop", r.open_risk.used, r.open_risk.limit, `Ogni trade rischia al massimo ${pct(r.risk_per_trade, 2, false)} del portafoglio`);
}

function renderMarkets(s) {
  const rows = s.markets.map((m) => {
    const ok = m.healthy && !m.paused_by_data;
    return `<tr>${td(esc(m.pair))}${num(price(m.mid))}${num(m.funding == null ? "n.d." : pct(m.funding, 4), cls(m.funding))}` +
      td(`<span class="dot ${ok ? "good" : "critical"}"></span> ${ok ? "freschi" : "fermi"}`) + `</tr>`;
  });
  table($("t-markets"), [["Coppia"], ["Prezzo", 1], ["Funding", 1], ["Dati"]], rows, "Nessun prezzo ricevuto ancora.");
}

function renderPositions(s) {
  const rows = s.positions.map((p) => `<tr>${td(esc(p.symbol))}${td(esc(stratName(p.strategy)))}` +
    num(p.quantity) + num(price(p.entry)) + num(price(p.mark)) + num(price(p.stop)) +
    num(p.target_hit ? "preso (meta venduta)" : price(p.target)) +
    num(money(p.pnl), cls(p.pnl)) + num(pct(p.pnl_pct), cls(p.pnl_pct)) + num(`${N0.format(p.hours)} h`) + `</tr>`);
  table($("t-positions"), [["Coppia"], ["Strategia"], ["Quantita", 1], ["Ingresso", 1], ["Ora", 1], ["Stop", 1],
    ["Target", 1], ["P&L", 1], ["P&L %", 1], ["Da", 1]], rows, "Nessuna posizione aperta.");
  const pend = s.pending.map((o) => `<tr>${td(esc(o.symbol))}${td(esc(stratName(o.strategy)))}` +
    num(price(o.price)) + num(o.quantity) + num(price(o.stop)) + td(esc(when(o.expires_at))) + `</tr>`);
  table($("t-pending"), [["Coppia"], ["Strategia"], ["Limit", 1], ["Quantita", 1], ["Stop", 1], ["Scade"]], pend,
    "Nessun ingresso in attesa.");
}

function hoursBetween(a, b) {
  const h = (new Date(b) - new Date(a)) / 3600000;
  return h >= 48 ? `${N0.format(h / 24)} g` : `${N0.format(h)} h`;
}

function fillFilter(s) {
  const sel = $("filter-strategy");
  if (sel.options.length > 1) return;
  for (const st of s.strategies) {
    const o = document.createElement("option");
    o.value = st.name; o.textContent = stratName(st.name);
    sel.appendChild(o);
  }
  sel.addEventListener("change", () => { if (last) { renderTrades(last); renderCumulative(last); } });
}

function renderSummary(s) {
  const m = s.summary;
  const small = (label, value, note = "", c = "") =>
    `<div class="kpi"><div class="label">${esc(label)}</div><div class="value ${c}">${esc(value)}</div>` +
    `<div class="delta">${esc(note)}</div></div>`;
  $("summary").innerHTML = [
    small("Trade chiusi", N0.format(m.trades), m.trades ? `${m.wins} vinti, ${m.losses} persi` : "ancora nessuno"),
    small("Vinti", m.win_rate == null ? "n.d." : pct(m.win_rate, 0, false)),
    small("Risultato netto", money(m.net_pnl), "dopo le commissioni", cls(m.net_pnl)),
    small("Commissioni pagate", money(m.fees)),
    small("Media per trade", m.avg_return == null ? "n.d." : pct(m.avg_return), "rendimento netto", cls(m.avg_return)),
    small("Miglior / peggior", m.best == null ? "n.d." : `${N2.format(m.best)} / ${N2.format(m.worst)}`, QUOTE),
    small("Contro i gemelli", m.twin_diff == null ? "n.d." : pct(m.twin_diff), m.paired ? `media su ${m.paired} trade` : "nessun confronto ancora", cls(m.twin_diff)),
  ].join("");
}

function renderCumulative(s) {
  const f = $("filter-strategy").value;
  const pts = s.cumulative.map((c) => ({ t: new Date(c.ts), c }));
  const series = [];
  const legend = [];
  if (!f) {
    series.push({ name: "Totale", short: "Totale", color: css("--total"), points: pts.map(({ t, c }) => ({ t, v: c.total })) });
    legend.push(`<span><span class="swatch" style="background:${css("--total")}"></span>Totale</span>`);
  }
  s.strategies.forEach((st, i) => {
    if (f && st.name !== f) return;
    const color = css(COLORS[i % COLORS.length]);
    const name = stratName(st.name);
    series.push({ name, short: name.split(" · ")[0], color,
      points: pts.map(({ t, c }) => ({ t, v: c.strategies[st.name] ?? 0 })) });
    legend.push(`<span><span class="swatch" style="background:${color}"></span>${esc(name)}</span>`);
  });
  $("legend-cum").innerHTML = legend.join("");
  if (pts.length) {  // il grafico parte da zero
    const start = new Date(+pts[0].t - 1000);
    for (const se of series) se.points.unshift({ t: start, v: 0 });
  }
  lineChart($("chart-cum"), series, (v) => N2.format(v), {
    zero: true, endLabels: true, label: "Risultato netto cumulato",
    empty: "Il grafico appare dal primo trade chiuso.",
  });
}

function renderTrades(s) {
  const f = $("filter-strategy").value;
  const list = s.trades.filter((t) => !f || t.strategy === f);
  const rows = list.map((t) => {
    const diff = t.twin_return == null ? null : t.return - t.twin_return;
    return `<tr>${td(esc(when(t.opened_at)))}${td(esc(when(t.closed_at)))}${num(esc(hoursBetween(t.opened_at, t.closed_at)))}` +
      td(esc(stratName(t.strategy))) + td(esc(t.symbol)) + num(t.quantity) +
      num(price(t.entry)) + num(price(t.exit)) + num(money(t.pnl), cls(t.pnl)) + num(pct(t.return), cls(t.return)) +
      num(money(t.fees)) + num(t.twin_return == null ? "n.d." : pct(t.twin_return), cls(t.twin_return)) +
      num(diff == null ? "n.d." : pct(diff), cls(diff)) + td(esc(t.reason)) + `</tr>`;
  });
  const hours = Math.max(0, Math.round((new Date(s.now) - new Date(s.agent.started_at)) / 3600000));
  const empty = s.trades.length ? "Nessun trade per questa strategia." :
    `Nessun trade chiuso finora (agente acceso da ${hours} ore). Le strategie sono lente: A decide ogni 4 ore e ` +
    `B e C aspettano condizioni rare, quindi i primi trade possono richiedere giorni. Intanto i segnali scartati ` +
    `sono sotto, in "Decisioni di non entrare".`;
  table($("t-trades"), [["Aperto"], ["Chiuso"], ["Durata", 1], ["Strategia"], ["Coppia"], ["Quantita", 1],
    ["Ingresso", 1], ["Uscita", 1], ["Netto", 1], ["Rendimento", 1], ["Commissioni", 1], ["Gemello", 1],
    ["Differenza", 1], ["Motivo uscita"]], rows, empty);
}

function renderDecisions(s) {
  const c = s.decision_counts;
  const small = (label, value) => `<div class="kpi"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`;
  $("decision-counts").innerHTML = [
    small("Segnali", N0.format(c.signals)), small("Approvati dal rischio", N0.format(c.approved)),
    small("Respinti dal rischio", N0.format(c.rejected)), small("Ingressi eseguiti", N0.format(c.filled)),
    small("Ingressi scaduti", N0.format(c.not_filled)),
  ].join("");
  const rows = s.decisions.map((d) => `<tr>${td(esc(when(d.ts)))}${td(esc(stratName(d.strategy)))}${td(esc(d.symbol))}` +
    td(`<span class="badge warn">${esc(d.outcome)}</span>`) + td(esc(d.why), "wrap") +
    num(price(d.entry)) + num(price(d.stop)) + td(esc(d.signal), "wrap") + `</tr>`);
  table($("t-decisions"), [["Quando"], ["Strategia"], ["Coppia"], ["Esito"], ["Perche"], ["Ingresso", 1], ["Stop", 1],
    ["Segnale"]], rows, "Nessun segnale scartato finora.");
}

function renderLog(s) {
  $("log").innerHTML = s.log.length
    ? s.log.map((l) => `<li><time>${esc(when(l.ts))}</time><span>${esc(l.text)}</span></li>`).join("")
    : `<li><span class="muted">Ancora nessun fatto registrato.</span></li>`;
}

// --- ciclo --------------------------------------------------------------------------------

let last = null;
async function refresh() {
  try {
    const r = await fetch("/api/stato", { cache: "no-store", credentials: "same-origin" });
    if (r.status === 401) { location.href = "/accesso"; return; }
    if (!r.ok) throw new Error(r.status);
    last = await r.json();
    QUOTE = last.agent.quote;
    render(last);
    document.body.classList.remove("offline");
  } catch (e) {
    $("updated").textContent = "non raggiungibile: l'agente e acceso?";
  }
}
function render(s) {
  fillFilter(s);
  renderHeader(s); renderKpis(s); renderSummary(s); renderCumulative(s); renderTrades(s); renderDecisions(s);
  renderCharts(s); renderStrategies(s); renderCosts(s); renderRisk(s); renderMarkets(s); renderPositions(s); renderLog(s);
}
window.addEventListener("resize", () => { if (last) { renderCharts(last); renderCumulative(last); } });
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { if (last) render(last); });
refresh();
setInterval(refresh, REFRESH_MS);
