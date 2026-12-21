import { useCallback, useEffect, useRef, useState } from 'react';
import { AlertTriangle, Loader2, RefreshCw } from 'lucide-react';
import { listJobs } from '../api/client';
import { FOCUS } from '../lib/ui';
import type { StoredJob } from '../types';

const LIMIT = 50;
const day = (iso: string | null) => (iso ? iso.slice(0, 10) : '?');
const newest = (job: StoredJob) => job.completed_at ?? job.created_at;

/** The completed analyses stored in PostGIS. Mounted while its tab is shown. */
export function History({ refreshKey, onOpen }: {
  refreshKey: number;
  onOpen: (job: StoredJob) => Promise<void> | void;
}) {
  const [jobs, setJobs] = useState<StoredJob[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [opening, setOpening] = useState<string | null>(null);
  const [openError, setOpenError] = useState<string | null>(null);
  const request = useRef(0);   // only the latest answer counts

  const load = useCallback(async () => {
    const mine = ++request.current;
    setError(null);
    try {
      const found = await listJobs(LIMIT, 'completed');
      if (mine === request.current) setJobs([...found].sort((a, b) => newest(b).localeCompare(newest(a))));
    } catch (e) {
      if (mine === request.current) setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    void load();
    return () => { request.current++; };
  }, [load, refreshKey]);

  const open = async (job: StoredJob) => {
    setOpening(job.job_id);
    setOpenError(null);
    try {
      await onOpen(job);
    } catch (e) {
      setOpenError(`L'analisi non può essere caricata: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setOpening(null);
    }
  };

  if (error) {
    return (
      <div role="alert" className="space-y-2 p-3 text-xs text-red-200">
        <p>Storico non disponibile: {error}</p>
        <button type="button" onClick={load} className={`flex items-center gap-1 rounded border border-white/15 px-2 py-1 text-slate-100 ${FOCUS}`}>
          <RefreshCw className="h-3 w-3" aria-hidden="true" />
          Riprova
        </button>
      </div>
    );
  }
  if (!jobs) return <p role="status" className="p-4 text-center text-xs text-slate-400">Caricamento...</p>;
  if (!jobs.length) return <p className="p-4 text-center text-xs text-slate-400">Nessuna analisi salvata</p>;

  return (
    <div className="p-3">
      {openError && <p role="alert" className="mb-2 text-xs text-red-200">{openError}</p>}
      <ul className="space-y-2">
        {jobs.map(job => (
          <li key={job.job_id}>
            <button
              type="button"
              data-history-job={job.job_id}
              onClick={() => open(job)}
              disabled={opening !== null}
              className={`w-full rounded-lg border border-white/10 bg-white/5 p-2 text-left text-xs hover:border-cyan-300/60 ${FOCUS}`}
            >
              <span className="flex items-center justify-between gap-2">
                <span className="truncate text-sm font-medium">{job.location ?? 'Area senza nome'}</span>
                {opening === job.job_id && <Loader2 className="h-3 w-3 shrink-0 motion-safe:animate-spin" aria-hidden="true" />}
              </span>
              <span className="block text-slate-300">
                {job.algorithm.toUpperCase()} · {day(job.start_date)} → {day(job.end_date)}
              </span>
              <span className="flex items-center gap-1 text-slate-400">
                {job.coverage_pct != null && `Copertura ${Math.round(job.coverage_pct)}%`}
                {job.low_coverage && (
                  <span className="flex items-center gap-1 text-amber-200">
                    <AlertTriangle className="h-3 w-3" aria-hidden="true" />
                    parziale
                  </span>
                )}
              </span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}
