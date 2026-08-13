/* Atrium panel client.
 *
 * Runs inside the Zoom App panel (an embedded webview), or in a plain browser
 * for development. No build step, no dependencies beyond the Zoom Apps SDK.
 *
 * Three things here are load-bearing and were each a live bug before:
 *
 *  1. **Only the leader posts to chat.** Every participant with the panel open
 *     receives the same broadcast. If each one calls sendMessageToChat, a result
 *     appears once per open panel. The server elects one leader per space and
 *     tells it so; everyone else renders without posting.
 *
 *  2. **Replayed messages never post.** A panel that reconnects is caught up
 *     from a server-side buffer. Those messages carry `replay: true` and are
 *     rendered only — otherwise one dropped WebSocket re-posted the whole
 *     backlog into the meeting.
 *
 *  3. **Chat posts are idempotent by id.** Belt and braces for the two above.
 *
 * All user- and agent-supplied text goes in via textContent. Nothing built from
 * a server message is ever assigned to innerHTML.
 */
'use strict';

// ── Constants ────────────────────────────────────────────────────────────────

const MAX_ACTIVITY_LINES = 40;
const MAX_TRANSCRIPT_LINES = 200;
const RECONNECT_MAX_MS = 15000;

// ── State ────────────────────────────────────────────────────────────────────

const state = {
  ws: null,
  connectedSpace: null,  // the space the live socket is actually bound to
  reconnectMs: 750,
  space: 'dev-space',
  parentUuid: null,
  userName: 'panel',
  zoom: false,
  leader: false,
  postedChatIds: new Set(),
  cards: new Map(),      // id -> {root, body, activity, ...}
  proposals: new Map(),  // id -> {total}
  renderedIds: new Set(),// frame ids already turned into a card (reconnect dedupe)
  heardCount: 0,
};

// ── DOM ──────────────────────────────────────────────────────────────────────

const $ = (id) => document.getElementById(id);
const el = {};
{
  const missing = [];
  for (const id of [
    'feed', 'empty', 'banner', 'statusbar', 'phase-dot', 'phase-text', 'phase-count',
    'heard', 'heard-speaker', 'heard-text', 'btn-power', 'power-label',
    'btn-transcript', 'btn-transcript-close', 'transcript-panel', 'transcript-list',
    'transcript-empty', 'composer', 'composer-input', 'composer-send',
  ]) {
    el[id] = $(id);
    // A missing id must degrade to a dead widget, never a null deref that takes
    // out boot. A single absent element ('statusbar', once) made setStatus()
    // throw before connect() ran — the panel rendered and never opened its
    // socket, in a way every stubbed test happily missed.
    if (!el[id]) {
      missing.push(id);
      el[id] = document.createElement('div');
    }
  }
  if (missing.length) console.error('panel DOM is missing ids:', missing);
}

// ── Small helpers ────────────────────────────────────────────────────────────

function node(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text != null) n.textContent = String(text);
  return n;
}

/** Only http(s) survives; anything else becomes inert. */
function safeUrl(url) {
  const s = String(url || '');
  return /^https?:\/\//i.test(s) ? s : '';
}

function send(obj) {
  if (state.ws && state.ws.readyState === WebSocket.OPEN) {
    state.ws.send(JSON.stringify(obj));
    return true;
  }
  return false;
}

function atBottom() {
  const f = el.feed;
  return f.scrollHeight - f.scrollTop - f.clientHeight < 80;
}

function addCard(root) {
  if (el.empty && el.empty.parentNode) el.empty.remove();
  const stick = atBottom();
  el.feed.appendChild(root);
  if (stick) el.feed.scrollTop = el.feed.scrollHeight;
  return root;
}

function banner(text, level) {
  if (!text) { el.banner.hidden = true; return; }
  el.banner.textContent = text;
  el.banner.dataset.level = level || 'warn';
  el.banner.hidden = false;
}

// ── Status ───────────────────────────────────────────────────────────────────

const PHASES = {
  offline:   'Not connected',
  idle:      'Idle',
  listening: 'Listening',
  thinking:  'Thinking',
  working:   'Working',
};

