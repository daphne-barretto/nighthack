/**
 * Contradictory-instruction detection.
 *
 * Every shipping multi-user AI product resolves competing instructions with silent
 * last-write-wins: whoever typed most recently steers the agent, and the other person's
 * request is discarded without anyone being told. In a co-authoring context that is
 * actively harmful — one author's work is invalidated invisibly.
 *
 * Instead we detect the collision *before* acting and hand the decision back to the room.
 *
 * The heuristic below runs first and is fully deterministic, so the demo cannot flake. An
 * optional LLM classification pass can refine it, but is never required.
 */

const SHRINK = [
  'condense', 'shorten', 'simplify', 'trim', 'cut', 'reduce', 'less', 'minimal',
  'tighten', 'brief', 'shorter', 'fewer', 'concise', 'terse', 'summarize',
];

const GROW = [
  'expand', 'lengthen', 'elaborate', 'detail', 'deeper', 'more', 'add',
  'flesh out', 'longer', 'richer', 'thorough', 'comprehensive', 'extend',
];

/** Classify the direction of an instruction: 'shrink', 'grow', or null. */
export function intentOf(text) {
  const t = ` ${text.toLowerCase()} `;
  const shrink = SHRINK.some((w) => t.includes(` ${w}`));
  const grow = GROW.some((w) => t.includes(` ${w}`));
  if (shrink && !grow) return 'shrink';
  if (grow && !shrink) return 'grow';
  return null;
}

/**
 * Resolve which slide an instruction refers to.
 * Matches an explicit "slide N" first, then falls back to a title-word match.
 */
export function slideRefOf(text, deck) {
  const byNumber = text.match(/slide\s+(\d+)/i);
  if (byNumber) {
    const idx = Number(byNumber[1]) - 1;
    if (deck[idx]) return deck[idx].key;
  }

  const lower = text.toLowerCase();
  for (const slide of deck) {
    const words = slide.title
      .toLowerCase()
      .split(/\W+/)
      .filter((w) => w.length > 3);
    if (words.some((w) => lower.includes(w))) return slide.key;
  }
  return null;
}

/**
 * Compare a request against other in-flight and recently-completed requests.
 *
 * Checking recent history matters as much as checking the queue: prompts rarely land in the
 * same instant, so by the time the second person hits enter the first request has usually
 * already been applied. That is precisely the case worth catching — the slide has just been
 * changed out from under someone.
 *
 * A conflict requires: a different human, the same slide, and opposing intent. Anything
 * less is just two people working in parallel, which is the normal case and must not
 * interrupt anyone.
 */
export function detectConflict(request, others, deck) {
  if (request.skipConflictCheck) return null;

  const refA = slideRefOf(request.text, deck);
  const intentA = intentOf(request.text);
  if (!refA || !intentA) return null;

  for (const other of others) {
    if (other.userId === request.userId) continue;
    const refB = slideRefOf(other.text, deck);
    const intentB = intentOf(other.text);
    if (!refB || !intentB) continue;
    if (refB !== refA) continue;
    if (intentB === intentA) continue;

    const slide = deck.find((s) => s.key === refA);
    return {
      slideKey: refA,
      slideTitle: slide ? slide.title : refA,
      slideNumber: deck.findIndex((s) => s.key === refA) + 1,
      a: { requestId: request.id, userId: request.userId, userName: request.userName, text: request.text, intent: intentA },
      b: { requestId: other.id, userId: other.userId, userName: other.userName, text: other.text, intent: intentB },
    };
  }
  return null;
}

export function describeIntent(intent) {
  return intent === 'shrink' ? 'condense' : 'expand';
}
