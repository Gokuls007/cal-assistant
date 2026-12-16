// Cal assistant front end: renders the agent's SSE events as chat messages, cards and chips.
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
const WORKING = { book: 'Booking', reschedule: 'Moving', cancel: 'Cancelling', cancel_many: 'Cancelling', ooo: 'Saving' };
const UNDO_FOR_MS = 60000;
const UPCOMING_EVERY_MS = 60000;

let sessionId = store.get('cal.session') || newId();
store.set('cal.session', sessionId);
let mode = store.get('cal.mode') || 'fun';
let busy = false;
let knownUids = null; // uids in the side panel, to flash new ones
const cards = new Map(); // action_id -> card element
const LOG_MAX_ENTRIES = 60, LOG_MAX_CHARS = 400000;
const NO_REPLAY = new Set(['refresh_upcoming', 'done']);
let chatLog = [];
let replaying = false;
const logKey = () => `cal.log.${sessionId}`;
function saveLog() {
  if (replaying) return;
  while (chatLog.length > LOG_MAX_ENTRIES) chatLog.shift();
  let text = JSON.stringify(chatLog);
  while (text.length > LOG_MAX_CHARS && chatLog.length > 1) { chatLog.shift(); text = JSON.stringify(chatLog); }
  store.set(logKey(), text);
}
function restoreLog() {
  try { chatLog = JSON.parse(store.get(logKey()) || '[]'); } catch (e) { chatLog = []; }
  if (!Array.isArray(chatLog) || !chatLog.length) { chatLog = []; return; }
  replaying = true;
  for (const entry of chatLog) {
    if (entry.u !== undefined) addUser(entry.u);
    else if (entry.e) { const t = new Turn(botEl(), null, null); for (const [k, d] of entry.e) if (!NO_REPLAY.has(k)) t.handle(k, d); t.stopTyping(); }
  }
  replaying = false;
  const note = document.createElement('div'); note.className = 'restored'; note.textContent = 'Earlier in this chat';
  log.querySelector('.msg')?.before(note);
  requestAnimationFrame(() => { log.style.scrollBehavior = 'auto'; log.scrollTop = log.scrollHeight; log.style.scrollBehavior = ''; });
}

// ---------------------------------------------------------------- tiny safe markdown

const URL_RE = /\bhttps?:\/\/[^\s<>"']+[^\s<>"'.,;:!?)\]]/g;
function inline(s) {
  const links = [];
  s = s.replace(URL_RE, u => { links.push(u); return `\u0000${links.length - 1}\u0000`; });
  return s
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*(?!\s)([^*]+?)\*(?=[\s).,!?;:]|$)/g, '$1<em>$2</em>')
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\u0000(\d+)\u0000/g, (_, i) => `<a href="${links[i]}" target="_blank" rel="noopener noreferrer">${links[i].replace(/^https?:\/\//, '')}</a>`);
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
  if (!replaying) { chatLog.push({ u: text }); saveLog(); }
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
// Reply suggestions under the latest answer. Clicking one sends it; a new turn clears them.
function suggChips(el, items) {
  const w = document.createElement('div'); w.className = 'chips sugg';
  for (const it of items) {
    const b = document.createElement('button'); b.type = 'button'; b.className = 'chip'; b.innerHTML = `${icon('zap')}<span></span>`;
    b.querySelector('span').textContent = it.label;
    b.addEventListener('click', () => { if (busy) return; voice.interrupt(); send(it.text); });
    w.append(b);
  }
  el.append(w); scrollDown();
}
function clearSuggestions() { document.querySelectorAll('.sugg').forEach(x => x.remove()); }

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
  if (d.kind) card.dataset.kind = d.kind;
  card.innerHTML = cardHTML(d, false);
  if (d.undo) {
    const acts = document.createElement('div'); acts.className = 'acts';
    const b = document.createElement('button'); b.type = 'button'; b.className = 'undo'; b.innerHTML = `${icon('undo')}Undo`;
    b.title = 'Put it back where it was (you confirm on a card)';
    b.addEventListener('click', () => { if (busy) return; acts.remove(); runAction(d.action_id, 'undo', null); });
    acts.append(b); card.append(acts);
    setTimeout(() => acts.remove(), UNDO_FOR_MS);
  }
}

// An email the user can paste: editable text, Copy and Open-in-email. Nothing is sent from here.
function addDraft(el, d) {
  const card = document.createElement('div'); card.className = 'card draft';
  const theirsLabel = d.zone_note ? `<span class="badge mute">${esc(d.zone_note)}</span>` : '';
  const yours = (d.options || []).filter(o => o.yours).map(o => esc(o.yours)).join('<br>');
  card.innerHTML = `<h3><span class="dt">${icon('mail')}${esc(d.title)}</span>${theirsLabel}</h3>`
    + (d.to ? `<div class="row"><b>To</b><span>${esc(d.to)}</span></div>` : '')
    + `<div class="row"><b>Subject</b><span>${esc(d.subject)}</span></div>`
    + (yours ? `<div class="row"><b>Your time</b><span>${yours}</span></div>` : '')
    + `<textarea class="dbody" spellcheck="true" aria-label="Email text"></textarea>`
    + `<div class="acts"><button type="button" class="pri" data-d="copy">${icon('copy')}Copy</button><a class="btn" data-d="mail" target="_blank" rel="noopener">${icon('mail')}Open in email</a></div>`;
  const body = card.querySelector('.dbody'), mail = card.querySelector('[data-d=mail]'), copy = card.querySelector('[data-d=copy]');
  body.value = d.body || '';
  const fit = () => { body.style.height = 'auto'; body.style.height = Math.min(body.scrollHeight + 2, 340) + 'px'; };
  const href = () => { mail.href = `mailto:${encodeURIComponent(d.to || '')}?subject=${encodeURIComponent(d.subject || '')}&body=${encodeURIComponent(body.value)}`; };
  body.addEventListener('input', () => { fit(); href(); });
  copy.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(body.value); }
    catch (e) { body.select(); document.execCommand('copy'); }
    copy.innerHTML = `${icon('check')}Copied`; copy.classList.add('done');
    setTimeout(() => { copy.innerHTML = `${icon('copy')}Copy`; copy.classList.remove('done'); }, 1800);
  });
  href();
  el.append(card); requestAnimationFrame(fit); scrollDown();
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
  constructor(el, retry, record = []) {
    this.el = el; this.retry = retry; this.textEl = null; this.buf = ''; this.trace = null; this.done = false; this.spoken = []; this.summary = ''; this.failed = '';
    this.record = record;
    if (record) { chatLog.push({ e: record }); }
    this.typing = document.createElement('div'); this.typing.className = 'typing'; this.typing.setAttribute('aria-label', 'Thinking');
    this.typing.innerHTML = '<i></i><i></i><i></i>';
    el.append(this.typing);
  }
  stopTyping() { if (this.typing) { this.typing.remove(); this.typing = null; } }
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
    if (type !== 'done') this.stopTyping();
    if (this.record && !replaying && type !== 'suggest') {
      if (type === 'text' && this.record.length && this.record[this.record.length - 1][0] === 'text') {
        const last = this.record[this.record.length - 1][1];
        this.record[this.record.length - 1][1] = { text: (last.text ?? last.delta ?? '') + (d.delta ?? d.text ?? '') };
      } else this.record.push([type, d]);
      if (type === 'done' || type === 'error') saveLog();
    }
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
      case 'confirm': this.textEl = null; this.summary = cardSummary(d); this.card = d; return addCard(this.el, d);
      case 'suggest': this.suggest = d.items || []; return suggChips(this.el, this.suggest);
      case 'draft': this.textEl = null; this.summary = "I've drafted an email with a few times. Copy it when you're ready."; return addDraft(this.el, d);
      case 'action_update': return updateCard(this.el, d);
      case 'refresh_upcoming': week.refresh(); return loadUpcoming();
      case 'error': this.textEl = null; this.failed = d.message || 'Something went wrong.'; return errorBox(this.el, this.failed, this.retry);
      case 'done': this.done = true; this.stopTyping(); return;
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
  turn.stopTyping();
  saveLog();
}

