import { useCallback, useEffect, useRef, useState } from 'react';
import { APIError, chatStream, getJob } from '../api/client';
import { mapReadyPhrase, speakable } from '../lib/speech';
import { sourceLabel } from '../lib/sources';
import type {
  BBox, Clarify, JobResult, Lang, LoadLayer, QueryPayload, TraceEntry,
} from '../types';

// Same cadence and patience as JobLink.
export const POLL_INTERVAL_MS = 2000;
export const MAX_POLL_ATTEMPTS = 150;
export const ANNOUNCE_RETRY_MS = 500;
export const ANNOUNCE_WAIT_MS = 30_000;
const UNREACHABLE = 'Unable to reach the server. Please verify the backend is running and try again.';

export interface ChatJob {
  jobId: string;
  status: string;
  progress: number;
  message?: string;
  /** Less of the area is covered than the backend's low-coverage threshold. */
  lowCoverage?: boolean;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  /** Set while the reply streams: the last step that finished. */
  activity?: string;
  spokenText?: string;
  skills: string[];
  trace: TraceEntry[];
  model?: string;
  query?: QueryPayload;
  clarify?: Clarify;
  jobs: ChatJob[];
}

export interface AgentChatOptions {
  onLayer?: (layer: LoadLayer, bbox: BBox | null) => void;
  onJobCompleted?: (jobId: string, result: JobResult | null) => void;
  onFlyTo?: (bbox: BBox) => void;
  onSpeak?: (text: string) => void;
  /** The reply to a spoken request, whether or not it is read aloud. */
  onReply?: (text: string) => void;
  voiceOn?: boolean;
  isListening?: () => boolean;
  isSpeaking?: () => boolean;
  lang?: Lang;
}

const message = (role: ChatMessage['role'], text: string): ChatMessage =>
  ({ id: crypto.randomUUID(), role, text, skills: [], trace: [], jobs: [] });

const cleanReply = (text: string) => text.replace(/\[JOB_CREATED:[^\]]*\]/g, '').trim();

