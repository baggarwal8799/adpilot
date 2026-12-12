// AdPilot browser client: voice in/out over one WebSocket, plus the cards that show what the agent did.
// Every value that comes from the server (ad set names, transcripts) is inserted as text, never as HTML.

import { PcmPlayer } from './player.js';

// ====================================================================== constants

const TTL_DEFAULT_S = 120;
const PING_MS = 20_000;
const RECONNECT_DELAYS_MS = [1000, 2000, 4000, 8000, 16000];
const HINT_MS = 8000;
const ANSWER_SETTLE_MS = 5000; // an answer the server accepted is pushed back well within this
const FEED_MAX = 250;
const SVG_NS = 'http://www.w3.org/2000/svg';
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

const ICONS = {
  check: 'M5 12.5l4.5 4.5L19 7.5',
  cross: 'M6.5 6.5l11 11M17.5 6.5l-11 11',
  clock: 'M12 7.5V12l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z',
  alert: 'M12 8.5V13M12 16.5v.01M10.3 3.9 2.6 17.4a2 2 0 0 0 1.7 3h15.4a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z',
  ban: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0zM5.7 5.7l12.6 12.6',
  swap: 'M4 8h14l-3.5-3.5M20 16H6l3.5 3.5',
  pause: 'M9 5.5v13M15 5.5v13',
  play: 'M8 5.5v13l10-6.5z',
  sliders: 'M4 7h9M17 7h3M4 17h3M11 17h9M15 5v4M9 15v4',
  checkCircle: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0zM8 12.5l2.7 2.7L16 9.8',
  minusCircle: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0zM8 12h8',
};

const TOOL_LABELS = {
  list_campaigns: ['Looking up campaigns…', 'Looked up campaigns'],
  get_performance: ['Reading performance data…', 'Read performance data'],
  diagnose_roas_change: ['Diagnosing…', 'Diagnosis ready'],
  get_ad_set_status: ['Checking ad set status…', 'Checked ad set status'],
  propose_action: ['Proposing change…', 'Proposal ready for your answer'],
  execute_approved_action: [() => `Changing ${platformsOf(state.proposal)}…`, () => `Changed ${platformsOf(state.proposal)}`],
  propose_undo: ['Preparing undo…', 'Undo ready for your answer'],
  drill_down: ['Drilling down…', 'Drill-down ready'],
  get_breakdown: ['Splitting the spend…', 'Breakdown ready'],
  find_creative_fatigue: ['Checking for tired creatives…', 'Checked creatives'],
  find_budget_winners: ['Looking for budget-held winners…', 'Checked budgets'],
  morning_brief: ['Preparing the brief…', 'Brief ready'],
  fix_plan: ['Ranking fixes…', 'Fix plan ready'],
  propose_budget_shift: ['Proposing budget move…', 'Proposal ready for your answer'],
  propose_fix: ['Proposing the fix…', 'Proposal ready for your answer'],
  recent_changes: ['Reading the action log…', 'Read the action log'],
};

const PLATFORM_NAMES = { meta: 'Meta' };

const STAMPS = {
  PENDING: ['clock', 'Waiting for you'],
  APPROVED: ['check', 'Approved'],
  EXECUTING: ['spinner', 'Changing'],
  DONE: ['checkCircle', 'Done'],
  PARTIAL: ['alert', 'Partly done'],
  FAILED: ['cross', 'Failed'],
  DENIED: ['ban', 'Rejected'],
  EXPIRED: ['clock', 'Expired'],
  SUPERSEDED: ['swap', 'Replaced'],
  CLOSED: ['minusCircle', 'Closed'], // set here, never by the server: the socket (and its session) went away
};

const RESULT_VIEW = {
  done: ['checkCircle', 'Done'],
  skipped_already: ['minusCircle', 'Skipped'],
  skipped_changed: ['minusCircle', 'Skipped'],
  failed: ['cross', 'Failed'],
};

const SOURCE_WORDS = { voice: 'voice', text: 'typed', click: 'button' };
// How an answer reached AdPilot, as the action log says it: "Approved by voice", "Rejected by typing".
const SOURCE_HOW = { voice: 'by voice', text: 'by typing', click: 'with the button' };

const OUTCOME_WORDS = {
  open: 'In progress', done: 'Done', partial: 'Partly done', failed: 'Failed', denied: 'Rejected',
  expired: 'Expired', superseded: 'Replaced',
};

const MODE_WORDS = {
  'live api': 'live API', 'local mock': 'local mock', mock: 'mock', sandbox: 'sandbox', off: 'off',
  'sandbox · live api': 'sandbox', 'test account · live api': 'test account',
  sqlite: 'SQLite', bigquery: 'BigQuery', jsonl: 'JSONL', firestore: 'Firestore',
};

// Dev-only replay: ?replay=<name> feeds a recorded server message stream (/replay/<name>.json) through the
// normal handlers instead of opening the WebSocket. &speed=10 plays faster; &at=N jumps to the state after message N.
const params = new URLSearchParams(location.search);
const REPLAY = /^[\w-]{1,80}$/.test(params.get('replay') ?? '') ? params.get('replay') : null;

// ====================================================================== formatting

const inrWhole = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 0 });
const inrCost = new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', minimumFractionDigits: 2, maximumFractionDigits: 2 });
const usdCost = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 3, maximumFractionDigits: 3 });
const count = new Intl.NumberFormat('en-IN');
const dayFmt = new Intl.DateTimeFormat('en-IN', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
const istFmt = new Intl.DateTimeFormat('en-GB', {
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23', timeZone: 'Asia/Kolkata',
});

const num = (v) => {
  const n = typeof v === 'string' && v.trim() !== '' ? Number(v) : v;
  return typeof n === 'number' && Number.isFinite(n) ? n : undefined;
};
const fmtInr = (v) => (num(v) === undefined ? '–' : inrWhole.format(num(v)));
const fmtRoas = (v) => (num(v) === undefined ? '–' : num(v).toFixed(2));
const fmtCount = (v) => count.format(num(v) ?? 0);

/** A duration given in seconds: "20 ms" below a second, "1.3 s" above. Never "0.0 s". */
function fmtDur(v) {
  const n = num(v);
  if (n === undefined || n < 0) return '–';
  if (n < 0.0005) return '< 1 ms';
  if (n < 0.9995) return `${Math.round(n * 1000)} ms`;
  return `${n.toFixed(1)} s`;
}

/** Dollars to three decimals ("$0.022"); amounts too small for that read "< $0.001". */
function fmtUsd(v) {
  const n = num(v);
  if (n === undefined) return '–';
  if (n === 0) return '$0';
  if (n > 0 && n < 0.0005) return '< $0.001';
  return usdCost.format(n);
}

/**
 * A display name for an ad set: drops a leading campaign prefix ("WS | ") and joins the rest
 * with middle dots. "WS | Women 25-44 | Metros | Video 07" → "Women 25-44 · Metros · Video 07".
 * The full name goes in a title tooltip wherever this is used.
 */
function shortName(name) {
  const full = String(name ?? '').trim();
  const parts = full.split(/\s*\|\s*/).filter(Boolean);
  if (parts.length > 1 && /^[A-Z0-9]{2,4}$/.test(parts[0])) parts.shift();
  return parts.join(' · ') || full;
}

function fmtPct(v) {
  const n = num(v);
  if (n === undefined) return '–';
  let sign = '';
  if (n > 0) sign = '+';
  else if (n < 0) sign = '−';
  return `${sign}${Math.abs(n).toFixed(1)}%`;
}

function fmtDay(iso) {
  if (typeof iso !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(iso)) return iso ? String(iso) : '';
  return dayFmt.format(new Date(`${iso}T00:00:00Z`));
}

/** HH:MM:SS in IST. Server timestamps already carry +05:30, so read the clock straight off them. */
function istClock(value) {
  if (typeof value === 'string') {
    const m = /T(\d{2}:\d{2}:\d{2})(?:\.\d+)?\+05:30$/.exec(value);
    if (m) return m[1];
  }
  const t = typeof value === 'number' ? value : Date.parse(value ?? '');
  return Number.isFinite(t) ? istFmt.format(t) : '';
}

function prettyMode(v) {
  if (v === undefined || v === null || v === '') return '–';
  return MODE_WORDS[String(v).toLowerCase()] ?? String(v);
}

function plural(n, one, many) {
  return `${n} ${n === 1 ? one : many}`;
}

// ====================================================================== DOM helpers

const $ = (id) => document.getElementById(id);

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props ?? {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : String(v));
  }
  for (const kid of kids.flat()) {
    if (kid === undefined || kid === null || kid === false) continue;
    el.append(kid instanceof Node ? kid : String(kid));
  }
  return el;
}

function icon(name) {
  if (name === 'spinner') return h('span', { class: 'spinner', 'aria-hidden': 'true' });
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', ICONS[name] ?? ICONS.alert);
  svg.append(path);
  return svg;
}

function pulse(el, keyframes, duration = 320) {
  if (reducedMotion.matches || typeof el.animate !== 'function') return;
  el.animate(keyframes, { duration, easing: 'cubic-bezier(0.2, 0.7, 0.2, 1)' });
}

const platformBadge = (platform) =>
  h('span', { class: 'platform', 'data-platform': platform ?? '' }, PLATFORM_NAMES[platform] ?? platform ?? 'Platform');

// ====================================================================== app state

const state = {
  config: {},
  proposal: null,
  firstSeen: new Map(), // proposal id → ms when it first appeared (fallback for the countdown)
  hint: null,
  hintTimer: 0,
  countdownTimer: 0,
  countdown: null, // { box, time, fill, deadline, ttl }
  clickPending: false,
  answerSentAt: 0, // ms when a click or typed text last went out while a proposal was open
  audit: new Map(),
  reports: [], // { report, partial, at }
  plan: null, // the latest fix plan, { scope, fixes }
  findings: null, // the latest diagnosis, so the approval card can quote its loss figure instead of a new one
  planKey: '', // its scope and fix ids: a different key is a new plan
};

const player = new PcmPlayer({ onSpeakingChange: () => { updateVoiceText(); startMeter(); } });

// ====================================================================== connection

// sessionStarted: the server sent this socket its config, so a voice session exists behind it.
// sessions: how many sessions this page has had; every socket is a new server session with a new proposal gate.
const conn = { ws: null, tries: 0, retryTimer: 0, pingTimer: 0, gaveUp: false, sessionStarted: false, sessions: 0 };

// The server's application close code for a missing or wrong ?key= (adpilot/server.py WS_CLOSE_PASSCODE).
const WS_CLOSE_PASSCODE = 4401;

function linkKey() {
  return new URLSearchParams(location.search).get('key');
}

/** A random id for this page load: after a dropped connection the server carries on the same Gemini
 * conversation. A reload makes a new id, so a reload always starts fresh. */
let pageSid = '';
function tabId() {
  try {
    pageSid ||= [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, '0')).join('');
  } catch {
    pageSid = '';
  }
  return pageSid;
}

function wsUrl() {
  // optional demo passcode: open the app as /?key=XXXX and it is passed on to the voice socket
  const key = linkKey();
  const q = new URLSearchParams();
  if (key) q.set('key', key);
  const sid = tabId();
  if (sid) q.set('sid', sid);
  const qs = q.toString();
  return `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws${qs ? `?${qs}` : ''}`;
}

