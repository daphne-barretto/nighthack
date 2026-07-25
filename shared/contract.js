/**
 * Shared vocabulary between server and add-in.
 *
 * The deck model is deliberately *semantic*, not visual: the agent chooses a layout and
 * supplies text, and never chooses fonts, colours, or positions. That is what makes every
 * slide uniform regardless of which human requested it or which model produced it.
 */

/** The single brand contract for the deck. One per deck, never per-slide. */
export const THEME = {
  name: 'Nighthack',
  // Colours are PptxGenJS hex strings (no leading '#').
  bg: 'FFFFFF',
  ink: '1A1A2E',
  muted: '6B7280',
  accent: '4F46E5',
  accentSoft: 'EEF2FF',
  fontHeading: 'Segoe UI Semibold',
  fontBody: 'Segoe UI',
  // Hard content caps. PowerPoint has no reliable programmatic autofit, so the only robust
  // defence against text overflow is to refuse to generate too much text in the first place.
  maxBullets: 5,
  maxWordsPerBullet: 14,
  maxTitleChars: 60,
};

/** Layouts the agent is allowed to choose from. */
export const LAYOUTS = ['title', 'section', 'bullets', 'two-col', 'quote'];

/** Patch operations the agent may emit. */
export const OPS = ['addSlide', 'updateSlide', 'deleteSlide'];

/** Server-sent event names. */
export const EVENTS = {
  STATE: 'state',
  MESSAGE: 'message',
  PATCH: 'patch',
  STATUS: 'status',
  CONFLICT: 'conflict',
};

/** Roles an add-in session can hold. Exactly one WRITER exists per room at a time. */
export const ROLE = {
  WRITER: 'writer',
  OBSERVER: 'observer',
};
