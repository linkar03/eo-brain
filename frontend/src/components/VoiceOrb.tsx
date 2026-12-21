import { useEffect, useState } from 'react';
import { Mic, Square } from 'lucide-react';
import type { VoiceState } from '../hooks/useSmartVoice';
import { stripMarkdown } from '../lib/speech';
import { FOCUS, GLASS } from '../lib/ui';
import type { Clarify, Lang } from '../types';
import { ClarifyButtons } from './ClarifyButtons';

export const FADE_MS = 4000;
export const HINT = 'Hold Space to talk · Enter toggle · C chat · L layers';

/** Visible while `hold`, then for FADE_MS after the last change. */
function useFade(text: string, hold = false) {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    setVisible(!!text);
    if (!text || hold) return;
    const timer = window.setTimeout(() => setVisible(false), FADE_MS);
    return () => clearTimeout(timer);
  }, [text, hold]);
  return visible;
}

interface VoiceOrbProps {
  state: VoiceState;
  level: number;
  speaking: boolean;
  speechLevel: number;
  busy: boolean;
  activity?: string;
  caption: string;
  error?: string | null;
  /** Why speech input cannot be used; the orb is then disabled. */
  unavailable?: string | null;
  hint: boolean;
  clarify?: Clarify;
  lang: Lang;
  onToggle: () => void;
  onChoose: (text: string) => void;
}

/** Floating microphone: red while recording, cyan while working, emerald while speaking. */
export function VoiceOrb({
  state, level, speaking, speechLevel, busy, activity, caption, error, unavailable, hint,
  clarify, lang, onToggle, onChoose,
}: VoiceOrbProps) {
  const recording = state === 'recording';
  const working = state === 'transcribing' || (busy && !recording);
  const phase = recording ? 'recording' : working ? 'working' : speaking ? 'speaking' : 'idle';
  const value = recording ? level : speaking ? speechLevel : 0;
  const rgb = recording ? '248,113,113' : phase === 'speaking' ? '52,211,153' : '34,211,238';
  const subtitle = stripMarkdown(caption);
  const showSubtitle = useFade(subtitle, speaking);
  const showError = useFade(error ?? '');
  const label = recording ? 'Stop recording' : state === 'transcribing' ? 'Cancel transcription' : 'Talk';

  return (
    <div className="eo-orb pointer-events-none absolute left-1/2 z-20 flex w-max max-w-[calc(100%-1rem)] -translate-x-1/2 flex-col items-center gap-2">
      {clarify && <div className="pointer-events-auto"><ClarifyButtons clarify={clarify} lang={lang} onChoose={onChoose} /></div>}
      {showSubtitle && (
        <p data-subtitle className={`line-clamp-2 max-w-[min(60ch,100%)] rounded-lg px-3 py-1 text-center text-sm ${GLASS}`}>{subtitle}</p>
      )}
      <div role="status" className="flex flex-col items-center gap-1 text-center text-xs">
        {activity && <p className={`rounded px-2 py-0.5 ${GLASS}`}>{activity}</p>}
        {state !== 'idle' && <p className={`rounded px-2 py-0.5 ${GLASS}`}>{recording ? 'Listening...' : 'Transcribing...'}</p>}
        {showError && <p className="rounded bg-red-950/90 px-2 py-0.5 text-red-200">{error}</p>}
        {unavailable && <p className="rounded bg-slate-900/90 px-2 py-0.5 text-amber-200">{unavailable}</p>}
      </div>
      {hint && phase === 'idle' && <p data-hint className={`rounded px-2 py-0.5 text-center text-xs text-cyan-100 ${GLASS}`}>{HINT}</p>}
      <button
        type="button"
        data-phase={phase}
        aria-label={label}
        aria-pressed={recording}
        title={unavailable ?? 'Talk (hold Space, or Enter)'}
        disabled={!!unavailable && state === 'idle'}
        onClick={onToggle}
        className={`pointer-events-auto relative grid h-14 w-14 place-items-center rounded-full border bg-slate-900/85 backdrop-blur disabled:cursor-not-allowed disabled:opacity-50 motion-safe:transition-transform ${FOCUS}`}
        style={{
          transform: `scale(${1 + value * 0.4})`,
          boxShadow: `0 0 ${14 + value * 40}px ${value * 10}px rgba(${rgb},${0.25 + value * 0.5})`,
          borderColor: `rgba(${rgb},0.7)`,
        }}
      >
        {working && (
          <svg viewBox="0 0 56 56" aria-hidden="true" className="absolute -inset-1 h-16 w-16 text-cyan-300 motion-safe:animate-spin">
            <circle cx="28" cy="28" r="26" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeDasharray="40 124" />
          </svg>
        )}
        {recording
          ? <Square className="h-5 w-5 text-red-300" fill="currentColor" aria-hidden="true" />
          : <Mic className={`h-5 w-5 ${phase === 'speaking' ? 'text-emerald-300' : 'text-cyan-300'}`} aria-hidden="true" />}
      </button>
    </div>
  );
}