function connect() {
  clearTimeout(conn.retryTimer);
  let ws;
  try {
    ws = new WebSocket(wsUrl());
  } catch {
    scheduleReconnect();
    return;
  }
  ws.binaryType = 'arraybuffer';
  conn.ws = ws;
  conn.sessionStarted = false;
  ws.onopen = () => {
    setConn('connecting', 'Connecting to Gemini');
    clearInterval(conn.pingTimer);
    conn.pingTimer = setInterval(() => sendJson({ type: 'ping' }), PING_MS);
    loadState(false);
  };
  ws.onmessage = (e) => onMessage(e.data);
  ws.onerror = () => {}; // a close event always follows; it handles the retry
  ws.onclose = (e) => {
    clearInterval(conn.pingTimer);
    if (conn.ws !== ws) return;
    conn.ws = null;
    player.flush();
    settleLiveBubbles();
    stopPendingTools('Connection lost');
    closeOldProposal('lost');
    if (e.code === WS_CLOSE_PASSCODE) {
      refusePasscode();
      return;
    }
    scheduleReconnect();
  };
}

/** The server refused this link's passcode. Retrying cannot help, so say what is needed and stop. */
function refusePasscode() {
  clearTimeout(conn.retryTimer);
  conn.gaveUp = true;
  setConn('offline', 'Passcode needed');
  showBanner(linkKey()
    ? 'The passcode in this link is not right. Open the full link you were given (…?key=…).'
    : 'This demo link needs its passcode: open the full link you were given (…?key=…).', { reload: false });
}

/** The server sent its config on this socket: a session now exists behind it. */
function onSessionStart() {
  if (REPLAY || !conn.ws || conn.sessionStarted) return;
  conn.sessionStarted = true;
  conn.sessions += 1;
  conn.tries = 0;
  conn.gaveUp = false;
  hideBanner();
  if (conn.sessions > 1) {
    closeOldProposal('restarted');
    conn.newSessionNote = true; // worded when Gemini connects: did the conversation carry on?
  }
}

function scheduleReconnect() {
  if (conn.tries >= RECONNECT_DELAYS_MS.length) {
    conn.gaveUp = true;
    setConn('offline', 'Offline');
    showBanner('Lost the connection to AdPilot after several tries. Everything shown on this page is kept. Reload to start a new session.');
    return;
  }
  const delay = RECONNECT_DELAYS_MS[conn.tries];
  conn.tries += 1;
  setConn('reconnecting', `Reconnecting, try ${conn.tries} of ${RECONNECT_DELAYS_MS.length}`);
  conn.retryTimer = setTimeout(connect, delay);
}

function isOpen() {
  return conn.ws !== null && conn.ws.readyState === WebSocket.OPEN;
}

function sendJson(obj) {
  if (!isOpen()) return false;
  conn.ws.send(JSON.stringify(obj));
  return true;
}

function setConn(kind, text, title) {
  const chip = $('chip-conn');
  chip.dataset.state = kind;
  chip.title = title ?? '';
  $('conn-text').textContent = text;
  conn.kind = kind;
  updateVoiceText();
}

function showBanner(text, { reload = true } = {}) {
  $('banner-text').textContent = text;
  $('banner-reload').hidden = !reload;
  $('banner').hidden = false;
}

function hideBanner() {
  $('banner').hidden = true;
}

async function loadState(initial) {
  if (REPLAY) return; // a replay has no server behind it
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    if (!res.ok) return;
    const s = await res.json();
    if (s.config) applyConfig(s.config);
    if (Array.isArray(s.audit_recent)) addAudit(s.audit_recent);
    if (!initial) return;
    if (s.proposal && !state.proposal) setProposal(s.proposal);
    if (Array.isArray(s.reports)) s.reports.forEach((r) => addReport(r, false));
  } catch {
    // Server not reachable yet: the WebSocket retry loop reports the connection state.
  }
}

let auditRefreshTimer = 0;
function refreshAuditSoon() {
  clearTimeout(auditRefreshTimer);
  auditRefreshTimer = setTimeout(() => loadState(false), 500);
}

// ====================================================================== incoming messages

const handlers = {
  config: (m) => { onSessionStart(); applyConfig(m); },
  status: onStatus,
  transcript: onTranscript,
  interrupted: () => player.flush(),
  turn_complete: () => settleLiveBubbles(),
  tool: onTool,
  tool_cancelled: () => stopPendingTools('Cancelled'),
  findings: (m) => renderFindings(m.findings),
  performance: (m) => renderPerformance(m.performance),
  drilldown: (m) => renderDrilldown(m.drilldown),
  breakdown: (m) => renderBreakdown(m.breakdown),
  brief: (m) => renderBrief(m.brief),
  plan: (m) => {
    // The plan links a fix to its proposal just after the card first drew: redraw it to quote the fix's figure.
    const linked = () => Boolean(state.proposal?.id && state.plan?.fixes?.some((x) => x.proposal_id === state.proposal.id));
    const before = linked();
    renderPlan(m.plan);
    if (!before && linked() && state.proposal?.state === 'PENDING') renderApproval();
  },
  proposal: (m) => { setProposal(m.proposal); syncPlanChips(m.proposal); refreshAuditSoon(); },
  approval: onApproval,
  metrics: (m) => addReport(m.report, Boolean(m.partial)),
  audit: (m) => addAudit([m.record]),
  error: onError,
};

function onMessage(data) {
  if (typeof data !== 'string') {
    player.enqueue(data);
    return;
  }
  try {
    dispatch(JSON.parse(data));
  } catch (err) {
    console.warn('AdPilot: could not handle a server message', err);
  }
}

function dispatch(msg) {
  const handle = msg && handlers[msg.type];
  if (handle) handle(msg);
}

function applyConfig(c) {
  state.config = { ...state.config, ...c };
  const cfg = state.config;
  $('chip-model').textContent = cfg.model || '–';
  $('chip-meta').textContent = prettyMode(cfg.meta_mode);
  $('chip-meta').title = cfg.meta_mode ? String(cfg.meta_mode) : '';
  $('chip-data').textContent = prettyMode(cfg.data_backend);
  $('chip-data').title = cfg.audit_backend ? `Audit log: ${prettyMode(cfg.audit_backend)}` : '';
  $('chip-asof').textContent = fmtDay(cfg.as_of) || '–';
  const meta = String(cfg.meta_mode || '').toLowerCase();
  $('data-note-actions').textContent = meta.includes('sandbox')
    ? 'Pause and resume go to a Meta sandbox ad account, never to live ads.'
    : meta.includes('mock') ? 'Pause and resume go to a local copy of the Meta API, never to live ads.'
      : 'Pause and resume never touch live ads.';
  $('data-note-reset').hidden = !cfg.demo_reset_on_close;
  syncDataNoteTitle();
}

// ====================================================================== demo data note (one line, dismissible)

const DATA_NOTE_KEY = 'adpilot.dataNoteHidden';

function syncDataNoteTitle() {
  const text = $('data-note-text');
  const visible = [...text.childNodes].filter((n) => !(n instanceof HTMLElement && n.hidden));
  text.title = visible.map((n) => n.textContent).join('').replace(/\s+/g, ' ').trim();
}

function hideDataNote() {
  $('data-note').hidden = true;
  try { sessionStorage.setItem(DATA_NOTE_KEY, '1'); } catch { /* storage blocked: hidden for this page only */ }
}

(() => {
  let hidden = false;
  try { hidden = sessionStorage.getItem(DATA_NOTE_KEY) === '1'; } catch { hidden = false; }
  $('data-note').hidden = hidden;
  syncDataNoteTitle();
  $('data-note-close').addEventListener('click', hideDataNote);
})();

function onStatus(m) {
  if (m.model) applyConfig({ model: m.model });
  if (m.state === 'connected') {
    setConn('connected', 'Connected');
    if (conn.newSessionNote) {
      conn.newSessionNote = false;
      addSysline(m.resumed
        ? `Reconnected. AdPilot remembers the conversation.${conn.closedWaiting ? ' A change that was waiting for your yes was closed: ask for it again.' : ''}`
        : 'Reconnected with a new session. AdPilot does not remember the earlier conversation, so ask again.');
      conn.closedWaiting = false;
    } else if (m.resumed) addSysline('Reconnected to Gemini. The conversation carried on where it was.');
  } else if (m.state === 'reconnecting') {
    setConn('reconnecting', 'Reconnecting to Gemini', m.error);
  }
}

function onError(m) {
  const text = String(m.message || 'Something went wrong.');
  state.clickPending = false;
  if (m.fatal || /reload/i.test(text)) {
    setConn('offline', 'Gemini offline');
    showBanner(text);
  } else {
    addSysline(text, true);
  }
  renderApproval();
}

function onApproval(m) {
  clearTimeout(state.hintTimer);
  state.hint = m.verdict === 'AMBIGUOUS' ? 'Didn’t catch a clear yes or no — say it again' : null;
  if (state.hint) {
    state.hintTimer = setTimeout(() => { state.hint = null; renderApproval(); }, HINT_MS);
  }
  renderApproval();
  refreshAuditSoon();
}

// ====================================================================== conversation feed

const feed = $('feed');
const live = { user: null, agent: null };
let agentCarry = '';      // the agent's full text at the last tool chip; later bubbles show only what follows it
let agentFull = '';       // the agent's latest full (cumulative) text this turn
let lastAgentEntry = null;

function appendToFeed(el) {
  const nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 140;
  $('feed-empty')?.remove();
  feed.append(el);
  while (feed.children.length > FEED_MAX) feed.firstElementChild.remove();
  if (nearBottom) feed.scrollTop = feed.scrollHeight;
}

function keepScrolled(fn) {
  const nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 140;
  fn();
  if (nearBottom) feed.scrollTop = feed.scrollHeight;
}

const exampleSent = new Set(); // example questions clicked, so the conversation labels them as examples

/** After the first question the welcome text folds away; the example questions stay as a slim row of chips. */
function markStarted() {
  $('findings').classList.add('is-started');
}

function addMessage(role, { typed = false, example = false } = {}) {
  if (role === 'user') markStarted();
  const who = h('div', { class: 'msg-who' }, role === 'agent' ? 'AdPilot' : 'You');
  if (typed) who.append(h('span', { class: 'tag' }, example ? 'Example' : 'Typed'));
  const bubble = h('div', { class: 'bubble' });
  const el = h('li', { class: `msg msg-${role}` }, who, bubble);
  appendToFeed(el);
  return { el, who, bubble };
}

function markInterrupted(entry) {
  if (!entry || entry.who.querySelector('.tag-interrupted')) return;
  entry.el.classList.add('msg-interrupted');
  entry.who.append(h('span', { class: 'tag tag-interrupted' }, 'Interrupted'));
  const all = feedWords(entry.bubble.textContent);
  // short: the cut text ends inside the compared words, so its last word may have been cut mid-word
  cutAgent = all.length ? { el: entry.el, words: all.slice(0, REPEAT_WORDS), short: all.length <= REPEAT_WORDS } : null;
}

// When AdPilot is cut off and then starts the same answer again, the cut-off copy is dropped so the answer is
// not shown twice. "The same answer" = the new bubble opens with the cut one's first few words.
const REPEAT_WORDS = 5;
let cutAgent = null; // { el, words, short } the last interrupted AdPilot bubble, until the next AdPilot bubble settles it

