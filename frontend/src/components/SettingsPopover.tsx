import { AlertTriangle, CheckCircle, HelpCircle, MinusCircle } from 'lucide-react';
import { VOICES, type Settings, type Voice } from '../hooks/useSettings';
import { FIELD, FOCUS, GLASS } from '../lib/ui';
import type { ServiceState, StatusResponse, SttLang } from '../types';

type Shown = ServiceState | 'unknown';

const STATES: Record<Shown, { label: string; color: string; Icon: typeof CheckCircle }> = {
  ok: { label: 'ok', color: 'text-emerald-300', Icon: CheckCircle },
  down: { label: 'down', color: 'text-red-300', Icon: AlertTriangle },
  not_configured: { label: 'not configured', color: 'text-slate-400', Icon: MinusCircle },
  unknown: { label: 'unknown', color: 'text-slate-400', Icon: HelpCircle },
};

export function serviceStates(status: StatusResponse | null | undefined): [string, Shown][] {
  const voice = (available?: boolean): Shown =>
    available === undefined ? 'unknown' : available ? 'ok' : 'not_configured';
  return [
    ['API', status ? status.api : status === null ? 'down' : 'unknown'],
    ['PostGIS', status?.database ?? 'unknown'],
    ['Agent', status?.agent ?? 'unknown'],
    ['Data Agent', status?.data_agent ?? 'unknown'],
    ['MCP Toolbox', status?.mcp_toolbox ?? 'unknown'],
    ['STT', voice(status?.stt_available)],
    ['TTS', voice(status?.tts_available)],
  ];
}

export function SettingsPopover({ status, settings, onChange }: {
  status: StatusResponse | null | undefined;
  settings: Settings;
  onChange: (patch: Partial<Settings>) => void;
}) {
  const models = status?.stt_models ?? [];
  return (
    <div
      role="dialog"
      aria-label="Settings"
      className={`absolute right-0 top-11 z-50 max-h-[65vh] w-72 space-y-3 overflow-y-auto rounded-xl p-3 text-xs ${GLASS}`}
    >
      <ul aria-label="Service status" className="space-y-1">
        {serviceStates(status).map(([name, state]) => {
          const { label, color, Icon } = STATES[state];
          return (
            <li key={name} data-service={name} className="flex items-center justify-between">
              <span>{name}</span>
              <span className={`flex items-center gap-1 ${color}`}>
                <Icon className="h-3.5 w-3.5" aria-hidden="true" />
                {label}
              </span>
            </li>
          );
        })}
      </ul>

      <label className="flex items-center justify-between gap-2">
        Voice
        <select
          aria-label="Voice"
          className={FIELD}
          value={settings.muted ? 'muted' : settings.voice}
          onChange={e => onChange(e.target.value === 'muted'
            ? { muted: true }
            : { muted: false, voice: e.target.value as Voice })}
        >
          {VOICES.map(voice => <option key={voice} value={voice}>{voice}</option>)}
          <option value="muted">Muted</option>
        </select>
      </label>

      <label className="flex items-center justify-between gap-2">
        STT model
        <select
          aria-label="STT model"
          className={`min-w-0 max-w-[11rem] ${FIELD}`}
          value={models.includes(settings.sttModel) ? settings.sttModel : ''}
          onChange={e => onChange({ sttModel: e.target.value })}
        >
          <option value="">Auto</option>
          {models.map(model => <option key={model} value={model}>{model}</option>)}
        </select>
      </label>

      <label className="flex items-center justify-between gap-2">
        STT language
        <select
          aria-label="STT language"
          className={FIELD}
          value={settings.sttLang}
          onChange={e => onChange({ sttLang: e.target.value as SttLang })}
        >
          <option value="auto">Auto</option>
          <option value="it">IT</option>
          <option value="en">EN</option>
        </select>
      </label>

      <button
        type="button"
        role="switch"
        aria-checked={settings.autoSend}
        onClick={() => onChange({ autoSend: !settings.autoSend })}
        className={`flex w-full items-center justify-between rounded py-1 ${FOCUS}`}
      >
        <span>Auto-send voice</span>
        <span className={`rounded-full px-2 py-0.5 font-medium ${settings.autoSend ? 'bg-cyan-600 text-white' : 'bg-slate-700'}`}>
          {settings.autoSend ? 'On' : 'Off'}
        </span>
      </button>

      {!!status?.skills.length && (
        <div>
          <h3 className="mb-1 font-semibold uppercase text-slate-400">Skills</h3>
          <ul className="space-y-1">
            {status.skills.map(skill => (
              <li key={skill.name}>
                <span className="font-mono text-cyan-200">{skill.name}</span>
                <p className="text-slate-400">{skill.description}</p>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
