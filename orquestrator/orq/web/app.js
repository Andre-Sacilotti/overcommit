'use strict';

const $ = (id) => document.getElementById(id);
const state = {
  live: null,
  summary: null,
  week: null,
  heat: null,
  heatErr: null,
  timeline: [],
  lastKey: '',
  lastModel: undefined,
  window: '1h',
  family: 'all',
  summaryGen: 0,
  spark: [],
  cacheHistory: [],
  logTimer: null,
  sseOk: false,
  nosse: false,
};

const chatState = {
  models: [],
  model: 'orchestrator',
  messages: [],
  chats: [],
  chatId: null,
  chat: null,
  busy: false,
  controller: null,
  gen: 0,
  loaded: false,
  initialized: false,
};

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

const nf = new Intl.NumberFormat('pt-BR');
const dec = (v, d) => Number(v).toLocaleString('pt-BR', {minimumFractionDigits: d, maximumFractionDigits: d});
const fmtNum = (n) => (n === null || n === undefined || Number.isNaN(Number(n))) ? '—' : nf.format(Number(n));
const fmtTok = (n) => {
  n = Number(n);
  if (!n) return '0';
  if (n >= 1e9) return dec(n / 1e9, 2) + ' B';
  if (n >= 1e6) return dec(n / 1e6, n >= 1e8 ? 0 : 1) + ' M';
  if (n >= 1e3) return dec(n / 1e3, n >= 1e5 ? 0 : 1) + ' k';
  return String(Math.round(n));
};
const fmtPct = (n) => (n === null || n === undefined || Number.isNaN(Number(n))) ? '—' : dec(n, 1) + ' %';
const fmtMoney = (n, cur = 'US$', d = 2) => {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
  n = Number(n);
  const min = Math.pow(10, -d);
  if (n > 0 && n < min) return `${cur} <${min.toLocaleString('pt-BR', {minimumFractionDigits: d})}`;
  return `${cur} ${n.toLocaleString('pt-BR', {minimumFractionDigits: d, maximumFractionDigits: d})}`;
};
const fmtRate = (n) => Number(n).toLocaleString('pt-BR', {minimumFractionDigits: 2, maximumFractionDigits: 2});
const fmtKwh = (n) => {
  if (n === null || n === undefined) return '—';
  n = Number(n);
  return dec(n, n >= 10 ? 1 : 2) + ' kWh';
};
const fmtDur = (s) => {
  if (s === null || s === undefined || Number.isNaN(Number(s))) return '—';
  s = Number(s);
  if (s < 10) return dec(s, 1) + ' s';
  if (s < 60) return Math.round(s) + ' s';
  const m = Math.floor(s / 60), r = Math.round(s % 60);
  if (m < 60) return r ? `${m} min ${r} s` : `${m} min`;
  const h = Math.floor(m / 60);
  return m % 60 ? `${h} h ${m % 60} min` : `${h} h`;
};
const toMs = (v) => {
  if (v === null || v === undefined || v === '') return NaN;
  if (typeof v === 'number' || /^\d+(\.\d+)?$/.test(String(v))) {
    const n = Number(v);
    return n < 1e12 ? n * 1000 : n;
  }
  const t = Date.parse(String(v));
  return Number.isFinite(t) ? t : NaN;
};
const fmtTime = (v) => {
  const ms = toMs(v);
  if (!Number.isFinite(ms)) return '—';
  return new Date(ms).toLocaleTimeString('pt-BR', {hour: '2-digit', minute: '2-digit', second: '2-digit'});
};
const fmtDateTime = (v) => {
  const ms = toMs(v);
  if (!Number.isFinite(ms)) return '—';
  return new Date(ms).toLocaleString('pt-BR', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
};
const median = (arr) => {
  const s = arr.map(Number).filter(Number.isFinite).sort((a, b) => a - b);
  if (!s.length) return null;
  const m = s.length >> 1;
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
};
const gib = (mib) => Number(mib) / 1024;

const STATE_LABEL = {ready: 'no ar', starting: 'carregando', stopping: 'parando', stopped: 'parado', failed: 'falhou'};
const STATE_KIND = {ready: 'ok', starting: 'warn', stopping: 'warn', stopped: 'off', failed: 'err'};
const ICON_X = '<svg class="ic" viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 2.5l7 7M9.5 2.5l-7 7"/></svg>';
const ICON_WARN = '<svg class="ic" viewBox="0 0 12 12" aria-hidden="true"><path d="M6 1.5l5 9H1z"/><path d="M6 5v2.4M6 8.8v.2"/></svg>';

async function fetchJSON(url, opts) {
  const r = await fetch(url, {cache: 'no-store', ...(opts || {})});
  const text = await r.text();
  if (!r.ok) throw new Error(`${r.status}: ${text.slice(0, 300)}`);
  try { return JSON.parse(text); } catch { return text; }
}

function toast(msg, kind = 'info') {
  let box = document.querySelector('.toasts');
  if (!box) {
    box = document.createElement('div');
    box.className = 'toasts';
    document.body.appendChild(box);
  }
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.setAttribute('role', kind === 'error' ? 'alert' : 'status');
  const b = document.createElement('b');
  if (kind === 'error') b.innerHTML = `${ICON_X}Erro`;
  else b.textContent = kind === 'ok' ? 'Feito' : 'Aviso';
  const s = document.createElement('span');
  s.textContent = msg;
  el.append(b, s);
  box.appendChild(el);
  setTimeout(() => el.remove(), 6000);
}

function setConn(ok) {
  state.sseOk = ok;
  const el = $('conn');
  el.innerHTML = ok ? 'ao vivo' : `${ICON_X}offline`;
  el.className = 'conn ' + (ok ? 'ok' : 'err');
}

function pillClass(st) {
  return STATE_KIND[st] || 'warn';
}

// Figura: rotulo, valor e dica, dentro de um <dl class="figs">.
function card(label, value, hint = '', cls = '') {
  const c = cls === true ? 'small' : (cls || '');
  return `<div class="fig ${c}"><dt>${esc(label)}</dt><dd class="v">${esc(value)}</dd>${hint ? `<dd class="h">${esc(hint)}</dd>` : ''}</div>`;
}

const kvRow = (k, html) => `<dt>${esc(k)}</dt><dd>${html}</dd>`;
// Par rotulo/valor numa linha corrida (figuras secundarias, sem peso de destaque).
const linePair = (label, value, hint = '') =>
  `<div class="lp"><dt>${esc(label)}</dt><dd><b>${esc(value)}</b>${hint ? ` <span class="sub">${esc(hint)}</span>` : ''}</dd></div>`;

// ------------------------------------------------------------------ tooltip
function showTip(html, x, y) {
  const t = $('tip');
  t.innerHTML = html;
  t.hidden = false;
  const r = t.getBoundingClientRect();
  let left = x + 16, top = y + 16;
  if (left + r.width > innerWidth - 8) left = Math.max(8, x - r.width - 16);
  if (top + r.height > innerHeight - 8) top = Math.max(8, y - r.height - 16);
  t.style.left = left + 'px';
  t.style.top = top + 'px';
}
function hideTip() { $('tip').hidden = true; }
const tipRow = (key, value, label) =>
  `<div class="tr">${key ? `<i class="lk ${key}"></i>` : ''}<b>${esc(value)}</b><span>${esc(label)}</span></div>`;

// Tamanho real do svg, para desenhar em pixels (linhas de 2 px e pontos redondos, sem distorcer).
function svgBox(svg, h) {
  const w = Math.max(120, Math.round(svg.getBoundingClientRect().width || svg.parentElement.clientWidth || 600));
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.setAttribute('height', h);
  return w;
}

// Caminho com lacunas: quebra a linha quando faltam amostras por mais de `gap` segundos.
function gapPath(points, x, y, gap) {
  let d = '', prev = null;
  for (const [t, v] of points) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) { prev = null; continue; }
    const cmd = (prev === null || t - prev > gap) ? 'M' : 'L';
    d += `${cmd}${x(t).toFixed(1)} ${y(Number(v)).toFixed(1)}`;
    prev = t;
  }
  return d;
}

// ------------------------------------------------------------------ ao vivo: cabecalho e coluna "agora"
function updateHeader(status) {
  const st = status?.state || '—';
  const el = $('head-state');
  el.innerHTML = (st === 'failed' ? ICON_X : '') + esc(STATE_LABEL[st] || st);
  el.className = 'state ' + (STATE_KIND[st] || 'off');
  $('head-model').textContent = status?.current || 'nenhum modelo';
  $('head-updated').textContent = new Date().toLocaleTimeString('pt-BR');
}

function latestPerGpu(samples) {
  const map = new Map();
  for (const s of samples || []) map.set(s.gpu_index, s);
  return [...map.values()];
}

function ramValue(samples) {
  const s = (samples || [])[0];
  if (!s) return null;
  return {used: s.ram_used_mib, total: s.ram_total_mib};
}

// Guarda de memoria do agendador (status.memory): livre, nivel, perfil leve, ultima descarga.
function memGuardText(m) {
  if (!m || m.available_gib == null) return '';
  const lvl = {ok: '', warn: ' · RAM baixa', critical: ' · RAM crítica'}[m.level] || '';
  const bits = [`${dec(m.available_gib, 1)} GiB livres${lvl}`];
  if (m.loaded_profile === 'lowram') bits.push('coder no perfil leve');
  else if (m.low_ram_s_left > 0) bits.push(`perfil leve por ${fmtDur(m.low_ram_s_left)}`);
  if (m.last_ram_kill) bits.push(`descarregou ${m.last_ram_kill.model} às ${String(m.last_ram_kill.at).slice(11, 16)}`);
  return bits.join(' · ');
}

// Desde quando o modelo atual esta pronto, pela timeline (ultimas 24 h).
function readySince(model) {
  const tl = state.timeline || [];
  for (let i = tl.length - 1; i >= 0; i--) {
    const r = tl[i];
    if (r.model !== model) continue;
    if (r.state === 'ready') return Number(r.ts);
    if (r.state === 'stopped' || r.state === 'stopping' || r.state === 'starting') return null;
  }
  return null;
}

function nowFig(label, value, unit, hint) {
  return `<div class="nf"><dt>${esc(label)}</dt><dd class="v">${esc(value)}${unit ? `<small>${esc(unit)}</small>` : ''}</dd>${hint ? `<dd class="h">${esc(hint)}</dd>` : ''}</div>`;
}

function renderNow(live) {
  const st = live.status || {};
  const cur = st.current || null;
  const kind = st.state;
  const waiting = st.waiting || [];
  const inflight = Object.values(st.inflight || {}).reduce((a, b) => a + b, 0);

  const nameEl = $('now-model');
  const name = cur || 'nenhum modelo';
  if (nameEl.textContent !== name) {
    nameEl.textContent = name;
    if (state.lastModel !== undefined) {
      nameEl.classList.remove('swap');
      void nameEl.offsetWidth;
      nameEl.classList.add('swap');
    }
    state.lastModel = name;
  }
  nameEl.classList.toggle('idle', !cur);

  const bits = [];
  if (cur && kind === 'ready') {
    const since = readySince(cur);
    bits.push(since ? `no ar há ${fmtDur(Date.now() / 1000 - since)}` : 'no ar há mais de 24 h');
  } else if (kind) {
    bits.push(STATE_LABEL[kind] || kind);
  }
  bits.push(inflight ? `${inflight} em voo` : 'nada em voo');
  bits.push(waiting.length ? `${waiting.length} na fila, o mais antigo há ${fmtDur(waiting[0]?.age_s)}` : 'fila vazia');
  $('now-line').innerHTML = `<i class="dot ${STATE_KIND[kind] || 'off'}"></i>${esc(bits.join(' · '))}`;

  const reqs = (live.requests || []).filter((r) => r.status === 'ok');
  const ttft = median(reqs.map((r) => r.ttft_s));
  const decode = median(reqs.map((r) => r.decode_tps).filter((v) => v));
  let cached = 0, prompt = 0;
  for (const r of live.requests || []) { cached += r.cache_read_tokens || 0; prompt += r.prompt_tokens || 0; }
  const gpus = latestPerGpu(live.samples).filter((g) => g.gpu_index >= 0);
  const vUsed = gpus.reduce((a, g) => a + (g.vram_used_mib || 0), 0);
  const vTot = gpus.reduce((a, g) => a + (g.vram_total_mib || 0), 0);
  const ram = ramValue(live.samples);
  const n = (live.requests || []).length;
  $('now-figs').innerHTML = [
    nowFig(`TTFT p50 · ${n} pedidos`, ttft == null ? '—' : dec(ttft, 1), ttft == null ? '' : 's', ''),
    nowFig(`decode p50 · ${n} pedidos`, decode == null ? '—' : dec(decode, decode >= 100 ? 0 : 1), decode == null ? '' : 'tok/s', ''),
    nowFig(`cache hit · ${n} pedidos`, prompt ? dec(100 * cached / prompt, 1) : '—', prompt ? '%' : '', prompt ? `${fmtTok(cached)} de ${fmtTok(prompt)} tokens de prompt` : 'sem pedidos'),
    nowFig('VRAM', vTot ? `${dec(gib(vUsed), 1)} / ${dec(gib(vTot), 1)}` : '—', vTot ? 'GiB' : '',
      gpus.map((g) => `GPU ${g.gpu_index} ${dec(gib(g.vram_used_mib), 1)}`).join(' · ')),
    nowFig('RAM', ram ? `${dec(gib(ram.used), 1)} / ${dec(gib(ram.total), 1)}` : '—', ram ? 'GiB' : '', memGuardText(st.memory)),
  ].join('');

  const foot = [];
  const sw = (st.recent_swaps || [])[0];
  if (sw) foot.push(`última troca: ${sw.to} pronto em ${fmtDur(sw.ready_after_s)}, às ${sw.at}`);
  if (st.gpu_clock && st.gpu_clock.cap_mhz) foot.push(`teto de clock ${fmtNum(st.gpu_clock.cap_mhz)} MHz (fixo)`);
  $('now-foot').textContent = foot.join(' · ');
  $('live-queue').textContent = waiting.length ? `· ${waiting.length} na fila` : '· fila vazia';
}

// ------------------------------------------------------------------ pedidos: barras de duracao exata
function reqPhases(r) {
  const total = Math.max(0, Number(r.total_s) || 0);
  const q = Math.max(0, Number(r.queue_s) || 0);
  if (r.ttft_s === null || r.ttft_s === undefined) return {q, pre: null, dec: null, run: Math.max(0, total - q), total};
  const ttft = Number(r.ttft_s);
  return {q, pre: Math.max(0, ttft - q), dec: Math.max(0, total - ttft), total};
}

function statusCell(st) {
  if (st === 'ok') return '<span class="st ok">ok</span>';
  if (st === 'client_gone') return `<span class="st warn">${ICON_WARN}cliente saiu</span>`;
  return `<span class="st err">${ICON_X}${esc(st || 'erro')}</span>`;
}

const REQ_SHOWN = 8;