function feedWords(text) {
  return String(text ?? '').toLowerCase().split(/[^\p{L}\p{N}']+/u).filter(Boolean);
}

/**
 * Called as a new AdPilot bubble grows. A word that may still be growing (the new bubble's last word while it is
 * partial) or that may have been cut (the interrupted bubble's last word) is compared as a prefix. Decided once the
 * new bubble has a word past the compared ones, or is final.
 */
function dropRepeatedCut(text, final) {
  if (!cutAgent) return;
  const words = feedWords(text);
  const { words: cut, short } = cutAgent;
  const n = Math.min(words.length, cut.length);
  for (let i = 0; i < n; i++) {
    const [a, b] = [words[i], cut[i]];
    const growing = !final && i === words.length - 1;
    const wasCut = short && i === cut.length - 1;
    if (a === b || (growing && b.startsWith(a)) || (wasCut && a.startsWith(b))) continue;
    cutAgent = null; // a different answer: keep the interrupted one
    return;
  }
  if (!final && words.length <= cut.length) return; // not sure yet: wait for more words
  if (words.length >= cut.length && cutAgent.el.isConnected) cutAgent.el.remove();
  cutAgent = null;
}

function onTranscript(m) {
  const role = m.role === 'agent' ? 'agent' : 'user';
  let text = String(m.text ?? '').trim();
  if (role === 'agent') {
    agentFull = text;
    if (agentCarry && text.startsWith(agentCarry)) text = text.slice(agentCarry.length).trim();
  }
  let entry = m.typed ? null : live[role];
  if (!entry && !text) {
    // Nothing new to show (e.g. the final text was already shown above a tool chip).
    if (m.final && role === 'agent') finishAgentTurn(lastAgentEntry, m.interrupted, m.text);
    return;
  }
  keepScrolled(() => {
    if (!entry) {
      const example = Boolean(m.typed) && exampleSent.delete(m.text);
      entry = addMessage(role, { typed: Boolean(m.typed), example });
      if (!m.final) live[role] = entry;
    }
    entry.bubble.textContent = text;
    entry.el.classList.toggle('partial', !m.final);
    if (role === 'agent' && entry.el !== cutAgent?.el) dropRepeatedCut(text, Boolean(m.final));
  });
  if (role === 'agent') lastAgentEntry = entry;
  else if (m.final) noteAnswerSent(); // a spoken answer may have reached the gate
  if (m.final) {
    live[role] = null;
    if (role === 'agent') finishAgentTurn(entry, m.interrupted, m.text);
  }
}

function finishAgentTurn(entry, interrupted, fullText) {
  if (interrupted) markInterrupted(entry);
  if (fullText) $('agent-said').textContent = String(fullText);
  agentCarry = '';
  agentFull = '';
}

/** Freeze the agent's text so far, so speech after a tool call starts a new bubble below the chip. */
function breakAgentBubble() {
  const entry = live.agent;
  if (!entry) return;
  entry.el.classList.remove('partial');
  agentCarry = agentFull;
  live.agent = null;
}

function settleLiveBubbles() {
  for (const role of ['user', 'agent']) {
    live[role]?.el.classList.remove('partial');
    live[role] = null;
  }
  agentCarry = '';
  agentFull = '';
}

function addSysline(text, isError = false) {
  appendToFeed(h('li', { class: `sysline${isError ? ' sysline-error' : ''}`, role: isError ? 'alert' : null }, text));
}

// ---------------------------------------------------------------------- tool chips

const pendingTools = [];

function toolLabel(name, done) {
  const pair = TOOL_LABELS[name];
  if (!pair) return done ? `Finished ${name}` : `Running ${name}…`;
  const label = pair[done ? 1 : 0];
  return typeof label === 'function' ? label() : label;
}

function onTool(m) {
  const name = String(m.name || 'tool');
  if (m.status === 'start') {
    breakAgentBubble();
    const text = h('span', {}, toolLabel(name, false));
    const el = h('li', { class: 'tool', 'data-state': 'running' }, h('span', { class: 'spinner', 'aria-hidden': 'true' }), text);
    pendingTools.push({ name, el, text });
    appendToFeed(el);
    return;
  }
  if (m.status !== 'end') return;
  const idx = pendingTools.findIndex((t) => t.name === name);
  if (idx < 0) return;
  const [tool] = pendingTools.splice(idx, 1);
  const ok = m.ok !== false;
  tool.el.dataset.state = ok ? 'done' : 'stopped';
  tool.el.firstElementChild.replaceWith(icon(ok ? 'check' : 'minusCircle'));
  tool.text.textContent = ok ? toolLabel(name, true) : `${toolLabel(name, false).replace(/…$/, '')}: not completed`;
  if (name === 'execute_approved_action') refreshAuditSoon();
}

function stopPendingTools(reason) {
  for (const tool of pendingTools.splice(0)) {
    tool.el.dataset.state = 'cancelled';
    tool.el.firstElementChild.replaceWith(icon('minusCircle'));
    tool.text.textContent = `${toolLabel(tool.name, false).replace(/…$/, '')}: ${reason.toLowerCase()}`;
  }
}

// ====================================================================== findings card

function pick(obj, ...keys) {
  for (const k of keys) {
    const v = obj?.[k];
    if (v !== undefined && v !== null && v !== '') return v;
  }
  return undefined;
}

/** A rupee amount from fields named base, base_inr, or base_minor / base_paise (paise). */
function rupees(obj, base) {
  const minor = num(pick(obj, `${base}_minor`, `${base}_paise`));
  if (minor !== undefined) return minor / 100;
  return num(pick(obj, `${base}_inr`, base));
}

function normaliseRow(r) {
  return {
    name: String(pick(r, 'name', 'ad_set_name', 'adset_name', 'id') ?? 'Unnamed'),
    platform: pick(r, 'platform'),
    spend: rupees(r, 'spend'),
    roas: num(pick(r, 'roas', 'roas_target')),
    baseline: num(pick(r, 'baseline_roas', 'roas_baseline')),
    shortfall: rupees(r, 'shortfall'),
    cause: Boolean(pick(r, 'is_cause', 'cause', 'culprit')),
    creative: pick(r, 'creative', 'creative_name'),
  };
}

function byShortfallDesc(a, b) {
  const x = a.shortfall ?? -Infinity;
  const y = b.shortfall ?? -Infinity;
  if (x === y) return 0;
  return x > y ? -1 : 1;
}

function renderFindings(f) {
  state.findings = f && typeof f === 'object' ? f : null;
  const body = $('findings-body');
  const card = $('findings');
  body.replaceChildren();
  $('findings-day').textContent = '';
  if (!f || typeof f !== 'object') {
    body.append(h('p', { class: 'empty' }, 'The diagnosis came back empty.'));
    return;
  }
  if (f.ok === false || (f.error && !f.ad_sets)) {
    body.append(h('p', { class: 'f-note' }, `No diagnosis: ${String(f.error ?? f.message ?? 'the tool returned an error')}`));
    return;
  }

  const campaign = f.campaign && typeof f.campaign === 'object' ? f.campaign : {};
  const name = pick(f, 'campaign_name') ?? pick(campaign, 'name') ?? (typeof f.campaign === 'string' ? f.campaign : undefined);
  const platform = pick(f, 'platform') ?? pick(campaign, 'platform');
  const day = pick(f, 'target_day', 'day', 'date', 'target_date');
  const roasNow = num(pick(f, 'roas_target', 'roas_day', 'roas_yesterday', 'roas'));
  const roasBase = num(pick(f, 'roas_baseline', 'baseline_roas'));
  const baseDays = num(pick(f, 'baseline_days', 'baseline_window_days')) ?? 7;
  let change = num(pick(f, 'change_pct', 'roas_change_pct'));
  if (change === undefined && roasNow !== undefined && roasBase) change = (roasNow / roasBase - 1) * 100;

  const rawRows = pick(f, 'ad_sets', 'adsets', 'rows', 'items');
  const rows = Array.isArray(rawRows) ? rawRows.filter((r) => r && typeof r === 'object').map(normaliseRow) : [];
  rows.sort(byShortfallDesc);

  if (day) $('findings-day').textContent = fmtDay(day);

  if (name || platform) {
    body.append(h('div', { class: 'f-title' },
      name ? h('h3', { class: 'f-campaign' }, String(name)) : null,
      platform ? platformBadge(platform) : null));
  }

  const hasFigures = roasNow !== undefined || roasBase !== undefined;
  if (hasFigures) {
    let tone = '';
    if (change < 0) tone = ' down';
    else if (change > 0) tone = ' up';
    body.append(h('div', { class: 'f-figures' },
      h('div', { class: 'fig-k' }, day ? `ROAS on ${fmtDay(day).replace(/ \d{4}$/, '')}` : 'ROAS'),
      h('div', { class: 'fig-k' }, `${baseDays}-day baseline`),
      h('div', { class: 'fig-k' }, 'Change'),
      h('div', { class: 'fig-v' }, fmtRoas(roasNow)),
      h('div', { class: 'fig-v' }, fmtRoas(roasBase)),
      h('div', { class: `fig-v${tone}` }, fmtPct(change))));
  }

  const causes = rows.filter((r) => r.cause);
  if (causes.length) body.append(causeLine(f, causes));

  // The summary repeats the figures in words: visible only when there are no figures, else for screen readers.
  const summary = pick(f, 'summary', 'explanation', 'recommendation');
  if (typeof summary === 'string') {
    body.append(h('p', { class: hasFigures ? 'sr-only' : 'f-note' }, summary));
  }

  if (rows.length) body.append(findingsTable(rows, baseDays));

  if (!body.childElementCount) body.append(keyValues(f));
  pulse(card, [{ opacity: 0.55 }, { opacity: 1 }], 400);
}

/** Numbers AdPilot read out (a campaign's ad sets, or the whole account by campaign), shown in the Diagnosis card. */
function renderPerformance(pf) {
  if (!pf || typeof pf !== 'object') return;
  const body = $('findings-body');
  body.replaceChildren();
  const range = periodRange(pf.start, pf.end);
  $('findings-day').textContent = range;
  body.append(h('div', { class: 'f-title' }, h('h3', { class: 'f-campaign' }, String(pf.title ?? 'Performance')),
    pf.platform ? platformBadge(pf.platform) : null));
  const t = pf.total || {};
  body.append(h('div', { class: 'f-figures' },
    h('div', { class: 'fig-k' }, 'Spend'), h('div', { class: 'fig-k' }, 'Revenue'), h('div', { class: 'fig-k' }, 'ROAS'),
    h('div', { class: 'fig-v' }, fmtInr(t.spend)), h('div', { class: 'fig-v' }, fmtInr(t.revenue)),
    h('div', { class: 'fig-v' }, fmtRoas(t.roas))));
  const rows = Array.isArray(pf.rows) ? pf.rows.filter((r) => r && typeof r === 'object') : [];
  if (rows.length) {
    const campaigns = pf.rows_are === 'campaigns';
    const noun = campaigns ? 'Campaign' : 'Ad set';
    const head = h('tr', {}, h('th', { scope: 'col' }, noun), h('th', { scope: 'col' }, 'Spend'),
      h('th', { scope: 'col', class: 'col-optional' }, 'Revenue'), h('th', { scope: 'col', class: 'roas' }, 'ROAS'),
      h('th', { scope: 'col', class: 'col-optional' }, 'Purchases'));
    const trs = rows.map((r) => h('tr', { class: 'row-stable' },
      h('td', { class: 'cell-name', title: String(r.name ?? '') },
        h('span', { class: 'row-title' }, campaigns ? String(r.name ?? '') : shortName(String(r.name ?? ''))),
        campaigns && r.platform ? h('span', { class: 'row-sub' }, PLATFORM_NAMES[r.platform] ?? r.platform) : null),
      h('td', {}, fmtInr(r.spend)), h('td', { class: 'col-optional' }, fmtInr(r.revenue)),
      h('td', {}, fmtRoas(r.roas)), h('td', { class: 'col-optional' }, num(r.purchases) === undefined ? '–' : String(r.purchases))));
    body.append(h('table', { class: 'table' },
      h('caption', { class: 'sr-only' }, `${noun}s for ${range || String(pf.period ?? '')}, highest spend first.`),
      h('thead', {}, head), h('tbody', {}, trs)));
  }
  body.append(h('p', { class: 'f-note' }, `${String(pf.period ?? '')}. Simulated demo data.`));
  pulse($('findings'), [{ opacity: 0.55 }, { opacity: 1 }], 400);
}

const CREATIVE_KINDS = { VID: 'Video', STA: 'Static', CAR: 'Carousel', UGC: 'UGC', REL: 'Reel', IMG: 'Image',
  DPA: 'Catalog', COL: 'Collection', CRT: 'Creator' };

/** "DIW-VID-07" -> "Video 07", as the plan and brief say it; anything else unchanged. */
function creativeName(id) {
  const m = /^[A-Z]{2,4}-([A-Z]{3})-(\d+)$/.exec(String(id ?? ''));
  return m && CREATIVE_KINDS[m[1]] ? `${CREATIVE_KINDS[m[1]]} ${m[2]}` : String(id ?? '');
}

function causeLine(f, causes) {
  const creatives = new Set(causes.map((r) => r.creative).filter(Boolean));
  const shared = pick(f, 'shared_creative', 'cause_creative') ?? (creatives.size === 1 ? [...creatives][0] : undefined);
  const spend = causes.reduce((s, r) => s + (r.spend ?? 0), 0);
  const revenue = causes.reduce((s, r) => s + (r.spend ?? 0) * (r.roas ?? 0), 0);
  const noun = ['ad set', 'ad sets'];
  const line = h('p', { class: 'f-cause' }, h('strong', {}, plural(causes.length, ...noun)));
  if (shared) line.append(' running creative ', h('span', { class: 'creative' }, creativeName(shared)));
  line.append(' caused the drop');
  if (spend > 0) {
    line.append(': they spent ', h('strong', {}, fmtInr(spend)), ' at a ROAS of ', h('strong', {}, fmtRoas(revenue / spend)));
  }
  line.append('.');
  return line;
}

function findingsTable(rows, baseDays) {
  const has = (k) => rows.some((r) => r[k] !== undefined);
  const cols = [
    has('spend') && ['Spend', (r) => fmtInr(r.spend), ''],
    has('roas') && ['ROAS', (r) => fmtRoas(r.roas), 'roas', 'ROAS on the day'],
    has('baseline') && [`${baseDays}-day ROAS`, (r) => fmtRoas(r.baseline), 'col-optional'],
    has('shortfall') && [`Revenue gap vs ${baseDays}-day ROAS`, (r) => fmtInr(r.shortfall), '',
      `Revenue the day's spend would have brought at the ${baseDays}-day ROAS, minus the revenue it did bring`],
  ].filter(Boolean);
  const noun = 'Ad set';
  const head = h('tr', {}, h('th', { scope: 'col' }, noun),
    cols.map(([label, , cls, tip]) => h('th', { scope: 'col', class: cls || null, title: tip }, label)));
  const body = rows.map((r) => {
    const tip = [r.name, r.creative ? `creative ${creativeName(r.creative)}` : ''].filter(Boolean).join(', ');
    const nameCell = h('td', { class: 'cell-name', title: tip },
      h('span', { class: 'row-title' }, shortName(r.name)),
      r.cause ? h('span', { class: 'row-cause-tag' }, 'Cause') : null);
    const cells = cols.map(([, fmt, cls]) => {
      const bad = cls === 'roas' && r.cause;
      return h('td', { class: [cls === 'col-optional' ? cls : '', bad ? 'cell-bad' : ''].join(' ').trim() || null }, fmt(r));
    });
    return h('tr', { class: r.cause ? 'row-cause' : 'row-stable' }, nameCell, cells);
  });
  return h('table', { class: 'table' },
    h('caption', { class: 'sr-only' }, `${noun}s, largest revenue gap against the usual ROAS first. Rows marked Cause explain the drop.`),
    h('thead', {}, head), h('tbody', {}, body));
}

function keyValues(obj) {
  const dl = h('dl', { class: 'kv' });
  for (const [k, v] of Object.entries(obj)) {
    if (v === null || typeof v === 'object') continue;
    dl.append(h('dt', {}, k.replace(/_/g, ' ')), h('dd', {}, String(v)));
  }
  return dl;
}

// ====================================================================== drill-down, breakdown, brief, fix plan

const LEVEL_NOUNS = { campaign: 'Campaign', ad_set: 'Ad set', ad: 'Ad' };
const FLAG_TAGS = { leak: ['tag-leak', 'Leak'], strong: ['tag-strong', 'Strong'] };
// A fix's chip: advice is never something AdPilot can do; the rest follow the proposal made for them.
const FIX_CHIPS = {
  advice: ['chip-advice', 'Advice'], open: ['chip-open', 'Can do'], proposed: ['chip-waiting', 'Waiting for yes'],
  done: ['chip-done', 'Done'], partial: ['chip-partial', 'Partly done'], failed: ['chip-failed', 'Failed'],
  declined: ['chip-declined', 'Declined'], expired: ['chip-expired', 'Expired'],
};
// The fix status a proposal's state implies; PENDING/APPROVED/EXECUTING all still wait on the change.
const PROPOSAL_TO_FIX = {
  PENDING: 'proposed', APPROVED: 'proposed', EXECUTING: 'proposed', DONE: 'done', PARTIAL: 'partial',
  FAILED: 'failed', DENIED: 'declined', EXPIRED: 'expired', SUPERSEDED: 'open',
};

function periodRange(start, end) {
  if (!start || !end) return '';
  return start === end ? fmtDay(start) : `${fmtDay(start).replace(/ \d{4}$/, '')} – ${fmtDay(end)}`;
}

function rowsOf(list) {
  return Array.isArray(list) ? list.filter((r) => r && typeof r === 'object') : [];
}

function showInFindings(title, start, end) {
  const body = $('findings-body');
  body.replaceChildren();
  $('findings-day').textContent = periodRange(start, end);
  body.append(h('div', { class: 'f-title' }, h('h3', { class: 'f-campaign' }, String(title ?? ''))));
  return body;
}

function changeCell(v) {
  const n = num(v);
  let tone = null;
  if (n < 0) tone = 'chg-down';
  else if (n > 0) tone = 'chg-up';
  return h('td', { class: tone }, fmtPct(n));
}

/** One level down, this period against the one before: campaigns, ad sets or ads. */
function renderDrilldown(d) {
  if (!d || typeof d !== 'object') return;
  const body = showInFindings(d.title ?? 'Drill-down', d.start, d.end);
  const rows = rowsOf(d.rows);
  const noun = LEVEL_NOUNS[d.level] ?? 'Item';
  const ads = d.level === 'ad';
  const before = String(d.compare_label ?? 'the period before');
  if (rows.length) {
    const head = h('tr', {}, h('th', { scope: 'col' }, noun), h('th', { scope: 'col' }, 'Spend'),
      h('th', { scope: 'col', class: 'roas' }, 'ROAS'),
      h('th', { scope: 'col', title: `ROAS change against ${before}` }, 'Change'),
      ads ? h('th', { scope: 'col', class: 'col-optional', title: 'Times each person saw the ad, on average' }, 'Freq') : null);
    const trs = rows.map((r) => h('tr', {},
      h('td', { class: 'cell-name', title: [r.name, r.parent].filter(Boolean).join(', ') },
        h('span', { class: 'row-title' }, ads ? String(r.name ?? '') : shortName(r.name)),
        r.parent ? h('span', { class: 'row-sub' }, shortName(r.parent)) : null),
      h('td', {}, fmtInr(r.spend)), h('td', {}, fmtRoas(r.roas)), changeCell(r.roas_change_pct),
      ads ? h('td', { class: 'col-optional' }, num(r.frequency) === undefined ? '–' : num(r.frequency).toFixed(2)) : null));
    body.append(h('table', { class: 'table' },
      h('caption', { class: 'sr-only' }, `${noun}s for ${String(d.period ?? '')}, highest spend first, with the ROAS change against ${before}.`),
      h('thead', {}, head), h('tbody', {}, trs)));
  } else {
    body.append(h('p', { class: 'f-note' }, 'Nothing delivered in this period.'));
  }
  body.append(h('p', { class: 'f-note' }, `${String(d.period ?? '')}, compared with ${before}. Simulated demo data.`));
  pulse($('findings'), [{ opacity: 0.55 }, { opacity: 1 }], 400);
}

function shareBar(pct) {
  const fill = h('span', { class: 'bar-fill' });
  fill.style.width = `${Math.max(0, Math.min(100, num(pct) ?? 0))}%`; // CSSOM, not a style attribute: CSP-safe
  return h('span', { class: 'bar', 'aria-hidden': 'true' }, fill);
}

/** Spend split by placement, age, gender, device or region, with leaks and strong slices tagged. */
function renderBreakdown(b) {
  if (!b || typeof b !== 'object') return;
  const body = showInFindings(b.title ?? 'Breakdown', b.start, b.end);
  const values = rowsOf(b.values);
  if (values.length) {
    const head = h('tr', {}, h('th', { scope: 'col' }, 'Slice'), h('th', { scope: 'col', class: 'col-share' }, 'Share of spend'),
      h('th', { scope: 'col', class: 'roas' }, 'ROAS'),
      h('th', { scope: 'col', class: 'col-optional', title: 'ROAS divided by the ROAS of all other slices' }, 'vs rest'));
    const trs = values.map((v) => {
      const tag = FLAG_TAGS[v.flag];
      return h('tr', { class: v.flag === 'leak' ? 'row-cause' : null },
        h('td', { class: 'cell-name', title: String(v.label ?? v.value ?? '') },
          h('span', { class: 'row-title' }, String(v.label ?? v.value ?? '')),
          tag ? h('span', { class: `tag ${tag[0]}` }, tag[1]) : null),
        h('td', { class: 'col-share' }, shareBar(v.share_of_spend_pct), `${(num(v.share_of_spend_pct) ?? 0).toFixed(1)}%`),
        h('td', { class: v.flag === 'leak' ? 'cell-bad' : null }, fmtRoas(v.roas)),
        h('td', { class: 'col-optional' }, num(v.roas_vs_rest) === undefined ? '–' : `${num(v.roas_vs_rest).toFixed(2)}×`));
    });
    body.append(h('table', { class: 'table' },
      h('caption', { class: 'sr-only' }, `Spend and ROAS by ${String(b.dimension ?? 'slice')}, ${String(b.period ?? '')}. Leak: a large share of spend at a much lower ROAS than the rest. Strong: a much higher ROAS than the rest.`),
      h('thead', {}, head), h('tbody', {}, trs)));
  }
  if (b.note) body.append(h('p', { class: 'f-note' }, String(b.note)));
  body.append(h('p', { class: 'f-note' }, `${String(b.period ?? '')}. Simulated demo data.`));
  pulse($('findings'), [{ opacity: 0.55 }, { opacity: 1 }], 400);
}

function impactText(v) {
  return num(v) === undefined ? 'not estimated' : `≈ ${fmtInr(v)}/day, estimate`;
}

function showPlanCard() {
  const card = $('plan');
  card.hidden = false;
  pulse(card, [{ opacity: 0.55 }, { opacity: 1 }], 400);
}

function briefList(label, items) {
  if (!items.length) return null;
  return h('section', { class: 'brief-group', 'aria-label': label },
    h('h3', { class: 'brief-head' }, label),
    h('ol', { class: 'brief-list' }, items.map((i) => h('li', {},
      h('span', { class: 'brief-text' }, String(i.headline ?? '')),
      h('span', { class: 'brief-meta' }, impactText(i.impact_inr_per_day),
        i.fix_id ? h('span', { class: 'chip chip-id', title: `Fix ${i.fix_id} in the plan below` }, String(i.fix_id)) : null)))));
}

/** The morning brief, above the plan it produced: account line, issues, opportunities, what needs nothing. */
function renderBrief(b) {
  if (!b || typeof b !== 'object') return;
  const box = $('plan-brief');
  box.replaceChildren();
  const a = b.account && typeof b.account === 'object' ? b.account : {};
  box.append(h('p', { class: 'brief-account' }, `Yesterday ${fmtInr(a.spend)} at ROAS `, h('strong', {}, fmtRoas(a.roas)),
    ` vs ${fmtRoas(a.baseline_roas)} the 7 days before `, h('span', { class: num(a.roas_change_pct) < 0 ? 'chg-down' : 'chg-up' }, `(${fmtPct(a.roas_change_pct)})`), '.'));
  const healthy = Array.isArray(b.healthy_campaigns) ? b.healthy_campaigns : [];
  if (healthy.length) box.append(h('p', { class: 'f-note brief-healthy' }, `Nothing to fix: ${healthy.join(', ')}.`));
  const issues = rowsOf(b.issues);
  const opps = rowsOf(b.opportunities);
  if (issues.length || opps.length) {
    const counts = [issues.length ? plural(issues.length, 'issue', 'issues') : '', opps.length ? plural(opps.length, 'opportunity', 'opportunities') : '']
      .filter(Boolean).join(', ');
    box.append(h('details', { class: 'disclosure brief-more' },
      h('summary', {}, 'Show details', h('span', { class: 'disclosure-meta' }, ` · ${counts}`)),
      briefList('Issues', issues), briefList('Opportunities', opps)));
  }
  $('plan-aside').textContent = b.day ? `Brief for ${fmtDay(b.day)}` : '';
  showPlanCard();
}

function fixChip(x) {
  const [cls, text] = FIX_CHIPS[x.actionable ? x.status : 'advice'] ?? FIX_CHIPS.open;
  return h('span', { class: `chip ${cls}`, 'data-fix': x.fix_id }, text);
}

/** The ranked fix plan. A new plan (other scope or fixes) drops the brief above it; a status update keeps it. */
function renderPlan(plan) {
  if (!plan || typeof plan !== 'object') return;
  const fixes = rowsOf(plan.fixes);
  const key = `${plan.scope}|${fixes.map((x) => `${x.fix_id}:${x.title}`).join('|')}`;
  if (key !== state.planKey) {
    $('plan-brief').replaceChildren();
    $('plan-aside').textContent = String(plan.scope ?? '');
    state.planKey = key;
  }
  state.plan = { ...plan, fixes };
  const box = $('plan-list');
  box.replaceChildren();
  if (!fixes.length) {
    box.append(h('p', { class: 'f-note' }, `${String(plan.scope ?? 'This scope')}: nothing to fix.`));
  } else {
    box.append(h('ol', { class: 'fix-list', 'aria-label': `Fixes for ${String(plan.scope ?? '')}, biggest estimated gain first` },
      fixes.map((x) => h('li', { class: 'fix' },
        h('span', { class: 'fix-id' }, String(x.fix_id ?? '')),
        h('span', { class: 'fix-main' }, h('span', { class: 'fix-title' }, String(x.title ?? '')),
          h('span', { class: 'fix-sub' }, [x.campaign_name, impactText(x.impact_inr_per_day)].filter(Boolean).join(' · '))),
        fixChip(x)))));
    box.append(h('p', { class: 'f-note' }, 'Estimates from the last 7 to 14 days. Each change gets its own yes; advice is done in Ads Manager.'));
  }
  showPlanCard();
}

/** A proposal update moves the chip of the fix it was made for, without waiting for a new plan message. */
function syncPlanChips(p) {
  if (!state.plan || !p?.id) return;
  const fix = state.plan.fixes.find((x) => x.proposal_id === p.id);
  const status = PROPOSAL_TO_FIX[p.state];
  if (!fix || !status || fix.status === status) return;
  renderPlan({ ...state.plan, fixes: state.plan.fixes.map((x) => (x === fix
    ? { ...x, status, proposal_id: status === 'open' ? null : x.proposal_id } : x)) });
}

// ====================================================================== approval card

function platformsOf(p) {
  const names = [...new Set((p?.items ?? []).map((i) => PLATFORM_NAMES[i.platform] ?? i.platform))].filter(Boolean);
  return names.length ? names.join(' and ') : 'Meta';
}

function objectNoun(items) {
  if (items.every((i) => i.platform === 'meta')) return ['ad set', 'ad sets'];
  return ['item', 'items'];
}

function actionOf(items) {
  const actions = new Set(items.map((i) => i.action));
  return actions.size === 1 ? [...actions][0] : 'MIXED';
}

/** Rupees a day moved, when a proposal is a budget move: two budgets, one down and one up by the same amount. */
function shiftAmount(items) {
  if (items.length !== 2 || items.some((i) => i.action !== 'SET_BUDGET')) return undefined;
  const deltas = items.map((i) => (num(i.new_daily_budget_minor) ?? 0) - (num(i.before_daily_budget_minor) ?? Number.NaN));
  if (!deltas.every(Number.isFinite) || deltas[0] + deltas[1] !== 0 || deltas[0] === 0) return undefined;
  return Math.abs(deltas[0]) / 100;
}

function proposalQuestion(p) {
  const items = p.items ?? [];
  const moved = shiftAmount(items);
  if (moved !== undefined) return `Move ${fmtInr(moved)} a day?`;
  const what = plural(items.length, ...objectNoun(items));
  switch (actionOf(items)) {
    case 'PAUSE': return `Pause ${what}?`;
    case 'ACTIVATE': return `Turn ${what} back on?`;
    case 'SET_BUDGET': return items.length === 1 ? 'Change this budget?' : `Change ${items.length} budgets?`;
    default: return `Make ${plural(items.length, 'change', 'changes')}?`;
  }
}

function doneSummary(p) {
  const items = p.items ?? [];
  const done = items.filter((i) => i.result === 'done' || i.result === 'skipped_already');
  if (!done.length) return 'Nothing needed changing';
  const moved = shiftAmount(items);
  if (moved !== undefined && done.length === 2) return `${fmtInr(moved)} a day moved on ${platformsOf(p)}`;
  const what = plural(done.length, ...objectNoun(done));
  const verb = { PAUSE: 'paused', ACTIVATE: 'reactivated', SET_BUDGET: 'budget changed' }[actionOf(done)] ?? 'changed';
  return `${what} ${verb} on ${platformsOf(p)}`;
}

function titleFor(p, ds) {
  const items = p.items ?? [];
  switch (ds) {
    case 'PENDING': return proposalQuestion(p);
    case 'APPROVED': return 'Approved. Starting the change';
    case 'EXECUTING': return `Changing ${platformsOf(p)} now`;
    case 'DONE': return doneSummary(p);
    case 'PARTIAL': {
      const ok = items.filter((i) => i.result === 'done' || i.result === 'skipped_already').length;
      return `Partly done: ${ok} of ${items.length} in place`;
    }
    case 'FAILED': return 'The change failed. Nothing was changed';
    case 'DENIED': return 'Nothing was changed';
    case 'EXPIRED': return p.approval_text || p.approval_source
      ? 'Approved, but not carried out in time. Nothing was changed'
      : 'No answer in time. Nothing was changed';
    case 'CLOSED':
      if (p.closedUnsure) return 'Connection lost before the result came back';
      return p.closedHow === 'restarted'
        ? 'Session restarted. Nothing was changed by this card'
        : 'Connection lost. Nothing was changed by this card';
    case 'SUPERSEDED': return 'A newer proposal replaced this one';
    default: return 'Proposal';
  }
}

function deadlineOf(p) {
  const ttl = (num(state.config.proposal_ttl_s) ?? TTL_DEFAULT_S) * 1000;
  if (!state.firstSeen.has(p.id)) {
    const created = REPLAY ? Number.NaN : Date.parse(p.created_at_ist ?? ''); // a replayed proposal starts its clock now
    const now = Date.now();
    state.firstSeen.set(p.id, Number.isFinite(created) && created <= now + 2000 ? Math.min(created, now) : now);
  }
  return { deadline: state.firstSeen.get(p.id) + ttl, ttl };
}

/** The server does not push EXPIRED when the TTL passes, so a PENDING proposal past its deadline shows as expired. */
function displayState(p) {
  if (p.state === 'PENDING' && Date.now() >= deadlineOf(p).deadline) return 'EXPIRED';
  return p.state;
}

function setProposal(p) {
  if (!p || typeof p !== 'object' || !p.id) return;
  const isNew = state.proposal?.id !== p.id;
  if (isNew) {
    conn.closedWaiting = false; // only a change closed since the last proposal is worth a reconnect note
    state.hint = null;
    clearTimeout(state.hintTimer);
  }
  state.proposal = p;
  state.clickPending = false;
  renderApproval({ isNew });
}

function actionCell(item, shift) {
  if (shift) {
    const down = num(item.new_daily_budget_minor) < num(item.before_daily_budget_minor);
    return [icon('sliders'), down ? 'From' : 'To'];
  }
  if (item.action === 'PAUSE') return [icon('pause'), 'Pause'];
  if (item.action === 'ACTIVATE') return [icon('play'), 'Turn on'];
  if (item.action === 'SET_BUDGET') return [icon('sliders'), 'Budget'];
  return [icon('alert'), String(item.action ?? 'Change')];
}

/** One tight line per item: action, short name, then either the facts (before) or the result (after). */
function itemRow(item, ds, shift = false) {
  const facts = [];
  const budget = num(item.before_daily_budget_minor);
  const newBudget = num(item.new_daily_budget_minor);
  if (item.action === 'SET_BUDGET' && newBudget !== undefined) {
    facts.push(`${budget === undefined ? '' : `${fmtInr(budget / 100)} → `}${fmtInr(newBudget / 100)}/day`);
  } else if (budget !== undefined) {
    facts.push(`${fmtInr(budget / 100)}/day`);
  }
  const full = String(item.name || item.object_id || 'Unnamed');
  const before = item.before_status ? `${String(item.before_status).toLowerCase()} before` : '';
  const tip = [full, PLATFORM_NAMES[item.platform] ?? item.platform, before, ...facts].filter(Boolean).join(', ');

  const view = RESULT_VIEW[item.result];
  let tail;
  if (view) {
    tail = h('span', { class: 'item-result', 'data-result': item.result, title: item.detail || null },
      icon(view[0]), h('span', { class: 'item-result-text' }, view[1],
        item.detail ? h('span', { class: 'item-detail' }, `, ${item.detail}`) : null));
  } else if (ds === 'EXECUTING') {
    tail = h('span', { class: 'item-result', 'data-result': 'pending' }, icon('spinner'), 'Changing…');
  } else {
    tail = h('span', { class: 'item-sub' }, [...facts, PLATFORM_NAMES[item.platform] ?? item.platform].filter(Boolean).join(' · '));
  }
  return h('li', { class: 'item', title: tip },
    h('span', { class: 'item-action' }, actionCell(item, shift)),
    h('span', { class: 'item-name' }, shortName(full)),
    tail);
}

function heardLine(p) {
  const at = istClock(p.approval_at_ist);
  const when = at ? `${at} IST` : '';
  if (p.approval_source === 'click') {
    return h('p', { class: 'a-heard' }, h('span', {}, ['Approved with the button', when].filter(Boolean).join(' · ')));
  }
  const meta = [SOURCE_WORDS[p.approval_source] ?? p.approval_source, when].filter(Boolean).join(' · ');
  return h('p', { class: 'a-heard' }, h('q', {}, String(p.approval_text)), meta ? h('span', {}, `· ${meta}`) : null);
}

/** The proposal carries no words for a rejection, so read them off the audit record of the denial. */
function deniedLine(p) {
  const rec = [...state.audit.values()]
    .filter((r) => r.event === 'approval_deny' && r.proposal_id === p.id)
    .sort(byNewest)[0];
  if (!rec) return null;
  const at = istClock(rec.at_ist);
  const when = at ? `${at} IST` : '';
  if (rec.source === 'click' || !rec.text) {
    return h('p', { class: 'a-heard' }, h('span', {}, ['Rejected with the button', when].filter(Boolean).join(' · ')));
  }
  const meta = [SOURCE_WORDS[rec.source] ?? rec.source, when].filter(Boolean).join(' · ');
  return h('p', { class: 'a-heard' }, h('q', {}, String(rec.text)), meta ? h('span', {}, `· ${meta}`) : null);
}

/** One money line under a pause: the same "spend not returned as revenue" figure the plan or the diagnosis shows
 * (never a third rupee figure), else the ad sets' plain daily budget. */
function burnLine(p, items) {
  const pauses = items.filter((i) => i.action === 'PAUSE');
  if (!pauses.length) return null;
  const lost = notReturned(p, pauses);
  if (lost) {
    return h('p', { class: 'a-burn' }, `Spend not returned as revenue ${lost.when}: `, h('strong', {}, fmtInr(lost.inr)), '.');
  }
  const budget = pauses.reduce((s, i) => s + (num(i.before_daily_budget_minor) ?? 0), 0) / 100;
  if (budget <= 0) return null;
  return h('p', { class: 'a-burn' }, `Daily budget of ${pauses.length === 1 ? 'this ad set' : 'these ad sets'}: `,
    h('strong', {}, fmtInr(budget)), '.');
}

/** { inr, when } from the plan fix this proposal was made for, or from the diagnosis whose causes it pauses. */
function notReturned(p, pauses) {
  const fix = state.plan?.fixes?.find((x) => x.proposal_id === p.id && x.kind === 'pause_adsets');
  if (fix && num(fix.impact_inr_per_day) > 0) return { inr: num(fix.impact_inr_per_day), when: 'yesterday' };
  const f = state.findings;
  const loss = num(f?.cause_impact?.net_loss);
  if (!(loss > 0) || !Array.isArray(f.ad_sets)) return null;
  const causes = new Set(f.ad_sets.filter((r) => r?.is_cause).map((r) => String(r.name)));
  const same = causes.size === pauses.length && pauses.every((i) => causes.has(String(i.name)));
  return same ? { inr: loss, when: f.target_day ? `on ${fmtDay(f.target_day).replace(/ \d{4}$/, '')}` : 'on the day' } : null;
}

/** The countdown sits in the card's header, outside its aria-live region so the ticking is not read out. */
function countdownBlock(p) {
  const { deadline, ttl } = deadlineOf(p);
  const time = h('span', { class: 'countdown-time' });
  const fill = h('div', { class: 'countdown-fill' });
  const box = h('div', { class: 'countdown' },
    h('span', { class: 'countdown-k' }, 'left to answer'), time,
    h('div', { class: 'countdown-track', role: 'presentation' }, fill));
  state.countdown = { box, time, fill, deadline, ttl };
  tickCountdown();
  return box;
}

function tickCountdown() {
  const cd = state.countdown;
  if (!cd) return;
  const left = Math.max(0, cd.deadline - Date.now());
  const secs = Math.ceil(left / 1000);
  cd.time.textContent = `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, '0')}`;
  cd.fill.style.transform = `scaleX(${left / cd.ttl})`;
  cd.box.classList.toggle('urgent', secs <= 15);
  if (left <= 0) renderApproval();
}

function sayLine() {
  const q = (t) => h('q', {}, t);
  // A lone spoken "haan" never approves (speech recognition hears "hmm" as "haan"), so show a full phrase.
  return h('p', { class: 'say' }, 'Say ', q('yes, go ahead'), ' / ', q('haan, kar do'), ' to approve · ', q('no'), ' / ', q('nahi'), ' to cancel');
}

function decide(approve) {
  const p = state.proposal;
  if (!p) return;
  ensureAudio();
  if (!sendJson({ type: 'approve', proposal_id: p.id, approve })) {
    addSysline('Not connected, so the answer was not sent. Try again once the connection is back.', true);
    return;
  }
  noteAnswerSent();
  state.clickPending = true;
  renderApproval();
}

function noteAnswerSent() {
  if (state.proposal && ['PENDING', 'APPROVED'].includes(state.proposal.state)) state.answerSentAt = Date.now();
}

/**
 * The socket closed, so the server session behind the proposal is gone and its buttons can never work again.
 * A card still waiting is closed here: grey, no buttons. "Nothing was changed" is said only when that is certain:
 * the card was still waiting and no answer went out in the last few seconds (an approval is pushed back at once).
 * kind: 'lost' when the socket closes, 'restarted' once a new session is up.
 */
function closeOldProposal(kind) {
  const p = state.proposal;
  if (!p) return;
  if (p.state === 'CLOSED') {
    if (kind === 'restarted' && !p.closedUnsure) {
      state.proposal = { ...p, closedHow: 'restarted' };
      renderApproval();
    }
    return;
  }
  const ds = displayState(p);
  if (!['PENDING', 'APPROVED', 'EXECUTING'].includes(ds)) return; // finished cards keep their outcome
  const unsure = ds !== 'PENDING' || Date.now() - state.answerSentAt < ANSWER_SETTLE_MS;
  state.proposal = { ...p, state: 'CLOSED', closedHow: kind, closedUnsure: unsure };
  if (!unsure) conn.closedWaiting = true; // a reconnect note says a waiting change was closed (not one already running)
  state.clickPending = false;
  state.hint = null;
  renderApproval();
}

function renderApproval({ isNew = false } = {}) {
  const card = $('approval');
  const body = $('approval-body');
  const stamp = $('approval-stamp');
  const p = state.proposal;
  clearInterval(state.countdownTimer);
  state.countdown = null;
  $('approval-timer').replaceChildren();

  if (!p) {
    card.dataset.state = 'NONE';
    stamp.replaceChildren();
    $('approval-title').textContent = 'Nothing to approve';
    return;
  }

  const ds = displayState(p);
  const changed = card.dataset.state !== ds;
  card.dataset.state = ds;
  const [stampIcon, stampWord] = STAMPS[ds] ?? ['alert', ds];
  stamp.replaceChildren(icon(stampIcon), stampWord);
  $('approval-title').textContent = titleFor(p, ds);

  const items = Array.isArray(p.items) ? p.items : [];
  const kids = [];
  if (p.reason) kids.push(h('p', { class: 'a-reason' }, String(p.reason)));
  if ((p.approval_text || p.approval_source === 'click') && ['APPROVED', 'EXECUTING', 'DONE', 'PARTIAL', 'FAILED', 'EXPIRED'].includes(ds)) {
    kids.push(heardLine(p));
  }
  if (ds === 'DENIED') kids.push(deniedLine(p));
  kids.push(h('ul', { class: 'items', 'aria-label': 'Changes in this proposal' }, items.map((i) => itemRow(i, ds, shiftAmount(items) !== undefined))));

  if (ds === 'PENDING') {
    $('approval-timer').append(countdownBlock(p));
    kids.push(burnLine(p, items));
  }
  if (ds === 'PENDING' || ds === 'APPROVED') {
    const question = proposalQuestion(p).replace(/\?$/, '');
    const foot = h('div', { class: 'a-foot' }, ds === 'PENDING' ? sayLine() : null);
    kids.push(foot);
    if (ds === 'PENDING' && state.hint) kids.push(h('p', { class: 'hint', role: 'status' }, state.hint));
    foot.append(h('div', { class: 'a-actions' },
      ds === 'PENDING' ? h('button', {
        type: 'button', class: 'btn btn-approve', disabled: state.clickPending,
        'aria-label': `Approve: ${question}`, onclick: () => decide(true),
      }, icon('check'), 'Approve') : null,
      h('button', {
        type: 'button', class: 'btn btn-reject', disabled: state.clickPending,
        'aria-label': `Reject: ${question}`, onclick: () => decide(false),
      }, icon('cross'), 'Reject')));
  }
  if (ds === 'CLOSED' && p.closedUnsure) {
    kids.push(h('p', { class: 'a-reason' }, `The change may or may not have gone through. Check ${platformsOf(p)} before asking again.`));
  }
  const notes = Array.isArray(p.notes) ? p.notes.filter(Boolean) : [];
  if (notes.length) kids.push(h('ul', { class: 'a-notes' }, notes.map((n) => h('li', {}, String(n)))));

  body.replaceChildren(...kids.filter(Boolean));

  if (ds === 'PENDING') state.countdownTimer = setInterval(tickCountdown, 250);
  if (isNew) {
    const pane = card.closest('.pane-work');
    if (pane && pane.clientHeight && pane.scrollTop > 0) pane.scrollTo({ top: 0, behavior: reducedMotion.matches ? 'auto' : 'smooth' });
    pulse(card, [{ opacity: 0.4, transform: 'translateY(8px)' }, { opacity: 1, transform: 'none' }], 420);
  }
  else if (changed) pulse(stamp, [{ transform: 'scale(0.86)', opacity: 0.3 }, { transform: 'scale(1)', opacity: 1 }], 300);
}

// ====================================================================== metrics card

function addReport(report, partial) {
  if (!report || typeof report !== 'object') return;
  const id = report.cycle_id;
  const idx = id ? state.reports.findIndex((r) => r.report.cycle_id === id) : -1;
  const entry = { report, partial, at: Date.now() };
  if (idx >= 0) state.reports[idx] = { ...entry, at: state.reports[idx].at };
  else state.reports.push(entry);
  state.reports.splice(0, Math.max(0, state.reports.length - 20));
  renderMetrics();
}

function latCell(label, value, sub) {
  return h('div', { class: 'lat-cell' },
    h('div', { class: 'lat-k' }, label),
    h('div', { class: 'lat-v' }, fmtDur(value)),
    sub ? h('div', { class: 'lat-sub' }, sub) : null);
}

function outcomeWord(r) {
  return OUTCOME_WORDS[String(r.outcome ?? '').toLowerCase()] ?? (r.outcome ? String(r.outcome) : 'In progress');
}

function pricingLink(cost) {
  const src = typeof cost.pricing_source === 'string' && /^https:\/\//.test(cost.pricing_source) ? cost.pricing_source : null;
  const foot = h('p', { class: 'foot' }, 'Gemini paid-tier prices');
  if (src) {
    foot.append(' from ', h('a', { href: src, target: '_blank', rel: 'noopener noreferrer' }, src.replace(/^https:\/\//, '')));
  }
  if (cost.pricing_checked) foot.append(`, checked ${fmtDay(cost.pricing_checked)}`);
  if (num(cost.usd_inr) !== undefined) foot.append(`. ₹${num(cost.usd_inr)} to the dollar`);
  foot.append('.');
  return foot;
}

function renderMetrics() {
  const body = $('metrics-body');
  const latest = state.reports.at(-1);
  if (!latest) return;
  const r = latest.report;
  const lat = r.latency_s ?? {};
  const tok = r.tokens ?? {};
  const cost = r.cost ?? {};
  const where = platformsOf(state.proposal);

  $('metrics-state').textContent = latest.partial ? 'In progress' : outcomeWord(r);

  const verified = num(lat.approval_to_verified);
  const wall = num(lat.wall_clock_including_human);
  const grid = h('div', { class: 'lat' },
    latCell('Question → spoken answer', lat.question_to_first_spoken_answer),
    latCell(`Approval → live on ${where}`, lat.approval_to_platform_ack, verified === undefined ? null : `verified in ${fmtDur(verified)}`),
    latCell('Agent time (excl. your thinking)', lat.agent_time_question_to_action, wall === undefined ? null : `${fmtDur(wall)} with your reply`));
  const moreLat = h('div', { class: 'lat lat-more' }, latCell('Question → proposal', lat.question_to_proposal));

  const tokens = h('div', { class: 'm-tokens' },
    h('div', { class: 'm-k' }, `Tokens, ${fmtCount(tok.total)} in total`),
    h('table', { class: 'tok' },
      h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, h('span', { class: 'sr-only' }, 'Direction')), h('th', { scope: 'col' }, 'Text'), h('th', { scope: 'col' }, 'Audio'))),
      h('tbody', {},
        h('tr', {}, h('th', { scope: 'row' }, 'In'), h('td', {}, fmtCount(tok.in_text)), h('td', {}, fmtCount(tok.in_audio))),
        h('tr', {}, h('th', { scope: 'row' }, 'Out'), h('td', {}, fmtCount(tok.out_text)), h('td', {}, fmtCount(tok.out_audio))))));

  const inr = num(cost.total_inr);
  const usd = num(cost.total_usd);
  const parts = [];
  if (num(cost.gemini_usd) !== undefined) parts.push(`Gemini ${fmtUsd(cost.gemini_usd)}`);
  if (num(cost.cloud_run_usd) !== undefined) parts.push(`Cloud Run ${fmtUsd(cost.cloud_run_usd)}`);
  const costBlock = h('div', { class: 'm-cost' },
    h('div', { class: 'm-k' }, 'Cost of this optimisation'),
    h('div', { class: 'cost' },
      h('span', { class: 'cost-inr' }, inr === undefined ? '–' : inrCost.format(inr)),
      usd === undefined ? null : h('span', { class: 'cost-usd' }, fmtUsd(usd))));
  const feet = h('div', { class: 'm-feet' },
    parts.length ? h('p', { class: 'foot' }, parts.join(' + ')) : null,
    pricingLink(cost));

  const older = state.reports.slice(0, -1).reverse().slice(0, 5);
  const history = older.length ? h('div', { class: 'history' },
    h('div', { class: 'm-k' }, 'Earlier cycles'),
    h('ul', {}, older.map(({ report: o, at }) => h('li', { class: 'hist' },
      h('span', {}, istClock(o.started_wall_ist || at)), // the cycle's own time (a replay renders later)
      h('span', { class: 'hist-outcome' }, outcomeWord(o)),
      h('span', {}, fmtDur(o.latency_s?.agent_time_question_to_action)),
      h('span', {}, num(o.cost?.total_inr) === undefined ? '–' : inrCost.format(num(o.cost.total_inr))))))) : null;

  // Keep the disclosure open across re-renders (a late token update re-sends the same cycle's report).
  const wasOpen = Boolean(body.querySelector('details.m-more')?.open);
  const more = h('details', { class: 'disclosure m-more' },
    h('summary', {}, 'Tokens, prices and earlier cycles'),
    moreLat, h('div', { class: 'm-section' }, tokens), feet, history);
  more.open = wasOpen;
  body.replaceChildren(h('div', { class: 'm-head' }, costBlock, grid), more);
}

// ====================================================================== action log

function quote(text) {
  return text ? `“${String(text)}”` : '';
}

/** The objects a proposal touches: one short name, or "3 ad sets" that expands to the names. */
function itemsSummary(p) {
  const items = (p?.items ?? []).filter((i) => i && (i.name || i.object_id));
  if (!items.length) return '';
  const full = (i) => String(i.name || i.object_id);
  if (items.length === 1) return h('span', { title: full(items[0]) }, shortName(full(items[0])));
  return h('details', { class: 'log-names' },
    h('summary', { title: items.map(full).join('\n') }, plural(items.length, ...objectNoun(items))),
    h('ul', {}, items.map((i) => h('li', { title: full(i) }, shortName(full(i))))));
}

const ACTION_VERBS = { PAUSE: 'pause', ACTIVATE: 'turn back on', SET_BUDGET: 'change budget' };

/** "Approved by voice", "Rejected with the button"; just "Approved" when the source is unknown. */
function answeredLabel(verb, source) {
  return Object.hasOwn(SOURCE_HOW, source ?? '') ? `${verb} ${SOURCE_HOW[source]}` : verb;
}

/** Plain English for an event name nobody wrote a label for: "some_new_event" → "Some new event". */
function humaniseEvent(name) {
  const words = String(name ?? '').replace(/[^A-Za-z0-9]+/g, ' ').trim().toLowerCase();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : 'Recorded event';
}

/** Speech or typing that was heard but deliberately not counted as an answer. */
const IGNORED_LABELS = {
  pre_proposal_speech_ignored: 'Speech from before the proposal, not counted',
  pre_question_speech_ignored: 'Typed or spoken before AdPilot asked, not counted',
  yes_before_question_finished_ignored: 'Yes said while AdPilot was still asking, not counted. Answer after the question',
  unheard_yes_ignored: 'Yes the microphone did not clearly pick up, not counted',
  typed_yes_too_soon: 'Typed yes before the question was on screen, not counted',
  echo_ignored: 'AdPilot’s own voice picked up by the mic, ignored',
};

function describeAudit(rec) {
  const p = rec.proposal;
  const words = rec.source === 'click' ? '' : quote(rec.text);
  if (Object.hasOwn(IGNORED_LABELS, rec.event ?? '')) return { tone: 'grey', label: IGNORED_LABELS[rec.event], detail: quote(rec.text) };
  switch (rec.event) {
    case 'proposal_created':
      return {
        tone: 'amber',
        label: `${p?.kind === 'undo' ? 'Proposed undo' : 'Proposed'}: ${ACTION_VERBS[actionOf(p?.items ?? [])] ?? 'change'}`,
        detail: itemsSummary(p),
      };
    case 'proposal_superseded':
      return { tone: 'grey', label: 'Proposal replaced by a newer one' };
    case 'approval_affirm':
      return { tone: 'blue', label: answeredLabel('Approved', rec.source), detail: words };
    case 'approval_deny':
      return { tone: 'grey', label: answeredLabel('Rejected', rec.source), detail: words };
    case 'approval_ambiguous':
      return { tone: 'amber', label: 'Unclear reply, asked again', detail: [quote(rec.text), cleanReason(rec.reason)].filter(Boolean).join(': ') };
    case 'approval_too_late':
      return rec.source === 'click'
        ? { tone: 'grey', label: 'Approve button clicked after the proposal expired, not acted on' }
        : { tone: 'grey', label: 'Yes came after the proposal expired, not acted on', detail: quote(rec.text) };
    case 'execution_started':
      return { tone: 'blue', label: 'Change started', detail: rec.approval_source === 'click' ? 'after the Approve button' : (rec.approval_text ? `after ${quote(rec.approval_text)}` : '') };
    case 'execution_finished': {
      const st = p?.state;
      let tone = 'red';
      if (st === 'DONE') tone = 'green';
      const label = st === 'DONE' ? `Done: ${doneSummary(p)}, verified` : titleFor(p ?? {}, st);
      const notDone = (p?.items ?? []).filter((i) => i.result && i.result !== 'done')
        .map((i) => `${shortName(i.name || i.object_id)}: ${i.detail || RESULT_VIEW[i.result]?.[1] || 'not done'}`);
      return { tone, label, detail: notDone.join('; ') };
    }
    default:
      return { tone: 'grey', label: humaniseEvent(rec.event), detail: quote(rec.text) };
  }
}

/** The approval classifier's reason, without internal rule tags such as '__idiom_unsure__'. */
function cleanReason(reason) {
  return String(reason ?? '').replace(/[:,]?\s*'?__[A-Za-z0-9_]+__'?/g, '').trim();
}

function byNewest(a, b) {
  const x = String(a.at_ist ?? '');
  const y = String(b.at_ist ?? '');
  if (x === y) return 0;
  return x > y ? -1 : 1;
}

function addAudit(records) {
  let added = false;
  for (const rec of records) {
    if (!rec || typeof rec !== 'object') continue;
    const key = rec.id ?? `${rec.event}|${rec.at_ist}`;
    if (!state.audit.has(key)) added = true;
    state.audit.set(key, rec);
  }
  if (added) renderLog();
  const pid = state.proposal?.id;
  const dropped = pid && records.filter((r) => r?.proposal_id === pid && Object.hasOwn(NOT_COUNTED_HINTS, r.event ?? '')).at(-1);
  if (dropped && state.proposal.state === 'PENDING') {
    // The answer was heard but not counted: say so on the card, until the next answer or a new proposal.
    clearTimeout(state.hintTimer);
    state.hint = NOT_COUNTED_HINTS[dropped.event];
    renderApproval();
  } else if (pid && records.some((r) => r?.event === 'approval_deny' && r.proposal_id === pid)) {
    renderApproval();
  }
}

/** A yes the gate heard but did not count: what the card tells the user to do instead. */
const NOT_COUNTED_HINTS = {
  typed_yes_too_soon: 'That yes came before the question was on screen, so it did not count. Answer again now.',
  yes_before_question_finished_ignored: 'That yes came while AdPilot was still asking, so it did not count. Say it again now.',
  unheard_yes_ignored: 'The microphone did not clearly pick up that yes. Say it again, or press Approve.',
};

function renderLog() {
  const list = $('log-list');
  const recs = [...state.audit.values()].sort(byNewest).slice(0, 120);
  const opened = new Set([...list.querySelectorAll('details[open]')].map((d) => d.closest('.log-item')?.dataset.key));
  list.replaceChildren(...recs.map((rec) => {
    const { tone, label, detail } = describeAudit(rec);
    const extra = rec.audit_write_error ? ' (not saved to the audit store)' : '';
    const key = String(rec.id ?? `${rec.event}|${rec.at_ist}`);
    if (opened.has(key) && detail instanceof Element && detail.tagName === 'DETAILS') detail.open = true;
    return h('li', { class: 'log-item', 'data-tone': tone, 'data-key': key },
      h('span', { class: 'log-time' }, istClock(rec.at_ist)),
      h('div', {}, h('div', { class: 'log-label' }, label),
        detail || extra ? h('div', { class: 'log-detail' }, detail || null, extra || null) : null));
  }));
}

// ====================================================================== audio: context, mic, meter

const audio = { ctx: null, workletReady: null };

/** Create (or resume) the AudioContext. Must first run inside a user gesture for autoplay rules. */
function ensureAudio() {
  if (!audio.ctx) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    audio.ctx = new Ctx({ latencyHint: 'interactive' });
    player.attach(audio.ctx);
  }
  if (audio.ctx.state === 'suspended') audio.ctx.resume().catch(() => {});
  return audio.ctx;
}

const micBtn = $('mic');
const mic = { state: 'idle', token: 0, stream: null, source: null, node: null, sink: null, level: 0 };

const MIC_ERRORS = {
  NotAllowedError: ['Microphone access is blocked.', 'Allow the microphone for this site in the address bar, then press the mic again. You can type your question below meanwhile.'],
  SecurityError: ['Microphone access is blocked.', 'Allow the microphone for this site in the address bar, then press the mic again. You can type your question below meanwhile.'],
  NotFoundError: ['No microphone found.', 'Connect a microphone and press the mic again, or type your question below.'],
  OverconstrainedError: ['No suitable microphone found.', 'Connect a microphone and press the mic again, or type your question below.'],
  NotReadableError: ['The microphone is busy.', 'Another app is using it. Close that app and press the mic again, or type your question below.'],
  InsecureContext: ['The microphone needs a secure page.', 'Open AdPilot over https or on localhost. You can type your question below meanwhile.'],
  Unsupported: ['This browser cannot capture audio here.', 'Use a recent Chrome or Edge, or type your question below.'],
  Ended: ['The microphone was disconnected.', 'Reconnect it and press the mic again, or type your question below.'],
};

function namedError(name) {
  const err = new Error(name);
  err.name = name;
  return err;
}

function showMicError(name) {
  const [title, text] = MIC_ERRORS[name] ?? ['The microphone could not start.', `The browser reported ${name}. Press the mic to try again, or type your question below.`];
  $('mic-error-title').textContent = title;
  $('mic-error-text').textContent = text;
  $('mic-error').hidden = false;
}

function setMicState(s) {
  mic.state = s;
  micBtn.dataset.state = s;
  micBtn.setAttribute('aria-pressed', String(s !== 'idle'));
  updateVoiceText();
  startMeter();
}

function updateVoiceText() {
  let label = 'Ready';
  let hint = 'Press the mic or Space to talk.';
  let voice = 'ready';
  if (mic.state === 'connecting') {
    label = 'Connecting';
    hint = 'Starting the microphone. Allow access if the browser asks.';
    voice = 'connecting';
  } else if (player.speaking) {
    label = 'AdPilot speaking';
    hint = mic.state === 'listening' ? 'Talk to interrupt.' : 'Press the mic to answer by voice.';
    voice = 'speaking';
  } else if (mic.state === 'listening') {
    label = 'Listening';
    hint = conn.kind === 'connected' ? 'English or Hinglish. Press again to mute.' : 'Waiting for the connection…';
    voice = 'listening';
  } else if (!$('mic-error').hidden) {
    hint = 'Or type your question below.';
  }
  $('voice-label').textContent = label;
  $('voice-label').dataset.voice = voice;
  $('voice-hint').textContent = hint;
}

async function startMic() {
  const token = ++mic.token;
  $('mic-error').hidden = true;
  setMicState('connecting');
  const ctx = ensureAudio();
  let stream = null;
  try {
    if (!ctx || !window.AudioWorkletNode) throw namedError('Unsupported');
    if (!navigator.mediaDevices?.getUserMedia) throw namedError(window.isSecureContext ? 'Unsupported' : 'InsecureContext');
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    audio.workletReady ??= ctx.audioWorklet.addModule(new URL('mic-worklet.js', import.meta.url))
      .catch((err) => { audio.workletReady = null; throw err; });
    await audio.workletReady;
    await ctx.resume();
    if (token !== mic.token) {
      stream.getTracks().forEach((t) => t.stop());
      return;
    }
    const source = ctx.createMediaStreamSource(stream);
    const node = new AudioWorkletNode(ctx, 'pcm16-capture', {
      numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1], channelCount: 1, channelCountMode: 'explicit',
      processorOptions: { targetRate: 16000, chunkMs: 100 },
    });
    const sink = ctx.createGain(); // keeps the node pulled by the graph without making a sound
    sink.gain.value = 0;
    source.connect(node);
    node.connect(sink);
    sink.connect(ctx.destination);
    node.port.onmessage = (e) => onMicChunk(e.data);
    const [track] = stream.getAudioTracks();
    if (track) track.onended = () => { stopMic(); showMicError('Ended'); updateVoiceText(); };
    Object.assign(mic, { stream, source, node, sink });
    setMicState('listening');
  } catch (err) {
    stream?.getTracks().forEach((t) => t.stop());
    if (token !== mic.token) return;
    teardownMic();
    setMicState('idle');
    showMicError(err?.name || 'Error');
    updateVoiceText();
  }
}

