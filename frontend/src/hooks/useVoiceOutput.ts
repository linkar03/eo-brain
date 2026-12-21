import { useCallback, useEffect, useRef, useState } from 'react';
import { API_BASE } from '../api/config';

const DEFAULT_RATE = 24_000;
const METER_MS = 50;
/** Head start given to the scheduler, so the first chunk is not clipped. */
const LEAD_S = 0.04;

/** Reads replies aloud: PCM s16le streamed from /api/tts and played without gaps. */
export function useVoiceOutput() {
  const [speaking, setSpeaking] = useState(false);
  const [level, setLevel] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const audio = useRef<{ context: AudioContext; analyser: AnalyserNode } | null>(null);
  const nodes = useRef(new Set<AudioBufferSourceNode>());
  const nextStart = useRef(0);
  const generation = useRef(0);   // an older speak() never schedules after stop()
  const request = useRef<AbortController | null>(null);
  const meter = useRef<number>();
  const busy = useRef(false);

  const settle = useCallback(() => {
    busy.current = false;
    clearInterval(meter.current);
    meter.current = undefined;
    setSpeaking(false);
    setLevel(0);
  }, []);

  const stop = useCallback(() => {
    generation.current++;
    request.current?.abort();
    request.current = null;
    nodes.current.forEach(node => {
      node.onended = null;
      try { node.stop(); } catch { /* never started */ }
      node.disconnect();
    });
    nodes.current.clear();
    nextStart.current = 0;
    settle();
  }, [settle]);

  /** Call from a user gesture, or the browser may keep the audio suspended. */
  const unlock = useCallback(() => {
    if (!audio.current) {
      if (typeof AudioContext === 'undefined') return;
      const context = new AudioContext();
      const analyser = context.createAnalyser();
      analyser.connect(context.destination);
      audio.current = { context, analyser };
    }
    audio.current.context.resume().catch(() => {});
  }, []);

  const speak = useCallback(async (text: string, voice: string) => {
    stop();
    unlock();
    setError(null);
    if (!audio.current) {
      setError('This browser cannot play the voice.');
      return;
    }
    const { context, analyser } = audio.current;
    const mine = generation.current;
    const controller = new AbortController();
    request.current = controller;
    busy.current = true;
    let done = false;

    const startMeter = () => {
      const samples = new Float32Array(analyser.fftSize);
      meter.current = window.setInterval(() => {
        analyser.getFloatTimeDomainData(samples);
        const rms = Math.sqrt(samples.reduce((sum, v) => sum + v * v, 0) / samples.length);
        setLevel(Math.round(Math.min(1, rms * 4) * 20) / 20);   // equal steps skip a render
      }, METER_MS);
    };

    const play = (bytes: Uint8Array, rate: number) => {
      const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
      const buffer = context.createBuffer(1, bytes.length / 2, rate);
      const channel = buffer.getChannelData(0);
      for (let i = 0; i < channel.length; i++) channel[i] = view.getInt16(i * 2, true) / 32768;
      const node = context.createBufferSource();
      node.buffer = buffer;
      node.connect(analyser);
      nextStart.current = Math.max(context.currentTime + LEAD_S, nextStart.current);
      node.start(nextStart.current);
      nextStart.current += buffer.duration;
      nodes.current.add(node);
      node.onended = () => {
        nodes.current.delete(node);
        node.disconnect();
        if (done && !nodes.current.size && mine === generation.current) settle();
      };
      if (meter.current === undefined) {
        setSpeaking(true);
        startMeter();
      }
    };

    try {
      const res = await fetch(`${API_BASE}/api/tts`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, voice }),
        signal: controller.signal,
      });
      if (!res.ok || !res.body) {
        const body = await res.json().catch(() => null) as { detail?: unknown } | null;
        throw new Error(typeof body?.detail === 'string' ? body.detail : `HTTP ${res.status}`);
      }
      const rate = Number(res.headers.get('X-TTS-Sample-Rate')) || DEFAULT_RATE;
      const reader = res.body.getReader();
      let odd: number | null = null;   // half a sample cut between two chunks
      for (;;) {
        const { done: end, value } = await reader.read();
        if (end || mine !== generation.current) break;
        let bytes = value;
        if (odd !== null) {
          bytes = new Uint8Array(value.length + 1);
          bytes[0] = odd;
          bytes.set(value, 1);
          odd = null;
        }
        if (bytes.length % 2) {
          odd = bytes[bytes.length - 1];
          bytes = bytes.subarray(0, -1);
        }
        if (bytes.length) play(bytes, rate);
      }
    } catch (e) {
      if (mine !== generation.current) return;
      setError(`Voice unavailable: ${e instanceof Error ? e.message : String(e)}`);
    }
    done = true;
    if (mine === generation.current && !nodes.current.size) settle();
  }, [settle, stop, unlock]);

  /** True from the request until the last sample has played. */
  const isBusy = useCallback(() => busy.current, []);

  useEffect(() => () => {
    stop();
    audio.current?.context.close().catch(() => {});
    audio.current = null;
  }, [stop]);

  return { speaking, level, error, speak, stop, unlock, isBusy };
}
