'use strict';

/* ------------------------------------------------------------------ *
 *  Helpers and state
 * ------------------------------------------------------------------ */

const $ = (s, root = document) => root.querySelector(s);
const all = (s, root = document) => Array.from(root.querySelectorAll(s));
const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const state = {
  user: 'alice',
  generation: 0,
  quote: null,
  price: null,
  priceState: 'loading',   // loading | ready | error
  priceDown: false,
  ledger: null,
  ledgerState: 'loading',  // loading | ready | error
  chatBusy: false,
  chatFirstMessage: true,
  sipReview: null,
  demoDate: null,
};

function uuid() {
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
    const r = Math.random() * 16 | 0;
    return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
  });
}

function makeEl(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function setStatus(node, message, kind) {
  if (!node) return;
  node.textContent = message || '';
  node.className = 'status' + (kind ? ' ' + kind : '');
}

function setBusy(btn, busy, busyLabel) {
  if (!btn) return;
  if (busy) {
    if (btn.dataset.busy === '1') return;
    btn.dataset.busy = '1';
    btn.dataset.label = btn.textContent;
    btn.disabled = true;
    if (busyLabel) btn.textContent = busyLabel;
  } else {
    if (btn.dataset.busy === '1') {
      delete btn.dataset.busy;
      if (btn.dataset.label) {
        btn.textContent = btn.dataset.label;
        delete btn.dataset.label;
      }
    }
    btn.disabled = false;
  }
}

function formatDateTime(value) {
  if (!value) return '—';
  if (value.includes('T')) {
    const parts = value.split('T');
    const hm = (parts[1] || '').slice(0, 5);
    return parts[0] + (hm ? ' ' + hm + ' UTC' : '');
  }
  return value;
}

async function api(path, options = {}) {
  const opts = { ...options };
  opts.headers = { ...(opts.headers || {}) };
  if (opts.body !== undefined && typeof opts.body !== 'string') {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(opts.body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch (err) {
    throw new Error('Network error — could not reach the server.');
  }
  const text = await res.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch (err) { data = null; }
  }
  if (!res.ok) {
    let detail = null;
    if (data && typeof data.detail === 'string') detail = data.detail;
    else if (data && Array.isArray(data.detail)) {
      detail = data.detail.map(d => (d && d.msg) ? d.msg : String(d)).join('; ');
    }
    if (!detail) {
      detail = res.status === 503
        ? 'Service unavailable (the price source may be down).'
        : 'Request failed (HTTP ' + res.status + ').';
    }
    throw new Error(detail);
  }
  return data;
}

/* ------------------------------------------------------------------ *
 *  Penny — use /static/penny/<pose>.png if present, else drawn SVG
 * ------------------------------------------------------------------ */

let fur = '';
for (let r = 0; r < 4; r++) {
  for (let i = 0; i < 60; i++) {
    const a = (i + r / 2) * Math.PI / 30;
    const d = 76 - r * 9;
    fur += `<circle cx="${100 + Math.cos(a) * d}" cy="${100 + Math.sin(a) * d * .95}" r="${7 + (i % 3)}" fill="${['#E97842', '#F5A05B', '#F7AA69', '#FAB67A'][r]}"/>`;
  }
}
const drawnPenny = `<svg viewBox="0 0 200 200" role="img" aria-label="Penny"><g fill="#E97842"><ellipse cx="72" cy="180" rx="22" ry="12"/><ellipse cx="128" cy="180" rx="22" ry="12"/><ellipse cx="22" cy="122" rx="13" ry="24" transform="rotate(35 22 122)"/><ellipse cx="180" cy="88" rx="13" ry="28" transform="rotate(35 180 88)"/></g>${fur}<circle cx="100" cy="100" r="50" fill="#FFC08A"/><g class="eyes"><g class="pupil"><g fill="#1d1110"><circle cx="78" cy="95" r="14"/><circle cx="122" cy="95" r="14"/></g><g fill="#fff"><circle cx="83" cy="90" r="5"/><circle cx="127" cy="90" r="5"/><circle cx="74" cy="101" r="2"/><circle cx="118" cy="101" r="2"/></g></g></g><g fill="#E97842" opacity=".45"><circle cx="62" cy="115" r="8"/><circle cx="138" cy="115" r="8"/></g><path d="M90 116q10 10 20 0" fill="none" stroke="#1d1110" stroke-width="4" stroke-linecap="round"/></svg>`;

function mountPennies() {
  all('.penny').forEach(p => {
    if (p.dataset.mounted === '1') return;
    p.dataset.mounted = '1';
    p.innerHTML = drawnPenny;
    const img = new Image();
    img.alt = 'Penny';
    img.onload = () => { if (p.isConnected) p.replaceChildren(img); };
    img.onerror = () => {};
    const pose = p.dataset.pose || 'waving';
    img.src = '/static/penny/' + encodeURIComponent(pose) + '.png';
    p.addEventListener('click', () => {
      p.classList.remove('hop');
      void p.offsetWidth;
      p.classList.add('hop');
    });
  });
  if (reduceMotion) return;
  window.addEventListener('pointermove', e => {
    const x = e.clientX / innerWidth - 0.5;
    const y = e.clientY / innerHeight - 0.5;
    all('.penny').forEach(p => {
      p.style.transform = `rotateY(${x * 30}deg) rotateX(${-y * 18}deg)`;
    });
    all('.pupil').forEach(g => {
      g.setAttribute('transform', `translate(${x * 8} ${y * 6})`);
    });
  });
}

/* ------------------------------------------------------------------ *
 *  Opening film (kept from the design)
 * ------------------------------------------------------------------ */

let raf;
function initIntro() {
  const cv = $('#film');
  const introEl = $('#intro');
  if (!cv || !introEl) return;
  const c = cv.getContext('2d');
  let t0 = 0, W = 0, H = 0;

  const clamp = v => Math.max(0, Math.min(1, v));
  const ease = v => 1 - Math.pow(1 - clamp(v), 3);
  const dust = Array.from({ length: 420 }, (_, i) => ({ a: i * 2.4, d: .35 + Math.random() * .9, z: Math.random() }));

  function size() {
    const r = Math.min(devicePixelRatio, 2);
    W = innerWidth;
    H = innerHeight;
    cv.width = W * r;
    cv.height = H * r;
    c.setTransform(r, 0, 0, r, 0, 0);
  }

  function gold(x, R, l) {
    const g = c.createLinearGradient(-R + l * R, -R, R + l * R, R);
    ['#5a3408', '#c8892b', '#fff0b5', '#b97a1e', '#ffd77a', '#6b3f0c'].forEach((k, i) => g.addColorStop(i / 5, k));
    return g;
  }

  function coin(x, y, R, ang, t) {
    const k = Math.cos(ang), w = Math.max(Math.abs(k), .03), side = Math.sin(ang);
    const T = R * .16, l = Math.sin(t * 1.3) * .6;
    c.save();
    c.translate(x, y);
    c.shadowColor = '#ffb84755';
    c.shadowBlur = 60;
    for (let i = 0; i <= 28; i++) {
      c.beginPath();
      c.ellipse((i / 28 - .5) * T * side, 0, R * w, R, 0, 0, 7);
      c.fillStyle = i % 2 ? '#7a4a10' : '#d69a38';
      c.fill();
      c.shadowBlur = 0;
    }
    c.translate(.5 * T * side * (k < 0 ? -1 : 1), 0);
    c.scale(w, 1);
    c.beginPath(); c.arc(0, 0, R, 0, 7); c.fillStyle = gold(0, R, l); c.fill();
    c.lineWidth = R * .025; c.strokeStyle = '#fff1bd';
    [.93, .77].forEach(q => { c.beginPath(); c.arc(0, 0, R * q, 0, 7); c.stroke(); });
    for (let i = 0; i < 72; i++) {
      const a = i / 72 * 6.283;
      c.fillStyle = '#fff1bd';
      c.beginPath(); c.arc(Math.cos(a) * R * .85, Math.sin(a) * R * .85, R * .012, 0, 7); c.fill();
    }
    const emboss = draw => {
      [['#fff3c0', -2], ['#6e410c', 2], ['#a76c1c', 0]].forEach(([col, o]) => {
        c.save(); c.translate(o, o); c.fillStyle = c.strokeStyle = col; draw(); c.restore();
      });
    };
    c.textAlign = 'center';
    c.textBaseline = 'middle';
    if (k >= 0) {
      emboss(() => { c.font = `800 ${R * .95}px 'Baloo 2','Trebuchet MS',sans-serif`; c.fillText('₹', 0, R * .04); });
    } else {
      emboss(() => {
        c.lineWidth = R * .05; c.lineCap = 'round'; c.setLineDash([2, R * .07]);
        c.beginPath(); c.arc(0, 0, R * .55, 0, 7); c.stroke(); c.setLineDash([]);
        [-.2, .2].forEach(e => { c.beginPath(); c.arc(e * R, -R * .05, R * .1, 0, 7); c.fill(); });
        c.beginPath(); c.arc(0, R * .14, R * .13, .3, 2.84); c.stroke();
      });
    }
    c.restore();
  }

  function frame(now) {
    const t = (now - t0) / 1000;
    const cx = W / 2;
    const cy = H * (.5 - .2 * ease((t - 8) / 1.5));
    const R = Math.min(W, H) * (.23 - .09 * ease((t - 8) / 1.5));
    const bg = c.createRadialGradient(cx, cy, 0, cx, cy, Math.max(W, H) * .7);
    bg.addColorStop(0, '#3a2210');
    bg.addColorStop(1, '#0a0706');
    c.fillStyle = bg;
    c.fillRect(0, 0, W, H);
    dust.forEach(p => {
      const q = ease((t - p.z * .8) / 2.2);
      const d = (1 - q) * p.d * Math.max(W, H) * .6 + q * R * (1.15 + p.z * .9);
      const a = p.a + t * (.3 + p.z * .4) + (1 - q) * 4;
      c.globalAlpha = t < 2.6 ? .9 : .25 + p.z * .25;
      c.fillStyle = '#ffd27a';
      c.fillRect(cx + Math.cos(a) * d, cy + Math.sin(a) * d * .8, 1 + p.z * 2, 1 + p.z * 2);
    });
    c.globalAlpha = 1;
    const q = ease((t - 5.4) / 1.4);
    if (q > 0) {
      const f = Math.min(W * .2, H * .22);
      c.font = `800 ${f}px 'Baloo 2','Trebuchet MS',sans-serif`;
      c.textAlign = 'center';
      c.textBaseline = 'middle';
      c.fillStyle = gold(0, f * 3, Math.sin(t) * .5);
      c.save();
      c.translate(cx, cy);
      c.globalAlpha = q * (1 - ease((t - 8) / 1));
      c.fillText('SIMPLE', -(1 - q) * W, -f * .8);
      c.fillText('MONEY', (1 - q) * W, f * .8);
      c.restore();
    }
    const words = 'SMALL COINS  •  GOLDEN DAYS  •  ';
    const n = words.length;
    const show = ease((t - 2.4) / 1) * (1 - ease((t - 5.2) / .6));
    const ring = front => [...words].forEach((ch, i) => {
      const a = t * .55 - i / n * 6.283;
      const z = Math.sin(a);
      if ((z > 0) !== front) return;
      c.save();
      c.translate(cx + Math.cos(a) * R * 1.75, cy + z * R * .5 - Math.cos(a) * R * .25);
      c.scale((z > 0 ? 1 : -1) * Math.max(.15, Math.abs(z)), 1);
      c.globalAlpha = show * (front ? 1 : .3);
      c.font = `700 ${R * .2 * (1 + z * .3)}px Nunito,'Segoe UI',sans-serif`;
      c.textAlign = 'center';
      c.fillStyle = '#f8ead2';
      c.fillText(ch, 0, 0);
      c.restore();
    });
    ring(false);
    const drop = ease((t - 1.5) / 1.4);
    const spin = (1 - drop) * 12 + Math.max(0, t - 2.9) * .9 + ease((t - 7.4) / 1.4) * 12.566;
    if (drop > 0) {
      c.globalAlpha = drop;
      coin(cx, cy, R * (.3 + .7 * drop), spin, t);
      c.globalAlpha = 1;
    }
    ring(true);
    const flash = 1 - Math.abs(t - 8.2) / .35;
    if (flash > 0) {
      c.fillStyle = `rgba(255,226,160,${flash * .8})`;
      c.fillRect(0, 0, W, H);
    }
    if (t > 8.4) introEl.classList.add('meet');
    c.fillStyle = '#fff';
    c.globalAlpha = .06;
    for (let i = 0; i < 500; i++) c.fillRect(Math.random() * W, Math.random() * H, 1, 1);
    c.globalAlpha = 1;
    raf = requestAnimationFrame(frame);
  }

  function intro() {
    cancelAnimationFrame(raf);
    introEl.className = '';
    size();
    t0 = performance.now();
    raf = requestAnimationFrame(frame);
  }

  const leave = () => {
    introEl.classList.add('gone');
    setTimeout(() => cancelAnimationFrame(raf), 800);
  };

  window.addEventListener('resize', size);
  $('#skip').addEventListener('click', leave);
  $('#enter').addEventListener('click', leave);
  $('#replay').addEventListener('click', intro);
  if (reduceMotion) leave();
  else intro();
}

/* ------------------------------------------------------------------ *
 *  How it works board
 * ------------------------------------------------------------------ */

const BOARD_NODES = [
  [80, 90, 'You type',
    'You write in English or Hinglish — for example "1000 ka gold le lo". The backend accepts amounts from ₹10 to ₹50,000.'],
  [260, 90, 'Penny reads',
    'The LLM (or the rule-based fallback) only works out what you want and extracts details. It never sets prices or moves money.'],
  [450, 90, 'Quote',
    'Code calculates the 24K (99.9%) gold price, 3% GST and grams with exact Decimal maths — gold value is rounded to paise and grams down to 4 decimals.'],
  [640, 90, 'You confirm',
    'Nothing is bought and no SIP is created until you confirm. Chat asks for a clear "yes", and SIPs created from My SIPs are reviewed first.'],
  [820, 190, 'Ledger',
    'Purchases and completed SIP instalments are saved once and appear together in your ledger. Idempotency keys and a one-time quote check stop double charges.'],
  [450, 270, 'SIP schedule',
    'A SIP starting today runs its first instalment right on creation. The demo "Advance one day" button runs later due dates; a pending instalment retries until the price source is back.'],
];
const BOARD_EDGES = [[0, 1], [1, 2], [2, 3], [3, 4], [1, 5], [5, 4]];

function initBoard() {
  const svg = $('#board');
  if (!svg) return;
  const NS = 'http://www.w3.org/2000/svg';
  const mk = (tag, attrs) => {
    const node = document.createElementNS(NS, tag);
    Object.entries(attrs || {}).forEach(([k, v]) => node.setAttribute(k, String(v)));
    return node;
  };
  const pathFor = ([a, b]) => {
    const [x, y] = BOARD_NODES[a];
    const [u, v] = BOARD_NODES[b];
    const m = (x + u) / 2;
    return `M${x} ${y}C${m} ${y} ${m} ${v} ${u} ${v}`;
  };
  BOARD_EDGES.forEach((edge, i) => {
    svg.append(mk('path', { class: 'cable', d: pathFor(edge) }));
    svg.append(mk('path', { id: 'e' + i, d: pathFor(edge), fill: 'none' }));
  });
  BOARD_NODES.forEach((node, i) => {
    const g = mk('g', { class: 'node', tabindex: '0', role: 'button', 'data-i': i, 'aria-label': node[2] });
    g.append(mk('rect', { x: node[0] - 70, y: node[1] - 30, width: 140, height: 60, rx: 20 }));
    const text = mk('text', { x: node[0], y: node[1] + 6 });
    text.textContent = node[2];
    g.append(text);
    svg.append(g);
  });

  let step = 0;
  let timer = null;
  const showStep = i => {
    step = i;
    all('.node').forEach((g, j) => g.classList.toggle('on', i === j));
    BOARD_EDGES.forEach((edge, k) => {
      const p = document.getElementById('e' + k);
      if (p) p.setAttribute('class', edge[1] === i ? 'lit' : '');
    });
    $('#why').textContent = BOARD_NODES[i][3];
  };
  const stop = () => { if (timer) clearInterval(timer); timer = null; };
  all('.node').forEach(g => {
    const activate = () => { stop(); showStep(Number(g.dataset.i)); };
    g.addEventListener('click', activate);
    g.addEventListener('focus', activate);
    g.addEventListener('keydown', ev => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); activate(); }
    });
  });
  showStep(0);
  if (!reduceMotion) {
    timer = setInterval(() => showStep([1, 2, 3, 5, 4, 0][step]), 2200);
  }
}

