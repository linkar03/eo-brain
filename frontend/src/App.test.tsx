// @vitest-environment happy-dom
// The wiring, with the map (WebGL) replaced by a list of what it was given.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import App from './App';
import apiClient from './api/client';
import {
  FakeAudioContext, advance, buttonNamed, cleanup, click, installAudio, jsonResponse, keyboard, ndjson,
  doneEvent, render, streamResponse,
} from './test/fakes';

vi.mock('./components/Map', async () => {
  const { forwardRef } = await import('react');
  return {
    default: forwardRef(function MapStub(props: {
      resultLayers: { id: string }[];
      flyToBBox: number[] | null;
      selectedBBox: number[] | null;
      onBBoxSelected: (b: number[]) => void;
    }, _ref) {
      return (
        <div data-map data-layers={props.resultLayers.map(l => l.id).join()} data-fly={props.flyToBBox?.join() ?? ''}
          data-selection={props.selectedBBox?.join() ?? 'none'}>
          <button type="button" onClick={() => props.onBBoxSelected([0, 0, 0, 0])}>no box</button>
        </div>
      );
    }),
  };
});

const BBOX = [11.2, 43.7, 11.3, 43.8];
const status = {
  api: 'ok', database: 'ok', agent: 'ok', data_agent: 'ok', mcp_toolbox: 'ok', stt_available: true,
  tts_available: true, model: 'm', stt_models: [], tts_voices: ['Charon'], tts_default_voice: 'Charon', skills: [],
};

let fetchMock: ReturnType<typeof vi.fn>;
let chatEvents: object[];

beforeEach(() => {
  vi.useFakeTimers();
  localStorage.clear();
  installAudio();
  vi.spyOn(apiClient, 'getAlgorithms').mockResolvedValue({});
  chatEvents = [doneEvent()];
  fetchMock = vi.fn(async (url: string) => {
    if (url.includes('/api/status')) return jsonResponse(status);
    if (url.includes('/api/transcribe')) return jsonResponse({ text: 'NDVI a Fiesole', model: 'm', latency_ms: 1 });
    if (url.includes('/api/chat/stream')) return ndjson(chatEvents);
    if (url.includes('/api/tts')) return streamResponse([new Uint8Array([1, 0, 2, 0])]);
    if (url.includes('/jobs?')) return jsonResponse([]);
    return jsonResponse({ job_id: 'a', status: 'completed', progress: 100,
      result: { tile_url: '/t', bbox: BBOX, metadata: { algorithm: 'ndvi' } } });
  });
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.clear();
});

async function setup() {
  const view = render(<App />);
  await advance();
  return view;
}
const map = (c: Element) => c.querySelector<HTMLElement>('[data-map]')!;
const calls = (part: string) => fetchMock.mock.calls.filter(c => String(c[0]).includes(part));

async function holdSpace(ms: number) {
  keyboard('keydown', ' ');
  await advance(ms);
  keyboard('keyup', ' ');
  await advance();
}

