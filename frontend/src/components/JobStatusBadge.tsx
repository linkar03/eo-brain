import { AlertTriangle, Loader2 } from 'lucide-react';

const STATES: Record<string, { box: string; bar: string; label: string }> = {
  pending:    { box: 'bg-yellow-400/10 text-yellow-200', bar: 'bg-yellow-400', label: 'Queued...' },
  processing: { box: 'bg-cyan-400/10 text-cyan-200',     bar: 'bg-cyan-400',   label: '' },
  completed:  { box: 'bg-emerald-400/10 text-emerald-200', bar: 'bg-emerald-400', label: 'Map updated' },
  partial:    { box: 'bg-amber-400/15 text-amber-200',   bar: 'bg-amber-400',  label: 'Map updated: partial coverage' },
  failed:     { box: 'bg-red-400/15 text-red-200',       bar: 'bg-red-400',    label: 'Failed' },
};

/**
 * Job progress while it runs; afterwards the backend's final message, which for a
 * completed job states how much of the requested area has cloud-free data and, when
 * that is low, why and what to try.
 */
export function JobStatusBadge({ status, progress, message, lowCoverage = false }: {
  status: string;
  progress: number;
  message?: string;
  lowCoverage?: boolean;
}) {
  const key = status === 'completed' && lowCoverage ? 'partial' : status;
  const state = STATES[key] ?? STATES.pending;
  const active = status === 'pending' || status === 'processing';
  const done = status === 'completed' || status === 'failed';

  return (
    <div className={`mt-2 rounded-lg p-2 text-xs ${state.box}`} data-job-status={key}>
      <div className="mb-1 flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-medium">
          {active && <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden="true" />}
          {key === 'partial' && <AlertTriangle className="h-3 w-3" aria-hidden="true" />}
          {key === 'processing' ? `${progress}%` : state.label}
        </div>
        {message && active && <span>{message}</span>}
      </div>
      {active && (
        <div className="h-1.5 w-full overflow-hidden rounded-full bg-white/10">
          <div
            className={`h-full rounded-full ease-linear motion-safe:transition-all motion-safe:duration-[2000ms] ${state.bar}`}
            style={{ width: `${Math.max(progress, 3)}%` }}
          />
        </div>
      )}
      {done && (
        <p>{message || (status === 'completed' ? 'Analysis complete - results on map' : 'The analysis failed.')}</p>
      )}
    </div>
  );
}