/* ------------------------------------------------------------------ *
 *  Navigation
 * ------------------------------------------------------------------ */

function showScreen(name) {
  all('.screen').forEach(s => s.classList.toggle('on', s.id === name));
  all('nav button[data-s]').forEach(b => b.classList.toggle('on', b.dataset.s === name));
  if (name === 'chat') {
    const log = $('#log');
    if (log) log.scrollTop = log.scrollHeight;
  }
}

function initNav() {
  all('[data-s]').forEach(btn => {
    btn.addEventListener('click', ev => {
      ev.preventDefault();
      showScreen(btn.dataset.s);
    });
  });
}

/* ------------------------------------------------------------------ *
 *  Overview + price + ledger
 * ------------------------------------------------------------------ */

function renderOverview() {
  const gold = $('#ovGold');
  const invested = $('#ovInvested');
  const price = $('#ovPrice');
  if (!gold || !invested || !price) return;

  if (state.ledgerState === 'ready' && state.ledger) {
    gold.textContent = state.ledger.total_grams + ' g';
    invested.textContent = '₹' + state.ledger.total_amount_inr;
  } else if (state.ledgerState === 'error') {
    gold.textContent = 'Unavailable';
    invested.textContent = 'Unavailable';
  } else {
    gold.textContent = 'Loading…';
    invested.textContent = 'Loading…';
  }

  if (state.priceState === 'ready') {
    price.textContent = '₹' + state.price + '/g';
  } else if (state.priceState === 'error') {
    price.textContent = state.priceDown ? 'Unavailable — price source down' : 'Unavailable';
  } else {
    price.textContent = 'Loading…';
  }
}

