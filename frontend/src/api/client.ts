import axios, { AxiosError, AxiosInstance } from 'axios';
import type {
  AnalysisRequest,
  JobResponse,
  JobStatusResponse,
  Provider,
  Algorithm,
  ChatEvent,
  ChatStreamRequest,
  DoneEvent,
  SkillEvent,
  StatusResponse,
  StoredJob,
  ToolEvent,
  UiEvent,
} from '../types';
import { API_BASE } from './config';

export class APIError extends Error {
  constructor(
    message: string,
    public statusCode: number,
    public isRetryable: boolean
  ) {
    super(message);
    this.name = 'APIError';
  }
}

function createAPIClient(): AxiosInstance {
  const client = axios.create({
    baseURL: API_BASE,
    timeout: 30000,
    headers: { 'Content-Type': 'application/json' },
  });

  client.interceptors.response.use(
    (response) => response,
    (error: AxiosError<{ detail?: string }>) => {
      if (!error.response) {
        throw new APIError('Network error: unable to reach server', 0, true);
      }

      const status = error.response.status;
      let detail = error.response.data?.detail || error.message;

      if (typeof detail === 'object') {
        detail = JSON.stringify(detail);
      }
      const isRetryable = status >= 500 || status === 429;

      if (status === 400) {
        throw new APIError(`Validation error: ${detail}`, status, false);
      }
      if (status === 404) {
        throw new APIError('Resource not found', status, false);
      }
      if (status === 422) {
        throw new APIError(`Invalid request: ${detail}`, status, false);
      }
      if (status === 429) {
        throw new APIError('Too many requests, please slow down', status, true);
      }
      if (status >= 500) {
        throw new APIError(`Server error: ${detail}`, status, true);
      }

      throw new APIError(detail, status, isRetryable);
    }
  );

  return client;
}

const api = createAPIClient();

export const apiClient = {
  async health(): Promise<{ status: string; running_jobs: number }> {
    const { data } = await api.get('/health');
    return data;
  },

  async getProviders(): Promise<Record<string, Provider>> {
    const { data } = await api.get('/providers');
    return data;
  },

  async getAlgorithms(): Promise<Record<string, Algorithm>> {
    const { data } = await api.get('/algorithms');
    return data;
  },

  async submitAnalysis(request: AnalysisRequest): Promise<JobResponse> {
    const { data } = await api.post('/analyze', request);
    return data;
  },

  async getJobStatus(jobId: string): Promise<JobStatusResponse> {
    const { data } = await api.get(`/jobs/${jobId}`);
    return data;
  },

  async deleteJob(jobId: string): Promise<void> {
    await api.delete(`/jobs/${jobId}`);
  },

  async getTileInfo(jobId: string): Promise<{
    bounds: [number, number, number, number];
    crs: string;
    minzoom: number;
    maxzoom: number;
  }> {
    const { data } = await api.get(`/tiles/${jobId}/info`);
    return data;
  },

  async getTileBounds(jobId: string): Promise<{
    bounds: [number, number, number, number];
    center: [number, number];
  }> {
    const { data } = await api.get(`/tiles/${jobId}/bounds`);
    return data;
  },

  // Vector endpoints
  async getVectorGeoJSON(jobId: string, minSeverity = 1): Promise<GeoJSON.FeatureCollection> {
    const { data } = await api.get(`/vectors/${jobId}.geojson`, {
      params: { min_severity: minSeverity }
    });
    return data;
  },

  async getVectorStats(jobId: string): Promise<{
    job_id: string;
    algorithm: string;
    total_features: number;
    total_area_m2: number;
    by_severity: Record<number, { count: number; total_area_m2: number; avg_area_m2: number }>;
  }> {
    const { data } = await api.get(`/vectors/${jobId}/stats`);
    return data;
  },

  async getVectorCount(jobId: string): Promise<{ job_id: string; feature_count: number }> {
    const { data } = await api.get(`/vectors/${jobId}/count`);
    return data;
  },

  isRetryableError(error: unknown): boolean {
    return error instanceof APIError && error.isRetryable;
  }
};

// The calls below use fetch: two of them stream or upload, and the rest follow suit.

async function failure(res: Response): Promise<APIError> {
  let detail: unknown;
  try {
    detail = ((await res.json()) as { detail?: unknown }).detail;
  } catch {
    // no JSON body
  }
  const message = typeof detail === 'string' && detail ? detail
    : detail ? JSON.stringify(detail) : `HTTP ${res.status}`;
  return new APIError(message, res.status, res.status >= 500 || res.status === 429);
}

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, { signal });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as T;
}

export function getStatus(signal?: AbortSignal): Promise<StatusResponse> {
  return getJson('/api/status', signal);
}

export function listJobs(limit: number, status?: string): Promise<StoredJob[]> {
  const query = new URLSearchParams({ limit: String(limit) });
  if (status) query.set('status', status);
  return getJson(`/jobs?${query}`);
}

export function getJob(jobId: string): Promise<JobStatusResponse> {
  return getJson(`/jobs/${jobId}`);
}

export async function transcribe(
  audio: Blob,
  { model, lang }: { model?: string; lang?: string } = {},
  signal?: AbortSignal,
): Promise<{ text: string; model: string; latency_ms: number }> {
  const query = new URLSearchParams();
  if (model) query.set('model', model);
  if (lang) query.set('lang', lang);
  const form = new FormData();
  form.append('audio', audio, 'speech');
  const res = await fetch(`${API_BASE}/api/transcribe?${query}`, { method: 'POST', body: form, signal });
  if (!res.ok) throw await failure(res);
  return res.json();
}

export interface ChatHandlers {
  onSkill?: (event: SkillEvent) => void;
  onTool?: (event: ToolEvent) => void;
  onUi?: (event: UiEvent) => void;
}

/** POST /api/chat/stream: reports each NDJSON event, resolves with the closing one. */
export async function chatStream(
  request: ChatStreamRequest,
  handlers: ChatHandlers = {},
  signal?: AbortSignal,
): Promise<DoneEvent> {
  const res = await fetch(`${API_BASE}/api/chat/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
    signal,
  });
  if (!res.ok || !res.body) throw await failure(res);

  let done: DoneEvent | null = null;
  const handle = (line: string) => {
    if (!line.trim()) return;
    const event = JSON.parse(line) as ChatEvent;
    if (event.type === 'skill') handlers.onSkill?.(event);
    else if (event.type === 'tool') handlers.onTool?.(event);
    else if (event.type === 'ui') handlers.onUi?.(event);
    else if (event.type === 'done') done = event;
    else if (event.type === 'error') throw new APIError(event.detail, res.status, true);
  };

  const reader = res.body.getReader();
  const decoder = new TextDecoder();   // keeps a character cut between two chunks
  let buffer = '';
  try {
    for (;;) {
      const { done: end, value } = await reader.read();
      buffer += end ? decoder.decode() : decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = end ? '' : lines.pop() ?? '';
      lines.forEach(handle);
      if (end) break;
    }
  } catch (error) {
    reader.cancel().catch(() => {});
    throw error;
  }
  if (!done) throw new APIError('The reply ended before it was complete.', res.status, true);
  return done;
}

export default apiClient;