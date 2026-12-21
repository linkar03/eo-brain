import { useCallback, useState } from 'react';
import type { SttLang } from '../types';

export const SETTINGS_KEY = 'eo-brain.settings';
export const VOICES = ['Charon', 'Aoede'] as const;
export type Voice = (typeof VOICES)[number];

export interface Settings {
  muted: boolean;
  voice: Voice;
  /** '' lets the server choose. */
  sttModel: string;
  sttLang: SttLang;
  autoSend: boolean;
}

export const DEFAULT_SETTINGS: Settings = {
  muted: false, voice: 'Charon', sttModel: '', sttLang: 'auto', autoSend: true,
};

/** Stored values that are not understood are ignored, one by one. */
function load(): Settings {
  const settings = { ...DEFAULT_SETTINGS };
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(SETTINGS_KEY) ?? '{}');
    if (!raw || typeof raw !== 'object') return settings;
    const stored = raw as Record<string, unknown>;
    if (typeof stored.muted === 'boolean') settings.muted = stored.muted;
    if (VOICES.includes(stored.voice as Voice)) settings.voice = stored.voice as Voice;
    if (typeof stored.sttModel === 'string') settings.sttModel = stored.sttModel;
    if (['auto', 'it', 'en'].includes(stored.sttLang as string)) settings.sttLang = stored.sttLang as SttLang;
    if (typeof stored.autoSend === 'boolean') settings.autoSend = stored.autoSend;
  } catch {
    // storage blocked or corrupt
  }
  return settings;
}

export function useSettings() {
  const [settings, setSettings] = useState(load);
  const update = useCallback((patch: Partial<Settings>) => {
    setSettings(previous => {
      const next = { ...previous, ...patch };
      try {
        localStorage.setItem(SETTINGS_KEY, JSON.stringify(next));
      } catch {
        // kept for this visit only
      }
      return next;
    });
  }, []);
  return [settings, update] as const;
}