async function loadPrice(genArg) {
  const gen = genArg === undefined ? state.generation : genArg;
  state.price = null;
  state.priceState = 'loading';
  renderOverview();
  try {
    const data = await api('/price');
    if (gen !== state.generation) return;
    state.price = data.price_per_gram;
    state.priceState = 'ready';
    state.priceDown = false;
  } catch (err) {
    if (gen !== state.generation) return;
    state.price = null;
    state.priceState = 'error';
    if (/price source/i.test(err.message)) state.priceDown = true;
  }
  renderOverview();
}

function renderLedger(data) {
  const box = $('#ledgerResult');
  if (!box) return;
  box.replaceChildren();
  if (!data.entries.length) {
    box.append(makeEl('p', 'empty', 'No gold activity yet. Buy gold or let a SIP instalment complete.'));
    return;
  }
  const table = makeEl('table');
  const thead = makeEl('thead');
  const headRow = makeEl('tr');
  ['Date', 'Type', 'Amount', 'Gold value', 'GST', 'Grams', 'Price — 24K (99.9%)'].forEach(h => {
    headRow.append(makeEl('th', '', h));
  });
  thead.append(headRow);
  table.append(thead);

  const tbody = makeEl('tbody');
  data.entries.forEach(entry => {
    const row = makeEl('tr');
    row.append(makeEl('td', '', formatDateTime(entry.purchased_at)));
    const kind = entry.kind === 'sip'
      ? ('SIP' + (entry.sip_id ? ' #' + entry.sip_id : ''))
      : 'One-time';
    row.append(makeEl('td', '', kind));
    row.append(makeEl('td', '', '₹' + entry.amount_inr));
    row.append(makeEl('td', '', '₹' + entry.gold_value_inr));
    row.append(makeEl('td', '', '₹' + entry.gst_inr));
    row.append(makeEl('td', '', entry.grams + ' g'));
    row.append(makeEl('td', '', '₹' + entry.price_per_gram + '/g'));
    tbody.append(row);
  });
  table.append(tbody);

  const tfoot = makeEl('tfoot');
  const footRow = makeEl('tr');
  const totalLabel = makeEl('td', '', 'Total');
  totalLabel.colSpan = 2;
  const totalAmount = makeEl('td', '', '₹' + data.total_amount_inr);
  const totalBlank = makeEl('td', '');
  totalBlank.colSpan = 2;
  const totalGrams = makeEl('td', '', data.total_grams + ' g');
  const totalBlank2 = makeEl('td', '');
  footRow.append(totalLabel, totalAmount, totalBlank, totalGrams, totalBlank2);
  tfoot.append(footRow);
  table.append(tfoot);
  box.append(table);
}