async function send(text, ref = null, { echo = true } = {}) {
  text = String(text).trim();
  if (!text || busy) return;
  voice.hush();
  clearSuggestions();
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
  clearSuggestions();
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

// The user dragged a meeting in the week view: the server puts up a move card, no model call.
async function moveTo(uid, date, time, said) {
  if (busy) return;
  voice.hush();
  setBusy(true);
  addUser(said);
  const turn = new Turn(botEl(), () => moveTo(uid, date, time, said));
  await stream('/api/move', { session_id: sessionId, uid, date, time }, turn);
  voice.speakTurn(turn);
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
  const what = { book: 'confirmation', reschedule: 'move', cancel: 'cancellation', cancel_many: 'cancellation', ooo: 'out-of-office' }[d.kind] || 'confirmation';
  return `I've put a ${what} card up${when ? ` for ${when}` : ''}.`;
}
function speakable(text) {
  return plain(text)
    .replace(/(\d)\s*[–-]\s*(\d)/g, '$1 to $2')
    .replace(/\s*[·•]\s*/g, ', ')
    .replace(/\p{Extended_Pictographic}/gu, '')
    .replace(/\s+/g, ' ').trim();
}

// Words that end voice mode when said on their own.
const STOP_WORDS = /^(?:ok(?:ay)?[,\s]+)?(?:stop(?: listening| talking)?|end(?: hands[- ]free| voice(?: mode)?)?|that'?s all|that is all|goodbye|bye|i'?m done|never ?mind|cancel hands[- ]free)[.!\s]*(?:thanks?(?: you)?)?[.!\s]*$/i;
const MAX_MISSES = 3; // silent rounds in a row before voice mode pauses

// Voice: the mic button dictates one message. Voice mode (the Talk button) is a full-screen
// conversation: listen, send on pause, read the reply aloud, listen again, until you say stop.
const voice = (() => {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const synth = 'speechSynthesis' in window ? window.speechSynthesis : null;
  const mic = $('#mic'), speakBtn = $('#speak'), talkBtn = $('#handsfree');
  const vm = $('#vm'), orb = $('#orb'), vmState = $('#vmState'), vmYou = $('#vmYou'), vmBot = $('#vmBot'),
    vmCard = $('#vmCard'), vmSugg = $('#vmSugg'), vmMute = $('#vmMute');
  const PLACEHOLDER = 'Book, move or cancel a meeting…';
  let on = store.get('cal.speak') === '1' && !!synth;
  let rec = null, base = '';
  let free = false, paused = false, misses = 0, resumeTimer = null;
  let meter = null; // { stream, ctx, raf }

  function paintSpeaker() {
    speakBtn.setAttribute('aria-pressed', String(on));
    speakBtn.innerHTML = icon(on ? 'vol' : 'mute');
    const what = on ? 'Stop reading replies aloud' : 'Read replies aloud';
    speakBtn.setAttribute('aria-label', what);
    speakBtn.title = Recognition ? what : `${what}. Voice input needs Chrome or Edge; this browser has no speech recognition, so the mic is hidden.`;
  }
  function state(name, label) {
    if (!free) return;
    vm.dataset.state = name;
    vmState.textContent = label;
  }
  function hush() { if (synth) synth.cancel(); }
  function say(text, then, force = false) {
    if (!(on || free || force) || !synth || !text) { if (then) then(); return; }
    hush();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = navigator.language || 'en-US';
    u.rate = mode === 'fun' ? 1.05 : 1;
    u.onboundary = () => { if (free) orb.style.setProperty('--lvl', (0.45 + Math.random() * 0.55).toFixed(2)); };
    if (then) {
      // Chrome sometimes never fires onend on long utterances: fall back on a generous estimate.
      let fired = false;
      const done = () => { if (!fired) { fired = true; clearTimeout(guard); orb.style.setProperty('--lvl', '0'); then(); } };
      const guard = setTimeout(done, 4000 + text.length * 90);
      u.onend = u.onerror = done;
    }
    state('speaking', 'Speaking…');
    synth.speak(u);
  }
  // Voice mode: listen again once the reply has been read out.
  function resume() {
    clearTimeout(resumeTimer);
    if (!free || paused) return;
    resumeTimer = setTimeout(() => { if (free && !paused && !busy && !rec) start(); }, 350);
  }
  function speakTurn(turn) {
    if (free) showTurn(turn);
    if (!(on || free)) return;
    const words = turn.spoken.map(speakable).filter(Boolean).join(' ');
    say(words || speakable(turn.summary) || speakable(turn.failed), free ? resume : null);
  }
  function stopListening() { if (rec) rec.stop(); }
  // Stop listening without sending what was heard (a chip or card button was clicked instead).
  function interrupt() {
    clearTimeout(resumeTimer);
    hush();
    if (rec) { rec.onend = null; try { rec.abort(); } catch (e) { /* already stopped */ } finish(); }
    if (free) { vmYou.textContent = ''; state('thinking', 'Thinking…'); }
  }

  // ---- what the overlay shows: your words, the reply, a pending card, suggestions
  function showTurn(turn) {
    const text = turn.spoken.map(s => plain(s)).filter(Boolean).join(' ') || turn.summary || turn.failed || '';
    vmBot.textContent = text;
    vmBot.classList.toggle('bad', !!turn.failed && !turn.spoken.join('').trim());
    const card = turn.card && cards.get(turn.card.action_id);
    if (card && !card.dataset.state) {
      const rows = (turn.card.rows || []).slice(0, 3).map(r => `<div><span>${esc(r[0])}</span><b>${esc(r[1])}</b></div>`).join('');
      vmCard.innerHTML = `<div class="vm-ctitle">${esc(turn.card.title)}</div>${rows}
        <div class="vm-cacts"><button type="button" class="vm-yes" data-act="confirm">${esc(turn.card.confirm_label || 'Confirm')}</button>
        <button type="button" data-act="dismiss">${esc(turn.card.dismiss_label || 'Not now')}</button></div>
        <div class="vm-chint">or just say “yes”</div>`;
      vmCard.classList.toggle('danger', !!turn.card.danger);
      vmCard.hidden = false;
      vmCard.onclick = e => {
        const b = e.target.closest('[data-act]');
        if (!b || busy) return;
        interrupt(); vmCard.hidden = true;
        const real = card.querySelector(`[data-act="${b.dataset.act}"]`);
        if (real) real.click();
      };
    } else vmCard.hidden = true;
    vmSugg.innerHTML = '';
    for (const it of turn.suggest || []) {
      const b = document.createElement('button'); b.type = 'button'; b.className = 'vm-chip'; b.textContent = it.label;
      b.addEventListener('click', () => { if (busy) return; interrupt(); vmCard.hidden = true; vmSugg.innerHTML = ''; vmYou.textContent = it.text; send(it.text); });
      vmSugg.append(b);
    }
  }

  // ---- a live level meter for the orb (optional: the orb still breathes without it)
  async function startMeter() {
    if (meter || !navigator.mediaDevices?.getUserMedia) return;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
      if (!free) { stream.getTracks().forEach(t => t.stop()); return; }
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const an = ctx.createAnalyser(); an.fftSize = 512;
      ctx.createMediaStreamSource(stream).connect(an);
      const buf = new Uint8Array(an.fftSize);
      meter = { stream, ctx, raf: 0 };
      const tick = () => {
        an.getByteTimeDomainData(buf);
        let sum = 0; for (const v of buf) { const x = (v - 128) / 128; sum += x * x; }
        const lvl = Math.min(1, Math.sqrt(sum / buf.length) * 6);
        if (vm.dataset.state === 'listening') orb.style.setProperty('--lvl', lvl.toFixed(2));
        meter.raf = requestAnimationFrame(tick);
      };
      tick();
    } catch (e) { /* no permission for the meter: recognition may still work */ }
  }
  function stopMeter() {
    if (!meter) return;
    cancelAnimationFrame(meter.raf);
    meter.stream.getTracks().forEach(t => t.stop());
    meter.ctx.close().catch(() => {});
    meter = null;
    orb.style.setProperty('--lvl', '0');
  }

  function pause(label) {
    paused = true;
    clearTimeout(resumeTimer);
    if (rec) { rec.onend = null; try { rec.abort(); } catch (e) { /* stopped */ } finish(); }
    vmMute.setAttribute('aria-pressed', 'true'); vmMute.setAttribute('aria-label', 'Resume listening');
    state('paused', label || 'Paused · tap the orb to talk');
  }
  function unpause() {
    paused = false; misses = 0;
    vmMute.setAttribute('aria-pressed', 'false'); vmMute.setAttribute('aria-label', 'Pause listening');
    hush();
    if (!busy) start();
  }

  function setFree(value, note) {
    free = value && !!Recognition;
    clearTimeout(resumeTimer);
    talkBtn.setAttribute('aria-pressed', String(free));
    misses = 0; paused = false;
    if (free) {
      vm.hidden = false; document.body.classList.add('vm-open');
      vmYou.textContent = ''; vmBot.textContent = 'Hi! What should we do with your calendar?'; vmCard.hidden = true; vmSugg.innerHTML = '';
      vmMute.setAttribute('aria-pressed', 'false');
      hush(); startMeter();
      state('listening', 'Listening…');
      if (!busy) start();
      setTimeout(() => $('#vmEnd').focus(), 50);
    } else {
      if (rec) { rec.onend = null; try { rec.abort(); } catch (e) { /* stopped */ } finish(); }
      stopMeter();
      vm.hidden = true; document.body.classList.remove('vm-open');
      if (note) { input.placeholder = note; setTimeout(() => { input.placeholder = PLACEHOLDER; }, 5000); }
    }
  }
  function finish() {
    rec = null;
    mic.classList.remove('on'); mic.setAttribute('aria-pressed', 'false'); mic.setAttribute('aria-label', 'Speak a message');
  }

  function start() {
    hush();
    if (rec) return;
    rec = new Recognition();
    rec.lang = navigator.language || 'en-US';
    rec.interimResults = true;
    rec.continuous = false;
    base = !free && input.value.trim() ? input.value.trim() + ' ' : '';
    let finalText = '', blocked = '';
    if (!free) { mic.classList.add('on'); mic.setAttribute('aria-pressed', 'true'); mic.setAttribute('aria-label', 'Stop listening'); }
    else vmYou.textContent = '';
    state('listening', 'Listening…');
    rec.onresult = e => {
      let interim = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i];
        if (r.isFinal) finalText += r[0].transcript; else interim += r[0].transcript;
      }
      if (free) vmYou.textContent = finalText + interim;
      else { input.value = base + finalText + interim; autosize(); }
    };
    rec.onerror = e => {
      const why = { 'not-allowed': 'Microphone access is blocked. Allow it in the address bar and try again.',
        'service-not-allowed': 'Microphone access is blocked. Allow it in the address bar and try again.',
        'no-speech': free ? '' : "I didn't hear anything. Click the mic and try again.",
        'audio-capture': 'No microphone found.',
        'network': "Speech recognition couldn't reach its service." }[e.error];
      if (e.error !== 'no-speech' && e.error !== 'aborted') blocked = why || 'Voice input stopped.';
      if (why && !free) input.placeholder = why;
    };
    rec.onend = () => {
      finish();
      const heard = finalText.trim(), text = (base + finalText).trim();
      if (free && blocked) { pause(blocked); return; }
      if (free && STOP_WORDS.test(heard)) {
        setFree(false);
        say('Okay, talk soon.', null, true);
        return;
      }
      if (heard && !busy) {
        misses = 0;
        if (!free) { input.value = ''; autosize(); }
        state('thinking', 'Thinking…');
        vmCard.hidden = true; vmSugg.innerHTML = '';
        send(text);
      } else if (free) {
        if (++misses >= MAX_MISSES) pause("Paused: I didn't hear anything. Tap the orb to talk.");
        else resume();
      }
      if (!free) setTimeout(() => { input.placeholder = PLACEHOLDER; }, 4000);
    };
    try { rec.start(); } catch (e) { finish(); }
  }
  function listen() {
    hush();
    if (rec) return stopListening();
    start();
  }

  if (Recognition) {
    mic.hidden = false; mic.addEventListener('click', listen);
    talkBtn.hidden = false; talkBtn.addEventListener('click', () => setFree(!free));
    $('#vmEnd').addEventListener('click', () => setFree(false));
    $('#vmClose').addEventListener('click', () => setFree(false));
    vmMute.addEventListener('click', () => (paused ? unpause() : pause()));
    // Tap the orb: talk now (cuts off a reply being read, or wakes a paused session).
    orb.addEventListener('click', () => {
      if (busy) return;
      if (paused) return unpause();
      if (vm.dataset.state === 'speaking') { hush(); clearTimeout(resumeTimer); start(); }
    });
    // Chrome stops recognition in background tabs: pause instead of looping on errors.
    document.addEventListener('visibilitychange', () => { if (document.hidden && free && !paused) pause('Paused while the tab was hidden. Tap the orb to talk.'); });
  }
  if (synth) {
    speakBtn.addEventListener('click', () => { on = !on; store.set('cal.speak', on ? '1' : '0'); if (!on) hush(); paintSpeaker(); });
    paintSpeaker();
  } else if (!Recognition) {
    speakBtn.hidden = true;
  } else {
    speakBtn.disabled = true; speakBtn.title = "This browser can't read replies aloud.";
  }
  return { hush, speakTurn, stopListening, interrupt, setFree, isFree: () => free, isPaused: () => paused, stopWords: STOP_WORDS };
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
        const live = b.start ? soonState(b.start, b.end) : 'later';
        const pill = live === 'now' ? '<span class="live">Now</span>' : live === 'soon' ? '<span class="live soon">Soon</span>' : '';
        html += `<div class="ri${fresh ? ' new' : ''}" style="--c:${hue(b.title + b.who)}" data-uid="${esc(b.uid)}" data-ref="${esc(b.ref)}" tabindex="0" role="button" aria-label="${esc(b.title)} with ${esc(b.who)}, ${esc(b.time_label)}. Open details"><div><span class="rt">${esc(b.time_label)}${pill}</span>${esc(b.title)}<small>${esc(b.who)}${b.duration ? ` · ${esc(b.duration)} min` : ''}</small></div>`
          + `<div class="x"><button type="button" data-do="move" title="Move" aria-label="Move ${esc(b.title)}">${icon('clock')}</button><button type="button" data-do="cancel" title="Cancel" aria-label="Cancel ${esc(b.title)}">${icon('x')}</button></div></div>`;
      }
      html += '</div>';
    }
    list.innerHTML = html || '<p class="none">Nothing in the next two weeks. Enjoy the quiet.</p>';
    soon.setItems(data.groups.flatMap(g => g.items));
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