function setStatus(phase, detail, running) {
  el.statusbar.dataset.phase = phase;
  el['phase-text'].textContent = detail || PHASES[phase] || phase;
  const bits = [];
  if (state.heardCount) bits.push(`${state.heardCount} heard`);
  if (running) bits.push(`${running} running`);
  el['phase-count'].textContent = bits.join(' · ');
}

// ── Zoom SDK ─────────────────────────────────────────────────────────────────

const CAPABILITIES = [
  'getRunningContext', 'getMeetingUUID', 'getUserContext',
  'sendMessageToChat', 'startRTMS', 'stopRTMS', 'getRTMSStatus',
  'onRTMSStatusChange',
];

/** Reject after `ms` if `promise` has not settled. */
function withTimeout(promise, ms, label) {
  return Promise.race([
    promise,
    new Promise((_resolve, reject) =>
      setTimeout(() => reject(new Error(`${label} timed out after ${ms}ms`)), ms)),
  ]);
}

async function initZoom() {
  if (typeof zoomSdk === 'undefined') {
    banner('Browser preview — Zoom not detected. Chat posting will offer a copy button.');
    applySpaceFromQuery();
    return;
  }
  try {
    // Bounded twice over: the SDK's own timeout, plus a race, because a wedged
    // Zoom client has been observed ignoring the former and never settling.
    const cfg = await withTimeout(
      zoomSdk.config({ capabilities: CAPABILITIES, version: '0.16.0', timeout: 8000 }),
      10000,
      'zoomSdk.config',
    );
    state.zoom = true;

    // A capability missing from the Marketplace app does NOT fail config() —
    // it comes back here and then throws 40316 at the moment you use it.
    // Surfacing it now turns a mystifying runtime failure into a setup note.
    if (cfg && cfg.unsupportedApis && cfg.unsupportedApis.length) {
      banner(`Zoom app is missing: ${cfg.unsupportedApis.join(', ')} — enable these under Add APIs.`);
    }

    try {
      const uuid = await withTimeout(zoomSdk.getMeetingUUID(), 8000, 'getMeetingUUID');
      if (uuid && uuid.meetingUUID) {
        state.space = uuid.meetingUUID;
        // In a breakout room meetingUUID is the *breakout*, which RTMS never
        // publishes to. Keep the parent so the server can fall back to it.
        state.parentUuid = uuid.parentUUID || null;
        if (state.parentUuid) {
          banner('Breakout room detected — Atrium hears the main meeting, not this room.');
        }
      }
    } catch (e) { console.warn('getMeetingUUID failed', e); }

    // Inside Zoom but with no meeting id, everything downstream routes to a
    // space RTMS never publishes to. Say so instead of failing silently.
    if (state.space === 'dev-space') {
      banner('Could not get the meeting ID from Zoom — voice will not route. Try closing and reopening the panel.', 'error');
    }

    try {
      const user = await zoomSdk.getUserContext();
      if (user && user.screenName) state.userName = user.screenName;
    } catch { /* identity is a nicety, not a requirement */ }

    await initRtmsControls();
  } catch (err) {
    console.warn('Zoom SDK config failed:', err);
    banner('Zoom SDK unavailable — running in preview mode.');
  }
  applySpaceFromQuery();
}

function applySpaceFromQuery() {
  const q = new URLSearchParams(location.search).get('space');
  if (q && state.space === 'dev-space') state.space = q;
}

async function initRtmsControls() {
  let live = false;
  try {
    const res = await zoomSdk.getRTMSStatus();
    live = readRtmsStatus(res);
  } catch (err) {
    // Older desktop client, or the API is not enabled on the Marketplace app.
    console.warn('getRTMSStatus unavailable:', err);
    el['power-label'].textContent = 'RTMS n/a';
    el['btn-power'].disabled = true;
    return;
  }
  try {
    zoomSdk.onRTMSStatusChange((e) => {
      // The event is flat and adds 'resumed'; the getter is not. Different shapes.
      const on = !!e && (e.status === 'started' || e.status === 'resumed');
      paintPower(on);
    });
  } catch (err) { console.warn('onRTMSStatusChange unavailable:', err); }
  paintPower(live);
}

/** getRTMSStatus resolves to { rtmsStatus: [ {status}, ... ] }. */
function readRtmsStatus(res) {
  const list = res && res.rtmsStatus;
  if (!Array.isArray(list)) return false;
  return list.some((s) => s && (s.status === 'started' || s.status === 'paused'));
}