async function loadLedger(genArg) {
  const gen = genArg === undefined ? state.generation : genArg;
  state.ledger = null;
  state.ledgerState = 'loading';
  renderOverview();
  const refreshBtn = $('#ledgerRefresh');
  if (gen === state.generation) setBusy(refreshBtn, true, 'Loading…');
  setStatus($('#ledgerStatus'), 'Loading ledger…');
  const box = $('#ledgerResult');
  if (box) box.replaceChildren(makeEl('p', 'empty loading', 'Loading ledger…'));
  try {
    const data = await api('/ledger?user_id=' + encodeURIComponent(state.user));
    if (gen !== state.generation) return;
    state.ledger = data;
    state.ledgerState = 'ready';
    setStatus($('#ledgerStatus'), '');
    renderLedger(data);
  } catch (err) {
    if (gen !== state.generation) return;
    state.ledgerState = 'error';
    setStatus($('#ledgerStatus'), 'Could not load ledger: ' + err.message, 'err');
    if (box) box.replaceChildren(makeEl('p', 'empty', 'Ledger unavailable.'));
  } finally {
    if (gen === state.generation) setBusy(refreshBtn, false);
  }
  renderOverview();
}

/* ------------------------------------------------------------------ *
 *  Chat
 * ------------------------------------------------------------------ */

function renderPending(pending) {
  const node = $('#chatPending');
  if (!node) return;
  if (!pending) {
    node.textContent = 'No pending action.';
    node.className = 'muted';
    return;
  }
  let desc = pending.kind === 'sip' ? 'SIP' : 'Gold purchase';
  if (pending.amount) desc += ' ₹' + pending.amount;
  if (pending.frequency) desc += ' ' + pending.frequency;
  if (pending.start_date) desc += ' starting ' + pending.start_date;
  if (pending.status) desc += ' (' + String(pending.status).replace(/_/g, ' ') + ')';
  node.textContent = 'Pending action: ' + desc + '.';
  node.className = 'pending-note';
}

async function refreshPending(gen) {
  try {
    const data = await api('/chat/history?user_id=' + encodeURIComponent(state.user));
    if (gen !== state.generation) return;
    renderPending(data.pending);
  } catch (err) {
    /* pending indicator is best-effort; chat errors are shown separately */
  }
}

function clearChatDom() {
  const log = $('#log');
  if (log) log.replaceChildren(makeEl('p', 'empty loading', 'Loading chat history…'));
  const pending = $('#chatPending');
  if (pending) {
    pending.textContent = 'Loading pending action…';
    pending.className = 'muted';
  }
  setStatus($('#chatStatus'), '');
}

async function loadChatHistory(genArg) {
  const gen = genArg === undefined ? state.generation : genArg;
  const log = $('#log');
  if (!log) return;
  setStatus($('#chatStatus'), '');
  log.replaceChildren(makeEl('p', 'empty loading', 'Loading chat history…'));
  try {
    const data = await api('/chat/history?user_id=' + encodeURIComponent(state.user));
    if (gen !== state.generation) return;
    log.replaceChildren();
    if (!data.messages.length) {
      log.append(makeEl('p', 'empty', 'No messages yet. Ask Penny about gold prices, buying gold or SIPs.'));
    } else {
      data.messages.forEach(m => appendChatMessage(m.content, m.role === 'user' ? 'user' : 'assistant'));
    }
    state.chatFirstMessage = data.messages.length === 0;
    renderPending(data.pending);
    log.scrollTop = log.scrollHeight;
  } catch (err) {
    if (gen !== state.generation) return;
    log.replaceChildren(makeEl('p', 'empty', 'Chat history unavailable.'));
    setStatus($('#chatStatus'), 'Could not load chat history: ' + err.message, 'err');
    state.chatFirstMessage = true;
  }
}

