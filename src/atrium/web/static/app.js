/* app.js — Atrium Panel
 * Vanilla ES2022, no build step, no dependencies beyond the Zoom Apps SDK.
 * Runs inside the Zoom App panel or in "browser preview" mode when the Zoom
 * client is not present.
 */
'use strict';

// ── Constants ─────────────────────────────────────────────────────────────────
const MAX_PROGRESS_LINES = 30;

// ── State ─────────────────────────────────────────────────────────────────────
let ws = null;
let wsReconnectDelay = 1000;
let meetingUuid = 'dev-space';
let zoomAvailable = false;
let progressContainer = null;

// Per-proposal tracking for countdown bar updates: taskId → { totalSeconds }
const proposalMeta = {};

// ── Helpers ───────────────────────────────────────────────────────────────────

/** Escape all user-supplied text before inserting into HTML attributes or innerHTML. */
function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/** Only allow http/https URLs; everything else is mapped to '#'. */
function safeUrl(url) {
  return /^https?:\/\//i.test(String(url)) ? url : '#';
}

function appendToFeed(el) {
  const empty = document.getElementById('feed-empty');
  if (empty) empty.remove();
  document.getElementById('feed').appendChild(el);
  el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function send(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(obj));
  }
}

function setPill(id, text, kind) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text;
  el.className = `pill pill-${kind}`;
}

function renderPipeline(msg) {
  const phase = msg.phase || 'idle';
  const labels = {
    idle: ['Idle', 'idle'],
    listening: ['Listening', 'ok'],
    detecting: ['Detecting…', 'warn'],
    proposing: ['Proposed', 'work'],
    running: ['Agent running', 'work'],
  };
  const [label, kind] = labels[phase] || ['Idle', 'idle'];
  const running = Number(msg.running || 0);
  const phaseText = running > 0 && phase !== 'running'
    ? `${label} · ${running} active`
    : (phase === 'running' && msg.detail ? `Running: ${msg.detail}` : label);
  setPill('phase-pill', phaseText, kind);

  if (msg.text) {
    const heard = document.getElementById('heard-line');
    const count = msg.heardCount != null ? ` (#${msg.heardCount})` : '';
    heard.innerHTML = `<strong>Heard${escapeHtml(count)}:</strong> ${escapeHtml(msg.speaker || '?')} — ${escapeHtml(msg.text)}`;
  }
  if (msg.detail || phase === 'listening' || phase === 'idle' || phase === 'detecting' || phase === 'proposing' || phase === 'running') {
    const work = document.getElementById('work-line');
    if (phase === 'running') {
      work.innerHTML = `<strong>Working:</strong> ${escapeHtml(msg.detail || 'agent')}`;
    } else if (phase === 'proposing') {
      work.innerHTML = `<strong>Proposed:</strong> ${escapeHtml(msg.detail || 'action')}`;
    } else if (phase === 'detecting') {
      work.innerHTML = `<strong>Status:</strong> ${escapeHtml(msg.detail || 'Scanning…')}`;
    } else if (msg.detail) {
      work.innerHTML = `<strong>Status:</strong> ${escapeHtml(msg.detail)}`;
    } else if (running === 0) {
      work.textContent = 'No agent running';
    }
  }
}

// ── Zoom SDK init ─────────────────────────────────────────────────────────────

async function initZoom() {
  const banner = document.getElementById('connection-banner');
  try {
    await zoomSdk.config({
      capabilities: [
        'getRunningContext',
        'getMeetingUUID',
        'getMeetingContext',
        'getUserContext',
        'sendMessageToChat',
        'showNotification',
        'startRTMS',
        'stopRTMS',
        'getRTMSStatus',
        'onRTMSStatusChange',
        'onMessage',
      ],
      version: '0.16.0',
    });

    zoomAvailable = true;
    banner.hidden = true;
    document.getElementById('btn-start-atrium').disabled = false;

    const uuidRes = await zoomSdk.getMeetingUUID();
    if (uuidRes && uuidRes.meetingUUID) meetingUuid = uuidRes.meetingUUID;

    zoomSdk.onRTMSStatusChange((data) => updateRtmsStatus(data));
    const statusRes = await zoomSdk.getRTMSStatus();
    updateRtmsStatus(statusRes);

  } catch (err) {
    console.warn('Zoom SDK unavailable (browser preview):', err && err.message);
    banner.hidden = false;
  }

  // Query-param fallback: ?space=<id> lets you point at a specific space in a browser.
  const spaceParam = new URLSearchParams(window.location.search).get('space');
  if (meetingUuid === 'dev-space' && spaceParam) meetingUuid = spaceParam;
}