function paintPower(live) {
  el['btn-power'].disabled = false;
  el['btn-power'].classList.toggle('is-live', live);
  el['power-label'].textContent = live ? 'Listening' : 'Start';
  el['btn-power'].onclick = async () => {
    el['btn-power'].disabled = true;
    try {
      if (live) await zoomSdk.stopRTMS();
      else await zoomSdk.startRTMS();
    } catch (err) {
      console.error('RTMS toggle failed:', err);
      banner(`Could not ${live ? 'stop' : 'start'} RTMS: ${err && err.message || err}`, 'error');
    } finally {
      el['btn-power'].disabled = false;
    }
  };
}

// ── WebSocket ────────────────────────────────────────────────────────────────

function connect() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const space = state.space;
  state.connectedSpace = space;
  const url = `${proto}//${location.host}/ws/panel?space=${encodeURIComponent(space)}`;
  const ws = new WebSocket(url);
  state.ws = ws;

  ws.addEventListener('open', () => {
    state.reconnectMs = 750;
    setStatus('listening');
    send({
      type: 'hello',
      meetingUuid: space,
      parentUuid: state.parentUuid,
      userName: state.userName,
      zoom: state.zoom,
    });
  });

  ws.addEventListener('message', (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    try { dispatch(msg); } catch (err) { console.error('panel render failed', msg, err); }
  });

  ws.addEventListener('close', () => {
    // A rebind deliberately closes the old socket; don't let its close handler
    // schedule a competing reconnect to the stale space.
    if (state.ws !== ws) return;
    setStatus('offline');
    state.leader = false;
    setTimeout(() => { if (state.ws === ws) connect(); }, state.reconnectMs);
    state.reconnectMs = Math.min(state.reconnectMs * 2, RECONNECT_MAX_MS);
  });

  ws.addEventListener('error', () => setStatus('offline'));
}

/**
 * Rebind the socket if the real meeting space differs from what we connected
 * with. The socket is opened at boot (bound to 'dev-space') BEFORE the Zoom SDK
 * resolves the real meeting UUID — that ordering is deliberate, because
 * awaiting the SDK first once left the socket unopened forever. The cost is that
 * a live meeting first subscribes to 'dev-space', which RTMS never publishes to,
 * so without this the panel connects and then silently receives nothing.
 */
function rebindIfNeeded() {
  if (state.space === state.connectedSpace) return;
  console.info('rebinding panel socket', state.connectedSpace, '->', state.space);
  // Reconnecting to a new space is a fresh conversation: drop rendered cards so
  // the old space's feed does not bleed into the new one.
  resetFeed();
  const old = state.ws;
  state.ws = null;               // detach the old socket's reconnect handler
  if (old) { try { old.close(); } catch { /* already closing */ } }
  connect();
}

function resetFeed() {
  state.cards.clear();
  state.proposals.clear();
  state.postedChatIds.clear();
  el.feed.innerHTML = '';
  state.renderedIds = new Set();
}

// ── Dispatch ─────────────────────────────────────────────────────────────────

// Card-producing frames carry an id. On reconnect the whole replay buffer is
// re-sent, so the same id would render a second card without this guard.
const _CARD_FRAMES = new Set([
  'answer', 'task', 'task.done', 'artifact', 'proposal', 'suggestion',
]);

function alreadyRendered(msg) {
  const id = msg.id || msg.taskId;
  if (!id || !_CARD_FRAMES.has(msg.type)) return false;
  const key = `${msg.type}:${id}`;
  if (state.renderedIds.has(key)) return true;
  state.renderedIds.add(key);
  return false;
}

const _CHAT_POST_FRAMES = new Set(['chat', 'answer', 'task.done']);