function appendChatMessage(text, role) {
  const log = $('#log');
  if (!log) return null;
  const empty = log.querySelector('.empty');
  if (empty) empty.remove();
  const wrap = makeEl('div', 'msg ' + (role === 'user' ? 'me' : 'bot'));
  wrap.append(makeEl('span', 'msg-text', text));
  log.append(wrap);
  log.scrollTop = log.scrollHeight;
  return wrap;
}

async function prefillSipFromPending(gen) {
  try {
    const data = await api('/chat/history?user_id=' + encodeURIComponent(state.user));
    if (gen !== state.generation) return;
    const pending = data.pending;
    if (pending && pending.kind === 'sip') {
      if (pending.amount) $('#sipAmount').value = pending.amount;
      if (pending.frequency && ['daily', 'weekly', 'monthly'].includes(pending.frequency)) {
        $('#sipFreq').value = pending.frequency;
      }
      if (pending.start_date) $('#sipStart').value = pending.start_date;
      clearSipReview('');
      setStatus($('#sipStatus'), 'Loaded your pending SIP details — review and create it here.', 'ok');
    } else if (pending && pending.kind === 'buy') {
      clearSipReview('');
      setStatus($('#sipStatus'), 'Finish your pending gold purchase in Chat, or create a new SIP here.', 'ok');
    }
  } catch (err) {
    /* prefill is best-effort */
  }
}

async function handleChatAction(data, bubble, gen) {
  const action = data.action || 'none';
  if (action === 'show_quote' && data.quote) {
    const actions = makeEl('div', 'chat-actions');
    const confirmBtn = makeEl('button', 'go small', 'Confirm purchase (simulated)');
    confirmBtn.type = 'button';
    const cancelBtn = makeEl('button', 'btn-soft small', 'Cancel');
    cancelBtn.type = 'button';
    actions.append(confirmBtn, cancelBtn);
    bubble.append(actions);
    confirmBtn.addEventListener('click', async () => {
      if (state.chatBusy) return;
      const ok = await sendChatMessage('yes');
      if (ok) actions.replaceChildren(makeEl('span', 'chosen-note', 'Confirmation sent.'));
    });
    cancelBtn.addEventListener('click', async () => {
      if (state.chatBusy) return;
      const ok = await sendChatMessage('cancel');
      if (ok) actions.replaceChildren(makeEl('span', 'chosen-note', 'Cancellation sent.'));
    });
  } else if (action === 'purchase_done') {
    coinShower();
    await loadLedger(gen);
  } else if (action === 'sip_done') {
    await Promise.allSettled([loadSips(gen), loadLedger(gen)]);
  } else if (action === 'show_sip_list') {
    await loadSips(gen);
  } else if (action === 'show_sip_form') {
    await prefillSipFromPending(gen);
    showScreen('sip');
  }
}

async function sendChatMessage(message) {
  if (state.chatBusy) return false;
  const gen = state.generation;
  const input = $('#ci');
  const send = $('#cSend');
  state.chatBusy = true;
  input.disabled = true;
  setBusy(send, true, 'Sending…');
  setStatus($('#chatStatus'), '');
  appendChatMessage(message, 'user');
  const typing = appendChatMessage('Penny is typing…', 'assistant');
  if (typing) typing.classList.add('loading');
  try {
    const data = await api('/chat', {
      method: 'POST',
      body: {
        user_id: state.user,
        message: message,
        quote_id: null,
        sip_id: null,
        is_first_message: state.chatFirstMessage,
      },
    });
    if (gen !== state.generation) return false;
    if (typing) typing.remove();
    state.chatFirstMessage = false;
    const bubble = appendChatMessage(data.reply, 'assistant');
    await handleChatAction(data, bubble, gen);
    await refreshPending(gen);
    return true;
  } catch (err) {
    if (gen !== state.generation) return false;
    if (typing) typing.remove();
    setStatus($('#chatStatus'), 'Penny could not reply: ' + err.message, 'err');
    return false;
  } finally {
    if (gen === state.generation) {
      state.chatBusy = false;
      input.disabled = false;
      setBusy(send, false);
      input.focus();
    }
  }
}

function initChat() {
  const form = $('#cf');
  if (!form) return;
  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    if (state.chatBusy) return;
    const input = $('#ci');
    const message = input.value.trim();
    if (!message) return;
    input.value = '';
    const ok = await sendChatMessage(message);
    if (!ok && !input.value && $('#chatStatus').textContent) input.value = message;
  });
}

/* ------------------------------------------------------------------ *
 *  Buy gold — quote, confirm, cancel, coin shower after confirmation
 * ------------------------------------------------------------------ */

function coinShower() {
  if (reduceMotion) return;
  for (let i = 0; i < 30; i++) {
    const c = makeEl('i', 'coin pop');
    c.style.left = (Math.random() * 100) + 'vw';
    c.style.animationDelay = (Math.random() * .6) + 's';
    document.body.append(c);
    setTimeout(() => c.remove(), 2600);
  }
}

