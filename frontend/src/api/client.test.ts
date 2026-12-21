import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { chatStream, getStatus, listJobs, transcribe } from './client';
import { API_BASE } from './config';
import { doneEvent, jsonResponse, streamResponse } from '../test/fakes';

let fetchMock: ReturnType<typeof vi.fn>;
beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

const request = { message: 'ciao', session_id: null, response_mode: 'text', input_mode: 'voice' } as const;
const skill = { type: 'skill', name: 'eo-città', level: 'L2' };

describe('chatStream', () => {
  it('reads lines and characters split across chunks, blank lines and a last line without newline', async () => {
    const text = `${JSON.stringify(skill)}\n\n  \n`
      + `${JSON.stringify({ type: 'tool', name: 'x', source: 'native', ok: true, ms: 3 })}\n`
      + `${JSON.stringify({ type: 'ui', bbox: null, job_id: 'j', load_layer: null })}\n`
      + JSON.stringify(doneEvent({ text: 'Città è pronta' }));
    const bytes = new TextEncoder().encode(text);
    // one byte per chunk: every line and every multi-byte character is split
    fetchMock.mockResolvedValue(streamResponse([...bytes].map(b => new Uint8Array([b]))));
    const onSkill = vi.fn(), onTool = vi.fn(), onUi = vi.fn();
    const done = await chatStream(request, { onSkill, onTool, onUi });

    expect(done.text).toBe('Città è pronta');
    expect(onSkill).toHaveBeenCalledWith(skill);
    expect(onTool).toHaveBeenCalledOnce();
    expect(onUi).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${API_BASE}/api/chat/stream`);
    expect(JSON.parse(init.body)).toEqual(request);
  });

  it('rejects on an error event', async () => {
    fetchMock.mockResolvedValue(streamResponse([`${JSON.stringify({ type: 'error', detail: 'Agent error: X' })}\n`]));
    await expect(chatStream(request)).rejects.toThrow('Agent error: X');
  });

  it('rejects a stream that ends without done', async () => {
    fetchMock.mockResolvedValue(streamResponse([`${JSON.stringify(skill)}\n`]));
    await expect(chatStream(request)).rejects.toThrow(/before it was complete/);
  });

  it('shows the server detail of a refused request', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'message too long' }, 422));
    await expect(chatStream(request)).rejects.toThrow('message too long');
    fetchMock.mockResolvedValue(new Response('oops', { status: 500 }));
    await expect(chatStream(request)).rejects.toThrow('HTTP 500');
  });
});

describe('other calls', () => {
  it('uploads the audio with model and lang in the query', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ text: 'ok', model: 'm', latency_ms: 2 }));
    const signal = new AbortController().signal;
    await expect(transcribe(new Blob(['a']), { model: 'a/b', lang: 'en' }, signal)).resolves.toMatchObject({ text: 'ok' });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${API_BASE}/api/transcribe?model=a%2Fb&lang=en`);
    expect(init.method).toBe('POST');
    expect(init.signal).toBe(signal);
    expect((init.body as FormData).get('audio')).toBeInstanceOf(Blob);
  });

  it('passes on the detail of a failed transcription', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'The audio is empty.' }, 400));
    await expect(transcribe(new Blob([]))).rejects.toMatchObject({ message: 'The audio is empty.', statusCode: 400 });
  });

  it('asks for status and jobs', async () => {
    fetchMock.mockImplementation(async () => jsonResponse([]));
    await getStatus();
    await listJobs(50, 'completed');
    await listJobs(5);
    expect(fetchMock.mock.calls.map(c => c[0])).toEqual([
      `${API_BASE}/api/status`, `${API_BASE}/jobs?limit=50&status=completed`, `${API_BASE}/jobs?limit=5`,
    ]);
  });
});