function renderRequests(reqs) {
  reqs = reqs || [];
  state.reqRows = reqs;
  const table = $('requests-table');
  const tbody = table.querySelector('tbody');
  const oneModel = new Set(reqs.map((r) => r.model)).size <= 1;
  table.classList.toggle('one-model', oneModel);
  const shown = state.reqAll ? reqs : reqs.slice(0, REQ_SHOWN);
  const maxT = Math.max(1, ...shown.map((r) => Number(r.total_s) || 0));
  tbody.innerHTML = shown.map((r, i) => {
    const p = reqPhases(r);
    const seg = (cls, v) => (v >= 0.05 ? `<i class="${cls}" style="flex:${v.toFixed(3)} 0 0"></i>` : '');
    const segs = p.pre === null ? seg('k-run', p.q) + seg('k-run', p.run)
      : seg('k-queue', p.q) + seg('k-new', p.pre) + seg('k-out', p.dec);
    const hit = r.prompt_tokens ? dec(100 * (r.cache_read_tokens || 0) / r.prompt_tokens, 0) + ' %' : '—';
    return `<tr data-i="${i}">
      <td class="t">${fmtTime(r.ts)}${r.aux ? ' <span class="pill">aux</span>' : ''}</td>
      <td class="m col-model">${esc(r.model)}</td>
      <td class="dur"><div class="barline"><span class="bar" style="width:calc((100% - 132px) * ${(p.total / maxT).toFixed(4)})">${segs}</span><span class="dv">${fmtDur(p.total)}</span>${p.q >= 0.05 ? `<span class="qv">fila ${fmtDur(p.q)}</span>` : ''}</div></td>
      <td class="num">${fmtDur(r.ttft_s)}</td>
      <td class="num">${r.decode_tps ? dec(r.decode_tps, 1) : '—'}</td>
      <td class="num">${hit}</td>
      <td class="stc">${r.status === 'ok' ? '' : statusCell(r.status)}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="7" class="empty">Nenhum pedido ainda.</td></tr>';
  const more = $('req-more');
  more.hidden = reqs.length <= REQ_SHOWN;
  more.textContent = state.reqAll ? `mostrar só os ${REQ_SHOWN} mais recentes` : `mostrar os ${reqs.length} pedidos`;
  more.setAttribute('aria-expanded', state.reqAll ? 'true' : 'false');
}

function requestTip(r) {
  const p = reqPhases(r);
  const rows = [`<div class="tt">${esc(r.model)} · ${fmtTime(r.ts)}</div>`];
  if (p.pre === null) {
    rows.push(tipRow('k-run', fmtDur(p.total), 'total, sem streaming'));
  } else {
    rows.push(tipRow('k-queue', fmtDur(p.q), 'fila'));
    rows.push(tipRow('k-new', fmtDur(p.pre), 'prefill'));
    rows.push(tipRow('k-out', fmtDur(p.dec), 'decode'));
    rows.push(tipRow('', fmtDur(p.total), 'total'));
  }
  if (r.prompt_tokens) rows.push(tipRow('', fmtNum(r.prompt_tokens), `tokens de prompt, ${dec(100 * (r.cache_read_tokens || 0) / r.prompt_tokens, 1)} % do cache`));
  if (r.completion_tokens) rows.push(tipRow('', fmtNum(r.completion_tokens), 'tokens gerados'));
  if (r.error) rows.push(`<div class="te">${esc(String(r.error).slice(0, 200))}</div>`);
  return rows.join('');
}

// O antigo painel de eventos foi para a aba Logs (fonte events.jsonl).
function renderEvents() {}

// ------------------------------------------------------------------ mapa de calor: tokens por hora, 7 dias
const WEEKDAY = ['dom', 'seg', 'ter', 'qua', 'qui', 'sex', 'sáb'];
const pad2 = (n) => String(n).padStart(2, '0');
const dayKey = (d) => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;

function heatModel() {
  const h = state.heat;
  if (!h) return null;
  const cells = new Map();
  for (const c of h.cells || []) {
    const k = `${c.day}|${c.hour}`;
    const cur = cells.get(k) || {tokens: 0, requests: 0, cache: 0, out: 0, prompt: 0, models: {}};
    const t = (c.prompt_tokens || 0) + (c.completion_tokens || 0);
    cur.tokens += t;
    cur.requests += c.requests || 0;
    cur.cache += c.cache_read_tokens || 0;
    cur.prompt += c.prompt_tokens || 0;
    cur.out += c.completion_tokens || 0;
    cur.models[c.model] = (cur.models[c.model] || 0) + t;
    cells.set(k, cur);
  }
  const start = new Date(Number(h.since) * 1000);
  const days = [];
  for (let i = 0; i < (h.days || 7); i++) {
    const d = new Date(start.getFullYear(), start.getMonth(), start.getDate() + i);
    days.push(d);
  }
  // classes por quintil das horas com uso: cada tom cobre um quinto das horas ativas da semana
  const vals = [...cells.values()].map((c) => c.tokens).filter((v) => v > 0).sort((a, b) => a - b);
  const q = (f) => vals[Math.min(vals.length - 1, Math.floor(f * vals.length))];
  const breaks = vals.length ? [0.2, 0.4, 0.6, 0.8].map(q) : [];
  return {cells, days, breaks, min: vals.length ? vals[0] : 0, max: vals.length ? vals[vals.length - 1] : 0};
}

const heatClass = (v, m) => {
  if (!v) return 0;
  let k = 1;
  for (const b of m.breaks) if (v >= b) k++;
  return Math.min(5, k);
};

function renderHeat() {
  const box = $('heat');
  if (state.heatErr) {
    const missing = /^404/.test(state.heatErr);
    box.innerHTML = `<p class="empty block">${missing
      ? 'O mapa usa a rota nova <span class="mono">/api/usage/hourly</span>, que passa a responder quando o orquestrador reiniciar (num momento sem pedido em voo).'
      : 'Não consegui ler o uso por hora: ' + esc(state.heatErr)}</p>`;
    $('heat-scale').innerHTML = '';
    $('heat-table').innerHTML = '';
    return;
  }
  const m = heatModel();
  if (!m) { box.innerHTML = '<p class="empty block">carregando…</p>'; return; }
  const now = new Date();
  const todayKey = dayKey(now);
  const curHour = now.getHours();
  let html = '<div class="hrow head" role="row"><span class="hl"></span>';
  for (let hr = 0; hr < 24; hr++) {
    const isNow = hr === curHour;
    const lab = isNow ? 'agora' : (hr % 3 === 0 && Math.abs(hr - curHour) > 1 ? pad2(hr) : '');
    html += `<span class="hh${isNow ? ' now' : ''}${hr && hr % 6 === 0 ? ' m6' : ''}" role="columnheader">${lab}</span>`;
  }
  html += '<span class="ht">total</span></div>';
  const tableRows = [];
  m.days.forEach((d, ri) => {
    const key = dayKey(d);
    const isToday = key === todayKey;
    const label = isToday ? 'hoje' : `${WEEKDAY[d.getDay()]} ${pad2(d.getDate())}/${pad2(d.getMonth() + 1)}`;
    const labelHtml = isToday ? 'hoje' : `<span class="wd">${WEEKDAY[d.getDay()]}</span><span class="dd"> ${pad2(d.getDate())}/${pad2(d.getMonth() + 1)}</span>`;
    let total = 0, reqs = 0, peak = null;
    html += `<div class="hrow" role="row"><span class="hl" role="rowheader">${labelHtml}</span>`;
    for (let hr = 0; hr < 24; hr++) {
      const c = m.cells.get(`${key}|${hr}`);
      const v = c ? c.tokens : 0;
      total += v;
      reqs += c ? c.requests : 0;
      if (c && (!peak || v > peak.v)) peak = {v, hr};
      const fut = isToday && hr > curHour;
      const isNow = isToday && hr === curHour;
      const cls = fut ? 'fut' : `c${heatClass(v, m)}`;
      const aria = `${label}, ${pad2(hr)}h: ${fut ? 'ainda não chegou' : (v ? fmtTok(v) + ' tokens' : 'sem uso')}`;
      html += `<span class="hc ${cls}${isNow ? ' now' : ''}${hr && hr % 6 === 0 ? ' m6' : ''}" role="gridcell" tabindex="${ri === m.days.length - 1 && hr === curHour ? 0 : -1}" data-k="${key}|${hr}" data-r="${ri}" data-c="${hr}" data-l="${esc(label)}" aria-label="${esc(aria)}"></span>`;
    }
    html += `<span class="ht">${total ? fmtTok(total) : '—'}</span></div>`;
    tableRows.push(`<tr><td>${label}</td><td class="num">${total ? fmtTok(total) : '—'}</td><td class="num">${fmtNum(reqs)}</td><td class="num">${peak ? `${pad2(peak.hr)}h · ${fmtTok(peak.v)}` : '—'}</td></tr>`);
  });
  box.innerHTML = html;
  box.dataset.ready = '1';
  const edges = [m.min, ...m.breaks, m.max];
  const sw = [1, 2, 3, 4, 5].map((k) => `<span class="sw"><i class="c${k}"></i>${k < 5 ? `<small>${fmtTok(edges[k])}</small>` : ''}</span>`).join('');
  $('heat-scale').innerHTML = m.max
    ? `<span class="sc-end">${fmtTok(m.min)} tokens</span><span class="sc-bar">${sw}</span><span class="sc-end">${fmtTok(m.max)}</span>`
      + '<span class="sc-none"><i class="c0"></i>sem uso</span>'
      + '<p class="sc-note">tokens por hora · cada tom cobre um quinto das horas com uso</p>'
    : '<span>sem pedidos nos últimos 7 dias</span>';
  $('heat-table').innerHTML = `<table class="data compact"><thead><tr><th>dia</th><th class="num">tokens</th><th class="num">pedidos</th><th class="num">hora de pico</th></tr></thead><tbody>${tableRows.join('')}</tbody></table>`;
  state.heatModel = m;
}

function heatTip(el) {
  const m = state.heatModel;
  if (!m) return '';
  const [day, hr] = el.dataset.k.split('|');
  const c = m.cells.get(`${day}|${hr}`);
  const head = `<div class="tt">${esc(el.dataset.l)} · ${pad2(hr)}h–${pad2((Number(hr) + 1) % 24)}h</div>`;
  if (el.classList.contains('fut')) return head + '<div class="tr"><span>ainda não chegou</span></div>';
  if (!c) return head + '<div class="tr"><span>sem uso</span></div>';
  const tops = Object.entries(c.models).sort((a, b) => b[1] - a[1]).slice(0, 3)
    .map(([mm, v]) => tipRow('', fmtTok(v), mm)).join('');
  return head + tipRow('', fmtTok(c.tokens), 'tokens')
    + tipRow('', fmtNum(c.requests), 'pedidos')
    + tipRow('', c.prompt ? dec(100 * c.cache / c.prompt, 1) + ' %' : '—', 'do prompt veio do cache')
    + (tops ? '<div class="tsep"></div>' + tops : '');
}

async function fetchHeat() {
  try {
    state.heat = await fetchJSON('/api/usage/hourly?days=7');
    state.heatErr = null;
  } catch (e) {
    state.heatErr = e.message;
  }
  renderHeat();
}

// ------------------------------------------------------------------ tokens: 3 maiores modelos em 7 dias
const tokTotal = (x) => (x.prompt_tokens || 0) + (x.completion_tokens || 0);
const tokParts = (x) => {
  const cache = x.cache_read_tokens || 0;
  const fresh = x.cache_new_tokens != null ? x.cache_new_tokens : Math.max(0, (x.prompt_tokens || 0) - cache);
  return {cache, fresh, out: x.completion_tokens || 0};
};
const segBar = (p, extra = '') => {
  const part = (cls, v, label) => (v > 0 ? `<i class="${cls}" style="flex:${v} 0 0" title="${esc(label)}: ${fmtTok(v)}"></i>` : '');
  return `<span class="seg-bar" ${extra}>${part('k-cache', p.cache, 'do cache')}${part('k-new', p.fresh, 'entrada nova')}${part('k-out', p.out, 'saída')}</span>`;
};

function renderTop3() {
  const box = $('top3');
  const s = state.week;
  if (!s) return;
  const models = s.models || {};
  const top = Object.keys(models).sort((a, b) => tokTotal(models[b]) - tokTotal(models[a])).slice(0, 3);
  box.innerHTML = top.map((mid) => {
    const x = models[mid];
    const p = tokParts(x);
    return `<div class="t3">
      <div class="t3-name">${esc(mid)}</div>
      <div class="t3-v">${fmtTok(tokTotal(x))}<small>tokens</small></div>
      ${segBar(p, `role="img" aria-label="${esc(`${fmtTok(p.cache)} do cache, ${fmtTok(p.fresh)} de entrada nova, ${fmtTok(p.out)} de saída`)}"`)}
      <p class="t3-h">${fmtTok(p.cache)} do cache · ${fmtTok(p.fresh)} novos · ${fmtTok(p.out)} de saída · ${fmtNum(x.requests)} pedidos</p>
    </div>`;
  }).join('') || '<p class="empty">Nenhum pedido nos últimos 7 dias.</p>';
}

async function fetchWeek() {
  try {
    state.week = await fetchJSON('/api/summary?window=7d&family=all');
    renderTop3();
  } catch (e) {
    $('top3').innerHTML = `<p class="empty">Não consegui ler o resumo de 7 dias: ${esc(e.message)}</p>`;
  }
}

// ------------------------------------------------------------------ GPU: uma coluna por placa, 15 min
const GPU_METRICS = [
  {key: 'vram', strip: true, label: 'VRAM', get: (s) => gib(s.vram_used_mib), dom: (s) => [0, gib(s.vram_total_mib || 12288)],
    fmt: (v, s) => `${dec(v, 1)} / ${dec(gib(s.vram_total_mib || 0), 0)} GiB`},
  {key: 'util', strip: true, label: 'uso', get: (s) => s.util_pct, dom: () => [0, 100], fmt: (v) => `${dec(v, 0)} %`},
  {key: 'temp', label: 'temperatura', get: (s) => s.temp_c, dom: () => [20, 90], fmt: (v) => `${dec(v, 0)} °C`},
  {key: 'power', label: 'potência', get: (s) => s.power_w, dom: (s, max) => [0, Math.max(120, max)], fmt: (v) => `${dec(v, v >= 100 ? 0 : 1)} W`},
];
const STRIP_H = 46;

function renderGpu() {
  const box = $('gpu-strips');
  const rows = state.spark.filter((r) => r.gpu_index >= 0);
  if (!rows.length) {
    box.innerHTML = '<p class="empty">Sem amostras da GPU (o sampler roda com gpu.check=true).</p>';
    return;
  }
  const byGpu = new Map();
  for (const r of rows) {
    if (!byGpu.has(r.gpu_index)) byGpu.set(r.gpu_index, []);
    byGpu.get(r.gpu_index).push(r);
  }
  const tMax = Math.max(...rows.map((r) => Number(r.ts)));
  const tMin = tMax - 15 * 60;
  const ids = [...byGpu.keys()].sort((a, b) => a - b);
  const sig = ids.join(',');
  if (box.dataset.sig !== sig) {
    box.dataset.sig = sig;
    box.innerHTML = ids.map((gi) => `<div class="gpu-col" data-gpu="${gi}">
      <h3 class="sub-head">GPU ${gi} <span class="note" data-name></span><span class="gpu-now" data-now></span></h3>
      ${GPU_METRICS.filter((m) => m.strip).map((m) => `<div class="strip"><span class="sl">${m.label}</span><div class="pw"><svg data-m="${m.key}" class="plot" aria-label="${m.label} da GPU ${gi}" role="img"></svg><i class="xh" hidden></i></div><span class="sv" data-v="${m.key}"></span></div>`).join('')}
      <div class="axis"><span>−15 min</span><span>−10 min</span><span>−5 min</span><span>agora</span></div>
    </div>`).join('');
  }
  for (const gi of ids) {
    const col = box.querySelector(`.gpu-col[data-gpu="${gi}"]`);
    const list = byGpu.get(gi).filter((r) => Number(r.ts) >= tMin).sort((a, b) => a.ts - b.ts);
    const last = list[list.length - 1];
    col.querySelector('[data-name]').textContent = last?.gpu_name ? last.gpu_name.replace('NVIDIA GeForce ', '') : '';
    col.querySelector('[data-now]').textContent = last
      ? GPU_METRICS.filter((m) => !m.strip).map((m) => { const v = Number(m.get(last)); return Number.isFinite(v) ? m.fmt(v, last) : '—'; }).join(' · ')
      : '';
    col._rows = list;
    col._dom = [tMin, tMax];
    for (const m of GPU_METRICS.filter((mm) => mm.strip)) {
      const svg = col.querySelector(`svg[data-m="${m.key}"]`);
      const w = svgBox(svg, STRIP_H);
      const vals = list.map((r) => Number(m.get(r))).filter(Number.isFinite);
      const [d0, d1] = m.dom(last || {}, vals.length ? Math.max(...vals) : 0);
      const x = (t) => (t - tMin) / (tMax - tMin) * (w - 2) + 1;
      const y = (v) => STRIP_H - 3 - Math.max(0, Math.min(1, (v - d0) / (d1 - d0))) * (STRIP_H - 8);
      const pts = list.map((r) => [Number(r.ts), m.get(r)]);
      const line = gapPath(pts, x, y, 10);
      svg.innerHTML = `<line class="base" x1="0" x2="${w}" y1="${STRIP_H - 2.5}" y2="${STRIP_H - 2.5}"/>`
        + (line ? `<path class="wash" d="${areaPath(pts, x, y, STRIP_H - 3, 10)}"/><path class="ln" d="${line}"/>` : '');
      const v = last ? Number(m.get(last)) : NaN;
      col.querySelector(`[data-v="${m.key}"]`).textContent = Number.isFinite(v) ? m.fmt(v, last) : '—';
    }
  }
  const gpus = ids.length;
  $('gpu-note').textContent = 'passe o mouse para ler um instante';
}

// Area clara sob a linha: um poligono por trecho continuo, fechado ate a base (as lacunas ficam vazias).
function areaPath(pts, x, y, base, gap) {
  let d = '', seg = [], prev = null;
  const close = () => {
    if (seg.length) {
      d += `M${seg[0][0].toFixed(1)} ${base}` + seg.map(([px, py]) => `L${px.toFixed(1)} ${py.toFixed(1)}`).join('')
        + `L${seg[seg.length - 1][0].toFixed(1)} ${base}Z`;
    }
    seg = [];
  };
  for (const [t, v] of pts) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) { close(); prev = null; continue; }
    if (prev !== null && t - prev > gap) close();
    seg.push([x(t), y(Number(v))]);
    prev = t;
  }
  close();
  return d;
}

function gpuHover(ev) {
  const col = ev.target.closest('.gpu-col');
  if (!col || !col._rows || !col._rows.length) return;
  const pw = col.querySelector('.pw');
  const r = pw.getBoundingClientRect();
  const fx = (ev.clientX - r.left) / r.width;
  if (fx < 0 || fx > 1) { gpuLeave(ev); return; }
  const [t0, t1] = col._dom;
  const t = t0 + fx * (t1 - t0);
  let best = col._rows[0];
  for (const s of col._rows) if (Math.abs(s.ts - t) < Math.abs(best.ts - t)) best = s;
  const px = ((best.ts - t0) / (t1 - t0)) * 100;
  col.querySelectorAll('.xh').forEach((xh) => { xh.hidden = false; xh.style.left = px + '%'; });
  const rows = GPU_METRICS.map((m) => {
    const v = Number(m.get(best));
    return tipRow('', Number.isFinite(v) ? m.fmt(v, best) : '—', m.label);
  }).join('');
  showTip(`<div class="tt">GPU ${col.dataset.gpu} · ${fmtTime(best.ts)}</div>${rows}`, ev.clientX, ev.clientY);
}
function gpuLeave(ev) {
  const col = ev.target.closest ? ev.target.closest('.gpu-col') : null;
  (col ? [col] : document.querySelectorAll('.gpu-col')).forEach((c) => c.querySelectorAll('.xh').forEach((xh) => { xh.hidden = true; }));
  hideTip();
}

// ------------------------------------------------------------------ motor: quando estava processando
// O motor ik2 nao preenche n_prompt_tokens; amostra sem esse numero e "desconhecida", nunca zero
// (era isso que quebrava a linha antiga de cache). Com ocupacao conhecida, desenha a linha do KV.
const MOTOR_H = 30;

function renderCache(live) {
  live = live || state.live;
  if (!live) return;
  const slots = (((live.cache || {}).latest) || []).filter((s) => s.n_ctx);
  const ctxAll = slots.reduce((a, s) => a + (s.n_ctx || 0), 0);
  const svg = $('motor-plot');
  const w = svgBox(svg, MOTOR_H);
  const hist = ((live.cache && live.cache.history && live.cache.history.length > 20 ? live.cache.history : null) || state.cacheHistory || []);
  const byTs = new Map();
  for (const h of hist) {
    if (!h.n_ctx) continue;
    const t = Number(h.ts);
    const cur = byTs.get(t) || {used: 0, total: 0, known: true, proc: false};
    if (h.n_prompt_tokens === null || h.n_prompt_tokens === undefined) cur.known = false;
    else cur.used += h.n_prompt_tokens;
    cur.total += h.n_ctx;
    cur.proc = cur.proc || !!h.is_processing;
    byTs.set(t, cur);
  }
  const tMax = Date.now() / 1000, tMin = tMax - 15 * 60;
  const vis = [...byTs.entries()].sort((a, b) => a[0] - b[0]).filter(([t]) => t >= tMin);
  const x = (t) => Math.max(0, (t - tMin) / (tMax - tMin)) * (w - 2) + 1;
  let out = `<line class="base" x1="0" x2="${w}" y1="${MOTOR_H - 0.5}" y2="${MOTOR_H - 0.5}"/>`;
  let value = '—';
  if (vis.some(([, v]) => v.known)) {
    const y = (v) => MOTOR_H - 2 - v / 100 * (MOTOR_H - 6);
    out += `<path class="ln ink" d="${gapPath(vis.map(([t, v]) => [t, v.known ? 100 * v.used / Math.max(1, v.total) : null]), x, y, 30)}"/>`;
    const lastKnown = [...vis].reverse().find(([, v]) => v.known);
    value = lastKnown ? `KV ${dec(100 * lastKnown[1].used / Math.max(1, lastKnown[1].total), 0)} %` : '—';
  } else if (vis.length) {
    let run = null, busy = 0, seen = 0, prev = null;
    const flush = () => {
      if (!run) return;
      const xa = x(run[0]), xb = Math.max(xa + 2, x(run[1]));
      out += `<rect class="busy" x="${xa.toFixed(1)}" y="2" width="${(xb - xa).toFixed(1)}" height="${MOTOR_H - 4}"/>`;
      run = null;
    };
    for (const [t, v] of vis) {
      const gap = prev !== null && t - prev > 10;
      if (gap) flush();
      if (prev !== null && !gap) { seen += t - prev; if (v.proc) busy += t - prev; }
      if (v.proc) { if (!run) run = [t, t]; run[1] = t; } else flush();
      prev = t;
    }
    flush();
    value = `ativo ${dec(100 * busy / Math.max(1, seen), 0)} %`;
  }
  svg.innerHTML = out;
  svg.setAttribute('aria-label', vis.length ? `motor nos últimos 15 min: ${value}` : 'sem leitura do motor');
  $('motor-v').textContent = value;
  $('motor-note').textContent = slots.length
    ? `${slots[0].model || ''} · contexto de ${fmtTok(ctxAll)} tokens · ${slots.some((s) => s.is_processing) ? 'processando agora' : 'ocioso agora'}`
    : 'nenhum motor com /slots no ar';
}

// ------------------------------------------------------------------ park (IK2_PARK)
const fmtBytes = (b) => {
  if (b === null || b === undefined || Number.isNaN(Number(b))) return '—';
  b = Number(b);
  if (b >= 1024 ** 3) return dec(b / 1024 ** 3, 2) + ' GiB';
  if (b >= 1024 ** 2) return Math.round(b / 1024 ** 2) + ' MiB';
  if (b >= 1024) return Math.round(b / 1024) + ' KiB';
  return b ? b + ' B' : '0';
};
const parkHit = (s) => (s && s.prompt_tokens) ? 100 * (s.reused_tokens || 0) / s.prompt_tokens : null;
const parkKind = (sub, conv) => (String(conv) === '0' ? 'sem sessão' : (sub ? 'subagente' : 'principal'));
const parkSid = (s, conv) => (s && s.sid) ? s.sid : (String(conv) === '0' ? '—' : '#' + BigInt(conv).toString(16).slice(-8));

function renderPark(live) {
  const pk = live && live.park;
  const tbody = $('park-table').querySelector('tbody');
  const sbody = $('park-sessions').querySelector('tbody');
  if (!pk || !pk.data || !pk.data.engine) {
    $('park-cards').innerHTML = '';
    tbody.innerHTML = '<tr><td colspan="10" class="empty">Nenhum modelo com park no ar. O coder-ink com IK2_PARK aparece aqui depois do primeiro pedido.</td></tr>';
    sbody.innerHTML = '';
    $('park-note').textContent = '';
    $('park-sessions-count').textContent = '';
    return;
  }
  const e = pk.data.engine, sess = pk.data.sessions || [], rates = pk.rates || {}, tot = e.tot || {};
  const byConv = new Map(sess.map((s) => [String(s.conv), s]));
  const slots = e.slots || [];
  const used = slots.filter((s) => s.used);
  const inModel = e.model && e.model.slot >= 0 ? e.model.slot : -1;
  const onDisk = used.filter((s) => s.disk && s.i !== inModel).length;
  const inRam = used.filter((s) => !s.disk && s.i !== inModel).length;
  const tps = rates.prefill_tps;
  const savedS = (t) => (tps ? t / tps : null);
  const copyS = ((tot.in_ms || 0) + (tot.out_ms || 0)) / 1000;
  const usd = rates.input_usd_m != null ? (tot.saved || 0) * rates.input_usd_m / 1e6 : null;
  const brl = usd != null && rates.usd_brl ? usd * rates.usd_brl : null;
  let prompt = 0, reused = 0;
  for (const s of sess) { prompt += s.prompt_tokens || 0; reused += s.reused_tokens || 0; }
  const avg = (ms, n) => n ? Math.round(ms / n) + ' ms' : '—';
  const lag = Math.max(0, Number(live.ts || 0) - Number(e.ts || live.ts || 0));
  $('park-cards').innerHTML = `<dl class="park-lead">${card('vagas em uso', `${used.length} / ${e.n}`,
      `${inModel >= 0 ? '1 no modelo · ' : ''}${inRam} na RAM · ${onDisk} no disco`, 'big')}</dl><dl class="line">${[
    linePair('cache hit das sessões', prompt ? fmtPct(100 * reused / prompt) : '—',
             `${fmtTok(reused)} de ${fmtTok(prompt)} tokens · ${sess.length} ${sess.length === 1 ? 'sessão' : 'sessões'}`),
    linePair('prefill evitado', `${fmtTok(tot.saved || 0)} tokens`,
             savedS(tot.saved || 0) != null ? `≈ ${fmtDur(savedS(tot.saved || 0))} a ${Math.round(tps)} tok/s medidos` : 'sem taxa de prefill medida'),
    linePair('custo das cópias', fmtDur(copyS),
             `${fmtNum(tot.ins || 0)} voltas (${avg(tot.in_ms || 0, tot.ins)}) · ${fmtNum(tot.outs || 0)} saídas (${avg(tot.out_ms || 0, tot.outs)})`),
    linePair('RAM fixada', fmtBytes(e.pinned_b), `teto ${fmtBytes(e.cap_b)} · ${fmtBytes(e.free_b)} livres para reuso`),
    linePair('economia de energia', brl != null ? fmtMoney(brl, 'R$', 3) : '—',
             usd != null ? `${fmtMoney(usd, 'US$', 4)} pelo preço local de entrada` : 'sem preço local medido'),
  ].join('')}</dl>`;

  const rows = slots.map((s) => {
    const ss = byConv.get(String(s.conv));
    let where = 'livre', cls = 'free';
    if (s.used) {
      if (s.i === inModel) { where = 'no modelo'; cls = 'model'; }
      else if (s.disk) { where = 'disco'; cls = 'disk'; }
      else { where = 'RAM'; cls = 'ram'; }
    }
    if (!s.used) {
      return `<tr class="dim"><td class="num">${s.i}</td><td colspan="2">—</td><td><span class="where free">livre</span></td><td colspan="6"></td></tr>`;
    }
    const age = s.age_s >= 0 ? `há ${fmtDur(s.age_s + lag)}` : '—';
    const hold = s.disk ? `disco ${fmtBytes(s.disk_b)} + RAM ${fmtBytes(s.ram_b)} · ${fmtBytes(s.wr_b || 0)} gravados` : `RAM ${fmtBytes(s.ram_b)}`;
    const sv = savedS(s.saved || 0);
    return `<tr>
      <td class="num">${s.i}</td>
      <td class="mono" title="${esc(ss && ss.parent ? 'pai: ' + ss.parent : '')}">${esc(parkSid(ss, s.conv))}</td>
      <td>${parkKind(s.sub, s.conv)}</td>
      <td><span class="where ${cls}" title="${esc(hold)}">${where}</span></td>
      <td class="num">${fmtNum(s.pos)} <span class="sub">${fmtBytes(s.pos * (e.pos_b || 0))}</span></td>
      <td class="num">${age}</td>
      <td class="num">${ss ? fmtPct(parkHit(ss)) : '—'}</td>
      <td class="num">${fmtTok(s.saved || 0)}${sv != null && s.saved ? ` <span class="sub">${fmtDur(sv)}</span>` : ''}</td>
      <td class="num">${s.ins}/${s.outs} <span class="sub">${dec((s.in_ms + s.out_ms) / 1000, 1)} s</span></td>
      <td class="park-act">
        <button class="btn mini" data-park-op="disk" data-slot="${s.i}"${s.disk ? ' disabled title="já está no disco"' : ' title="Grava a conversa no disco e libera a RAM fixada dela; ela continua guardada"'}>standby em disco</button>
        <button class="btn mini danger" data-park-op="drop" data-slot="${s.i}" data-label="${esc(parkSid(ss, s.conv))}" title="${s.i === inModel ? 'Apaga a conversa guardada e a que está no modelo' : 'Apaga a conversa guardada desta vaga'}">excluir</button>
      </td>
    </tr>`;
  });
  if (inModel < 0 && e.model && e.model.pos > 0) {
    const ss = byConv.get(String(e.model.conv));
    rows.unshift(`<tr>
      <td class="num">—</td>
      <td class="mono">${esc(parkSid(ss, e.model.conv))}</td>
      <td>${parkKind(e.model.sub, e.model.conv)}</td>
      <td><span class="where model">no modelo</span></td>
      <td class="num">${fmtNum(e.model.pos)} <span class="sub">${fmtBytes(e.model.pos * (e.pos_b || 0))}</span></td>
      <td class="num">agora</td>
      <td class="num">${ss ? fmtPct(parkHit(ss)) : '—'}</td>
      <td colspan="2" class="sub">ainda não saiu do modelo</td>
      <td></td>
    </tr>`);
  }
  tbody.innerHTML = rows.join('');

  sbody.innerHTML = sess.slice(0, 12).map((s) => {
    const fresh = (s.prompt_tokens || 0) - (s.reused_tokens || 0);
    return `<tr>
      <td class="mono" title="${esc(s.parent ? 'pai: ' + s.parent : '')}">${esc(parkSid(s, s.conv))}</td>
      <td>${parkKind(s.sub, s.conv)}</td>
      <td class="num">${fmtNum(s.requests)}</td>
      <td class="num">${fmtPct(parkHit(s))}</td>
      <td class="num">${fmtTok(s.prompt_tokens)}</td>
      <td class="num">${fmtTok(fresh)}</td>
      <td class="num">${fmtDur((s.prompt_ms || 0) / 1000)}</td>
      <td class="num">${fmtTime(s.last_ts)}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="8" class="empty">Sem pedidos desde que o motor subiu.</td></tr>';

  $('park-sessions-count').textContent = `${sess.length} ${sess.length === 1 ? 'sessão' : 'sessões'}`;
  $('park-head').textContent = `${pk.model} · ${e.n} vagas · ${fmtBytes(e.pos_b * 1024)} por mil posições${e.disk_on ? ' · disco ligado' : ''}`;
  $('park-note').textContent =
    `Atualizado no fim de cada pedido (o último há ${fmtDur(lag)}). Cache hit = tokens do prompt que o motor já tinha ` +
    `(na conversa do modelo ou trazidos de volta da RAM ou do disco) sobre os tokens do prompt, por sessão do opencode. ` +
    `Prefill evitado = posições trazidas de volta por cópia; o tempo usa a taxa de prefill medida do modelo, e a energia, o ` +
    `preço local de entrada. Conversas menores que ${fmtNum(e.min)} posições não são guardadas.`;
}

async function fetchCache() {
  try {
    const d = await fetchJSON('/api/cache?minutes=15&limit=2000');
    state.cacheHistory = d.samples || [];
    if (state.live) renderCache(state.live);
  } catch (e) { /* silencioso */ }
}

async function fetchTimeline() {
  try {
    const d = await fetchJSON('/api/timeline?minutes=1440&limit=500');
    state.timeline = d.timeline || [];
    if (state.live) renderNow(state.live);
  } catch (e) { /* silencioso */ }
}

function updateLive() {
  const live = state.live;
  if (!live) return;
  updateHeader(live.status);
  const key = `${live.status?.current}|${live.status?.state}`;
  if (key !== state.lastKey) {
    state.lastKey = key;
    fetchTimeline();
  }
  renderNow(live);
  renderRequests(live.requests);
  const latest = live.samples || [];
  if (latest.length) {
    const t = Number(latest[0].ts);
    if (!state.spark.length || state.spark[state.spark.length - 1].ts !== t) {
      for (const s of latest) state.spark.push(s);
      if (state.spark.length > 1200) state.spark = state.spark.slice(-1200);
    }
  }
  if (isLiveVisible()) renderGpu();
  renderCache(live);
  renderPark(live);
  renderPersistent(live);
  renderLease(live.status);
  if (live.consultants) renderConsultants(live.consultants);
  $('footer-ts').textContent = new Date().toLocaleString('pt-BR');
}

// ------------------------------------------------------------------ modo persistente
const PR_STATE = { active: 'ativo', done: 'objetivo cumprido', incomplete: 'prazo esgotado', stopped: 'desligado' };
const PR_REASON = { activated: 'ativado', turn_start: 'turno novo', updated: 'renovado', satisfied: 'persistent_done', reasoning_deadline_exceeded: 'prazo vencido', stopped: 'off' };
const PR_KIND = { attempt: 'tentativa', done: 'concluído', final: 'resposta final', note: 'nota' };
const prRem = (run, now) => {
  if (!run || run.state !== 'active' || run.deadline_ts == null) {
    return { text: run && run.ended_ts ? 'fim ' + fmtTime(run.ended_ts) : '—', cls: '' };
  }
  const rem = Number(run.deadline_ts) - now;
  if (!Number.isFinite(rem)) return { text: '—', cls: '' };
  if (rem <= 0) return { text: 'prazo vencido', cls: ' over' };
  const low = run.duration_s && rem <= Number(run.duration_s) * 0.1;
  return { text: fmtDur(rem), cls: low ? ' low' : '' };
};
function renderPersistent(live) {
  const box = $('persistent-list');
  if (!box) return;
  const runs = (live && live.persistent) || [];
  if (!runs.length) {
    box.innerHTML = '<p class="empty">Nenhuma sessão em modo persistente. Use /persistent [duração] &lt;objetivo&gt; numa sessão do opencode2.</p>';
    return;
  }
  const now = Date.now() / 1000;
  // o SSE re-renderiza a lista a cada 2 s; guarda quais "ver objetivo, resultados e diário" estao abertos
  const openRuns = new Set();
  box.querySelectorAll('article.pr').forEach((el) => {
    if (el.dataset.runId && el.querySelector('details.pr-more[open]')) openRuns.add(el.dataset.runId);
  });
  box.innerHTML = runs.map((run) => {
    const state = String(run.state || 'active');
    const label = PR_STATE[state] || state;
    const rem = prRem(run, now);
    const model = [run.model, run.agent].filter(Boolean).map(esc).join(' · ') || 'modelo —';
    const objective = String(run.objective || '').trim();
    const notes = Array.isArray(run.notes) ? run.notes : [];
    const results = Array.isArray(run.results) ? run.results : [];
    const latest = results.length ? results[results.length - 1] : null;
    const resultsHtml = results.length
      ? `<ol class="pr-results">${results.slice().reverse().map((r) => {
          const kind = String(r.kind || 'attempt');
          const tools = Array.isArray(r.tools) && r.tools.length ? `<span class="pr-when"> · ${esc(r.tools.join(', '))}</span>` : '';
          const evidence = r.evidence ? `<div class="pr-evidence">evidência: ${esc(r.evidence)}</div>` : '';
          return `<li><div><span class="pr-when">${esc(fmtDateTime(r.at))}</span><span class="pr-kind">${esc(PR_KIND[kind] || kind)}</span>${tools}</div><div class="pr-text">${esc(r.text || '')}</div>${evidence}</li>`;
        }).join('')}</ol>`
      : '<p class="pr-empty">Sem resultados ainda.</p>';
    const notesHtml = notes.length
      ? `<ol class="pr-notes">${notes.slice().reverse().map((n) => `<li><span class="pr-when">${esc(fmtDateTime(n.at))}</span> ${esc(n.text || '')}</li>`).join('')}</ol>`
      : '<p class="pr-empty">Diário vazio.</p>';
    const latestHtml = latest
      ? `<div class="pr-latest"><div class="pr-label">último resultado · ${esc(PR_KIND[latest.kind] || latest.kind || '')} · ${esc(fmtDateTime(latest.at))}</div><div class="pr-text">${esc(latest.text || '')}</div>${latest.evidence ? `<div class="pr-evidence">evidência: ${esc(latest.evidence)}</div>` : ''}</div>`
      : '';
    const error = run.last_error && state === 'active' ? `<div class="pr-error">último erro (o run segue tentando): ${esc(run.last_error)}</div>` : '';
    return `<article class="pr" data-state="${esc(state)}" data-run-id="${esc(run.run_id || '')}">
      <div class="pr-head">
        <span class="pill pr-state ${esc(state)}">${esc(label)}</span>
        <span class="pr-model">${model}</span>
        <span class="pr-sid mono" title="hash curto da sessão">#${esc(run.session_hash || '—')}</span>
        <span class="pr-remaining${rem.cls}" data-deadline="${run.deadline_ts ?? ''}" data-duration="${run.duration_s ?? ''}" data-active="${state === 'active' ? '1' : '0'}">${esc(rem.text)}</span>
      </div>
      ${objective ? `<p class="pr-objective clip" title="${esc(objective)}">${esc(objective)}</p>` : ''}
      <div class="pr-meta">
        <span>passos ${fmtNum(run.steps ?? 0)} · continuações ${fmtNum(run.attempts ?? 0)}</span>
        <span>prazo ${run.deadline_ts ? esc(fmtDateTime(run.deadline_ts)) : '—'}</span>
        <span>motivo ${esc(PR_REASON[run.reason] || run.reason || '—')}</span>
        <span>atualizado ${run.updated_ts ? esc(fmtTime(run.updated_ts)) : '—'}</span>
      </div>
      ${error}
      ${latestHtml}
      <details class="pr-more"><summary>ver objetivo, resultados e diário (${results.length} resultado${results.length === 1 ? '' : 's'}, ${notes.length} nota${notes.length === 1 ? '' : 's'})</summary>
        ${objective ? `<div class="pr-label" style="margin-top:8px">objetivo</div><div class="pr-text">${esc(objective)}</div>` : ''}
        <div class="pr-label" style="margin-top:8px">resultados intermediários</div>${resultsHtml}
        <div class="pr-label" style="margin-top:10px">diário de notas</div>${notesHtml}
      </details>
    </article>`;
  }).join('');
  if (openRuns.size) {
    box.querySelectorAll('article.pr').forEach((el) => {
      if (!openRuns.has(el.dataset.runId)) return;
      const details = el.querySelector('details.pr-more');
      if (details) details.open = true;
    });
  }
}
const isLiveVisible = () => $('tab-live').classList.contains('active');

async function fetchLive() {
  try {
    state.live = await fetchJSON('/api/live');
    updateLive();
    if (!state.nosse) setConn(true);
  } catch (e) { setConn(false); }
}

async function fetchSamples() {
  try {
    const d = await fetchJSON('/api/samples?minutes=15&limit=3000');
    state.spark = d.samples || [];
    renderGpu();
  } catch (e) { /* silencioso */ }
}

// ------------------------------------------------------------------ métricas
const fmtTps = (v) => (v ? dec(v, v >= 100 ? 0 : 1) : '—');
const pair = (a, b) => `${a}<span class="sl"> / </span>${b}`;
const tipHead = (t) => `<div class="tt">${esc(t)}</div>`;

// Escalas: um máximo "redondo" para o eixo e a posição em % dentro da trilha.
const niceMax = (v) => {
  v = Number(v);
  if (!(v > 0)) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (v <= m * p * 1.000001) return m * p;
  return 10 * p;
};
const pctOf = (v, max) => Math.max(0, Math.min(100, 100 * (Number(v) || 0) / (max || 1)));
const linTicks = (mx, f) => [0, 0.5, 1].map((k) => ({at: k * 100, label: k ? f(mx * k) : '0'}));
const axDur = (v) => (v >= 60 ? `${Number.isInteger(v / 60) ? fmtNum(v / 60) : dec(v / 60, 1)} min`
  : (v < 10 && !Number.isInteger(v) ? dec(v, 1) : fmtNum(Math.round(v))) + ' s');
// Máximo redondo para durações: acima de 1 min arredonda em minutos (2 min, 4 min), não em segundos.
const niceDur = (v) => (v > 60 ? niceMax(v / 60) * 60 : niceMax(v));
const axNum = (v) => (Number.isInteger(v) ? fmtNum(v) : dec(v, 1));
// Eixo de tokens sem zeros sobrando: "15,00 B" vira "15 B", "7,50 B" vira "7,5 B".
const axTok = (v) => fmtTok(v).replace(/,(\d*?)0+(?= )/, (m, d) => (d ? ',' + d : ''));

// Marcas dentro de uma trilha (posições em %).
const mkBar = (w, cls) => (w > 0 ? `<i class="mb ${cls}" style="width:${w.toFixed(2)}%"></i>` : '');
// Barra empilhada; abaixo de 1,5 % da escala vira um traço de 2 px na cor da maior parte (sem segmentos ilegíveis).
const mkSegs = (parts, w) => {
  if (!(w > 0)) return '';
  if (w < 1.5) {
    const big = parts.reduce((b, p) => (p[1] > b[1] ? p : b), parts[0]);
    return `<i class="mb ${big[0]}" style="width:2px"></i>`;
  }
  return `<span class="mseg" style="width:${w.toFixed(2)}%"><span class="seg-bar">${parts.map(([cls, v]) => (v > 0 ? `<i class="${cls}" style="flex:${v} 0 0"></i>` : '')).join('')}</span></span>`;
};
const mkRange = (a, b, cls) => `${b > a + 0.5 ? `<i class="mr" style="left:${a.toFixed(2)}%;width:${(b - a).toFixed(2)}%"></i>` : ''}<i class="md ${cls}" style="left:${a.toFixed(2)}%"></i>`;
const mkTick = (a) => `<i class="mt" style="left:${a.toFixed(2)}%"></i>`;

// Gráfico em linhas: uma linha por modelo; cada coluna tem o próprio eixo (nunca dois eixos no mesmo gráfico).
// cols: [{title, vw, ticks, cell(d), value(d), tip(d)}]; rows: [{label (html), cls, data}] ou [{group}].
function rowChart(box, cols, rows, opts = {}) {
  box.style.setProperty('--nc', String(cols.length));
  box.style.setProperty('--lw', `${opts.lw || 150}px`);
  const head = `<div class="rch-h" aria-hidden="true"><span></span>${cols.map((c) => `<div class="rch-ch" style="--vw:${c.vw || 64}px">
      <span class="rch-t">${esc(c.title)}</span>
      <span class="rch-ax">${(c.ticks || []).map((t) => `<span style="left:${t.at.toFixed(2)}%">${esc(t.label)}</span>`).join('')}</span></div>`).join('')}</div>`;
  const body = rows.map((r, ri) => (r.group
    ? `<div class="rch-g">${esc(r.group)}</div>`
    : `<div class="rch-r ${r.cls || ''}"><span class="rch-l">${r.label}</span>${cols.map((c, ci) => `<div class="rch-c" style="--vw:${c.vw || 64}px" data-r="${ri}" data-c="${ci}">
        <span class="rch-cap">${esc(c.title)}</span><span class="rch-tr">${(c.ticks || []).map((t) => `<i class="gl" style="left:${t.at.toFixed(2)}%"></i>`).join('')}${c.cell(r.data)}</span><span class="rch-v">${c.value(r.data)}</span></div>`).join('')}</div>`)).join('');
  box.innerHTML = head + body;
  box._tip = (ri, ci) => {
    const r = rows[ri], c = cols[ci];
    return r && !r.group && c && c.tip ? c.tip(r.data) : '';
  };
  if (!box.dataset.wired) {
    box.dataset.wired = '1';
    box.addEventListener('pointermove', (ev) => {
      const cell = ev.target.closest('.rch-c');
      const html = cell ? box._tip(Number(cell.dataset.r), Number(cell.dataset.c)) : '';
      if (html) showTip(html, ev.clientX, ev.clientY); else hideTip();
    });
    box.addEventListener('pointerleave', hideTip);
  }
}

// Marcas de tempo no relógio local: passo que dá no máximo n marcas.
function timeTicks(t0, t1, n = 6) {
  const span = Math.max(1, t1 - t0);
  const steps = [60, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800];
  const step = steps.find((st) => span / st <= n) || steps[steps.length - 1];
  const off = new Date(t0 * 1000).getTimezoneOffset() * 60;
  const out = [];
  for (let t = Math.ceil((t0 - off) / step) * step + off; t <= t1; t += step) {
    const d = new Date(t * 1000);
    out.push({t, label: step >= 86400
      ? d.toLocaleDateString('pt-BR', {day: '2-digit', month: '2-digit'})
      : d.toLocaleTimeString('pt-BR', {hour: '2-digit', minute: '2-digit'})});
  }
  return out;
}

// Passar o mouse num gráfico de pontos: o ponto mais perto ganha um anel e o tooltip.
function plotHover(ev, tipFn, xOnly = false) {
  const svg = ev.target.closest('svg');
  document.querySelectorAll('svg .hl').forEach((c) => c.classList.remove('on'));
  if (!svg || !svg._pts || !svg._pts.length) { hideTip(); return; }
  const b = svg.getBoundingClientRect();
  const px = ev.clientX - b.left, py = ev.clientY - b.top;
  let best = null, bd = xOnly ? 16 : 18 * 18;
  for (const p of svg._pts) {
    const d = xOnly ? Math.abs(p[0] - px) : (p[0] - px) ** 2 + (p[1] - py) ** 2;
    if (d < bd) { bd = d; best = p; }
  }
  if (!best) { hideTip(); return; }
  const hl = svg.querySelector('.hl');
  if (hl) { hl.setAttribute('cx', best[0].toFixed(1)); hl.setAttribute('cy', best[1].toFixed(1)); hl.classList.add('on'); }
  showTip(tipFn(best[2]), ev.clientX, ev.clientY);
}
function plotLeave() {
  document.querySelectorAll('svg .hl').forEach((c) => c.classList.remove('on'));
  hideTip();
}
const timeLabels = (ticks, x, y, w) => ticks.map((k) => {
  const px = x(k.t);
  const anchor = px < 20 ? 'start' : (px > w - 20 ? 'end' : 'middle');
  return `<text class="tick" x="${px.toFixed(1)}" y="${y}" text-anchor="${anchor}">${esc(k.label)}</text>`;
}).join('');

function renderMetrics() {
  const s = state.summary;
  if (!s) return;
  const t = s.totals || {};
  renderFamilies(s);
  const fam = (s.families || []).find((f) => f.id === s.family);
  $('metrics-note').textContent = `desde ${fmtDateTime(s.since)} · ${fmtDur(s.window_s)}${s.all_time ? ' · todo o histórico' : ''}${fam ? ' · ' + fam.label : ''}`;
  const parts = tokParts(t);
  $('metrics-totals').innerHTML = [
    `<div class="fig big"><dt>tokens</dt><dd class="v">${fmtTok(tokTotal(t))}</dd><dd class="h">${segBar(parts, `role="img" aria-label="${esc(`${fmtTok(parts.cache)} do cache, ${fmtTok(parts.fresh)} novos, ${fmtTok(parts.out)} de saída`)}"`)}</dd></div>`,
    card('pedidos', fmtNum(t.requests), t.aux ? `${fmtNum(t.aux)} auxiliares` : ''),
    card('TTFT p50 / p95', `${fmtDur(t.ttft_p50)} / ${fmtDur(t.ttft_p95)}`),
    card('decode p50 / p95 · tok/s', `${fmtTps(t.decode_p50)} / ${fmtTps(t.decode_p95)}`),
    card('cache hit', t.cache_hit_rate ? fmtPct(t.cache_hit_rate) : '—'),
    card('erros', fmtNum(t.errors), t.requests && t.errors ? fmtPct(100 * t.errors / t.requests) + ' dos pedidos' : ''),
  ].join('');

  // Por modelo: tokens empilhados e, para cada tempo, a mediana (ponto) até o p95 (traço).
  const models = s.models || {};
  const names = Object.keys(models).sort((a, b) => tokTotal(models[b]) - tokTotal(models[a]));
  const maxTok = Math.max(1, ...names.map((m) => tokTotal(models[m])));
  const top = (k, nice) => nice(Math.max(0, ...names.map((m) => Number(models[m][k + '_p95'] ?? models[m][k + '_p50']) || 0)));
  const mxT = top('ttft', niceDur), mxQ = top('queue', niceDur), mxD = top('decode', niceMax);
  const range = (x, k, mx, cls) => (x[k + '_p50'] == null ? ''
    : mkRange(pctOf(x[k + '_p50'], mx), pctOf(x[k + '_p95'] ?? x[k + '_p50'], mx), cls));
  const pTip = (d, label, a, b) => `${tipHead(d.m)}${tipRow('', a, `${label}, mediana (p50)`)}${tipRow('', b, 'p95')}`;
  const mm = $('mm-chart');
  if (!names.length) mm.innerHTML = '<p class="empty">Sem pedidos na janela.</p>';
  else rowChart(mm, [
    {title: 'tokens', vw: 60,
      cell: (d) => mkSegs([['k-cache', d.p.cache], ['k-new', d.p.fresh], ['k-out', d.p.out]], pctOf(tokTotal(d.x), maxTok)),
      value: (d) => `<b>${fmtTok(tokTotal(d.x))}</b>`,
      tip: (d) => `${tipHead(d.m)}${tipRow('k-cache', fmtTok(d.p.cache), 'do cache')}${tipRow('k-new', fmtTok(d.p.fresh), 'entrada nova')}${tipRow('k-out', fmtTok(d.p.out), 'saída')}${tipRow('', fmtNum(d.x.requests), 'pedidos')}`},
    {title: 'TTFT', vw: 52, ticks: linTicks(mxT, axDur), cell: (d) => range(d.x, 'ttft', mxT, 'k-new'),
      value: (d) => fmtDur(d.x.ttft_p50), tip: (d) => pTip(d, 'TTFT', fmtDur(d.x.ttft_p50), fmtDur(d.x.ttft_p95))},
    {title: 'fila', vw: 52, ticks: linTicks(mxQ, axDur), cell: (d) => range(d.x, 'queue', mxQ, 'k-queue'),
      value: (d) => fmtDur(d.x.queue_p50), tip: (d) => pTip(d, 'fila', fmtDur(d.x.queue_p50), fmtDur(d.x.queue_p95))},
    {title: 'decode tok/s', vw: 44, ticks: linTicks(mxD, axNum), cell: (d) => range(d.x, 'decode', mxD, 'k-out'),
      value: (d) => fmtTps(d.x.decode_p50), tip: (d) => pTip(d, 'decode tok/s', fmtTps(d.x.decode_p50), fmtTps(d.x.decode_p95))},
    {title: 'cache hit', vw: 52, ticks: [{at: 0, label: '0'}, {at: 50, label: '50 %'}, {at: 100, label: '100 %'}],
      cell: (d) => mkBar(Number(d.x.cache_hit_rate) || 0, 'k-cache'),
      value: (d) => (d.x.cache_hit_rate ? fmtPct(d.x.cache_hit_rate) : '—'),
      tip: (d) => `${tipHead(d.m)}${tipRow('k-cache', d.x.cache_hit_rate ? fmtPct(d.x.cache_hit_rate) : '—', 'do prompt veio do cache')}`},
  ], names.map((m) => ({
    label: `${esc(m)}${models[m].errors ? ` <span class="st err">${ICON_X}${fmtNum(models[m].errors)}</span>` : ''}`,
    data: {m, x: models[m], p: tokParts(models[m])},
  })));
  $('metrics-models').querySelector('thead').innerHTML = '<tr><th>modelo</th><th class="num">pedidos</th><th class="num">tokens</th>'
    + '<th class="num">do cache</th><th class="num">entrada nova</th><th class="num">saída</th>'
    + '<th class="num">TTFT p50 / p95</th><th class="num">fila p50 / p95</th><th class="num">decode p50 / p95</th><th class="num">cache hit</th><th class="num">erros</th></tr>';
  $('metrics-models').querySelector('tbody').innerHTML = names.map((m) => {
    const x = models[m], p = tokParts(x);
    return `<tr><td class="m">${esc(m)}</td><td class="num">${fmtNum(x.requests)}</td><td class="num">${fmtTok(tokTotal(x))}</td>
      <td class="num">${fmtTok(p.cache)}</td><td class="num">${fmtTok(p.fresh)}</td><td class="num">${fmtTok(p.out)}</td>
      <td class="num">${pair(fmtDur(x.ttft_p50), fmtDur(x.ttft_p95))}</td>
      <td class="num">${pair(fmtDur(x.queue_p50), fmtDur(x.queue_p95))}</td>
      <td class="num">${pair(fmtTps(x.decode_p50), fmtTps(x.decode_p95))}</td>
      <td class="num">${x.cache_hit_rate ? fmtPct(x.cache_hit_rate) : '—'}</td>
      <td class="num">${x.errors ? `<span class="st err">${ICON_X}${fmtNum(x.errors)}</span>` : '0'}</td></tr>`;
  }).join('') || '<tr><td colspan="11" class="empty">Sem pedidos na janela.</td></tr>';

  const res = s.residence || {};
  const resNames = Object.keys(res).sort((a, b) => (res[b].ready_s || 0) - (res[a].ready_s || 0));
  $('metrics-residence').innerHTML = resNames.map((m) => {
    const x = res[m];
    const pct = Math.max(0, Math.min(100, Number(x.ready_pct) || 0));
    const load = s.window_s ? Math.max(0, Math.min(100 - pct, 100 * (x.loading_s || 0) / s.window_s)) : 0;
    return `<div class="hb"><span class="hb-l">${esc(m)}</span>
      <span class="hb-t" role="img" aria-label="${esc(`${m}: ${fmtPct(pct)} no ar, ${fmtDur(x.loading_s)} carregando`)}"><i class="occ" style="width:${pct.toFixed(2)}%"></i>${load > 0.2 ? `<i class="loading" style="width:${load.toFixed(2)}%"></i>` : ''}</span>
      <span class="hb-v">${fmtPct(pct)} <span class="sub">${fmtDur(x.ready_s)}</span></span></div>`;
  }).join('') || '<p class="empty">Sem timeline na janela.</p>';

  renderScatter();
  renderSwaps(s);
  renderCostSim(s);
  renderPriceTable(s);
  renderCapacity(s);
  renderCapacityMax(s);
  renderPower(s);
}

// ------------------------------------------------------------------ métricas: cada pedido no tempo
// TTFT em escala log (0,1 s a 100 s cabem juntos) e decode em escala linear; falhas numa faixa própria.
const SC_H = 104, SC_FAIL = 20, SC_AX = 18, SC_R = 70;
const isFail = (r) => r.status && r.status !== 'ok';
const logLabel = (v) => (v < 1 ? dec(v, 1) + ' s' : `${fmtNum(v)} s`);

function scatterData() {
  const s = state.summary;
  const all = state.scatterAll || [];
  const only = s.family_models;
  const oldest = all.length ? Math.min(...all.map((r) => Number(r.ts))) : s.now;
  const capped = all.length >= 500 && oldest > s.since;
  const reqs = all.filter((r) => Number(r.ts) >= s.since && (!only || only.includes(r.model)))
    .sort((a, b) => a.ts - b.ts);
  const t0 = (capped || s.all_time) && reqs.length ? Number(reqs[0].ts) : s.since;
  return {reqs, capped, t0, t1: Math.max(s.now, t0 + 60)};
}

function renderScatter() {
  const s = state.summary;
  if (!s) return;
  const {reqs, capped, t0, t1} = scatterData();
  state.scatterShown = reqs;
  const fails = reqs.filter(isFail);
  const gone = fails.filter((r) => r.status === 'client_gone').length, errs = fails.length - gone;
  $('scatter-note').textContent = state.scatterAll === null ? 'não consegui ler os pedidos'
    : `${fmtNum(reqs.length)} pedidos${capped ? ` (os 500 mais recentes, desde ${fmtDateTime(t0)})` : ''}`
      + ` · ${errs ? `${fmtNum(errs)} com erro` : 'nenhum erro'}${gone ? ` · ${fmtNum(gone)} com cliente que saiu` : ''}`;
  const svgT = $('sc-ttft'), svgD = $('sc-dec'), svgF = $('sc-fail');
  const w = svgBox(svgT, SC_H);
  svgBox(svgD, SC_H);
  svgBox(svgF, SC_FAIL + SC_AX);
  const pw = w - SC_R;
  const x = (t) => 4 + (t - t0) / (t1 - t0) * (pw - 8);
  const ticks = timeTicks(t0, t1, Math.max(3, Math.floor(w / 150)));
  const vgrid = (h) => ticks.map((k) => `<line class="grid" x1="${x(k.t).toFixed(1)}" x2="${x(k.t).toFixed(1)}" y1="0" y2="${h}"/>`).join('');
  const hgrid = (yy, label, strong = false) => `<line class="${strong ? 'p50' : 'grid'}" x1="0" x2="${pw}" y1="${yy.toFixed(1)}" y2="${yy.toFixed(1)}"/>`
    + `<text class="tick${strong ? ' strong' : ''}" x="${pw + 8}" y="${(yy + 4).toFixed(1)}">${esc(label)}</text>`;
  const base = (h) => `<line class="base" x1="0" x2="${pw}" y1="${h - 2.5}" y2="${h - 2.5}"/>`;
  const HL = '<circle class="hl" r="6" cx="-99" cy="-99"/>';

  // TTFT: log de 0,1 s até a próxima potência de 10 (no mínimo 10 s)
  const tt = reqs.filter((r) => Number(r.ttft_s) > 0);
  const eHi = Math.max(1, Math.ceil(Math.log10(Math.max(1, ...tt.map((r) => Number(r.ttft_s))))));
  const yT = (v) => SC_H - 6 - (Math.log10(Math.max(0.1, v)) + 1) / (eHi + 1) * (SC_H - 14);
  const medT = median(tt.map((r) => r.ttft_s));
  let g = vgrid(SC_H);
  for (let e = -1; e <= eHi; e++) {
    const yy = yT(Math.pow(10, e));
    if (medT !== null && Math.abs(yy - yT(medT)) <= 12) continue;
    g += e === -1 ? `<text class="tick" x="${pw + 8}" y="${(yy + 4).toFixed(1)}">${logLabel(0.1)}</text>` : hgrid(yy, logLabel(Math.pow(10, e)));
  }
  if (medT !== null) g += hgrid(yT(medT), `p50 ${fmtDur(medT)}`, true);
  const ptsT = tt.map((r) => [x(r.ts), yT(r.ttft_s), r]);
  svgT.innerHTML = g + base(SC_H) + ptsT.map(([px, py]) => `<circle class="pt pt-in" cx="${px.toFixed(1)}" cy="${py.toFixed(1)}" r="3"/>`).join('') + HL;
  svgT._pts = ptsT;

  // decode: linear de 0 até um máximo redondo
  const dd = reqs.filter((r) => Number(r.decode_tps) > 0);
  const mxD = niceMax(Math.max(1, ...dd.map((r) => Number(r.decode_tps))));
  const yD = (v) => SC_H - 6 - Math.min(1, v / mxD) * (SC_H - 14);
  const medD = median(dd.map((r) => r.decode_tps));
  g = vgrid(SC_H);
  for (const v of [mxD / 2, mxD]) if (medD === null || Math.abs(yD(v) - yD(medD)) > 12) g += hgrid(yD(v), axNum(v));
  if (medD !== null) g += hgrid(yD(medD), `p50 ${dec(medD, 1)}`, true);
  const ptsD = dd.map((r) => [x(r.ts), yD(r.decode_tps), r]);
  svgD.innerHTML = g + base(SC_H) + ptsD.map(([px, py]) => `<circle class="pt pt-out" cx="${px.toFixed(1)}" cy="${py.toFixed(1)}" r="3"/>`).join('') + HL;
  svgD._pts = ptsD;

  // falhas: um X vermelho por pedido que falhou; embaixo, o eixo de tempo comum aos três
  const fy = SC_FAIL / 2;
  const ptsF = fails.map((r) => [x(r.ts), fy, r]);
  svgF.innerHTML = vgrid(SC_FAIL)
    + (ptsF.length ? ptsF.map(([px, , r]) => (r.status === 'client_gone'
      ? `<path class="fw" d="M${px.toFixed(1)} ${fy - 5}L${(px + 5).toFixed(1)} ${fy + 4}L${(px - 5).toFixed(1)} ${fy + 4}Z"/>`
      : `<path class="fx" d="M${(px - 4).toFixed(1)} ${fy - 4}L${(px + 4).toFixed(1)} ${fy + 4}M${(px + 4).toFixed(1)} ${fy - 4}L${(px - 4).toFixed(1)} ${fy + 4}"/>`)).join('')
      : `<text class="tick" x="4" y="${fy + 4}">nenhuma</text>`)
    + timeLabels(ticks, x, SC_FAIL + 13, pw) + HL;
  svgF._pts = ptsF;
  fillScatterTwin();
}

function scatterTip(r) {
  return requestTip(r) + (r.decode_tps ? tipRow('', dec(r.decode_tps, 1), 'tok/s de decode') : '');
}

function fillScatterTwin() {
  const d = $('scatter-twin');
  if (!d.open) return;
  const rows = (state.scatterShown || []).slice().reverse();
  d.querySelector('tbody').innerHTML = rows.map((r) => `<tr><td class="t">${fmtDateTime(r.ts)}</td><td class="m">${esc(r.model)}</td>
    <td class="num">${fmtDur(r.ttft_s)}</td><td class="num">${r.decode_tps ? dec(r.decode_tps, 1) : '—'}</td>
    <td class="num">${fmtDur(r.queue_s)}</td><td class="num">${fmtDur(r.total_s)}</td>
    <td>${r.status === 'ok' ? '' : statusCell(r.status)}</td></tr>`).join('')
    || '<tr><td colspan="7" class="empty">Sem pedidos na janela.</td></tr>';
}

// ------------------------------------------------------------------ métricas: trocas de modelo
const SW_H = 96;
const swapTotal = (x) => (Number(x.stop_s) || 0) + (Number(x.start_s) || 0);

function renderSwaps(s) {
  const sw = s.swaps || {};
  const list = (sw.recent || []).filter((x) => Number(x.ts) >= s.since).sort((a, b) => a.ts - b.ts);
  $('swaps-note').textContent = sw.count
    ? `${fmtNum(sw.count)} ${sw.count === 1 ? 'troca' : 'trocas'} · ${fmtDur(sw.seconds)} trocando (${fmtPct(sw.pct)} da janela)${sw.errors ? ` · ${fmtNum(sw.errors)} com erro` : ''}${sw.count > list.length ? ` · gráfico com as ${list.length} últimas, desde ${fmtDateTime(list[0] ? list[0].ts : s.since)}` : ''}`
    : 'nenhuma na janela';
  const svg = $('swaps-plot');
  const w = svgBox(svg, SW_H + SC_AX);
  const R = 52, pw = w - R;
  const partial = s.all_time || (sw.count || 0) > list.length;
  const pad = list.length ? Math.max(60, (s.now - Number(list[0].ts)) * 0.03) : 0;
  const t0 = partial && list.length ? Number(list[0].ts) - pad : s.since;
  const t1 = Math.max(s.now, t0 + 60);
  const x = (t) => 6 + (t - t0) / (t1 - t0) * (pw - 12);
  const mx = niceDur(Math.max(10, ...list.map(swapTotal)));
  const y = (v) => SW_H - 3 - Math.min(1, v / mx) * (SW_H - 14);
  const ticks = timeTicks(t0, t1, Math.max(3, Math.floor(w / 130)));
  let g = ticks.map((k) => `<line class="grid" x1="${x(k.t).toFixed(1)}" x2="${x(k.t).toFixed(1)}" y1="0" y2="${SW_H}"/>`).join('');
  for (const v of [mx / 2, mx]) {
    g += `<line class="grid" x1="0" x2="${pw}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}"/><text class="tick" x="${pw + 8}" y="${(y(v) + 4).toFixed(1)}">${esc(axDur(v))}</text>`;
  }
  g += `<line class="base" x1="0" x2="${pw}" y1="${SW_H - 2.5}" y2="${SW_H - 2.5}"/>`;
  const pts = list.map((sx) => [x(sx.ts), y(swapTotal(sx)), sx]);
  g += pts.map(([px, py, sx]) => {
    const stem = `<line class="stem" x1="${px.toFixed(1)}" x2="${px.toFixed(1)}" y1="${SW_H - 3}" y2="${py.toFixed(1)}"/>`;
    return stem + (sx.ok
      ? `<circle class="head" cx="${px.toFixed(1)}" cy="${py.toFixed(1)}" r="4"/>`
      : `<path class="fx" d="M${(px - 4).toFixed(1)} ${(py - 4).toFixed(1)}L${(px + 4).toFixed(1)} ${(py + 4).toFixed(1)}M${(px + 4).toFixed(1)} ${(py - 4).toFixed(1)}L${(px - 4).toFixed(1)} ${(py + 4).toFixed(1)}"/>`);
  }).join('');
  svg.innerHTML = g + timeLabels(ticks, x, SW_H + 13, pw) + '<circle class="hl" r="7" cx="-99" cy="-99"/>';
  svg._pts = pts;
  $('swaps-table').querySelector('tbody').innerHTML = list.slice().reverse().map((sx) => `<tr><td class="t">${fmtDateTime(sx.ts)}</td>
    <td class="m">${esc(sx.from_model || '—')}</td><td class="m">${esc(sx.to_model)}</td>
    <td class="num">${fmtDur(sx.stop_s)}</td><td class="num">${fmtDur(sx.start_s)}</td>
    <td>${sx.ok ? '' : `<span class="st err">${ICON_X}falhou</span>`}</td></tr>`).join('')
    || '<tr><td colspan="6" class="empty">Nenhuma troca na janela.</td></tr>';
}

function swapTip(sx) {
  return `${tipHead(`${sx.from_model || 'nada carregado'} → ${sx.to_model}`)}${tipRow('', fmtDateTime(sx.ts), '')}`
    + `${sx.stop_s != null ? tipRow('', fmtDur(sx.stop_s), 'parar') : ''}${tipRow('', fmtDur(sx.start_s), 'subir')}${tipRow('', fmtDur(swapTotal(sx)), 'total')}`
    + (sx.ok ? '' : '<div class="te">a troca falhou</div>');
}

// ------------------------------------------------------------------ métricas: custo
// O mesmo uso cobrado pelo preço de lista de cada API, contra a eletricidade local medida.
function renderCostSim(s) {
  const cs = s.cost_sim;
  if (!cs) return;
  const cloud = cs.models || [];
  const act = s.electricity && s.electricity.active;
  const t = s.totals || {};
  $('cost-note').textContent = `simulação: os ${fmtTok(tokTotal(t))} tokens da janela pelo preço de lista de cada API`;
  const vals = cloud.map((c) => cs.totals[c.id].usd).concat(act ? [act.usd] : []);
  const mx = niceMax(Math.max(0.01, ...vals));
  const axMoney = (v) => 'US$ ' + (v >= 10 || Number.isInteger(v) ? fmtNum(Math.round(v)) : dec(v, v >= 1 ? 1 : 2));
  const rows = [];
  if (act) rows.push({label: 'eletricidade local', data: {local: true, act}});
  for (const c of cloud) rows.push({label: esc(c.label), data: {c, tt: cs.totals[c.id]}});
  const box = $('cost-chart');
  if (!rows.length) box.innerHTML = '<p class="empty">Sem dados de custo.</p>';
  else rowChart(box, [{
    title: 'US$ na janela', vw: 200, ticks: linTicks(mx, axMoney),
    cell: (d) => (d.local ? mkBar(pctOf(d.act.usd, mx), 'k-ink')
      : mkSegs([['k-cache', d.tt.cache_usd], ['k-new', d.tt.input_usd], ['k-out', d.tt.output_usd]], pctOf(d.tt.usd, mx))),
    value: (d) => {
      if (d.local) return `<b>${fmtMoney(d.act.usd)}</b> <span class="sub">${fmtMoney(d.act.brl, 'R$')}</span>`;
      const k = act && act.usd > 0 ? d.tt.usd / act.usd : null;
      return `<b>${fmtMoney(d.tt.usd)}</b>${k ? ` <span class="sub">${k >= 10 ? fmtNum(Math.round(k)) : dec(k, 1)}× o local</span>` : ''}`;
    },
    tip: (d) => (d.local
      ? `${tipHead('eletricidade local')}${tipRow('k-ink', fmtMoney(d.act.usd), fmtMoney(d.act.brl, 'R$'))}${tipRow('', fmtKwh(d.act.wall_kwh), 'na tomada')}${tipRow('', fmtDur(d.act.seconds), 'com pedido na GPU')}`
      : `${tipHead(d.c.label)}${tipRow('k-cache', fmtMoney(d.tt.cache_usd), 'cache lido')}${tipRow('k-new', fmtMoney(d.tt.input_usd), 'entrada')}${tipRow('k-out', fmtMoney(d.tt.output_usd), 'saída')}${tipRow('', fmtMoney(d.tt.usd), 'total')}`),
  }], rows, {lw: 170});

  // tabela: os mesmos valores por modelo local
  const models = s.models || {};
  const names = Object.keys(models).sort();
  $('cost-table').querySelector('thead').innerHTML = '<tr><th>modelo local</th><th class="num">entrada nova</th><th class="num">cache lido</th><th class="num">saída</th>'
    + cloud.map((c) => `<th class="num">${esc(c.label)}</th>`).join('') + '</tr>';
  const body = names.map((m) => {
    const x = models[m];
    const by = (cs.by_local || {})[m] || {};
    return `<tr><td class="m">${esc(m)}</td><td class="num">${fmtTok(x.cache_new_tokens)}</td>
      <td class="num">${fmtTok(x.cache_read_tokens)}</td><td class="num">${fmtTok(x.completion_tokens)}</td>
      ${cloud.map((c) => `<td class="num">${fmtMoney(by[c.id])}</td>`).join('')}</tr>`;
  }).join('') || `<tr><td colspan="${4 + cloud.length}" class="empty">Sem pedidos na janela.</td></tr>`;
  const best = Math.min(...cloud.map((c) => cs.totals[c.id].usd));
  const total = `<tr class="total"><td>total</td><td class="num">${fmtTok(t.cache_new_tokens)}</td>
    <td class="num">${fmtTok(t.cache_read_tokens)}</td><td class="num">${fmtTok(t.completion_tokens)}</td>
    ${cloud.map((c) => `<td class="num${cs.totals[c.id].usd === best ? ' best' : ''}">${fmtMoney(cs.totals[c.id].usd)}</td>`).join('')}</tr>`;
  $('cost-table').querySelector('tbody').innerHTML = body + total;
  $('cost-prices').innerHTML = '<b>US$ por 1M tokens (entrada / cache / saída)</b>: ' + cloud.map((c) => {
    const l = c.long ? ` <span class="sub">(prompt &gt; ${fmtTok(c.long.above_prompt_tokens)}: ${fmtRate(c.long.input)} / ${fmtRate(c.long.cache_read)} / ${fmtRate(c.long.output)})</span>` : '';
    return `${esc(c.label)} ${fmtRate(c.input)} / ${fmtRate(c.cache_read)} / ${fmtRate(c.output)}${l}`;
  }).join(' · ') + '<br>' + (cs.notes || []).map(esc).join(' ');
}

// Preço por 1M tokens (escala log): entrada e saída de cada modelo, ligados por um traço.
function renderPriceTable(s) {
  const lp = s.local_prices;
  if (!lp) return;
  const cloud = (s.cost_sim && s.cost_sim.models) || [];
  const only = s.family_models;
  const local = (lp.rows || []).filter((r) => !only || only.includes(r.model));
  const days = lp.since ? Math.max(1, Math.round((s.now - lp.since) / 86400)) : null;
  $('price-note').textContent = `escala log · local = eletricidade medida${days ? ` em ${days} dias de histórico (independe da janela)` : ''} · apagados = menos de 30 pedidos`;
  const vals = local.concat(cloud).flatMap((r) => [r.input, r.output]).map(Number).filter((v) => v > 0);
  const box = $('price-chart');
  if (!vals.length) box.innerHTML = '<p class="empty">Sem pedidos com energia medida.</p>';
  else {
    const eLo = Math.floor(Math.log10(Math.min(...vals))), eHi = Math.max(eLo + 1, Math.ceil(Math.log10(Math.max(...vals))));
    const L = (v) => (v > 0 ? 100 * (Math.log10(v) - eLo) / (eHi - eLo) : 0);
    const ticks = [];
    for (let e = eLo; e <= eHi; e++) ticks.push({at: L(Math.pow(10, e)), label: e >= 0 ? fmtNum(Math.pow(10, e)) : dec(Math.pow(10, e), -e)});
    const usd = (v) => (v >= 1 ? dec(v, 2) : v >= 0.01 ? dec(v, 3) : dec(v, 4));
    const dumb = (r) => {
      const a = L(r.input), b = L(r.output);
      return `<i class="mr plain" style="left:${Math.min(a, b).toFixed(2)}%;width:${Math.abs(b - a).toFixed(2)}%"></i>`
        + `<i class="md k-new" style="left:${a.toFixed(2)}%"></i><i class="md k-out" style="left:${b.toFixed(2)}%"></i>`;
    };
    rowChart(box, [{
      title: 'US$ por 1M tokens', vw: 150, ticks, cell: (d) => dumb(d.r),
      value: (d) => `<span class="vk"><i class="key k-new"></i>${usd(d.r.input)}</span><span class="vk"><i class="key k-out"></i>${usd(d.r.output)}</span>`,
      tip: (d) => `${tipHead(d.r.model || d.r.label)}${tipRow('k-new', 'US$ ' + usd(d.r.input), 'entrada')}${tipRow('k-out', 'US$ ' + usd(d.r.output), 'saída')}`
        + `${tipRow('', 'US$ ' + usd(d.r.cache_read || 0), 'cache lido')}`
        + (d.local ? `${tipRow('', d.r.prefill_tps ? Math.round(d.r.prefill_tps) + ' tok/s' : '—', 'prefill')}${tipRow('', fmtTps(d.r.decode_tps) + ' tok/s', 'decode')}${tipRow('', fmtNum(d.r.n), 'pedidos')}` : ''),
    }], [{group: 'local · só eletricidade'}]
      .concat(local.map((r) => ({label: esc(r.model), cls: r.n < 30 ? 'dim' : '', data: {r, local: true}})))
      .concat(cloud.length ? [{group: 'nuvem · preço de lista'}] : [])
      .concat(cloud.map((c) => ({label: esc(c.label), data: {r: c}}))), {lw: 170});
  }

  const d = 3;
  $('price-table').querySelector('thead').innerHTML = '<tr><th>modelo</th><th class="num">entrada 1M</th><th class="num">saída 1M</th>'
    + '<th class="num">cache lido 1M</th><th class="num">cache gravado 1M</th><th class="num">prefill tok/s</th><th class="num">decode tok/s</th><th class="num">pedidos</th></tr>';
  const lrows = local.map((r) => `<tr class="${r.n < 30 ? 'dim' : ''}"><td class="m">${esc(r.model)}</td>
    <td class="num">${fmtMoney(r.input, 'US$', d)}</td><td class="num">${fmtMoney(r.output, 'US$', d)}</td>
    <td class="num">${fmtMoney(r.cache_read, 'US$', d)}</td><td class="num">${fmtMoney(r.cache_write, 'US$', d)}</td>
    <td class="num">${r.prefill_tps ? Math.round(r.prefill_tps) : '—'}</td>
    <td class="num">${fmtTps(r.decode_tps)}</td><td class="num">${fmtNum(r.n)}</td></tr>`).join('')
    || '<tr><td colspan="8" class="empty">Sem pedidos com energia medida.</td></tr>';
  const ref = cloud.map((c) => `<tr><td>${esc(c.label)}</td>
    <td class="num">${fmtMoney(c.input, 'US$', d)}</td><td class="num">${fmtMoney(c.output, 'US$', d)}</td>
    <td class="num">${fmtMoney(c.cache_read, 'US$', d)}</td><td class="num">${fmtMoney(c.cache_write, 'US$', d)}</td>
    <td class="num">—</td><td class="num">—</td><td class="num">—</td></tr>`).join('');
  $('price-table').querySelector('tbody').innerHTML =
    `<tr class="group"><td colspan="8">local (só eletricidade)</td></tr>${lrows}`
    + `<tr class="group"><td colspan="8">API na nuvem (referência)</td></tr>${ref}`;
  $('price-foot').innerHTML = `Local = eletricidade (GPU medida na fase + resto do sistema estimado, na tomada, a ${fmtMoney(lp.usd_per_kwh, 'US$', 3)}/kWh). `
    + '<b>entrada</b> = energia do prefill / tokens novos do prompt. <b>saída</b> = energia do decode / tokens gerados. '
    + '<b>cache lido</b> = 0: ler o KV guardado não recalcula nada (o custo da atenção sobre contexto longo já está na entrada e na saída). '
    + '<b>cache gravado</b> = entrada: o prefill já grava o KV, sem sobretaxa (a nuvem cobra 1,25× a entrada). '
    + 'Pedidos com erro ou sem saída ficam de fora. Não inclui compra e desgaste do hardware.';
}

// ------------------------------------------------------------------ métricas: capacidade
// Capacidade, a conta simples: se o modelo rodou N minutos e processou X de entrada nova, Y de cache e Z de saída,
// em um mês de 24 h × 30 dias rodando o tempo todo ele faz tokens × (24 × 30 × 60 / N). Para N = 15 min: ×2880.
function renderCapacity(s) {
  const cp = s.capacity;
  if (!cp) return;
  const rows = (cp.rows || []).slice().sort((a, b) => (b.month.total || 0) - (a.month.total || 0));
  const dim = (r) => r.n < 30 || r.busy_min < 10;
  $('cap-note').textContent = `${cp.days} dias × 24 h, no ritmo que cada modelo teve na janela · um modelo por vez: as linhas não somam · apagados = poucos dados`;
  const mx = niceMax(Math.max(1, ...rows.map((r) => r.month.total || 0)));
  const box = $('cap-chart');
  if (!rows.length) box.innerHTML = '<p class="empty">Sem pedidos na janela.</p>';
  else rowChart(box, [{
    title: 'tokens por mês', vw: 150, ticks: linTicks(mx, axTok),
    cell: (r) => mkSegs([['k-cache', r.month.cache], ['k-new', r.month.input], ['k-out', r.month.output]], pctOf(r.month.total, mx)),
    value: (r) => `<b>${fmtTok(r.month.total)}</b> <span class="sub">${fmtTok(r.day.total)}/dia</span>`,
    tip: (r) => `${tipHead(r.model)}${tipRow('k-cache', fmtTok(r.month.cache), 'do cache por mês')}${tipRow('k-new', fmtTok(r.month.input), 'entrada nova por mês')}`
      + `${tipRow('k-out', fmtTok(r.month.output), 'saída por mês')}<div class="tsep"></div>${tipRow('', fmtDur(r.busy_min * 60), 'rodou na janela')}`
      + `${tipRow('', '×' + fmtNum(Math.round(r.multiplier)), 'multiplicador')}${tipRow('', fmtNum(r.n), 'pedidos')}`,
  }], rows.map((r) => ({label: esc(r.model), cls: dim(r) ? 'dim' : '', data: r})), {lw: 150});

  $('cap-table').querySelector('thead').innerHTML = '<tr><th>modelo</th><th class="num">rodou</th><th class="num">entrada X</th><th class="num">cache Y</th><th class="num">saída Z</th>'
    + '<th class="num">multiplicador</th><th class="num">entrada / mês</th><th class="num">cache / mês</th><th class="num">saída / mês</th><th class="num">total / mês</th></tr>';
  const cell = (m, d) => `<td class="num">${fmtTok(m)}<span class="sub">${fmtTok(d)}/dia</span></td>`;
  $('cap-table').querySelector('tbody').innerHTML = rows.map((r) => `<tr class="${dim(r) ? 'dim' : ''}">
    <td class="m">${esc(r.model)}</td><td class="num">${fmtDur(r.busy_min * 60)}</td>
    <td class="num">${fmtTok(r.observed.input)}</td><td class="num">${fmtTok(r.observed.cache)}</td><td class="num">${fmtTok(r.observed.output)}</td>
    <td class="num">×${fmtNum(Math.round(r.multiplier))}</td>
    ${cell(r.month.input, r.day.input)}${cell(r.month.cache, r.day.cache)}${cell(r.month.output, r.day.output)}
    ${cell(r.month.total, r.day.total)}</tr>`).join('')
    || '<tr><td colspan="10" class="empty">Sem pedidos na janela.</td></tr>';
  const busy = rows.reduce((a, r) => a + r.busy_min * 60, 0);
  const used = s.window_s ? 100 * busy / s.window_s : null;
  $('cap-foot').innerHTML = '<b>mês = tokens observados × (24 × 30 × 60 / minutos que o modelo rodou)</b>. Exemplo: rodou 15 min, multiplicador 2.880. '
    + '<b>rodou</b> = tempo em que o modelo estava processando pedidos na janela escolhida (dois pedidos ao mesmo tempo contam uma vez). '
    + 'Apagados têm menos de 30 pedidos ou menos de 10 min rodados (a conta fica instável); quem rodou menos de 1 min não aparece.'
    + (used === null ? '' : ` <b>Nesta janela os modelos mostrados rodaram pedidos em ${fmtPct(used)} do tempo</b>, ou seja, o uso real é ${fmtPct(used)} desse teto.`);
}

// Teto por tipo de token: a GPU só gerando (saída), só processando prompt novo (entrada) ou só lendo cache.
function renderCapacityMax(s) {
  const mx = s.local_prices && s.local_prices.max;
  if (!mx) return;
  const all = mx.rows || [];
  const only = s.family_models;
  const rows = all.filter((r) => !only || only.includes(r.model));
  const solid = all.filter((r) => r.n >= 30);
  const bestOf = (get) => solid.reduce((b, r) => (get(r) > (b ? get(b) : 0) ? r : b), null);
  const bOut = bestOf((r) => r.month.output || 0), bIn = bestOf((r) => r.month.input || 0), bCache = bestOf((r) => r.month.cache || 0);
  $('max-note').textContent = `${mx.days} dias × 24 h com a GPU só fazendo aquilo · todo o histórico · sublinhado = o melhor com 30 pedidos ou mais`;
  const col = (title, cls, key, rateKey, peakKey, p95Key, best) => {
    const top = niceMax(Math.max(1, ...rows.map((r) => Math.max(r.month[key] || 0, (peakKey && r.peak[peakKey]) || 0))));
    return {
      title, vw: 56, ticks: linTicks(top, axTok),
      cell: (r) => mkBar(pctOf(r.month[key], top), cls) + (peakKey && r.peak[peakKey] ? mkTick(pctOf(r.peak[peakKey], top)) : ''),
      value: (r) => (r.month[key] ? `<b class="${best && best.model === r.model ? 'best' : ''}">${fmtTok(r.month[key])}</b>` : '—'),
      tip: (r) => `${tipHead(r.model)}${tipRow(cls, fmtTok(r.month[key]), `${title} por mês`)}`
        + (r[rateKey] ? tipRow('', fmtTps(r[rateKey]) + ' tok/s', 'ritmo médio') : '')
        + (peakKey && r.peak[peakKey] ? tipRow('', fmtTok(r.peak[peakKey]), `pico, com o p95 de ${fmtTps(r[p95Key])} tok/s`) : '')
        + tipRow('', fmtNum(r.n), 'pedidos'),
    };
  };
  const box = $('max-chart');
  if (!rows.length) box.innerHTML = '<p class="empty">Sem dados.</p>';
  else rowChart(box, [
    col('saída', 'k-out', 'output', 'decode_tps', 'output', 'decode_p95', bOut),
    col('entrada nova', 'k-new', 'input', 'prefill_tps', 'input', 'prefill_p95', bIn),
    col('cache lido', 'k-cache', 'cache', 'cache_tps', null, null, bCache),
  ], rows.map((r) => ({label: esc(r.model), cls: r.n < 30 ? 'dim' : '', data: r})), {lw: 130});

  $('max-table').querySelector('thead').innerHTML = '<tr><th>modelo</th><th class="num">saída máx.</th><th class="num">saída pico</th>'
    + '<th class="num">entrada máx.</th><th class="num">entrada pico</th><th class="num">cache máx.</th></tr>';
  const cell = (v, rate, isBest) => `<td class="num${isBest ? ' best' : ''}">${v ? fmtTok(v) : '—'}<span class="sub">${rate ? fmtTps(rate) + ' tok/s' : ''}</span></td>`;
  $('max-table').querySelector('tbody').innerHTML = rows.map((r) => `<tr class="${r.n < 30 ? 'dim' : ''}">
    <td class="m">${esc(r.model)}</td>
    ${cell(r.month.output, r.decode_tps, bOut && bOut.model === r.model)}${cell(r.peak.output, r.decode_p95)}
    ${cell(r.month.input, r.prefill_tps, bIn && bIn.model === r.model)}${cell(r.peak.input, r.prefill_p95)}
    ${cell(r.month.cache, r.cache_tps, bCache && bCache.model === r.model)}</tr>`).join('')
    || '<tr><td colspan="6" class="empty">Sem dados.</td></tr>';
  $('max-foot').innerHTML = '<b>saída</b> = ritmo médio de geração (decode tok/s) × 2.592.000 s, a GPU só gerando. '
    + '<b>entrada nova</b> = ritmo médio de prefill × 2.592.000 s, a GPU só processando prompt novo. '
    + '<b>pico</b> (traço) = o mesmo com o p95 por pedido em vez da média: o melhor já visto, não sustentado o mês todo. '
    + '<b>cache lido</b> = cache lido por segundo ocupado nos turnos quase só de cache (10 mil tokens ou mais, 90 % ou mais do prompt em cache): '
    + 'cache não custa GPU, então isso mostra o que o seu uso entrega, não um teto físico. '
    + 'Os três são alternativas e não somam (a GPU faz uma coisa por vez, e um modelo por vez). Vale para todo o histórico, independe da janela.';
}

// Separador por arquitetura: Tudo + um botão por família de pesos que tem histórico (Qwen 3.8 Coder, GLM 5.3 Flash...).
function renderFamilies(s) {
  const fams = s.families || [];
  const box = $('families');
  const sig = fams.map((f) => f.id).join('|');
  if (box.dataset.sig !== sig) {
    box.dataset.sig = sig;
    box.innerHTML = ['<button data-family="all">Tudo</button>']
      .concat(fams.map((f) => `<button data-family="${esc(f.id)}" title="${esc(f.models.join(', '))}">${esc(f.label)}</button>`)).join('');
  }
  box.querySelectorAll('button').forEach((b) => {
    const on = b.dataset.family === s.family;
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}

// Eletricidade do uso local no Brasil: GPU medida (nvidia-smi) + resto do sistema estimado, na tomada.
function renderPower(s) {
  const e = s.electricity;
  if (!e) return;
  const a = e.active, t = e.loaded, p = e.params || {};
  $('metrics-power').innerHTML = [
    kvRow('tempo com pedido na GPU', fmtDur(a.seconds)),
    kvRow('GPU medida nesse tempo', `${fmtKwh(a.gpu_kwh)} <span class="sub">média ${a.avg_gpu_w ? Math.round(a.avg_gpu_w) : '—'} W, 2 placas</span>`),
    kvRow('resto do sistema (estimado)', `${fmtKwh(a.extra_kwh)} <span class="sub">${Math.round(p.extra_system_w)} W de CPU, RAM e placa-mãe</span>`),
    kvRow('na tomada', `${fmtKwh(a.wall_kwh)} <span class="sub">fonte ${Math.round(100 * p.psu_efficiency)} % eficiente</span>`),
    kvRow('custo do que foi processado', `<b>${fmtMoney(a.usd)}</b> <span class="sub">${fmtMoney(a.usd_low)} a ${fmtMoney(a.usd_high)} conforme a tarifa · ${fmtMoney(a.brl, 'R$')}</span>`),
    kvRow('por 1M tokens', fmtMoney(a.usd_per_mtok, 'US$', 3)),
    kvRow('teto: com modelo no ar', `${fmtKwh(t.wall_kwh)} · <b>${fmtMoney(t.usd)}</b> <span class="sub">GPU ${fmtKwh(t.gpu_kwh)} + sistema por ${fmtDur(t.seconds)} com o modelo carregado; inclui GPU ociosa e a carga do modelo; testes fora do orquestrador não entram</span>`),
    kvRow('tarifa', `${fmtMoney(e.tariff_usd_kwh, 'US$', 3)}/kWh <span class="sub">R$ ${fmtRate(p.tariff_brl_kwh)}/kWh; faixa R$ ${fmtRate(p.tariff_low_brl_kwh)} a ${fmtRate(p.tariff_high_brl_kwh)}, residencial com impostos; depende da distribuidora, do estado e da bandeira</span>`),
    kvRow('câmbio fixo', `US$ 1 = R$ ${fmtRate(p.usd_brl)} <span class="sub">constante, não consulta cotação</span>`),
  ].join('');
}

async function fetchSummary() {
  const tab = $('tab-metrics');
  tab.classList.add('loading');
  const wl = document.querySelector(`#windows button[data-window="${state.window}"]`);
  $('metrics-note').textContent = `carregando ${wl ? wl.textContent : state.window}…`;
  try {
    const gen = ++state.summaryGen;
    const [data, reqs] = await Promise.all([
      fetchJSON(`/api/summary?window=${encodeURIComponent(state.window)}&family=${encodeURIComponent(state.family)}`),
      fetchJSON('/api/requests?limit=500').then((d) => d.requests || []).catch(() => null),
    ]);
    if (gen !== state.summaryGen) return;          // outra janela/arquitetura foi pedida depois: esta resposta ficou velha
    state.summary = data;
    state.scatterAll = reqs;
    if (state.summary.family !== state.family) state.family = state.summary.family;   // arquitetura que sumiu volta para Tudo
    renderMetrics();
  } catch (e) { toast('Falha ao carregar as métricas: ' + e.message, 'error'); }
  finally { tab.classList.remove('loading'); }
}

// ------------------------------------------------------------------ consultores
function consultantRow(kind, c) {
  const on = !!c.enabled;
  const id = `cs-${kind}-${c.consultant}`.replace(/[^a-z0-9_-]/gi, '-');
  return `<div class="consult-row">
    <div class="c-name"><b>${esc(c.consultant)}</b><span class="note">${kind === 'planner' ? 'planejador' : 'revisor'}</span></div>
    <div class="c-spec">${esc(c.harness)} · <span class="mono">${esc(c.model || '—')}</span>${c.effort ? ' · esforço ' + esc(c.effort) : ''}</div>
    <label class="switch" for="${esc(id)}">
      <input type="checkbox" role="switch" id="${esc(id)}" data-kind="${esc(kind)}" data-id="${esc(c.consultant)}" ${on ? 'checked' : ''}>
      <span class="track" aria-hidden="true"></span><span class="sw-l">${on ? 'ligado' : 'desligado'}</span>
    </label>
  </div>`;
}

function renderConsultants(view) {
  if (!view) return;
  state.consultants = view;
  const planners = Object.values(view.planners || {});
  const reviewers = Object.values(view.reviewers || {});
  const box = $('consultant-cards');
  const html = planners.map((c) => consultantRow('planner', c)).join('') + reviewers.map((c) => consultantRow('reviewer', c)).join('');
  if (box.dataset.html !== html) {
    box.dataset.html = html;
    box.innerHTML = html || '<p class="empty">Nenhum consultor configurado.</p>';
    box.querySelectorAll('input[data-kind]').forEach((inp) => {
      inp.addEventListener('change', async () => {
        const kind = inp.dataset.kind, id = inp.dataset.id, wasOn = !inp.checked;
        if (kind === 'planner' && id === 'local' && wasOn && !confirm(
          'Desligar o planejador local faz o agendador responder 503 ao modelo planner (papéis plan, slow e reviewer). Continuar?')) {
          inp.checked = true;
          return;
        }
        inp.disabled = true;
        try {
          await fetchJSON(`/api/consultants/${encodeURIComponent(kind)}/${encodeURIComponent(id)}/${wasOn ? 'disable' : 'enable'}`,
            {method: 'POST'});
          await fetchConsultants();
          toast(`${kind}/${id}: ${wasOn ? 'desligado' : 'ligado'}`, 'ok');
        } catch (e) {
          inp.checked = wasOn;
          inp.disabled = false;
          toast('Falha ao alternar o consultor: ' + e.message, 'error');
        }
      });
    });
  }
  $('consult-chain').textContent = 'ordem automática: ' + ((view.chain || []).join(' → ') || '—');
  const localOff = (view.planners?.local && !view.planners.local.enabled);
  const opusOn = (view.planners?.opus && view.planners.opus.enabled);
  const warn = localOff
    ? 'O planejador local está desligado: o modelo planner responde 503 e os papéis plan, slow e reviewer quebram.'
    : (opusOn ? 'Opus ligado: cada consulta consome cota da assinatura Claude.' : '');
  $('consult-warning').innerHTML = warn ? `${ICON_WARN}<span>${esc(warn)}</span>` : '';
  $('consult-warning').hidden = !warn;

  const h = view.herdr || {};
  $('herdr-session').textContent = h.session ? `sessão ${h.session}` : '';
  $('herdr-state').innerHTML = h.up
    ? kvRow('estado', '<span class="st ok"><i class="dot ok"></i>no ar</span>')
      + kvRow('anexar', `<span class="mono">${esc(h.attach || '')}</span>`)
      + kvRow('agentes', (h.agents || []).map((a) => `${esc(a.name)} <span class="sub">${esc(a.agent_status)} · ${esc(a.pane_id || '')}</span>`).join('<br>') || 'nenhum')
    : kvRow('estado', `<span class="st err">${ICON_X}fora do ar</span>`)
      + kvRow('erro', esc(h.error || '—'))
      + kvRow('subir', '<span class="mono">bin/orq herdr start</span>');

  const recent = view.recent || [];
  $('consult-recent').querySelector('tbody').innerHTML = recent.map((r) => `
    <tr><td class="t">${fmtDateTime(r.started_ts)}</td><td>${r.kind === 'planner' ? 'planejador' : (r.kind === 'reviewer' ? 'revisor' : esc(r.kind))}</td>
      <td class="m">${esc(r.consultant)}</td><td>${consultStatus(r.status)}</td>
      <td class="num">${fmtDur(r.duration_s)}</td>
      <td class="num">${fmtTok(r.prompt_tokens)} / ${fmtTok(r.completion_tokens)}</td></tr>`).join('')
    || '<tr><td colspan="6" class="empty">Nenhuma consulta.</td></tr>';
}

// Status do ledger de consultas: done = concluída; o resto ganha ícone.
function consultStatus(st) {
  const k = String(st || '').toLowerCase();
  if (k === 'done' || k === 'ok') return '<span class="st ok">concluída</span>';
  if (k === 'running' || k === 'started') return '<span class="st"><i class="dot warn"></i>em andamento</span>';
  if (k === 'timeout') return `<span class="st err">${ICON_X}tempo esgotado</span>`;
  if (k === 'interrupted') return `<span class="st warn">${ICON_WARN}interrompida</span>`;
  return `<span class="st err">${ICON_X}${esc(st || 'erro')}</span>`;
}

async function fetchConsultants() {
  try { renderConsultants(await fetchJSON('/api/consultants')); }
  catch (e) { toast('Falha ao ler os consultores: ' + e.message, 'error'); }
}

// ------------------------------------------------------------------ logs
async function fetchLogs() {
  const source = $('log-source').value;
  const lines = Number($('log-lines').value) || 300;
  const pre = $('logs');
  const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
  try {
    const d = await fetchJSON(`/api/logs?source=${encodeURIComponent(source)}&lines=${lines}`);
    pre.textContent = (d.lines || []).join('\n') || '(vazio)';
    $('log-path').textContent = d.path || '';
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  } catch (e) { pre.textContent = 'erro: ' + e.message; }
}

// ------------------------------------------------------------------ controles
async function fetchStatus() {
  const live = state.live || await fetchJSON('/api/live');
  const st = live.status || {};
  const models = Object.keys(st.models || {});
  $('model-controls').innerHTML = models.map((m) => {
    const on = st.current === m;
    return `<div class="control-row${on ? ' on' : ''}">
      <span class="c-name"><b>${esc(m)}</b>${on ? ` <span class="st ok"><i class="dot ${pillClass(st.state)}"></i>${esc(STATE_LABEL[st.state] || st.state)}</span>` : ''}</span>
      <span class="note">porta ${esc(st.models[m].port)} · tier ${esc(st.models[m].tier)}</span>
      <button class="btn" data-load="${esc(m)}"${on ? ' disabled title="já está no ar"' : ''}>Carregar</button>
    </div>`;
  }).join('') || '<p class="empty">Sem modelos.</p>';
  $('model-controls').querySelectorAll('button[data-load]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      btn.textContent = 'Carregando…';
      try {
        await fetchJSON(`/admin/load/${encodeURIComponent(btn.dataset.load)}`, {method: 'POST'});
        toast(`Modelo ${btn.dataset.load} carregado`, 'ok');
        await fetchLive();
        await fetchStatus();
      } catch (e) {
        toast('Falha ao carregar: ' + e.message, 'error');
        btn.disabled = false;
        btn.textContent = 'Carregar';
      }
    });
  });
  const clk = st.gpu_clock || {};
  $('admin-status').innerHTML = [
    kvRow('estado', esc(STATE_LABEL[st.state] || st.state || '—')),
    kvRow('modelo', `<span class="mono">${esc(st.current || '—')}</span>`),
    kvRow('fila', fmtNum((st.waiting || []).length)),
    kvRow('teto de clock da GPU', clk.cap_mhz ? `${fmtNum(clk.cap_mhz)} MHz <span class="sub">fixo por decisão; não se altera por aqui</span>` : '—'),
    kvRow('últimas trocas', (st.recent_swaps || []).map((s) =>
      `${esc(s.at)} · <span class="mono">${esc(s.to)}</span> <span class="sub">pronto em ${fmtDur(s.ready_after_s)}</span>`).join('<br>') || '—'),
  ].join('');
}

// Reserva da GPU: /admin/gpu/lease espera o modelo sair e so responde com a reserva pega (ate gpu_lease_wait_s),
// por isso o clique deixa o botao ocupado e o estado vem de status.gpu_lease, que o SSE ja traz.
const LEASE_KEY = 'orq.gpuLeaseId';
const leaseUi = {busy: false};

function renderLease(st) {
  const el = $('lease-state');
  if (!el) return;
  const ls = (st && st.gpu_lease) || null;
  const take = $('lease-take'), rel = $('lease-release');
  let id = ls && ls.id;
  if (id) sessionStorage.setItem(LEASE_KEY, id);
  else if (!ls) sessionStorage.removeItem(LEASE_KEY);
  else id = sessionStorage.getItem(LEASE_KEY);   // (scheduler antigo, sem id no snapshot)
  if (!ls) {
    el.innerHTML = leaseUi.busy ? '<span class="st"><i class="dot warn"></i>pedindo a reserva…</span>'
      : '<span class="st"><i class="dot off"></i>livre</span> <span class="sub">o modelo pode usar a GPU</span>';
  } else if (!ls.held) {
    el.innerHTML = `<span class="st"><i class="dot warn"></i>aguardando a GPU esvaziar</span> <span class="sub">${esc(ls.holder)} · ${fmtDur(ls.age_s)} · esperando os pedidos em voo</span>`;
  } else {
    el.innerHTML = `<span class="st ok"><i class="dot ok"></i>reservada</span> <span class="sub">${esc(ls.holder)} · expira em ${fmtDur(Math.max(0, ls.expires_in_s))}${ls.unloaded ? ' · saiu: ' + esc(ls.unloaded) : ''}</span>`;
  }
  take.disabled = leaseUi.busy || !!ls;
  rel.disabled = !ls || !id;
  rel.title = ls && !id ? 'reinicie o agendador para o painel conhecer o id da reserva' : 'Solta a GPU e recarrega o modelo que saiu';
}

async function leaseTake() {
  const min = Math.min(720, Math.max(1, Number($('lease-min').value) || 30));
  leaseUi.busy = true;
  renderLease((state.live || {}).status);
  try {
    const r = await fetchJSON('/admin/gpu/lease', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({holder: 'dashboard', max_s: min * 60})});
    if (r && r.lease_id) sessionStorage.setItem(LEASE_KEY, r.lease_id);
    toast(`GPU reservada${r.unloaded ? ' (saiu ' + r.unloaded + ')' : ''} por ${min} min`, 'ok');
  } catch (e) { toast('Falha ao reservar a GPU: ' + e.message, 'error'); }
  finally {
    leaseUi.busy = false;
    await fetchLive();
  }
}

