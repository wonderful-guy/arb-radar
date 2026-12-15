/* arb-radar dashboard logic. Written by Roman Baranov.

   One data-source interface with two implementations:

     LiveSource    Server-Sent Events from the local Python server
     ReplaySource  the recorded demo.json, replayed in the browser on a loop

   Both hand the same frames to onFrame(), so every panel runs the same code
   whether the data is live or recorded. Frames only mark the page dirty; all
   DOM work happens once per animation frame in render().
*/
(() => {
  'use strict';

  const MODE = document.querySelector('meta[name="arb-radar-mode"]').content; // live | static
  const REPO = 'https://github.com/wonderful-guy/arb-radar';
  const REDUCED = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const COLORS = { ethereum: '#8ea2ff', base: '#4c8dff', arbitrum: '#5cc8ff', bnb: '#f5c84a', polygon: '#b07cff', optimism: '#ff6b7f' };
  const POS = '#2dd4a0', NEG = '#ff5c7a', WARN = '#f5b84a', ACCENT = '#5b7cff', MUTED = '#8a93a8', LINE = '#232b40';
  const KEEP = 90;          // points kept per chart series
  const WINDOW_MS = 240000; // time window of the line charts
  const EDGE_CAP = 40;      // bps, the edge chart is clipped here so one outlier cannot hide the rest

  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const NS = 'http://www.w3.org/2000/svg';
  function svg(tag, attrs = {}, ...kids) {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) el.setAttribute(k, v);
    for (const kid of kids) if (kid) el.append(kid);
    return el;
  }
  const short = (name) => name.replace('Uniswap', 'Uni').replace('PancakeSwap', 'Pancake').replace('SushiSwap', 'Sushi')
    .replace('Aerodrome', 'Aero').replace('Velodrome', 'Velo').replace('Slipstream', 'Slip').replace('QuickSwap', 'Quick');

  // ---- formatting ----------------------------------------------------------
  function usd(value, sign = false) {
    const v = Number(value);
    if (!Number.isFinite(v)) return '-';
    const a = Math.abs(v);
    const digits = a === 0 ? 2 : a < 0.01 ? 4 : a < 1 ? 3 : 2;
    const body = a.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
    return (v < 0 ? '-' : sign && v > 0 ? '+' : '') + '$' + body;
  }
  const bps = (v, d = 2) => (Number(v) > 0 ? '+' : '') + Number(v).toFixed(d);
  const cls = (v) => (Number(v) > 0 ? 'pos' : Number(v) < 0 ? 'neg' : 'muted');
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
  function compact(v) {
    const a = Math.abs(v);
    if (a >= 1e9) return (v / 1e9).toFixed(1) + 'B';
    if (a >= 1e6) return (v / 1e6).toFixed(1) + 'M';
    if (a >= 1e3) return (v / 1e3).toFixed(1) + 'k';
    return v.toFixed(a < 10 ? 2 : 0);
  }

  // ---- state ---------------------------------------------------------------
  const state = {
    frames: {},        // key -> latest frame ("dex:<chain>" or "cex")
    meta: {},
    chain: 'all',
    series: {},        // chain -> [{ts, block, edge, cands, net, gas}]
    history: {},       // opportunity id -> [{block, gross, gas, net}]
    spark: {},         // route id -> [edge bps]
    seen: {},          // route id -> last frame sequence it appeared in
    firstSeen: [],     // timestamps of newly seen candidates
    seq: 0,
    paused: false,
    held: {},          // frames received while paused
    sort: { key: 'net_usd', dir: -1 },
    filters: { dex: '', net: null, size: null },
    selected: null,    // id of the selected row
    detail: null,      // id shown in the full screen view
    detailLast: null,  // last known data of that id, kept after it disappears
    pair: null,
    connected: false,
    dirty: true,
    ready: false,
  };

  const dexFrames = () => Object.entries(state.frames).filter(([k]) => k.startsWith('dex:')).map(([, f]) => f);
  const viewFrames = () => dexFrames().filter((f) => state.chain === 'all' || f.chain === state.chain);
  function focusFrame() {
    // The chain used by single-chain panels (matrix, graph) while "All" is selected.
    const frames = viewFrames();
    if (!frames.length) return null;
    const sel = state.selected && frames.find((f) => state.selected.startsWith(f.chain + '|'));
    if (sel) return sel;
    const withOpps = frames.filter((f) => f.opportunities.length);
    return (withOpps.length ? withOpps : frames).slice().sort((a, b) => a.chain.localeCompare(b.chain))[0];
  }

  // ---- data sources --------------------------------------------------------
  class LiveSource {
    constructor(onFrame, onMeta, onStatus) { Object.assign(this, { onFrame, onMeta, onStatus }); }
    start() {
      const es = new EventSource('api/stream');
      es.onopen = () => this.onStatus(true);
      es.onerror = () => this.onStatus(false); // the browser reconnects by itself
      es.addEventListener('meta', (e) => this.onMeta(JSON.parse(e.data)));
      es.onmessage = (e) => this.onFrame(JSON.parse(e.data));
    }
  }

  class ReplaySource {
    constructor(onFrame, onMeta, onStatus) { Object.assign(this, { onFrame, onMeta, onStatus }); }
    async start() {
      try {
        const resp = await fetch('demo.json');
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        this.data = await resp.json();
      } catch (err) {
        this.onStatus(false);
        toast('Could not load the demo data: ' + err.message);
        return;
      }
      this.onMeta({ mode: 'static', recorded_at: this.data.recorded_at, chains: this.data.chains, duration_s: this.data.duration_s });
      this.onStatus(true);
      this.loop(true);
    }
    loop(first) {
      const frames = this.data.frames;
      // Warm start: show the first seconds at once so the page is never empty.
      const warm = first ? 14 : 0;
      let i = 0;
      while (i < frames.length && frames[i].t <= warm) this.onFrame(frames[i++]);
      const base = performance.now() - (i ? frames[i - 1].t : 0) * 1000;
      const step = () => {
        const now = (performance.now() - base) / 1000;
        while (i < frames.length && frames[i].t <= now) this.onFrame(frames[i++]);
        if (i >= frames.length) { setTimeout(() => this.loop(false), 1500); return; }
        setTimeout(step, Math.max(50, Math.min(1000, (frames[i].t - now) * 1000)));
      };
      step();
    }
  }

  // ---- frame intake --------------------------------------------------------
  function onFrame(frame) {
    const key = frame.type === 'cex' ? 'cex' : 'dex:' + frame.chain;
    if (state.paused) { state.held[key] = frame; return; }
    const prev = state.frames[key];
    state.frames[key] = frame;
    state.ready = true;
    if (frame.type === 'dex' && (!prev || prev.block !== frame.block)) trackDex(frame);
    state.dirty = true;
  }

  function trackDex(frame) {
    state.seq += 1;
    const opps = frame.opportunities;
    const nets = opps.map((o) => Number(o.net_usd));
    const edges = opps.map((o) => o.edge_bps).concat(frame.near.map((n) => n.edge_bps));
    const list = (state.series[frame.chain] ||= []);
    if (list.length && frame.block < list[list.length - 1].block) list.length = 0; // demo loop restarted
    list.push({
      ts: frame.timestamp ? frame.timestamp * 1000 : Date.now(), at: Date.now(), block: frame.block,
      edge: edges.length ? Math.max(...edges) : null,
      cands: opps.length, pos: nets.filter((n) => n > 0).length,
      net: nets.length ? Math.max(...nets) : null,
      gas: Number(frame.gas.two_hop_usd),
    });
    if (list.length > KEEP) list.shift();
    for (const o of opps) {
      if (!(o.id in state.seen)) state.firstSeen.push(Date.now());
      const hist = (state.history[o.id] ||= []);
      if (!hist.length || hist[hist.length - 1].block !== o.block) {
        hist.push({ block: o.block, gross: Number(o.gross_usd), gas: Number(o.gas_usd), net: Number(o.net_usd) });
        if (hist.length > KEEP) hist.shift();
      }
    }
    for (const r of opps.concat(frame.near)) {
      const sp = (state.spark[r.id] ||= []);
      sp.push(r.edge_bps);
      if (sp.length > 40) sp.shift();
      state.seen[r.id] = state.seq;
    }
    // Forget routes that have not been seen for a while.
    if (state.seq % 20 === 0) {
      for (const id of Object.keys(state.seen)) {
        if (state.seq - state.seen[id] > 120 && id !== state.detail) {
          delete state.seen[id]; delete state.spark[id]; delete state.history[id];
        }
      }
    }
  }

  function onMeta(meta) { state.meta = meta; state.dirty = true; renderBanner(); }
  function onStatus(ok) { state.connected = ok; state.dirty = true; }

  // ---- derived rows --------------------------------------------------------
  function oppRows() {
    const f = state.filters;
    let rows = viewFrames().flatMap((fr) => fr.opportunities);
    if (f.dex) rows = rows.filter((o) => o.hops.some((h) => h.dex === f.dex));
    if (f.net !== null) rows = rows.filter((o) => Number(o.net_usd) >= f.net);
    if (f.size !== null) rows = rows.filter((o) => Number(o.size_usd) >= f.size);
    const { key, dir } = state.sort;
    return rows.sort((a, b) => dir * (Number(a[key]) - Number(b[key])) || a.id.localeCompare(b.id));
  }
  function nearRows() {
    let rows = viewFrames().flatMap((fr) => fr.near.map((n) => ({ ...n, chain: fr.chain, near: true, block: fr.block })));
    if (state.filters.dex) rows = rows.filter((o) => o.hops.some((h) => h.dex === state.filters.dex));
    return rows.sort((a, b) => b.edge_bps - a.edge_bps).slice(0, 8);
  }
  const allRows = () => oppRows().concat(nearRows());
  const findRow = (id) => allRows().find((r) => r.id === id) || null;

  // ---- small render helpers --------------------------------------------------
  function tween(el, to, fmt) {
    // Count from the shown value to the new one, ease-out, about half a second.
    const from = Number(el.dataset.v ?? to);
    el.dataset.v = to;
    if (REDUCED || from === to || !Number.isFinite(from) || !Number.isFinite(to)) { el.textContent = fmt(to); return; }
    const start = performance.now();
    cancelAnimationFrame(el._raf);
    const step = (now) => {
      const p = Math.min(1, (now - start) / 500);
      el.textContent = fmt(from + (to - from) * (1 - Math.pow(1 - p, 3)));
      if (p < 1) el._raf = requestAnimationFrame(step);
    };
    el._raf = requestAnimationFrame(step);
  }

  function sparkline(values, color) {
    if (!values || values.length < 2) return '<svg class="spark" aria-hidden="true"></svg>';
    const lo = Math.min(...values, 0), hi = Math.max(...values, 0), span = hi - lo || 1;
    const pts = values.map((v, i) => `${(i / (values.length - 1) * 90 + 1).toFixed(1)},${(22 - (v - lo) / span * 20).toFixed(1)}`);
    const zero = (22 - (0 - lo) / span * 20).toFixed(1);
    return `<svg class="spark" viewBox="0 0 92 24" aria-hidden="true"><line x1="0" x2="92" y1="${zero}" y2="${zero}" stroke="${LINE}" stroke-dasharray="2 3"/><polyline fill="none" stroke="${color}" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round" points="${pts.join(' ')}"/><circle cx="${pts[pts.length - 1].split(',')[0]}" cy="${pts[pts.length - 1].split(',')[1]}" r="2" fill="${color}"/></svg>`;
  }

  function routeCell(r) {
    const toks = r.hops.map((h) => h.token_in).concat(r.hops[r.hops.length - 1].token_out);
    const dot = `<i class="dot show-s" style="background:${COLORS[r.chain] || MUTED}" title="${esc(r.chain)}"></i>`;
    const tokens = dot + toks.map((t) => `<span class="tok">${esc(t)}</span>`).join('<span class="arrow">→</span>');
    const chips = r.hops.map((h) => `<span class="dexchip">${esc(short(h.dex))} <small>${esc(h.variant)}</small></span>`).join('');
    const kind = r.kind === '2pool' ? '2 pools' : `${r.hops.length} hops`;
    return `<div class="route"><div class="route-tokens">${tokens}<span class="kind">${kind}</span></div><div class="route-dex">${chips}</div></div>`;
  }
  const chainBadge = (c) => `<span class="chain-badge"><i class="dot" style="background:${COLORS[c] || MUTED}"></i>${esc(c)}</span>`;

  // Keyed row sync with a FLIP slide: rows keep their DOM node, new rows flash.
  function syncRows(tbody, items, html, firstPaint) {
    const old = new Map();
    for (const tr of tbody.children) old.set(tr.dataset.id, tr.getBoundingClientRect().top);
    const keep = new Set();
    items.forEach((item, i) => {
      keep.add(item.id);
      let tr = tbody.querySelector(`tr[data-id="${CSS.escape(item.id)}"]`);
      if (!tr) {
        tr = document.createElement('tr');
        tr.dataset.id = item.id;
        tr.tabIndex = 0;
        tr.setAttribute('role', 'button');
        if (!firstPaint) tr.classList.add('flash');
      }
      tr.setAttribute('aria-label', `Open ${item.label} on ${item.chain} full screen`);
      tr.classList.toggle('sel', item.id === state.selected);
      const markup = html(item);
      if (tr._html !== markup) { tr.innerHTML = markup; tr._html = markup; }
      if (tbody.children[i] !== tr) tbody.insertBefore(tr, tbody.children[i] || null);
    });
    for (const tr of [...tbody.children]) if (!keep.has(tr.dataset.id)) tr.remove();
    if (REDUCED) return;
    for (const tr of tbody.children) {
      const before = old.get(tr.dataset.id);
      if (before === undefined) continue;
      const dy = before - tr.getBoundingClientRect().top;
      if (Math.abs(dy) < 1) continue;
      tr.classList.remove('moving');
      tr.style.transform = `translateY(${dy}px)`;
      requestAnimationFrame(() => { tr.classList.add('moving'); tr.style.transform = ''; });
    }
  }

  // ---- top bar ---------------------------------------------------------------
  function renderChains() {
    const nav = $('chains');
    const names = ['all', ...dexFrames().map((f) => f.chain).sort((a, b) => Object.keys(COLORS).indexOf(a) - Object.keys(COLORS).indexOf(b))];
    if (nav.dataset.names !== names.join()) {
      nav.dataset.names = names.join();
      nav.innerHTML = '<span class="slider" aria-hidden="true"></span>' + names.map((n, i) =>
        `<button type="button" data-chain="${n}" aria-pressed="false" data-tip="${n === 'all' ? 'All chains' : cap(n)} (key ${i + 1})">${n === 'all' ? '' : `<i class="dot" style="background:${COLORS[n]}"></i>`}${n === 'all' ? 'All chains' : cap(n)}</button>`).join('');
    }
    for (const b of nav.querySelectorAll('button')) {
      const on = b.dataset.chain === state.chain;
      b.setAttribute('aria-pressed', on);
      if (on) {
        const slider = nav.querySelector('.slider');
        slider.style.width = b.offsetWidth + 'px';
        slider.style.transform = `translateX(${b.offsetLeft}px)`;
      }
    }
  }

  function renderTop() {
    renderChains();
    const badge = $('mode-badge');
    const demo = state.meta.mode === 'demo' || state.meta.mode === 'static';
    badge.textContent = state.paused ? 'paused' : demo ? 'demo replay' : state.connected ? 'live' : 'connecting';
    badge.className = 'badge' + (state.paused ? ' paused' : !demo && state.connected ? ' live' : '');
    const frames = viewFrames();
    const f = state.chain === 'all' ? frames.slice().sort((a, b) => (state.series[b.chain]?.at(-1)?.at || 0) - (state.series[a.chain]?.at(-1)?.at || 0))[0] : frames[0];
    const blockEl = $('s-block');
    if (f) {
      const text = (state.chain === 'all' ? cap(f.chain).slice(0, 3) + ' ' : '') + '#' + f.block.toLocaleString('en-US');
      if (blockEl.dataset.t !== text) { blockEl.dataset.t = text; blockEl.innerHTML = `<span class="tick">${esc(text)}</span>`; }
      const gwei = Number(f.gas.base_gwei) + Number(f.gas.priority_gwei);
      $('s-gas').textContent = `${gwei < 1 ? gwei.toFixed(3) : gwei.toFixed(1)} gwei · ${usd(f.gas.two_hop_usd)}`;
    }
    const cut = Date.now() - 60000;
    state.firstSeen = state.firstSeen.filter((t) => t > cut);
    tween($('s-rate'), state.firstSeen.length, (v) => String(Math.round(v)));
    $('s-rpc').innerHTML = dexFrames().sort((a, b) => a.chain.localeCompare(b.chain)).map((fr) => {
      const r = fr.rpc || {};
      return `<i class="rpc-dot ${r.ok ? 'ok' : 'bad'}" data-tip="${esc(cap(fr.chain))}: ${esc(r.host || 'recorded')}\n${r.latency_ms || 0} ms, ${r.errors || 0} errors in ${r.requests || 0} requests"></i>`;
    }).join('');
  }

  function renderBanner() {
    const el = $('banner');
    if (MODE !== 'static' || !state.meta.recorded_at) { el.hidden = true; return; }
    const date = state.meta.recorded_at.slice(0, 10);
    el.hidden = false;
    el.innerHTML = `<strong>Demo:</strong> replaying recorded on-chain data from ${esc(date)}, ${esc((state.meta.chains || []).map(cap).join(', '))}. <a href="${REPO}">Run it locally</a> for live data.`;
  }

  // ---- KPI tiles -------------------------------------------------------------
  const KPI_DEFS = [
    ['best', 'Best net now', true], ['cands', 'Candidates this block'], ['beat', 'Beat gas'],
    ['life', 'Median lifetime'], ['pools', 'Pools watched'], ['dexes', 'DEXes covered'],
  ];
  function renderKpis() {
    const box = $('kpis');
    if (!box.children.length) {
      box.innerHTML = KPI_DEFS.map(([id, label, hero]) => `<div class="kpi${hero ? ' hero' : ''}"><div class="k">${label}</div><div class="v" id="k-${id}">-</div><div class="d" id="k-${id}-d">&nbsp;</div></div>`).join('');
    }
    const frames = viewFrames();
    const rows = frames.flatMap((f) => f.opportunities);
    const best = rows.slice().sort((a, b) => Number(b.net_usd) - Number(a.net_usd))[0];
    const bestEl = $('k-best');
    if (best) {
      tween(bestEl, Number(best.net_usd), (v) => usd(v, true));
      bestEl.className = 'v ' + cls(best.net_usd);
      $('k-best-d').textContent = `${best.label} on ${cap(best.chain)}`;
    } else {
      const near = nearRows()[0];
      bestEl.textContent = 'none'; bestEl.className = 'v muted'; delete bestEl.dataset.v;
      $('k-best-d').textContent = near ? `nearest miss ${bps(near.edge_bps)} bps` : 'waiting for data';
    }
    const positive = rows.filter((o) => Number(o.net_usd) > 0).length;
    tween($('k-cands'), rows.length, (v) => String(Math.round(v)));
    $('k-cands-d').textContent = rows.length ? `${positive} still positive after gas` : 'gross above zero before gas';
    const seen = frames.reduce((a, f) => a + f.stats.candidates, 0);
    const beat = frames.reduce((a, f) => a + f.stats.net_positive, 0);
    tween($('k-beat'), seen ? 100 * beat / seen : 0, (v) => v.toFixed(1) + '%');
    $('k-beat-d').textContent = `${beat} of ${seen} candidates seen`;
    const meds = frames.filter((f) => f.stats.candidates).map((f) => Number(f.stats.median_blocks)).sort((a, b) => a - b);
    const lifeEl = $('k-life');
    if (meds.length) {
      tween(lifeEl, meds[Math.floor((meds.length - 1) / 2)], (v) => (v < 10 ? v.toFixed(1) : Math.round(v)) + ' bl');
      $('k-life-d').textContent = frames.length > 1 ? 'blocks, median across chains' : 'blocks from first seen to gone';
    } else { lifeEl.textContent = '-'; $('k-life-d').textContent = 'no candidate seen yet'; }
    tween($('k-pools'), frames.reduce((a, f) => a + f.pools_watched, 0), (v) => String(Math.round(v)));
    $('k-pools-d').textContent = `of ${frames.reduce((a, f) => a + f.pools_found, 0)} found, above the liquidity floor`;
    const dexes = new Set(frames.flatMap((f) => f.dexes.map((d) => f.chain + d)));
    tween($('k-dexes'), dexes.size, (v) => String(Math.round(v)));
    $('k-dexes-d').textContent = `deployments on ${frames.length} chain${frames.length === 1 ? '' : 's'}`;
  }

  // ---- opportunity table -----------------------------------------------------
  let paintedOnce = false;
  function oppHtml(o) {
    const sp = sparkline(state.spark[o.id], Number(o.net_usd) > 0 ? POS : ACCENT);
    const alive = Math.min(100, Math.log2(o.blocks_alive + 1) * 14);
    return `<td class="hide-s">${chainBadge(o.chain)}</td><td>${routeCell(o)}</td>
      <td class="num hide-s">${usd(o.size_usd)}</td>
      <td class="num pos hide-s">${usd(o.gross_usd, true)}</td>
      <td class="num warn hide-s">${usd(o.gas_usd)}</td>
      <td class="num"><span class="pill ${cls(o.net_usd)}">${usd(o.net_usd, true)}</span></td>
      <td class="num hide-s"><span class="alive">${o.blocks_alive}<i><b style="width:${alive}%"></b></i></span></td>
      <td class="hide-s" data-tip="Marginal edge after pool fees: ${bps(o.edge_bps)} bps">${sp}</td>`;
  }
  function nearHtml(n) {
    const sp = sparkline(state.spark[n.id], WARN);
    const closeness = Math.max(4, 100 - Math.min(100, Math.abs(n.edge_bps) * 12));
    return `<td class="hide-s">${chainBadge(n.chain)}</td><td>${routeCell(n)}</td>
      <td class="num"><span class="pill neg">${bps(n.edge_bps)} bps</span><span class="gapbar" data-tip="How close the route is to break-even before gas"><b style="width:${closeness}%"></b></span></td>
      <td class="hide-s">${sp}</td>`;
  }
  function renderTable() {
    const rows = oppRows();
    const near = nearRows();
    $('opp-skel').hidden = state.ready;
    syncRows($('opp-body'), rows, oppHtml, !paintedOnce);
    $('opp-table').hidden = !rows.length && state.ready;
    $('opp-empty').hidden = !(state.ready && !rows.length);
    $('near-wrap').hidden = !near.length;
    syncRows($('near-body'), near, nearHtml, !paintedOnce);
    if (state.ready) paintedOnce = true;
    const total = viewFrames().reduce((a, f) => a + f.opportunities.length, 0);
    $('opps-sub').textContent = rows.length === total
      ? 'Routes whose exact quote shows a profit before gas, each sized at its best input.'
      : `Showing ${rows.length} of ${total} after filters.`;
    // DEX filter options follow what is on screen.
    const names = [...new Set(viewFrames().flatMap((f) => f.dexes))].sort();
    const sel = $('f-dex');
    if (sel.dataset.names !== names.join()) {
      sel.dataset.names = names.join();
      sel.innerHTML = '<option value="">All</option>' + names.map((n) => `<option${n === state.filters.dex ? ' selected' : ''}>${esc(n)}</option>`).join('');
    }
  }

  // ---- charts ------------------------------------------------------------------
  function niceTicks(lo, hi, n = 3) {
    if (lo === hi) { lo -= 1; hi += 1; }
    const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-12; v += step) out.push(Number(v.toFixed(10)));
    return out;
  }

  // Line chart drawn by hand. series: [{name, color, points: [{x, y, tip}]}].
  function lineChart(box, series, opt = {}) {
    const W = 420, H = opt.h || 150, L = 40, R = 8, T = 8, B = 18;
    const pts = series.flatMap((s) => s.points);
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': opt.label || 'chart' });
    if (!pts.length) {
      root.append(svg('text', { x: W / 2, y: H / 2, class: 'axis', 'text-anchor': 'middle' }));
      root.lastChild.textContent = 'Waiting for data';
      box.replaceChildren(root);
      return;
    }
    const tf = opt.log ? Math.log10 : (v) => v;
    if (opt.mark) pts.push(opt.mark);
    let lo = Math.min(...pts.map((p) => tf(p.y))), hi = Math.max(...pts.map((p) => tf(p.y)));
    if (opt.zero && !opt.log) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
    const padY = (hi - lo || 1) * 0.12; lo -= padY; hi += padY;
    const x0 = Math.min(...pts.map((p) => p.x)), x1 = Math.max(...pts.map((p) => p.x), x0 + 1);
    const X = (x) => L + (x - x0) / (x1 - x0) * (W - L - R);
    const Y = (y) => T + (1 - (tf(y) - lo) / (hi - lo)) * (H - T - B);
    const ticks = opt.log ? niceTicks(lo, hi, 3).map((t) => Math.pow(10, t)) : niceTicks(lo, hi, 3);
    for (const t of ticks) {
      root.append(svg('line', { x1: L, x2: W - R, y1: Y(t), y2: Y(t), class: 'gridline' }));
      const label = svg('text', { x: L - 6, y: Y(t) + 3, class: 'axis', 'text-anchor': 'end' });
      label.textContent = (opt.fmt || ((v) => v))(t);
      root.append(label);
    }
    if (opt.zero && !opt.log && lo < 0 && hi > 0) root.append(svg('line', { x1: L, x2: W - R, y1: Y(0), y2: Y(0), class: 'gridline zero' }));
    const first = !box.dataset.drawn;
    series.forEach((s, i) => {
      if (!s.points.length) return;
      const d = s.points.map((p, j) => `${j ? 'L' : 'M'}${X(p.x).toFixed(1)},${Y(p.y).toFixed(1)}`).join('');
      if (series.length === 1 && s.points.length > 1) {
        const id = `g-${box.id}`;
        const grad = svg('linearGradient', { id, x1: 0, x2: 0, y1: 0, y2: 1 },
          svg('stop', { offset: '0', 'stop-color': s.color, 'stop-opacity': '.35' }),
          svg('stop', { offset: '1', 'stop-color': s.color, 'stop-opacity': '0' }));
        root.append(svg('defs', {}, grad));
        const base = H - B;
        root.append(svg('path', { d: `${d}L${X(s.points.at(-1).x).toFixed(1)},${base}L${X(s.points[0].x).toFixed(1)},${base}Z`, fill: `url(#${id})` }));
      }
      root.append(svg('path', { d, fill: 'none', stroke: s.color, 'stroke-width': 1.8, 'stroke-linejoin': 'round', 'stroke-linecap': 'round', pathLength: 1, class: first ? 'draw' : null, style: first ? `animation-delay:${i * 60}ms` : null }));
      const last = s.points.at(-1);
      if (!opt.mark) root.append(svg('circle', { cx: X(last.x), cy: Y(last.y), r: 2.8, fill: s.color }));
    });
    if (opt.mark) {
      root.append(svg('line', { x1: X(opt.mark.x), x2: X(opt.mark.x), y1: Y(opt.mark.y), y2: H - B, stroke: WARN, 'stroke-dasharray': '3 3' }));
      root.append(svg('circle', { cx: X(opt.mark.x), cy: Y(opt.mark.y), r: 4.5, fill: WARN, stroke: '#0a0d14', 'stroke-width': 1.5 }));
    }
    // Hover: nearest point of any series gets a marker and a tooltip.
    const marker = svg('circle', { r: 4.5, fill: 'none', stroke: '#fff', 'stroke-width': 1.5, visibility: 'hidden' });
    const guide = svg('line', { y1: T, y2: H - B, stroke: MUTED, 'stroke-dasharray': '2 3', visibility: 'hidden' });
    root.append(guide, marker);
    const flat = series.flatMap((s) => s.points.map((p) => ({ ...p, s })));
    root.addEventListener('pointermove', (e) => {
      const rect = root.getBoundingClientRect();
      const mx = (e.clientX - rect.left) / rect.width * W, my = (e.clientY - rect.top) / rect.height * H;
      let bestP = null, bestD = Infinity;
      for (const p of flat) { const d = Math.hypot(X(p.x) - mx, (Y(p.y) - my) * 0.6); if (d < bestD) { bestD = d; bestP = p; } }
      if (!bestP) return;
      marker.setAttribute('cx', X(bestP.x)); marker.setAttribute('cy', Y(bestP.y)); marker.setAttribute('visibility', 'visible');
      marker.setAttribute('stroke', bestP.s.color);
      guide.setAttribute('x1', X(bestP.x)); guide.setAttribute('x2', X(bestP.x)); guide.setAttribute('visibility', 'visible');
      showTip(bestP.tip, e.clientX, e.clientY);
    });
    root.addEventListener('pointerleave', () => { marker.setAttribute('visibility', 'hidden'); guide.setAttribute('visibility', 'hidden'); hideTip(); });
    box.replaceChildren(root);
    box.dataset.drawn = '1';
  }

  // Bar chart. bars: [{label, parts: [{value, color}], tip}]. Parts overlap from the baseline.
  function barChart(box, bars, opt = {}) {
    const W = 420, H = opt.h || 110, L = 28, R = 6, T = 8, B = opt.labels ? 20 : 8;
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': opt.label || 'bar chart' });
    const max = Math.max(1, ...bars.map((b) => Math.max(...b.parts.map((p) => p.value))));
    const Y = (v) => T + (1 - v / max) * (H - T - B);
    for (const t of niceTicks(0, max, 2)) {
      if (!Number.isInteger(t)) continue;
      root.append(svg('line', { x1: L, x2: W - R, y1: Y(t), y2: Y(t), class: 'gridline' }));
      const label = svg('text', { x: L - 6, y: Y(t) + 3, class: 'axis', 'text-anchor': 'end' });
      label.textContent = t; root.append(label);
    }
    const slot = (W - L - R) / Math.max(bars.length, opt.min || 1);
    const bw = Math.max(2, Math.min(34, slot * 0.72));
    const first = !box.dataset.drawn;
    bars.forEach((b, i) => {
      const x = L + i * slot + (slot - bw) / 2;
      const g = svg('g', { tabindex: -1 });
      for (const p of b.parts) {
        const y = Y(p.value), hgt = Math.max(p.value ? 2 : 0, H - B - y);
        const r = Math.min(3, bw / 2, hgt);
        g.append(svg('path', { d: `M${x},${H - B}V${H - B - hgt + r}q0,${-r} ${r},${-r}h${bw - 2 * r}q${r},0 ${r},${r}V${H - B}Z`, fill: p.color, opacity: p.opacity || 1, class: first || b.fresh ? 'grow' : null }));
      }
      if (!Math.max(...b.parts.map((p) => p.value))) g.append(svg('rect', { x, y: H - B - 1.5, width: bw, height: 1.5, fill: LINE }));
      const hit = svg('rect', { x: L + i * slot, y: T, width: slot, height: H - T - B, fill: 'transparent' });
      hit.addEventListener('pointermove', (e) => showTip(b.tip, e.clientX, e.clientY));
      hit.addEventListener('pointerleave', hideTip);
      g.append(hit);
      if (opt.labels) {
        const label = svg('text', { x: x + bw / 2, y: H - 6, class: 'axis', 'text-anchor': 'middle' });
        label.textContent = b.label; g.append(label);
      }
      root.append(g);
    });
    box.replaceChildren(root);
    box.dataset.drawn = '1';
  }

  function renderCharts() {
    const chains = viewFrames().map((f) => f.chain).sort();
    const newest = Math.max(0, ...chains.map((c) => state.series[c]?.at(-1)?.ts || 0));
    const cut = newest - WINDOW_MS;
    const mk = (pick, tip) => chains.map((c) => ({
      name: c, color: chains.length === 1 ? ACCENT : COLORS[c],
      points: (state.series[c] || []).filter((p) => p.ts >= cut && pick(p) !== null).map((p) => ({ x: p.ts, y: pick(p), tip: tip(c, p) })),
    }));
    lineChart($('c-edge'), mk((p) => (p.edge === null ? null : Math.max(-EDGE_CAP, Math.min(EDGE_CAP, p.edge))), (c, p) => `${cap(c)} block ${p.block}\nbest edge ${bps(p.edge)} bps${Math.abs(p.edge) > EDGE_CAP ? ' (drawn at the cap)' : ''}`), { zero: true, fmt: (v) => v.toFixed(1), label: 'Best edge per block in basis points' });
    $('c1-legend').innerHTML = chains.length > 1 ? chains.map((c) => `<span><i class="dot" style="background:${COLORS[c]}"></i>${c}</span>`).join('') : '';
    lineChart($('c-gas'), mk((p) => p.gas, (c, p) => `${cap(c)} block ${p.block}\ntwo hop swap ${usd(p.gas)}`), { log: chains.length > 1, h: 120, fmt: (v) => '$' + (v < 0.001 ? v.toFixed(5) : v < 0.1 ? v.toFixed(3) : v.toFixed(2)), label: 'Gas cost of a two hop swap in USD' });
    const merged = chains.flatMap((c) => (state.series[c] || []).map((p) => ({ ...p, c }))).sort((a, b) => a.ts - b.ts || a.c.localeCompare(b.c)).slice(-48);
    barChart($('c-bars'), merged.map((p, i) => ({
      fresh: i === merged.length - 1,
      parts: [{ value: p.cands, color: chains.length > 1 ? COLORS[p.c] : '#55617f', opacity: 0.55 }, { value: p.pos, color: POS }],
      tip: `${cap(p.c)} block ${p.block}\n${p.cands} candidate${p.cands === 1 ? '' : 's'}, ${p.pos} positive after gas`,
    })), { min: 48, label: 'Candidates per block' });
    const hist = {};
    for (const f of viewFrames()) for (const b of f.stats.hist) hist[b.label] = (hist[b.label] || 0) + b.count;
    barChart($('c-hist'), Object.entries(hist).map(([label, count]) => ({
      label, parts: [{ value: count, color: ACCENT }], tip: `${count} candidate${count === 1 ? '' : 's'} lived ${label} block${label === '1' ? '' : 's'}`,
    })), { labels: true, label: 'Lifetime of candidates in blocks' });
    renderWaterfall($('c-wf'), findRow(state.selected) || oppRows()[0] || nearRows()[0], $('wf-sub'));
  }

  // Gross, pool fees, gas and net as a waterfall. Pool fees are approximate: size times fee.
  function waterfallSteps(o) {
    const size = Number(o.size_usd), gross = Number(o.gross_usd), gas = Number(o.gas_usd);
    const fees = o.hops.reduce((a, h) => a + size * Number(h.fee_bps) / 10000, 0);
    return [
      { label: 'Price gap', value: gross + fees, kind: 'total', tip: `Value of the gap at the best size, before pool fees: ${usd(gross + fees)}\n(approximate: size times each pool fee is added back)` },
      { label: 'Pool fees', value: -fees, kind: 'delta', tip: `Swap fees paid to the pools, about ${usd(fees)}. Already inside the quotes.` },
      { label: 'Gross', value: gross, kind: 'total', tip: `Exact quoted profit before gas: ${usd(gross)}` },
      { label: 'Gas', value: -gas, kind: 'delta', tip: `${o.gas_units.toLocaleString('en-US')} gas units: ${usd(gas)}` },
      { label: 'Net', value: gross - gas, kind: 'net', tip: `Net after gas: ${usd(gross - gas, true)}` },
    ];
  }
  function renderWaterfall(box, o, sub, big) {
    const W = 420, H = big ? 220 : 170, L = 46, R = 8, T = 14, B = 22;
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': 'Profit waterfall' });
    if (!o || o.near) {
      if (sub) sub.textContent = o ? `No open opportunity. ${o.label} is ${Math.abs(o.edge_bps).toFixed(2)} bps short of break-even before gas.` : 'Waiting for data.';
      const edge = o ? o.edge_bps : 0;
      const x = L + (W - L - R) * Math.max(0.02, 1 - Math.min(1, Math.abs(edge) / 10));
      root.append(svg('line', { x1: L, x2: W - R, y1: H / 2, y2: H / 2, stroke: LINE, 'stroke-width': 8, 'stroke-linecap': 'round' }));
      if (o) root.append(svg('line', { x1: L, x2: x, y1: H / 2, y2: H / 2, stroke: WARN, 'stroke-width': 8, 'stroke-linecap': 'round' }));
      root.append(svg('line', { x1: W - R, x2: W - R, y1: H / 2 - 16, y2: H / 2 + 16, stroke: POS, 'stroke-width': 2 }));
      const a = svg('text', { x: W - R, y: H / 2 - 22, class: 'axis', 'text-anchor': 'end' }); a.textContent = 'break-even';
      const b = svg('text', { x: L, y: H / 2 + 26, class: 'axis' }); b.textContent = o ? `${bps(edge)} bps after pool fees` : '';
      root.append(a, b);
      box.replaceChildren(root);
      return;
    }
    if (sub) sub.textContent = `${o.label} on ${cap(o.chain)}, at the best size of ${usd(o.size_usd)}.`;
    const steps = waterfallSteps(o);
    let run = 0;
    const bars = steps.map((s) => {
      const from = s.kind === 'delta' ? run : 0;
      const to = s.kind === 'delta' ? run + s.value : s.value;
      run = to;
      return { ...s, lo: Math.min(from, to), hi: Math.max(from, to) };
    });
    const lo = Math.min(0, ...bars.map((b) => b.lo)), hi = Math.max(0, ...bars.map((b) => b.hi));
    const span = (hi - lo) || 1;
    const Y = (v) => T + (1 - (v - lo) / span) * (H - T - B);
    for (const t of niceTicks(lo, hi, 3)) {
      root.append(svg('line', { x1: L, x2: W - R, y1: Y(t), y2: Y(t), class: 'gridline' }));
      const label = svg('text', { x: L - 6, y: Y(t) + 3, class: 'axis', 'text-anchor': 'end' });
      label.textContent = '$' + (Math.abs(t) < 0.1 && t !== 0 ? t.toFixed(3) : t.toFixed(2)); root.append(label);
    }
    root.append(svg('line', { x1: L, x2: W - R, y1: Y(0), y2: Y(0), class: 'gridline zero' }));
    const slot = (W - L - R) / bars.length, bw = slot * 0.6;
    bars.forEach((b, i) => {
      const x = L + i * slot + (slot - bw) / 2;
      const color = b.kind === 'delta' ? (b.label === 'Gas' ? NEG : WARN) : b.kind === 'net' ? (b.value > 0 ? POS : NEG) : ACCENT;
      const rect = svg('rect', { x, y: Y(b.hi), width: bw, height: Math.max(2, Y(b.lo) - Y(b.hi)), rx: 3, fill: color, opacity: b.kind === 'total' ? 0.85 : 1, class: box.dataset.subject === o.id ? null : 'grow' });
      rect.addEventListener('pointermove', (e) => showTip(b.tip, e.clientX, e.clientY));
      rect.addEventListener('pointerleave', hideTip);
      root.append(rect);
      if (i < bars.length - 1) root.append(svg('line', { x1: x + bw, x2: x + slot, y1: Y(run >= 0 && b.kind !== 'delta' ? b.value : b.kind === 'delta' ? (b.value < 0 ? b.lo : b.hi) : b.value), y2: Y(b.kind === 'delta' ? (b.value < 0 ? b.lo : b.hi) : b.value), stroke: MUTED, 'stroke-dasharray': '2 2' }));
      const label = svg('text', { x: x + bw / 2, y: H - 7, class: 'axis', 'text-anchor': 'middle' }); label.textContent = b.label;
      const val = svg('text', { x: x + bw / 2, y: Y(b.hi) - 4, class: 'axis', 'text-anchor': 'middle', fill: color }); val.textContent = usd(b.value);
      val.setAttribute('style', `fill:${color}`);
      root.append(label, val);
    });
    box.replaceChildren(root);
    box.dataset.subject = o.id;
  }

  // ---- price matrix ------------------------------------------------------------
  function heat(v) {
    // Green above zero, red below, stronger further from zero. Capped at 30 bps.
    const a = Math.min(1, Math.abs(v) / 30);
    return v > 0 ? `rgba(45,212,160,${(0.18 + a * 0.6).toFixed(2)})` : `rgba(255,92,122,${(0.06 + a * 0.42).toFixed(2)})`;
  }
  function renderMatrix() {
    const f = focusFrame();
    const box = $('matrix');
    if (!f) return;
    const pairs = f.matrix.map((m) => m.pair);
    const sel = $('mx-pair');
    if (!pairs.includes(state.pair)) state.pair = pairs[0] || null;
    const sig = f.chain + pairs.join();
    if (sel.dataset.sig !== sig) {
      sel.dataset.sig = sig;
      sel.innerHTML = pairs.map((p) => `<option${p === state.pair ? ' selected' : ''}>${esc(p)}</option>`).join('');
    }
    const entry = f.matrix.find((m) => m.pair === state.pair);
    if (!entry) { box.innerHTML = '<p class="sub">No pair has two pools above the liquidity floor on this chain.</p>'; return; }
    const pools = entry.pools.slice(0, 7);
    const name = (p) => `${short(p.dex)} ${p.variant.replace(' native', '*')}`;
    const cell = (a, b) => ((1 + b.dev_bps / 10000) / (1 + a.dev_bps / 10000) * (1 - a.fee_bps / 10000) * (1 - b.fee_bps / 10000) - 1) * 10000;
    let html = '<table class="mx"><thead><tr><th></th>' + pools.map((p) => `<th scope="col">${esc(name(p))}</th>`).join('') + '</tr></thead><tbody>';
    pools.forEach((a, i) => {
      html += `<tr><th scope="row" data-tip="${esc(a.dex)} ${esc(a.variant)}\nprice ${esc(a.price)}\ndepth at the current price about ${'$' + compact(Number(a.depth_usd))}">${esc(name(a))}</th>`;
      pools.forEach((b, j) => {
        if (i === j) { html += `<td class="self" data-tip="Price ${esc(a.price)} ${esc(entry.pair.split('/')[1])}">${Number(a.price) >= 100 ? Number(a.price).toFixed(2) : Number(a.price).toPrecision(5)}</td>`; return; }
        const v = cell({ dev_bps: Number(a.dev_bps), fee_bps: Number(a.fee_bps) }, { dev_bps: Number(b.dev_bps), fee_bps: Number(b.fee_bps) });
        html += `<td style="background:${heat(v)};color:${v > 0 ? '#eafff7' : '#ffd9e0'}" data-tip="Buy ${esc(entry.pair.split('/')[0])} on ${esc(a.dex)} ${esc(a.variant)}\nsell on ${esc(b.dex)} ${esc(b.variant)}\n${bps(v)} bps after both pool fees, before gas">${v.toFixed(1)}</td>`;
      });
      html += '</tr>';
    });
    html += `</tbody></table><div class="mx-foot"><span>${esc(cap(f.chain))}, block ${f.block.toLocaleString('en-US')}</span><span>Diagonal: pool price in ${esc(entry.pair.split('/')[1])}</span><span>${entry.pools.length} pools, about ${'$' + compact(Number(entry.depth_usd))} depth at the current price</span></div>`;
    if (box._html !== html) { box.innerHTML = html; box._html = html; }
  }

  // ---- token graph ---------------------------------------------------------------
  function renderGraph() {
    const f = focusFrame();
    if (!f) return;
    const best = f.opportunities[0];
    const miss = f.near[0];
    const route = (best ? best.hops : miss ? miss.hops : []).map((h) => [h.token_in, h.token_out]);
    const sig = f.chain + f.graph.nodes.join() + f.graph.edges.length + JSON.stringify(route) + !!best;
    const box = $('graph');
    $('tg-sub').textContent = best ? `${cap(f.chain)}. Highlighted: best open loop, ${best.label}.`
      : miss ? `${cap(f.chain)}. No open loop. Dashed: nearest miss, ${miss.label}.` : `${cap(f.chain)}. Pools between the watched tokens.`;
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    const W = 420, H = 250, cx = W / 2, cy = H / 2, rx = 150, ry = 92;
    const pos = {};
    f.graph.nodes.forEach((n, i) => {
      const a = -Math.PI / 2 + i / f.graph.nodes.length * Math.PI * 2;
      pos[n] = [cx + Math.cos(a) * rx, cy + Math.sin(a) * ry];
    });
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': 'Token graph' });
    for (const e of f.graph.edges) {
      if (!pos[e.a] || !pos[e.b]) continue;
      const line = svg('line', { x1: pos[e.a][0], y1: pos[e.a][1], x2: pos[e.b][0], y2: pos[e.b][1], stroke: '#2f3956', 'stroke-width': Math.min(6, 0.8 + e.pools * 0.45), 'stroke-linecap': 'round', opacity: 0.9 });
      line.addEventListener('pointermove', (ev) => showTip(`${e.a} / ${e.b}\n${e.pools} pool${e.pools === 1 ? '' : 's'} watched`, ev.clientX, ev.clientY));
      line.addEventListener('pointerleave', hideTip);
      root.append(line);
    }
    for (const [a, b] of route) {
      if (!pos[a] || !pos[b]) continue;
      root.append(svg('line', { x1: pos[a][0], y1: pos[a][1], x2: pos[b][0], y2: pos[b][1], stroke: best ? POS : WARN, 'stroke-width': 2.4, 'stroke-linecap': 'round', class: 'flow', opacity: best ? 1 : 0.8 }));
    }
    for (const n of f.graph.nodes) {
      const on = route.some((r) => r.includes(n));
      root.append(svg('circle', { cx: pos[n][0], cy: pos[n][1], r: 21, fill: '#161c2d', stroke: on ? (best ? POS : WARN) : '#2f3956', 'stroke-width': on ? 2 : 1.2 }));
      const t = svg('text', { x: pos[n][0], y: pos[n][1], class: 'node-label' });
      t.textContent = n.length > 6 ? n.slice(0, 6) : n;
      if (n.length > 5) t.setAttribute('style', 'font-size:9.5px');
      root.append(t);
    }
    box.replaceChildren(root);
  }

  // ---- exchange panel --------------------------------------------------------------
  function renderCex() {
    const cex = state.frames.cex;
    const f = focusFrame();
    const box = $('cex');
    if (!cex && !f) return;
    let left = '<div><h3>Cross-exchange spreads</h3>';
    if (cex) {
      left += '<div class="table-wrap"><table class="tbl"><thead><tr><th>Market</th><th>Buy on</th><th>Sell on</th><th class="num">Top of book</th><th class="num">Net at $1k</th><th class="num">Net at $10k</th></tr></thead><tbody>';
      for (const r of cex.cross.slice(0, 6)) {
        const q = r.quotes;
        left += `<tr><td class="mono">${esc(r.symbol)}</td><td>${esc(r.buy)}</td><td>${esc(r.sell)}</td><td class="num ${cls(r.naive_bps)}">${bps(r.naive_bps)}</td><td class="num ${cls(q[0].net_bps)}">${bps(q[0].net_bps)}</td><td class="num ${cls(q[q.length - 1].net_bps)}">${bps(q[q.length - 1].net_bps)}${q[q.length - 1].full ? '' : '*'}</td></tr>`;
      }
      const s = cex.stats;
      const surv = Object.entries(s).find(([k]) => k.startsWith('survive_fees_1'));
      left += `</tbody></table></div><div class="cex-health">${Object.entries(cex.health).map(([v, h]) => `<span class="venue"><i class="rpc-dot ${h.connected ? 'ok' : 'bad'}"></i>${esc(v)}</span>`).join('')}<span>${s.gross} top-of-book spreads seen, ${surv ? surv[1] : 0} survive taker fees, median life ${s.median_lifetime_ms ?? '-'} ms</span></div>`;
    } else left += '<p class="sub">Exchange view is off or still connecting.</p>';
    left += '</div>';
    let right = `<div><h3>CEX vs DEX${f ? ' on ' + esc(cap(f.chain)) : ''}</h3>`;
    const rows = f && f.cexdex ? f.cexdex.slice(0, 7) : [];
    if (rows.length) {
      right += '<div class="table-wrap"><table class="tbl"><thead><tr><th>On chain</th><th>Exchange</th><th class="num">DEX</th><th class="num">CEX mid</th><th class="num">Gap, bps</th></tr></thead><tbody>';
      for (const r of rows) right += `<tr><td class="mono">${esc(r.token)}/${esc(r.dex_quote)}</td><td>${esc(r.venue)} <span class="muted">${esc(r.market.split('/')[1])}</span></td><td class="num">${Number(r.dex_price).toFixed(2)}</td><td class="num">${Number(r.cex_price).toFixed(2)}</td><td class="num ${cls(r.bps)}">${bps(r.bps)}</td></tr>`;
      right += '</tbody></table></div><p class="sub" style="margin-top:8px">Not a trade idea. The two sides settle in different places and often in different dollars (USD, USDC, USDT).</p>';
    } else right += '<p class="sub">Needs both an on-chain price and an exchange mid for the same asset.</p>';
    right += '</div>';
    const html = left + right;
    if (box._html !== html) { box.innerHTML = html; box._html = html; }
  }

  // ---- full screen opportunity view ----------------------------------------------
  function routeDiagram(o) {
    const n = o.hops.length, W = 760, H = n === 2 ? 300 : 380, cx = W / 2, cy = H / 2;
    const rx = n === 2 ? 230 : 250, ry = n === 2 ? 0 : 130;
    const tokens = o.hops.map((h) => h.token_in);
    const pos = tokens.map((_, i) => {
      const a = Math.PI + i / n * Math.PI * 2 * (n === 2 ? 1 : 1);
      return [cx + Math.cos(a) * rx, cy + Math.sin(a) * (ry || 1)];
    });
    const color = o.near ? WARN : Number(o.net_usd) > 0 ? POS : ACCENT;
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': `Route ${o.label}` });
    root.append(svg('defs', {}, svg('marker', { id: 'arr', viewBox: '0 0 10 10', refX: 8, refY: 5, markerWidth: 7, markerHeight: 7, orient: 'auto-start-reverse' }, svg('path', { d: 'M0,0L10,5L0,10z', fill: color }))));
    o.hops.forEach((h, i) => {
      const [x1, y1] = pos[i], [x2, y2] = pos[(i + 1) % n];
      const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
      // Bend each edge away from the centre so a two pool loop shows two arcs.
      let nx = mx - cx, ny = my - cy;
      if (n === 2) { nx = 0; ny = i === 0 ? -1 : 1; }
      const len = Math.hypot(nx, ny) || 1, bend = n === 2 ? 120 : 46;
      const qx = mx + nx / len * bend, qy = my + ny / len * bend;
      const d = `M${x1},${y1}Q${qx},${qy} ${x2},${y2}`;
      root.append(svg('path', { d, fill: 'none', stroke: LINE, 'stroke-width': 10, 'stroke-linecap': 'round' }));
      root.append(svg('path', { d, fill: 'none', stroke: color, 'stroke-width': 2.5, class: 'flow', 'marker-end': 'url(#arr)', 'stroke-linecap': 'round' }));
      const lx = (x1 + 2 * qx + x2) / 4, ly = (y1 + 2 * qy + y2) / 4;
      const lines = [
        [`${h.dex} ${h.variant}`, 'fill:#e6eaf4;font:600 13px ' + 'var(--font)'],
        [h.amount_in ? `${Number(h.amount_in).toPrecision(6)} ${h.token_in} → ${Number(h.amount_out).toPrecision(6)} ${h.token_out}` : `${h.token_in} → ${h.token_out}`, 'fill:#c3cadb;font:11.5px var(--mono)'],
        [`fee ${Number(h.fee_bps)} bps` + (h.impact_bps !== undefined ? ` · impact ${Number(h.impact_bps).toFixed(2)} bps` : '') + (h.depth_usd ? ` · ${h.virtual ? 'in-range depth' : 'depth'} ${'$' + compact(Number(h.depth_usd))}` : ''), 'fill:#8a93a8;font:11px var(--font)'],
      ];
      const up = ly < cy || (n === 2 && i === 0);
      const w = 290, hgt = 62, bx = lx - w / 2, by = up ? ly - hgt - 4 + (n === 2 ? 44 : 14) : ly + 4 - (n === 2 ? 44 : 14);
      root.append(svg('rect', { x: bx, y: by, width: w, height: hgt, rx: 10, fill: '#111624', stroke: LINE }));
      lines.forEach(([text, style], k) => {
        const t = svg('text', { x: lx, y: by + 20 + k * 17, 'text-anchor': 'middle', style });
        t.textContent = text; root.append(t);
      });
    });
    tokens.forEach((t, i) => {
      root.append(svg('circle', { cx: pos[i][0], cy: pos[i][1], r: 34, fill: '#161c2d', stroke: i === 0 ? color : '#2f3956', 'stroke-width': i === 0 ? 2.5 : 1.5 }));
      const label = svg('text', { x: pos[i][0], y: pos[i][1], class: 'node-label', style: `font-size:${t.length > 5 ? 11 : 13}px` });
      label.textContent = t; root.append(label);
      if (i === 0) { const s = svg('text', { x: pos[i][0], y: pos[i][1] + 50, class: 'axis', 'text-anchor': 'middle' }); s.textContent = 'start and end'; root.append(s); }
    });
    return root;
  }

  function detailWhy(o, gone) {
    if (o.near) return `Marginal edge is ${bps(o.edge_bps)} bps after pool fees. A loop that loses on an infinitely small trade loses more on any real size, so there is nothing to capture, even before gas.`;
    const hist = state.history[o.id] || [];
    let text = o.verdict || '';
    if (gone) text = `Gone. It was visible for ${hist.length} scan${hist.length === 1 ? '' : 's'} and then the gap closed. ` + text;
    return text + ' Also remember: this scanner polls, so the state it sees is already old; a real attempt competes with bots that pay builders for position, and the quote can move against you before inclusion.';
  }

  function renderDetail() {
    if (!state.detail) return;
    const live = findRow(state.detail);
    const o = live || state.detailLast;
    if (!o) { closeDetail(); return; }
    state.detailLast = o;
    const gone = !live;
    const f = state.frames['dex:' + o.chain];
    const explorer = f ? f.explorer : '';
    $('d-title').innerHTML = `${chainBadge(o.chain)} ${esc(o.label)} <span class="kind">${o.near ? 'nearest miss' : o.kind === '2pool' ? 'two pools' : 'cycle'}</span>${gone ? ' <span class="badge paused">gone</span>' : ''}`;
    $('d-meta').textContent = `Block ${Number(o.block).toLocaleString('en-US')}` + (o.near ? '' : ` · first seen at block ${Number(o.first_block).toLocaleString('en-US')} · size found by ${o.method === 'closed-form' ? 'closed form' : 'grid search on the quoters'}`);
    const body = $('detail-body');
    const sig = o.id + '|' + o.block + '|' + gone;
    if (body.dataset.sig === sig) return;
    body.dataset.sig = sig;
    const k = (label, value, klass = '', d = '') => `<div class="kpi"><div class="k">${label}</div><div class="v ${klass}">${value}</div><div class="d">${d || '&nbsp;'}</div></div>`;
    const kpis = o.near
      ? k('Edge after pool fees', bps(o.edge_bps) + ' bps', 'neg', 'below zero: no size works') + k('Hops', o.hops.length) + k('Chain', cap(o.chain))
      : k('Net', usd(o.net_usd, true), cls(o.net_usd), 'gross minus gas') + k('Gross', usd(o.gross_usd, true), 'pos', `${o.gross_bps} bps of size`) + k('Gas', usd(o.gas_usd), 'warn', `${o.gas_units.toLocaleString('en-US')} units`) + k('Best size', usd(o.size_usd), '', `${Number(o.size).toPrecision(5)} ${o.start}`) + k('Blocks alive', o.blocks_alive, '', 'upper bound, scanner polls') + k('Edge', bps(o.edge_bps) + ' bps', '', 'marginal, after pool fees');
    const addrs = o.hops.map((h, i) => {
      const isPool = h.pool.length === 42;
      const link = isPool && explorer ? `<a href="${explorer}/address/${h.pool}" target="_blank" rel="noopener">explorer</a>` : '<span class="muted">Uniswap V4 pool id</span>';
      return `<div class="addr"><span class="lbl">Hop ${i + 1}: ${esc(h.dex)} ${esc(h.variant)}</span><code>${esc(h.pool)}</code><button class="copy" data-copy="${esc(h.pool)}">Copy</button>${link}</div>`;
    }).join('') + `<div class="addr"><span class="lbl">Block</span><code>${o.block}</code><button class="copy" data-copy="${o.block}">Copy</button>${explorer ? `<a href="${explorer}/block/${o.block}" target="_blank" rel="noopener">explorer</a>` : ''}</div>`;
    if (body.dataset.shell !== o.id) {
      // The shell is built once per opportunity so charts do not restart their animation every block.
      body.dataset.shell = o.id;
      body.innerHTML = `
      <div class="d-verdict"><svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 3l8 14H2z"/><path d="M10 8v4M10 14.5v.1"/></svg><div><strong>Why this is probably not capturable.</strong> <span id="d-why"></span></div></div>
      <div class="d-kpis" id="d-kpis"></div>
      <section class="panel d-diagram"><div class="panel-head"><div><h2>Route</h2><p class="sub">Amounts are exact quotes at the best size. Impact is how much worse than the marginal price each hop trades.</p></div></div><div class="pad" id="d-diagram"></div></section>
      <section class="panel"><div class="panel-head"><div><h2>Size against profit</h2><p class="sub">Gross profit for each input size that was quoted. The amber marker is the optimum.</p></div></div><div class="plot" id="d-curve"></div></section>
      <section class="panel"><div class="panel-head"><div><h2>Where the profit goes</h2><p class="sub" id="d-wf-sub"></p></div></div><div class="plot" id="d-wf"></div></section>
      <section class="panel"><div class="panel-head"><div><h2>History across blocks</h2><p class="sub">Gross (green) and net (blue) at each scan while it was open.</p></div></div><div class="plot" id="d-hist"></div></section>
      <section class="panel"><div class="panel-head"><div><h2>Pools and block</h2><p class="sub">Copy an address or open it in the chain explorer.</p></div></div><div class="pad" id="d-addrs"></div></section>`;
    }
    $('d-why').textContent = detailWhy(o, gone);
    $('d-kpis').innerHTML = kpis;
    if ($('d-addrs')._html !== addrs) { $('d-addrs').innerHTML = addrs; $('d-addrs')._html = addrs; }
    const hopSig = o.hops.map((h) => h.amount_in + h.amount_out).join();
    if ($('d-diagram').dataset.sig === hopSig) { /* same quotes, keep the running animation */ } else {
      $('d-diagram').dataset.sig = hopSig;
      $('d-diagram').replaceChildren(routeDiagram(o));
    }
    renderWaterfall($('d-wf'), o, $('d-wf-sub'), true);
    if (o.near) {
      $('d-curve').innerHTML = '<p class="sub">Not quoted. The route is below break-even at zero size, so no input size can make a profit.</p>';
      const sp = state.spark[o.id] || [];
      lineChart($('d-hist'), [{ name: 'edge', color: WARN, points: sp.map((v, i) => ({ x: i, y: v, tip: `${bps(v)} bps` })) }], { zero: true, h: 200, fmt: (v) => v.toFixed(1), label: 'Edge history' });
    } else {
      const curve = o.curve.map(([x, y]) => ({ x: Number(x), y: Number(y) })).filter((p) => p.y > -Math.max(0.05, 3 * Number(o.gross_usd)) && p.x > 0);
      const points = curve.map((p) => ({ x: Math.log10(p.x), y: p.y, tip: `size ${usd(p.x)}\ngross ${usd(p.y, true)}` }));
      lineChart($('d-curve'), [{ name: 'gross', color: POS, points }], { zero: true, h: 200, mark: { x: Math.log10(Number(o.size_usd)), y: Number(o.gross_usd) }, fmt: (v) => '$' + (Math.abs(v) < 0.1 ? v.toFixed(3) : v.toFixed(2)), label: 'Size against gross profit' });
      const root = $('d-curve').querySelector('svg');
      if (root) { const note = svg('text', { x: 412, y: 196, class: 'axis', 'text-anchor': 'end' }); note.textContent = `input size, log scale, ${usd(curve[0]?.x)} to ${usd(curve.at(-1)?.x)}`; root.append(note); }
      const hist = state.history[o.id] || [];
      lineChart($('d-hist'), [
        { name: 'gross', color: POS, points: hist.map((p) => ({ x: p.block, y: p.gross, tip: `block ${p.block}\ngross ${usd(p.gross, true)}` })) },
        { name: 'net', color: ACCENT, points: hist.map((p) => ({ x: p.block, y: p.net, tip: `block ${p.block}\nnet ${usd(p.net, true)}` })) },
      ], { zero: true, h: 200, fmt: (v) => '$' + (Math.abs(v) < 0.1 ? v.toFixed(3) : v.toFixed(2)), label: 'Gross and net by block' });
    }
  }

  let lastFocus = null;
  function openDetail(id) {
    const row = findRow(id);
    if (!row) return;
    state.detail = id; state.selected = id; state.detailLast = row;
    const el = $('detail');
    $('detail-body').dataset.sig = '';
    if (el.hidden) {
      lastFocus = document.activeElement;
      el.hidden = false;
      // Real full screen where the browser allows it; the fixed overlay is the fallback.
      if (!document.fullscreenElement && el.requestFullscreen) el.requestFullscreen().catch(() => {});
      el.focus();
    }
    state.dirty = true;
  }
  function closeDetail() {
    const el = $('detail');
    if (el.hidden) return;
    el.hidden = true; state.detail = null; state.detailLast = null;
    if (document.fullscreenElement === el) document.exitFullscreen().catch(() => {});
    if (lastFocus && lastFocus.isConnected) lastFocus.focus();
    state.dirty = true;
  }
  function stepDetail(dir) {
    const rows = allRows();
    if (!rows.length) return;
    const i = rows.findIndex((r) => r.id === state.detail);
    openDetail(rows[(i + dir + rows.length) % rows.length].id);
  }

  // ---- tooltip and toasts ----------------------------------------------------------
  const tipEl = $('tip');
  function showTip(text, x, y) {
    if (!text) return;
    tipEl.textContent = text; tipEl.hidden = false;
    const r = tipEl.getBoundingClientRect();
    tipEl.style.left = Math.max(8, Math.min(innerWidth - r.width - 8, x + 14)) + 'px';
    tipEl.style.top = Math.max(8, Math.min(innerHeight - r.height - 8, y + 16)) + 'px';
  }
  function hideTip() { tipEl.hidden = true; }
  document.addEventListener('pointermove', (e) => {
    const t = e.target.closest ? e.target.closest('[data-tip]') : null;
    if (t) showTip(t.dataset.tip, e.clientX, e.clientY);
    else if (!e.target.closest || !e.target.closest('svg')) hideTip();
  });
  document.addEventListener('focusin', (e) => {
    const t = e.target.closest ? e.target.closest('[data-tip]') : null;
    if (t) { const r = t.getBoundingClientRect(); showTip(t.dataset.tip, r.left, r.bottom - 8); }
  });
  document.addEventListener('focusout', hideTip);
  function toast(text) {
    const el = document.createElement('div');
    el.className = 'toast'; el.textContent = text;
    $('toasts').append(el);
    setTimeout(() => el.remove(), 3200);
  }

  // ---- main render loop ---------------------------------------------------------------
  function render() {
    if (state.dirty) {
      state.dirty = false;
      renderTop(); renderKpis(); renderTable(); renderCharts(); renderMatrix(); renderGraph(); renderCex(); renderDetail();
    }
    requestAnimationFrame(render);
  }

  // ---- interaction ----------------------------------------------------------------------
  function setChain(name) {
    if (name === state.chain) return;
    state.chain = name; state.pair = null;
    for (const id of ['c-edge', 'c-gas', 'c-bars', 'c-hist']) delete $(id).dataset.drawn;
    const apply = () => { state.dirty = true; renderTop(); renderKpis(); renderTable(); renderCharts(); renderMatrix(); renderGraph(); renderCex(); state.dirty = false; };
    if (document.startViewTransition && !REDUCED) document.startViewTransition(apply); else apply();
  }
  function setPaused(on) {
    state.paused = on;
    $('btn-pause').setAttribute('aria-pressed', on);
    $('btn-pause').setAttribute('aria-label', on ? 'Resume stream' : 'Pause stream');
    if (!on) { const held = Object.values(state.held); state.held = {}; held.forEach(onFrame); }
    toast(on ? 'Stream paused. The view is frozen.' : 'Stream resumed.');
    state.dirty = true;
  }
  function toggleMonitor() {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else if (document.documentElement.requestFullscreen) document.documentElement.requestFullscreen().catch(() => toast('Full screen is not available here.'));
  }
  function moveSelection(dir) {
    const rows = allRows();
    if (!rows.length) return;
    const i = rows.findIndex((r) => r.id === state.selected);
    state.selected = rows[Math.max(0, Math.min(rows.length - 1, i + dir))].id;
    state.dirty = true;
    requestAnimationFrame(() => document.querySelector(`tr[data-id="${CSS.escape(state.selected)}"]`)?.scrollIntoView({ block: 'nearest' }));
  }

  $('chains').addEventListener('click', (e) => { const b = e.target.closest('button'); if (b) setChain(b.dataset.chain); });
  for (const id of ['opp-body', 'near-body']) {
    $(id).addEventListener('click', (e) => { const tr = e.target.closest('tr'); if (tr) openDetail(tr.dataset.id); });
    $(id).addEventListener('keydown', (e) => {
      const tr = e.target.closest('tr');
      if (tr && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); e.stopPropagation(); openDetail(tr.dataset.id); }
    });
    $(id).addEventListener('focusin', (e) => { const tr = e.target.closest('tr'); if (tr && tr.dataset.id !== state.selected) { state.selected = tr.dataset.id; state.dirty = true; } });
  }
  document.querySelectorAll('th.sortable').forEach((th) => th.querySelector('button').addEventListener('click', () => {
    const key = th.dataset.sort;
    state.sort = { key, dir: state.sort.key === key ? -state.sort.dir : -1 };
    document.querySelectorAll('th.sortable').forEach((o) => o.removeAttribute('aria-sort'));
    th.setAttribute('aria-sort', state.sort.dir < 0 ? 'descending' : 'ascending');
    state.dirty = true;
  }));
  $('f-dex').addEventListener('change', (e) => { state.filters.dex = e.target.value; state.dirty = true; });
  $('f-net').addEventListener('input', (e) => { state.filters.net = e.target.value === '' ? null : Number(e.target.value); state.dirty = true; });
  $('f-size').addEventListener('input', (e) => { state.filters.size = e.target.value === '' ? null : Number(e.target.value); state.dirty = true; });
  $('mx-pair').addEventListener('change', (e) => { state.pair = e.target.value; state.dirty = true; });
  $('btn-pause').addEventListener('click', () => setPaused(!state.paused));
  $('btn-help').addEventListener('click', () => $('help').showModal());
  $('btn-full').addEventListener('click', toggleMonitor);
  $('d-close').addEventListener('click', closeDetail);
  $('d-prev').addEventListener('click', () => stepDetail(-1));
  $('d-next').addEventListener('click', () => stepDetail(1));
  $('detail-body').addEventListener('click', (e) => {
    const b = e.target.closest('.copy');
    if (!b) return;
    const text = b.dataset.copy;
    (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject()).then(() => toast('Copied.'), () => toast(text));
  });
  document.addEventListener('fullscreenchange', () => {
    // Esc in real full screen leaves full screen first. Close the view with it.
    if (!document.fullscreenElement && !$('detail').hidden && $('detail').dataset.fs === '1') closeDetail();
    $('detail').dataset.fs = document.fullscreenElement === $('detail') ? '1' : '';
  });
  document.addEventListener('keydown', (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const typing = /^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName);
    if ($('help').open) return;
    if (!$('detail').hidden) {
      if (e.key === 'Escape') { e.preventDefault(); closeDetail(); }
      else if (e.key === 'ArrowRight') stepDetail(1);
      else if (e.key === 'ArrowLeft') stepDetail(-1);
      return;
    }
    if (typing) return;
    if (e.key === '?') $('help').showModal();
    else if (e.key === 'f' || e.key === 'F') toggleMonitor();
    else if (e.key === 'p' || e.key === 'P') setPaused(!state.paused);
    else if (e.key === 'ArrowDown') { e.preventDefault(); moveSelection(1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); moveSelection(-1); }
    else if (e.key === 'Enter' && state.selected) openDetail(state.selected);
    else if (/^[1-7]$/.test(e.key)) { const b = $('chains').querySelectorAll('button')[Number(e.key) - 1]; if (b) setChain(b.dataset.chain); }
  });
  addEventListener('resize', () => { state.dirty = true; });
  setInterval(() => { $('s-clock').textContent = new Date().toISOString().slice(11, 19); }, 1000);

  // ---- start ------------------------------------------------------------------------------
  const Source = MODE === 'static' ? ReplaySource : LiveSource;
  new Source(onFrame, onMeta, onStatus).start();
  requestAnimationFrame(render);
  // Small hook so automated checks can open a view without synthetic input.
  window.arbRadar = { state, openDetail, closeDetail, setChain, allRows };
})();