function onMicChunk(data) {
  if (!data || mic.state !== 'listening') return;
  mic.level = data.level ?? 0;
  if (isOpen() && conn.ws.bufferedAmount < 1_000_000) conn.ws.send(data.pcm);
}

function teardownMic() {
  mic.stream?.getTracks().forEach((t) => { t.onended = null; t.stop(); });
  if (mic.node) mic.node.port.onmessage = null;
  mic.source?.disconnect();
  mic.node?.disconnect();
  mic.sink?.disconnect();
  Object.assign(mic, { stream: null, source: null, node: null, sink: null, level: 0 });
}

function stopMic() {
  mic.token += 1;
  const wasListening = mic.state === 'listening';
  teardownMic();
  setMicState('idle');
  if (wasListening) sendJson({ type: 'mic', state: 'off' });
}

function toggleMic() {
  if (mic.state === 'idle') startMic();
  else stopMic();
}

// meter: input level while listening, output level while AdPilot speaks
const meter = $('meter');
const bars = [...meter.children];
const BAR_SHAPE = [0.35, 0.55, 0.78, 0.92, 1, 0.92, 0.78, 0.55, 0.35];
let meterFrame = 0;
let shown = 0;

function startMeter() {
  if (!meterFrame) meterFrame = requestAnimationFrame(drawMeter);
}