async function leaseRelease() {
  const id = (((state.live || {}).status || {}).gpu_lease || {}).id || sessionStorage.getItem(LEASE_KEY);
  if (!id) return;
  if (!confirm('Liberar a GPU? O modelo que saiu volta a carregar.')) return;
  $('lease-release').disabled = true;
  try {
    const r = await fetchJSON('/admin/gpu/release', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({lease_id: id, reload: true})});
    sessionStorage.removeItem(LEASE_KEY);
    toast(`GPU liberada${r.reload ? ' · recarregando ' + r.reload : ''}`, 'ok');
  } catch (e) { toast('Falha ao liberar: ' + e.message, 'error'); }
  await fetchLive();
}

async function stopAll() {
  if (!confirm('Descarregar o modelo atual (quando não houver pedidos em voo)?')) return;
  try {
    await fetchJSON('/admin/stop', {method: 'POST'});
    toast('Parada solicitada', 'ok');
    await fetchLive();
    if ($('tab-controls').classList.contains('active')) await fetchStatus();
  } catch (e) { toast('Falha ao parar: ' + e.message, 'error'); }
}

// ------------------------------------------------------------------ parâmetros dos modelos
const modelParamsState = { data: null, busy: false };
const PARAM_LABELS = { split: '-ts', ctk: '-ctk', ctv: '-ctv', ctx: '-c' };
const PARAM_KV_DEFAULT = ['q4_0', 'q5_0', 'q8_0', 'f16'];