// ---------------------------------------------------------------- week view with drag to move

const week = (() => {
  const sheet = $('#week'), scrim = $('#weekScrim'), grid = $('#weekGrid');
  const PX = 0.9; // pixels per minute: 54px an hour
  let data = null, opener = null, drag = null;
  const freeCache = new Map();

  const clock = m => {
    const h = Math.floor(m / 60), mm = String(m % 60).padStart(2, '0');
    if (data && data.hour24) return `${String(h).padStart(2, '0')}:${mm}`;
    return `${h % 12 || 12}:${mm} ${h < 12 ? 'AM' : 'PM'}`;
  };
  const hourLabel = h => data.hour24 ? `${String(h).padStart(2, '0')}:00` : `${h % 12 || 12} ${h < 12 || h === 24 ? 'AM' : 'PM'}`;
  const toMin = t => { const [h, m] = t.split(':').map(Number); return h * 60 + m; };

  async function open() {
    if (!sheet.hidden) return;
    opener = document.activeElement;
    sheet.hidden = false; scrim.hidden = false;
    document.body.classList.add('modal');
    $('#weekClose').focus();
    await load(data ? data.start : null);
  }
  function close() {
    if (sheet.hidden) return;
    endDrag();
    sheet.hidden = true; scrim.hidden = true;
    document.body.classList.remove('modal');
    if (opener && opener.focus) opener.focus();
  }
  async function load(start) {
    try {
      const res = await fetch('/api/week' + (start ? `?start=${encodeURIComponent(start)}` : ''));
      const d = await res.json();
      if (!res.ok) throw new Error(d.error || `Server answered ${res.status}`);
      data = d; freeCache.clear(); render();
    } catch (e) {
      grid.innerHTML = '';
      const p = document.createElement('p'); p.className = 'none'; p.textContent = `Couldn't load the week. ${e.message || ''}`;
      grid.append(p);
    }
  }
  function render() {
    const [h0, h1] = data.hours, height = (h1 - h0) * 60 * PX;
    $('#weekLabel').textContent = `${data.label} · ${data.tz}`;
    let html = `<div class="wcols" style="--h:${height}px;--hr:${60 * PX}px"><div class="whours"><div class="wdh"></div><div class="wbody">`;
    for (let h = h0 + 1; h < h1; h++) html += `<span style="top:${(h - h0) * 60 * PX}px">${hourLabel(h)}</span>`;
    html += '</div></div>';
    for (const d of data.days) {
      const cls = ['wday', d.today && 'today', d.weekend && 'weekend', d.past && 'past'].filter(Boolean).join(' ');
      html += `<div class="${cls}" data-date="${esc(d.date)}"><div class="wdh"><span>${esc(d.dow)}</span><b>${esc(d.dom)}</b>${d.ooo ? `<em title="Out of office">Out · ${esc(d.ooo)}</em>` : ''}</div><div class="wbody">`;
      if (d.ooo) html += '<div class="wooo" aria-hidden="true"></div>';
      if (d.date === data.now.date) {
        const t = (data.now.minutes - h0 * 60) * PX;
        if (t >= 0 && t <= height) html += `<div class="wnow" style="top:${t}px" aria-hidden="true"></div>`;
      }
      for (const b of d.items) {
        const top = Math.max(0, (b.top - h0 * 60) * PX), h = Math.max(16, b.minutes * PX - 2);
        const cls2 = ['wev', b.past && 'past', b.pending && 'pending', h < 36 && 'tiny'].filter(Boolean).join(' ');
        const hint = b.past ? '. Press Enter for details' : '. Drag to move, or press Enter for details';
        html += `<div class="${cls2}" tabindex="0" role="button" data-uid="${esc(b.uid)}" data-ref="${esc(b.ref)}" data-title="${esc(b.title)}" data-min="${b.minutes}" style="top:${top}px;height:${h}px;--c:${hue(b.title + b.who)}" aria-label="${esc(b.title)} with ${esc(b.who)}, ${esc(d.dow)} ${esc(b.time_label)}${hint}"><b>${esc(b.title)}</b><span>${esc(b.time_label)} · ${esc(b.who)}</span></div>`;
      }
      html += '</div></div>';
    }
    grid.innerHTML = html + '</div>';
    const now = grid.querySelector('.wnow') || grid.querySelector('.wev');
    const body = grid.querySelector('.wcols');
    if (now && body) grid.scrollTop = Math.max(0, now.offsetTop - 120);
  }

  async function freeFor(uid) {
    if (freeCache.has(uid)) return freeCache.get(uid);
    const res = await fetch(`/api/week/free?uid=${encodeURIComponent(uid)}&start=${encodeURIComponent(data.start)}`);
    const d = await res.json();
    if (!res.ok) throw new Error(d.error || `Server answered ${res.status}`);
    const byDay = new Map();
    for (const s of d.slots) { if (!byDay.has(s.date)) byDay.set(s.date, []); byDay.get(s.date).push(toMin(s.time)); }
    const out = { minutes: d.minutes, byDay };
    freeCache.set(uid, out);
    return out;
  }
  function paintFree(free) {
    const h0 = data.hours[0] * 60;
    for (const col of grid.querySelectorAll('.wday')) {
      const starts = free.byDay.get(col.dataset.date) || [];
      const ranges = [];
      for (const m of starts) { // merge overlapping slot spans into shaded blocks
        const last = ranges[ranges.length - 1];
        if (last && m <= last[1]) last[1] = Math.max(last[1], m + free.minutes); else ranges.push([m, m + free.minutes]);
      }
      const body = col.querySelector('.wbody');
      for (const [a, b] of ranges) {
        const f = document.createElement('div'); f.className = 'wfree';
        f.style.top = `${(a - h0) * PX}px`; f.style.height = `${(b - a) * PX}px`;
        body.prepend(f);
      }
    }
    grid.classList.add('dragging');
  }
  function endDrag() {
    if (!drag) return;
    if (drag.ghost) drag.ghost.remove();
    drag.ev.classList.remove('lifted');
    grid.querySelectorAll('.wfree').forEach(x => x.remove());
    grid.classList.remove('dragging', 'loading');
    drag = null;
  }
  function locate(e) {
    const col = document.elementsFromPoint(e.clientX, e.clientY).map(x => x.closest && x.closest('.wday')).find(Boolean);
    if (!col || !drag.free) return null;
    const body = col.querySelector('.wbody');
    const y = e.clientY - body.getBoundingClientRect().top - drag.grabY;
    const want = data.hours[0] * 60 + y / PX;
    const starts = drag.free.byDay.get(col.dataset.date) || [];
    let best = null;
    for (const m of starts) if (best === null || Math.abs(m - want) < Math.abs(best - want)) best = m;
    if (best === null || Math.abs(best - want) > 60) return { col, body, minute: Math.round(want / 15) * 15, ok: false };
    return { col, body, minute: best, ok: true };
  }

  grid.addEventListener('pointerdown', e => {
    const ev = e.target.closest('.wev');
    if (!ev || e.button !== 0) return;
    if (ev.classList.contains('past') || busy) { drag = null; return; }
    e.preventDefault();
    try { ev.setPointerCapture(e.pointerId); } catch (err) { /* synthetic or already released pointer */ }
    drag = { ev, uid: ev.dataset.uid, x: e.clientX, y: e.clientY, grabY: e.clientY - ev.getBoundingClientRect().top,
             moved: false, free: null, ghost: null, spot: null };
    const mine = drag;
    freeFor(ev.dataset.uid).then(f => { if (drag === mine) { mine.free = f; if (mine.moved) paintFree(f); } })
      .catch(err => { if (drag === mine) { endDrag(); $('#weekFoot').textContent = `Couldn't check free times. ${err.message || ''}`; } });
  });
  grid.addEventListener('pointermove', e => {
    if (!drag) return;
    if (!drag.moved) {
      if (Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 6) return;
      drag.moved = true;
      drag.ev.classList.add('lifted');
      drag.ghost = drag.ev.cloneNode(true);
      drag.ghost.classList.remove('lifted'); drag.ghost.classList.add('ghost');
      drag.ghost.removeAttribute('tabindex'); drag.ghost.setAttribute('aria-hidden', 'true');
      if (drag.free) paintFree(drag.free); else grid.classList.add('loading');
    }
    const spot = locate(e);
    drag.spot = spot;
    if (!spot) { drag.ghost.remove(); return; }
    if (drag.ghost.parentElement !== spot.body) spot.body.append(drag.ghost);
    drag.ghost.style.top = `${(spot.minute - data.hours[0] * 60) * PX}px`;
    drag.ghost.classList.toggle('bad', !spot.ok);
    drag.ghost.querySelector('span').textContent = spot.ok ? `${clock(spot.minute)} · free` : 'Not free here';
  });
  grid.addEventListener('click', e => { const ev = e.target.closest('.wev.past'); if (ev) pick(ev); });
  grid.addEventListener('pointerup', e => {
    if (!drag) return;
    const { ev, uid, moved, spot } = drag;
    endDrag();
    if (!moved) return pick(ev);
    if (!spot || !spot.ok) return;
    const day = data.days.find(d => d.date === spot.col.dataset.date);
    const time = `${String(Math.floor(spot.minute / 60)).padStart(2, '0')}:${String(spot.minute % 60).padStart(2, '0')}`;
    close();
    moveTo(uid, spot.col.dataset.date, time, `Move ${ev.dataset.title} to ${day.dow} ${day.dom} at ${clock(spot.minute)} (dragged in the week view)`);
  });
  grid.addEventListener('pointercancel', endDrag);
  grid.addEventListener('keydown', e => {
    const ev = e.target.closest('.wev');
    if (ev && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); pick(ev); }
  });
  function pick(ev) { // a click (no drag): show its details, with Join, Move and Cancel
    details.open(ev.dataset.uid);
  }

  $('#weekBtn').addEventListener('click', open);
  $('#weekClose').addEventListener('click', close);
  scrim.addEventListener('click', close);
  $('#weekPrev').addEventListener('click', () => data && load(data.prev));
  $('#weekNext').addEventListener('click', () => data && load(data.next));
  $('#weekToday').addEventListener('click', () => load(null));
  return { open, close, isOpen: () => !sheet.hidden, refresh: () => { if (!sheet.hidden && data) load(data.start); }, cancelDrag: endDrag };
})();

