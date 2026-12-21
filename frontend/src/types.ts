// Types for EO Brain Dashboard - synced with backend Pydantic models

export type BBox = [number, number, number, number]; // [west, south, east, north]

export type JobStatus = 'pending' | 'processing' | 'completed' | 'failed';

export interface AnalysisRequest {
  bbox: BBox;
  start_date: string;
  end_date: string;
  algorithm: string;
  provider?: string;
  resolution_m?: number;
  apply_cloud_mask?: boolean;
  params?: Record<string, unknown>;
}

export interface JobResponse {
  job_id: string;
  status: JobStatus;
  message: string;
}

export interface VectorStats {
  feature_count: number;
  total_area_m2: number;
  by_severity: Record<number, number>;
  error?: string;
}

/** result.coverage of a completed job (backend: eo_brain/core/coverage.py). */
export interface JobCoverage {
  coverage_pct: number;
  low_coverage: boolean;
  low_coverage_below_pct: number;
  uncovered_masked_pct: number;
  uncovered_no_data_pct: number;
  scenes_found: number | null;
  scenes_used: number | null;
  acquisition_days_with_data: number;
  first_date_with_data: string | null;
  last_date_with_data: string | null;
  [key: string]: unknown;
}

export interface JobResult {
  summary: Record<string, {
    min: number | null;
    max: number | null;
    mean: number | null;
    count_1?: number;
    count_2?: number;
    count_3?: number;
  }>;
  bbox: BBox;
  metadata: {
    algorithm: string;
    neighborhood_m?: number;
    neighborhood_px?: number;
    bio_gate?: number;
    thresholds?: Record<string, number>;
    [key: string]: unknown;
  };
  crs: string;
  tile_url: string;
  vector_url?: string;
  vector_stats?: VectorStats;
  coverage?: JobCoverage;
}

export interface JobStatusResponse {
  job_id: string;
  status: JobStatus;
  progress: number;
  message: string | null;
  result: JobResult | null;
  tile_url: string | null;
  vector_url: string | null;
  created_at: string;
  completed_at: string | null;
}

export interface Provider {
  catalog_url: string;
  collections: string[];
}

export interface Algorithm {
  description: string;
  output_type: 'continuous' | 'discrete';
  required_bands: string[];
}

export interface ResultLayer {
  id: string;
  tileUrl: string;
  vectorUrl?: string;
  bbox: BBox;
  algorithm: string;
  createdAt: string;
  /** What tells layers apart in the list, where known. Dates are YYYY-MM-DD. */
  location?: string;
  startDate?: string;
  endDate?: string;
  visible: boolean;
  opacity?: number;
  vectorVisible?: boolean;
}

export type BaseLayer = 'osm' | 'esri';
export type Lang = 'it' | 'en';
export type SttLang = 'auto' | Lang;
export type InputMode = 'text' | 'voice';

export type ServiceState = 'ok' | 'down' | 'not_configured';

/** GET /api/status */
export interface StatusResponse {
  api: ServiceState;
  database: ServiceState;
  agent: ServiceState;
  data_agent: ServiceState;
  mcp_toolbox: ServiceState;
  stt_available: boolean;
  tts_available: boolean;
  model: string | null;
  stt_models: string[];
  tts_voices: string[];
  tts_default_voice: string;
  skills: { name: string; description: string }[];
}

/** One item of GET /jobs. */
export interface StoredJob {
  job_id: string;
  status: JobStatus;
  algorithm: string;
  progress: number;
  created_at: string;
  location: string | null;
  start_date: string | null;
  end_date: string | null;
  completed_at: string | null;
  bbox: BBox | null;
  coverage_pct: number | null;
  low_coverage: boolean | null;
}

/** Rows returned by the read-only data agent or by a catalog query. */
export interface QueryPayload {
  sql: string | null;
  columns: string[];
  rows: unknown[][];
  row_count: number;
  truncated: boolean;
  tool?: string | null;
  params?: Record<string, unknown> | null;
  source?: string | null;
}

export interface TraceEntry {
  name: string;
  source: string;
  ok: boolean;
  ms: number | null;
  args_summary?: string;
}

/** The agent asks which of two indices was meant: they sound alike aloud. */
export interface Clarify {
  kind: 'index';
  heard: 'ndvi' | 'ndwi';
  options: ('ndvi' | 'ndwi')[];
}

/** A stored analysis the map can draw at once. */
export interface LoadLayer {
  job_id: string;
  algorithm: string | null;
  location: string | null;
  tile_url: string;
  vector_url: string | null;
}

export interface SkillEvent {
  type: 'skill';
  name: string;
  level: 'L2' | 'L3';
  reference?: string;
}

export type ToolEvent = { type: 'tool' } & TraceEntry;

export interface UiEvent {
  type: 'ui';
  bbox: BBox | null;
  job_id: string;
  load_layer: LoadLayer | null;
}

export interface DoneEvent {
  type: 'done';
  text: string;
  spoken_text: string | null;
  job_id: string | null;
  bbox: BBox | null;
  query: QueryPayload | null;
  tool_trace: TraceEntry[];
  skills_loaded: string[];
  model: string | null;
  clarify: Clarify | null;
  session_id: string;
}

export interface ErrorEvent {
  type: 'error';
  detail: string;
}

export type ChatEvent = SkillEvent | ToolEvent | UiEvent | DoneEvent | ErrorEvent;

export interface ChatStreamRequest {
  message: string;
  session_id: string | null;
  response_mode: InputMode;
  input_mode: InputMode;
}
