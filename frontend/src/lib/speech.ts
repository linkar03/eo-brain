import type { Lang, SttLang } from '../types';

/** /api/tts refuses more than 600 characters. */
export const MAX_SPOKEN_CHARS = 560;

export function stripMarkdown(text: string): string {
  return text
    .replace(/\[JOB_CREATED:[^\]]*\]/g, '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/https?:\/\/\S+/g, '')
    .replace(/^[ \t]*(#{1,6}|>|[*•-])[ \t]+/gm, '')
    .replace(/\*\*|__|`|(?<![\w*])\*|\*(?![\w*])/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

/** A reply as text to read aloud: no Markdown, cut at a sentence end if long. */
export function speakable(text: string, max = MAX_SPOKEN_CHARS): string {
  const plain = stripMarkdown(text);
  if (plain.length <= max) return plain;
  // One extra character tells whether punctuation at the limit ends a sentence.
  const head = plain.slice(0, max + 1);
  let cut = 0;
  for (const match of head.matchAll(/[.!?…](?=\s)/g)) {
    if (match.index! < max) cut = match.index! + 1;
  }
  if (cut) return plain.slice(0, cut);
  const space = head.lastIndexOf(' ', max - 1);
  return `${plain.slice(0, space > 0 ? space : max - 1)}…`;
}

/** The language of the interface's own phrases: the STT choice, else the browser's. */
export function uiLang(sttLang: SttLang, browser: string = navigator.language): Lang {
  if (sttLang !== 'auto') return sttLang;
  return browser.toLowerCase().startsWith('en') ? 'en' : 'it';
}

export const CLARIFY_LABELS: Record<Lang, Record<'ndvi' | 'ndwi', string>> = {
  it: { ndvi: 'Vegetazione (NDVI)', ndwi: 'Acqua (NDWI)' },
  en: { ndvi: 'Vegetation (NDVI)', ndwi: 'Water (NDWI)' },
};

const READY: Record<Lang, Record<string, string>> = {
  it: {
    ndvi: 'La mappa della vegetazione è pronta.',
    lisa: 'La mappa delle anomalie della vegetazione è pronta.',
    ndwi: "La mappa dell'acqua è pronta.",
    mndwi: "La mappa dell'acqua è pronta.",
    flood: 'La mappa degli allagamenti è pronta.',
    other: 'La mappa è pronta.',
  },
  en: {
    ndvi: 'The vegetation map is ready.',
    lisa: 'The vegetation anomaly map is ready.',
    ndwi: 'The water map is ready.',
    mndwi: 'The water map is ready.',
    flood: 'The flood map is ready.',
    other: 'The map is ready.',
  },
};

/** The one sentence said when a job of a spoken request completes. */
export function mapReadyPhrase(
  lang: Lang,
  algorithm: string | undefined,
  coverage?: { low_coverage?: boolean; coverage_pct?: number } | null,
): string {
  const ready = READY[lang][algorithm ?? ''] ?? READY[lang].other;
  if (!coverage?.low_coverage || typeof coverage.coverage_pct !== 'number') return ready;
  const pct = Math.round(coverage.coverage_pct);
  return lang === 'it'
    ? `${ready} Attenzione: copre solo il ${pct} percento dell'area.`
    : `${ready} Note: it covers only ${pct} percent of the area.`;
}
