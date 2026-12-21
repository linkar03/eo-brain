import { useState, useEffect, useMemo } from 'react';
import {
  Play,
  Square,
  Trash2,
  Eye,
  EyeOff,
  MapPin,
  Calendar,
  Layers,
  AlertTriangle,
  CheckCircle,
  Loader2,
  RefreshCw,
  Droplets,
  Leaf,
  Hexagon,
  X
} from 'lucide-react';
import type { BBox, JobStatusResponse, ResultLayer, StoredJob } from '../types';
import apiClient from '../api/client';
import { FIELD, FOCUS, GLASS } from '../lib/ui';
import { History } from './History';

interface AlgorithmInfo {
  description: string;
  output_type: 'continuous' | 'discrete';
  required_bands?: string[];
}

interface SidebarProps {
  open: boolean;
  onClose: () => void;
  onOpenJob: (job: StoredJob) => Promise<void> | void;
  /** Changes when a job completes, to reload the history. */
  historyKey: number;
  selectedBBox: BBox | null;
  onAnalyze: (algorithm: string, dateRange: { start: string; end: string }) => void;
  onClear: () => void;
  job: JobStatusResponse | null;
  isLoading: boolean;
  error: Error | null;
  resultLayers: ResultLayer[];
  onToggleLayer: (layerId: string) => void;
  onToggleVectorLayer: (layerId: string) => void;
  onRemoveLayer: (layerId: string) => void;
  onLayerOpacity: (layerId: string, opacity: number) => void;
  onRetry?: () => void;
  isPolling?: boolean;
  retryCount?: number;
}

const MAX_AREA_KM2 = 2500;

const ALGORITHM_CATEGORIES = {
  vegetation: ['ndvi', 'lisa'],
  water: ['ndwi', 'mndwi', 'flood'],
} as const;

type AlgorithmCategory = 'vegetation' | 'water' | 'other';

function estimateAreaKm2(bbox: BBox): number {
  const [west, south, east, north] = bbox;
  const latMid = (south + north) / 2;
  const widthKm = (east - west) * 111 * Math.cos((latMid * Math.PI) / 180);
  const heightKm = (north - south) * 111;
  return Math.abs(widthKm * heightKm);
}

function getDefaultDateRange() {
  const end = new Date();
  const start = new Date();
  start.setMonth(start.getMonth() - 1);

  return {
    start: start.toISOString().split('T')[0],
    end: end.toISOString().split('T')[0]
  };
}

function getAlgorithmCategory(algo: string): AlgorithmCategory {
  if (ALGORITHM_CATEGORIES.vegetation.includes(algo as typeof ALGORITHM_CATEGORIES.vegetation[number])) {
    return 'vegetation';
  }
  if (ALGORITHM_CATEGORIES.water.includes(algo as typeof ALGORITHM_CATEGORIES.water[number])) {
    return 'water';
  }
  return 'other';
}

/** Place and period of a layer; the time it was added when neither is known. */
function describeLayer({ location, startDate, endDate, createdAt }: ResultLayer): string {
  const period = startDate || endDate ? `${startDate ?? '?'} → ${endDate ?? '?'}` : '';
  return [location, period].filter(Boolean).join(' · ') || new Date(createdAt).toLocaleTimeString();
}

const TABS = [['analysis', 'Analisi & Layer'], ['history', 'Storico PostGIS']] as const;
type Tab = (typeof TABS)[number][0];