function dispatch(msg) {
  if (alreadyRendered(msg)) {
    // A duplicate card frame (e.g. same-session socket reconnect re-sending the
    // replay buffer). Don't render a second card — but a chat-posting frame that
    // was never acked must still be posted, so route it to the post path only.
    // postToChat's own per-id guard prevents an actual double-post.
    if (_CHAT_POST_FRAMES.has(msg.type)) {
      const text = msg.message ?? msg.chatMessage ?? msg.text;
      const wants = msg.type === 'chat' || msg.postToChat;
      if (wants && text) postToChat(msg.id, text, null, msg.replay, msg.postedAlready);
    }
    return;
  }
  switch (msg.type) {
    case 'role':          state.leader = !!msg.leader; break;
    case 'status':        onStatus(msg); break;
    case 'heard':         onHeard(msg); break;
    case 'notice':        banner(msg.text, msg.level); break;
    case 'answer':        renderAnswer(msg); break;
    case 'task':          renderTask(msg); break;
    case 'task.activity': renderActivity(msg); break;
    case 'task.done':     renderTaskDone(msg); break;
    case 'artifact':      renderArtifact(msg); break;
    case 'proposal':      renderProposal(msg); break;
    case 'countdown':     renderCountdown(msg); break;
    case 'suggestion':    renderSuggestion(msg); break;
    case 'question':      renderQuestion(msg); break;
    case 'chat':          renderChat(msg); break;
    default:              console.debug('unknown panel message', msg.type);
  }
}

function onStatus(msg) {
  if (typeof msg.heard === 'number') state.heardCount = msg.heard;
  setStatus(msg.phase || 'listening', msg.detail, msg.running);
}

function onHeard(msg) {
  el.heard.hidden = false;
  el['heard-speaker'].textContent = `${msg.speaker || '?'}:`;
  el['heard-text'].textContent = msg.text || '';

  const li = node('li');
  li.appendChild(node('b', null, `${msg.speaker || '?'} `));
  li.appendChild(document.createTextNode(msg.text || ''));
  el['transcript-list'].appendChild(li);
  while (el['transcript-list'].children.length > MAX_TRANSCRIPT_LINES) {
    el['transcript-list'].removeChild(el['transcript-list'].firstChild);
  }
  el['transcript-empty'].hidden = true;
}

// ── Cards ────────────────────────────────────────────────────────────────────

function shell(kind, label) {
  const root = node('div', `card is-${kind}`);
  const head = node('div', 'card-head');
  head.appendChild(node('span', null, label));
  root.appendChild(head);
  return { root, head };
}

function renderChat(msg) {
  // An echo request ("post X in the chat"). Give it a visible card with a
  // receipt, so if auto-posting is unavailable the copy-button fallback has
  // somewhere to appear instead of the message vanishing with no trace.
  const { root } = shell('answer', '💬 Chat');
  root.appendChild(node('p', 'card-body is-answer', msg.message || ''));
  const receipt = node('div', 'receipt');
  root.appendChild(receipt);
  addCard(root);
  postToChat(msg.id, msg.message, receipt, msg.replay, msg.postedAlready);
}

function renderAnswer(msg) {
  const { root } = shell('answer', '💬 Answer');
  if (msg.question) root.appendChild(node('h3', 'card-title', msg.question));
  root.appendChild(node('p', 'card-body is-answer', msg.text || ''));

  const receipt = node('div', 'receipt');
  root.appendChild(receipt);
  addCard(root);

  if (msg.postToChat) postToChat(msg.id, msg.text, receipt, msg.replay, msg.postedAlready);
}

function renderTask(msg) {
  const { root, head } = shell('task', '⚙️ Working');
  const spinner = node('span', 'thinking');
  spinner.append(node('i'), node('i'), node('i'));
  head.appendChild(node('span', 'spacer'));
  head.appendChild(spinner);

  root.appendChild(node('h3', 'card-title', msg.title || 'Task'));
  if (msg.brief) root.appendChild(node('p', 'card-body', msg.brief));

  const activity = node('div', 'activity');
  root.appendChild(activity);

  const actions = node('div', 'actions');
  const stop = node('button', 'btn btn-danger', 'Stop');
  stop.addEventListener('click', () => {
    send({ type: 'action', action: 'cancel', id: msg.id });
    stop.disabled = true;
    stop.textContent = 'Stopping…';
  });
  actions.appendChild(stop);
  root.appendChild(actions);

  state.cards.set(msg.id, { root, activity, actions, spinner });
  addCard(root);
}