// ── RTMS controls ─────────────────────────────────────────────────────────────

function updateRtmsStatus(status) {
  const dot = document.getElementById('rtms-dot');
  const btn = document.getElementById('btn-start-atrium');
  const active = !!(status && (status.status === 'started' || status.isActive === true));
  dot.className = `status-dot ${active ? 'dot-active' : 'dot-inactive'}`;
  dot.title = active ? 'RTMS active' : 'RTMS inactive';
  btn.textContent = active ? 'Stop Atrium' : 'Start Atrium';
  btn.disabled = !zoomAvailable;
  btn.onclick = active ? stopAtrium : startAtrium;
  setPill('rtms-pill', active ? 'RTMS on' : 'RTMS off', active ? 'ok' : 'bad');
}

async function startAtrium() {
  try { await zoomSdk.startRTMS(); }
  catch (err) { console.error('startRTMS failed:', err); }
}

async function stopAtrium() {
  try { await zoomSdk.stopRTMS(); }
  catch (err) { console.error('stopRTMS failed:', err); }
}

// ── WebSocket ─────────────────────────────────────────────────────────────────

function connectWs() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(`${proto}//${location.host}/ws/panel?space=${encodeURIComponent(meetingUuid)}`);

  ws.addEventListener('open', () => {
    wsReconnectDelay = 1000;
    setPill('ws-pill', 'Server connected', 'ok');
    send({ type: 'hello', meetingUuid, userName: 'panel' });
  });

  ws.addEventListener('message', (ev) => {
    let data;
    try { data = JSON.parse(ev.data); } catch { return; }
    handleMessage(data);
  });

  ws.addEventListener('close', () => {
    setPill('ws-pill', 'Server offline', 'bad');
    setTimeout(() => {
      wsReconnectDelay = Math.min(wsReconnectDelay * 2, 30000);
      connectWs();
    }, wsReconnectDelay);
  });

  ws.addEventListener('error', () => {
    setPill('ws-pill', 'Server offline', 'bad');
  });
}

// ── Message dispatch ──────────────────────────────────────────────────────────

function handleMessage(msg) {
  const handlers = {
    proposal: renderProposal,
    countdown: updateCountdown,
    progress: renderProgress,
    log: renderLog,
    question: renderQuestion,
    approval: renderApproval,
    artifact: renderArtifact,
    result: renderResult,
    pipeline: renderPipeline,
    chat: renderChat,
  };
  const fn = handlers[msg.type];
  if (fn) fn(msg);
  else console.debug('Unknown panel message type:', msg.type);
}

// ── Proposal card ─────────────────────────────────────────────────────────────

