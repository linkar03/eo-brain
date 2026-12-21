import type { ReactNode } from 'react';

// Chat replies arrive as plain text in which the model uses a little Markdown:
// **bold**, *emphasis*, `code` and "* " or "- " bullets. AgentText renders that subset and
// nothing else. A reply is never interpreted as HTML: every piece becomes a
// React text node, so markup in a reply shows up as the characters it is.

// Emphasis asterisks must hug the text and not sit inside a word or number, so
// that "2 * 3 * 4" and "2*3*4" stay as they are.
const INLINE = /(\*\*[^*\n]+\*\*|`[^`\n]+`|(?<![*\p{L}\p{N}])\*(?![\s*])[^*\n]*(?<![\s*])\*(?![*\p{L}\p{N}]))/gu;

function inline(text: string): ReactNode[] {
  // split() with a capture group puts the matches at the odd positions.
  return text.split(INLINE).map((part, i) => {
    if (i % 2 === 0) return part;
    if (part.startsWith('**')) {
      return <strong key={i} className="font-semibold">{part.slice(2, -2)}</strong>;
    }
    if (part.startsWith('*')) return <em key={i}>{part.slice(1, -1)}</em>;
    return (
      <code key={i} className="font-mono text-[0.85em] bg-white/10 rounded px-1 break-all">
        {part.slice(1, -1)}
      </code>
    );
  });
}

export function AgentText({ text }: { text: string }) {
  // A bullet marker is "*" or "-" at the start of a line, followed by a space.
  const withBullets = text.replace(/^([ \t]*)[*-][ \t]+/gm, '$1• ');
  return <p className="whitespace-pre-wrap">{inline(withBullets)}</p>;
}
