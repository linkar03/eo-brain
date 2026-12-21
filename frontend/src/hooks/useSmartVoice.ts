import { useCallback, useEffect, useRef, useState } from 'react';
import { transcribe } from '../api/client';

export type VoiceState = 'idle' | 'recording' | 'transcribing';
export type TalkMode = 'hold' | 'toggle';

export const MIN_HOLD_MS = 400;
export const SILENCE_STOP_MS = 2500;
export const NO_SPEECH_STOP_MS = 8000;
export const MAX_RECORD_MS = 60_000;
/** Level (RMS x 4) under which a recording is silence, about -38 dBFS. */
export const SILENCE_LEVEL = 0.05;
const METER_MS = 50;
const TYPES = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4'];

export const NO_SPEECH_MESSAGE = 'No speech was detected.';
const MIC_ERRORS: Record<string, string> = {
  NotAllowedError: 'Microphone access was denied. Allow it in the browser settings for this site.',
  SecurityError: 'Microphone access was denied. Allow it in the browser settings for this site.',
  NotFoundError: 'No microphone was found.',
  NotReadableError: 'The microphone is busy: another application may be using it.',
};

/** One recording, from the press to the transcript. Stale ones are ignored. */
interface Session {
  mode: TalkMode;
  pressedAt: number;
  abort: AbortController;
  stream?: MediaStream;
  context?: AudioContext;
  recorder?: MediaRecorder;
  timer?: number;
  stopping?: boolean;
  peak: number;
}

/** Give the microphone back. Safe to call twice. */
function release(session: Session) {
  clearInterval(session.timer);
  session.stream?.getTracks().forEach(track => track.stop());
  session.stream = undefined;
  session.context?.close().catch(() => {});
  session.context = undefined;
}

export function useSmartVoice({ model, lang, onText }: {
  model?: string;
  lang?: string;
  onText: (text: string) => void;
}) {
  const [state, setState] = useState<VoiceState>('idle');
  const [level, setLevel] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const current = useRef<Session | null>(null);
  const options = useRef({ model, lang, onText });
  options.current = { model, lang, onText };

  /** Ends the session, with the reason if there is one to show. */
  const end = useCallback((session: Session, message: string | null = null) => {
    release(session);
    if (current.current !== session) return;
    current.current = null;
    setState('idle');
    setLevel(0);
    if (message) setError(message);
  }, []);

  /** Ends the session and throws the recording away. */
  const discard = useCallback((session: Session) => {
    session.abort.abort();
    const recorder = session.recorder;
    if (recorder) {
      recorder.onstop = null;
      if (recorder.state !== 'inactive') recorder.stop();
    }
    end(session);
  }, [end]);

  const finish = useCallback((session: Session) => {
    if (session.stopping || !session.recorder) return;
    session.stopping = true;
    session.recorder.stop();
  }, []);

  const upload = useCallback(async (session: Session, chunks: Blob[]) => {
    const blob = new Blob(chunks, { type: session.recorder?.mimeType || chunks[0]?.type });
    release(session);
    if (current.current !== session) return;
    setLevel(0);
    if (!blob.size || session.peak < SILENCE_LEVEL) {
      end(session, NO_SPEECH_MESSAGE);
      return;
    }
    setState('transcribing');
    try {
      const { model, lang } = options.current;
      const { text } = await transcribe(blob, { model, lang }, session.abort.signal);
      if (current.current !== session) return;
      end(session, text.trim() ? null : 'The transcript is empty: no words were recognised.');
      if (text.trim()) options.current.onText(text.trim());
    } catch (e) {
      end(session, `Transcription failed: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, [end]);

  const start = useCallback(async (mode: TalkMode) => {
    if (current.current) return;
    if (window.isSecureContext === false) {
      setError('The microphone needs a secure page: open the app over https or on localhost.');
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
      setError('This browser cannot record audio.');
      return;
    }
    const session: Session = { mode, pressedAt: Date.now(), abort: new AbortController(), peak: 0 };
    current.current = session;
    setError(null);
    setState('recording');
    try {
      // Created within the user's gesture, or some browsers keep it suspended.
      const context = new AudioContext();
      session.context = context;
      context.resume().catch(() => {});
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true },
      });
      if (current.current !== session) {   // released or cancelled while waiting
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      session.stream = stream;
      const type = TYPES.find(t => MediaRecorder.isTypeSupported(t));
      const recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
      session.recorder = recorder;
      const chunks: Blob[] = [];
      recorder.ondataavailable = e => { if (e.data.size) chunks.push(e.data); };
      recorder.onstop = () => { void upload(session, chunks); };
      recorder.onerror = () => {
        recorder.onstop = null;
        end(session, 'Recording failed.');
      };
      const analyser = context.createAnalyser();
      context.createMediaStreamSource(stream).connect(analyser);
      recorder.start();

      // A timer, not requestAnimationFrame: that stops in a hidden tab, leaving the microphone open.
      const samples = new Float32Array(analyser.fftSize);
      const began = Date.now();
      let heardAt = 0;
      session.timer = window.setInterval(() => {
        analyser.getFloatTimeDomainData(samples);
        const rms = Math.sqrt(samples.reduce((sum, v) => sum + v * v, 0) / samples.length);
        const now = Date.now();
        const value = Math.min(1, rms * 4);
        session.peak = Math.max(session.peak, value);
        setLevel(value);
        if (value >= SILENCE_LEVEL) heardAt = now;
        const silent = mode === 'toggle'
          && (heardAt ? now - heardAt >= SILENCE_STOP_MS : now - began >= NO_SPEECH_STOP_MS);
        if (silent || now - began >= MAX_RECORD_MS) finish(session);
      }, METER_MS);
    } catch (e) {
      const name = (e as { name?: string }).name ?? '';
      end(session, MIC_ERRORS[name] ?? `The microphone could not start: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, [end, finish, upload]);

  const stop = useCallback(() => {
    const session = current.current;
    if (!session || session.stopping) return;
    const tap = session.mode === 'hold' && Date.now() - session.pressedAt < MIN_HOLD_MS;
    if (tap || !session.recorder) discard(session);
    else finish(session);
  }, [discard, finish]);

  const cancel = useCallback(() => {
    if (current.current) discard(current.current);
  }, [discard]);

  useEffect(() => cancel, [cancel]);

  /** Recording or transcribing, without waiting for a render. */
  const isActive = useCallback(() => current.current !== null, []);

  return { state, level, error, start, stop, cancel, isActive };
}