function renderProposal(msg) {
  const card = document.createElement('div');
  card.className = 'card card-proposal';
  card.dataset.taskId = msg.taskId;

  // Header row: label + live countdown timer
  const hdr = document.createElement('div');
  hdr.className = 'card-header';
  const lbl = document.createElement('span');
  lbl.className = 'card-label';
  lbl.textContent = '🚀 Proposed Action';
  const timer = document.createElement('span');
  timer.className = 'proposal-timer';
  timer.id = `timer-${msg.taskId}`;
  timer.textContent = `${msg.seconds}s`;
  hdr.append(lbl, timer);

  const titleEl = document.createElement('h3');
  titleEl.className = 'proposal-title';
  titleEl.textContent = msg.title;

  const briefEl = document.createElement('p');
  briefEl.className = 'proposal-brief';
  briefEl.id = `brief-${msg.taskId}`;
  briefEl.textContent = msg.brief;

  card.append(hdr, titleEl, briefEl);

  // Evidence quotes (from transcript)
  if (msg.evidence && msg.evidence.length) {
    const ul = document.createElement('ul');
    ul.className = 'evidence-list';
    for (const quote of msg.evidence) {
      const li = document.createElement('li');
      li.className = 'evidence-quote';
      li.textContent = `"${quote}"`;
      ul.appendChild(li);
    }
    card.appendChild(ul);
  }

  // Animated countdown bar
  const barWrap = document.createElement('div');
  barWrap.className = 'countdown-bar-wrap';
  const bar = document.createElement('div');
  bar.className = 'countdown-bar';
  bar.id = `bar-${msg.taskId}`;
  bar.style.width = '100%';
  barWrap.appendChild(bar);
  card.appendChild(barWrap);

  // Action buttons
  const actions = document.createElement('div');
  actions.className = 'card-actions';

  const cancelBtn = document.createElement('button');
  cancelBtn.className = 'btn btn-danger';
  cancelBtn.textContent = 'Cancel';
  cancelBtn.addEventListener('click', () => {
    send({ type: 'action', action: 'cancel', taskId: msg.taskId });
    card.remove();
    delete proposalMeta[msg.taskId];
  });

  const editBtn = document.createElement('button');
  editBtn.className = 'btn btn-secondary';
  editBtn.textContent = 'Edit brief';
  editBtn.addEventListener('click', () => startEditBrief(msg.taskId));

  actions.append(cancelBtn, editBtn);
  card.appendChild(actions);

  proposalMeta[msg.taskId] = { totalSeconds: msg.seconds };
  appendToFeed(card);
}

function updateCountdown(msg) {
  const meta = proposalMeta[msg.taskId];
  if (!meta) return;
  const timerEl = document.getElementById(`timer-${msg.taskId}`);
  const barEl = document.getElementById(`bar-${msg.taskId}`);
  if (timerEl) timerEl.textContent = `${msg.secondsLeft}s`;
  if (barEl) {
    const pct = Math.max(0, (msg.secondsLeft / meta.totalSeconds) * 100);
    barEl.style.width = `${pct}%`;
    barEl.classList.toggle('bar-urgent', pct < 30);
  }
}

function startEditBrief(taskId) {
  const briefEl = document.getElementById(`brief-${taskId}`);
  if (!briefEl) return;
  const original = briefEl.textContent;
  const ta = document.createElement('textarea');
  ta.className = 'edit-brief-input';
  ta.value = original;
  briefEl.replaceWith(ta);
  ta.focus();
  ta.addEventListener('blur', () => {
    const updated = ta.value.trim() || original;
    const p = document.createElement('p');
    p.className = 'proposal-brief';
    p.id = `brief-${taskId}`;
    p.textContent = updated;
    ta.replaceWith(p);
    send({ type: 'action', action: 'edit', taskId, value: updated });
  });
}

// ── Progress feed ─────────────────────────────────────────────────────────────
// All progress lines share a single scrolling container capped at MAX_PROGRESS_LINES.

function getProgressFeed() {
  if (progressContainer) return progressContainer;
  progressContainer = document.createElement('div');
  progressContainer.className = 'progress-feed';
  appendToFeed(progressContainer);
  return progressContainer;
}

function renderProgress(msg) {
  const feed = getProgressFeed();
  const line = document.createElement('div');
  line.className = 'progress-line';
  line.textContent = `🔧 ${msg.toolName} · ${msg.detail}`;
  feed.appendChild(line);
  while (feed.children.length > MAX_PROGRESS_LINES) {
    feed.removeChild(feed.firstChild);
  }
  feed.scrollTop = feed.scrollHeight;
}

// ── Log ───────────────────────────────────────────────────────────────────────