function paramNa() {
  return '<span class="param-na" title="este flag não existe no cmd/profile deste modelo">não usa</span>';
}

function paramFieldLabel(m, field) {
  if (field === 'ctx' && m?.ctx_source?.kind === 'profile') return 'ctx (profile)';
  return PARAM_LABELS[field] || field;
}

function paramModelLimits(m, limits) {
  const own = m?.limits || {};
  const lo = own.ctx_min ?? limits?.ctx_min ?? 1024;
  const hi = own.ctx_max ?? limits?.ctx_max ?? 1048576;
  return {lo, hi};
}

function paramCtxSource(m) {
  const source = m.ctx_source || {};
  const base = m.baseline?.ctx;
  const current = m.values?.ctx;
  const bits = [];
  if (source.kind === 'profile') {
    bits.push(`fonte: profile <span class="mono">${esc(source.display_path || source.path || '—')}</span> · <span class="mono">${esc(source.flag || '--max-context')}</span>`);
  } else if (source.kind === 'cmd') {
    bits.push('fonte: <span class="mono">-c</span> no config.yaml');
  }
  bits.push(`gravado <b>${esc(current ?? '—')}</b>`);
  if (base != null) bits.push(`baseline <b>${esc(base)}</b>`);
  const rec = m.limits?.ctx_recommended;
  if (rec != null) bits.push(`recomendado até ${esc(rec)}`);
  if (m.pending_fields?.includes('ctx')) {
    bits.push('<span class="pill warn">pendente · vale no próximo carregamento</span>');
  } else if (!m.loaded && m.differs_from_baseline?.includes('ctx')) {
    bits.push('<span class="pill">aplica no próximo carregamento</span>');
  }
  if (source.error) bits.push(`<span class="st err">${ICON_X}${esc(source.error)}</span>`);
  return `<div class="param-source">${bits.join(' · ')}</div>`;
}

