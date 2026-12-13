// Cal assistant front end: renders the agent's SSE events with the prototype's components.
// Model output is always escaped before any markup is added (see md()).
'use strict';
{
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const icon = n => `<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
const store = {
  get: k => { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
};
const newId = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2)).replace(/-/g, '').slice(0, 32);

const log = $('#log'), input = $('#input'), sendBtn = $('#send'), rail = $('#rail');
const SAMPLE_THREAD = 'From: Priya Raman <priya@example.com>\nHi! Thanks for reaching out. Could we find 30 minutes Thursday afternoon to talk about the founding engineer role?';
const STARTERS = [
  ["What's on my calendar tomorrow?"],
  ['Book a 30-min intro with a candidate Thursday afternoon'],
  ['Move my 3pm to later today'],
  ['Cancel the Acme demo, they asked to push to January'],
  ['Paste an email thread', SAMPLE_THREAD, true],
];
const WORKING = { book: 'Booking', reschedule: 'Moving', cancel: 'Cancelling' };
const UPCOMING_EVERY_MS = 60000;

let sessionId = store.get('cal.session') || newId();
store.set('cal.session', sessionId);
let mode = store.get('cal.mode') || 'fun';
let busy = false;
let knownUids = null; // uids in the side panel, to flash new ones
const cards = new Map(); // action_id -> card element

// ---------------------------------------------------------------- tiny safe markdown

function inline(s) {
  return s
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*(?!\s)([^*]+?)\*(?=[\s).,!?;:]|$)/g, '$1<em>$2</em>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
}
function md(src) {
  const out = [];
  let para = [], list = null;
  const flushPara = () => { if (para.length) out.push(`<p>${para.map(inline).join('<br>')}</p>`); para = []; };
  const flushList = () => { if (list) out.push(`<${list.tag}>${list.items.map(x => `<li>${inline(x)}</li>`).join('')}</${list.tag}>`); list = null; };
  for (const line of esc(src).split('\n')) {
    const bullet = line.match(/^\s*[-*•]\s+(.*)$/), num = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (bullet || num) {
      flushPara();
      const tag = bullet ? 'ul' : 'ol';
      if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
      list.items.push((bullet || num)[1]);
    } else if (!line.trim()) { flushPara(); flushList(); }
    else { flushList(); para.push(line); }
  }
  flushPara(); flushList();
  return out.join('');
}
const plain = src => String(src ?? '').replace(/\*\*|`/g, '').replace(/(^|\s)\*(\S[^*]*?)\*/g, '$1$2');

// ---------------------------------------------------------------- chat log building blocks

function setBusy(b) {
  busy = b;
  sendBtn.disabled = b;
  sendBtn.innerHTML = b ? '<span class="spin" aria-hidden="true"></span>' : icon('up');
  sendBtn.setAttribute('aria-label', b ? 'Working' : 'Send');
}
const scrollDown = () => requestAnimationFrame(() => { log.scrollTop = log.scrollHeight; });
function addUser(text) {
  $('#empty').hidden = true;
  const el = document.createElement('div'); el.className = 'msg user';
  const b = document.createElement('div'); b.className = 'bubble'; b.textContent = text;
  el.append(b); log.append(el); scrollDown();
}
function botEl() {
  $('#empty').hidden = true;
  const el = document.createElement('div'); el.className = 'msg bot'; log.append(el); scrollDown(); return el;
}
function chips(el, items) {
  const w = document.createElement('div'); w.className = 'chips';
  for (const [label, text = label, fill] of items) {
    const b = document.createElement('button'); b.type = 'button'; b.className = 'chip'; b.textContent = label;
    b.addEventListener('click', () => {
      if (fill) { input.value = text; autosize(); input.focus(); return; }
      if (busy) return;
      w.querySelectorAll('.chip').forEach(x => x.classList.toggle('on', x === b));
      send(text);
    });
    w.append(b);
  }
  el.append(w); scrollDown();
  return w;
}

