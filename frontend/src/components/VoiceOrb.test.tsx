// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';
import { FADE_MS, HINT, VoiceOrb } from './VoiceOrb';
import { advance, buttonNamed, cleanup, click, render } from '../test/fakes';

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const base: ComponentProps<typeof VoiceOrb> = {
  state: 'idle', level: 0, speaking: false, speechLevel: 0, busy: false, caption: '', hint: false,
  lang: 'it', onToggle: () => {}, onChoose: () => {},
};
const orb = (c: Element) => c.querySelector<HTMLButtonElement>('button[data-phase]')!;

describe('VoiceOrb', () => {
  it('shows recording, working and speaking, and toggles on click', () => {
    const onToggle = vi.fn();
    const view = render(<VoiceOrb {...base} onToggle={onToggle} />);
    expect(orb(view.container).dataset.phase).toBe('idle');
    click(orb(view.container));
    expect(onToggle).toHaveBeenCalledOnce();

    view.rerender(<VoiceOrb {...base} state="recording" level={0.5} />);
    expect(orb(view.container).dataset.phase).toBe('recording');
    expect(orb(view.container).getAttribute('aria-pressed')).toBe('true');
    view.rerender(<VoiceOrb {...base} state="transcribing" />);
    expect(orb(view.container).dataset.phase).toBe('working');
    view.rerender(<VoiceOrb {...base} busy activity="MCP Toolbox answered in 11 ms" />);
    expect(orb(view.container).dataset.phase).toBe('working');
    expect(view.container.textContent).toContain('MCP Toolbox answered in 11 ms');
    view.rerender(<VoiceOrb {...base} speaking speechLevel={0.5} />);
    expect(orb(view.container).dataset.phase).toBe('speaking');
  });

  it('keeps the subtitle while speaking and fades it 4 s after', async () => {
    const view = render(<VoiceOrb {...base} speaking caption="**Media** 0.6" />);
    await advance(FADE_MS * 3);
    expect(view.container.querySelector('[data-subtitle]')?.textContent).toBe('Media 0.6');
    view.rerender(<VoiceOrb {...base} caption="**Media** 0.6" />);
    await advance(FADE_MS - 100);
    expect(view.container.querySelector('[data-subtitle]')).not.toBeNull();
    await advance(200);
    expect(view.container.querySelector('[data-subtitle]')).toBeNull();
  });

  it('is disabled and says why without speech-to-text', () => {
    const view = render(<VoiceOrb {...base} unavailable="Speech input is not configured on this server." />);
    expect(orb(view.container).disabled).toBe(true);
    expect(view.container.textContent).toContain('not configured');
  });

  it('shows errors and the first-visit hint', () => {
    const view = render(<VoiceOrb {...base} hint error="No speech was detected." />);
    expect(view.container.textContent).toContain(HINT);
    expect(view.container.textContent).toContain('No speech was detected.');
  });

  it.each([
    ['it', 'Vegetazione (NDVI)', 'Acqua (NDWI)'],
    ['en', 'Vegetation (NDVI)', 'Water (NDWI)'],
  ] as const)('offers the two indices in %s', (lang, vegetation, water) => {
    const onChoose = vi.fn();
    const view = render(<VoiceOrb {...base} lang={lang} onChoose={onChoose}
      clarify={{ kind: 'index', heard: 'ndvi', options: ['ndvi', 'ndwi'] }} />);
    expect(buttonNamed(view.container, vegetation)).toBeTruthy();
    click(buttonNamed(view.container, water));
    expect(onChoose).toHaveBeenCalledWith(water);
  });
});
