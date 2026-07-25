import PptxGenJS from 'pptxgenjs';

import { THEME } from '../../shared/contract.js';

/**
 * Build a single-slide .pptx and return it base64-encoded, ready for
 * `Presentation.insertSlidesFromBase64()`.
 *
 * Every slide in the deck is produced by this one function from the one THEME, which is the
 * first half of the uniformity guarantee. The second half is PowerPoint itself: the add-in
 * inserts with `formatting: "UseDestinationTheme"`, so PowerPoint re-themes the slide onto
 * the destination deck's master on arrival.
 */
export async function buildSlideBase64(slide) {
  const pptx = new PptxGenJS();
  pptx.layout = 'LAYOUT_16x9'; // 10 x 5.625 in
  pptx.theme = { headFontFace: THEME.fontHeading, bodyFontFace: THEME.fontBody };

  const s = pptx.addSlide();
  s.background = { color: THEME.bg };

  switch (slide.layout) {
    case 'title':
      renderTitle(s, slide);
      break;
    case 'section':
      renderSection(s, slide);
      break;
    case 'quote':
      renderQuote(s, slide);
      break;
    case 'two-col':
      renderTwoCol(s, slide);
      break;
    case 'bullets':
    default:
      renderBullets(s, slide);
      break;
  }

  if (slide.notes) s.addNotes(slide.notes);

  return pptx.write({ outputType: 'base64' });
}

function renderTitle(s, slide) {
  s.addShape('rect', { x: 0, y: 0, w: 0.18, h: 5.625, fill: { color: THEME.accent } });
  s.addText(slide.title, {
    x: 0.9, y: 1.9, w: 8.4, h: 1.2,
    fontSize: 40, bold: true, color: THEME.ink, fontFace: THEME.fontHeading,
  });
  if (slide.subtitle) {
    s.addText(slide.subtitle, {
      x: 0.9, y: 3.1, w: 8.4, h: 0.7,
      fontSize: 18, color: THEME.muted, fontFace: THEME.fontBody,
    });
  }
}

function renderSection(s, slide) {
  s.background = { color: THEME.accentSoft };
  s.addText(slide.title, {
    x: 0.9, y: 2.3, w: 8.2, h: 1.0,
    fontSize: 32, bold: true, color: THEME.accent, fontFace: THEME.fontHeading,
  });
  if (slide.subtitle) {
    s.addText(slide.subtitle, {
      x: 0.9, y: 3.25, w: 8.2, h: 0.6,
      fontSize: 15, color: THEME.muted, fontFace: THEME.fontBody,
    });
  }
}

function renderQuote(s, slide) {
  s.addText('“', {
    x: 0.7, y: 0.9, w: 1.2, h: 1.2,
    fontSize: 90, color: THEME.accent, fontFace: THEME.fontHeading,
  });
  s.addText(slide.title, {
    x: 1.5, y: 1.7, w: 7.6, h: 1.8,
    fontSize: 26, italic: true, color: THEME.ink, fontFace: THEME.fontBody,
  });
  if (slide.subtitle) {
    s.addText(`— ${slide.subtitle}`, {
      x: 1.5, y: 3.6, w: 7.6, h: 0.5,
      fontSize: 15, color: THEME.muted, fontFace: THEME.fontBody,
    });
  }
}

function renderBullets(s, slide) {
  addHeader(s, slide.title);
  const items = slide.bullets.map((t) => ({
    text: t,
    options: { bullet: { characterCode: '2013' }, breakLine: true },
  }));
  if (items.length) {
    s.addText(items, {
      x: 0.9, y: 1.55, w: 8.2, h: 3.4,
      fontSize: 17, color: THEME.ink, fontFace: THEME.fontBody,
      lineSpacingMultiple: 1.4, valign: 'top',
    });
  }
}

function renderTwoCol(s, slide) {
  addHeader(s, slide.title);
  const mid = Math.ceil(slide.bullets.length / 2);
  const cols = [slide.bullets.slice(0, mid), slide.bullets.slice(mid)];
  cols.forEach((col, i) => {
    if (!col.length) return;
    s.addText(
      col.map((t) => ({
        text: t,
        options: { bullet: { characterCode: '2013' }, breakLine: true },
      })),
      {
        x: i === 0 ? 0.9 : 5.15, y: 1.55, w: 3.95, h: 3.4,
        fontSize: 15, color: THEME.ink, fontFace: THEME.fontBody,
        lineSpacingMultiple: 1.35, valign: 'top',
      },
    );
  });
}

function addHeader(s, title) {
  s.addText(title, {
    x: 0.9, y: 0.55, w: 8.2, h: 0.7,
    fontSize: 26, bold: true, color: THEME.ink, fontFace: THEME.fontHeading,
  });
  s.addShape('rect', { x: 0.9, y: 1.3, w: 1.1, h: 0.06, fill: { color: THEME.accent } });
}
