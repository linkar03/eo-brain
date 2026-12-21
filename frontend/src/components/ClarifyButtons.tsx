import { CLARIFY_LABELS } from '../lib/speech';
import { FOCUS } from '../lib/ui';
import type { Clarify, Lang } from '../types';

/** The answer to "vegetation or water?"; the label is sent as typed text. */
export function ClarifyButtons({ clarify, lang, onChoose }: {
  clarify: Clarify;
  lang: Lang;
  onChoose: (text: string) => void;
}) {
  return (
    <div className="flex flex-wrap justify-center gap-2" role="group" aria-label="Choose the index">
      {clarify.options.map(option => (
        <button
          key={option}
          type="button"
          onClick={() => onChoose(CLARIFY_LABELS[lang][option])}
          className={`rounded-full border border-cyan-300/50 bg-slate-900/90 px-3 py-1.5 text-sm font-medium text-cyan-100 hover:bg-cyan-900 ${FOCUS}`}
        >
          {CLARIFY_LABELS[lang][option]}
        </button>
      ))}
    </div>
  );
}