export function Sidebar({
  open,
  onClose,
  onOpenJob,
  historyKey,
  selectedBBox,
  onAnalyze,
  onClear,
  job,
  isLoading,
  error,
  resultLayers,
  onToggleLayer,
  onToggleVectorLayer,
  onRemoveLayer,
  onLayerOpacity,
  onRetry,
  isPolling,
  retryCount = 0
}: SidebarProps) {
  const [tab, setTab] = useState<Tab>('analysis');
  const [algorithm, setAlgorithm] = useState('ndvi');
  const [algorithms, setAlgorithms] = useState<Record<string, AlgorithmInfo>>({});
  const [dateRange, setDateRange] = useState(getDefaultDateRange);

  useEffect(() => {
    apiClient.getAlgorithms()
      .then(data => setAlgorithms(data as Record<string, AlgorithmInfo>))
      .catch(console.error);
  }, []);

  const selectedAlgoInfo = algorithms[algorithm];

  const areaInfo = useMemo(() => {
    if (!selectedBBox) return null;
    const area = estimateAreaKm2(selectedBBox);
    const isOverLimit = area > MAX_AREA_KM2;
    return { area, isOverLimit };
  }, [selectedBBox]);

  const handleSubmit = () => {
    if (!selectedBBox || areaInfo?.isOverLimit) return;
    onAnalyze(algorithm, {
      start: `${dateRange.start}T00:00:00Z`,
      end: `${dateRange.end}T23:59:59Z`
    });
  };

  const formatBBox = (bbox: BBox) => {
    return `${bbox[0].toFixed(4)}, ${bbox[1].toFixed(4)} → ${bbox[2].toFixed(4)}, ${bbox[3].toFixed(4)}`;
  };

  const canSubmit = selectedBBox && !isLoading && !areaInfo?.isOverLimit;

  // The legend describes the map: the topmost visible layer (the list is in drawing
  // order, first on top), and the form's choice only when nothing is shown.
  const shown = resultLayers.find(l => l.visible) ?? resultLayers.find(l => l.vectorVisible);
  const legendAlgorithm = shown?.algorithm ?? algorithm;

  const renderLegend = () => {
    const legendCategory = getAlgorithmCategory(legendAlgorithm);
    if (algorithms[legendAlgorithm]?.output_type === 'discrete') {
      if (legendCategory === 'water') {
        return (
          <>
            <h3 className="text-xs font-medium text-slate-200 mb-2 flex items-center gap-1">
              <Droplets className="w-3 h-3" />
              Legenda Flood
            </h3>
            <div className="grid grid-cols-3 gap-2 text-xs">
              <div className="flex items-center gap-1">
                <div className="w-3 h-3 rounded bg-blue-200" />
                <span>Watch</span>
              </div>
              <div className="flex items-center gap-1">
                <div className="w-3 h-3 rounded bg-blue-500" />
                <span>Suspect</span>
              </div>
              <div className="flex items-center gap-1">
                <div className="w-3 h-3 rounded bg-blue-900" />
                <span>Alert</span>
              </div>
            </div>
          </>
        );
      }
      // LISA severity legend
      return (
        <>
          <h3 className="text-xs font-medium text-slate-200 mb-2 flex items-center gap-1">
            <Leaf className="w-3 h-3" />
            Legenda Anomalie
          </h3>
          <div className="grid grid-cols-3 gap-2 text-xs">
            <div className="flex items-center gap-1">
              <div className="w-3 h-3 rounded bg-yellow-400" />
              <span>Watch</span>
            </div>
            <div className="flex items-center gap-1">
              <div className="w-3 h-3 rounded bg-orange-500" />
              <span>Suspect</span>
            </div>
            <div className="flex items-center gap-1">
              <div className="w-3 h-3 rounded bg-red-600" />
              <span>Alert</span>
            </div>
          </div>
        </>
      );
    }

    if (legendCategory === 'water') {
      return (
        <>
          <h3 className="text-xs font-medium text-slate-200 mb-2 flex items-center gap-1">
            <Droplets className="w-3 h-3" />
            Legenda {legendAlgorithm.toUpperCase()}
          </h3>
          <div className="flex items-center gap-1 text-xs">
            <div className="flex-1 h-3 rounded" style={{
              background: 'linear-gradient(to right, #8B5A2B, #D2B48C, #E0E0E0, #ADD8E6, #4169E1, #00008B)'
            }} />
          </div>
          <div className="flex justify-between text-xs text-slate-400 mt-1">
            <span>Secco</span>
            <span>Acqua</span>
          </div>
        </>
      );
    }

    // Vegetation and other continuous indices
    return (
      <>
        <h3 className="text-xs font-medium text-slate-200 mb-2 flex items-center gap-1">
          <Leaf className="w-3 h-3" />
          Legenda {legendAlgorithm.toUpperCase()}
        </h3>
        <div className="flex items-center gap-1 text-xs">
          <div className="flex-1 h-3 rounded" style={{
            background: 'linear-gradient(to right, #8B4513, #FFD700, #90EE90, #228B22, #006400)'
          }} />
        </div>
        <div className="flex justify-between text-xs text-slate-400 mt-1">
          <span>Basso</span>
          <span>Alto</span>
        </div>
      </>
    );
  };

  // Filter algorithms by category for rendering
  const vegetationAlgos = Object.entries(algorithms).filter(
    ([key]) => ALGORITHM_CATEGORIES.vegetation.includes(key as typeof ALGORITHM_CATEGORIES.vegetation[number])
  );
  const waterAlgos = Object.entries(algorithms).filter(
    ([key]) => ALGORITHM_CATEGORIES.water.includes(key as typeof ALGORITHM_CATEGORIES.water[number])
  );

  const onTabKey = (e: React.KeyboardEvent) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    const next = tab === 'analysis' ? 'history' : 'analysis';
    setTab(next);
    document.getElementById(`tab-${next}`)?.focus();
  };

  return (
    <aside
      aria-label="Layers and history"
      aria-hidden={!open}
      className={`eo-drawer left-0 z-30 flex w-full flex-col rounded-xl sm:left-2 sm:w-80 ${GLASS} motion-safe:transition-[transform,visibility] ${
        open ? 'visible translate-x-0' : 'invisible -translate-x-[110%]'
      }`}
    >
      <div className="flex items-center gap-1 border-b border-white/10 px-2 pt-2">
        <div role="tablist" aria-label="Layers and history" className="flex flex-1 gap-1">
          {TABS.map(([key, label]) => (
            <button
              key={key}
              id={`tab-${key}`}
              type="button"
              role="tab"
              aria-selected={tab === key}
              aria-controls="sidebar-panel"
              tabIndex={tab === key ? 0 : -1}
              onClick={() => setTab(key)}
              onKeyDown={onTabKey}
              className={`rounded-t border-b-2 border-transparent px-2 py-1.5 text-xs font-medium text-slate-300 aria-selected:border-cyan-400 aria-selected:text-white ${FOCUS}`}
            >
              {label}
            </button>
          ))}
        </div>
        <button type="button" onClick={onClose} aria-label="Close layers" className={`rounded p-1.5 hover:bg-white/10 ${FOCUS}`}>
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      <div id="sidebar-panel" role="tabpanel" aria-labelledby={`tab-${tab}`} className="min-h-0 flex-1 overflow-y-auto">
        {tab === 'history' ? (
          open && <History refreshKey={historyKey} onOpen={onOpenJob} />
        ) : (
          <>
            <div className="p-4 space-y-4 border-b border-white/10">
              <div>
                <label className="block text-xs font-medium text-slate-200 mb-1">
                  <MapPin className="inline w-3 h-3 mr-1" />
                  Area di Analisi
                </label>
                {selectedBBox ? (
                  <div className={`border rounded p-2 ${
                    areaInfo?.isOverLimit
                      ? 'bg-red-400/15 border-red-400/50'
                      : 'bg-cyan-400/10 border-cyan-300/30'
                  }`}>
                    <code className={`text-xs break-all ${
                      areaInfo?.isOverLimit ? 'text-red-200' : 'text-cyan-200'
                    }`}>
                      {formatBBox(selectedBBox)}
                    </code>
                    {areaInfo && (
                      <div className={`mt-1 text-xs ${
                        areaInfo.isOverLimit ? 'text-red-300 font-medium' : 'text-slate-400'
                      }`}>
                        {areaInfo.area.toFixed(0)} km²
                        {areaInfo.isOverLimit && ` (max: ${MAX_AREA_KM2} km²)`}
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="bg-white/5 border border-white/10 rounded p-2 text-center">
                    <span className="text-xs text-slate-400">
                      Disegna un rettangolo sulla mappa
                    </span>
                  </div>
                )}
              </div>

              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="block text-xs font-medium text-slate-200 mb-1">
                    <Calendar className="inline w-3 h-3 mr-1" />
                    Da
                  </label>
                  <input
                    type="date"
                    aria-label="Da"
                    value={dateRange.start}
                    onChange={(e) => setDateRange(prev => ({ ...prev, start: e.target.value }))}
                    className={`w-full ${FIELD}`}
                  />
                </div>
                <div>
                  <label className="block text-xs font-medium text-slate-200 mb-1">A</label>
                  <input
                    type="date"
                    aria-label="A"
                    value={dateRange.end}
                    onChange={(e) => setDateRange(prev => ({ ...prev, end: e.target.value }))}
                    className={`w-full ${FIELD}`}
                  />
                </div>
              </div>

              <div>
                <label className="block text-xs font-medium text-slate-200 mb-1">
                  <Layers className="inline w-3 h-3 mr-1" />
                  Algoritmo
                </label>
                <select
                  aria-label="Algoritmo"
                  value={algorithm}
                  onChange={(e) => setAlgorithm(e.target.value)}
                  className={`w-full ${FIELD}`}
                >
                  {vegetationAlgos.length > 0 && (
                    <optgroup label="Vegetazione">
                      {vegetationAlgos.map(([key, algo]) => (
                        <option key={key} value={key}>
                          {key.toUpperCase()} - {algo.description}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {waterAlgos.length > 0 && (
                    <optgroup label="Acqua / Alluvioni">
                      {waterAlgos.map(([key, algo]) => (
                        <option key={key} value={key}>
                          {key.toUpperCase()} - {algo.description}
                        </option>
                      ))}
                    </optgroup>
                  )}
                </select>
                {selectedAlgoInfo && (
                  <p className="text-xs text-slate-400 mt-1">
                    Output: {selectedAlgoInfo.output_type === 'continuous' ? 'Mappa continua' : 'Classi di severità'}
                    {selectedAlgoInfo.required_bands && (
                      <span className="ml-1 text-slate-400">
                        ({selectedAlgoInfo.required_bands.join(', ')})
                      </span>
                    )}
                  </p>
                )}
              </div>

              <div className="flex gap-2">
                <button
                  onClick={handleSubmit}
                  disabled={!canSubmit}
                  className="flex-1 flex items-center justify-center gap-2 px-4 py-2 bg-cyan-600 text-white rounded-lg hover:bg-cyan-500 disabled:bg-slate-700 disabled:text-slate-400 disabled:cursor-not-allowed transition-colors"
                >
                  {isLoading ? (
                    <Loader2 className="w-4 h-4 motion-safe:animate-spin" />
                  ) : (
                    <Play className="w-4 h-4" />
                  )}
                  Analizza
                </button>
                <button
                  onClick={onClear}
                  aria-label="Cancella area e risultato"
                  title="Cancella area e risultato"
                  className="px-3 py-2 border border-white/15 rounded-lg hover:bg-white/10 transition-colors"
                >
                  <Square className="w-4 h-4 text-slate-300" />
                </button>
              </div>
            </div>

            {job && (
              <div className="p-4 border-b border-white/10">
                <h3 className="text-xs font-medium text-slate-200 mb-2">Job Progress</h3>
                <div className="space-y-2">
                  <div className="flex items-center justify-between text-sm">
                    <span className={`font-medium ${
                      job.status === 'completed' ? 'text-emerald-300' :
                      job.status === 'failed' ? 'text-red-300' :
                      'text-cyan-300'
                    }`}>
                      {job.status === 'completed' ? 'Completato' :
                       job.status === 'failed' ? 'Fallito' :
                       `${job.progress}%`}
                    </span>
                  </div>
                  <div className="w-full bg-white/10 rounded-full h-2">
                    <div
                      className={`h-2 rounded-full motion-safe:transition-all motion-safe:duration-300 ${
                        job.status === 'completed' ? 'bg-green-500' :
                        job.status === 'failed' ? 'bg-red-500' :
                        'bg-cyan-400'
                      }`}
                      style={{ width: `${job.progress}%` }}
                    />
                  </div>
                  {job.message && (
                    <p className={`text-xs ${
                      job.status === 'failed' ? 'text-red-300' :
                      job.result?.coverage?.low_coverage ? 'text-amber-200' : 'text-slate-300'
                    }`}>
                      {job.message}
                    </p>
                  )}
                  {job.status === 'completed' && (
                    <div className="flex items-center gap-1 text-xs text-emerald-300">
                      <CheckCircle className="w-3 h-3" />
                      Analisi completata
                    </div>
                  )}
                </div>
              </div>
            )}

            {error && (
              <div className="p-4 border-b border-white/10 bg-red-400/15">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="w-4 h-4 text-red-300 flex-shrink-0 mt-0.5" />
                  <div className="flex-1">
                    <p className="text-sm text-red-200">{error.message}</p>
                    {retryCount > 0 && (
                      <p className="text-xs text-red-300 mt-1">
                        Retry attempts: {retryCount}
                      </p>
                    )}
                  </div>
                  {onRetry && (
                    <button
                      onClick={onRetry}
                      className="p-1 hover:bg-red-400/20 rounded"
                      title="Retry"
                      aria-label="Retry"
                    >
                      <RefreshCw className="w-4 h-4 text-red-300" />
                    </button>
                  )}
                </div>
              </div>
            )}

            {isPolling && !job && (
              <div className="p-4 border-b border-white/10 bg-cyan-400/10">
                <div className="flex items-center gap-2 text-xs text-cyan-300">
                  <Loader2 className="w-3 h-3 motion-safe:animate-spin" />
                  Reconnecting to server...
                </div>
              </div>
            )}

            <div className="p-4">
              <h3 className="text-xs font-medium text-slate-200 mb-2">
                Layer Risultati ({resultLayers.length})
              </h3>
              {resultLayers.length === 0 ? (
                <p className="text-xs text-slate-400 text-center py-4">
                  Nessun risultato ancora
                </p>
              ) : (
                <div className="space-y-2">
                  {resultLayers.map(layer => (
                    <div
                      key={layer.id}
                      className="p-2 bg-white/5 rounded border border-white/10 space-y-2"
                    >
                      <div className="flex items-center justify-between">
                        <div className="flex-1 min-w-0">
                          <p className="text-sm font-medium text-slate-100 truncate flex items-center gap-1">
                            {getAlgorithmCategory(layer.algorithm) === 'water' ? (
                              <Droplets className="w-3 h-3 text-blue-500" />
                            ) : (
                              <Leaf className="w-3 h-3 text-green-500" />
                            )}
                            {layer.algorithm.toUpperCase()}
                          </p>
                          <p className="truncate text-xs text-slate-400" title={describeLayer(layer)}>
                            {describeLayer(layer)}
                          </p>
                        </div>
                        <div className="flex items-center gap-1">
                          <button
                            onClick={() => onToggleLayer(layer.id)}
                            className="p-1 hover:bg-white/10 rounded"
                            title={layer.visible ? 'Nascondi raster' : 'Mostra raster'}
                            aria-label={layer.visible ? 'Nascondi raster' : 'Mostra raster'}
                            aria-pressed={layer.visible}
                          >
                            {layer.visible ? (
                              <Eye className="w-4 h-4 text-cyan-300" />
                            ) : (
                              <EyeOff className="w-4 h-4 text-slate-400" />
                            )}
                          </button>
                          {layer.vectorUrl && (
                            <button
                              onClick={() => onToggleVectorLayer(layer.id)}
                              className="p-1 hover:bg-white/10 rounded"
                              title={layer.vectorVisible ? 'Nascondi vettori' : 'Mostra vettori'}
                              aria-label={layer.vectorVisible ? 'Nascondi vettori' : 'Mostra vettori'}
                              aria-pressed={!!layer.vectorVisible}
                            >
                              <Hexagon className={`w-4 h-4 ${layer.vectorVisible ? 'text-purple-600' : 'text-slate-400'}`} />
                            </button>
                          )}
                          <button
                            onClick={() => onRemoveLayer(layer.id)}
                            className="p-1 hover:bg-red-400/20 rounded"
                            title="Rimuovi dalla mappa"
                            aria-label="Rimuovi dalla mappa"
                          >
                            <Trash2 className="w-4 h-4 text-red-300" />
                          </button>
                        </div>
                      </div>
                      {layer.visible && (
                        <div className="flex items-center gap-2">
                          <span className="text-xs text-slate-400 w-12">Opacità</span>
                          <input
                            type="range"
                            aria-label={`Opacità ${layer.algorithm.toUpperCase()}`}
                            min="0"
                            max="100"
                            value={(layer.opacity ?? 0.8) * 100}
                            onChange={(e) => onLayerOpacity(layer.id, Number(e.target.value) / 100)}
                            className="flex-1 h-1 bg-slate-600 rounded-lg appearance-none cursor-pointer"
                          />
                          <span className="text-xs text-slate-400 w-8">
                            {Math.round((layer.opacity ?? 0.8) * 100)}%
                          </span>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="p-4 border-t border-white/10">
              {renderLegend()}
            </div>
          </>
        )}
      </div>
    </aside>
  );
}

export default Sidebar;