// ---------------------------------------------------------------- meeting details popover

const details = (() => {
  const box = $('#details'), scrim = $('#detScrim'), body = $('#detBody');
  let opener = null, current = null;
  async function open(uid) {
    opener = document.activeElement;
    week.close(); closeRail();
    box.hidden = false; scrim.hidden = false;
    $('#detTitle').textContent = 'Meeting'; $('#detWhen').textContent = '';
    body.innerHTML = '<p class="none"><span class="spin" aria-hidden="true"></span> Loading…</p>';
    $('#detClose').focus();
    try {
      const res = await fetch(`/api/bookings/${encodeURIComponent(uid)}`);
      const d = await res.json();
      if (!res.ok) throw new Error(d.error || `Server answered ${res.status}`);
      current = d; render(d);
    } catch (e) {
      body.innerHTML = ''; const p = document.createElement('p'); p.className = 'none'; p.textContent = `Couldn't load that meeting. ${e.message || ''}`; body.append(p);
    }
  }
  function close() {
    if (box.hidden) return;
    box.hidden = true; scrim.hidden = true; current = null;
    if (opener && opener.focus && document.contains(opener)) opener.focus();
  }
  function render(d) {
    $('#detTitle').textContent = d.title;
    $('#detWhen').textContent = d.when;
    box.style.setProperty('--c', hue(d.title + d.attendees.map(a => a.name || a.email).join(', ')));
    const status = d.status !== 'accepted' ? `<span class="badge ${d.status === 'cancelled' || d.status === 'rejected' ? 'bad' : 'mute'}">${esc(d.status)}</span>` : '';
    const live = soonState(d.start, d.end);
    let html = '';
    if (d.join && !d.past) html += `<div class="djoin"><a class="pri btn" href="${esc(d.join)}" target="_blank" rel="noopener noreferrer">${icon('video')}${live === 'now' ? 'Join now' : 'Join call'}</a><button type="button" data-dt="copy">${icon('link')}Copy link</button>${status}</div>`;
    else if (status) html += `<div class="djoin">${status}</div>`;
    if (d.place) html += `<div class="drow">${icon('pin')}<span>${esc(d.place)}${d.minutes ? ` · ${esc(d.minutes)} min` : ''}</span></div>`;
    for (const a of d.attendees) {
      html += `<div class="drow">${icon('user')}<span><b>${esc(a.name || a.email)}</b>${a.email ? ` <a href="mailto:${esc(a.email)}">${esc(a.email)}</a>` : ''}${a.their_time ? `<small>${esc(a.their_time)}</small>` : ''}</span></div>`;
    }
    if (d.guests.length) html += `<div class="drow">${icon('user')}<span>Guests: ${d.guests.map(esc).join(', ')}</span></div>`;
    if (d.notes) html += `<div class="drow">${icon('note')}<span class="dnotes">${esc(d.notes)}</span></div>`;
    const emails = d.attendees.map(a => a.email).filter(Boolean);
    html += '<div class="acts">';
    if (d.can_change) html += `<button type="button" class="pri" data-dt="move">${icon('clock')}Move</button><button type="button" data-dt="cancel">${icon('x')}Cancel</button>`;
    if (emails.length) html += `<a class="btn" href="mailto:${emails.map(encodeURIComponent).join(',')}?subject=${encodeURIComponent(d.title)}">${icon('mail')}Email ${emails.length > 1 ? 'everyone' : (d.attendees[0].name || 'them').split(' ')[0]}</a>`;
    html += '</div>';
    body.innerHTML = html;
  }
  body.addEventListener('click', async e => {
    const b = e.target.closest('[data-dt]');
    if (!b || !current) return;
    const d = current;
    if (b.dataset.dt === 'copy') {
      try { await navigator.clipboard.writeText(d.join); } catch (err) { /* clipboard blocked */ }
      b.innerHTML = `${icon('check')}Copied`; setTimeout(() => { b.innerHTML = `${icon('link')}Copy link`; }, 1600);
      return;
    }
    if (busy) return;
    close();
    send(`${b.dataset.dt === 'move' ? 'Move' : 'Cancel'} ${d.ref}`, d.uid);
  });
  $('#detClose').addEventListener('click', close);
  scrim.addEventListener('click', close);
  return { open, close, isOpen: () => !box.hidden };
})();