function cardHTML(d, asking) {
  const badge = d.badge ? `<span class="badge ${esc(d.badge[0])}">${esc(d.badge[1])}</span>` : '';
  const rows = (d.rows || []).map(([k, v, strike]) => `<div class="row"><b>${esc(k)}</b><span>${strike ? `<s>${esc(v)}</s>` : esc(v)}</span></div>`).join('');
  const acts = asking ? `<div class="acts"><button type="button" class="${d.danger ? 'danger' : 'pri'}" data-act="confirm">${esc(d.confirm_label)}</button><button type="button" data-act="dismiss">${esc(d.dismiss_label)}</button></div>` : '';
  return `<h3><span>${esc(d.title)}</span>${badge}</h3>${rows}${acts}`;
}
function addCard(el, d) {
  const card = document.createElement('div'); card.className = 'card';
  card.dataset.action = d.action_id; card.dataset.kind = d.kind;
  card.setAttribute('role', 'group'); card.setAttribute('aria-label', d.title);
  card.innerHTML = cardHTML(d, true);
  card.addEventListener('click', e => {
    const b = e.target.closest('[data-act]');
    if (!b || busy || card.dataset.state) return;
    if (b.dataset.act === 'confirm') {
      card.dataset.state = 'working';
      card.querySelector('.acts').innerHTML = `<button type="button" class="${b.className}" disabled><span class="spin" aria-hidden="true"></span>${esc(WORKING[card.dataset.kind] || 'Working')}…</button>`;
    }
    runAction(d.action_id, b.dataset.act, card);
  });
  cards.set(d.action_id, card);
  el.append(card); scrollDown();
}
function updateCard(el, d) {
  let card = cards.get(d.action_id);
  if (!card) { card = document.createElement('div'); card.className = 'card'; cards.set(d.action_id, card); el.append(card); }
  card.dataset.state = d.state;
  card.innerHTML = cardHTML(d, false);
}
function agendaHTML(groups) {
  let html = '';
  for (const g of groups) {
    html += `<h4>${esc(g.label)}</h4>`;
    for (const b of g.items) {
      html += `<div class="ar" data-uid="${esc(b.uid)}" data-ref="${esc(b.ref)}"><span>${esc(b.time_label)}</span><span>${esc(b.title)}<small>${esc(b.who)}${b.duration ? ` · ${esc(b.duration)} min` : ''}</small></span>`
        + `<span class="x"><button type="button" data-do="move" aria-label="Move ${esc(b.title)}">Move</button><button type="button" data-do="cancel" aria-label="Cancel ${esc(b.title)}">Cancel</button></span></div>`;
    }
  }
  return html;
}
function errorBox(el, message, retry) {
  const box = document.createElement('div'); box.className = 'err-box'; box.setAttribute('role', 'alert');
  box.innerHTML = `${icon('alert')}<span>${esc(message)}</span>`;
  if (retry) {
    const b = document.createElement('button'); b.type = 'button'; b.innerHTML = `${icon('retry')}Retry`;
    b.addEventListener('click', () => { if (busy) return; box.remove(); retry(); });
    box.append(b);
  }
  el.append(box); scrollDown();
}

// ---------------------------------------------------------------- one streamed turn

class Turn {
  constructor(el, retry) { this.el = el; this.retry = retry; this.textEl = null; this.buf = ''; this.trace = null; this.done = false; this.spoken = []; this.summary = ''; this.failed = ''; }
  status(d) {
    if (!this.trace) { this.trace = document.createElement('ul'); this.trace.className = 'trace'; this.el.prepend(this.trace); }
    let li = [...this.trace.children].find(x => x.dataset.id === d.id);
    if (!li) { li = document.createElement('li'); li.dataset.id = d.id; this.trace.append(li); }
    li.className = d.state === 'error' ? 'err' : '';
    li.innerHTML = d.state === 'running' ? '<span class="spin" aria-hidden="true"></span>' : icon(d.state === 'error' ? 'x' : 'check');
    li.append(d.state === 'running' ? `${d.text}…` : d.text);
    this.textEl = null;
    scrollDown();
  }
  text(d) {
    if (!this.textEl) { this.textEl = document.createElement('div'); this.textEl.className = 'text'; this.el.append(this.textEl); this.buf = ''; this.spoken.push(''); }
    const piece = d.delta ?? d.text ?? '';
    this.buf += piece;
    this.spoken[this.spoken.length - 1] += piece;
    this.textEl.innerHTML = md(this.buf);
    scrollDown();
  }
  handle(type, d) {
    switch (type) {
      case 'status': return this.status(d);
      case 'text': return this.text(d);
      case 'slots':
        this.textEl = null;
        if (d.title) { const t = document.createElement('div'); t.className = 'ctitle'; t.textContent = d.title; this.el.append(t); }
        chips(this.el, (d.slots || []).map(s => [s.label, s.message || s.label]));
        this.summary = (d.slots || []).length ? `I've put up ${d.slots.length === 1 ? 'one time' : `${d.slots.length} times`} to pick from.` : this.summary;
        return;
      case 'bookings': {
        this.textEl = null;
        this.summary = 'Your meetings are on screen.';
        const ag = document.createElement('div'); ag.className = 'ag'; ag.innerHTML = agendaHTML(d.groups || []);
        this.el.append(ag); scrollDown(); return;
      }
      case 'confirm': this.textEl = null; this.summary = cardSummary(d); return addCard(this.el, d);
      case 'action_update': return updateCard(this.el, d);
      case 'refresh_upcoming': return loadUpcoming();
      case 'error': this.textEl = null; this.failed = d.message || 'Something went wrong.'; return errorBox(this.el, this.failed, this.retry);
      case 'done': this.done = true; return;
    }
  }
}

