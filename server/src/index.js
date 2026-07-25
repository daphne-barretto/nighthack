import { fileURLToPath } from 'node:url';
import path from 'node:path';

import express from 'express';

import { EVENTS, ROLE } from '../../shared/contract.js';
import { runAgent, usingMock } from './agent.js';
import { detectConflict, describeIntent } from './conflict.js';
import { buildSlideBase64 } from './slides.js';
import {
  addUser, broadcast, createRoom, describeQueue, electWriter,
  pushMessage, removeUser, setStatus, snapshot,
} from './room.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PORT = process.env.PORT || 3000;
// How far back to look for a conflicting instruction that has already been applied.
const CONFLICT_WINDOW_MS = 90_000;

const app = express();
app.use(express.json({ limit: '2mb' }));

// The task pane is served from this same origin, so no CORS dance is needed. The header is
// kept permissive anyway so the add-in still works if it is hosted somewhere else.
app.use((req, res, next) => {
  res.set('Access-Control-Allow-Origin', '*');
  res.set('Access-Control-Allow-Headers', 'content-type');
  if (req.method === 'OPTIONS') return res.sendStatus(204);
  next();
});

app.use(express.static(path.join(__dirname, '../../addin/public')));

const room = createRoom();
let nextRequestId = 1;
let slideCounter = 0;

/* ---------------------------------------------------------------- join / stream */

app.post('/api/join', (req, res) => {
  const name = String(req.body?.name || '').trim() || 'Guest';
  const user = addUser(room, name);
  user.canWrite = Boolean(req.body?.canWrite);
  electWriter(room);
  pushMessage(room, { role: 'system', text: `${user.name} joined the room.` });
  broadcast(room, EVENTS.STATE, snapshot(room));
  res.json({ user, state: snapshot(room), mock: usingMock });
});

app.get('/api/events', (req, res) => {
  res.set({
    'Content-Type': 'text/event-stream',
    'Cache-Control': 'no-cache, no-transform',
    Connection: 'keep-alive',
    'X-Accel-Buffering': 'no',
  });
  res.flushHeaders();
  res.write(`event: ${EVENTS.STATE}\ndata: ${JSON.stringify(snapshot(room))}\n\n`);

  room.clients.add(res);
  const ping = setInterval(() => res.write(': ping\n\n'), 15000);

  // The writer role is tied to a live event stream, not merely to having joined.
  const userId = req.query.userId ? String(req.query.userId) : null;
  const user = userId ? room.users.get(userId) : null;
  if (user) {
    user.connected = true;
    electWriter(room);
    broadcast(room, EVENTS.STATE, snapshot(room));
  }

  req.on('close', () => {
    clearInterval(ping);
    room.clients.delete(res);
    if (userId) {
      removeUser(room, userId);
      broadcast(room, EVENTS.STATE, snapshot(room));
    }
  });
});

/* ---------------------------------------------------------------- prompts */

app.post('/api/message', (req, res) => {
  const { userId, text } = req.body || {};
  const user = room.users.get(userId);
  if (!user) return res.status(400).json({ error: 'unknown user' });
  const trimmed = String(text || '').trim();
  if (!trimmed) return res.status(400).json({ error: 'empty message' });

  pushMessage(room, { role: 'user', userId: user.id, userName: user.name, colour: user.colour, text: trimmed });
  room.queue.push({ id: nextRequestId++, userId: user.id, userName: user.name, text: trimmed });
  setStatus(room, {});
  drain();
  res.json({ ok: true });
});

/** Resolve a detected conflict: keep one side, or merge both. */
app.post('/api/resolve', (req, res) => {
  const conflict = room.pendingConflict;
  if (!conflict) return res.status(400).json({ error: 'no pending conflict' });

  const choice = String(req.body?.choice || 'both');
  const drop = (requestId) => {
    room.queue = room.queue.filter((r) => r.id !== requestId);
  };
  // Whatever survives must not re-trigger the same conflict on its next pass.
  const spare = (requestId) => {
    const survivor = room.queue.find((r) => r.id === requestId);
    if (survivor) survivor.skipConflictCheck = true;
  };

  if (choice === 'a') {
    drop(conflict.b.requestId);
    spare(conflict.a.requestId);
    pushMessage(room, { role: 'system', text: `Room chose ${conflict.a.userName}'s instruction. ${conflict.b.userName}'s was dropped.` });
  } else if (choice === 'b') {
    drop(conflict.a.requestId);
    spare(conflict.b.requestId);
    pushMessage(room, { role: 'system', text: `Room chose ${conflict.b.userName}'s instruction. ${conflict.a.userName}'s was dropped.` });
  } else {
    spare(conflict.a.requestId);
    spare(conflict.b.requestId);
    pushMessage(room, { role: 'system', text: 'Room chose to apply both instructions in order.' });
  }

  room.pendingConflict = null;
  broadcast(room, EVENTS.CONFLICT, null);
  broadcast(room, EVENTS.STATE, snapshot(room));
  res.json({ ok: true });
  drain();
});

/**
 * The writer reports back which real PowerPoint slide id a logical slide landed on, so
 * later edits can target it precisely.
 */