describe('App', () => {
  it('takes a spoken request to a voice reply, a map layer and an announcement', async () => {
    chatEvents = [
      { type: 'ui', bbox: BBOX, job_id: 'a', load_layer: null },
      doneEvent({ text: 'Avvio.', spoken_text: 'Avvio l’analisi.', job_id: 'a', bbox: BBOX }),
    ];
    const { container } = await setup();
    await holdSpace(1000);

    expect(calls('/api/transcribe')).toHaveLength(1);
    expect(JSON.parse(calls('/api/chat/stream')[0][1].body)).toMatchObject({
      message: 'NDVI a Fiesole', input_mode: 'voice', response_mode: 'voice',
    });
    expect(JSON.parse(calls('/api/tts')[0][1].body)).toEqual({ text: 'Avvio l’analisi.', voice: 'Charon' });
    expect(map(container).dataset.fly).toBe(BBOX.join());
    expect(container.querySelector('[data-subtitle]')?.textContent).toBe('Avvio l’analisi.');

    // the reply has finished playing when the job completes
    act(() => { FakeAudioContext.instances.forEach(c => c.sources.forEach(s => s.onended?.())); });
    await advance(2000);
    expect(map(container).dataset.layers).toBe('a');
    expect(JSON.parse(calls('/api/tts')[1][1].body).text).toMatch(/mappa|map/);
  });

  it('removing a layer takes it off the map without deleting the stored job', async () => {
    chatEvents = [
      { type: 'ui', bbox: BBOX, job_id: 'a', load_layer: { job_id: 'a', algorithm: 'ndvi', location: 'x', tile_url: '/t', vector_url: null } },
      doneEvent(),
    ];
    const xhr = vi.spyOn(XMLHttpRequest.prototype, 'open');   // axios
    const { container } = await setup();
    click(buttonNamed(container, 'Chat (C)'));
    click(container.querySelector('[data-demo-chip]'));
    await advance();
    expect(map(container).dataset.layers).toBe('a');
    click(buttonNamed(container, 'Rimuovi dalla mappa'));
    expect(map(container).dataset.layers).toBe('');
    expect(xhr.mock.calls.some(c => String(c[0]).toUpperCase() === 'DELETE')).toBe(false);
    expect(fetchMock.mock.calls.some(c => c[1]?.method === 'DELETE')).toBe(false);
  });

  it('keeps a transcript in the draft when auto-send is off; Enter sends it as spoken', async () => {
    localStorage.setItem('eo-brain.settings', JSON.stringify({ autoSend: false }));
    const { container } = await setup();
    await holdSpace(1000);
    const box = container.querySelector('textarea')!;
    expect(box.value).toBe('NDVI a Fiesole');
    expect(container.querySelector('aside[aria-label="Agent chat"]')!.getAttribute('aria-hidden')).toBe('false');
    expect(calls('/api/chat/stream')).toHaveLength(0);
    keyboard('keydown', 'Enter');
    await advance();
    expect(JSON.parse(calls('/api/chat/stream')[0][1].body).input_mode).toBe('voice');
    expect(box.value).toBe('');
  });

  it('toggles drawers and mute from the keyboard, one drawer on a narrow screen', async () => {
    vi.stubGlobal('innerWidth', 375);
    const { container } = await setup();
    const hidden = (label: string) => container.querySelector(`aside[aria-label="${label}"]`)!.getAttribute('aria-hidden');
    keyboard('keydown', 'c');
    expect(hidden('Agent chat')).toBe('false');
    keyboard('keydown', 'l');
    expect(hidden('Layers and history')).toBe('false');
    expect(hidden('Agent chat')).toBe('true');
    keyboard('keydown', 'm');
    expect(buttonNamed(container, 'Mute voice (M)')!.getAttribute('aria-pressed')).toBe('true');
  });

  it('treats an all-zero box as no selection', async () => {
    const { container } = await setup();
    click(buttonNamed(container, 'no box'));
    expect(map(container).dataset.selection).toBe('none');
  });

  it('hides the hint behind an open drawer on a narrow screen', async () => {
    vi.stubGlobal('innerWidth', 375);
    const { container } = await setup();
    expect(container.querySelector('[data-hint]')).not.toBeNull();
    keyboard('keydown', 'c');
    expect(container.querySelector('[data-hint]')).toBeNull();
    keyboard('keydown', 'c');
    expect(container.querySelector('[data-hint]')).not.toBeNull();
  });

  it('names a layer loaded by the agent after its place', async () => {
    chatEvents = [
      { type: 'ui', bbox: BBOX, job_id: 'a', load_layer: { job_id: 'a', algorithm: 'ndvi', location: 'Pisa, Toscana', tile_url: '/t', vector_url: null } },
      doneEvent(),
    ];
    const { container } = await setup();
    click(buttonNamed(container, 'Chat (C)'));
    click(container.querySelector('[data-demo-chip]'));
    await advance();
    expect(container.querySelector('[title="Pisa, Toscana"]')).not.toBeNull();
  });
});