// ---------------------------------------------------------------- "starting soon" bar and reminders

function soonState(startIso, endIso, now = Date.now()) {
  const start = Date.parse(startIso), end = Date.parse(endIso);
  if (now >= end) return 'over';
  if (now >= start) return 'now';
  if (start - now <= 10 * 60000) return 'soon';
  return 'later';
}
const soon = (() => {
  const bar = $('#soon'), bell = $('#bell');
  const REMIND_MS = 5 * 60000;
  let items = [], timer = null;
  let on = store.get('cal.remind') === '1' && 'Notification' in window && Notification.permission === 'granted';
  const sent = new Set(JSON.parse(store.get('cal.reminded') || '[]'));

  function paint() {
    bell.setAttribute('aria-pressed', String(on));
    bell.innerHTML = icon(on ? 'bell' : 'bell-off');
    const what = on ? 'Reminders on: a notification 5 minutes before each meeting' : 'Remind me 5 minutes before meetings';
    bell.title = what; bell.setAttribute('aria-label', what);
  }
  async function toggle() {
    if (!('Notification' in window)) { bell.title = "This browser can't show notifications."; return; }
    if (!on && Notification.permission !== 'granted') {
      const answer = await Notification.requestPermission();
      if (answer !== 'granted') { bell.title = 'Notifications are blocked. Allow them in the address bar to get reminders.'; return; }
    }
    on = !on; store.set('cal.remind', on ? '1' : '0'); paint(); tick();
  }
  function setItems(list) { items = list; tick(); }
  function tick() {
    clearTimeout(timer);
    timer = setTimeout(tick, 20000);
    const now = Date.now();
    const next = items.filter(b => ['now', 'soon'].includes(soonState(b.start, b.end, now))).sort((a, b) => Date.parse(a.start) - Date.parse(b.start))[0];
    if (!next) { bar.hidden = true; bar.innerHTML = ''; }
    else {
      const mins = Math.max(0, Math.round((Date.parse(next.start) - now) / 60000));
      const when = soonState(next.start, next.end, now) === 'now' ? 'On now' : mins <= 0 ? 'Starting now' : `In ${mins} min`;
      bar.style.setProperty('--c', hue(next.title + next.who));
      bar.innerHTML = `<span class="sdot" aria-hidden="true"></span><span class="swhen">${esc(when)}</span><button type="button" class="stitle" data-uid="${esc(next.uid)}">${esc(next.title)} <small>${esc(next.who)}</small></button>`
        + (next.join ? `<a class="pri btn" href="${esc(next.join)}" target="_blank" rel="noopener noreferrer">${icon('video')}Join</a>` : '');
      bar.hidden = false;
    }
    if (!on) return;
    for (const b of items) {
      const lead = Date.parse(b.start) - now;
      if (lead > 0 && lead <= REMIND_MS && !sent.has(b.uid + b.start)) {
        sent.add(b.uid + b.start);
        store.set('cal.reminded', JSON.stringify([...sent].slice(-50)));
        try {
          const n = new Notification(`${b.title} in ${Math.max(1, Math.round(lead / 60000))} min`, { body: `${b.time_label} with ${b.who}${b.join ? ' · click to join' : ''}`, tag: b.uid });
          n.onclick = () => { window.focus(); if (b.join) window.open(b.join, '_blank', 'noopener'); n.close(); };
        } catch (e) { /* some browsers only allow notifications from a service worker */ }
      }
    }
  }
  bar.addEventListener('click', e => { const t = e.target.closest('.stitle'); if (t) details.open(t.dataset.uid); });
  if ('Notification' in window) bell.addEventListener('click', toggle); else bell.hidden = true;
  paint();
  return { setItems, tick };
})();