function paramKvSelect(mid, field, value, limits) {
  const quants = (limits && limits.kv_quants) || PARAM_KV_DEFAULT;
  const list = quants.slice();
  if (value && !list.includes(value)) list.push(value);
  return `<select class="param-input mono" data-model="${esc(mid)}" data-field="${esc(field)}" aria-label="${esc(PARAM_LABELS[field])} de ${esc(mid)}">
    ${list.map((q) => `<option value="${esc(q)}"${q === value ? ' selected' : ''}>${esc(q)}</option>`).join('')}
  </select>`;
}

function paramEditable(m, field, limits) {
  const mid = m.id, value = m.values?.[field], supported = m.supports?.[field];
  if (!supported) return paramNa();
  if (field === 'split') {
    return `<input class="param-input mono" type="text" spellcheck="false"
      data-model="${esc(mid)}" data-field="split" value="${esc(value ?? '')}"
      placeholder="9.5,12.5" aria-label="-ts split de ${esc(mid)}">`;
  }
  if (field === 'ctx') {
    const {lo, hi} = paramModelLimits(m, limits);
    const label = m.ctx_source?.kind === 'profile'
      ? `contexto --max-context do profile de ${mid}`
      : `-c contexto de ${mid}`;
    const input = `<input class="param-input mono param-ctx-input" type="number"
      min="${esc(lo)}" max="${esc(hi)}" step="1"
      data-model="${esc(mid)}" data-field="ctx" value="${esc(value ?? '')}"
      aria-label="${esc(label)}">`;
    if (m.ctx_source?.kind === 'profile') {
      return `<div class="param-ctx-row">${input}
        <button type="button" class="param-step" data-ctx-step="-8192" data-model="${esc(mid)}"
          title="diminuir 8192 tokens (Shift: 32768)" aria-label="diminuir contexto de ${esc(mid)}">−</button>
        <button type="button" class="param-step" data-ctx-step="8192" data-model="${esc(mid)}"
          title="aumentar 8192 tokens (Shift: 32768)" aria-label="aumentar contexto de ${esc(mid)}">+</button>
      </div>${paramCtxSource(m)}`;
    }
    return input;
  }
  return paramKvSelect(mid, field, value, limits);
}

