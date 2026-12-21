import { useCallback, useEffect, useRef, useState, type CSSProperties } from 'react';
import Map, { type MapHandle } from './components/Map';
import Sidebar from './components/Sidebar';
import { AgentChat } from './components/AgentChat';
import { Hud } from './components/Hud';
import { JobLink } from './components/JobLink';
import { VoiceOrb } from './components/VoiceOrb';
import { useAgentChat, type ChatMessage } from './hooks/useAgentChat';
import { useJob } from './hooks/useJob';
import { useSettings } from './hooks/useSettings';
import { useShortcuts } from './hooks/useShortcuts';
import { useSmartVoice, type TalkMode } from './hooks/useSmartVoice';
import { useStatus } from './hooks/useStatus';
import { useVoiceOutput } from './hooks/useVoiceOutput';
import { getJob } from './api/client';
import { speakable, uiLang } from './lib/speech';
import type {
  BaseLayer, BBox, JobResult, JobStatusResponse, LoadLayer, ResultLayer, StoredJob,
} from './types';

/** Below this width only one drawer is open at a time. */
export const WIDE_PX = 1024;
const HINT_KEY = 'eo-brain.hint-seen';
const NO_BBOX: BBox = [0, 0, 0, 0];

const isZero = (bbox: BBox) => bbox.every(v => v === 0);

function hintSeen(): boolean {
  try {
    return localStorage.getItem(HINT_KEY) === '1';
  } catch {
    return false;
  }
}

interface Place {
  location?: string | null;
  startDate?: string | null;
  endDate?: string | null;
}

/** Place and period of a layer, leaving out what is not known. */
function about({ location, startDate, endDate }: Place) {
  return {
    ...(location && { location }),
    ...(startDate && { startDate: startDate.slice(0, 10) }),
    ...(endDate && { endDate: endDate.slice(0, 10) }),
  };
}

function layerOf(
  id: string,
  fields: Place & {
    tileUrl: string; vectorUrl?: string | null; bbox?: BBox | null; algorithm?: string | null; createdAt?: string | null;
  },
): ResultLayer {
  return {
    id,
    tileUrl: fields.tileUrl,
    vectorUrl: fields.vectorUrl || undefined,
    bbox: fields.bbox || NO_BBOX,
    algorithm: fields.algorithm || 'analysis',
    createdAt: fields.createdAt || new Date().toISOString(),
    ...about(fields),
    visible: true,
    opacity: 0.8,
    vectorVisible: false,
  };
}

