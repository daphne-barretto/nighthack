import { randomUUID } from 'node:crypto';

import { EVENTS, ROLE } from '../../shared/contract.js';

/**
 * In-memory room state. One room per deck; the hackathon build uses a single room.
 *
 * The message thread IS the shared agent context. Every message carries the identity of the
 * human who sent it, and that identity is preserved all the way into the model prompt and
 * back out into the slide's `updatedBy` — which is the attribution property that no shipping
 * product currently gets right.
 */
export function createRoom(id = 'default') {
  return {
    id,
    users: new Map(), // userId -> { id, name, colour, role, connectedAt }
    clients: new Set(), // SSE client handles
    messages: [], // shared, attributed conversation thread
    deck: [], // logical slides: { key, layout, title, subtitle, bullets, notes, requestedBy }
    queue: [], // pending agent requests, processed strictly FIFO
    recent: [], // recently completed requests, kept for conflict detection
    status: { busy: false, label: 'Idle', forUser: null, slideKey: null },
    pendingConflict: null,
    writerId: null,
    seq: 0,
  };
}

const PALETTE = ['#4F46E5', '#0EA5E9', '#F59E0B', '#EC4899', '#10B981', '#8B5CF6'];

export function addUser(room, name) {
  const id = randomUUID().slice(0, 8);
  const colour = PALETTE[room.users.size % PALETTE.length];
  room.users.set(id, { id, name, colour, role: ROLE.OBSERVER, connected: false, connectedAt: Date.now() });
  return room.users.get(id);
}

/**
 * Exactly one connected session may write to PowerPoint.
 *
 * Without this, every add-in instance would apply the same patch and the deck would gain
 * duplicate slides — one per participant. Only sessions with a live event stream are
 * eligible, so a browser that was closed cannot keep holding the role.
 */
export function electWriter(room) {
  const eligible = (u) => u.canWrite && u.connected;

  const current = room.writerId ? room.users.get(room.writerId) : null;
  if (current && eligible(current)) return current;

  room.writerId = null;
  for (const user of room.users.values()) {
    user.role = ROLE.OBSERVER;
  }
  for (const user of room.users.values()) {
    if (eligible(user)) {
      user.role = ROLE.WRITER;
      room.writerId = user.id;
      return user;
    }
  }
  return null;
}

export function removeUser(room, userId) {
  room.users.delete(userId);
  if (room.writerId === userId) {
    room.writerId = null;
    electWriter(room);
  }
}

export function pushMessage(room, msg) {
  const message = { id: ++room.seq, at: Date.now(), ...msg };
  room.messages.push(message);
  broadcast(room, EVENTS.MESSAGE, message);
  return message;
}

export function setStatus(room, status) {
  room.status = { ...room.status, ...status };
  broadcast(room, EVENTS.STATUS, { status: room.status, queue: describeQueue(room) });
}

/** Queue contents, rendered for the presence UI so everyone can see who is waiting. */
export function describeQueue(room) {
  return room.queue.map((r) => ({ id: r.id, userName: r.userName, text: r.text }));
}

export function snapshot(room) {
  return {
    users: [...room.users.values()],
    messages: room.messages,
    deck: room.deck,
    status: room.status,
    queue: describeQueue(room),
    writerId: room.writerId,
    pendingConflict: room.pendingConflict,
  };
}

export function broadcast(room, event, data) {
  const payload = `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
  for (const client of room.clients) {
    try {
      client.write(payload);
    } catch {
      room.clients.delete(client);
    }
  }
}
