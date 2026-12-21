// Shared test helpers: a small react-dom harness (no testing library), fake
// HTTP replies and fake browser audio. Nothing here touches the network.
import { act, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { vi } from 'vitest';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// --- Rendering -------------------------------------------------------------

const mounted = new Set<() => void>();

export function render(ui: ReactNode) {
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(ui));
  const unmount = () => {
    if (!mounted.delete(unmount)) return;
    act(() => root.unmount());
    container.remove();
  };
  mounted.add(unmount);
  return { container, unmount, rerender: (next: ReactNode) => act(() => root.render(next)) };
}

/** Call in afterEach. */
export function cleanup() {
  [...mounted].forEach(unmount => unmount());
}

export function renderHook<R>(hook: () => R) {
  const result = { current: undefined as R };
  function Probe() {
    result.current = hook();
    return null;
  }
  const view = render(<Probe />);
  return { result, unmount: view.unmount, rerender: () => view.rerender(<Probe />) };
}

/** Let promises settle and, with fake timers, move the clock. */
export async function advance(ms = 0) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

export function click(el: Element | null | undefined) {
  if (!el) throw new Error('nothing to click');
  act(() => { (el as HTMLElement).click(); });
}

/** Set a field the way a user does, so that React sees the change. */
export function change(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value')!.set!;
  act(() => {
    setter.call(el, value);
    el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? 'change' : 'input', { bubbles: true }));
  });
}

export function keyboard(type: 'keydown' | 'keyup', key: string, init: KeyboardEventInit = {}, target: EventTarget = document.body) {
  const event = new KeyboardEvent(type, {
    key, code: key === ' ' ? 'Space' : key, bubbles: true, cancelable: true, ...init,
  });
  act(() => { target.dispatchEvent(event); });
  return event;
}

export const buttonNamed = (container: Element, name: string) =>
  [...container.querySelectorAll('button')].find(
    b => b.getAttribute('aria-label') === name || b.textContent?.trim() === name,
  );

// --- HTTP ------------------------------------------------------------------

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

const bytes = (chunk: string | Uint8Array) =>
  typeof chunk === 'string' ? new TextEncoder().encode(chunk) : chunk;

/** A streaming reply that the test feeds chunk by chunk. */
export function liveStream(headers: Record<string, string> = {}) {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({ start: c => { controller = c; } });
  return {
    response: new Response(body, { headers }),
    push: (chunk: string | Uint8Array) => controller.enqueue(bytes(chunk)),
    event: (event: object) => controller.enqueue(bytes(`${JSON.stringify(event)}\n`)),
    end: () => controller.close(),
  };
}

export function streamResponse(chunks: (string | Uint8Array)[], headers: Record<string, string> = {}) {
  const stream = liveStream(headers);
  chunks.forEach(stream.push);
  stream.end();
  return stream.response;
}

export const ndjson = (events: object[]) => streamResponse(events.map(e => `${JSON.stringify(e)}\n`));

export const doneEvent = (extra: Record<string, unknown> = {}) => ({
  type: 'done', text: 'Fatto.', spoken_text: null, job_id: null, bbox: null, query: null,
  tool_trace: [], skills_loaded: [], model: null, clarify: null, session_id: 's1', ...extra,
});

// --- Audio -----------------------------------------------------------------

export class FakeSource {
  buffer: { duration: number; data: Float32Array } | null = null;
  onended: (() => void) | null = null;
  startedAt: number | null = null;
  stopped = false;
  connect() {}
  disconnect() {}
  start(when: number) { this.startedAt = when; }
  stop() { this.stopped = true; }
}

export class FakeAudioContext {
  static instances: FakeAudioContext[] = [];
  /** Sample value every analyser reads; the meters show four times this. */
  static sample = 0;
  currentTime = 0;
  destination = {};
  closed = false;
  sources: FakeSource[] = [];
  constructor() { FakeAudioContext.instances.push(this); }
  resume = () => Promise.resolve();
  close = () => { this.closed = true; return Promise.resolve(); };
  createAnalyser() {
    return { fftSize: 32, connect() {}, getFloatTimeDomainData: (b: Float32Array) => { b.fill(FakeAudioContext.sample); } };
  }
  createMediaStreamSource() { return { connect() {} }; }
  createBuffer(_channels: number, length: number, rate: number) {
    const data = new Float32Array(length);
    return { duration: length / rate, data, getChannelData: () => data };
  }
  createBufferSource() {
    const source = new FakeSource();
    this.sources.push(source);
    return source;
  }
}

export class FakeMediaRecorder {
  static instances: FakeMediaRecorder[] = [];
  static supported = ['audio/webm;codecs=opus', 'audio/mp4'];
  static isTypeSupported = (type: string) => FakeMediaRecorder.supported.includes(type);
  state: 'inactive' | 'recording' = 'inactive';
  mimeType: string;
  ondataavailable: ((e: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public stream: unknown, options?: { mimeType?: string }) {
    this.mimeType = options?.mimeType ?? '';
    FakeMediaRecorder.instances.push(this);
  }
  start() { this.state = 'recording'; }
  stop() {
    this.state = 'inactive';
    this.ondataavailable?.({ data: new Blob(['audio'], { type: this.mimeType }) });
    this.onstop?.();
  }
}

/** A working microphone with a voice on it. */
export function installAudio() {
  FakeAudioContext.instances = [];
  FakeAudioContext.sample = 0.1;
  FakeMediaRecorder.instances = [];
  const tracks: { stop: ReturnType<typeof vi.fn> }[] = [];
  const getUserMedia = vi.fn(async (_constraints: unknown) => {
    const track = { stop: vi.fn() };
    tracks.push(track);
    return { getTracks: () => [track] };
  });
  vi.stubGlobal('AudioContext', FakeAudioContext);
  vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
  Object.defineProperty(navigator, 'mediaDevices', { value: { getUserMedia }, configurable: true });
  return { getUserMedia, tracks };
}
