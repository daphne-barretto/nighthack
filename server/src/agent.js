import { THEME, LAYOUTS } from '../../shared/contract.js';
import { normalizeSlide } from './normalize.js';
import { intentOf, slideRefOf } from './conflict.js';

const BASE_URL = process.env.LLM_BASE_URL || 'https://api.openai.com/v1';
const API_KEY = process.env.LLM_API_KEY || '';
const MODEL = process.env.LLM_MODEL || 'gpt-4o-mini';

export const usingMock = !API_KEY;

const SYSTEM = `You are a single shared agent co-authoring ONE PowerPoint deck with SEVERAL humans at once.

Every message you receive is prefixed with the name of the human who sent it. Multiple people
share this conversation, so treat it as a group discussion: honour who asked for what, and do
not discard one person's work because someone else spoke more recently.

You never choose fonts, colours, sizes or positions. You only choose a layout and supply text.
The rendering layer applies the single shared theme, so your job is purely editorial.

Available layouts: ${LAYOUTS.join(', ')}.
Hard limits: at most ${THEME.maxBullets} bullets per slide, at most ${THEME.maxWordsPerBullet}
words per bullet, titles under ${THEME.maxTitleChars} characters. Respect them exactly.

Reply with STRICT JSON only, matching:
{
  "reply": "one short sentence addressed to the room",
  "ops": [
    {"op":"addSlide","after":"<slide key or 'end'>","slide":{"layout":"bullets","title":"...","subtitle":"","bullets":["..."],"notes":""}},
    {"op":"updateSlide","key":"<slide key>","slide":{ ...same shape... }},
    {"op":"deleteSlide","key":"<slide key>"}
  ]
}
Return an empty "ops" array if the request needs no deck change.`;

export async function runAgent(room, request) {
  if (usingMock) return mockAgent(room, request);
  try {
    return await llmAgent(room, request);
  } catch (err) {
    console.error('[agent] LLM call failed, falling back to mock:', err.message);
    return mockAgent(room, request);
  }
}

async function llmAgent(room, request) {
  const deckSummary = room.deck.length
    ? room.deck
        .map((s, i) => `${i + 1}. key=${s.key} layout=${s.layout} title="${s.title}" bullets=${JSON.stringify(s.bullets)}`)
        .join('\n')
    : '(deck is empty)';

  const thread = room.messages
    .slice(-12)
    .map((m) => (m.role === 'agent' ? `Agent: ${m.text}` : `[${m.userName}]: ${m.text}`))
    .join('\n');

  const res = await fetch(`${BASE_URL}/chat/completions`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${API_KEY}` },
    body: JSON.stringify({
      model: MODEL,
      temperature: 0.3,
      response_format: { type: 'json_object' },
      messages: [
        { role: 'system', content: SYSTEM },
        {
          role: 'user',
          content: `Current deck:\n${deckSummary}\n\nRecent conversation:\n${thread}\n\nNew request from [${request.userName}]: ${request.text}`,
        },
      ],
    }),
  });

  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  const json = await res.json();
  const parsed = JSON.parse(json.choices[0].message.content);
  return {
    reply: String(parsed.reply || 'Done.'),
    ops: Array.isArray(parsed.ops) ? parsed.ops.map(cleanOp).filter(Boolean) : [],
  };
}

function cleanOp(op) {
  if (!op || typeof op !== 'object') return null;
  if (op.op === 'deleteSlide') return op.key ? { op: 'deleteSlide', key: op.key } : null;
  if (op.op === 'addSlide') return { op: 'addSlide', after: op.after || 'end', slide: normalizeSlide(op.slide || {}) };
  if (op.op === 'updateSlide') return op.key ? { op: 'updateSlide', key: op.key, slide: normalizeSlide(op.slide || {}) } : null;
  return null;
}

/**
 * Deterministic offline agent.
 *
 * Keeps the whole demo runnable with no API key and no network, which also means the
 * conflict-resolution demo cannot be derailed by a rate limit at the worst moment.
 */
function mockAgent(room, request) {
  const text = request.text.trim();
  const ref = slideRefOf(text, room.deck);
  const intent = intentOf(text);
  const target = ref ? room.deck.find((s) => s.key === ref) : null;

  if (/\b(delete|remove|drop)\b/i.test(text) && target) {
    return { reply: `Removed "${target.title}".`, ops: [{ op: 'deleteSlide', key: target.key }] };
  }

  if (target && intent === 'shrink') {
    const slide = normalizeSlide({
      ...target,
      bullets: target.bullets.slice(0, Math.max(1, Math.ceil(target.bullets.length / 2))),
    });
    return {
      reply: `Condensed "${target.title}" for ${request.userName}.`,
      ops: [{ op: 'updateSlide', key: target.key, slide }],
    };
  }

  if (target && intent === 'grow') {
    const slide = normalizeSlide({
      ...target,
      bullets: [...target.bullets, `Additional detail requested by ${request.userName}`],
    });
    return {
      reply: `Expanded "${target.title}" for ${request.userName}.`,
      ops: [{ op: 'updateSlide', key: target.key, slide }],
    };
  }

  const title = topicFrom(text);
  const slide = normalizeSlide({
    layout: room.deck.length === 0 ? 'title' : 'bullets',
    title,
    subtitle: room.deck.length === 0 ? 'Built live by a shared agent session' : '',
    bullets:
      room.deck.length === 0
        ? []
        : [
            `Requested by ${request.userName}`,
            `Key point on ${title.toLowerCase()}`,
            'Supporting detail for the section',
          ],
    notes: `Generated from: "${text}"`,
  });
  return { reply: `Added "${slide.title}" for ${request.userName}.`, ops: [{ op: 'addSlide', after: 'end', slide }] };
}

function topicFrom(text) {
  const cleaned = text
    .replace(/^(please\s+)?(add|create|make|insert|generate|put)\b/i, '')
    .replace(/\b(a|an|the|slide|slides|about|on|for|us|me)\b/gi, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  const t = cleaned || text;
  return t.charAt(0).toUpperCase() + t.slice(1, THEME.maxTitleChars);
}
