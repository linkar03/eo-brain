// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';
import { Hud } from './Hud';
import { DEFAULT_SETTINGS } from '../hooks/useSettings';
import type { StatusResponse } from '../types';
import { buttonNamed, change, cleanup, click, keyboard, render } from '../test/fakes';

afterEach(cleanup);

const status: StatusResponse = {
  api: 'ok', database: 'ok', agent: 'ok', data_agent: 'not_configured', mcp_toolbox: 'ok',
  stt_available: true, tts_available: false, model: 'm', stt_models: ['stt-1', 'stt-2'],
  tts_voices: ['Charon', 'Aoede'], tts_default_voice: 'Charon',
  skills: [{ name: 'eo-postgis-analytics', description: 'Stored analyses' }],
};

function setup(props: Partial<ComponentProps<typeof Hud>> = {}) {
  const calls = {
    onBaseLayer: vi.fn(), onDraw: vi.fn(), onCancelDraw: vi.fn(), onClearSelection: vi.fn(),
    onMute: vi.fn(), onChat: vi.fn(), onLayers: vi.fn(), onSettings: vi.fn(),
  };
  const view = render(<Hud baseLayer="osm" drawing={false} hasSelection={false} muted={false}
    chatOpen={false} layersOpen status={status} settings={DEFAULT_SETTINGS} {...calls} {...props} />);
  return { ...view, calls };
}

const named = (c: Element, name: string) => buttonNamed(c, name)!;
const openSettings = (c: Element) => click(c.querySelector('button[aria-label^="Settings"]'));
const service = (c: Element, name: string) => c.querySelector(`[data-service="${name}"]`)!.textContent;

describe('Hud', () => {
  it('switches basemap, draws, and opens the drawers', () => {
    const { container, calls } = setup({ hasSelection: true });
    expect(container.textContent).toContain('EO BRAIN');
    expect(named(container, 'OSM').getAttribute('aria-pressed')).toBe('true');
    click(named(container, 'Esri Satellite'));
    expect(calls.onBaseLayer).toHaveBeenCalledWith('esri');
    click(named(container, 'Draw area'));
    click(named(container, 'Clear selection'));
    click(named(container, 'Mute voice (M)'));
    click(named(container, 'Chat (C)'));
    click(named(container, 'Layers and history (L)'));
    for (const call of [calls.onDraw, calls.onClearSelection, calls.onMute, calls.onChat, calls.onLayers]) {
      expect(call).toHaveBeenCalledOnce();
    }
    expect(named(container, 'Layers and history (L)').getAttribute('aria-expanded')).toBe('true');
  });

  it('shows the state of every service in words', () => {
    const { container } = setup();
    openSettings(container);
    expect(service(container, 'API')).toContain('ok');
    expect(service(container, 'Data Agent')).toContain('not configured');
    expect(service(container, 'TTS')).toContain('not configured');
    expect(container.querySelector('[data-down-dot]')).toBeNull();
    expect(container.textContent).toContain('eo-postgis-analytics');
    expect(container.textContent).toContain('Stored analyses');
  });

  it('puts a dot on the icon when something is down', () => {
    const { container } = setup({ status: { ...status, database: 'down' } });
    expect(container.querySelector('[data-down-dot]')).not.toBeNull();
    openSettings(container);
    expect(service(container, 'PostGIS')).toContain('down');
  });

  it('marks the API down when it does not answer', () => {
    const { container } = setup({ status: null });
    openSettings(container);
    expect(service(container, 'API')).toContain('down');
    expect(service(container, 'STT')).toContain('unknown');
    expect(container.querySelector('[data-down-dot]')).not.toBeNull();
  });

  it('changes the settings and closes with Escape', () => {
    const { container, calls } = setup();
    openSettings(container);
    const select = (name: string) => container.querySelector<HTMLSelectElement>(`select[aria-label="${name}"]`)!;
    change(select('Voice'), 'muted');
    change(select('Voice'), 'Aoede');
    change(select('STT model'), 'stt-2');
    change(select('STT language'), 'en');
    click(container.querySelector('[role="switch"]'));
    expect(calls.onSettings.mock.calls.map(c => c[0])).toEqual([
      { muted: true }, { muted: false, voice: 'Aoede' }, { sttModel: 'stt-2' }, { sttLang: 'en' }, { autoSend: false },
    ]);
    keyboard('keydown', 'Escape');
    expect(container.querySelector('[role="dialog"]')).toBeNull();
  });
});