// ---------------------------------------------------------------- theme: system, light or dark

const theme = (() => {
  const btn = $('#theme');
  const ORDER = ['dark', 'light', 'system'];
  const ICON = { system: 'auto', light: 'sun', dark: 'moon' };
  const LABEL = { system: 'match system', light: 'light', dark: 'dark' };
  const sysDark = window.matchMedia('(prefers-color-scheme: dark)');
  if (store.get('cal.themeV') !== '2') { store.set('cal.theme', 'dark'); store.set('cal.themeV', '2'); } // black is the new default
  let current = ORDER.includes(store.get('cal.theme')) ? store.get('cal.theme') : 'dark';
  function apply() {
    if (current === 'system') delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = current;
    document.documentElement.classList.toggle('is-dark', current === 'dark' || (current === 'system' && sysDark.matches));
    btn.innerHTML = icon(ICON[current]);
    btn.title = `Theme: ${LABEL[current]} (click to change)`; btn.setAttribute('aria-label', `Theme: ${LABEL[current]}`);
  }
  function next() { current = ORDER[(ORDER.indexOf(current) + 1) % ORDER.length]; store.set('cal.theme', current); apply(); }
  btn.addEventListener('click', next);
  sysDark.addEventListener('change', apply);
  apply();
  return { next, get: () => current };
})();