function renderActivity(msg) {
  const card = state.cards.get(msg.id);
  if (!card) return;
  const line = node('div', 'activity-line');
  line.appendChild(node('b', null, msg.ok === false ? '⨯ ' : '· '));
  line.appendChild(document.createTextNode(
    `${msg.tool || ''}${msg.detail ? ' ' + msg.detail : ''}`.trim(),
  ));
  card.activity.appendChild(line);
  while (card.activity.children.length > MAX_ACTIVITY_LINES) {
    card.activity.removeChild(card.activity.firstChild);
  }
  card.activity.scrollTop = card.activity.scrollHeight;
}

function renderTaskDone(msg) {
  const card = state.cards.get(msg.id);
  const failed = msg.status === 'failed' || msg.status === 'stopped';
  const label = failed ? '⚠️ Stopped' : '✅ Done';
  // The fallback card (no live task card, e.g. a failure replayed to a fresh
  // panel) must reflect the real status, not a hardcoded success label.
  const root = card ? card.root : shell(failed ? 'failed' : 'done', label).root;

  if (card) {
    card.root.classList.remove('is-task');
    card.root.classList.add(failed ? 'is-failed' : 'is-done');
    if (card.spinner) card.spinner.remove();
    if (card.actions) card.actions.remove();
    const labelEl = card.root.querySelector('.card-head span');
    if (labelEl) labelEl.textContent = label;
  }

  if (msg.summary) {
    const body = node('p', 'card-body is-answer', msg.summary);
    root.appendChild(body);
  }
  const receipt = node('div', 'receipt');
  root.appendChild(receipt);
  if (!card) addCard(root);
  else if (atBottom()) el.feed.scrollTop = el.feed.scrollHeight;

  if (msg.postToChat && msg.chatMessage) {
    postToChat(msg.id, msg.chatMessage, receipt, msg.replay, msg.postedAlready);
  }
  state.cards.delete(msg.id);
}

function renderArtifact(msg) {
  const { root } = shell('done', msg.isImage ? '🖼️ Artifact' : '📎 Artifact');
  root.appendChild(node('h3', 'card-title', msg.filename || 'file'));

  const url = safeUrl(msg.url);
  if (msg.isImage && url) {
    const img = document.createElement('img');
    img.className = 'artifact-img';
    img.src = url;
    img.alt = msg.caption || msg.filename || 'artifact';
    img.loading = 'lazy';
    img.addEventListener('click', () => lightbox(url));
    img.addEventListener('error', () => {
      img.replaceWith(node('p', 'artifact-meta', 'Preview unavailable — open the link below.'));
    });
    root.appendChild(img);
  }
  if (url) {
    const a = document.createElement('a');
    a.className = 'artifact-link';
    a.href = url;
    a.textContent = msg.filename || url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    root.appendChild(a);
  }
  if (msg.caption && msg.caption !== msg.filename) {
    root.appendChild(node('p', 'artifact-meta', msg.caption));
  }
  addCard(root);
}

function lightbox(url) {
  const box = node('div', 'lightbox');
  const img = document.createElement('img');
  img.src = url;
  box.appendChild(img);
  box.addEventListener('click', () => box.remove());
  document.body.appendChild(box);
}

function renderProposal(msg) {
  const { root, head } = shell('proposal', '🔔 About to start');
  const timer = node('span', 'timer', `${msg.seconds}s`);
  head.appendChild(node('span', 'spacer'));
  head.appendChild(timer);

  root.appendChild(node('h3', 'card-title', msg.title || ''));
  if (msg.brief) root.appendChild(node('p', 'card-body', msg.brief));

  if (Array.isArray(msg.evidence) && msg.evidence.length) {
    const ul = node('ul', 'evidence');
    for (const q of msg.evidence.slice(0, 3)) ul.appendChild(node('li', null, `“${q}”`));
    root.appendChild(ul);
  }

  const bar = node('div', 'countdown');
  const fill = node('div', 'countdown-fill');
  bar.appendChild(fill);
  root.appendChild(bar);

  const actions = node('div', 'actions');
  const cancel = node('button', 'btn btn-danger', 'Cancel');
  cancel.addEventListener('click', () => {
    send({ type: 'action', action: 'cancel', id: msg.id });
    root.remove();
    state.proposals.delete(msg.id);
  });
  const now = node('button', 'btn btn-primary', 'Run now');
  now.addEventListener('click', () => {
    send({ type: 'action', action: 'run', id: msg.id });
    actions.remove();
    bar.remove();
  });
  actions.append(now, cancel);
  root.appendChild(actions);

  state.proposals.set(msg.id, {
    total: Math.max(1, msg.seconds || 1), timer, fill, root, actions, bar,
  });
  addCard(root);
}