app.post('/api/slide-mapped', (req, res) => {
  const { key, slideId } = req.body || {};
  const slide = room.deck.find((s) => s.key === key);
  if (slide) slide.slideId = slideId;
  res.json({ ok: true });
});

app.get('/api/health', (req, res) => {
  res.json({ ok: true, mock: usingMock, users: room.users.size, slides: room.deck.length });
});

/* ---------------------------------------------------------------- turn queue */

let draining = false;

/**
 * Serialized FIFO execution.
 *
 * Exactly one inference runs at a time. Concurrent prompts from different humans queue up
 * visibly rather than racing, which keeps the shared context coherent — the shared thread is
 * a totally ordered log, so there is nothing to merge.
 */
async function drain() {
  if (draining || room.pendingConflict) return;
  draining = true;
  try {
    while (room.queue.length && !room.pendingConflict) {
      const request = room.queue[0];

      // Compare against everything else waiting AND anything just completed: near-simultaneous
      // prompts rarely land in the same tick, so the collision usually surfaces against a
      // request that has already been applied.
      const cutoff = Date.now() - CONFLICT_WINDOW_MS;
      const candidates = [...room.queue.slice(1), ...room.recent.filter((r) => r.at >= cutoff)];
      const conflict = detectConflict(request, candidates, room.deck);
      if (conflict) {
        room.pendingConflict = conflict;
        pushMessage(room, {
          role: 'agent',
          text: `Hold on — conflicting instructions for slide ${conflict.slideNumber} ("${conflict.slideTitle}"). ${conflict.a.userName} asked me to ${describeIntent(conflict.a.intent)} it, ${conflict.b.userName} asked me to ${describeIntent(conflict.b.intent)} it. Whose should I follow?`,
        });
        broadcast(room, EVENTS.CONFLICT, conflict);
        setStatus(room, { busy: false, label: 'Waiting for the room to resolve a conflict', forUser: null });
        break;
      }

      room.queue.shift();
      setStatus(room, { busy: true, label: 'Thinking', forUser: request.userName, slideKey: null });

      const result = await runAgent(room, request);
      await applyOps(room, result.ops, request);

      room.recent.push({ ...request, at: Date.now() });
      if (room.recent.length > 20) room.recent.shift();

      pushMessage(room, { role: 'agent', text: result.reply });
      setStatus(room, { busy: false, label: 'Idle', forUser: null, slideKey: null });
    }
  } catch (err) {
    console.error('[queue] failed:', err);
    pushMessage(room, { role: 'system', text: `Agent error: ${err.message}` });
    setStatus(room, { busy: false, label: 'Idle', forUser: null });
  } finally {
    draining = false;
    broadcast(room, EVENTS.STATE, snapshot(room));
  }
}

/** Apply agent ops to the logical deck and push the resulting PowerPoint patch to the writer. */
async function applyOps(room, ops, request) {
  for (const op of ops) {
    if (op.op === 'addSlide') {
      const key = `s${++slideCounter}`;
      const slide = { key, ...op.slide, requestedBy: request.userName, requestedById: request.userId };
      const afterIndex = op.after === 'end' ? room.deck.length - 1 : room.deck.findIndex((s) => s.key === op.after);
      const insertAt = afterIndex < 0 ? room.deck.length : afterIndex + 1;
      room.deck.splice(insertAt, 0, slide);

      setStatus(room, { busy: true, label: `Generating "${slide.title}"`, forUser: request.userName, slideKey: key });
      broadcast(room, EVENTS.PATCH, {
        op: 'insert',
        key,
        index: insertAt,
        afterKey: insertAt > 0 ? room.deck[insertAt - 1].key : null,
        title: slide.title,
        requestedBy: request.userName,
        base64: await buildSlideBase64(slide),
      });
    } else if (op.op === 'updateSlide') {
      const index = room.deck.findIndex((s) => s.key === op.key);
      if (index < 0) continue;
      const slide = { ...room.deck[index], ...op.slide, requestedBy: request.userName };
      room.deck[index] = slide;

      setStatus(room, { busy: true, label: `Rewriting "${slide.title}"`, forUser: request.userName, slideKey: slide.key });
      // Replace in place: delete the old slide, then insert the regenerated one at the same
      // position. Simpler and far more robust than shape-by-shape text rewriting.
      broadcast(room, EVENTS.PATCH, {
        op: 'replace',
        key: slide.key,
        index,
        afterKey: index > 0 ? room.deck[index - 1].key : null,
        title: slide.title,
        requestedBy: request.userName,
        base64: await buildSlideBase64(slide),
      });
    } else if (op.op === 'deleteSlide') {
      const index = room.deck.findIndex((s) => s.key === op.key);
      if (index < 0) continue;
      const [removed] = room.deck.splice(index, 1);
      broadcast(room, EVENTS.PATCH, { op: 'delete', key: removed.key, requestedBy: request.userName });
    }
  }
}

app.listen(PORT, () => {
  console.log(`\n  nighthack server → http://localhost:${PORT}`);
  console.log(`  agent mode: ${usingMock ? 'MOCK (no LLM_API_KEY set)' : 'LLM'}`);
  console.log(`  task pane:  http://localhost:${PORT}/taskpane.html\n`);
});
