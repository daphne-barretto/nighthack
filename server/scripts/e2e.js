/**
 * End-to-end check of the shared session: two humans, one agent, concurrent prompts,
 * and the contradictory-instruction gate.
 *
 * Run the server first, then: npm run e2e
 */

const BASE = process.env.BASE || 'http://localhost:3000';

const post = async (p, body) =>
  (await fetch(`${BASE}${p}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })).json();

const events = [];

function listen(userId, collect = true) {
  const ctrl = new AbortController();
  fetch(`${BASE}/api/events?userId=${userId}`, { signal: ctrl.signal })
    .then(async (res) => {
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const chunks = buf.split('\n\n');
        buf = chunks.pop();
        for (const chunk of chunks) {
          const ev = chunk.match(/^event: (.+)$/m)?.[1];
          const data = chunk.match(/^data: (.+)$/m)?.[1];
          if (ev && data && collect) events.push({ ev, data: JSON.parse(data) });
        }
      }
    })
    .catch(() => {});
  return ctrl;
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const patches = () => events.filter((e) => e.ev === 'patch');
const conflicts = () => events.filter((e) => e.ev === 'conflict' && e.data);
const latestState = () => events.filter((e) => e.ev === 'state').at(-1)?.data;

let failures = 0;
function check(label, cond, detail = '') {
  console.log(`${cond ? '  PASS' : '  FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
  if (!cond) failures++;
}

async function main() {
  console.log('\n== multiplayer agentic powerpoint: end-to-end ==\n');

  const a = await post('/api/join', { name: 'Daphne', canWrite: true });
  const b = await post('/api/join', { name: 'Shashank', canWrite: true });
  const ctrlA = listen(a.user.id);
  const ctrlB = listen(b.user.id, false); // real second connection; only A records events
  await wait(400);

  console.log('1. writer election');
  const state = latestState();
  const writers = (state?.users || []).filter((u) => u.role === 'writer');
  check(
    'exactly one writer elected across two sessions',
    writers.length === 1,
    `${writers.length} writer(s): ${writers.map((w) => w.name).join(', ') || 'none'}`,
  );
  check('the other session is an observer',
    (state?.users || []).filter((u) => u.role === 'observer').length === 1);

  console.log('\n2. concurrent prompts from two humans');
  await post('/api/message', { userId: a.user.id, text: 'add a title slide about Nighthack' });
  await post('/api/message', { userId: b.user.id, text: 'add a slide about latency budgets' });
  await wait(1500);

  const inserts = patches().filter((p) => p.data.op === 'insert');
  check('both prompts produced slides', inserts.length === 2, `${inserts.length} inserts`);
  check(
    'slides attributed to their requesters',
    inserts.some((p) => p.data.requestedBy === 'Daphne') &&
      inserts.some((p) => p.data.requestedBy === 'Shashank'),
  );
  check(
    'every patch carries valid pptx bytes',
    inserts.every((p) => Buffer.from(p.data.base64, 'base64').subarray(0, 2).toString() === 'PK'),
  );

  console.log('\n3. contradictory instructions on the same slide');
  await post('/api/message', { userId: a.user.id, text: 'condense slide 2' });
  await post('/api/message', { userId: b.user.id, text: 'expand slide 2 with more detail' });
  await wait(1200);

  const conflict = conflicts().at(-1)?.data;
  check('conflict detected instead of last-write-wins', Boolean(conflict));
  check(
    'conflict names both humans and opposing intents',
    conflict && conflict.a.userName !== conflict.b.userName && conflict.a.intent !== conflict.b.intent,
    conflict ? `${conflict.a.userName}:${conflict.a.intent} vs ${conflict.b.userName}:${conflict.b.intent}` : 'none',
  );

  const before = patches().length;
  await wait(600);
  check('queue is paused while unresolved', patches().length === before);

  console.log('\n4. room resolves the conflict');
  await post('/api/resolve', { choice: 'a' });
  await wait(1200);
  check('work resumes after resolution', patches().length > before);

  const health = await (await fetch(`${BASE}/api/health`)).json();
  console.log('\n5. final state');
  check('deck retained its slides', health.slides >= 2, `${health.slides} slides`);

  ctrlA.abort();
  ctrlB.abort();
  console.log(`\n${failures === 0 ? 'ALL CHECKS PASSED' : `${failures} CHECK(S) FAILED`}\n`);
  process.exit(failures === 0 ? 0 : 1);
}

main();