function drawMeter(t) {
  const speaking = player.speaking;
  const listening = mic.state === 'listening';
  if (!speaking && !listening) {
    meterFrame = 0;
    shown = 0;
    meter.dataset.source = 'none';
    bars.forEach((b) => { b.style.transform = ''; });
    micBtn.style.setProperty('--lvl', '0');
    return;
  }
  const raw = speaking ? player.level() : mic.level;
  const target = Math.min(1, Math.sqrt(raw) * 2.2);
  shown = target > shown ? target : shown * 0.86 + target * 0.14;
  meter.dataset.source = speaking ? 'agent' : 'user';
  bars.forEach((b, i) => {
    const wobble = 0.82 + 0.18 * Math.sin(t / 95 + i * 1.7);
    b.style.transform = `scaleY(${(0.12 + 0.88 * shown * BAR_SHAPE[i] * wobble).toFixed(3)})`;
  });
  micBtn.style.setProperty('--lvl', listening && !speaking ? shown.toFixed(3) : '0');
  meterFrame = requestAnimationFrame(drawMeter);
}

// ====================================================================== input wiring

function sendText(text) {
  ensureAudio();
  if (!sendJson({ type: 'text', text })) {
    addSysline('Not connected, so the question was not sent. Try again once the connection is back.', true);
    return false;
  }
  noteAnswerSent();
  return true;
}