async function stream(url, body, turn) {
  let res;
  try {
    res = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  } catch (e) {
    return turn.handle('error', { message: "Can't reach the server. Is it still running?" });
  }
  if (!res.ok || !res.body) {
    let msg = '';
    try { msg = (await res.json()).error; } catch (e) { /* not JSON */ }
    return turn.handle('error', { message: msg || `The server answered ${res.status}.` });
  }
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += value.replace(/\r\n/g, '\n');
      let cut;
      while ((cut = buf.indexOf('\n\n')) >= 0) {
        const frame = buf.slice(0, cut); buf = buf.slice(cut + 2);
        let type = 'message', data = '';
        for (const line of frame.split('\n')) {
          if (line.startsWith('event:')) type = line.slice(6).trim();
          else if (line.startsWith('data:')) data += line.slice(5).trimStart();
        }
        if (!data) continue;
        try { turn.handle(type, JSON.parse(data)); } catch (e) { console.error('bad event', type, e); }
      }
    }
  } catch (e) {
    console.error(e);
  }
  if (!turn.done) turn.handle('error', { message: 'The connection dropped before I finished.' });
}

async function send(text, ref = null, { echo = true } = {}) {
  text = String(text).trim();
  if (!text || busy) return;
  voice.hush();
  setBusy(true);
  if (echo) addUser(text);
  const turn = new Turn(botEl(), () => send(text, ref, { echo: false }));
  await stream('/api/chat', { session_id: sessionId, message: text, mode, ref }, turn);
  voice.speakTurn(turn);
  setBusy(false);
}
async function runAction(actionId, act, card) {
  if (busy) return;
  voice.hush();
  setBusy(true);
  const turn = new Turn(botEl(), () => runAction(actionId, act, card));
  await stream(`/api/actions/${encodeURIComponent(actionId)}/${act}`, { session_id: sessionId, mode }, turn);
  voice.speakTurn(turn);
  if (card && card.dataset.state === 'working') { // stream failed before an update arrived: let them try again
    delete card.dataset.state;
    const d = card.querySelector('.acts');
    if (d) d.remove();
  }
  setBusy(false);
}

// ---------------------------------------------------------------- tone and voice