// ---------------------------------------------------------------- 3D tilt on cards

// Cards lean toward the pointer with a soft highlight where it is. Off for touch and reduced motion.
(() => {
  if (!window.matchMedia('(hover: hover) and (pointer: fine)').matches) return;
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const SEL = '.card, .ag, .brief, .ri, .vm-card';
  const MAX = 6; // degrees
  let active = null;
  function reset(el) { el.style.removeProperty('--rx'); el.style.removeProperty('--ry'); el.classList.remove('tilting'); }
  document.addEventListener('pointermove', e => {
    const el = e.target.closest && e.target.closest(SEL);
    if (active && active !== el) { reset(active); active = null; }
    if (!el || el.closest('.wgrid')) return;
    const r = el.getBoundingClientRect();
    const x = (e.clientX - r.left) / r.width, y = (e.clientY - r.top) / r.height;
    const k = el.classList.contains('ri') ? 0.5 : 1;
    el.style.setProperty('--rx', `${((0.5 - y) * MAX * k).toFixed(2)}deg`);
    el.style.setProperty('--ry', `${((x - 0.5) * MAX * k).toFixed(2)}deg`);
    el.style.setProperty('--mx', `${(x * 100).toFixed(1)}%`);
    el.style.setProperty('--my', `${(y * 100).toFixed(1)}%`);
    el.classList.add('tilting');
    active = el;
  }, { passive: true });
  document.addEventListener('pointerleave', () => { if (active) { reset(active); active = null; } });
})();

// ---------------------------------------------------------------- command palette (Ctrl+K)