function renderModelParams(view) {
  modelParamsState.data = view;
  const limits = view.limits || {};
  const baseline = view.baseline || {};
  const models = Object.values(view.models || {});
  const active = view.active || {};
  $('params-summary').textContent =
    `${models.length} modelos · config: ${view.config_path || '—'}` +
    (active.model ? ` · no ar: ${active.model}` : ' · nenhum modelo no ar');

  const warnings = [];
  if (!view.config_writable) warnings.push('config.yaml sem permissão de escrita; Aplicar e Resetar vão falhar.');
  if (baseline.error) warnings.push(`baseline inválido: ${baseline.error}`);
  if (!baseline.exists) warnings.push('Baseline ausente; o botão Resetar fica desabilitado até criar o snapshot.');
  if (active.model) warnings.push(`Modelo ${active.model} no ar: as mudanças valem no próximo carregamento, sem derrubar pedidos.`);
  (view.warnings || []).forEach((w) => warnings.push(w));
  const warnEl = $('params-warning');
  warnEl.style.display = warnings.length ? '' : 'none';
  warnEl.innerHTML = warnings.length ? `${ICON_WARN}<span>${warnings.map((w) => esc(w)).join('<br>')}</span>` : '';

  const tbody = $('params-table').querySelector('tbody');
  tbody.innerHTML = models.map((m) => {
    const ro = m.readonly || {};
    const diffs = m.differs_from_baseline || [];
    const pending = m.pending_fields || [];
    let st = m.loaded
      ? '<span class="st ok"><i class="dot ok"></i>no ar</span>'
      : '<span class="st off">fora</span>';
    if (pending.length) {
      st += `<span class="pill warn" title="valores novos valem no próximo carregamento">${esc(pending.map((k) => paramFieldLabel(m, k)).join(', '))} no próximo carregamento</span>`;
    }
    let baselineTxt = 'sem baseline';
    if (baseline.exists) {
      if (!m.baseline) baselineTxt = '<span class="param-na">não estava</span>';
      else if (diffs.length) baselineTxt = `<span class="pill dirty" title="difere do baseline">${esc(diffs.map((k) => paramFieldLabel(m, k)).join(', '))}</span>`;
      else baselineTxt = '<span class="note">igual</span>';
    }
    return `<tr data-model-row="${esc(m.id)}">
      <td class="m param-model">${esc(m.id)}</td>
      <td class="note mono">${esc(m.engine || '—')}<br>${esc(m.tier || '')} · :${esc(m.port ?? '—')}</td>
      <td class="param-state">${st}</td>
      <td>${paramEditable(m, 'split', limits)}</td>
      <td>${paramEditable(m, 'ctk', limits)}</td>
      <td>${paramEditable(m, 'ctv', limits)}</td>
      <td>${paramEditable(m, 'ctx', limits)}</td>
      <td class="note mono">${ro.ngl ? esc(ro.ngl) : paramNa()}</td>
      <td class="note mono">${ro.fa ? esc(ro.fa) : paramNa()}</td>
      <td>${baselineTxt}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="10" class="empty">Sem modelos.</td></tr>';

  const info = $('params-baseline-info');
  if (baseline.exists) {
    const sha = baseline.source_sha256 ? String(baseline.source_sha256).slice(0, 20) + '…' : '—';
    const n = Object.keys(baseline.models || {}).length;
    info.innerHTML = [
      kvRow('arquivo', `<span class="mono">${esc(baseline.path)}</span>`),
      kvRow('criado', `${esc(fmtDateTime(baseline.created_at))} <span class="sub">${esc(baseline.created_at || '')}</span>`),
      baseline.amended_at ? kvRow('complementado', `${esc(fmtDateTime(baseline.amended_at))} <span class="sub">${esc(baseline.amendment || '')}</span>`) : '',
      kvRow('origem', `${esc(baseline.source || '—')} · sha256 <span class="mono">${esc(sha)}</span>`),
      kvRow('commit', esc(baseline.git_commit || 'sem git (o projeto não é repositório)')),
      kvRow('backup do config', `<span class="mono">${esc(baseline.config_backup || '—')}</span>`),
      kvRow('modelos', esc(n)),
      kvRow('resetar', 'restaura -ts, -ctk, -ctv, -c e o ctx do profile do coder; não recarrega modelo'),
      kvRow('profiles', `<span class="mono">${Object.entries(baseline.profiles || {}).map(([mid, p]) =>
        `${esc(mid)}: ${esc(p.path)} (${esc(p.flag)}; sha ${esc(String(p.sha256 || '—').slice(0, 12))}…)`).join('<br>') || '—'}</span>`),
      kvRow('nota', `<span class="note">${esc(baseline.note || '')}</span>`),
    ].join('');
  } else {
    info.innerHTML = kvRow('arquivo', `<span class="mono">${esc(baseline.path || '—')}</span>`)
      + kvRow('estado', `<span class="st warn">${ICON_WARN}ausente${baseline.error ? ': ' + esc(baseline.error) : ''}</span>`)
      + kvRow('criar', '<span class="mono">python3 -m orq.model_params snapshot --config config.yaml</span>');
  }

  $('params-reset').disabled = !baseline.exists || !view.config_writable;
  $('params-apply').disabled = true;
  $('params-status').textContent = baseline.exists
    ? 'Sem alterações. Edite um campo e clique em Aplicar.'
    : 'Sem baseline: Aplicar funciona, Resetar fica desabilitado.';
}

function collectModelParamChanges() {
  const data = modelParamsState.data;
  const changes = {};
  document.querySelectorAll('#params-table [data-model][data-field]').forEach((el) => {
    if (el.disabled) return;
    const mid = el.dataset.model, field = el.dataset.field;
    const orig = data?.models?.[mid]?.values?.[field];
    const raw = el.value;
    let changed;
    if (field === 'ctx') {
      changed = raw.trim() === '' || Number(raw) !== Number(orig);
    } else {
      changed = String(raw).trim() !== String(orig ?? '').trim();
    }
    if (!changed) return;
    (changes[mid] ||= {})[field] = raw;
  });
  return changes;
}

function validateModelParamChanges(changes) {
  const view = modelParamsState.data || {};
  const limits = view.limits || {};
  const quants = limits.kv_quants || PARAM_KV_DEFAULT;
  const errors = [];
  const findInput = (mid, field) => Array.from(
    document.querySelectorAll('#params-table [data-model][data-field]'))
    .find((e) => e.dataset.model === mid && e.dataset.field === field);
  document.querySelectorAll('#params-table .invalid').forEach((e) => { e.classList.remove('invalid'); e.removeAttribute('aria-invalid'); });
  for (const [mid, fields] of Object.entries(changes)) {
    for (const [field, raw] of Object.entries(fields)) {
      const input = findInput(mid, field);
      let message = '';
      if (field === 'split') {
        const parts = String(raw).trim().split(',').map((p) => p.trim());
        if (!parts.length || parts.some((p) => !/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(p))) {
          message = `${mid}: -ts inválido; use números separados por vírgula (ex. 9.5,12.5)`;
        } else if (parts.reduce((a, p) => a + Number(p), 0) <= 0) {
          message = `${mid}: -ts precisa ter soma maior que zero`;
        } else {
          fields[field] = parts.join(',');
        }
      } else if (field === 'ctx') {
        const model = view.models?.[mid] || {};
        const {lo, hi} = paramModelLimits(model, limits);
        const text = String(raw).trim();
        const what = model.ctx_source?.kind === 'profile' ? '--max-context' : '-c';
        if (!/^\d+$/.test(text)) {
          message = `${mid}: ${what} deve ser um inteiro`;
        } else if (Number(text) < lo || Number(text) > hi) {
          message = `${mid}: ${what} fora da faixa (${lo} a ${hi})`;
        } else {
          fields[field] = Number(text);
        }
      } else if (!quants.includes(String(raw))) {
        message = `${mid}: ${PARAM_LABELS[field]} inválido; use ${quants.join(', ')}`;
      }
      if (message) {
        errors.push(message);
        if (input) { input.classList.add('invalid'); input.setAttribute('aria-invalid', 'true'); }
      }
    }
  }
  if (errors.length) {
    toast(errors[0], 'error');
    $('params-status').textContent = errors[0];
    return null;
  }
  return changes;
}

function stepModelParamCtx(button, shiftKey) {
  const mid = button.dataset.model;
  const model = modelParamsState.data?.models?.[mid];
  const input = Array.from(
    document.querySelectorAll('#params-table [data-model][data-field="ctx"]'))
    .find((el) => el.dataset.model === mid);
  if (!input || input.disabled) return;
  const {lo, hi} = paramModelLimits(model, modelParamsState.data?.limits || {});
  const step = Number(button.dataset.ctxStep) * (shiftKey ? 4 : 1);
  let current = Number(input.value);
  if (!Number.isFinite(current) || current <= 0) current = Number(model?.values?.ctx) || lo;
  const next = Math.max(lo, Math.min(hi, Math.round((current + step) / 1024) * 1024));
  input.value = String(next);
  input.dispatchEvent(new Event('input', {bubbles: true}));
  updateModelParamsDirty();
}

function updateModelParamsDirty() {
  if (!modelParamsState.data) return;
  const changes = collectModelParamChanges();
  const count = Object.values(changes).reduce((a, fields) => a + Object.keys(fields).length, 0);
  $('params-apply').disabled = modelParamsState.busy || count === 0;
  document.querySelectorAll('#params-table tbody tr[data-model-row]').forEach((tr) => {
    tr.classList.toggle('dirty', Boolean(changes[tr.dataset.modelRow]));
  });
  if (!modelParamsState.busy) {
    $('params-status').textContent = count
      ? `${count} ${count === 1 ? 'alteração pendente' : 'alterações pendentes'}`
      : 'Sem alterações.';
  }
}

async function fetchModelParams() {
  try {
    renderModelParams(await fetchJSON('/api/model-params'));
  } catch (e) {
    modelParamsState.data = null;
    $('params-apply').disabled = true;
    $('params-reset').disabled = true;
    $('params-summary').textContent = 'API indisponível';
    $('params-warning').style.display = '';
    $('params-warning').innerHTML = `${ICON_WARN}<span>Não consegui ler /api/model-params. Se o orquestrador ainda roda o código antigo, reinicie-o uma vez (sem pedido em voo) para expor a API.</span>`;
    $('params-table').querySelector('tbody').innerHTML =
      `<tr><td colspan="10" class="empty">erro: ${esc(e.message)}</td></tr>`;
    $('params-baseline-info').innerHTML = kvRow('estado', `<span class="st err">${ICON_X}${esc(e.message)}</span>`);
  }
}

async function applyModelParams() {
  if (modelParamsState.busy) return;
  const changes = validateModelParamChanges(collectModelParamChanges());
  if (!changes) return;
  const loaded = Object.keys(changes).filter((mid) => modelParamsState.data?.models?.[mid]?.loaded);
  if (loaded.length && !confirm(
    `${loaded.join(', ')} está no ar. As mudanças valem no próximo carregamento; ` +
    'o modelo atual não será recarregado nem terá pedidos derrubados. Continuar?')) return;
  modelParamsState.busy = true;
  $('params-apply').disabled = true;
  $('params-reset').disabled = true;
  $('params-status').textContent = 'Gravando config.yaml e profile…';
  let finalStatus = '';
  try {
    const r = await fetchJSON('/api/model-params', {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({models: changes}),
    });
    toast(r.note || 'Parâmetros gravados', 'ok');
    await fetchModelParams();
    const profileNote = r.profile_changed && Object.keys(r.profile_changed).length
      ? ` · profile: ${Object.values(r.profile_changed).map((p) => p.profile).join(', ')}`
      : '';
    finalStatus =
      `Gravado. Backup: ${r.backup || '—'}` + profileNote +
      (r.applies_next_load?.length ? ` · próximo carregamento: ${r.applies_next_load.join(', ')}` : '');
  } catch (e) {
    toast('Falha ao aplicar os parâmetros: ' + e.message, 'error');
    finalStatus = 'Falha: ' + e.message;
  } finally {
    modelParamsState.busy = false;
    if (modelParamsState.data) {
      $('params-reset').disabled = !modelParamsState.data.baseline?.exists ||
        !modelParamsState.data.config_writable;
      updateModelParamsDirty();
    }
    if (finalStatus) $('params-status').textContent = finalStatus;
  }
}

async function resetModelParams() {
  if (modelParamsState.busy) return;
  const baseline = modelParamsState.data?.baseline;
  if (!baseline?.exists) {
    toast('Baseline ausente; crie o snapshot antes de resetar', 'error');
    return;
  }
  if (!confirm(
    `Restaurar -ts, -ctk, -ctv e -c dos modelos editáveis e o ctx do profile do coder ` +
    `para o baseline de ${fmtDateTime(baseline.created_at)}?\n\n` +
    'Só esses campos são restaurados; o resto do config.yaml e do profile não muda ' +
    '(o profile ganha backup antes). Nenhum modelo é recarregado: se estiver no ar, ' +
    'a mudança vale no próximo carregamento.')) return;
  modelParamsState.busy = true;
  $('params-apply').disabled = true;
  $('params-reset').disabled = true;
  $('params-status').textContent = 'Restaurando o baseline…';
  let finalStatus = '';
  try {
    const r = await fetchJSON('/api/model-params/reset', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    });
    toast(r.note || 'Baseline restaurado', 'ok');
    await fetchModelParams();
    finalStatus =
      (r.note || 'Baseline restaurado') +
      (r.backup ? ` · backup: ${r.backup}` : '') +
      (r.skipped?.length ? ` · ignorados: ${r.skipped.length}` : '');
  } catch (e) {
    toast('Falha ao resetar: ' + e.message, 'error');
    finalStatus = 'Falha: ' + e.message;
  } finally {
    modelParamsState.busy = false;
    if (modelParamsState.data) {
      $('params-reset').disabled = !modelParamsState.data.baseline?.exists ||
        !modelParamsState.data.config_writable;
      updateModelParamsDirty();
    }
    if (finalStatus) $('params-status').textContent = finalStatus;
  }
}

// ------------------------------------------------------------------ chat (aba oculta; o chat foi para o Open WebUI)
const CHAT_EMPTY = '<div class="note" id="chat-empty">Nenhuma mensagem ainda. Escolha o modelo e escreva abaixo.</div>';
const CHAT_ABORT_MARKER = 'parado pelo usuario';

function chatToolNames(m) {
  const raw = Array.isArray(m?.tools) ? m.tools : [];
  return raw.map((t) => {
    if (typeof t === 'string') return t;
    if (!t || typeof t !== 'object') return '';
    return t.function?.name || t.name || '';
  }).filter(Boolean);
}

function chatTokenCount(tokens) {
  if (!tokens || typeof tokens !== 'object') return 0;
  const n = tokens.completion_tokens ?? tokens.total_tokens ?? tokens.output_tokens;
  return Number(n) || 0;
}

function normalizeChatMessage(m) {
  return {
    id: m.id,
    role: m.role,
    content: m.content || '',
    model: m.model || '',
    ts: m.ts,
    reasoning: m.reasoning || '',
    tools: chatToolNames({tools: m.tool_calls}),
    tokens: m.tokens || null,
    error: m.error || '',
    aborted: m.error === CHAT_ABORT_MARKER,
  };
}

function chatSetUrl(chatId) {
  try {
    const params = new URLSearchParams(location.search);
    params.set('tab', 'chat');
    if (chatId) params.set('chat', chatId);
    else params.delete('chat');
    const q = params.toString();
    history.replaceState(null, '', location.pathname + (q ? '?' + q : '') + location.hash);
  } catch { /* historico indisponivel */ }
}

function chatErrorText(e) {
  if (typeof e === 'string') return e;
  if (e && typeof e.message === 'string') return e.type ? `${e.message} (${e.type})` : e.message;
  try { return JSON.stringify(e); } catch { return String(e); }
}

function chatHttpError(status, text) {
  let detail = String(text || '').trim();
  try {
    const j = JSON.parse(detail);
    if (j && j.error) detail = chatErrorText(j.error);
    else if (j && j.detail) detail = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail);
  } catch { /* corpo nao-JSON: mantem o texto */ }
  if (detail.length > 500) detail = detail.slice(0, 500) + '…';
  return `HTTP ${status}${detail ? ': ' + detail : ''}`;
}

function setChatStatus(text, kind = 'off') {
  const el = $('chat-status');
  if (!el) return;
  const t = String(text || '').replace(/\s+/g, ' ').trim();
  el.textContent = t.length > 90 ? t.slice(0, 87) + '…' : t;
  el.title = String(text || '');
  el.className = 'pill ' + kind;
}

function updateChatButtons() {
  $('chat-stop').disabled = !chatState.busy;
  $('chat-send').disabled = !!chatState.busy;
}

function rememberChatModel() {
  try { localStorage.setItem('orq.chat.model', chatState.model); } catch { /* modo privado */ }
}

function updateChatMessage(m) {
  const el = m._el;
  if (!el) return;
  const box = $('chat-messages');
  const stick = !box || box.scrollHeight - box.scrollTop - box.clientHeight < 90;
  el.classList.toggle('streaming', !!m.streaming);
  el.classList.toggle('error', !!m.error);
  const text = el.querySelector('.text');
  if (text) text.textContent = m.content || '';
  const modelEl = el.querySelector('.model');
  if (modelEl) modelEl.textContent = m.model || '';
  const hint = el.querySelector('.hint');
  if (hint) {
    const tok = chatTokenCount(m.tokens);
    hint.textContent = m.role === 'assistant'
      ? (m.streaming ? 'gerando…' : (m.aborted ? 'parado'
        : (m.error ? 'erro' : (tok ? `${fmtTok(tok)} tok` : ''))))
      : fmtTime(m.ts);
  }
  const details = el.querySelector('details.think');
  if (details) {
    details.hidden = !m.reasoning;
    if (m.reasoning) {
      const summary = details.querySelector('summary');
      if (summary) summary.textContent = `thinking · ${m.reasoning.length} chars`;
      const pre = details.querySelector('pre');
      if (pre) pre.textContent = m.reasoning;
    }
  }
  const tools = el.querySelector('.tools');
  if (tools) tools.innerHTML = chatToolNames({tools: m.tools})
    .map((t) => `<span class="badge">${esc(t)}</span>`).join('');
  const err = el.querySelector('.error-text');
  if (err) {
    err.hidden = !m.error;
    err.textContent = m.error || '';
  }
  if (box && m.streaming && stick) box.scrollTop = box.scrollHeight;
}

function makeChatMessage(m) {
  const box = $('chat-messages');
  const empty = $('chat-empty');
  if (empty) empty.remove();
  const el = document.createElement('div');
  el.className = `msg chat-msg ${m.role}`;
  if (m.role === 'assistant') {
    el.innerHTML = `<div class="head"><span class="role">assistant</span>
      <span class="model mono"></span><span class="note hint"></span></div>
      <details class="think" hidden><summary>thinking</summary><pre class="log"></pre></details>
      <div class="text"></div>
      <div class="tools"></div>
      <div class="error-text" hidden></div>`;
  } else {
    el.innerHTML = `<div class="head"><span class="role">user</span><span class="note hint"></span></div>
      <div class="text"></div>`;
  }
  m._el = el;
  box.appendChild(el);
  updateChatMessage(m);
  box.scrollTop = box.scrollHeight;
}

function setChatModelSelect(model) {
  const sel = $('chat-model');
  if (!sel) return;
  const ids = chatState.models || [];
  let chosen = model || chatState.model || 'orchestrator';
  if (ids.length && !ids.includes(chosen)) {
    chosen = ids.includes('orchestrator') ? 'orchestrator' : ids[0];
  }
  if ([...sel.options].some((o) => o.value === chosen)) sel.value = chosen;
  chatState.model = sel.value || chosen;
}

async function fetchChatModels() {
  const sel = $('chat-model');
  if (!sel) return;
  let ids = [];
  let err = null;
  try {
    const d = await fetchJSON('/v1/models');
    ids = (d?.data || []).map((x) => x?.id).filter(Boolean);
  } catch (e) { err = e; }
  if (!ids.length) {
    try {
      const st = await fetchJSON('/status');
      ids = Object.keys(st?.models || {});
    } catch (e) { if (!err) err = e; }
  }
  if (!ids.length) {
    setChatStatus('falha ao listar modelos: ' + (err?.message || 'lista vazia'), 'err');
    return;
  }
  chatState.models = ids;
  const current = chatState.model || sel.value || 'orchestrator';
  sel.innerHTML = ids.map((id) => `<option value="${esc(id)}">${esc(id)}</option>`).join('');
  setChatModelSelect(current);
  chatState.loaded = true;
  if (!chatState.busy) setChatStatus('pronto', 'off');
}

function updateChatHeader() {
  const title = $('chat-title');
  const meta = $('chat-meta');
  if (!title || !meta) return;
  const c = chatState.chat;
  title.textContent = c?.title || 'Conversa';
  if (!c) {
    meta.textContent = 'novo chat · sessoes persistidas em orq.db';
    return;
  }
  const count = c.message_count ?? chatState.messages.length;
  meta.textContent = `${c.model || 'sem modelo'} · atualizado ${fmtDateTime(c.updated_ts)} · ${count} msg`;
}

function renderChatMessages() {
  const box = $('chat-messages');
  if (!box) return;
  box.innerHTML = chatState.messages.length ? '' : CHAT_EMPTY;
  for (const m of chatState.messages) makeChatMessage(m);
  box.scrollTop = box.scrollHeight;
}

function renderChatList() {
  const list = $('chat-list');
  if (!list) return;
  const count = $('chat-count');
  if (count) count.textContent = chatState.chats.length ? `${chatState.chats.length}` : '';
  list.innerHTML = chatState.chats.map((c) => {
    const title = c.title || 'Novo chat';
    return `<div class="chat-item ${c.id === chatState.chatId ? 'active' : ''}" data-id="${esc(c.id)}">
      <div class="body">
        <div class="t" title="${esc(title)}">${esc(title)}</div>
        <div class="m"><span>${fmtDateTime(c.updated_ts)}</span>
          <span class="model">${esc(c.model || '—')}</span>
          <span>${fmtNum(c.message_count || 0)} msg</span></div>
      </div>
      <div class="chat-item-actions">
        <button data-act="rename" title="renomear" aria-label="renomear"><svg class="ic" viewBox="0 0 12 12" aria-hidden="true"><path d="M2 10l.6-2.4L8 2.2 9.8 4 4.4 9.4z"/></svg></button>
        <button data-act="delete" title="apagar" aria-label="apagar">${ICON_X}</button>
      </div>
    </div>`;
  }).join('') || '<div class="note">nenhum chat ainda</div>';
}

function syncActiveChatFromList() {
  if (!chatState.chatId) return;
  const found = chatState.chats.find((c) => c.id === chatState.chatId);
  if (found) {
    chatState.chat = found;
    updateChatHeader();
  }
}

async function fetchChats(silent = false) {
  try {
    const d = await fetchJSON('/api/chats?limit=100');
    chatState.chats = d.chats || [];
    renderChatList();
    syncActiveChatFromList();
  } catch (e) {
    if (!silent) toast('falha ao listar chats: ' + e.message, 'error');
  }
}

function abortChatForNavigation() {
  const controller = chatState.controller;
  chatState.controller = null;
  if (controller) {
    try { controller.abort(); } catch { /* ja encerrado */ }
  }
  chatState.gen += 1;
  chatState.busy = false;
  updateChatButtons();
}

function resetChatView({url = false} = {}) {
  abortChatForNavigation();
  chatState.chatId = null;
  chatState.chat = null;
  chatState.messages = [];
  renderChatMessages();
  updateChatHeader();
  renderChatList();
  if (url) chatSetUrl(null);
  setChatStatus('pronto', 'off');
}

async function loadChat(chatId, opts = {}) {
  if (!chatId) return;
  abortChatForNavigation();
  const gen = chatState.gen;
  try {
    const d = await fetchJSON(`/api/chats/${encodeURIComponent(chatId)}`);
    if (gen !== chatState.gen) return;
    chatState.chatId = d.chat.id;
    chatState.chat = d.chat;
    chatState.messages = (d.messages || []).map(normalizeChatMessage);
    setChatModelSelect(d.chat.model);
    renderChatMessages();
    renderChatList();
    updateChatHeader();
    if (!opts.keepUrl) chatSetUrl(chatState.chatId);
    setChatStatus('pronto', 'off');
    $('chat-input').focus();
  } catch (e) {
    if (gen !== chatState.gen) return;
    const msg = String(e?.message || e);
    if (msg.startsWith('404')) {
      toast('chat nao encontrado', 'error');
      resetChatView({url: true});
      fetchChats(true);
    } else {
      toast('falha ao abrir chat: ' + msg, 'error');
    }
  }
}

async function chatNew() {
  abortChatForNavigation();
  const gen = chatState.gen;
  const model = $('chat-model').value || chatState.model || 'orchestrator';
  try {
    const d = await fetchJSON('/api/chats', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({model}),
    });
    if (gen !== chatState.gen) { fetchChats(true); return; }
    chatState.chatId = d.chat.id;
    chatState.chat = d.chat;
    chatState.messages = [];
    setChatModelSelect(d.chat.model || model);
    renderChatMessages();
    updateChatHeader();
    chatSetUrl(chatState.chatId);
    await fetchChats(true);
    renderChatList();
    setChatStatus('pronto', 'off');
    $('chat-input').focus();
  } catch (e) {
    if (gen === chatState.gen) toast('falha ao criar chat: ' + e.message, 'error');
  }
}

function chatById(chatId) {
  return chatState.chats.find((c) => c.id === chatId)
    || (chatState.chatId === chatId ? chatState.chat : null);
}

async function renameChat(chatId) {
  const chat = chatById(chatId);
  if (!chat) return;
  const next = prompt('Novo titulo do chat:', chat.title || 'Novo chat');
  if (next === null) return;
  const title = next.trim();
  if (!title) { toast('o titulo nao pode ficar vazio', 'error'); return; }
  if (title === chat.title) return;
  try {
    const d = await fetchJSON(`/api/chats/${encodeURIComponent(chatId)}`, {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({title}),
    });
    if (chatState.chatId === chatId) {
      chatState.chat = d.chat;
      updateChatHeader();
    }
    await fetchChats(true);
    renderChatList();
    toast('chat renomeado', 'ok');
  } catch (e) {
    toast('falha ao renomear: ' + e.message, 'error');
  }
}

async function deleteChat(chatId) {
  const chat = chatById(chatId);
  if (!chat) return;
  if (!confirm(`Apagar o chat "${chat.title || 'Novo chat'}"? As mensagens nao podem ser recuperadas.`)) return;
  try {
    await fetchJSON(`/api/chats/${encodeURIComponent(chatId)}`, {method: 'DELETE'});
    if (chatState.chatId === chatId) resetChatView({url: true});
    await fetchChats(true);
    toast('chat apagado', 'ok');
  } catch (e) {
    toast('falha ao apagar: ' + e.message, 'error');
  }
}

async function ensureChat(model) {
  if (chatState.chatId) return chatState.chatId;
  const d = await fetchJSON('/api/chats', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({model}),
  });
  chatState.chatId = d.chat.id;
  chatState.chat = d.chat;
  chatSetUrl(chatState.chatId);
  await fetchChats(true);
  updateChatHeader();
  return chatState.chatId;
}

async function syncChatModel(chatId, model) {
  if (!chatId || !model) return;
  if (chatState.chat && chatState.chat.id === chatId && chatState.chat.model === model) return;
  try {
    const d = await fetchJSON(`/api/chats/${encodeURIComponent(chatId)}`, {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({model}),
    });
    if (chatState.chatId === chatId) chatState.chat = d.chat;
    const item = chatState.chats.find((c) => c.id === chatId);
    if (item) item.model = d.chat.model;
    renderChatList();
    updateChatHeader();
  } catch (e) {
    toast('falha ao salvar o modelo do chat: ' + e.message, 'error');
  }
}

async function saveChatMessage(chatId, m) {
  return fetchJSON(`/api/chats/${encodeURIComponent(chatId)}/messages`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      role: m.role,
      content: m.content || '',
      model: m.model || null,
      ts: m.ts,
      reasoning: m.reasoning || null,
      tool_calls: (m.tools && m.tools.length) ? m.tools : null,
      tokens: m.tokens || null,
      error: m.error || null,
    }),
  });
}

function chatHandleData(data, m) {
  if (data === '[DONE]') return true;
  let obj;
  try { obj = JSON.parse(data); }
  catch { throw new Error('JSON invalido no SSE: ' + data.slice(0, 200)); }
  if (obj && obj.error) {
    m.error = chatErrorText(obj.error);
    return false;
  }
  if (obj?.usage && typeof obj.usage === 'object') m.tokens = obj.usage;
  const choice = (obj?.choices || [])[0];
  if (!choice) return false;
  const delta = choice.delta || choice.message || {};
  if (typeof delta.content === 'string' && delta.content) m.content += delta.content;
  else if (Array.isArray(delta.content)) {
    for (const part of delta.content) {
      if (part && typeof part.text === 'string') m.content += part.text;
    }
  }
  const reasoning = delta.reasoning_content ?? delta.reasoning;
  if (typeof reasoning === 'string' && reasoning) m.reasoning += reasoning;
  for (const tc of delta.tool_calls || []) {
    const name = tc?.function?.name;
    if (name && !m.tools.includes(name)) m.tools.push(name);
  }
  if (choice.finish_reason) m.finish = choice.finish_reason;
  return false;
}

async function readChatSSE(resp, m, model) {
  if (!resp.body) throw new Error('streaming indisponivel neste navegador');
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = '';
  let dataLines = [];
  let done = false;

  const dispatch = () => {
    if (!dataLines.length) return;
    const data = dataLines.join('\n');
    dataLines = [];
    if (!data) return;
    if (data === '[DONE]') { done = true; return; }
    const hadContent = m.content.length;
    const hadReasoning = m.reasoning.length;
    const hadTools = m.tools.length;
    chatHandleData(data, m);
    if (!hadContent && m.content.length) setChatStatus(`gerando · ${model}`, 'warn');
    else if (!hadReasoning && m.reasoning.length && !m.content) setChatStatus(`pensando · ${model}`, 'warn');
    if (m.tools.length > hadTools) setChatStatus('tool call: ' + m.tools[m.tools.length - 1], 'warn');
    if (m.error) setChatStatus('erro: ' + m.error, 'err');
    updateChatMessage(m);
  };

  const feedLine = (raw) => {
    let line = raw;
    if (line.endsWith('\r')) line = line.slice(0, -1);
    if (line.charCodeAt(0) === 0xfeff) line = line.slice(1);
    if (!line) { dispatch(); return; }
    if (line.startsWith(':')) {
      const note = line.slice(1).trim();
      if (note) setChatStatus(note, 'warn');
      return;
    }
    if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''));
      return;
    }
    // event:, id:, retry: sao ignorados; o scheduler so usa `data:` e comentarios.
  };

  while (!done) {
    const {value, done: eof} = await reader.read();
    if (eof) break;
    buf += decoder.decode(value, {stream: true});
    let idx;
    while (!done && (idx = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, idx);
      buf = buf.slice(idx + 1);
      feedLine(line);
    }
  }
  if (!done && buf) feedLine(buf);
  if (!done) dispatch();
  if (done) {
    try { await reader.cancel(); } catch { /* stream ja fechado */ }
  }
}

async function chatSend() {
  if (chatState.busy) return;
  const input = $('chat-input');
  const text = input.value.trim();
  if (!text) return;
  const model = $('chat-model').value || chatState.model;
  if (!model) { toast('escolha um modelo', 'error'); return; }
  let maxTokens = Number($('chat-max-tokens').value);
  if (!Number.isFinite(maxTokens) || maxTokens < 1) maxTokens = 4096;
  maxTokens = Math.min(Math.round(maxTokens), 32768);
  $('chat-max-tokens').value = String(maxTokens);
  chatState.model = model;
  rememberChatModel();

  const gen = ++chatState.gen;
  chatState.busy = true;
  updateChatButtons();
  setChatStatus(`salvando · ${model}`, 'warn');

  let chatId = null;
  try {
    chatId = await ensureChat(model);
    if (gen !== chatState.gen) return;
    await syncChatModel(chatId, model);
    if (gen !== chatState.gen) return;
  } catch (e) {
    if (gen === chatState.gen) {
      chatState.busy = false;
      updateChatButtons();
      setChatStatus('erro: ' + e.message, 'err');
    }
    toast('falha ao criar o chat: ' + e.message, 'error');
    return;
  }

  const userMsg = {role: 'user', content: text, model, ts: Date.now() / 1000};
  chatState.messages.push(userMsg);
  makeChatMessage(userMsg);
  input.value = '';
  input.focus();
  setChatStatus(`enviando · ${model}`, 'warn');

  try {
    await saveChatMessage(chatId, userMsg);
    if (gen === chatState.gen) await fetchChats(true);
  } catch (e) {
    toast('falha ao salvar a mensagem: ' + e.message, 'error');
  }
  if (gen !== chatState.gen) return;

  const payload = chatState.messages
    .filter((m) => (m.role === 'user' || m.role === 'assistant') && m.content && !m.error)
    .map((m) => ({role: m.role, content: m.content}));

  const assistant = {
    role: 'assistant', content: '', reasoning: '', tools: [], tokens: null,
    model, ts: Date.now() / 1000, streaming: true,
  };
  chatState.messages.push(assistant);
  makeChatMessage(assistant);

  const controller = new AbortController();
  chatState.controller = controller;
  updateChatButtons();

  try {
    const resp = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'Accept': 'text/event-stream'},
      body: JSON.stringify({model, messages: payload, stream: true, max_tokens: maxTokens}),
      signal: controller.signal,
      cache: 'no-store',
    });
    if (gen !== chatState.gen) return;
    if (!resp.ok) {
      const detail = await resp.text().catch(() => '');
      throw new Error(chatHttpError(resp.status, detail));
    }
    const ctype = (resp.headers.get('content-type') || '').toLowerCase();
    if (ctype.includes('text/event-stream')) {
      await readChatSSE(resp, assistant, model);
    } else {
      // Alguns backends ignoram stream=true e devolvem JSON; aceita os dois formatos.
      const raw = await resp.text();
      let obj = null;
      try { obj = JSON.parse(raw); } catch { /* trato abaixo */ }
      if (obj?.error) throw new Error(chatErrorText(obj.error));
      if (obj?.usage && typeof obj.usage === 'object') assistant.tokens = obj.usage;
      const msgObj = obj?.choices?.[0]?.message || {};
      if (typeof msgObj.content === 'string') assistant.content = msgObj.content;
      const reasoning = msgObj.reasoning_content ?? msgObj.reasoning;
      if (typeof reasoning === 'string') assistant.reasoning = reasoning;
      for (const tc of msgObj.tool_calls || []) {
        const name = tc?.function?.name;
        if (name && !assistant.tools.includes(name)) assistant.tools.push(name);
      }
      if (!assistant.content && !assistant.reasoning && !assistant.tools.length) {
        throw new Error('resposta sem conteudo (content-type ' + (ctype || '?') + ')');
      }
    }
    if (gen !== chatState.gen) return;
    assistant.streaming = false;
    if (assistant.error) setChatStatus('erro: ' + assistant.error, 'err');
    else if (!assistant.content && !assistant.reasoning && !assistant.tools.length) {
      assistant.error = 'o modelo nao devolveu conteudo';
      setChatStatus('vazio', 'err');
    } else {
      setChatStatus(`pronto · ${model}`, 'ok');
    }
    updateChatMessage(assistant);
  } catch (e) {
    assistant.streaming = false;
    if (e && e.name === 'AbortError') {
      assistant.aborted = true;
      if (gen === chatState.gen) setChatStatus('parado', 'warn');
    } else {
      assistant.error = (e && e.message) ? e.message : String(e);
      if (gen === chatState.gen) setChatStatus('erro: ' + assistant.error, 'err');
    }
    if (gen === chatState.gen) updateChatMessage(assistant);
  } finally {
    assistant.streaming = false;
    if (gen === chatState.gen) {
      chatState.busy = false;
      chatState.controller = null;
      updateChatButtons();
    }
    const error = assistant.aborted ? CHAT_ABORT_MARKER : (assistant.error || null);
    try {
      await saveChatMessage(chatId, {
        role: 'assistant', content: assistant.content || '', model,
        ts: assistant.ts, reasoning: assistant.reasoning || null,
        tools: assistant.tools, tokens: assistant.tokens, error,
      });
      await fetchChats(true);
    } catch (e) {
      if (gen === chatState.gen) toast('falha ao salvar a resposta: ' + e.message, 'error');
    }
  }
}

function chatStop() {
  if (!chatState.busy) return;
  setChatStatus('parando…', 'warn');
  if (chatState.controller) {
    chatState.controller.abort();
  } else {
    // ainda salvando/criando antes do streaming: cancela o envio
    chatState.gen += 1;
    chatState.busy = false;
    updateChatButtons();
    setChatStatus('parado', 'warn');
  }
}

function chatClear() {
  resetChatView({url: true});
  $('chat-input').focus();
}

async function initChatTab() {
  await fetchChatModels();
  await fetchChats(true);
  if (!chatState.initialized) {
    chatState.initialized = true;
    const deep = new URLSearchParams(location.search).get('chat');
    if (deep) await loadChat(deep);
  }
  updateChatHeader();
  renderChatList();
}


// ------------------------------------------------------------------ abas e inicialização
const tabFetchers = {
  live: async () => { await fetchLive(); await fetchSamples(); await fetchCache(); fetchHeat(); fetchWeek(); },
  persistent: async () => { await fetchLive(); },
  chat: initChatTab,
  metrics: fetchSummary,
  consultants: fetchConsultants,
  params: fetchModelParams,
  logs: fetchLogs,
  controls: fetchStatus,
};

function activateTab(name) {
  document.querySelectorAll('#tabs button').forEach((b) => {
    const on = b.dataset.tab === name;
    b.classList.toggle('active', on);
    if (on) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  });
  document.querySelectorAll('.tab').forEach((t) => t.classList.toggle('active', t.id === `tab-${name}`));
  hideTip();
  if (state.logTimer) { clearInterval(state.logTimer); state.logTimer = null; }
  const fn = tabFetchers[name];
  if (fn) fn().catch((e) => toast(e.message, 'error'));
  if (name === 'chat' && $('chat-input')) $('chat-input').focus();
  if (name === 'logs' && $('log-auto').checked) {
    state.logTimer = setInterval(fetchLogs, 5000);
  }
}

function heatFocusTip(el) {
  const r = el.getBoundingClientRect();
  showTip(heatTip(el), r.right, r.bottom);
}

function wireCharts() {
  const heat = $('heat');
  heat.addEventListener('pointermove', (ev) => {
    const c = ev.target.closest('.hc');
    if (!c) { hideTip(); return; }
    showTip(heatTip(c), ev.clientX, ev.clientY);
  });
  heat.addEventListener('pointerleave', hideTip);
  heat.addEventListener('focusin', (ev) => {
    const c = ev.target.closest('.hc');
    if (c) heatFocusTip(c);
  });
  heat.addEventListener('focusout', hideTip);
  heat.addEventListener('keydown', (ev) => {
    const c = ev.target.closest('.hc');
    if (!c) return;
    const d = {ArrowLeft: [0, -1], ArrowRight: [0, 1], ArrowUp: [-1, 0], ArrowDown: [1, 0]}[ev.key];
    if (!d) { if (ev.key === 'Escape') hideTip(); return; }
    ev.preventDefault();
    const r = Number(c.dataset.r) + d[0], col = Number(c.dataset.c) + d[1];
    const next = heat.querySelector(`.hc[data-r="${r}"][data-c="${col}"]`);
    if (!next) return;
    c.tabIndex = -1;
    next.tabIndex = 0;
    next.focus();
  });

  const reqs = $('requests-table');
  reqs.addEventListener('pointermove', (ev) => {
    const tr = ev.target.closest('tbody tr[data-i]');
    if (!tr || !ev.target.closest('td.dur')) { hideTip(); return; }
    const r = (state.reqRows || [])[Number(tr.dataset.i)];
    if (r) showTip(requestTip(r), ev.clientX, ev.clientY);
  });
  reqs.addEventListener('pointerleave', hideTip);

  $('req-more').addEventListener('click', () => {
    state.reqAll = !state.reqAll;
    renderRequests(state.reqRows);
  });

  const gpu = $('gpu-strips');
  gpu.addEventListener('pointermove', gpuHover);
  gpu.addEventListener('pointerleave', gpuLeave);

  const sc = $('scatter');
  sc.addEventListener('pointermove', (ev) => plotHover(ev, scatterTip));
  sc.addEventListener('pointerleave', plotLeave);
  $('swaps-plot').addEventListener('pointermove', (ev) => plotHover(ev, swapTip, true));
  $('swaps-plot').addEventListener('pointerleave', plotLeave);
  $('scatter-twin').addEventListener('toggle', fillScatterTwin);

  let rz = null;
  window.addEventListener('resize', () => {
    clearTimeout(rz);
    rz = setTimeout(() => {
      if ($('tab-metrics').classList.contains('active') && state.summary) { renderScatter(); renderSwaps(state.summary); }
      if (!isLiveVisible()) return;
      renderGpu();
      if (state.live) renderCache(state.live);
    }, 150);
  });
  document.addEventListener('keydown', (ev) => { if (ev.key === 'Escape') hideTip(); });
}

function init() {
  document.querySelectorAll('#tabs button').forEach((b) => {
    b.addEventListener('click', () => activateTab(b.dataset.tab));
  });
  document.querySelectorAll('#windows button').forEach((b) => {
    b.setAttribute('aria-pressed', b.classList.contains('active') ? 'true' : 'false');
    b.addEventListener('click', () => {
      state.window = b.dataset.window;
      document.querySelectorAll('#windows button').forEach((x) => {
        x.classList.toggle('active', x === b);
        x.setAttribute('aria-pressed', x === b ? 'true' : 'false');
      });
      fetchSummary();
    });
  });
  const showSection = (sec) => {
    document.querySelectorAll('#tab-metrics .msec').forEach((el) => { el.hidden = el.dataset.sec !== sec; });
    document.querySelectorAll('#msections button').forEach((b) => {
      const on = b.dataset.sec === sec;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    try { localStorage.setItem('orq.metrics.section', sec); } catch (e) { /* sem storage: tudo bem */ }
    if (sec === 'overview' && state.summary) { renderScatter(); renderSwaps(state.summary); }   // svg escondido mede 0 de largura
  };
  $('msections').addEventListener('click', (ev) => {
    const b = ev.target.closest('button[data-sec]');
    if (b) showSection(b.dataset.sec);
  });
  let savedSec = 'overview';
  try { savedSec = localStorage.getItem('orq.metrics.section') || 'overview'; } catch (e) { /* ok */ }
  showSection(['overview', 'cost', 'capacity'].includes(savedSec) ? savedSec : 'overview');
  $('families').addEventListener('click', (ev) => {
    const b = ev.target.closest('button[data-family]');
    if (!b) return;
    state.family = b.dataset.family;
    fetchSummary();
  });
  $('params-apply').addEventListener('click', applyModelParams);
  $('params-reset').addEventListener('click', resetModelParams);
  $('params-table').addEventListener('input', updateModelParamsDirty);
  $('params-table').addEventListener('change', updateModelParamsDirty);
  $('params-table').addEventListener('click', (e) => {
    const button = e.target.closest('[data-ctx-step]');
    if (!button) return;
    e.preventDefault();
    stepModelParamCtx(button, e.shiftKey);
  });
  $('log-refresh').addEventListener('click', fetchLogs);
  $('log-source').addEventListener('change', fetchLogs);
  $('log-auto').addEventListener('change', () => {
    if (state.logTimer) { clearInterval(state.logTimer); state.logTimer = null; }
    if ($('log-auto').checked) state.logTimer = setInterval(fetchLogs, 5000);
  });
  try {
    const saved = localStorage.getItem('orq.chat.model');
    if (saved) chatState.model = saved;
  } catch { /* modo privado */ }
  $('chat-send').addEventListener('click', chatSend);
  $('chat-stop').addEventListener('click', chatStop);
  $('chat-clear').addEventListener('click', chatClear);
  $('chat-new').addEventListener('click', chatNew);
  $('chat-list').addEventListener('click', (ev) => {
    const item = ev.target.closest('.chat-item');
    if (!item) return;
    const id = item.dataset.id;
    const btn = ev.target.closest('button[data-act]');
    if (btn) {
      ev.stopPropagation();
      if (btn.dataset.act === 'rename') renameChat(id);
      else if (btn.dataset.act === 'delete') deleteChat(id);
      return;
    }
    loadChat(id);
  });
  $('chat-model').addEventListener('change', () => {
    chatState.model = $('chat-model').value;
    rememberChatModel();
    if (chatState.chatId) syncChatModel(chatState.chatId, chatState.model);
  });
  $('chat-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      chatSend();
    }
  });
  updateChatButtons();
  const stopBtn = document.createElement('button');
  stopBtn.className = 'btn danger';
  stopBtn.textContent = 'Descarregar modelo';
  stopBtn.addEventListener('click', stopAll);
  $('danger-zone').appendChild(stopBtn);
  $('lease-take').addEventListener('click', leaseTake);
  $('lease-release').addEventListener('click', leaseRelease);
  wireCharts();

  const params = new URLSearchParams(location.search);
  state.nosse = params.has('nosse');
  const startTab = params.get('tab');
  if (startTab) {
    const btn = document.querySelector(`#tabs button[data-tab="${startTab}"]`);
    if (btn) activateTab(startTab);
  }
  if (params.get('chat') && !startTab) activateTab('chat');
  fetchLive().then(fetchSamples);
  fetchCache();
  fetchTimeline();
  fetchHeat();
  fetchWeek();
  setInterval(() => { if (isLiveVisible()) fetchHeat(); }, 60000);
  setInterval(() => { if (isLiveVisible()) fetchWeek(); }, 300000);
  setInterval(() => { if (isLiveVisible()) fetchCache(); }, 30000);
  setInterval(() => {
    const onPersistent = $('tab-persistent') && $('tab-persistent').classList.contains('active');
    if (!isLiveVisible() && !onPersistent) return;
    const now = Date.now() / 1000;
    document.querySelectorAll('.pr-remaining[data-active="1"]').forEach((el) => {
      const deadline = Number(el.dataset.deadline);
      if (!Number.isFinite(deadline) || !deadline) return;
      const duration = Number(el.dataset.duration) || 0;
      const rem = prRem({ state: 'active', deadline_ts: deadline, duration_s: duration }, now);
      el.textContent = rem.text;
      el.classList.toggle('over', rem.cls.includes('over'));
      el.classList.toggle('low', rem.cls.includes('low'));
    });
  }, 1000);
  if (state.nosse) {
    const el = $('conn');
    el.textContent = 'estático';
    el.className = 'conn off';
    return;
  }
  try {
    const es = new EventSource('/api/stream');
    es.addEventListener('snapshot', (e) => {
      try { state.live = JSON.parse(e.data); updateLive(); setConn(true); }
      catch { setConn(false); }
    });
    es.onerror = () => setConn(false);
  } catch { setConn(false); }
  setInterval(() => { if (!state.sseOk) fetchLive(); }, 3000);
}

// Botões do park (IK2_PARK): excluir o cache de uma vaga, deixá-la em standby no disco, liberar uma vaga
document.addEventListener('click', async (ev) => {
  const btn = ev.target.closest && ev.target.closest('[data-park-op]');
  if (!btn || btn.disabled) return;
  const op = btn.dataset.parkOp;
  const slot = btn.dataset.slot !== undefined ? Number(btn.dataset.slot) : undefined;
  if (op === 'drop' && !window.confirm(`Excluir o cache da vaga ${slot}${btn.dataset.label ? ' (' + btn.dataset.label + ')' : ''}? ` +
      'A próxima requisição dessa sessão vai ler a conversa inteira de novo.')) return;
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = '…';
  try {
    const resp = await fetch(`/api/park/${op}`, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                  body: JSON.stringify(slot === undefined ? {} : {slot})});
    const body = await resp.json().catch(() => ({}));
    const what = body.label || label;
    const text = body.text || (body.error && body.error.message) || `HTTP ${resp.status}`;
    if (resp.ok && body.ok !== false) toast(`${what}: ${text}${body.slot >= 0 ? ` (vaga ${body.slot})` : ''}`, 'ok');
    else toast(`${what}: ${text}`, 'error');
    await fetchLive();
  } catch (e) {
    toast('Falha: ' + e.message, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
});

document.addEventListener('DOMContentLoaded', init);
