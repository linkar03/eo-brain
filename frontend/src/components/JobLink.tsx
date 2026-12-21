import { useEffect, useRef, useState } from 'react';
import { Link2, X } from 'lucide-react';
import type { BBox, JobResult } from '../types';
import { API_BASE } from '../api/config';
import { FOCUS, GLASS } from '../lib/ui';
import { JobStatusBadge } from './JobStatusBadge';

// Same cadence and patience as the chat's job polling (useAgentChat).
const POLL_INTERVAL_MS = 2000;
const MAX_POLL_ATTEMPTS = 150;
const JOB_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The job a link names (`?job=<id>`, the view_url of an MCP tool result), or null. */
export function jobFromSearch(search: string): string | null {
  const id = new URLSearchParams(search).get('job');
  return id === null ? null : id.trim();
}

type LinkState =
  | { kind: 'waiting'; status: string; progress: number; message?: string }
  | { kind: 'completed'; lowCoverage: boolean; message?: string }
  | { kind: 'failed'; message: string }
  | { kind: 'error'; message: string };

interface JobLinkProps {
  onJobCompleted?: (jobId: string, result: JobResult | null) => void;
  onFlyTo?: (bbox: BBox) => void;
  /** The page's query string; window.location.search by default. */
  search?: string;
}

/**
 * Opens the job a link names: waits while it is pending or running, then adds
 * its layer as a chat result does and flies to it. An invalid, unknown or
 * failed job gets a message instead.
 */
export function JobLink({ onJobCompleted, onFlyTo, search = window.location.search }: JobLinkProps) {
  const [jobId] = useState(() => jobFromSearch(search));
  const [state, setState] = useState<LinkState | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const callbacks = useRef({ onJobCompleted, onFlyTo });
  callbacks.current = { onJobCompleted, onFlyTo };

  useEffect(() => {
    if (jobId === null) return;
    if (!JOB_ID.test(jobId)) {
      setState({ kind: 'error', message: `The link does not name a valid job ID ("${jobId}").` });
      return;
    }
    let cancelled = false;
    let timer: number | undefined;
    let unreachable = false;

    const poll = async (attempt: number) => {
      if (attempt >= MAX_POLL_ATTEMPTS) {
        setState({
          kind: 'error',
          message: unreachable
            ? 'The EO Brain API could not be reached. Check that it is running, then reload the page.'
            : `Job ${jobId} has not finished yet. Reload the page to check it again.`,
        });
        return;
      }
      try {
        const res = await fetch(`${API_BASE}/jobs/${jobId}`);
        if (cancelled) return;
        if (res.status === 404) {
          setState({ kind: 'error', message: `Job ${jobId} was not found: it does not exist or was deleted.` });
          return;
        }
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (cancelled) return;
        unreachable = false;
        if (data.status === 'completed') {
          callbacks.current.onJobCompleted?.(jobId, data.result);
          if (data.result?.bbox) callbacks.current.onFlyTo?.(data.result.bbox as BBox);
          setState({
            kind: 'completed',
            lowCoverage: data.result?.coverage?.low_coverage === true,
            message: data.message ?? undefined,
          });
          return;
        }
        if (data.status === 'failed') {
          setState({ kind: 'failed', message: data.message || 'The analysis failed.' });
          return;
        }
        setState({ kind: 'waiting', status: data.status, progress: data.progress ?? 0, message: data.message ?? undefined });
      } catch {
        if (cancelled) return;
        unreachable = true;
      }
      timer = window.setTimeout(() => { poll(attempt + 1); }, POLL_INTERVAL_MS);
    };

    setState({ kind: 'waiting', status: 'pending', progress: 0 });
    poll(0);
    return () => {
      cancelled = true;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [jobId]);

  if (jobId === null || state === null || dismissed) return null;

  return (
    <div
      className={`absolute top-28 left-1/2 z-20 w-80 max-w-[calc(100%-2rem)] -translate-x-1/2 rounded-lg p-3 lg:top-16 ${GLASS}`}
      role="status"
      data-job-link={state.kind}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-xs font-medium text-slate-200">
          <Link2 className="w-3.5 h-3.5" aria-hidden="true" />
          Job from link
        </span>
        <button
          type="button"
          aria-label="Dismiss"
          onClick={() => setDismissed(true)}
          className={`rounded p-0.5 text-slate-300 hover:text-white ${FOCUS}`}
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>
      {state.kind === 'waiting' && (
        <JobStatusBadge status={state.status} progress={state.progress} message={state.message} />
      )}
      {state.kind === 'completed' && (
        <JobStatusBadge status="completed" progress={100} message={state.message} lowCoverage={state.lowCoverage} />
      )}
      {state.kind === 'failed' && <JobStatusBadge status="failed" progress={0} message={state.message} />}
      {state.kind === 'error' && (
        <p className="mt-2 rounded-lg p-2 bg-red-400/15 text-xs text-red-200">{state.message}</p>
      )}
    </div>
  );
}

export default JobLink;
