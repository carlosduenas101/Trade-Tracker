/**
 * Mission Control: a screen that slides down from the top notch and shows every
 * open trade on every account (GET /mission/summary), with totals and risk.
 *
 * Layout, top to bottom:
 *   deck     two figures | closest-to-liquidation gauge | two figures,
 *            then margin split by account and by asset, side by side
 *   lanes    one equal column per account: feed status, totals, its trades
 *            (or "Table" view: every trade in one list sorted by risk + by asset)
 *   journal  auto-log switch and the closes logged most recently, with Undo
 *
 * Owner only: the notch stays hidden unless /mission/summary answers for this
 * login. While the screen is open it refreshes every 10 s; while closed every
 * 60 s, so the notch (open trades, at-risk count, uPnL) stays current.
 */
(function () {
  'use strict';
  const $ = id => document.getElementById(id);
  const OPEN_MS = 10000;
  const CLOSED_MS = 60000;
  const EXCHANGES = [['kcex', 'KCEX'], ['bitunix', 'Bitunix'], ['lbank', 'LBank']];
  const EX_LABEL = Object.fromEntries(EXCHANGES);
  const GAUGE_FULL = 50;              // gauge full sweep = 50% away from liquidation
  const RISK_ORDER = { danger: 0, warn: 1, ok: 2, unknown: 3 };

  let data = null;
  let timer = null;
  let isOpen = false;
  let allowed = false;
  let draft = null;      // accounts being edited
  let manualEdit = null; // trade being entered by hand: {id?, account, exchange, ...}
  let view = 'lanes';
  let seenJournal = null; // journal ids already seen, to refresh the dashboard on new closes
  const closeArmed = new Set();   // manual trades whose Close was clicked once

  try { view = localStorage.getItem('mc_view') === 'table' ? 'table' : 'lanes'; } catch (_) { /* storage off */ }

  // ── Formatting ─────────────────────────────────────────────
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fin = v => typeof v === 'number' && Number.isFinite(v);
  const money = v => Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const usd = v => (fin(v) ? (v < 0 ? '-$' : '$') + money(v) : '—');
  const pnl = v => (fin(v) ? (v > 0 ? '+$' : v < 0 ? '-$' : '$') + money(v) : '—');
  const pct = (v, d = 1) => (fin(v) ? v.toFixed(d) + '%' : '—');
  const spct = (v, d = 1) => (fin(v) ? (v > 0 ? '+' : '') + v.toFixed(d) + '%' : '—');
  const tone = v => (fin(v) ? (v > 0 ? 'mc-up' : v < 0 ? 'mc-down' : '') : '');
  const exName = ex => EX_LABEL[ex] || ex;
  const pair = s => { const m = String(s || '').match(/^(.+?)(USDT|USDC|USD)$/); return m ? `${m[1]}/${m[2]}` : s; };
  function price(v) {
    if (!fin(v)) return '—';
    const a = Math.abs(v);
    const d = a >= 1000 ? 1 : a >= 100 ? 2 : a >= 1 ? 4 : 6;
    return v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function ago(s) {
    if (!fin(s)) return 'never';
    if (s < 60) return Math.max(0, Math.round(s)) + 's ago';
    if (s < 3600) return Math.floor(s / 60) + 'm ago';
    if (s < 86400) return Math.floor(s / 3600) + 'h ago';
    return Math.floor(s / 86400) + 'd ago';
  }
  const sinceIso = iso => (iso ? (data.server_time - Date.parse(iso) / 1000) : null);

  // ── Data ───────────────────────────────────────────────────
  async function load() {
    try {
      data = await apiFetch('/mission/summary');
      allowed = true;
      $('mcNotch').hidden = false;
      if ($('mcMsg').classList.contains('mc-down')) note('');   // clear an old error; keep "Trade added." etc.
      watchJournal();
    } catch (e) {
      if (e.status === 403 || e.status === 404) {   // not the owner account: no Mission Control
        allowed = false;
        data = null;
        close();
        $('mcNotch').hidden = true;
        stop();
        return;
      }
      note('Could not refresh: ' + e.message, true);
    }
    renderNotch();
    if (isOpen) render();
  }

  /** A close was logged since the last refresh: reload the dashboard so it shows up there too. */
  function watchJournal() {
    const ids = new Set(((data.journal && data.journal.recent) || []).filter(j => j.status === 'logged').map(j => j.id));
    const fresh = seenJournal && [...ids].some(id => !seenJournal.has(id));
    seenJournal = ids;
    if (fresh) refreshDashboard();
  }
  function refreshDashboard() {
    if (typeof loadDashboard === 'function') loadDashboard().catch(() => {});
  }

  function schedule() {
    stop();
    timer = setInterval(load, isOpen ? OPEN_MS : CLOSED_MS);
  }
  function stop() { clearInterval(timer); timer = null; }

  function note(t, bad) {
    const el = $('mcMsg');
    el.textContent = t || '';
    el.className = 'mc-msg' + (bad ? ' mc-down' : '');
  }

  // ── Open / close ───────────────────────────────────────────
  function open() {
    if (!allowed) return;
    isOpen = true;
    $('mcScreen').classList.add('mc-open');
    $('mcScreen').setAttribute('aria-hidden', 'false');
    $('mcBackdrop').classList.add('active');
    $('mcNotch').classList.add('mc-notch-away');
    document.body.style.overflow = 'hidden';
    render();
    load();
    schedule();
  }
  function close() {
    if (!isOpen) return;
    isOpen = false;
    $('mcScreen').classList.remove('mc-open');
    $('mcScreen').setAttribute('aria-hidden', 'true');
    $('mcBackdrop').classList.remove('active');
    $('mcNotch').classList.remove('mc-notch-away');
    document.body.style.overflow = '';
    if (allowed) schedule();
  }

  // ── Notch ──────────────────────────────────────────────────
  function renderNotch() {
    const b = $('mcBadge');
    const p = $('mcNotchPnl');
    const na = $('mcNotchAlert');
    const ac = $('mcAlertsCount');
    const n = data ? alertsOpen(data.alerts).length : 0;
    na.hidden = !n;
    na.textContent = n > 1 ? '! ' + n : '!';
    na.title = n ? `${n} alert(s) need you` : '';
    ac.hidden = !n;
    $('mcNotch').classList.toggle('mc-notch-alarm', n > 0);
    ac.textContent = n;
    if (!data) { b.hidden = true; p.hidden = true; return; }
    const t = data.totals;
    b.hidden = false;
    b.textContent = t.open;
    b.className = 'mc-notch-badge' + (t.at_risk ? ' mc-badge-risk' : '');
    b.title = `${t.open} open trade(s)` + (t.at_risk ? `, ${t.at_risk} near liquidation` : '');
    p.hidden = !t.open;
    p.textContent = pnl(t.upnl);
  }

  // ── Render ─────────────────────────────────────────────────
  function render() {
    syncViewToggle();
    if (!data) { $('mcBody').innerHTML = '<div class="mc-empty">Loading…</div>'; return; }
    const d = new Date(data.server_time * 1000);
    $('mcUpdated').textContent = 'Updated ' + d.toLocaleTimeString();
    $('mcBody').innerHTML = alertStrip(data.alerts) + deck(data)
      + (view === 'table' ? tableView(data) : lanes(data))
      + journalStrip(data.journal);
  }

  function syncViewToggle() {
    document.querySelectorAll('#mcView [data-view]').forEach(b => {
      const on = b.dataset.view === view;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  // Deck: figures mirrored around the gauge, then the two margin splits
  function deck(s) {
    const t = s.totals;
    const assets = s.assets.length;
    const fig = (label, val, sub, cls = '') =>
      `<div class="mc-fig"><div class="mc-fig-label">${label}</div><div class="mc-fig-val ${cls}">${val}</div><div class="mc-fig-sub">${sub}</div></div>`;
    return `<section class="mc-deck">
      <div class="mc-deck-side mc-deck-left">
        ${fig('Open trades', t.open, `${t.longs} long, ${t.shorts} short${t.at_risk ? `, <span class="mc-down">${t.at_risk} at risk</span>` : ''}`)}
        ${fig('Margin in use', usd(t.margin), `on ${s.accounts.filter(a => a.open).length} of ${s.accounts.length} accounts`)}
      </div>
      ${gauge(t.closest, s.thresholds)}
      <div class="mc-deck-side mc-deck-right">
        ${fig('Unrealized P&amp;L', pnl(t.upnl), `ROE on margin ${spct(t.roe_pct)}`, tone(t.upnl))}
        ${fig('Notional exposure', usd(t.notional), `${assets} asset${assets === 1 ? '' : 's'}, at est. mark`)}
      </div>
      <div class="mc-splits">
        ${split('Margin by account', s.accounts.filter(a => a.margin > 0).map(a => ({ name: a.name, v: a.margin })), t.margin)}
        ${split('Margin by asset', s.assets.map(a => ({ name: a.asset, v: a.margin })), t.margin)}
      </div>
    </section>`;
  }

  /** Half-dial: how far the riskiest trade is from liquidation. Ticks at the danger / warn lines. */
  function gauge(c, th) {
    const R = 74, CX = 90, CY = 86;
    const at = f => {                     // f in [0,1] along the arc, left (0) to right (1)
      const a = Math.PI * (1 - f);
      return [CX + R * Math.cos(a), CY - R * Math.sin(a)];
    };
    const arc = f => { const [x, y] = at(f); return `M ${CX - R} ${CY} A ${R} ${R} 0 0 1 ${x.toFixed(2)} ${y.toFixed(2)}`; };
    const tick = (v, cls) => {
      const f = Math.min(1, v / GAUGE_FULL);
      const a = Math.PI * (1 - f);
      const [x1, y1] = [CX + (R - 11) * Math.cos(a), CY - (R - 11) * Math.sin(a)];
      const [x2, y2] = [CX + (R + 6) * Math.cos(a), CY - (R + 6) * Math.sin(a)];
      return `<line class="mc-g-tick ${cls}" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"/>`;
    };
    const has = c && fin(c.liq_distance_pct);
    const f = has ? Math.max(0.015, Math.min(1, c.liq_distance_pct / GAUGE_FULL)) : 0;
    const risk = has ? c.risk : 'unknown';
    return `<div class="mc-gauge mc-gauge-${risk}" role="img" aria-label="${has ? `Closest trade is ${pct(c.liq_distance_pct)} from liquidation` : 'No liquidation price yet'}">
      <svg viewBox="0 0 180 100" aria-hidden="true">
        <path class="mc-g-track" d="${arc(1)}"/>
        ${has ? `<path class="mc-g-fill" d="${arc(f)}"/>` : ''}
        ${tick(th ? th.danger_pct : 5, 'mc-risk-danger')}${tick(th ? th.warn_pct : 15, 'mc-risk-warn')}
      </svg>
      <div class="mc-g-read">
        <div class="mc-g-val mc-risk-${risk}">${has ? pct(c.liq_distance_pct) : '—'}</div>
        <div class="mc-g-label">${has ? 'to liquidation, closest trade' : 'no liquidation price yet'}</div>
        ${has ? `<div class="mc-g-who"><b>${esc(pair(c.symbol))}</b> <span class="mc-side-${esc(c.side)}">${esc(c.side)}</span> on ${esc(c.account)}</div>` : ''}
      </div>
    </div>`;
  }

  /** Stacked share bar + legend. Segments step down in accent strength, largest first. */
  function split(title, items, total) {
    const list = [...items].sort((a, b) => b.v - a.v);
    if (!list.length || !(total > 0)) {
      return `<div class="mc-split"><div class="mc-split-head"><span>${title}</span></div><div class="mc-split-bar mc-split-empty"></div><div class="mc-split-legend mc-mut">No margin in use</div></div>`;
    }
    const shade = i => [100, 62, 38, 22][Math.min(i, 3)];
    const seg = list.map((x, i) => `<span style="flex:${x.v};--mc-shade:${shade(i)}%" title="${esc(x.name)}: ${usd(x.v)}"></span>`).join('');
    const leg = list.map((x, i) => `<span class="mc-leg"><i style="--mc-shade:${shade(i)}%"></i>${esc(x.name)} <b>${pct(x.v / total * 100, 0)}</b></span>`).join('');
    return `<div class="mc-split"><div class="mc-split-head"><span>${title}</span><span class="mc-mut">${usd(total)}</span></div>
      <div class="mc-split-bar">${seg}</div><div class="mc-split-legend">${leg}</div></div>`;
  }

  // ── Lanes: one column per account ──────────────────────────
  const FEED_TEXT = { live: 'Live', stale: 'Stale', error: 'Error', no_feed: 'No feed', manual: 'By hand' };

  function sortByRisk(list) {
    return [...list].sort((a, b) => (RISK_ORDER[a.risk] - RISK_ORDER[b.risk])
      || ((a.liq_distance_pct ?? 1e9) - (b.liq_distance_pct ?? 1e9)));
  }

  function lanes(s) {
    const cols = Math.max(1, Math.min(4, s.accounts.length));
    const same = (x, y) => String(x || '').toLowerCase() === String(y || '').toLowerCase();   // server matches names case-insensitively
    const body = s.accounts.map(a => lane(a, sortByRisk(s.positions.filter(p => same(p.account, a.name) && p.exchange === a.exchange)), s.totals.margin)).join('');
    return `<section class="mc-lanes" style="--mc-cols:${cols};--mc-cols-mid:${Math.min(2, cols)}">${body}</section>`;
  }

  function lane(a, list, totalMargin) {
    const f = a.feed;
    const showAge = f.status !== 'no_feed' && f.status !== 'manual';
    const share = totalMargin > 0 ? a.margin / totalMargin * 100 : 0;
    const canAdd = f.status === 'no_feed' || f.status === 'manual';
    let empty = '';
    if (!list.length) {
      if (f.status === 'no_feed') empty = `Not connected yet. ${f.via === 'api' ? 'Add an API key' : 'Open the exchange page with Illustrade Reader'}, or add trades by hand.`;
      else if (f.status === 'error') empty = esc(f.error || 'The last read failed.');
      else if (f.status === 'stale') empty = `No report for ${ago(f.age_seconds).replace(' ago', '')}. Check that the exchange page is still open.`;
      else empty = 'Flat. No open trades.';
    }
    return `<article class="mc-lane mc-lane-${f.status}${list.length ? '' : ' mc-lane-flat'}">
      <header class="mc-lane-head">
        <div class="mc-lane-id">
          <span class="mc-led" aria-hidden="true"></span>
          <span class="mc-lane-name">${esc(a.name)}</span>
          ${a.name.toLowerCase().includes(exName(a.exchange).toLowerCase()) ? '' : `<span class="mc-chip">${esc(exName(a.exchange))}</span>`}
          ${a.unlisted ? '<span class="mc-chip mc-chip-warn" title="Seen in the data but not in your account list">unlisted</span>' : ''}
        </div>
        <span class="mc-feed">${FEED_TEXT[f.status]}${f.paused ? ' (paused)' : ''}${showAge ? ' ' + ago(f.age_seconds) : ''}</span>
      </header>
      <dl class="mc-lane-stats">
        <div><dt>Trades</dt><dd>${a.open}</dd></div>
        <div><dt>Margin</dt><dd>${usd(a.margin)}</dd></div>
        <div><dt>uPnL</dt><dd class="${tone(a.upnl)}">${a.open ? pnl(a.upnl) : '—'}</dd></div>
      </dl>
      <div class="mc-share" title="${pct(share, 0)} of all margin in use"><span style="width:${share.toFixed(1)}%"></span></div>
      <div class="mc-lane-body">
        ${list.length ? list.map(card).join('') : `<p class="mc-lane-empty">${empty}</p>`}
        ${canAdd ? `<button class="mc-lane-add" type="button" data-add-acc="${esc(a.name)}" data-add-ex="${esc(a.exchange)}">+ Add trade by hand</button>` : ''}
      </div>
    </article>`;
  }

  function liqBar(p) {
    if (!fin(p.liq_distance_pct)) return '<div class="mc-liq-row"><div class="mc-bar"></div><span class="mc-mut">no liq price</span></div>';
    const w = Math.max(3, Math.min(100, p.liq_distance_pct / GAUGE_FULL * 100));
    return `<div class="mc-liq-row"><div class="mc-bar"><span class="mc-bar-fill mc-risk-bg-${p.risk}" style="width:${w.toFixed(0)}%"></span></div>
      <span class="mc-risk-${p.risk}">${pct(p.liq_distance_pct)}${p.liq_estimated ? ' est.' : ''}</span></div>`;
  }

  function manualActs(p) {
    if (closeArmed.has(p.id)) {
      return `<div class="mc-acts mc-acts-armed">
        <button class="btn btn-primary btn-sm" data-mlog="${p.id}" title="Write it to the journal at the live price">Log &amp; close</button>
        <button class="btn btn-ghost btn-sm mc-danger" data-mremove="${p.id}" title="Close without logging, for example a duplicate">Remove</button>
        <button class="btn btn-ghost btn-sm" data-mcancel="${p.id}">Keep</button></div>`;
    }
    return `<div class="mc-acts"><button class="btn btn-ghost btn-sm" data-medit="${p.id}">Edit</button>
      <button class="btn btn-ghost btn-sm" data-mclose="${p.id}">Close</button></div>`;
  }

  // ── Ladder plan check (server: ladder_check.py) ──────────────
  const openChecks = new Set();   // position ids whose checklist is expanded (survives refreshes)
  const dollars = v => (fin(v) ? '$' + price(v) : '—');

  function checkValue(c, side) {
    const v = side === 'expected' ? c.expected : c.actual;
    if (c.key === 'next_entry') return fin(v.count) ? `${v.count} order${v.count === 1 ? '' : 's'}` : '—';
    if (fin(v.margin)) return usd(v.margin);
    if (fin(v.price)) return dollars(v.price);
    const parts = [];
    if (fin(v.max)) parts.push('≤ ' + (c.key === 'budget' ? usd(v.max) : dollars(v.max)));
    if (fin(v.min)) parts.push('≥ ' + dollars(v.min));
    if (fin(v.below)) parts.push('below ' + dollars(v.below));
    if (fin(v.above)) parts.push('above ' + dollars(v.above));
    return parts.join(', ') || '—';
  }

  const UNVERIFIED = ['Not readable', 'Verify manually'];

  function planCheck(p) {
    const r = p.plan_check;
    if (!r) return '';
    const stage = r.legacy ? 'Legacy' : r.unplanned ? 'Unplanned size' : `E${r.stage} of ${r.stages}`;
    const bad = r.checks.filter(c => c.status !== 'OK' && !UNVERIFIED.includes(c.status)).length;
    const unseen = r.checks.filter(c => UNVERIFIED.includes(c.status)).length;
    const verdict = r.legacy ? 'not graded' : r.unplanned ? ''
      : [bad ? `${bad} to fix` : '', unseen ? `${unseen} unverified` : ''].filter(Boolean).join(', ') || 'all OK';
    let body;
    if (r.legacy) {
      body = `<p class="mc-plan-note">This size fits no ${esc(r.plan)} stage when first seen, so this trade is not graded.</p>`;
    } else if (r.unplanned) {
      const u = r.unplanned_margin;
      body = `<p class="mc-plan-note">Margin ${usd(u.actual)} matches no stage of ${esc(r.plan)} (${u.expected.map(usd).join(', ')}). Nothing else is graded.</p>`;
    } else {
      const rows = r.checks.map(c => `<li class="mc-check mc-check-${c.status.toLowerCase().replace(/ /g, '-')}">
        <div class="mc-check-top"><span>${esc(c.label)}</span><b>${esc(c.status)}</b></div>
        <div class="mc-check-vals">expected ${checkValue(c, 'expected')} · actual ${checkValue(c, 'actual')}</div>
        ${c.reason ? `<div class="mc-check-why">${esc(c.reason)}</div>` : ''}</li>`).join('');
      const next = r.projection.map(e => `<li><b>E${e.entry_no}</b> ${dollars(e.price)} for ${usd(e.margin)}
        <span class="mc-mut">avg ${dollars(e.avg_after)}, liq ${dollars(e.liq_after)}</span></li>`).join('');
      body = `<ul class="mc-checks">${rows}</ul>
        ${r.topup > 0 ? `<div class="mc-plan-note">${usd(r.topup)} added margin is not counted as an entry.</div>` : ''}
        ${next ? `<div class="mc-plan-sub">Projected next entries</div><ul class="mc-proj">${next}</ul>` : ''}
        ${fin(r.sl_projected) ? `<div class="mc-plan-note">SL after E${r.stages}: ${dollars(r.sl_projected)}</div>` : ''}`;
    }
    return `<details class="mc-plan mc-plan-${esc(r.badge)}" data-plan="${p.id}"${openChecks.has(String(p.id)) ? ' open' : ''}>
      <summary><span class="mc-plan-badge">${stage}</span><span class="mc-plan-verdict">${verdict}</span></summary>
      ${body}
    </details>`;
  }

  function onPlanToggle(e) {
    const id = e.target.dataset && e.target.dataset.plan;
    if (id === undefined) return;
    if (e.target.open) openChecks.add(id); else openChecks.delete(id);
  }

  function card(p) {
    const nx = p.next_entry;
    const lev = fin(p.leverage) ? p.leverage + 'x' : '';
    const result = p.price_missing
      ? '<span class="mc-mut" title="No live price for this symbol right now">no price</span>'
      : `<span class="${tone(p.unrealized_pnl)}">${pnl(p.unrealized_pnl)}</span><span class="mc-roe ${tone(p.roe_pct)}">${spct(p.roe_pct)}</span>`;
    const ladder = p.ladder ? `E${p.ladder.filled}/${p.ladder.total}` : (p.pending_entries.length ? `${p.pending_entries.length} pending` : '');
    const fresh = p.manual ? 'by hand' : (p.stale ? '<span class="mc-risk-warn">stale</span>' : ago(p.age_seconds));
    return `<div class="mc-card mc-card-${p.risk}">
      <div class="mc-card-top">
        <span class="mc-sym">${esc(pair(p.symbol))}</span>
        <span class="mc-side mc-side-${esc(p.side)}">${esc(p.side)} ${lev}</span>
      </div>
      <div class="mc-card-pnl">${result}</div>
      ${liqBar(p)}
      <dl class="mc-card-grid">
        <div><dt>Avg</dt><dd>${price(p.avg_entry)}</dd></div>
        <div><dt>Mark</dt><dd>${price(p.mark_est)}</dd></div>
        <div><dt>Margin</dt><dd>${usd(p.margin)}</dd></div>
        <div><dt>Liq</dt><dd>${price(p.liq_price)}</dd></div>
        <div><dt>Next entry</dt><dd>${nx ? `${price(nx.price)} <span class="mc-mut">${pct(nx.distance_pct, 1)}</span>` : '—'}</dd></div>
        <div><dt>TP / SL</dt><dd>${price(p.tp_price)} / ${price(p.sl_price)}</dd></div>
      </dl>
      ${planCheck(p)}
      <div class="mc-card-foot">
        <span>${ladder ? `<b class="mc-ladder">${ladder}</b> ` : ''}<span class="mc-mut">${fresh}</span></span>
        ${p.manual ? manualActs(p) : ''}
      </div>
    </div>`;
  }

  // ── Table view: every trade in one list ─────────────────────
  function tableView(s) {
    return tradesTable(s.positions) + assetsTable(s.assets);
  }

  function tradesTable(list) {
    if (!list.length) {
      return `<div class="mc-empty">No open trades on any connected account.
        Accounts marked "No feed" are not reporting yet, so they may still hold trades.</div>`;
    }
    const rows = sortByRisk(list).map(p => {
      const nx = p.next_entry;
      return `<tr class="mc-row-${p.risk}">
        <td><b>${esc(p.account)}</b><div class="mc-sub">${esc(exName(p.exchange))}</div></td>
        <td><b>${esc(pair(p.symbol))}</b></td>
        <td><span class="mc-side mc-side-${esc(p.side)}">${esc(p.side)}</span><div class="mc-sub">${fin(p.leverage) ? p.leverage + 'x' : ''} ${esc(p.margin_mode || '')}</div></td>
        <td class="num">${usd(p.margin)}</td>
        <td class="num">${p.price_missing ? '<span class="mc-mut">no price</span>' : `<span class="${tone(p.unrealized_pnl)}">${pnl(p.unrealized_pnl)}</span><div class="mc-sub ${tone(p.roe_pct)}">${spct(p.roe_pct)}</div>`}</td>
        <td class="num">${price(p.avg_entry)}<div class="mc-sub">mark ${price(p.mark_est)}</div></td>
        <td class="num">${price(p.liq_price)}${p.liq_estimated ? '<div class="mc-sub">est.</div>' : ''}</td>
        <td class="mc-liq">${liqBar(p)}</td>
        <td>${p.ladder ? `<span class="mc-ladder">E${p.ladder.filled}/${p.ladder.total}</span><div class="mc-sub">${esc(p.ladder.preset)}</div>` : (p.pending_entries.length ? `${p.pending_entries.length} pending` : '<span class="mc-mut">—</span>')}</td>
        <td class="num">${nx ? price(nx.price) + `<div class="mc-sub">${pct(nx.distance_pct, 2)} away</div>` : '<span class="mc-mut">—</span>'}</td>
        <td class="num">${price(p.tp_price)}<div class="mc-sub">SL ${price(p.sl_price)}</div></td>
        <td>${p.manual ? manualActs(p) : (p.stale ? '<span class="mc-risk-warn">stale</span>' : '<span class="mc-mut">' + ago(p.age_seconds) + '</span>')}</td>
      </tr>`;
    }).join('');
    return `<div class="mc-wrap"><table class="mc-table"><thead><tr>
        <th>Account</th><th>Symbol</th><th>Side</th><th class="num">Margin</th><th class="num">uPnL / ROE</th>
        <th class="num">Avg / mark</th><th class="num">Liq</th><th>To liq</th><th>Ladder</th>
        <th class="num">Next entry</th><th class="num">TP / SL</th><th>Data</th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  function assetsTable(list) {
    if (!list.length) return '';
    const rows = list.map(a => `<tr>
      <td><b>${esc(a.asset)}</b></td><td class="num">${a.open}</td>
      <td>${a.longs} long / ${a.shorts} short</td><td>${a.accounts.map(esc).join(', ')}</td>
      <td class="num">${usd(a.margin)}</td>
      <td class="num"><span class="${tone(a.upnl)}">${pnl(a.upnl)}</span></td>
      <td class="num">${usd(a.notional)}</td>
      <td class="num">${a.closest ? `<span class="mc-risk-${a.closest.risk}">${pct(a.closest.liq_distance_pct)}</span>` : '—'}</td>
    </tr>`).join('');
    return `<div class="mc-wrap"><table class="mc-table"><thead><tr>
      <th>Asset</th><th class="num">Trades</th><th>Direction</th><th>Accounts</th>
      <th class="num">Margin</th><th class="num">uPnL</th><th class="num">Notional</th><th class="num">Closest liq</th>
    </tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  // ── Journal strip ──────────────────────────────────────────
  const METHOD_TEXT = { exchange: 'exact', estimate: 'estimated', manual: 'by hand' };

  function journalStrip(j) {
    if (!j) return '';
    const items = j.recent.map(r => {
      if (r.status !== 'logged') {
        return `<li class="mc-log mc-log-off"><span class="mc-log-main">${esc(r.symbol || 'Trade')}${r.side ? ` <span class="mc-side-${esc(r.side)}">${esc(r.side)}</span>` : ''} <span class="mc-mut">${r.status === 'undone' ? 'undone' : 'deleted from journal'}</span></span>
          <span class="mc-log-meta">${esc(r.account)}</span></li>`;
      }
      return `<li class="mc-log">
        <span class="mc-log-main"><b>${esc(r.symbol)}</b> <span class="mc-side-${esc(r.side)}">${esc(r.side)}</span>
          <span class="${tone(r.pnl)}">${pnl(r.pnl)}</span>${fin(r.roe) ? ` <span class="mc-mut">${spct(r.roe)}</span>` : ''}</span>
        <span class="mc-log-meta">${esc(r.account)}, ${METHOD_TEXT[r.method] || r.method}, ${ago(sinceIso(r.closed_at))}</span>
        <button class="mc-log-undo" type="button" data-undo="${r.id}" title="Delete this trade from the journal">Undo</button>
      </li>`;
    }).join('');
    return `<section class="mc-journal">
      <label class="mc-switch">
        <input type="checkbox" id="mcAutoLog" ${j.enabled ? 'checked' : ''}>
        <span class="mc-switch-ui" aria-hidden="true"></span>
        <span class="mc-switch-text"><b>Log closed trades automatically</b>
          <span>${j.enabled ? 'Every close on these accounts goes to your journal.' : 'Off. Closes are not written to your journal.'}</span></span>
      </label>
      ${items ? `<ul class="mc-logs">${items}</ul>` : `<p class="mc-logs-empty">${j.enabled ? 'Waiting for the next close.' : 'Switch it on to start logging.'}</p>`}
    </section>`;
  }

  async function setAutoLog(on) {
    try {
      data.journal = await apiFetch('/mission/journal', { method: 'PUT', body: JSON.stringify({ enabled: on }) });
      note(on ? 'Closed trades will be logged from now on.' : 'Automatic logging is off.');
    } catch (e) { note('Could not change it: ' + e.message, true); }
    render();
  }

  async function undoLog(id) {
    try {
      data.journal = await apiFetch(`/mission/journal/${id}/undo`, { method: 'POST' });
      note('Trade removed from the journal.');
      refreshDashboard();
    } catch (e) { note('Could not undo: ' + e.message, true); }
    render();
  }

  // ── Phone / text alerts ────────────────────────────────────
  const ALERT_KIND = { missing: 'Entry not placed', near: 'Near entry', blind: 'Near entry, unverified',
    sl: 'Stop loss', tp: 'Take profit', liq: 'Liquidation', stale: 'Feed silent' };
  let alertCfg = null;   // alert settings being edited

  const alertsOpen = a => ((a && a.active) || []).filter(x => !x.acked);

  /** Server errors: a 422 detail list becomes its first readable message. */
  function errText(err) {
    const m = String((err && err.message) || err || '');
    if (m.startsWith('[')) {
      try { const j = JSON.parse(m); return j.map(x => String(x.msg || '').replace(/^Value error, /, '')).filter(Boolean).join('; ') || m; }
      catch (_) { /* not JSON */ }
    }
    return m;
  }

  function alertStrip(a) {
    if (!a) return '';
    const live = a.active || [];
    let head = '';
    if (!a.enabled || !a.engine) {
      const why = !a.enabled ? 'Phone and text alerts are off.'
        : 'Alerts are on, but this server does not send them (ALERTS_ENABLED is not set here).';
      head = `<div class="mc-alert-off"><span>${why}</span>
        <button type="button" class="btn btn-ghost btn-sm" data-open-alerts>Set up alerts</button></div>`;
    }
    if (!live.length) return head ? `<section class="mc-alerts">${head}</section>` : '';
    const items = live.map(x => `<li class="mc-alert mc-alert-${x.calling ? 'call' : 'text'}${x.acked ? ' mc-alert-acked' : ''}">
        <span class="mc-alert-icon" aria-hidden="true">${x.calling ? '&#9742;' : '&#9993;'}</span>
        <span class="mc-alert-main"><b>${esc(x.title)}</b><span>${esc(x.message)}</span></span>
        <span class="mc-alert-meta">${esc(ALERT_KIND[x.kind] || x.kind)} &middot; ${ago(sinceIso(x.first_seen))}${x.texts ? ' &middot; texted' : ''}${x.calls ? ` &middot; urgent ${x.calls}x` : ''}</span>
        ${x.acked ? '<span class="mc-alert-ackd">Acknowledged</span>'
          : `<button type="button" class="btn btn-ghost btn-sm" data-ack="${x.id}" title="Stop calls and texts for this alert">Acknowledge</button>`}
      </li>`).join('');
    const open = alertsOpen(a).length;
    return `<section class="mc-alerts">${head}
      <div class="mc-alerts-head"><b>Alerts</b><span class="mc-mut">${open} need you, ${live.length} open</span>
        ${open > 1 ? '<button type="button" class="mc-log-undo" data-ack-all>Acknowledge all</button>' : ''}</div>
      <ul class="mc-alert-list">${items}</ul></section>`;
  }

  async function openAlerts(force) {
    const el = $('mcAlerts');
    if (!el.hidden && !force) { el.hidden = true; return; }
    try { alertCfg = await apiFetch('/mission/alerts/settings'); }
    catch (e) { note('Could not load alert settings: ' + errText(e), true); return; }
    $('mcEditor').hidden = true;
    $('mcManual').hidden = true;
    el.hidden = false;
    renderAlerts();
  }

  function renderAlerts() {
    if (!alertCfg) return;
    const c = alertCfg;
    const a = (data && data.alerts) || {};
    const ch = a.channels || {};
    const dot = (ok, label) => `<span class="mc-al-ch"><i class="mc-ch-dot${ok ? ' mc-ch-on' : ''}"></i>${label}</span>`;
    const num = (k, label, unit, step) => `<label class="mc-mf"><span>${label}</span>
        <span class="mc-al-num"><input class="fib-input" type="number" data-ak="${k}" value="${esc(c[k])}" step="${step}" min="0"><em>${unit}</em></span></label>`;
    const tog = (k, label, sub) => `<label class="mc-switch mc-al-tog"><input type="checkbox" data-ak="${k}" ${c[k] ? 'checked' : ''}>
        <span class="mc-switch-ui" aria-hidden="true"></span><span class="mc-switch-text"><b>${label}</b>${sub ? `<span>${sub}</span>` : ''}</span></label>`;
    const chan = k => (c.text_channels || []).includes(k);
    const logs = (a.log || []).map(l => `<li class="${l.ok ? '' : 'mc-al-bad'}"><span>${new Date(l.at).toLocaleString()}</span>
        <b>${esc(l.action)}</b> <span class="mc-mut">${esc(l.channel)}</span> ${esc(l.message)}${l.error ? ` <em>${esc(l.error)}</em>` : ''}</li>`).join('');
    $('mcAlerts').innerHTML = `
      <div class="mc-mf-title">Phone and text alerts
        <span class="mc-sub">A call when an entry is missing and price is close to it, when the last entry has no stop loss, or when price nears liquidation. Texts for the rest.</span></div>
      ${tog('enabled', 'Alerts on', a.engine ? `This server checks every ${data ? data.poll_seconds : 15} s.`
        : 'Saved, but this server does not send. Set ALERTS_ENABLED=1 on Render.')}
      <div class="mc-al-channels">${dot(ch.telegram, 'Telegram (Prometheus)')}${dot(ch.call, ch.call_via === 'twilio' ? 'Phone calls (Twilio)' : 'Telegram calls (CallMeBot)')}${dot(ch.sms, 'SMS')}
        <span class="mc-mut">Green = set on the server${ch.telegram_user ? `, calls ring ${esc(ch.telegram_user)}` : ''}${ch.phone ? `, phone ${esc(ch.phone)}` : ''}. Save before testing.</span></div>
      <div class="mc-mf-grid">
        <label class="mc-mf"><span>Your phone <i>(Twilio SMS/calls only)</i></span><input class="fib-input" data-ak="phone" value="${esc(c.phone)}" placeholder="+13465550123" inputmode="tel" autocomplete="tel"></label>
        <div class="mc-mf"><span>Texts go to</span><span class="mc-al-chk">
          <label><input type="checkbox" data-chan="telegram" ${chan('telegram') ? 'checked' : ''}> Telegram</label>
          <label><input type="checkbox" data-chan="sms" ${chan('sms') ? 'checked' : ''}> SMS</label></span></div>
      </div>
      ${tog('calls', 'Urgent alerts', ch.call_via === 'callmebot' ? 'Your Telegram rings with a voice call. Acknowledge here to stop the repeats.' : ch.call_via === 'twilio' ? 'Phone call; press 1 on the call to stop the repeats.' : 'No call service set: urgent alerts repeat as Telegram messages until fixed or acknowledged.')}
      <div class="mc-mf-grid">
        ${num('near_text_pct', 'Text when price is within', '% of next entry', 0.1)}
        ${num('near_call_pct', 'Call if that entry is missing within', '%', 0.1)}
        ${num('liq_call_pct', 'Call when price is within', '% of liquidation', 0.1)}
        ${num('missing_grace_s', 'Text a missing entry or TP after', 'seconds', 10)}
        ${num('missing_call_after_s', 'Call if the entry is still missing after', 'seconds', 30)}
        ${num('sl_grace_s', 'Call for no SL after the last entry, after', 'seconds', 10)}
        ${num('stale_text_s', 'Text when a feed is silent for', 'seconds (0 = off)', 30)}
        ${num('call_repeat_s', 'Repeat an urgent alert every', 'seconds', 30)}
        ${num('call_max', 'Urgent repeats per alert, at most', 'times', 1)}
      </div>
      <div class="mc-al-togs">
        ${tog('order_in_place_text', 'Text when price nears an entry that is placed')}
        ${tog('tp_alerts', 'Text when the take profit is missing')}
        ${tog('notify_resolved', 'Text when an alert clears')}
      </div>
      <div class="mc-ed-actions">
        <button class="btn btn-ghost btn-sm" data-test="telegram" ${ch.telegram ? '' : 'disabled'}>Test Telegram</button>
        <button class="btn btn-ghost btn-sm" data-test="sms" ${ch.sms ? '' : 'disabled'}>Test SMS</button>
        <button class="btn btn-ghost btn-sm" data-test="call" ${ch.call ? '' : 'disabled'}>Test ${ch.call_via === 'twilio' ? 'phone' : 'Telegram'} call</button>
        <span style="flex:1"></span>
        <button class="btn btn-ghost btn-sm" id="mcAlCancel">Close</button>
        <button class="btn btn-primary btn-sm" id="mcAlSave">Save alerts</button>
      </div>
      ${logs ? `<details class="mc-al-log"><summary>Recent sends (${a.log.length})</summary><ul>${logs}</ul></details>` : ''}`;
  }

  function onAlertsInput(e) {
    const t = e.target;
    if (!alertCfg) return;
    if (t.dataset.chan) {
      const set = new Set(alertCfg.text_channels || []);
      if (t.checked) set.add(t.dataset.chan); else set.delete(t.dataset.chan);
      alertCfg.text_channels = [...set];
      return;
    }
    const k = t.dataset.ak;
    if (!k) return;
    if (t.type === 'checkbox') alertCfg[k] = t.checked;
    else if (t.type === 'number') alertCfg[k] = t.value === '' ? null : Number(t.value);
    else alertCfg[k] = t.value.trim();
  }

  async function onAlertsClick(e) {
    const t = e.target.closest('button');
    if (!t) return;
    if (t.id === 'mcAlCancel') { $('mcAlerts').hidden = true; return; }
    if (t.id === 'mcAlSave') {
      t.disabled = true;
      try {
        alertCfg = await apiFetch('/mission/alerts/settings', { method: 'PUT', body: JSON.stringify(alertCfg) });
        note(alertCfg.enabled ? 'Alerts saved and on.' : 'Alerts saved. They are switched off.');
        await load();
        renderAlerts();
      } catch (err) { note('Could not save alerts: ' + errText(err), true); t.disabled = false; }
      return;
    }
    if (t.dataset.test) {
      const which = t.dataset.test;
      t.disabled = true;
      try {
        await apiFetch('/mission/alerts/test', { method: 'POST', body: JSON.stringify({ channel: which }) });
        note(which === 'call' ? 'Test call requested: it should ring within a minute (CallMeBot queues calls).' : 'Test message sent.');
      } catch (err) { note('Test failed: ' + errText(err), true); }
      await load();
      renderAlerts();
    }
  }

  async function ackAlert(id) {
    try {
      data.alerts = await apiFetch(id ? `/mission/alerts/${id}/ack` : '/mission/alerts/ack-all', { method: 'POST' });
      note('Acknowledged: no more calls or texts for it until it happens again.');
    } catch (e) { note('Could not acknowledge: ' + errText(e), true); }
    renderNotch();
    render();
  }

  // ── Accounts editor ────────────────────────────────────────
  async function openEditor() {
    const ed = $('mcEditor');
    if (!ed.hidden) { ed.hidden = true; return; }
    try {
      const r = await apiFetch('/mission/accounts');
      draft = r.accounts.map(a => ({ ...a }));
    } catch (e) { note('Could not load accounts: ' + e.message, true); return; }
    $('mcManual').hidden = true;
    $('mcAlerts').hidden = true;
    ed.hidden = false;
    renderEditor();
  }

  function renderEditor() {
    const opts = sel => EXCHANGES.map(([v, l]) => `<option value="${v}"${v === sel ? ' selected' : ''}>${l}</option>`).join('');
    $('mcEditor').innerHTML = `
      <div class="mc-sub">Each name must match the device name set in that account's page reader or API key.</div>
      ${draft.map((a, i) => `<div class="mc-ed-row">
        <input class="fib-input" data-i="${i}" data-f="name" value="${esc(a.name)}" maxlength="40" placeholder="Account name" aria-label="Account name">
        <select class="fib-input" data-i="${i}" data-f="exchange" aria-label="Exchange">${opts(a.exchange)}</select>
        <button class="btn btn-ghost btn-sm" data-del="${i}" aria-label="Remove account">✕</button>
      </div>`).join('')}
      <div class="mc-ed-actions">
        <button class="btn btn-ghost btn-sm" id="mcEdAdd" ${draft.length >= 12 ? 'disabled' : ''}>+ Add account</button>
        <span style="flex:1"></span>
        <button class="btn btn-ghost btn-sm" id="mcEdCancel">Cancel</button>
        <button class="btn btn-primary btn-sm" id="mcEdSave">Save accounts</button>
      </div>`;
  }

  function onEditorInput(e) {
    const t = e.target;
    if (t.dataset.i === undefined) return;
    draft[+t.dataset.i][t.dataset.f] = t.value;
  }
  async function onEditorClick(e) {
    const t = e.target;
    if (t.dataset.del !== undefined) { draft.splice(+t.dataset.del, 1); renderEditor(); return; }
    if (t.id === 'mcEdAdd') { draft.push({ name: '', exchange: 'kcex' }); renderEditor(); return; }
    if (t.id === 'mcEdCancel') { $('mcEditor').hidden = true; return; }
    if (t.id === 'mcEdSave') {
      const clean = draft.map(a => ({ name: a.name.trim(), exchange: a.exchange })).filter(a => a.name);
      try {
        await apiFetch('/mission/accounts', { method: 'PUT', body: JSON.stringify({ accounts: clean }) });
        $('mcEditor').hidden = true;
        note('Accounts saved.');
        load();
      } catch (err) { note('Could not save: ' + err.message, true); }
    }
  }

  async function syncNow() {
    const b = $('mcSync');
    b.disabled = true;
    try { await apiFetch('/hub/sync', { method: 'POST' }); await load(); }
    catch (e) { note('Sync failed: ' + e.message, true); }
    finally { b.disabled = false; }
  }

  // ── Trades entered by hand ─────────────────────────────────
  function openManual(seed) {
    const accs = (data && data.accounts) || [];
    const first = accs.find(a => a.feed.status === 'no_feed' || a.feed.status === 'manual') || accs[0] || { name: '', exchange: 'kcex' };
    manualEdit = Object.assign({ account: first.name, exchange: first.exchange, symbol: '', side: 'long',
      leverage: '', avg_entry: '', margin: '', liq_price: '', tp_price: '', sl_price: '' }, seed || {});
    $('mcEditor').hidden = true;
    $('mcAlerts').hidden = true;
    $('mcManual').hidden = false;
    renderManual();
  }

  function renderManual() {
    const m = manualEdit;
    const accs = (data && data.accounts) || [];
    const accOpts = accs.map(a => `<option value="${esc(a.name)}" data-ex="${esc(a.exchange)}"${a.name === m.account ? ' selected' : ''}>${esc(a.name)} (${esc(exName(a.exchange))})</option>`).join('');
    const f = (k, label, ph, req) => `<label class="mc-mf"><span>${label}${req ? '' : ' <i>(optional)</i>'}</span>
      <input class="fib-input" data-mf="${k}" type="${k === 'symbol' ? 'text' : 'number'}" step="any" min="0" placeholder="${ph}" value="${esc(m[k] ?? '')}"></label>`;
    $('mcManual').innerHTML = `
      <div class="mc-mf-title">${m.id ? 'Edit trade' : 'Add trade by hand'} <span class="mc-sub">Live price keeps its P&amp;L and distance to liquidation current. Update it here when you add an entry.</span></div>
      <div class="mc-mf-grid">
        <label class="mc-mf"><span>Account</span><select class="fib-input" data-mf="account">${accOpts}</select></label>
        ${f('symbol', 'Symbol', 'BTCUSDT', true)}
        <label class="mc-mf"><span>Side</span><select class="fib-input" data-mf="side">
          <option value="long"${m.side === 'long' ? ' selected' : ''}>Long</option><option value="short"${m.side === 'short' ? ' selected' : ''}>Short</option></select></label>
        ${f('leverage', 'Leverage (x)', '5', true)}
        ${f('avg_entry', 'Avg entry price', '57,500', true)}
        ${f('margin', 'Margin ($)', '30', true)}
        ${f('liq_price', 'Liq price', 'blank = estimate', false)}
        ${f('tp_price', 'TP price', '', false)}
        ${f('sl_price', 'SL price', '', false)}
      </div>
      <div class="mc-ed-actions">
        <span class="mc-sub" id="mcMfErr"></span><span style="flex:1"></span>
        <button class="btn btn-ghost btn-sm" id="mcMfCancel">Cancel</button>
        <button class="btn btn-primary btn-sm" id="mcMfSave">${m.id ? 'Save changes' : 'Add trade'}</button>
      </div>`;
  }

  function onManualInput(e) {
    const t = e.target;
    if (!t.dataset.mf) return;
    manualEdit[t.dataset.mf] = t.value;
    if (t.dataset.mf === 'account') manualEdit.exchange = t.selectedOptions[0].dataset.ex;
  }

  async function onManualClick(e) {
    const t = e.target;
    if (t.id === 'mcMfCancel') { $('mcManual').hidden = true; manualEdit = null; return; }
    if (t.id !== 'mcMfSave') return;
    const m = manualEdit;
    const num = k => (m[k] === '' || m[k] == null ? null : Number(m[k]));
    const body = { account: m.account, exchange: m.exchange, symbol: String(m.symbol || '').trim().toUpperCase(), side: m.side,
      leverage: num('leverage'), avg_entry: num('avg_entry'), margin: num('margin'),
      liq_price: num('liq_price'), tp_price: num('tp_price'), sl_price: num('sl_price') };
    const bad = [!body.account && 'account', !body.symbol && 'symbol', !(body.leverage > 0) && 'leverage',
      !(body.avg_entry > 0) && 'entry price', !(body.margin > 0) && 'margin'].filter(Boolean);
    if (bad.length) { $('mcMfErr').textContent = 'Fill in: ' + bad.join(', '); $('mcMfErr').className = 'mc-sub mc-down'; return; }
    try {
      await apiFetch(m.id ? `/mission/manual/${m.id}` : '/mission/manual', { method: m.id ? 'PUT' : 'POST', body: JSON.stringify(body) });
      $('mcManual').hidden = true;
      manualEdit = null;
      note(m.id ? 'Trade updated.' : 'Trade added.');
      load();
    } catch (err) { $('mcMfErr').textContent = 'Could not save: ' + err.message; $('mcMfErr').className = 'mc-sub mc-down'; }
  }

  async function closeManual(id, logIt) {
    closeArmed.delete(id);
    try {
      await apiFetch(`/mission/manual/${id}${logIt ? '?log=true' : ''}`, { method: 'DELETE' });
      note(logIt ? 'Trade closed and logged to your journal.' : 'Trade removed.');
      if (logIt) refreshDashboard();
      load();
    } catch (err) { note('Could not close: ' + err.message, true); render(); }
  }

  async function onBodyClick(e) {
    const t = e.target.closest('button');
    if (!t) return;
    if (t.dataset.addAcc !== undefined) { openManual({ account: t.dataset.addAcc, exchange: t.dataset.addEx }); return; }
    if (t.dataset.undo) { undoLog(Number(t.dataset.undo)); return; }
    if (t.dataset.ack) { ackAlert(Number(t.dataset.ack)); return; }
    if (t.dataset.ackAll !== undefined) { ackAlert(null); return; }
    if (t.dataset.openAlerts !== undefined) { openAlerts(true); return; }
    if (t.dataset.medit) {
      const p = data.positions.find(x => String(x.id) === t.dataset.medit);
      if (p) openManual({ id: p.id, account: p.account, exchange: p.exchange, symbol: p.symbol, side: p.side,
        leverage: p.leverage, avg_entry: p.avg_entry, margin: p.margin,
        liq_price: p.liq_estimated ? '' : p.liq_price, tp_price: p.tp_price ?? '', sl_price: p.sl_price ?? '' });
      return;
    }
    if (t.dataset.mclose) {               // first click shows the choice: log it, or just remove it
      const id = Number(t.dataset.mclose);
      closeArmed.add(id);
      render();
      setTimeout(() => { if (closeArmed.delete(id) && isOpen) render(); }, 8000);
      return;
    }
    if (t.dataset.mcancel) { closeArmed.delete(Number(t.dataset.mcancel)); render(); return; }
    if (t.dataset.mlog) { closeManual(Number(t.dataset.mlog), true); return; }
    if (t.dataset.mremove) { closeManual(Number(t.dataset.mremove), false); }
  }

  function onBodyChange(e) {
    if (e.target.id === 'mcAutoLog') setAutoLog(e.target.checked);
  }

  function setView(v) {
    view = v === 'table' ? 'table' : 'lanes';
    try { localStorage.setItem('mc_view', view); } catch (_) { /* storage off */ }
    render();
  }

  // ── Wiring ─────────────────────────────────────────────────
  function init() {
    if (!$('mcScreen')) return;
    $('mcNotch').addEventListener('click', open);
    $('mcClose').addEventListener('click', close);
    $('mcHandle').addEventListener('click', close);
    $('mcBackdrop').addEventListener('click', close);
    $('mcSync').addEventListener('click', syncNow);
    $('mcEditAcc').addEventListener('click', openEditor);
    $('mcAlertsBtn').addEventListener('click', () => openAlerts());
    $('mcAlerts').addEventListener('input', onAlertsInput);
    $('mcAlerts').addEventListener('change', onAlertsInput);
    $('mcAlerts').addEventListener('click', onAlertsClick);
    $('mcAddTrade').addEventListener('click', () => openManual());
    $('mcView').addEventListener('click', e => { const b = e.target.closest('[data-view]'); if (b) setView(b.dataset.view); });
    $('mcManual').addEventListener('input', onManualInput);
    $('mcManual').addEventListener('change', onManualInput);
    $('mcManual').addEventListener('click', onManualClick);
    $('mcBody').addEventListener('click', onBodyClick);
    $('mcBody').addEventListener('change', onBodyChange);
    $('mcBody').addEventListener('toggle', onPlanToggle, true);   // toggle does not bubble
    $('mcEditor').addEventListener('input', onEditorInput);
    $('mcEditor').addEventListener('change', onEditorInput);
    $('mcEditor').addEventListener('click', onEditorClick);
    document.addEventListener('keydown', e => {
      if (e.key === 'Escape' && isOpen) { e.stopPropagation(); close(); }
    });
    document.addEventListener('illustrade:login', () => { load().then(() => allowed && schedule()); });
    document.addEventListener('illustrade:logout', () => {
      close(); stop(); allowed = false; data = null; seenJournal = null;
      $('mcNotch').hidden = true;
    });
    if (typeof getToken === 'function' && getToken()) load().then(() => allowed && schedule());
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