function renderQuote() {
  const box = $('#quoteResult');
  if (!box) return;
  box.replaceChildren();
  const q = state.quote;
  if (!q) return;
  const card = makeEl('div', 'quote-card');
  card.append(makeEl('h3', '', 'Quote #' + q.quote_id));
  const grid = makeEl('div', 'quote-grid');
  const item = (label, value) => {
    const wrap = makeEl('div', 'quote-item');
    wrap.append(makeEl('span', 'quote-label', label), makeEl('span', 'quote-value', value));
    grid.append(wrap);
  };
  item('Amount', '₹' + q.amount_inr);
  item('Gold value (ex-GST)', '₹' + q.gold_value_inr);
  item('GST (3%)', '₹' + q.gst_inr);
  item('Gold you receive', q.grams + ' g');
  item('Price — 24K (99.9%)', '₹' + q.price_per_gram + '/g');
  item('Payment', 'Simulated');
  card.append(grid);
  card.append(makeEl('p', 'muted', 'Nothing is charged — payments are simulated.'));

  const actions = makeEl('div', 'actions');
  const confirmBtn = makeEl('button', 'go', 'Confirm purchase (simulated)');
  confirmBtn.type = 'button';
  const cancelBtn = makeEl('button', 'btn-soft', 'Cancel');
  cancelBtn.type = 'button';
  actions.append(confirmBtn, cancelBtn);
  card.append(actions);

  cancelBtn.addEventListener('click', () => {
    if (confirmBtn.disabled) return;
    state.quote = null;
    renderQuote();
    setStatus($('#buyStatus'), 'Quote cancelled. Nothing was bought.');
  });

  confirmBtn.addEventListener('click', async () => {
    if (confirmBtn.disabled || !state.quote) return;
    const gen = state.generation;
    if (!state.quote.purchase_key) state.quote.purchase_key = uuid();
    const purchaseKey = state.quote.purchase_key;
    confirmBtn.disabled = true;
    cancelBtn.disabled = true;
    const oldLabel = confirmBtn.textContent;
    confirmBtn.textContent = 'Confirming…';
    setStatus($('#buyStatus'), 'Confirming purchase…');
    try {
      const data = await api('/purchases', {
        method: 'POST',
        body: {
          user_id: state.user,
          quote_id: state.quote.quote_id,
          purchase_key: purchaseKey,
        },
      });
      if (gen !== state.generation) return;
      state.quote = null;
      renderQuote();
      setStatus($('#buyStatus'), 'Purchase confirmed — ' + data.grams + ' g added to your ledger.', 'ok');
      coinShower();
      await loadLedger(gen);
    } catch (err) {
      if (gen !== state.generation) return;
      setStatus($('#buyStatus'), 'Purchase failed: ' + err.message, 'err');
      confirmBtn.disabled = false;
      cancelBtn.disabled = false;
      confirmBtn.textContent = oldLabel;
    }
  });
  box.append(card);
}

function initBuy() {
  const form = $('#quoteForm');
  if (!form) return;
  form.addEventListener('submit', async ev => {
    ev.preventDefault();
    const btn = $('#quoteBtn');
    if (btn.disabled) return;
    const amount = $('#amountInput').value.trim();
    if (!amount) {
      setStatus($('#buyStatus'), 'Enter an amount in rupees.', 'err');
      return;
    }
    const gen = state.generation;
    setBusy(btn, true, 'Fetching…');
    setStatus($('#buyStatus'), 'Fetching quote…');
    try {
      const data = await api('/quotes', {
        method: 'POST',
        body: { user_id: state.user, amount_inr: amount, quote_key: uuid() },
      });
      if (gen !== state.generation) return;
      state.quote = { ...data, purchase_key: uuid() };
      renderQuote();
      setStatus($('#buyStatus'), 'Quote ready. Confirm to buy, or cancel.', 'ok');
    } catch (err) {
      if (gen !== state.generation) return;
      setStatus($('#buyStatus'), 'Could not get a quote: ' + err.message, 'err');
    } finally {
      if (gen === state.generation) setBusy(btn, false);
    }
  });
}

/* ------------------------------------------------------------------ *
 *  SIPs — create with review/confirmation, list, pause, cancel
 * ------------------------------------------------------------------ */

function clearSipReview(message) {
  if ($('#sipConfirmBtn') && $('#sipConfirmBtn').dataset.busy === '1') return;
  state.sipReview = null;
  const panel = $('#sipConfirm');
  if (panel) panel.hidden = true;
  if (message !== undefined) setStatus($('#sipStatus'), message);
}

function clearSipForm() {
  const form = $('#sipForm');
  if (form) form.reset();
  const freq = $('#sipFreq');
  if (freq) freq.value = 'monthly';
  const start = $('#sipStart');
  if (start && state.demoDate) start.value = state.demoDate;
}

function showSipReview() {
  const review = state.sipReview;
  if (!review) return;
  $('#sipConfirmText').textContent =
    'Create a ' + review.frequency + ' SIP of ₹' + review.amount +
    ' starting ' + review.start_date + '? Payment is simulated.';
  $('#sipConfirm').hidden = false;
  setStatus($('#sipStatus'), '');
  $('#sipConfirmBtn').focus();
}

async function loadSips(genArg) {
  const gen = genArg === undefined ? state.generation : genArg;
  const box = $('#sipList');
  if (!box) return;
  const refreshBtn = $('#sipRefresh');
  if (gen === state.generation) setBusy(refreshBtn, true, 'Loading…');
  box.replaceChildren(makeEl('p', 'empty loading', 'Loading your SIPs…'));
  try {
    const sips = await api('/sips?user_id=' + encodeURIComponent(state.user));
    if (gen !== state.generation) return;
    renderSips(sips, gen);
  } catch (err) {
    if (gen !== state.generation) return;
    box.replaceChildren(makeEl('p', 'empty', 'Could not load SIPs.'));
    setStatus($('#sipStatus'), 'Could not load SIPs: ' + err.message, 'err');
  } finally {
    if (gen === state.generation) setBusy(refreshBtn, false);
  }
}

function buildSipCard(sip, gen) {
  const card = makeEl('div', 'sip-card');
  const head = makeEl('div', 'sip-head');
  head.append(makeEl('h3', '', '₹' + sip.amount_inr + ' ' + sip.frequency + ' SIP'));
  head.append(makeEl('span', 'badge ' + sip.status, sip.status));
  card.append(head);
  card.append(makeEl(
    'p', 'sip-meta',
    'SIP #' + sip.sip_id + ' · start ' + sip.start_date + ' · next due ' + sip.next_due
  ));

  const actions = makeEl('div', 'actions');
  const buttons = [];
  const runAction = async (label, action) => {
    if (gen !== state.generation) return;
    buttons.forEach(b => { b.disabled = true; });
    setStatus($('#sipStatus'), label + ' SIP #' + sip.sip_id + '…');
    try {
      const data = await api(
        '/sips/' + sip.sip_id + '/' + action + '?user_id=' + encodeURIComponent(state.user),
        { method: 'POST' }
      );
      if (gen !== state.generation) return;
      setStatus($('#sipStatus'), 'SIP #' + data.sip_id + ' is now ' + data.status + '.', 'ok');
      await loadSips(gen);
    } catch (err) {
      if (gen !== state.generation) return;
      setStatus($('#sipStatus'), 'Could not ' + action + ' SIP #' + sip.sip_id + ': ' + err.message, 'err');
      buttons.forEach(b => { b.disabled = false; });
    }
  };

  if (sip.status === 'active') {
    const pauseBtn = makeEl('button', 'btn-soft', 'Pause');
    pauseBtn.type = 'button';
    pauseBtn.addEventListener('click', () => runAction('Pausing', 'pause'));
    buttons.push(pauseBtn);
    actions.append(pauseBtn);
  }
  if (sip.status === 'active' || sip.status === 'paused') {
    const cancelBtn = makeEl('button', 'btn-soft', 'Cancel SIP');
    cancelBtn.type = 'button';
    cancelBtn.addEventListener('click', () => runAction('Cancelling', 'cancel'));
    buttons.push(cancelBtn);
    actions.append(cancelBtn);
  }
  if (buttons.length) card.append(actions);
  return card;
}

