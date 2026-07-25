/**
 * Nighthack task pane.
 *
 * Two responsibilities:
 *   1. Be the shared, attributed chat surface for everyone in the room.
 *   2. If this session holds the writer role, apply the agent's patches into the live
 *      PowerPoint deck — from which PowerPoint's own co-authoring sync carries them to
 *      every other person with the deck open.
 */

const TAG_KEY = 'NHKEY'; // PowerPoint upper-cases tag keys

const state = {
  user: null,
  isWriter: false,
  inPowerPoint: false,
  users: [],
  applying: Promise.resolve(), // serialises PowerPoint writes
};

const $ = (id) => document.getElementById(id);
const api = (path, body) =>
  fetch(path, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) })
    .then((r) => r.json());

/* ------------------------------------------------------------------ bootstrap */

// Works both inside PowerPoint and in a plain browser tab. Outside PowerPoint the session
// simply can't be the writer, which makes it a perfectly good observer for testing.
if (typeof Office !== 'undefined' && Office.onReady) {
  Office.onReady((info) => {
    state.inPowerPoint = info.host === Office.HostType.PowerPoint;
    ready();
  });
} else {
  window.addEventListener('DOMContentLoaded', ready);
}

function ready() {
  $('joinHint').textContent = state.inPowerPoint
    ? 'Connected to PowerPoint. This session can write slides.'
    : 'Not running inside PowerPoint — you can chat and watch, but not write slides.';

  $('joinBtn').addEventListener('click', join);
  $('name').addEventListener('keydown', (e) => e.key === 'Enter' && join());
  $('composer').addEventListener('submit', send);
  $('chooseA').addEventListener('click', () => resolve('a'));
  $('chooseB').addEventListener('click', () => resolve('b'));
  $('chooseBoth').addEventListener('click', () => resolve('both'));
  $('name').focus();
}

async function join() {
  const name = $('name').value.trim();
  if (!name) return $('name').focus();

  $('joinBtn').disabled = true;
  const res = await api('/api/join', { name, canWrite: state.inPowerPoint });
  state.user = res.user;

  $('join').classList.add('hidden');
  $('room').classList.remove('hidden');
  $('footer').textContent = res.mock ? 'Agent: offline mock mode' : 'Agent: live model';

  render(res.state);
  subscribe();
  $('input').focus();
}

/* ------------------------------------------------------------------ event stream */

function subscribe() {
  const es = new EventSource(`/api/events?userId=${state.user.id}`);
  es.addEventListener('state', (e) => render(JSON.parse(e.data)));
  es.addEventListener('message', (e) => addMessage(JSON.parse(e.data)));
  es.addEventListener('status', (e) => {
    const { status, queue } = JSON.parse(e.data);
    renderStatus(status, queue);
  });
  es.addEventListener('conflict', (e) => renderConflict(JSON.parse(e.data)));
  es.addEventListener('patch', (e) => {
    const patch = JSON.parse(e.data);
    // Only the elected writer touches the document; everyone else just watches it change.
    if (state.isWriter) enqueueApply(patch);
  });
  es.onerror = () => renderStatus({ busy: false, label: 'Reconnecting…' }, []);
}

/* ------------------------------------------------------------------ rendering */

function render(snapshot) {
  state.users = snapshot.users || [];
  const me = state.users.find((u) => u.id === state.user?.id);
  state.isWriter = Boolean(me && me.role === 'writer');

  $('messages').innerHTML = '';
  (snapshot.messages || []).forEach(addMessage);
  renderStatus(snapshot.status || {}, snapshot.queue || []);
  renderPeople();
  renderConflict(snapshot.pendingConflict || null);
}

function renderPeople() {
  $('people').innerHTML = state.users
    .map(
      (u) => `<span class="chip">
        <span class="av" style="background:${u.colour}">${initials(u.name)}</span>
        ${escapeHtml(u.name)}${u.id === state.user?.id ? ' (you)' : ''}
        <span class="role">${u.role === 'writer' ? 'writes to deck' : 'observing'}</span>
      </span>`,
    )
    .join('');
}

/**
 * Agent presence: who the agent is working for right now, and who is waiting.
 * Without this, a shared agent looks frozen whenever it is busy with someone else.
 */
function renderStatus(status, queue) {
  const busy = Boolean(status.busy);
  const blocked = /conflict/i.test(status.label || '');
  $('statusDot').className = `dot ${blocked ? 'blocked' : busy ? 'busy' : 'idle'}`;
  $('statusText').textContent = status.forUser
    ? `${status.label} for ${status.forUser}…`
    : status.label || 'Idle';
  $('queue').textContent = queue.length
    ? `Queued: ${queue.map((q) => q.userName).join(', ')}`
    : '';
}

