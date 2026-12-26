import { describe, expect, it } from 'vitest';
import { MAX_SPOKEN_CHARS, mapReadyPhrase, speakable, uiLang } from './speech';

describe('speakable', () => {
  it('removes light Markdown, links and job markers', () => {
    expect(speakable('## Esito\n\n* **NDVI** medio `0.6` [mappa](http://x/y)\n- vedi https://a.b/c [JOB_CREATED:1]'))
      .toBe('Esito NDVI medio 0.6 mappa vedi');
  });

  it('cuts a long reply at a sentence end', () => {
    const sentence = 'La vegetazione è in buono stato. ';
    const out = speakable(sentence.repeat(40));
    expect(out.length).toBeLessThanOrEqual(MAX_SPOKEN_CHARS);
    expect(out.endsWith('stato.')).toBe(true);
    expect(out.length).toBeGreaterThan(MAX_SPOKEN_CHARS - sentence.length);
  });

  it('does not take a decimal point for a sentence end', () => {
    expect(speakable('Media. valore 0.65 poi ancora parole', 18)).toBe('Media.');
  });

  it('cuts at a word when there is no sentence end, within the limit', () => {
    const out = speakable('parola '.repeat(200));
    expect(out.length).toBeLessThanOrEqual(MAX_SPOKEN_CHARS);
    expect(out.endsWith('parola…')).toBe(true);
  });
});

describe('interface phrases', () => {
  it('takes the language from the STT choice, else the browser', () => {
    expect(uiLang('en', 'it-IT')).toBe('en');
    expect(uiLang('auto', 'en-GB')).toBe('en');
    expect(uiLang('auto', 'de-DE')).toBe('it');
  });

  it('announces a map, with the coverage only when it is low', () => {
    expect(mapReadyPhrase('it', 'ndvi', { low_coverage: false, coverage_pct: 99 })).toBe('La mappa della vegetazione è pronta.');
    expect(mapReadyPhrase('it', 'ndvi', { low_coverage: true, coverage_pct: 45.4 })).toContain('45 percento');
    expect(mapReadyPhrase('en', 'flood')).toBe('The flood map is ready.');
    expect(mapReadyPhrase('en', undefined)).toBe('The map is ready.');
  });
});