/** Full-screen map with the HUD, the two drawers and the voice orb over it. */
function App() {
  const [selectedBBox, setSelectedBBox] = useState<BBox | null>(null);
  const [resultLayers, setResultLayers] = useState<ResultLayer[]>([]);
  const [flyToBBox, setFlyToBBox] = useState<BBox | null>(null);
  const [historyKey, setHistoryKey] = useState(0);
  const [chatOpen, setChatOpen] = useState(false);
  const [layersOpen, setLayersOpen] = useState(false);
  const [width, setWidth] = useState(window.innerWidth);
  const [baseLayer, setBaseLayer] = useState<BaseLayer>('osm');
  const [drawState, setDrawState] = useState({ drawing: false, hasSelection: false });
  const [attribution, setAttribution] = useState(48);
  const [draft, setDraft] = useState('');
  const dictated = useRef<string | null>(null);   // the draft as transcribed, until edited
  const [caption, setCaption] = useState('');
  const [hint, setHint] = useState(() => !hintSeen());
  const mapRef = useRef<MapHandle>(null);

  const [settings, updateSettings] = useSettings();
  const status = useStatus();
  const tts = useVoiceOutput();
  const lang = uiLang(settings.sttLang);

  // --- Layers ---
  const addLayer = useCallback((layer: ResultLayer) => {
    setResultLayers(previous =>
      previous.some(l => l.id === layer.id) ? previous : [layer, ...previous]);
  }, []);

  // A job's result carries neither place nor period: the period is known for a manual request.
  const addJobLayer = useCallback((
    jobId: string,
    result: JobResult | null | undefined,
    extra: Partial<JobStatusResponse> & Place = {},
  ) => {
    const tileUrl = extra.tile_url || result?.tile_url;
    if (!tileUrl) {
      console.warn(`Job ${jobId} completed without a tile URL`);
      return;
    }
    addLayer(layerOf(jobId, {
      tileUrl,
      vectorUrl: extra.vector_url || result?.vector_url,
      bbox: result?.bbox,
      algorithm: result?.metadata?.algorithm,
      createdAt: extra.completed_at,
      startDate: extra.startDate,
      endDate: extra.endDate,
    }));
  }, [addLayer]);

  const onJobCompleted = useCallback((jobId: string, result: JobResult | null) => {
    addJobLayer(jobId, result);
    setHistoryKey(key => key + 1);
  }, [addJobLayer]);

  const onStoredLayer = useCallback((load: LoadLayer, bbox: BBox | null) => {
    addLayer(layerOf(load.job_id, {
      tileUrl: load.tile_url, vectorUrl: load.vector_url, bbox, algorithm: load.algorithm,
      location: load.location,
    }));
  }, [addLayer]);

  const flyTo = useCallback((bbox: BBox) => setFlyToBBox([...bbox]), []);

  const openStoredJob = useCallback(async (stored: StoredJob) => {
    const known = { location: stored.location, startDate: stored.start_date, endDate: stored.end_date };
    const mounted = resultLayers.find(l => l.id === stored.job_id);
    if (mounted) {
      setResultLayers(previous => previous.map(l => (l.id === stored.job_id ? { ...l, ...about(known) } : l)));
      flyTo(mounted.bbox);
      return;
    }
    const job = await getJob(stored.job_id);
    const bbox = job.result?.bbox ?? stored.bbox;
    const tileUrl = job.tile_url || job.result?.tile_url;
    if (!tileUrl) throw new Error('the analysis has no map layer');
    addLayer(layerOf(stored.job_id, {
      tileUrl,
      vectorUrl: job.vector_url || job.result?.vector_url,
      bbox,
      algorithm: stored.algorithm,
      createdAt: job.completed_at,
      ...known,
    }));
    if (bbox) flyTo(bbox);
  }, [resultLayers, addLayer, flyTo]);

  // Removing a layer only takes it off the map: the stored analysis stays in the history.
  const removeLayer = useCallback((id: string) => {
    setResultLayers(previous => previous.filter(l => l.id !== id));
  }, []);
  const changeLayer = useCallback((id: string, change: (l: ResultLayer) => Partial<ResultLayer>) => {
    setResultLayers(previous => previous.map(l => (l.id === id ? { ...l, ...change(l) } : l)));
  }, []);

  // --- Manual analysis ---
  const requested = useRef<{ jobId: string; startDate: string; endDate: string }>();
  const { job, isLoading, error, isPolling, retryCount, submitAnalysis, reset, retry } = useJob({
    onComplete: useCallback((done: JobStatusResponse) => {
      const period = requested.current?.jobId === done.job_id ? requested.current : undefined;
      addJobLayer(done.job_id, done.result, { ...done, ...period });
      setHistoryKey(key => key + 1);
    }, [addJobLayer]),
    onError: useCallback((e: Error) => console.warn('Job failed:', e.message), []),
  });

  const analyze = useCallback(async (algorithm: string, range: { start: string; end: string }) => {
    if (!selectedBBox) return;
    try {
      const jobId = await submitAnalysis(selectedBBox, range, algorithm);
      requested.current = { jobId, startDate: range.start, endDate: range.end };
    } catch {
      // shown by the sidebar
    }
  }, [selectedBBox, submitAnalysis]);

  const clearAnalysis = useCallback(() => {
    setSelectedBBox(null);
    reset();
  }, [reset]);

  const onBBoxSelected = useCallback((bbox: BBox) => {
    setSelectedBBox(isZero(bbox) ? null : bbox);
  }, []);

  // --- Drawers ---
  const wide = width >= WIDE_PX;
  const showChat = useCallback((open: boolean) => {
    setChatOpen(open);
    if (open && window.innerWidth < WIDE_PX) setLayersOpen(false);
  }, []);
  const showLayers = useCallback((open: boolean) => {
    setLayersOpen(open);
    if (open && window.innerWidth < WIDE_PX) setChatOpen(false);
  }, []);

  useEffect(() => {
    const onResize = () => {
      setWidth(window.innerWidth);
      if (window.innerWidth < WIDE_PX) setLayersOpen(open => open && !chatOpen);
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [chatOpen]);

  // --- Chat and voice ---
  const recording = useRef<() => boolean>(() => false);

  const say = useCallback((text: string) => {
    setCaption(text);
    void tts.speak(text, settings.voice);
  }, [tts.speak, settings.voice]);

  const chat = useAgentChat({
    onLayer: onStoredLayer,
    onJobCompleted,
    onFlyTo: flyTo,
    onSpeak: say,
    onReply: setCaption,
    voiceOn: !settings.muted && status?.tts_available !== false,
    isListening: () => recording.current(),
    isSpeaking: tts.isBusy,
    lang,
  });

  const voice = useSmartVoice({
    // A stored model the server no longer offers would be refused.
    model: status?.stt_models.includes(settings.sttModel) ? settings.sttModel : undefined,
    lang: settings.sttLang,
    onText: text => {
      if (settings.autoSend && chat.send(text, { spoken: true })) return;
      // Kept in the box: auto-send is off, or a reply is still on its way.
      // Dictated until edited, also after typed words: the new part was not read back yet.
      const next = draft.trim() ? `${draft.trim()} ${text}` : text;
      dictated.current = next;
      setDraft(next);
      showChat(true);
    },
  });
  recording.current = voice.isActive;

  const unavailable = status === null ? 'Speech input is unavailable: the API does not answer.'
    : status && !status.stt_available ? 'Speech input is not configured on this server.'
    : null;

  const dismissHint = useCallback(() => {
    setHint(false);
    try {
      localStorage.setItem(HINT_KEY, '1');
    } catch {
      // shown again next visit
    }
  }, []);

  const talk = (mode: TalkMode) => {
    if (unavailable || voice.state !== 'idle') return false;
    tts.stop();          // barge-in
    tts.unlock();
    setCaption('');
    dismissHint();
    void voice.start(mode);
    return true;
  };

  const sendDraft = () => {
    if (!chat.send(draft, { spoken: draft === dictated.current })) return;
    setDraft('');
    dictated.current = null;
  };

  const sendTyped = (text: string) => { chat.send(text); };

  const listen = (message: ChatMessage) => {
    tts.unlock();
    say(message.spokenText || speakable(message.text));
  };

  const toggleMute = () => {
    if (!settings.muted) tts.stop();
    updateSettings({ muted: !settings.muted });
  };

  const holding = useRef(false);
  useShortcuts({
    onPushStart: () => { holding.current = talk('hold'); },
    onPushEnd: () => {
      if (holding.current) voice.stop();
      holding.current = false;
    },
    onEnter: () => {
      if (voice.state === 'recording') voice.stop();
      else if (voice.state === 'idle' && !settings.autoSend && draft.trim()) sendDraft();
      else talk('toggle');
    },
    onEscape: () => {
      if (voice.state !== 'idle') voice.cancel();
      else tts.stop();
    },
    onMute: toggleMute,
    onChat: () => showChat(!chatOpen),
    onLayers: () => showLayers(!layersOpen),
  });

  const rightInset = wide && chatOpen ? 408 : 0;
  const orbCovered = !wide && (chatOpen || layersOpen);   // the drawer ends just above the button
  const padding = wide
    ? { top: 80, bottom: 110, left: layersOpen ? 368 : 60, right: chatOpen ? 448 : 60 }
    : { top: 120, bottom: 120, left: 30, right: 30 };

  return (
    <div
      className="relative h-[100dvh] w-screen overflow-hidden bg-slate-950"
      style={{ '--eo-attribution': `${attribution}px`, '--eo-right-inset': `${rightInset}px` } as CSSProperties}
    >
      <Map
        ref={mapRef}
        center={[12.49, 41.89]}
        zoom={6}
        onBBoxSelected={onBBoxSelected}
        resultLayers={resultLayers}
        selectedBBox={selectedBBox}
        flyToBBox={flyToBBox}
        baseLayer={baseLayer}
        padding={padding}
        onDrawState={setDrawState}
        onAttributionHeight={setAttribution}
      />

      <Hud
        baseLayer={baseLayer}
        onBaseLayer={setBaseLayer}
        drawing={drawState.drawing}
        hasSelection={drawState.hasSelection}
        onDraw={() => mapRef.current?.startDrawing()}
        onCancelDraw={() => mapRef.current?.cancelDrawing()}
        onClearSelection={() => mapRef.current?.clearSelection()}
        muted={settings.muted}
        onMute={toggleMute}
        chatOpen={chatOpen}
        onChat={() => showChat(!chatOpen)}
        layersOpen={layersOpen}
        onLayers={() => showLayers(!layersOpen)}
        status={status}
        settings={settings}
        onSettings={patch => {
          if (patch.muted) tts.stop();
          updateSettings(patch);
        }}
      />

      <Sidebar
        open={layersOpen}
        onClose={() => setLayersOpen(false)}
        onOpenJob={openStoredJob}
        historyKey={historyKey}
        selectedBBox={selectedBBox}
        onAnalyze={analyze}
        onClear={clearAnalysis}
        job={job}
        isLoading={isLoading}
        error={error}
        isPolling={isPolling}
        retryCount={retryCount}
        onRetry={retry}
        resultLayers={resultLayers}
        onToggleLayer={id => changeLayer(id, l => ({ visible: !l.visible }))}
        onToggleVectorLayer={id => changeLayer(id, l => ({ vectorVisible: !l.vectorVisible }))}
        onRemoveLayer={removeLayer}
        onLayerOpacity={(id, opacity) => changeLayer(id, () => ({ opacity }))}
      />

      <AgentChat
        open={chatOpen}
        onClose={() => setChatOpen(false)}
        messages={chat.messages}
        busy={chat.busy}
        lang={lang}
        draft={draft}
        onDraftChange={setDraft}
        onSendDraft={sendDraft}
        onSend={sendTyped}
        onListen={listen}
      />

      <VoiceOrb
        state={voice.state}
        level={voice.level}
        speaking={tts.speaking}
        speechLevel={tts.level}
        busy={chat.busy}
        activity={chat.activity}
        caption={orbCovered ? '' : caption}
        error={voice.error ?? tts.error}
        unavailable={unavailable}
        hint={hint && !orbCovered}
        clarify={orbCovered ? undefined : chat.clarify}
        lang={lang}
        onToggle={() => {
          if (voice.state === 'recording') voice.stop();
          else if (voice.state === 'transcribing') voice.cancel();
          else talk('toggle');
        }}
        onChoose={sendTyped}
      />

      {/* ?job=<id>: a job an external agent launched (the view_url of the MCP endpoint) */}
      <JobLink onJobCompleted={onJobCompleted} onFlyTo={flyTo} />
    </div>
  );
}

export default App;