function renderSips(sips, gen) {
  const box = $('#sipList');
  if (!box) return;
  box.replaceChildren();
  if (!sips.length) {
    box.append(makeEl('p', 'empty', 'No SIPs yet. Create one above.'));
    return;
  }
  sips.forEach(sip => box.append(buildSipCard(sip, gen)));
}

function initSips() {
  const form = $('#sipForm');
  if (form) {
    form.addEventListener('submit', ev => {
      ev.preventDefault();
      if (state.busySipCreate) return;
      const amount = $('#sipAmount').value.trim();
      const frequency = $('#sipFreq').value;
      const start_date = $('#sipStart').value;
      if (!amount || !frequency || !start_date) {
        setStatus($('#sipStatus'), 'Enter an amount, frequency and start date.', 'err');
        return;
      }
      state.sipReview = { amount, frequency, start_date, key: uuid() };
      showSipReview();
    });
  }

  ['#sipAmount', '#sipFreq', '#sipStart'].forEach(sel => {
    const input = $(sel);
    if (!input) return;
    const clear = () => clearSipReview('');
    input.addEventListener('input', clear);
    input.addEventListener('change', clear);
  });

  const backBtn = $('#sipConfirmCancel');
  if (backBtn) {
    backBtn.addEventListener('click', () => {
      if ($('#sipConfirmBtn').dataset.busy === '1') return;
      clearSipReview('SIP review cancelled. Nothing was created.');
    });
  }

  const confirmBtn = $('#sipConfirmBtn');
  if (confirmBtn) {
    confirmBtn.addEventListener('click', async () => {
      if (!state.sipReview || confirmBtn.dataset.busy === '1') return;
      const gen = state.generation;
      const review = state.sipReview;
      const reviewBtn = $('#sipReviewBtn');
      const inputs = ['#sipAmount', '#sipFreq', '#sipStart'].map(s => $(s));
      state.busySipCreate = true;
      setBusy(confirmBtn, true, 'Creating SIP…');
      backBtn.disabled = true;
      if (reviewBtn) reviewBtn.disabled = true;
      inputs.forEach(i => { if (i) i.disabled = true; });
      setStatus($('#sipStatus'), 'Creating SIP…');
      try {
        const data = await api('/sips', {
          method: 'POST',
          body: {
            user_id: state.user,
            amount_inr: review.amount,
            frequency: review.frequency,
            start_date: review.start_date,
            sip_key: review.key,
          },
        });
        if (gen !== state.generation) return;
        state.sipReview = null;
        $('#sipConfirm').hidden = true;
        setStatus(
          $('#sipStatus'),
          (data.already_existed ? 'Existing identical SIP returned' : 'SIP created') +
            ' — ₹' + data.amount_inr + ' ' + data.frequency +
            ', next due ' + data.next_due + ', status ' + data.status + '.',
          'ok'
        );
        await Promise.allSettled([loadSips(gen), loadLedger(gen)]);
      } catch (err) {
        if (gen !== state.generation) return;
        setStatus($('#sipStatus'), 'Could not create SIP: ' + err.message, 'err');
      } finally {
        if (gen === state.generation) {
          state.busySipCreate = false;
          setBusy(confirmBtn, false);
          backBtn.disabled = false;
          if (reviewBtn) reviewBtn.disabled = false;
          inputs.forEach(i => { if (i) i.disabled = false; });
        }
      }
    });
  }

  const refreshBtn = $('#sipRefresh');
  if (refreshBtn) {
    refreshBtn.addEventListener('click', () => {
      setStatus($('#sipStatus'), '');
      loadSips();
    });
  }
}

/* ------------------------------------------------------------------ *
 *  Demo controls — day advance + price-source switch
 * ------------------------------------------------------------------ */

function updatePriceStatusText() {
  setStatus(
    $('#priceStatus'),
    state.priceDown
      ? 'Price source is DOWN — new quotes fail and due SIP instalments stay pending.'
      : 'Price source is working — 24K (99.9%) prices are available.',
    state.priceDown ? 'err' : 'ok'
  );
}

async function loadDemoDate(genArg) {
  const gen = genArg === undefined ? state.generation : genArg;
  const node = $('#demoDate');
  if (node) node.textContent = 'Loading…';
  try {
    const data = await api('/demo/date');
    if (gen !== state.generation) return;
    state.demoDate = data.date;
    if (node) node.textContent = data.date;
    const start = $('#sipStart');
    if (start && !start.value) start.value = data.date;
  } catch (err) {
    if (gen !== state.generation) return;
    if (node) node.textContent = 'Unavailable';
  }
}

async function loadPriceSource(genArg) {
  const gen = genArg === undefined ? state.generation : genArg;
  const sel = $('#priceSwitch');
  try {
    const data = await api('/demo/price-source');
    if (gen !== state.generation) return;
    state.priceDown = !!data.price_source_down;
    if (sel) sel.value = state.priceDown ? '1' : '0';
    updatePriceStatusText();
    renderOverview();
  } catch (err) {
    if (gen !== state.generation) return;
    setStatus($('#priceStatus'), 'Could not load price-source state: ' + err.message, 'err');
  }
}

