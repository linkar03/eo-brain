import { useState } from 'react';
import { ChevronDown, ChevronRight, Database } from 'lucide-react';
import type { ChatMessage } from '../hooks/useAgentChat';
import { sourceLabel } from '../lib/sources';
import { FOCUS } from '../lib/ui';
import type { QueryPayload } from '../types';

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return '-';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

/** The query that ran (SQL, or catalog tool and parameters) and its rows as sent. */
function QueryResult({ query }: { query: QueryPayload }) {
  return (
    <div className="rounded-lg border border-white/10 bg-slate-950/60">
      <div className="flex items-center gap-1.5 border-b border-white/10 px-2 py-1.5 text-slate-300">
        <Database className="h-3 w-3" aria-hidden="true" />
        <span>
          {query.row_count} row{query.row_count === 1 ? '' : 's'}
          {query.truncated ? ' (truncated)' : ''}
        </span>
      </div>
      {query.tool && (
        <p className="break-all border-b border-white/10 px-2 py-1.5 font-mono text-slate-300">
          {query.tool} {query.params ? JSON.stringify(query.params) : ''}
        </p>
      )}
      {query.sql && (
        <details className="border-b border-white/10 px-2 py-1.5">
          <summary className={`cursor-pointer select-none text-slate-300 ${FOCUS}`}>SQL</summary>
          <pre className="mt-1 whitespace-pre-wrap break-words font-mono text-[11px] text-slate-300">{query.sql}</pre>
        </details>
      )}
      {query.columns.length > 0 && query.rows.length > 0 && (
        <div className="max-h-48 overflow-auto">
          <table className="w-full border-collapse">
            <thead className="sticky top-0 bg-slate-800">
              <tr>
                {query.columns.map(column => (
                  <th key={column} className="whitespace-nowrap px-2 py-1 text-left font-medium">{column}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {query.rows.map((row, i) => (
                <tr key={i} className="border-t border-white/5">
                  {row.map((cell, j) => (
                    <td key={j} className="whitespace-nowrap px-2 py-1 font-mono">{formatCell(cell)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/** How a reply was produced: skills read, tools called, model, and any query. */
export function AgentInspector({ message }: { message: ChatMessage }) {
  const { skills, trace, model, query } = message;
  const [choice, setChoice] = useState<boolean | null>(null);
  if (!skills.length && !trace.length && !model && !query) return null;
  const open = choice ?? (query?.rows.length ?? 0) > 0;

  return (
    <div className="mt-2 text-xs text-slate-200">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setChoice(!open)}
        className={`flex items-center gap-1 rounded text-slate-300 hover:text-white ${FOCUS}`}
      >
        {open ? <ChevronDown className="h-3 w-3" aria-hidden="true" /> : <ChevronRight className="h-3 w-3" aria-hidden="true" />}
        Agent Inspector
      </button>
      {open && (
        <div className="mt-1.5 space-y-2">
          {skills.length > 0 && (
            <ul aria-label="Skills loaded" className="flex flex-wrap gap-1">
              {skills.map(entry => {
                const [name, ...reference] = entry.split('/');
                return (
                  <li key={entry} title={entry} className="rounded-full border border-cyan-300/30 bg-cyan-400/10 px-2 py-0.5">
                    <span className="font-semibold text-cyan-200">{reference.length ? 'L3' : 'L2'}</span>{' '}
                    {name}{reference.length ? ` · ${reference[reference.length - 1]}` : ''}
                  </li>
                );
              })}
            </ul>
          )}
          {trace.length > 0 && (
            <ul aria-label="Tool trace" className="space-y-1">
              {trace.map((entry, i) => (
                <li key={i} title={entry.args_summary} className="flex flex-wrap items-center gap-1.5 rounded bg-white/5 px-2 py-1">
                  <span className="rounded bg-slate-700 px-1.5 py-0.5 font-medium">{sourceLabel(entry)}</span>
                  <span className="font-mono">{entry.name}</span>
                  <span className={entry.ok ? 'text-emerald-300' : 'text-red-300'}>{entry.ok ? 'ok' : 'failed'}</span>
                  {entry.ms != null && <span className="text-slate-400">{entry.ms} ms</span>}
                </li>
              ))}
            </ul>
          )}
          {model && <p className="text-slate-400">Model: {model}</p>}
          {query && <QueryResult query={query} />}
        </div>
      )}
    </div>
  );
}
