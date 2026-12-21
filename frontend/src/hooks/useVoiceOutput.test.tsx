// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import { useVoiceOutput } from './useVoiceOutput';
import { FakeAudioContext, advance, cleanup, installAudio, jsonResponse, liveStream, renderHook } from '../test/fakes';

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.useFakeTimers();
  installAudio();
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const setup = () => renderHook(() => useVoiceOutput());
const sources = () => FakeAudioContext.instances[0].sources;
const samples = () => sources().flatMap(s => [...s.buffer!.data].map(v => Math.round(v * 32768)));
/** s16le bytes of the given samples. */
const pcm = (...values: number[]) => new Uint8Array(new Int16Array(values).buffer);

async function speak(hook: ReturnType<typeof setup>, text = 'Ciao') {
  act(() => { void hook.result.current.speak(text, 'Aoede'); });
  await advance();
}

describe('useVoiceOutput', () => {
  it('plays the stream without gaps, joining a sample split across chunks', async () => {
    const stream = liveStream({ 'X-TTS-Sample-Rate': '8000' });
    fetchMock.mockResolvedValue(stream.response);
    const hook = setup();
    await speak(hook);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ text: 'Ciao', voice: 'Aoede' });
    expect(hook.result.current.speaking).toBe(false);

    const all = pcm(100, -200, 300, -400);
    stream.push(all.slice(0, 3));
    stream.push(all.slice(3, 4));
    stream.push(all.slice(4));
    await advance();
    expect(samples()).toEqual([100, -200, 300, -400]);
    const [first, second] = sources();
    expect(second.startedAt).toBeCloseTo(first.startedAt! + first.buffer!.duration);
    expect(first.buffer!.duration).toBeCloseTo(1 / 8000);
    expect(hook.result.current.speaking).toBe(true);
    FakeAudioContext.sample = 0.1;
    await advance(60);
    expect(hook.result.current.level).toBeCloseTo(0.4);

    stream.end();
    await advance();
    expect(hook.result.current.speaking).toBe(true);   // until the audio has played
    act(() => sources().forEach(s => s.onended?.()));
    expect(hook.result.current.speaking).toBe(false);
    expect(hook.result.current.isBusy()).toBe(false);
  });

  it('assumes 24 kHz without the header', async () => {
    const stream = liveStream();
    fetchMock.mockResolvedValue(stream.response);
    const hook = setup();
    await speak(hook);
    stream.push(pcm(1, 2));
    await advance();
    expect(sources()[0].buffer!.duration).toBeCloseTo(2 / 24000);
  });

  it('stop() silences at once, and the old stream schedules nothing more', async () => {
    const stream = liveStream();
    fetchMock.mockResolvedValue(stream.response);
    const hook = setup();
    await speak(hook);
    stream.push(pcm(1, 2));
    await advance();
    const signal: AbortSignal = fetchMock.mock.calls[0][1].signal;
    act(() => hook.result.current.stop());
    expect(signal.aborted).toBe(true);
    expect(sources()[0].stopped).toBe(true);
    expect(hook.result.current.speaking).toBe(false);
    stream.push(pcm(3, 4));
    await advance();
    expect(sources()).toHaveLength(1);
    expect(hook.result.current.error).toBeNull();
  });

  it('reports the server detail', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'The text is longer than 600 characters.' }, 400));
    const hook = setup();
    await speak(hook);
    expect(hook.result.current.error).toContain('longer than 600');
    expect(hook.result.current.isBusy()).toBe(false);
  });

  it('closes its audio context on unmount', async () => {
    const hook = setup();
    act(() => hook.result.current.unlock());
    hook.unmount();
    expect(FakeAudioContext.instances[0].closed).toBe(true);
  });
});
