// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import {
  ANNOUNCE_RETRY_MS, ANNOUNCE_WAIT_MS, MAX_POLL_ATTEMPTS, POLL_INTERVAL_MS, useAgentChat, type AgentChatOptions,
} from './useAgentChat';
import { advance, cleanup, doneEvent, jsonResponse, ndjson, renderHook } from '../test/fakes';

let fetchMock: ReturnType<typeof vi.fn>;
let events: object[];
let job: Record<string, unknown>;

const result = { tile_url: '/t', bbox: [1, 2, 3, 4], metadata: { algorithm: 'ndvi' }, coverage: { low_coverage: true, coverage_pct: 40 } };

beforeEach(() => {
  vi.useFakeTimers();
  events = [{ type: 'ui', bbox: null, job_id: 'a', load_layer: null }, doneEvent({ text: 'Avvio.', spoken_text: 'Avvio l’analisi.' })];
  job = { status: 'completed', progress: 100, result };
  fetchMock = vi.fn(async (url: string) => (url.includes('/api/chat/stream') ? ndjson(events) : jsonResponse(job)));
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function ask(options: AgentChatOptions, spoken: boolean) {
  const hook = renderHook(() => useAgentChat({ ...options }));
  act(() => { hook.result.current.send('NDVI Fiesole', { spoken }); });
  await advance();
  return hook;
}
const sent = () => JSON.parse(fetchMock.mock.calls[0][1].body);

describe('useAgentChat', () => {
  it('asks for voice only when spoken with the voice on, and reads the reply and the map', async () => {
    const onSpeak = vi.fn();
    await ask({ voiceOn: true, onSpeak, lang: 'it' }, true);
    expect(sent()).toMatchObject({ response_mode: 'voice', input_mode: 'voice' });
    expect(onSpeak).toHaveBeenCalledWith('Avvio l’analisi.');
    await advance(POLL_INTERVAL_MS);
    expect(onSpeak).toHaveBeenLastCalledWith('La mappa della vegetazione è pronta. Attenzione: copre solo il 40 percento dell\'area.');
  });

  it('answers a typed question in text, with no audio', async () => {
    const onSpeak = vi.fn();
    await ask({ voiceOn: true, onSpeak }, false);
    await advance(POLL_INTERVAL_MS);
    expect(sent()).toMatchObject({ response_mode: 'text', input_mode: 'text' });
    expect(onSpeak).not.toHaveBeenCalled();
  });

  it('stays silent with the voice off', async () => {
    const onSpeak = vi.fn();
    await ask({ voiceOn: false, onSpeak }, true);
    await advance(POLL_INTERVAL_MS);
    expect(sent()).toMatchObject({ response_mode: 'text', input_mode: 'voice' });
    expect(onSpeak).not.toHaveBeenCalled();
  });

  it('waits for the reply to be read out before announcing the map', async () => {
    let speaking = true;
    const onSpeak = vi.fn();
    await ask({ voiceOn: true, onSpeak, isSpeaking: () => speaking }, true);
    await advance(POLL_INTERVAL_MS + 3 * ANNOUNCE_RETRY_MS);
    expect(onSpeak).toHaveBeenCalledTimes(1);   // the reply only
    speaking = false;
    await advance(ANNOUNCE_RETRY_MS);
    expect(onSpeak).toHaveBeenCalledTimes(2);
    expect(onSpeak.mock.calls[1][0]).toContain('La mappa della vegetazione');
    await advance(ANNOUNCE_WAIT_MS);
    expect(onSpeak).toHaveBeenCalledTimes(2);
  });

  it('waits at most 30 s, then announces anyway', async () => {
    const onSpeak = vi.fn();
    await ask({ voiceOn: true, onSpeak, isSpeaking: () => true }, true);
    await advance(POLL_INTERVAL_MS + ANNOUNCE_WAIT_MS - ANNOUNCE_RETRY_MS);
    expect(onSpeak).toHaveBeenCalledTimes(1);
    await advance(2 * ANNOUNCE_RETRY_MS);
    expect(onSpeak).toHaveBeenCalledTimes(2);
  });

  it.each(['recording', 'muting', 'a newer request', 'unmount'])('drops the waiting announcement on %s', async cause => {
    let listening = false;
    let speaking = true;
    const onSpeak = vi.fn();
    const options: AgentChatOptions = { voiceOn: true, onSpeak, isSpeaking: () => speaking, isListening: () => listening };
    const hook = await ask(options, true);
    await advance(POLL_INTERVAL_MS + ANNOUNCE_RETRY_MS);
    if (cause === 'recording') listening = true;
    if (cause === 'muting') {
      options.voiceOn = false;
      hook.rerender();
    }
    if (cause === 'a newer request') {
      events = [doneEvent()];
      act(() => { hook.result.current.send('altro'); });
      await advance();
    }
    if (cause === 'unmount') hook.unmount();
    await advance(ANNOUNCE_RETRY_MS);
    speaking = false;
    await advance(ANNOUNCE_WAIT_MS * 2);
    expect(onSpeak).toHaveBeenCalledTimes(1);
  });

  it('does not announce a job that ends after a newer request', async () => {
    job = { status: 'processing', progress: 1 };
    const onSpeak = vi.fn();
    const hook = await ask({ voiceOn: true, onSpeak }, true);
    events = [doneEvent()];
    act(() => { hook.result.current.send('altro'); });
    await advance();
    job = { status: 'completed', progress: 100, result };
    await advance(POLL_INTERVAL_MS);
    expect(onSpeak).toHaveBeenCalledTimes(1);
  });

  it('mounts a stored layer at once without polling it', async () => {
    const layer = { job_id: 'b', algorithm: 'ndvi', location: 'Pisa', tile_url: '/t', vector_url: null };
    events = [{ type: 'ui', bbox: [1, 2, 3, 4], job_id: 'b', load_layer: layer }, doneEvent({ job_id: 'b', bbox: [1, 2, 3, 4] })];
    const onLayer = vi.fn(), onFlyTo = vi.fn();
    await ask({ onLayer, onFlyTo }, false);
    await advance(10_000);
    expect(onLayer).toHaveBeenCalledWith(layer, [1, 2, 3, 4]);
    expect(onFlyTo).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it('polls the job of done when no event named it', async () => {
    events = [doneEvent({ job_id: 'c' })];
    const onJobCompleted = vi.fn();
    await ask({ onJobCompleted }, false);
    await advance(POLL_INTERVAL_MS);
    expect(onJobCompleted).toHaveBeenCalledWith('c', result);
  });

  it('gives up on a job after the patience runs out', async () => {
    job = { status: 'processing', progress: 1 };
    const hook = await ask({}, false);
    await advance(POLL_INTERVAL_MS * (MAX_POLL_ATTEMPTS + 2));
    expect(hook.result.current.messages[1].jobs[0].status).toBe('failed');
    expect(fetchMock).toHaveBeenCalledTimes(MAX_POLL_ATTEMPTS + 1);
  });

  it('stops polling on unmount', async () => {
    job = { status: 'processing', progress: 1 };
    const hook = await ask({}, false);
    hook.unmount();
    await advance(10_000);
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});
