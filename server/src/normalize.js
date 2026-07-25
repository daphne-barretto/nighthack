import { THEME } from '../../shared/contract.js';

/**
 * Enforce the theme's content caps on whatever the model produced.
 *
 * The model is *asked* to respect these limits in the prompt, but asking is not a guarantee.
 * Clamping here is what actually makes the guarantee hold, which is the whole basis of the
 * "no normalization pass" claim.
 */
export function normalizeSlide(slide) {
  const layout = slide.layout && LAYOUT_SET.has(slide.layout) ? slide.layout : 'bullets';

  const title = clampChars(String(slide.title ?? '').trim(), THEME.maxTitleChars);

  const bullets = (Array.isArray(slide.bullets) ? slide.bullets : [])
    .map((b) => clampWords(String(b ?? '').trim(), THEME.maxWordsPerBullet))
    .filter(Boolean)
    .slice(0, THEME.maxBullets);

  return {
    layout,
    title: title || 'Untitled',
    subtitle: clampChars(String(slide.subtitle ?? '').trim(), 90),
    bullets,
    notes: String(slide.notes ?? '').trim(),
  };
}

const LAYOUT_SET = new Set(['title', 'section', 'bullets', 'two-col', 'quote']);

function clampChars(text, max) {
  if (text.length <= max) return text;
  return `${text.slice(0, max - 1).trimEnd()}…`;
}

function clampWords(text, maxWords) {
  const words = text.split(/\s+/).filter(Boolean);
  if (words.length <= maxWords) return text;
  return `${words.slice(0, maxWords).join(' ')}…`;
}
