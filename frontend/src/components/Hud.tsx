import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Layers, MessageSquare, MousePointer, Settings as Gear, Square, Trash2, Volume2, VolumeX } from 'lucide-react';
import type { Settings } from '../hooks/useSettings';
import { FOCUS, GLASS } from '../lib/ui';
import type { BaseLayer, StatusResponse } from '../types';
import { SettingsPopover, serviceStates } from './SettingsPopover';

const BASEMAPS: [BaseLayer, string][] = [['osm', 'OSM'], ['esri', 'Esri Satellite']];

function IconButton({ label, children, ...props }: {
  label: string;
  children: ReactNode;
  onClick: () => void;
  'aria-pressed'?: boolean;
  'aria-expanded'?: boolean;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      className={`pointer-events-auto relative grid h-9 w-9 place-items-center rounded-full hover:border-cyan-300 aria-pressed:text-cyan-300 aria-expanded:text-cyan-300 ${GLASS} ${FOCUS}`}
      {...props}
    >
      {children}
    </button>
  );
}

interface HudProps {
  baseLayer: BaseLayer;
  onBaseLayer: (layer: BaseLayer) => void;
  drawing: boolean;
  hasSelection: boolean;
  onDraw: () => void;
  onCancelDraw: () => void;
  onClearSelection: () => void;
  muted: boolean;
  onMute: () => void;
  chatOpen: boolean;
  onChat: () => void;
  layersOpen: boolean;
  onLayers: () => void;
  status: StatusResponse | null | undefined;
  settings: Settings;
  onSettings: (patch: Partial<Settings>) => void;
}

/** The top bar floating over the map. */
export function Hud(props: HudProps) {
  const { drawing, muted, status } = props;
  const [settingsOpen, setSettingsOpen] = useState(false);
  const menu = useRef<HTMLDivElement>(null);
  const down = serviceStates(status).some(([, state]) => state === 'down');

  useEffect(() => {
    if (!settingsOpen) return;
    const close = (e: Event) => {
      if (e instanceof KeyboardEvent ? e.key === 'Escape' : !menu.current?.contains(e.target as Node)) {
        setSettingsOpen(false);
      }
    };
    window.addEventListener('keydown', close);
    window.addEventListener('pointerdown', close);
    return () => {
      window.removeEventListener('keydown', close);
      window.removeEventListener('pointerdown', close);
    };
  }, [settingsOpen]);

  const tool = `pointer-events-auto grid h-9 w-9 place-items-center hover:bg-white/10 ${FOCUS}`;

  return (
    <header className="pointer-events-none absolute inset-x-2 top-2 z-40 flex items-start justify-between gap-2">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <h1 className={`pointer-events-auto flex h-9 items-center rounded-lg px-3 text-sm font-bold tracking-widest text-cyan-200 ${GLASS}`}>
          EO BRAIN
        </h1>
        <div role="group" aria-label="Basemap" className={`pointer-events-auto flex h-9 items-center gap-1 rounded-lg px-1 ${GLASS}`}>
          {BASEMAPS.map(([key, label]) => (
            <button
              key={key}
              type="button"
              aria-pressed={props.baseLayer === key}
              onClick={() => props.onBaseLayer(key)}
              className={`whitespace-nowrap rounded px-2 py-1 text-xs font-medium aria-pressed:bg-cyan-700 aria-pressed:text-white ${FOCUS}`}
            >
              {label}
            </button>
          ))}
        </div>
        <div className={`flex overflow-hidden rounded-lg ${GLASS}`}>
          <button
            type="button"
            aria-label={drawing ? 'Cancel drawing' : 'Draw area'}
            title={drawing ? 'Cancel drawing' : 'Draw area'}
            aria-pressed={drawing}
            onClick={drawing ? props.onCancelDraw : props.onDraw}
            className={`${tool} aria-pressed:bg-cyan-700`}
          >
            {drawing ? <MousePointer className="h-4 w-4" aria-hidden="true" /> : <Square className="h-4 w-4" aria-hidden="true" />}
          </button>
          {props.hasSelection && (
            <button type="button" aria-label="Clear selection" title="Clear selection" onClick={props.onClearSelection} className={tool}>
              <Trash2 className="h-4 w-4" aria-hidden="true" />
            </button>
          )}
        </div>
        {drawing && (
          <p className={`rounded-lg px-3 py-2 text-xs ${GLASS}`}>
            Click on the map to draw the analysis area. Double-click to finish.
          </p>
        )}
      </div>

      <div ref={menu} className="relative flex shrink-0 gap-1.5">
        <IconButton label="Mute voice (M)" aria-pressed={muted} onClick={props.onMute}>
          {muted ? <VolumeX className="h-4 w-4" aria-hidden="true" /> : <Volume2 className="h-4 w-4" aria-hidden="true" />}
        </IconButton>
        <IconButton label="Chat (C)" aria-expanded={props.chatOpen} onClick={props.onChat}>
          <MessageSquare className="h-4 w-4" aria-hidden="true" />
        </IconButton>
        <IconButton label="Layers and history (L)" aria-expanded={props.layersOpen} onClick={props.onLayers}>
          <Layers className="h-4 w-4" aria-hidden="true" />
        </IconButton>
        <IconButton
          label={down ? 'Settings: a service is down' : 'Settings'}
          aria-expanded={settingsOpen}
          onClick={() => setSettingsOpen(open => !open)}
        >
          <Gear className="h-4 w-4" aria-hidden="true" />
          {down && <span data-down-dot className="absolute right-0.5 top-0.5 h-2.5 w-2.5 rounded-full bg-red-500" />}
        </IconButton>
        {settingsOpen && <SettingsPopover status={status} settings={props.settings} onChange={props.onSettings} />}
      </div>
    </header>
  );
}
