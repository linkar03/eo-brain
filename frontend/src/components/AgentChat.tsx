import { useEffect, useRef } from 'react';
import { Send, Volume2, X } from 'lucide-react';
import type { ChatMessage } from '../hooks/useAgentChat';
import { FIELD, FOCUS, GLASS } from '../lib/ui';
import type { Lang } from '../types';
import { AgentInspector } from './AgentInspector';
import { AgentText } from './agentText';
import { ClarifyButtons } from './ClarifyButtons';
import { JobStatusBadge } from './JobStatusBadge';

export const DEMO_CHIPS = [
  'NDVI Fiesole ultimi 30 giorni',
  "Acqua (NDWI) sul lago di Massaciuccoli il mese scorso",
  'Flood Valencia last month',
  'Mostra le ultime analisi salvate',
  'Which stored analyses have low coverage?',
];

interface AgentChatProps {
  open: boolean;
  onClose: () => void;
  messages: ChatMessage[];
  busy: boolean;
  lang: Lang;
  draft: string;
  onDraftChange: (text: string) => void;
  onSendDraft: () => void;
  /** Send a ready-made text (demo chip, clarify button) as typed. */
  onSend: (text: string) => void;
  onListen: (message: ChatMessage) => void;
}

/** Right slide-over drawer with the conversation. */
export function AgentChat({
  open, onClose, messages, busy, lang, draft, onDraftChange, onSendDraft, onSend, onListen,
}: AgentChatProps) {
  const scroll = useRef<HTMLDivElement>(null);
  useEffect(() => {
    scroll.current?.scrollTo?.({ top: scroll.current.scrollHeight });
  }, [messages, open]);

  return (
    <aside
      aria-label="Agent chat"
      aria-hidden={!open}
      className={`eo-drawer right-0 z-30 flex w-full flex-col rounded-xl sm:right-2 sm:w-[400px] ${GLASS} motion-safe:transition-[transform,visibility] ${
        open ? 'visible translate-x-0' : 'invisible translate-x-[110%]'
      }`}
    >
      <div className="flex items-center justify-between border-b border-white/10 px-4 py-2.5">
        <h2 className="text-sm font-semibold">EO Brain Agent</h2>
        <button type="button" onClick={onClose} aria-label="Close chat" className={`rounded p-1.5 hover:bg-white/10 ${FOCUS}`}>
          <X className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>

      <div ref={scroll} className="flex-1 space-y-3 overflow-y-auto p-3" aria-live="polite">
        {messages.length === 0 && (
          <div className="space-y-2 py-4">
            <p className="text-center text-sm text-slate-300">Ask me to analyze any location.</p>
            <div className="flex flex-col gap-1.5">
              {DEMO_CHIPS.map(chip => (
                <button
                  key={chip}
                  type="button"
                  data-demo-chip
                  onClick={() => onSend(chip)}
                  className={`rounded-lg border border-white/10 bg-white/5 px-3 py-1.5 text-left text-xs hover:border-cyan-300/60 ${FOCUS}`}
                >
                  {chip}
                </button>
              ))}
            </div>
          </div>
        )}

        {messages.map((m, i) => (
          <div key={m.id} data-role={m.role} className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
            <div className={`min-w-0 max-w-[92%] rounded-lg px-3 py-2 text-sm leading-relaxed ${
              m.role === 'user' ? 'bg-cyan-800 text-white' : 'bg-slate-800 text-slate-100'
            }`}>
              {m.role === 'user' ? <p className="whitespace-pre-wrap">{m.text}</p> : (
                <>
                  {m.activity
                    ? <p role="status" className="text-slate-300 motion-safe:animate-pulse">{m.activity}</p>
                    : <AgentText text={m.text} />}
                  {m.jobs.map(job => (
                    <JobStatusBadge
                      key={job.jobId}
                      status={job.status}
                      progress={job.progress}
                      message={job.message}
                      lowCoverage={job.lowCoverage}
                    />
                  ))}
                  {m.clarify && !busy && i === messages.length - 1 && (
                    <div className="mt-2">
                      <ClarifyButtons clarify={m.clarify} lang={lang} onChoose={onSend} />
                    </div>
                  )}
                  <AgentInspector message={m} />
                  {!m.activity && m.text && (
                    <button
                      type="button"
                      onClick={() => onListen(m)}
                      className={`mt-2 flex items-center gap-1 rounded text-xs text-cyan-300 hover:text-cyan-100 ${FOCUS}`}
                    >
                      <Volume2 className="h-3.5 w-3.5" aria-hidden="true" />
                      Ascolta
                    </button>
                  )}
                </>
              )}
            </div>
          </div>
        ))}
      </div>

      <div className="flex items-end gap-2 border-t border-white/10 p-3">
        <textarea
          value={draft}
          rows={2}
          aria-label="Message"
          placeholder="Analyze vegetation near Rome..."
          onChange={e => onDraftChange(e.target.value)}
          onKeyDown={e => {
            if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing) return;
            e.preventDefault();
            onSendDraft();
          }}
          className={`min-w-0 flex-1 resize-none ${FIELD}`}
        />
        <button
          type="button"
          onClick={onSendDraft}
          disabled={!draft.trim() || busy}
          aria-label="Send"
          className={`rounded-lg bg-cyan-600 p-2.5 text-white hover:bg-cyan-500 disabled:opacity-40 ${FOCUS}`}
        >
          <Send className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </aside>
  );
}