micBtn.addEventListener('click', toggleMic);

$('ask').addEventListener('submit', (e) => {
  e.preventDefault();
  const input = $('ask-input');
  const text = input.value.trim();
  if (text && sendText(text)) input.value = '';
});

for (const btn of document.querySelectorAll('.try-q')) {
  btn.addEventListener('click', () => {
    const q = btn.dataset.q ?? btn.textContent;
    exampleSent.add(q.trim());
    if (!sendText(q)) { exampleSent.delete(q.trim()); $('ask-input').value = q; }
  });
}

document.addEventListener('keydown', (e) => {
  if (e.code !== 'Space' || e.repeat || e.altKey || e.ctrlKey || e.metaKey) return;
  const target = e.target instanceof Element ? e.target : null;
  if (target?.closest('input, textarea, select, button, a, [contenteditable="true"]')) return;
  e.preventDefault();
  toggleMic();
});

// The first gesture anywhere unlocks audio output, so a typed question still gets a spoken answer.
document.addEventListener('pointerdown', () => ensureAudio(), { once: true });
document.addEventListener('keydown', () => ensureAudio(), { once: true });

$('banner-reload').addEventListener('click', () => location.reload());

// ====================================================================== dev replay

async function startReplay(name) {
  document.title = `Replay · ${document.title}`;
  document.body.dataset.replay = name;
  setConn('connecting', 'Loading replay', `Replay of ${name}`);
  let msgs;
  try {
    // ?replay=happy_en reads /replay/happy_en.json, or /replay/msgs_happy_en.json as the recorder names it.
    let res = await fetch(`/replay/${encodeURIComponent(name)}.json`, { cache: 'no-store' });
    if (res.status === 404 && !name.startsWith('msgs_')) {
      res = await fetch(`/replay/msgs_${encodeURIComponent(name)}.json`, { cache: 'no-store' });
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    msgs = await res.json();
    if (!Array.isArray(msgs)) throw new Error('not a list of messages');
  } catch (err) {
    setConn('offline', 'Replay not loaded');
    showBanner(`Could not load the replay “${name}”: ${err.message}.`);
    return;
  }
  const speed = Math.min(100, Math.max(0.1, num(params.get('speed')) ?? 1));
  const at = Number.parseInt(params.get('at') ?? '', 10);
  const play = (msg) => {
    try {
      dispatch(msg);
    } catch (err) {
      console.warn('AdPilot replay: could not handle a message', err);
    }
  };
  if (Number.isInteger(at)) {
    msgs.slice(0, Math.max(0, at + 1)).forEach(play);
    return;
  }
  let i = 0;
  const step = () => {
    const msg = msgs[i];
    play(msg);
    i += 1;
    if (i >= msgs.length) return;
    const gap = (num(msgs[i]?._t) ?? 0) - (num(msg?._t) ?? 0);
    setTimeout(step, Math.max(0, Math.min(gap, 30) * 1000) / speed);
  };
  if (msgs.length) step();
}

// ====================================================================== start

if (REPLAY) {
  startReplay(REPLAY);
} else {
  loadState(true);
  connect();
}
