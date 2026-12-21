// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import {
  MAX_RECORD_MS, MIN_HOLD_MS, NO_SPEECH_MESSAGE, NO_SPEECH_STOP_MS, SILENCE_STOP_MS,
  useSmartVoice, type TalkMode,
} from './useSmartVoice';
import { FakeAudioContext, FakeMediaRecorder, advance, cleanup, installAudio, jsonResponse, renderHook } from '../test/fakes';

let audio: ReturnType<typeof installAudio>;
let fetchMock: ReturnType<typeof vi.fn>;
let onText: ReturnType<typeof vi.fn<(text: string) => void>>;

beforeEach(() => {
  vi.useFakeTimers();
  audio = installAudio();
  fetchMock = vi.fn(async () => jsonResponse({ text: ' NDVI a Fiesole ', model: 'm', latency_ms: 1 }));
  vi.stubGlobal('fetch', fetchMock);
  onText = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const setup = () => renderHook(() => useSmartVoice({ model: 'stt-1', lang: 'it', onText }));
type Hook = ReturnType<typeof setup>;

async function start(hook: Hook, mode: TalkMode) {
  await act(async () => { await hook.result.current.start(mode); });
}
const stop = async (hook: Hook) => { act(() => hook.result.current.stop()); await advance(); };

const released = () => {
  expect(audio.tracks.every(t => t.stop.mock.calls.length > 0)).toBe(true);
  expect(FakeAudioContext.instances.every(c => c.closed)).toBe(true);
};

describe('useSmartVoice', () => {
  it('records, shows the level, uploads and hands over the text', async () => {
    const hook = setup();
    await start(hook, 'hold');
    expect(audio.getUserMedia).toHaveBeenCalledWith({ audio: { echoCancellation: true, noiseSuppression: true } });
    expect(FakeMediaRecorder.instances[0].mimeType).toBe('audio/webm;codecs=opus');
    expect(hook.result.current.state).toBe('recording');
    await advance(MIN_HOLD_MS + 100);
    expect(hook.result.current.level).toBeCloseTo(0.4);
    await stop(hook);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain('/api/transcribe?model=stt-1&lang=it');
    expect((init.body as FormData).get('audio')).toBeTruthy();
    expect(onText).toHaveBeenCalledWith('NDVI a Fiesole');
    expect(hook.result.current.state).toBe('idle');
    released();
  });

  it('falls back to a type the browser supports', async () => {
    const all = FakeMediaRecorder.supported;
    FakeMediaRecorder.supported = ['audio/mp4'];
    const hook = setup();
    await start(hook, 'toggle');
    expect(FakeMediaRecorder.instances[0].mimeType).toBe('audio/mp4');
    FakeMediaRecorder.supported = all;
  });

  it('discards a short hold silently', async () => {
    const hook = setup();
    await start(hook, 'hold');
    await advance(MIN_HOLD_MS - 100);
    await stop(hook);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(hook.result.current.error).toBeNull();
    expect(hook.result.current.state).toBe('idle');
    released();
  });

  it('has no minimum length in toggle mode', async () => {
    const hook = setup();
    await start(hook, 'toggle');
    await advance(100);
    await stop(hook);
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it('does not upload silence, and says so', async () => {
    FakeAudioContext.sample = 0.001;
    const hook = setup();
    await start(hook, 'hold');
    await advance(1000);
    await stop(hook);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(hook.result.current.error).toBe(NO_SPEECH_MESSAGE);
    released();
  });

  it('in toggle mode stops by itself after silence that follows speech', async () => {
    const hook = setup();
    await start(hook, 'toggle');
    await advance(1000);
    FakeAudioContext.sample = 0;
    await advance(SILENCE_STOP_MS - 200);
    expect(hook.result.current.state).toBe('recording');
    await advance(300);
    expect(fetchMock).toHaveBeenCalledOnce();
    released();
  });

  it('in toggle mode gives up when nothing is said', async () => {
    FakeAudioContext.sample = 0;
    const hook = setup();
    await start(hook, 'toggle');
    await advance(NO_SPEECH_STOP_MS - 100);
    expect(hook.result.current.state).toBe('recording');
    await advance(200);
    expect(hook.result.current.state).toBe('idle');
    expect(hook.result.current.error).toBe(NO_SPEECH_MESSAGE);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('stops any recording at the maximum length', async () => {
    const hook = setup();
    await start(hook, 'hold');
    await advance(MAX_RECORD_MS + 100);
    expect(fetchMock).toHaveBeenCalledOnce();
    released();
  });

  it('releases the stream when the key is released before the microphone is ready', async () => {
    let grant!: () => void;
    const track = { stop: vi.fn() };
    audio.getUserMedia.mockImplementationOnce(() => new Promise(resolve => {
      grant = () => resolve({ getTracks: () => [track] });
    }));
    const hook = setup();
    act(() => { void hook.result.current.start('hold'); });
    await stop(hook);
    expect(hook.result.current.state).toBe('idle');
    await act(async () => { grant(); });
    expect(track.stop).toHaveBeenCalled();
    expect(FakeMediaRecorder.instances).toHaveLength(0);
  });

  it('cancel aborts a transcription in flight and ignores its answer', async () => {
    let signal!: AbortSignal;
    fetchMock.mockImplementation((_url: string, init: RequestInit) => {
      signal = init.signal!;
      return new Promise(() => {});
    });
    const hook = setup();
    await start(hook, 'toggle');
    await advance(500);
    await stop(hook);
    expect(hook.result.current.state).toBe('transcribing');
    act(() => hook.result.current.cancel());
    expect(signal.aborted).toBe(true);
    expect(hook.result.current.state).toBe('idle');
    expect(hook.result.current.error).toBeNull();
    expect(onText).not.toHaveBeenCalled();
  });

  it('releases the microphone on unmount', async () => {
    const hook = setup();
    await start(hook, 'toggle');
    hook.unmount();
    released();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ['NotAllowedError', /access was denied/],
    ['NotFoundError', /No microphone was found/],
    ['NotReadableError', /busy/],
  ])('explains %s', async (name, expected) => {
    audio.getUserMedia.mockRejectedValueOnce(Object.assign(new Error('x'), { name }));
    const hook = setup();
    await start(hook, 'toggle');
    expect(hook.result.current.error).toMatch(expected);
    expect(hook.result.current.state).toBe('idle');
    released();
  });

  it('explains an insecure page', async () => {
    vi.stubGlobal('isSecureContext', false);
    const hook = setup();
    await start(hook, 'toggle');
    expect(hook.result.current.error).toMatch(/secure page/);
    expect(audio.getUserMedia).not.toHaveBeenCalled();
  });

  it('says when the transcript is empty, and passes on the server detail', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ text: '' })).mockResolvedValueOnce(jsonResponse({ detail: 'Speech-to-text is not configured on this server.' }, 503));
    const hook = setup();
    await start(hook, 'toggle');
    await advance(100);
    await stop(hook);
    expect(hook.result.current.error).toMatch(/transcript is empty/);
    await start(hook, 'toggle');
    await advance(100);
    await stop(hook);
    expect(hook.result.current.error).toContain('not configured on this server');
    expect(onText).not.toHaveBeenCalled();
  });
});