/** The countdown reached zero: the server is now starting the task. Stop
 *  offering Cancel/Run-now on a decision that has already been made. */
function expireProposal(id) {
  const p = state.proposals.get(id);
  if (!p) return;
  state.proposals.delete(id);
  p.timer.textContent = 'starting…';
  if (p.bar) p.bar.remove();
  if (p.actions) p.actions.remove();
}

function renderCountdown(msg) {
  const p = state.proposals.get(msg.id);
  if (!p) return;
  const left = Math.max(0, msg.secondsLeft || 0);
  p.timer.textContent = `${left}s`;
  const pct = Math.max(0, Math.min(100, (left / p.total) * 100));
  p.fill.style.width = `${pct}%`;
  p.fill.classList.toggle('is-urgent', pct < 34);
  // At zero the server proceeds to run it; the buttons no longer decide anything.
  if (left <= 0) expireProposal(msg.id);
}

function renderSuggestion(msg) {
  const { root } = shell('suggestion', '💡 Suggestion');
  root.appendChild(node('h3', 'card-title', msg.title || ''));
  if (msg.brief) root.appendChild(node('p', 'card-body', msg.brief));
  if (Array.isArray(msg.signals) && msg.signals.length) {
    const chips = node('div', 'chips');
    for (const s of msg.signals.slice(0, 4)) chips.appendChild(node('span', 'chip', s));
    root.appendChild(chips);
  }

  const actions = node('div', 'actions');
  const run = node('button', 'btn btn-primary', 'Do it');
  run.addEventListener('click', () => {
    send({ type: 'action', action: 'run', id: msg.id });
    root.remove();
  });
  const dismiss = node('button', 'btn', 'Dismiss');
  dismiss.addEventListener('click', () => {
    send({ type: 'action', action: 'dismiss', id: msg.id });
    root.remove();
  });
  actions.append(run, dismiss);
  root.appendChild(actions);
  addCard(root);
}

function renderQuestion(msg) {
  const { root } = shell('proposal', '❓ Atrium asks');
  root.appendChild(node('p', 'card-body is-answer', msg.question || ''));

  const actions = node('div', 'actions');
  const answer = (value) => {
    send({ type: 'action', action: 'answer', id: msg.id, requestId: msg.requestId, value });
    actions.querySelectorAll('button, input').forEach((b) => { b.disabled = true; });
  };
  for (const choice of (msg.choices || []).slice(0, 4)) {
    const b = node('button', 'btn', choice);
    b.addEventListener('click', () => answer(choice));
    actions.appendChild(b);
  }
  root.appendChild(actions);

  const row = node('div', 'actions');
  const input = document.createElement('input');
  input.className = 'composer-input';
  input.placeholder = 'Type a reply…';
  const go = node('button', 'btn btn-primary', 'Send');
  const submit = () => {
    const v = input.value.trim();
    if (v) { answer(v); input.disabled = true; go.disabled = true; }
  };
  go.addEventListener('click', submit);
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
  row.append(input, go);
  root.appendChild(row);
  addCard(root);
}

// ── Posting into the meeting chat ────────────────────────────────────────────