function renderConflict(conflict) {
  const box = $('conflict');
  if (!conflict) return box.classList.add('hidden');

  $('conflictBody').innerHTML =
    `On slide ${conflict.slideNumber} (<strong>${escapeHtml(conflict.slideTitle)}</strong>):<br />` +
    `<strong>${escapeHtml(conflict.a.userName)}</strong> asked to ${verb(conflict.a.intent)} it — ` +
    `“${escapeHtml(conflict.a.text)}”<br />` +
    `<strong>${escapeHtml(conflict.b.userName)}</strong> asked to ${verb(conflict.b.intent)} it — ` +
    `“${escapeHtml(conflict.b.text)}”`;
  $('chooseA').textContent = `${conflict.a.userName}'s`;
  $('chooseB').textContent = `${conflict.b.userName}'s`;
  box.classList.remove('hidden');
}

function addMessage(msg) {
  const el = document.createElement('div');
  el.className = `msg ${msg.role}`;
  if (msg.role === 'system') {
    el.innerHTML = `<div class="body"><div class="text">${escapeHtml(msg.text)}</div></div>`;
  } else {
    const who = msg.role === 'agent' ? 'Agent' : msg.userName;
    const colour = msg.role === 'agent' ? '#1a1a2e' : msg.colour || '#6b7280';
    el.innerHTML =
      `<span class="av" style="background:${colour}">${msg.role === 'agent' ? '🤖' : initials(who)}</span>` +
      `<div class="body"><div class="who">${escapeHtml(who)}</div>` +
      `<div class="text">${escapeHtml(msg.text)}</div></div>`;
  }
  $('messages').appendChild(el);
  $('messages').scrollTop = $('messages').scrollHeight;
}

/* ------------------------------------------------------------------ actions */

async function send(e) {
  e.preventDefault();
  const text = $('input').value.trim();
  if (!text) return;
  $('input').value = '';
  await api('/api/message', { userId: state.user.id, text });
}

const resolve = (choice) => api('/api/resolve', { choice });

/* ------------------------------------------------------------------ PowerPoint writes */

/** Serialise writes so overlapping patches can't interleave inside PowerPoint. */
function enqueueApply(patch) {
  state.applying = state.applying.then(() => applyPatch(patch)).catch((err) => {
    console.error('[patch] failed', err);
    addMessage({ role: 'system', text: `Could not apply change to PowerPoint: ${err.message}` });
  });
}

async function applyPatch(patch) {
  if (patch.op === 'delete') return deleteSlide(patch.key);
  if (patch.op === 'replace') {
    await deleteSlide(patch.key);
    return insertSlide(patch);
  }
  return insertSlide(patch);
}

/**
 * Insert an agent-generated slide.
 *
 * `useDestinationTheme` is the important part: PowerPoint re-themes the incoming slide onto
 * this deck's master on arrival. Combined with generating every slide from one template
 * server-side, that is why the deck cannot drift out of a single visual style — and why
 * there is no formatting clean-up pass at the end.
 */
async function insertSlide(patch) {
  await PowerPoint.run(async (context) => {
    const before = context.presentation.slides;
    before.load('items/id');
    await context.sync();
    const existing = new Set(before.items.map((s) => s.id));

    context.presentation.insertSlidesFromBase64(patch.base64, {
      formatting: PowerPoint.InsertSlideFormatting.useDestinationTheme,
    });
    await context.sync();

    const after = context.presentation.slides;
    after.load('items/id');
    await context.sync();

    const inserted = after.items.find((s) => !existing.has(s.id));
    if (!inserted) return;

    // Tag the slide so later edits and deletes can find it again, then put it where the
    // logical deck says it belongs (insert position is not guaranteed).
    inserted.tags.add(TAG_KEY, patch.key);
    if (typeof inserted.moveTo === 'function' && Number.isInteger(patch.index)) {
      const target = Math.min(patch.index, after.items.length - 1);
      inserted.moveTo(target);
    }
    await context.sync();

    await api('/api/slide-mapped', { key: patch.key, slideId: inserted.id });
  });
}

async function deleteSlide(key) {
  await PowerPoint.run(async (context) => {
    const slides = context.presentation.slides;
    slides.load('items/id,items/tags/items/key,items/tags/items/value');
    await context.sync();

    const match = slides.items.find((s) =>
      (s.tags?.items || []).some((t) => t.key === TAG_KEY && t.value === key),
    );
    if (!match) return;
    match.delete();
    await context.sync();
  });
}

/* ------------------------------------------------------------------ helpers */

function initials(name = '') {
  return name.trim().split(/\s+/).slice(0, 2).map((w) => w[0]?.toUpperCase() || '').join('') || '?';
}

const verb = (intent) => (intent === 'shrink' ? 'condense' : 'expand');

function escapeHtml(text = '') {
  return String(text).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
  );
}