function renderAdvanceResult(data) {
  const box = $('#advanceResult');
  if (!box) return;
  box.replaceChildren();
  const runs = data.instalments_run || [];
  if (!runs.length) {
    setStatus($('#advanceStatus'), 'Day advanced to ' + data.new_date + '. No instalments were due.', 'ok');
    return;
  }
  setStatus(
    $('#advanceStatus'),
    'Day advanced to ' + data.new_date + '. ' + runs.length + ' instalment(s) processed.',
    'ok'
  );
  runs.forEach(inst => {
    const item = makeEl('div', 'advance-item');
    item.append(makeEl(
      'div', 'advance-title',
      'SIP #' + inst.sip_id + ' · due ' + inst.due_date + ' — ' + inst.status
    ));
    const bits = [];
    if (inst.amount_inr) bits.push('₹' + inst.amount_inr);
    if (inst.grams) bits.push(inst.grams + ' g');
    if (inst.note) bits.push(inst.note);
    if (bits.length) item.append(makeEl('div', 'sip-meta', bits.join(' · ')));
    box.append(item);
  });
}

function initDemo() {
  const advanceBtn = $('#advanceDayBtn');
  if (advanceBtn) {
    advanceBtn.addEventListener('click', async () => {
      if (advanceBtn.dataset.busy === '1') return;
      const gen = state.generation;
      setBusy(advanceBtn, true, 'Advancing…');
      setStatus($('#advanceStatus'), 'Advancing the demo day…');
      const resultBox = $('#advanceResult');
      if (resultBox) resultBox.replaceChildren();
      try {
        const data = await api('/demo/advance-day', { method: 'POST' });
        if (gen !== state.generation) return;
        state.demoDate = data.new_date;
        $('#demoDate').textContent = data.new_date;
        const start = $('#sipStart');
        if (start && !start.value) start.value = data.new_date;
        renderAdvanceResult(data);
        await Promise.allSettled([loadSips(gen), loadLedger(gen), loadPrice(gen)]);
      } catch (err) {
        if (gen !== state.generation) return;
        setStatus($('#advanceStatus'), 'Could not advance the day: ' + err.message, 'err');
      } finally {
        if (gen === state.generation) setBusy(advanceBtn, false);
      }
    });
  }

  const priceSwitch = $('#priceSwitch');
  if (priceSwitch) {
    priceSwitch.addEventListener('change', async () => {
      const sel = priceSwitch;
      if (sel.disabled) return;
      const gen = state.generation;
      const down = sel.value === '1';
      const previous = state.priceDown;
      sel.disabled = true;
      setStatus($('#priceStatus'), 'Updating price source…');
      try {
        const data = await api('/demo/price-source?down=' + (down ? 'true' : 'false'), { method: 'POST' });
        if (gen !== state.generation) return;
        state.priceDown = !!data.price_source_down;
        sel.value = state.priceDown ? '1' : '0';
        updatePriceStatusText();
        await loadPrice(gen);
      } catch (err) {
        if (gen !== state.generation) return;
        sel.value = previous ? '1' : '0';
        setStatus($('#priceStatus'), 'Could not change price source: ' + err.message, 'err');
      } finally {
        if (gen === state.generation) sel.disabled = false;
      }
    });
  }

  const ledgerRefresh = $('#ledgerRefresh');
  if (ledgerRefresh) {
    ledgerRefresh.addEventListener('click', () => loadLedger());
  }
}

/* ------------------------------------------------------------------ *
 *  User switching — reload/clear everything for the selected user
 * ------------------------------------------------------------------ */

function resetBusyControls() {
  ['#quoteBtn', '#cSend', '#sipReviewBtn', '#sipConfirmBtn', '#sipConfirmCancel',
   '#advanceDayBtn', '#sipRefresh', '#ledgerRefresh'].forEach(sel => {
    const btn = $(sel);
    if (btn) setBusy(btn, false);
  });
  const input = $('#ci');
  if (input) input.disabled = false;
  const select = $('#priceSwitch');
  if (select) select.disabled = false;
  state.chatBusy = false;
  state.busySipCreate = false;
}

async function switchUser(user) {
  const gen = ++state.generation;
  state.user = user;
  state.quote = null;
  state.ledger = null;
  state.ledgerState = 'loading';
  state.price = null;
  state.priceState = 'loading';
  state.priceDown = false;
  state.chatFirstMessage = true;
  state.sipReview = null;
  state.demoDate = null;
  resetBusyControls();

  const quoteForm = $('#quoteForm');
  if (quoteForm) quoteForm.reset();
  const quoteBox = $('#quoteResult');
  if (quoteBox) quoteBox.replaceChildren();
  const sipForm = $('#sipForm');
  if (sipForm) sipForm.reset();
  const sipFreq = $('#sipFreq');
  if (sipFreq) sipFreq.value = 'monthly';
  const sipPanel = $('#sipConfirm');
  if (sipPanel) sipPanel.hidden = true;
  const chatInput = $('#ci');
  if (chatInput) { chatInput.value = ''; chatInput.disabled = false; }
  setStatus($('#buyStatus'), '');
  setStatus($('#sipStatus'), '');
  setStatus($('#ledgerStatus'), '');
  setStatus($('#advanceStatus'), '');
  setStatus($('#priceStatus'), '');
  const advanceResult = $('#advanceResult');
  if (advanceResult) advanceResult.replaceChildren();
  const demoDate = $('#demoDate');
  if (demoDate) demoDate.textContent = 'Loading…';
  renderOverview();
  clearChatDom();
  const sipList = $('#sipList');
  if (sipList) sipList.replaceChildren(makeEl('p', 'empty loading', 'Loading your SIPs…'));
  const ledgerResult = $('#ledgerResult');
  if (ledgerResult) ledgerResult.replaceChildren(makeEl('p', 'empty loading', 'Loading ledger…'));

  await Promise.allSettled([
    loadPrice(gen),
    loadChatHistory(gen),
    loadSips(gen),
    loadLedger(gen),
    loadDemoDate(gen),
    loadPriceSource(gen),
  ]);
}

/* ------------------------------------------------------------------ *
 *  Init
 * ------------------------------------------------------------------ */

function init() {
  mountPennies();
  initNav();
  initBoard();
  initIntro();
  initChat();
  initBuy();
  initSips();
  initDemo();

  const userSelect = $('#userSelect');
  if (userSelect) {
    userSelect.addEventListener('change', () => switchUser(userSelect.value));
  }
  showScreen('flow');
  switchUser(userSelect ? userSelect.value : 'alice');
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