async function postToChat(id, message, receipt, replay, postedAlready) {
  if (!message) return;

  // Replayed catch-up traffic. Re-posting ALL of it is how a dropped socket
  // once spammed the meeting with its whole backlog — but a message the server
  // says was never acked (produced while no leader was connected) genuinely was
  // not posted, so the reconnecting leader should post it now.
  if (replay) {
    if (postedAlready) {
      if (receipt) { receipt.className = 'receipt is-ok'; receipt.textContent = '📤 posted to meeting chat'; }
      return;
    }
    if (!state.leader) {
      // Not our job to post, but never claim it was: offer recovery.
      if (receipt) offerCopy(receipt, message, 'Not yet posted.');
      return;
    }
    // Leader, and this was never posted — fall through and post it now.
  }
  // One post per message, and only from the elected leader.
  const key = id || message;
  if (state.postedChatIds.has(key)) return;
  if (!state.leader) {
    if (receipt) { receipt.className = 'receipt'; receipt.textContent = 'posted by another panel'; }
    return;
  }
  state.postedChatIds.add(key);

  if (state.zoom) {
    try {
      await zoomSdk.sendMessageToChat({ message });
      send({ type: 'chat.ack', id, ok: true });
      if (receipt) { receipt.className = 'receipt is-ok'; receipt.textContent = '📤 posted to meeting chat'; }
      return;
    } catch (err) {
      console.warn('sendMessageToChat failed:', err);
      send({ type: 'chat.ack', id, ok: false, error: String(err && err.message || err) });
      state.postedChatIds.delete(key);
    }
  } else {
    send({ type: 'chat.ack', id, ok: false, error: 'no zoom sdk' });
  }

  // Fall back to something the human can act on rather than losing the message.
  if (receipt) offerCopy(receipt, message, 'Could not post automatically.');
}

/** Show a copy-to-clipboard recovery button so a message is never truly lost. */
function offerCopy(receipt, message, note) {
  receipt.className = 'receipt is-warn';
  receipt.textContent = `${note} `;
  const copy = node('button', 'btn', 'Copy');
  copy.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(message); }
    catch {
      const ta = document.createElement('textarea');
      ta.value = message;
      ta.style.cssText = 'position:fixed;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    copy.textContent = 'Copied ✓';
    setTimeout(() => { copy.textContent = 'Copy'; }, 2000);
  });
  receipt.appendChild(copy);
}

// ── Composer & chrome ────────────────────────────────────────────────────────

function ask(text) {
  const t = String(text || '').trim();
  if (!t) return;
  if (!send({ type: 'ask', text: t })) {
    banner('Not connected to Atrium — retrying…', 'error');
    return;
  }
  const { root } = shell('answer', '🙋 You');
  root.appendChild(node('p', 'card-body is-answer', t));
  addCard(root);
  el['composer-input'].value = '';
}

function wireChrome() {
  el.composer.addEventListener('submit', (e) => {
    e.preventDefault();
    ask(el['composer-input'].value);
  });

  const toggle = (show) => {
    el['transcript-panel'].hidden = !show;
    el['btn-transcript'].setAttribute('aria-expanded', String(show));
  };
  el['btn-transcript'].addEventListener('click', () => toggle(el['transcript-panel'].hidden));
  el['btn-transcript-close'].addEventListener('click', () => toggle(false));

  // The empty-state examples double as one-tap demo triggers.
  document.querySelectorAll('.empty-examples li[data-example]').forEach((li) => {
    li.addEventListener('click', () => ask(li.dataset.example));
  });
}

// ── Boot ─────────────────────────────────────────────────────────────────────

(async () => {
  // Nothing above connect() may be allowed to prevent it from running: a
  // throw here means a panel that renders, says "Not connected", and retries
  // nothing — the worst failure mode this file has actually shipped. Twice.
  try { wireChrome(); } catch (err) { console.error('chrome wiring failed', err); }
  try { setStatus('offline'); } catch (err) { console.error('status init failed', err); }

  // Connect to the server FIRST, before touching the Zoom SDK.
  //
  // These are independent, and the ordering matters more than it looks:
  // `zoomSdk.config()` can hang forever inside the real Zoom client rather than
  // rejecting, and an `await` on a promise that never settles is not something
  // try/catch can save you from. Awaiting it here meant the WebSocket was never
  // even attempted — the panel rendered, said "Not connected", and retried
  // nothing, because the line that opens the socket had not run yet.
  connect();

  // Now Zoom, on its own time and unable to block anything above. Once it
  // resolves the real meeting UUID, rebind the socket from 'dev-space' to it.
  initZoom().then(rebindIfNeeded).catch((err) => {
    console.error('Zoom init failed', err);
    // Leaving the pill on its initial "Connecting…" would imply work still in
    // progress. Say plainly that the Zoom half gave up; the server half is fine.
    el['power-label'].textContent = 'Zoom n/a';
    el['btn-power'].disabled = true;
    banner(`Zoom features unavailable (${err.message}) — typing still works.`);
  });
})();