function setMode(m, remember = true) {
  mode = m === 'focused' ? 'focused' : 'fun';
  if (remember) store.set('cal.mode', mode);
  document.querySelectorAll('[data-mode]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.mode === mode)));
}

// "Thu, Dec 17 · 2:30–3:00 PM EST" -> "2:30 PM Thursday", for the spoken line about a card.
const DAYS = { Mon: 'Monday', Tue: 'Tuesday', Wed: 'Wednesday', Thu: 'Thursday', Fri: 'Friday', Sat: 'Saturday', Sun: 'Sunday' };
function spokenWhen(value) {
  const m = String(value || '').match(/(Mon|Tue|Wed|Thu|Fri|Sat|Sun)[^·]*·\s*(\d{1,2}(?::\d{2})?)(.*)$/);
  if (!m) return '';
  const ampm = (m[3].match(/\b(AM|PM)\b/) || [])[1];
  return `${m[2]}${ampm ? ' ' + ampm : ''} ${DAYS[m[1]]}`;
}
function cardSummary(d) {
  const row = label => ((d.rows || []).find(r => r[0] === label) || [])[1];
  const when = spokenWhen(row(d.kind === 'reschedule' ? 'To' : 'When'));
  const what = { book: 'confirmation', reschedule: 'move', cancel: 'cancellation' }[d.kind] || 'confirmation';
  return `I've put a ${what} card up${when ? ` for ${when}` : ''}.`;
}
function speakable(text) {
  return plain(text)
    .replace(/(\d)\s*[–-]\s*(\d)/g, '$1 to $2')
    .replace(/\s*[·•]\s*/g, ', ')
    .replace(/\p{Extended_Pictographic}/gu, '')
    .replace(/\s+/g, ' ').trim();
}

const voice = (() => {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const synth = 'speechSynthesis' in window ? window.speechSynthesis : null;
  const mic = $('#mic'), speakBtn = $('#speak');
  let on = store.get('cal.speak') === '1' && !!synth;
  let rec = null, base = '';

  function paintSpeaker() {
    speakBtn.setAttribute('aria-pressed', String(on));
    speakBtn.innerHTML = icon(on ? 'vol' : 'mute');
    const what = on ? 'Stop reading replies aloud' : 'Read replies aloud';
    speakBtn.setAttribute('aria-label', what);
    speakBtn.title = Recognition ? what : `${what}. Voice input needs Chrome or Edge; this browser has no speech recognition, so the mic is hidden.`;
  }
  function hush() { if (synth) synth.cancel(); }
  function say(text) {
    if (!on || !synth || !text) return;
    hush();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = navigator.language || 'en-US';
    u.rate = mode === 'fun' ? 1.05 : 1;
    synth.speak(u);
  }
  function speakTurn(turn) {
    if (!on) return;
    const words = turn.spoken.map(speakable).filter(Boolean).join(' ');
    say(words || speakable(turn.summary) || speakable(turn.failed));
  }
  function stopListening() { if (rec) rec.stop(); }
  function listen() {
    hush();
    if (rec) return stopListening();
    rec = new Recognition();
    rec.lang = navigator.language || 'en-US';
    rec.interimResults = true;
    rec.continuous = false;
    base = input.value.trim() ? input.value.trim() + ' ' : '';
    let finalText = '';
    mic.classList.add('on'); mic.setAttribute('aria-pressed', 'true'); mic.setAttribute('aria-label', 'Stop listening');
    rec.onresult = e => {
      let interim = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i];
        if (r.isFinal) finalText += r[0].transcript; else interim += r[0].transcript;
      }
      input.value = base + finalText + interim; autosize();
    };
    rec.onerror = e => {
      const why = { 'not-allowed': 'Microphone access is blocked. Allow it in the address bar and try again.',
        'service-not-allowed': 'Microphone access is blocked. Allow it in the address bar and try again.',
        'no-speech': "I didn't hear anything. Click the mic and try again.",
        'audio-capture': 'No microphone found.',
        'network': "Speech recognition couldn't reach its service." }[e.error];
      if (why) input.placeholder = why;
    };
    rec.onend = () => {
      rec = null;
      mic.classList.remove('on'); mic.setAttribute('aria-pressed', 'false'); mic.setAttribute('aria-label', 'Speak a message');
      const text = (base + finalText).trim();
      if (finalText.trim() && !busy) { input.value = ''; autosize(); send(text); }
      setTimeout(() => { input.placeholder = 'Book, move or cancel a meeting…'; }, 4000);
    };
    try { rec.start(); } catch (e) { rec = null; mic.classList.remove('on'); }
  }

  if (Recognition) { mic.hidden = false; mic.addEventListener('click', listen); }
  if (synth) {
    speakBtn.addEventListener('click', () => { on = !on; store.set('cal.speak', on ? '1' : '0'); if (!on) hush(); paintSpeaker(); });
    paintSpeaker();
  } else if (!Recognition) {
    speakBtn.hidden = true;
  } else {
    speakBtn.disabled = true; speakBtn.title = "This browser can't read replies aloud.";
  }
  return { hush, speakTurn, stopListening };
})();

// ---------------------------------------------------------------- header and side panel

async function loadMe() {
  const dot = $('#acctDot'), acct = $('#acct');
  try {
    const res = await fetch('/api/me');
    const me = await res.json();
    if (!res.ok) throw new Error(me.error || `Server answered ${res.status}`);
    acct.textContent = `${me.username} · ${me.time_zone}`;
    dot.className = 'dot ' + (me.llm && me.llm.error ? 'bad' : 'ok');
    acct.parentElement.title = me.llm && me.llm.error ? `cal.com connected, but the AI model isn't: ${me.llm.error}` : `Connected to cal.com as ${me.name || me.username}`;
    if (!store.get('cal.mode') && me.default_mode) setMode(me.default_mode, false);
  } catch (e) {
    acct.textContent = 'cal.com not connected';
    dot.className = 'dot bad';
    acct.parentElement.title = String(e.message || e);
  }
}