function renderLog(msg) {
  const el = document.createElement('div');
  el.className = 'log-line';
  el.textContent = msg.text;
  appendToFeed(el);
}

// ── Direct chat post (agent's post_chat_message tool) ─────────────────────────

function renderChat(msg) {
  const el = document.createElement('div');
  el.className = 'log-line';
  const text = document.createElement('span');
  text.textContent = `💬 ${msg.message} `;
  const status = document.createElement('span');
  status.className = 'chat-status';
  el.append(text, status);
  appendToFeed(el);
  postToMeetingChat(null, msg.message, status);
}

// ── Question card ─────────────────────────────────────────────────────────────

function renderQuestion(msg) {
  const card = document.createElement('div');
  card.className = 'card card-question';

  const hdr = document.createElement('div');
  hdr.className = 'card-header';
  const lbl = document.createElement('span');
  lbl.className = 'card-label';
  lbl.textContent = '❓ Question';
  hdr.appendChild(lbl);

  const qText = document.createElement('p');
  qText.className = 'question-text';
  qText.textContent = msg.question;

  const choicesDiv = document.createElement('div');
  choicesDiv.className = 'choice-buttons';

  const disableCard = () => card.querySelectorAll('button, input').forEach(el => { el.disabled = true; });

  for (const choice of (msg.choices || [])) {
    const btn = document.createElement('button');
    btn.className = 'btn btn-choice';
    btn.textContent = choice;
    btn.addEventListener('click', () => {
      send({ type: 'reply', taskId: msg.taskId, text: choice });
      disableCard();
    });
    choicesDiv.appendChild(btn);
  }

  const freeformRow = document.createElement('div');
  freeformRow.className = 'freeform-row';
  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'freeform-input';
  input.placeholder = 'Or type a response…';
  const sendBtn = document.createElement('button');
  sendBtn.className = 'btn btn-secondary';
  sendBtn.textContent = 'Send';
  const submitFreeform = () => {
    const text = input.value.trim();
    if (!text) return;
    send({ type: 'reply', taskId: msg.taskId, text });
    input.value = '';
    disableCard();
  };
  sendBtn.addEventListener('click', submitFreeform);
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter') submitFreeform(); });
  freeformRow.append(input, sendBtn);

  card.append(hdr, qText, choicesDiv, freeformRow);
  appendToFeed(card);
}

// ── Approval card ─────────────────────────────────────────────────────────────

function renderApproval(msg) {
  const card = document.createElement('div');
  card.className = 'card card-approval';

  const hdr = document.createElement('div');
  hdr.className = 'card-header';
  const lbl = document.createElement('span');
  lbl.className = 'card-label';
  lbl.textContent = '🔐 Approval Required';
  hdr.appendChild(lbl);

  const summaryEl = document.createElement('p');
  summaryEl.className = 'approval-summary';
  summaryEl.textContent = msg.summary;

  const detailEl = document.createElement('p');
  detailEl.className = 'approval-detail';
  detailEl.textContent = msg.detail;

  const actions = document.createElement('div');
  actions.className = 'card-actions';

  const makeBtn = (label, cssClass, action) => {
    const btn = document.createElement('button');
    btn.className = `btn ${cssClass}`;
    btn.textContent = label;
    btn.addEventListener('click', () => {
      send({ type: 'action', action, requestId: msg.requestId, taskId: msg.taskId });
      actions.querySelectorAll('button').forEach(b => { b.disabled = true; });
      card.classList.add('resolved');
    });
    return btn;
  };

  actions.append(makeBtn('Approve', 'btn-success', 'approve'), makeBtn('Deny', 'btn-danger', 'deny'));
  card.append(hdr, summaryEl, detailEl, actions);
  appendToFeed(card);
}

// ── Artifact card ─────────────────────────────────────────────────────────────