const palette = (() => {
  const box = $('#palette'), scrim = $('#palScrim'), inp = $('#palInput'), list = $('#palList');
  let shown = [], sel = 0, opener = null;
  const fill = text => () => { input.value = text; autosize(); input.focus(); input.setSelectionRange(text.length, text.length); };
  const commands = () => [
    { label: "What's on today", hint: 'Agenda', run: () => send("What's on my calendar today?") },
    { label: "What's on tomorrow", hint: 'Agenda', run: () => send("What's on my calendar tomorrow?") },
    { label: 'My week at a glance', hint: 'Agenda', run: () => send('What does my week look like?') },
    { label: 'Open week view', hint: 'Drag to move', run: () => week.open() },
    { label: 'Find 30 free minutes tomorrow', hint: 'Availability', run: () => send('Find me 30 free minutes tomorrow') },
    { label: 'Book a meeting…', hint: 'Book', run: fill('Book a 30-min intro with ') },
    { label: 'Email someone a few times…', hint: 'Draft', run: fill('Draft an email offering 3 times this week to ') },
    { label: 'Clear part of my day…', hint: 'Cancel several', run: fill('Clear my ') },
    { label: 'Set out of office…', hint: 'Time off', run: fill("I'm out of office on ") },
    { label: mode === 'fun' ? 'Switch to Focused tone' : 'Switch to Fun tone', hint: 'Tone', run: () => setMode(mode === 'fun' ? 'focused' : 'fun') },
    ...(!$('#handsfree').hidden ? [{ label: voice.isFree() ? 'End hands-free conversation' : 'Start hands-free conversation', hint: 'Voice', run: () => voice.setFree(!voice.isFree()) }] : []),
    ...(!$('#speak').hidden && !$('#speak').disabled ? [{ label: 'Toggle reading replies aloud', hint: 'Voice', run: () => $('#speak').click() }] : []),
    { label: `Theme: switch from ${theme.get()}`, hint: 'Look', run: () => theme.next() },
    ...('Notification' in window ? [{ label: 'Toggle meeting reminders', hint: 'Notifications', run: () => $('#bell').click() }] : []),
    { label: 'New chat', hint: 'Start over', run: () => newChat() },
  ];
  function render() {
    const q = inp.value.trim().toLowerCase();
    const words = q.split(/\s+/).filter(Boolean);
    shown = commands().filter(c => words.every(w => (c.label + ' ' + c.hint).toLowerCase().includes(w)));
    if (q) shown.push({ label: `Ask: “${inp.value.trim()}”`, hint: 'Send', run: () => send(inp.value.trim()), ask: true });
    sel = Math.min(sel, shown.length - 1);
    list.innerHTML = shown.map((c, i) => `<li role="option" id="pal${i}" data-i="${i}" aria-selected="${i === sel}"${c.ask ? ' class="ask"' : ''}><span>${esc(c.label)}</span><small>${esc(c.hint)}</small></li>`).join('');
    inp.setAttribute('aria-activedescendant', shown.length ? `pal${sel}` : '');
  }
  function open() {
    if (!box.hidden) return close();
    opener = document.activeElement;
    week.close();
    box.hidden = false; scrim.hidden = false;
    inp.value = ''; sel = 0; render(); inp.focus();
  }
  function close(refocus = true) {
    if (box.hidden) return;
    box.hidden = true; scrim.hidden = true;
    if (refocus && opener && opener.focus) opener.focus();
  }
  function run(i) {
    const c = shown[i];
    if (!c || (busy && !/^(Switch|Toggle|Open|Theme)/.test(c.label))) return;
    close(false);
    c.run();
  }
  inp.addEventListener('input', () => { sel = 0; render(); });
  inp.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown') { e.preventDefault(); sel = (sel + 1) % Math.max(shown.length, 1); render(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); sel = (sel - 1 + shown.length) % Math.max(shown.length, 1); render(); }
    else if (e.key === 'Enter') { e.preventDefault(); run(sel); }
  });
  list.addEventListener('click', e => { const li = e.target.closest('li'); if (li) run(Number(li.dataset.i)); });
  list.addEventListener('mousemove', e => { const li = e.target.closest('li'); if (li && Number(li.dataset.i) !== sel) { sel = Number(li.dataset.i); render(); } });
  scrim.addEventListener('click', () => close());
  $('#cmdBtn').addEventListener('click', open);
  return { open, close, isOpen: () => !box.hidden };
})();

// ---------------------------------------------------------------- wiring

function autosize() { input.style.height = 'auto'; if (input.value) input.style.height = Math.min(input.scrollHeight, 168) + 'px'; }
function closeRail() { rail.classList.remove('open'); $('#railBtn').setAttribute('aria-expanded', 'false'); }
function submit() { const v = input.value; if (!v.trim() || busy) return; input.value = ''; autosize(); send(v); }
function newChat() {
  try { localStorage.removeItem(logKey()); } catch (e) { /* private mode */ }
  chatLog = [];
  sessionId = newId(); store.set('cal.session', sessionId);
  voice.hush(); voice.setFree(false); voice.stopListening();
  cards.clear();
  log.querySelectorAll('.msg, .restored').forEach(x => x.remove());
  $('#empty').hidden = false;
  input.focus();
}

document.addEventListener('click', e => {
  const row = e.target.closest('.ri[data-uid], .ar[data-uid]');
  if (row && !e.target.closest('button, a')) { details.open(row.dataset.uid); return; }
}, true);
document.addEventListener('keydown', e => {
  const row = e.target.closest && e.target.closest('.ri[data-uid]');
  if (row && e.target === row && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); details.open(row.dataset.uid); }
});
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
document.addEventListener('keydown', e => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); palette.open(); return; }
  if (e.key === 'Escape') { if (voice.isFree()) voice.setFree(false); else if (palette.isOpen()) palette.close(); else if (details.isOpen()) details.close(); else if (week.isOpen()) week.close(); }
});
$('#newChat').addEventListener('click', () => { if (!busy) newChat(); });
$('#railBtn').addEventListener('click', () => { const o = rail.classList.toggle('open'); $('#railBtn').setAttribute('aria-expanded', String(o)); });
$('#railClose').addEventListener('click', closeRail);
$('.chat').addEventListener('click', closeRail);
window.addEventListener('resize', autosize);
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadUpcoming(); });

document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', () => setMode(b.dataset.mode)));

setMode(mode, false);
chips($('#starters'), STARTERS);
restoreLog();
loadMe();
loadUpcoming();

// for tests and debugging in the console
window.calAssistant = { md, plain, speakable, cardSummary, week, palette, details, soon, voice, mode: () => mode, replay: events => { const t = new Turn(botEl(), null, null); for (const [k, d] of events) t.handle(k, d); t.stopTyping(); return t; } };
}