// A stable color per meeting for the side panel timeline (from a fixed palette, so it's safe in CSS).
const PALETTE = ['#6d5dfc', '#3b82f6', '#06b6d4', '#10b981', '#f59e0b', '#ec4899', '#8b5cf6', '#14b8a6']; // no red: red means cancelled
function hue(key) {
  let h = 0x811c9dc5; // FNV-1a
  for (const ch of String(key)) { h ^= ch.codePointAt(0); h = Math.imul(h, 0x01000193) >>> 0; }
  return PALETTE[((h ^ (h >>> 16)) >>> 0) % PALETTE.length];
}
function showBriefing(b) {
  const box = $('#brief');
  if (!b || !b.lines || !b.lines.length) { box.hidden = true; return; }
  $('#briefHi').textContent = b.greeting;
  $('#briefText').textContent = b.lines.join(' ');
  box.hidden = false;
}

let upcomingTimer = null;
async function loadUpcoming() {
  clearTimeout(upcomingTimer);
  upcomingTimer = setTimeout(loadUpcoming, UPCOMING_EVERY_MS);
  const list = $('#railList');
  try {
    const res = await fetch('/api/upcoming');
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `Server answered ${res.status}`);
    const uids = new Set(data.groups.flatMap(g => g.items.map(x => x.uid)));
    let html = '';
    for (const g of data.groups) {
      html += `<h4>${esc(g.label)}</h4><div class="tl">`;
      for (const b of g.items) {
        const fresh = knownUids && !knownUids.has(b.uid);
        html += `<div class="ri${fresh ? ' new' : ''}" style="--c:${hue(b.title + b.who)}" data-uid="${esc(b.uid)}" data-ref="${esc(b.ref)}"><div><span class="rt">${esc(b.time_label)}</span>${esc(b.title)}<small>${esc(b.who)}${b.duration ? ` · ${esc(b.duration)} min` : ''}</small></div>`
          + `<div class="x"><button type="button" data-do="move" title="Move" aria-label="Move ${esc(b.title)}">${icon('clock')}</button><button type="button" data-do="cancel" title="Cancel" aria-label="Cancel ${esc(b.title)}">${icon('x')}</button></div></div>`;
      }
      html += '</div>';
    }
    list.innerHTML = html || '<p class="none">Nothing in the next two weeks. Enjoy the quiet.</p>';
    const count = $('#railCount');
    count.hidden = !data.count; count.textContent = data.count;
    showBriefing(data.briefing);
    knownUids = uids;
  } catch (e) {
    list.innerHTML = '';
    const p = document.createElement('p'); p.className = 'none'; p.textContent = `Couldn't load meetings. ${e.message || ''}`;
    const b = document.createElement('button'); b.type = 'button'; b.innerHTML = `${icon('retry')}Retry`; b.addEventListener('click', loadUpcoming);
    list.append(p, b);
  }
}

// ---------------------------------------------------------------- wiring

function autosize() { input.style.height = 'auto'; if (input.value) input.style.height = Math.min(input.scrollHeight, 168) + 'px'; }
function closeRail() { rail.classList.remove('open'); $('#railBtn').setAttribute('aria-expanded', 'false'); }
function submit() { const v = input.value; if (!v.trim() || busy) return; input.value = ''; autosize(); send(v); }
function newChat() {
  sessionId = newId(); store.set('cal.session', sessionId);
  voice.hush(); voice.stopListening();
  cards.clear();
  log.querySelectorAll('.msg').forEach(x => x.remove());
  $('#empty').hidden = false;
  input.focus();
}

document.addEventListener('click', e => {
  const btn = e.target.closest('[data-do]');
  if (!btn || busy) return;
  const row = btn.closest('[data-uid]');
  if (!row) return;
  closeRail();
  const verb = btn.dataset.do === 'move' ? 'Move' : 'Cancel';
  send(`${verb} ${row.dataset.ref}`, row.dataset.uid);
});
input.addEventListener('input', autosize);
input.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
$('#composer').addEventListener('submit', e => { e.preventDefault(); submit(); });
document.addEventListener('keydown', e => { if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); input.focus(); } });
$('#newChat').addEventListener('click', () => { if (!busy) newChat(); });
$('#railBtn').addEventListener('click', () => { const o = rail.classList.toggle('open'); $('#railBtn').setAttribute('aria-expanded', String(o)); });
$('#railClose').addEventListener('click', closeRail);
$('.chat').addEventListener('click', closeRail);
window.addEventListener('resize', autosize);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadUpcoming(); });

document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', () => setMode(b.dataset.mode)));

setMode(mode, false);
chips($('#starters'), STARTERS);
loadMe();
loadUpcoming();

// for tests and debugging in the console
window.calAssistant = { md, plain, speakable, cardSummary, mode: () => mode, replay: events => { const t = new Turn(botEl(), null); for (const [k, d] of events) t.handle(k, d); return t; } };
}