function renderArtifact(msg) {
  const card = document.createElement('div');
  card.className = 'card card-artifact';

  const hdr = document.createElement('div');
  hdr.className = 'card-header';
  const lbl = document.createElement('span');
  lbl.className = 'card-label';
  lbl.textContent = msg.isImage ? `🖼️ ${msg.filename}` : `📎 ${msg.filename}`;
  hdr.appendChild(lbl);
  card.appendChild(hdr);

  if (msg.isImage) {
    // The chart appears inline while the meeting is still happening.
    const img = document.createElement('img');
    img.src = safeUrl(msg.url);
    img.alt = msg.caption || msg.filename;
    img.className = 'artifact-image';
    img.loading = 'lazy';
    card.appendChild(img);
  } else {
    const p = document.createElement('p');
    p.className = 'artifact-filename';
    const a = document.createElement('a');
    a.href = safeUrl(msg.url);
    a.textContent = msg.filename;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    p.appendChild(a);
    card.appendChild(p);
  }

  if (msg.caption) {
    const cap = document.createElement('p');
    cap.className = 'artifact-caption';
    cap.textContent = msg.caption;
    card.appendChild(cap);
  }

  appendToFeed(card);
}

// ── Result card ───────────────────────────────────────────────────────────────

function renderResult(msg) {
  const card = document.createElement('div');
  card.className = 'card card-result';

  const hdr = document.createElement('div');
  hdr.className = 'card-header';
  const lbl = document.createElement('span');
  lbl.className = 'card-label';
  lbl.textContent = '✅ Result';
  hdr.appendChild(lbl);

  const titleEl = document.createElement('h3');
  titleEl.className = 'result-title';
  titleEl.textContent = msg.title;

  const summaryEl = document.createElement('p');
  summaryEl.className = 'result-summary';
  summaryEl.textContent = msg.summary;

  card.append(hdr, titleEl, summaryEl);

  if (msg.artifactUrls && msg.artifactUrls.length) {
    const ul = document.createElement('ul');
    ul.className = 'artifact-urls';
    for (const u of msg.artifactUrls) {
      const li = document.createElement('li');
      const a = document.createElement('a');
      a.href = safeUrl(u);
      a.textContent = u;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      li.appendChild(a);
      ul.appendChild(li);
    }
    card.appendChild(ul);
  }

  const chatStatus = document.createElement('div');
  chatStatus.className = 'chat-status';
  card.appendChild(chatStatus);

  appendToFeed(card);

  // Post concise result text to the live meeting chat via the Zoom Apps SDK.
  if (msg.postToChat && msg.chatMessage) {
    postToMeetingChat(msg.taskId, msg.chatMessage, chatStatus);
  }
}

async function postToMeetingChat(taskId, chatMessage, statusEl) {
  if (zoomAvailable) {
    try {
      await zoomSdk.sendMessageToChat({ message: chatMessage });
      send({ type: 'chat_sent', taskId });
      const conf = document.createElement('span');
      conf.className = 'chat-confirm';
      conf.textContent = '📤 posted to meeting chat ✓';
      statusEl.appendChild(conf);
      return;
    } catch (err) {
      console.warn('sendMessageToChat failed:', err);
    }
  }

  // Fallback: give the user a one-click copy button.
  const note = document.createElement('span');
  note.className = 'chat-fallback';
  note.textContent = '⚠️ Could not auto-post to chat. ';
  const copyBtn = document.createElement('button');
  copyBtn.className = 'btn btn-secondary btn-small';
  copyBtn.textContent = 'Copy to clipboard';
  copyBtn.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(chatMessage);
    } catch {
      // Older-browser textarea fallback
      const ta = document.createElement('textarea');
      ta.value = chatMessage;
      ta.style.cssText = 'position:fixed;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    }
    copyBtn.textContent = 'Copied ✓';
    setTimeout(() => { copyBtn.textContent = 'Copy to clipboard'; }, 2000);
  });
  statusEl.append(note, copyBtn);
}

// ── Bootstrap ─────────────────────────────────────────────────────────────────

(async () => {
  await initZoom();
  connectWs();
})();