/** The chat's state: the streamed request, its jobs and what is said aloud. */
export function useAgentChat(options: AgentChatOptions) {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [busy, setBusy] = useState(false);
  const latest = useRef(options);
  latest.current = options;
  const running = useRef(false);
  const session = useRef<string | null>(null);
  const request = useRef<AbortController | null>(null);
  const timers = useRef(new Set<number>());
  const alive = useRef(true);
  const sent = useRef(0);   // counts requests, to tell whether a job's is still the latest

  useEffect(() => {
    alive.current = true;
    const pending = timers.current;
    return () => {
      alive.current = false;
      pending.forEach(clearTimeout);
      request.current?.abort();
    };
  }, []);

  const patch = useCallback((id: string, change: (m: ChatMessage) => Partial<ChatMessage>) => {
    setMessages(previous => previous.map(m => (m.id === id ? { ...m, ...change(m) } : m)));
  }, []);

  const putJob = useCallback((id: string, job: ChatJob) => {
    patch(id, m => ({
      jobs: m.jobs.some(j => j.jobId === job.jobId)
        ? m.jobs.map(j => (j.jobId === job.jobId ? job : j))
        : [...m.jobs, job],
    }));
  }, [patch]);

  /**
   * Says that a map is ready once nothing else is being said, so that neither the
   * reply nor the announcement cuts the other; after ANNOUNCE_WAIT_MS it is said
   * anyway. Dropped if the user is recording, muted the voice or asked something else.
   */
  const announce = useCallback((phrase: string, request: number, deadline: number) => {
    const o = latest.current;
    if (request !== sent.current || !o.voiceOn || o.isListening?.()) return;
    // A reply still on its way is about to be said too.
    if ((running.current || o.isSpeaking?.()) && Date.now() < deadline) {
      const timer = window.setTimeout(() => {
        timers.current.delete(timer);
        announce(phrase, request, deadline);
      }, ANNOUNCE_RETRY_MS);
      timers.current.add(timer);
      return;
    }
    o.onSpeak?.(phrase);
  }, []);

  /** `spoken` is the number of the spoken request that started the job, else null. */
  const poll = useCallback((id: string, jobId: string, spoken: number | null, attempt = 0) => {
    if (attempt >= MAX_POLL_ATTEMPTS) {
      putJob(id, { jobId, status: 'failed', progress: 0, message: 'The job did not finish in time.' });
      return;
    }
    const timer = window.setTimeout(async () => {
      timers.current.delete(timer);
      try {
        const data = await getJob(jobId);
        if (!alive.current) return;
        const coverage = data.result?.coverage;
        putJob(id, {
          jobId, status: data.status, progress: data.progress ?? 0,
          message: data.message ?? undefined, lowCoverage: coverage?.low_coverage === true,
        });
        if (data.status === 'failed') return;
        if (data.status !== 'completed') {
          poll(id, jobId, spoken, attempt + 1);
          return;
        }
        const o = latest.current;
        o.onJobCompleted?.(jobId, data.result);
        if (data.result?.bbox) o.onFlyTo?.(data.result.bbox);
        if (spoken !== null) {
          const phrase = mapReadyPhrase(o.lang ?? 'it', data.result?.metadata?.algorithm, coverage);
          announce(phrase, spoken, Date.now() + ANNOUNCE_WAIT_MS);
        }
      } catch {
        if (alive.current) poll(id, jobId, spoken, attempt + 1);
      }
    }, POLL_INTERVAL_MS);
    timers.current.add(timer);
  }, [announce, putJob]);

  const run = useCallback(async (text: string, spoken: boolean, id: string) => {
    const number = ++sent.current;
    const controller = new AbortController();
    request.current = controller;
    const named = new Set<string>();
    let flown = false;
    const track = (jobId: string) => {
      named.add(jobId);
      putJob(id, { jobId, status: 'pending', progress: 0 });
      poll(id, jobId, spoken ? number : null);
    };
    try {
      const done = await chatStream(
        {
          message: text,
          session_id: session.current,
          response_mode: spoken && latest.current.voiceOn ? 'voice' : 'text',
          input_mode: spoken ? 'voice' : 'text',
        },
        {
          onSkill: e => {
            const entry = e.reference ? `${e.name}/${e.reference}` : e.name;
            patch(id, m => ({
              skills: m.skills.includes(entry) ? m.skills : [...m.skills, entry],
              activity: e.reference ? `Skill reference ${entry} loaded` : `Skill ${e.name} loaded`,
            }));
          },
          onTool: ({ type: _type, ...entry }) => {
            const verb = entry.ok ? 'answered' : 'failed';
            const time = entry.ms == null ? '' : `${entry.ok ? ' in' : ' after'} ${entry.ms} ms`;
            patch(id, m => ({ trace: [...m.trace, entry], activity: `${sourceLabel(entry)} ${verb}${time}` }));
          },
          onUi: e => {
            if (e.bbox) {
              flown = true;
              latest.current.onFlyTo?.(e.bbox);
            }
            if (named.has(e.job_id)) return;
            if (e.load_layer) {
              named.add(e.job_id);
              latest.current.onLayer?.(e.load_layer, e.bbox);
              putJob(id, { jobId: e.job_id, status: 'completed', progress: 100, message: 'Stored analysis loaded on the map' });
            } else {
              track(e.job_id);
            }
          },
        },
        controller.signal,
      );
      if (!alive.current) return;
      session.current = done.session_id;
      const reply = cleanReply(done.text);
      patch(id, m => ({
        text: reply,
        activity: undefined,
        spokenText: done.spoken_text ?? undefined,
        skills: done.skills_loaded?.length ? done.skills_loaded : m.skills,
        trace: done.tool_trace?.length ? done.tool_trace : m.trace,
        model: done.model ?? undefined,
        query: done.query ?? undefined,
        clarify: done.clarify ?? undefined,
      }));
      if (done.bbox && !flown) latest.current.onFlyTo?.(done.bbox);
      if (done.job_id && !named.has(done.job_id)) track(done.job_id);
      if (spoken) {
        const o = latest.current;
        const aloud = done.spoken_text || speakable(reply);
        o.onReply?.(aloud);
        if (o.voiceOn && !o.isListening?.()) o.onSpeak?.(aloud);
      }
    } catch (error) {
      if (!alive.current) return;
      const detail = error instanceof APIError ? error.message : UNREACHABLE;
      patch(id, () => ({ text: detail, activity: undefined }));
    } finally {
      running.current = false;
      if (alive.current) setBusy(false);
    }
  }, [patch, poll, putJob]);

  /** False when the text is empty or a request is already running. */
  const send = useCallback((text: string, { spoken = false }: { spoken?: boolean } = {}) => {
    const trimmed = text.trim();
    if (!trimmed || running.current) return false;
    running.current = true;
    setBusy(true);
    const reply = { ...message('assistant', ''), activity: 'Thinking...' };
    setMessages(previous => [...previous, message('user', trimmed), reply]);
    void run(trimmed, spoken, reply.id);
    return true;
  }, [run]);

  const last = messages[messages.length - 1];
  return {
    messages,
    busy,
    send,
    activity: busy ? last?.activity : undefined,
    clarify: busy ? undefined : last?.clarify,
  };
}
