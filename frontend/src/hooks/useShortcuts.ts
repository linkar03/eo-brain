import { useEffect, useRef } from 'react';

export interface Shortcuts {
  onPushStart: () => void;
  onPushEnd: () => void;
  onEnter: () => void;
  onEscape: () => void;
  onMute: () => void;
  onChat: () => void;
  onLayers: () => void;
}

const EDITABLE = 'input, textarea, select, [contenteditable]:not([contenteditable="false"])';
/** Space and Enter already mean something on these. */
const ACTIVATABLE = 'button, a[href], summary, [role="tab"], [role="button"]';

const matches = (target: EventTarget | null, selector: string) =>
  target instanceof Element && target.closest(selector) !== null;

/** The app's one global key listener. */
export function useShortcuts(shortcuts: Shortcuts) {
  const latest = useRef(shortcuts);
  latest.current = shortcuts;

  useEffect(() => {
    let holding = false;
    const endHold = () => {
      if (!holding) return;
      holding = false;
      latest.current.onPushEnd();
    };

    const down = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229 || e.ctrlKey || e.altKey || e.metaKey) return;
      if (e.key === 'Escape') {
        if (!e.repeat) latest.current.onEscape();
        return;
      }
      if (matches(e.target, EDITABLE)) return;
      const space = e.code === 'Space' || e.key === ' ';
      if (space || e.key === 'Enter') {
        if (matches(e.target, ACTIVATABLE)) return;
        e.preventDefault();
        if (e.repeat) return;
        if (space) {
          holding = true;
          latest.current.onPushStart();
        } else {
          latest.current.onEnter();
        }
        return;
      }
      if (e.repeat) return;
      const key = e.key.toLowerCase();
      if (key === 'm') latest.current.onMute();
      else if (key === 'c') latest.current.onChat();
      else if (key === 'l') latest.current.onLayers();
      else return;
      e.preventDefault();   // the letter must not reach a box this may focus
    };

    const up = (e: KeyboardEvent) => {
      if (!holding || !(e.code === 'Space' || e.key === ' ')) return;
      e.preventDefault();
      endHold();
    };

    // A clicked button would keep the focus and take the next Space for itself.
    const click = (e: MouseEvent) => {
      if (e.detail > 0 && e.target instanceof Element) e.target.closest('button')?.blur();
    };

    window.addEventListener('keydown', down);
    window.addEventListener('keyup', up);
    window.addEventListener('blur', endHold);
    window.addEventListener('click', click);
    return () => {
      window.removeEventListener('keydown', down);
      window.removeEventListener('keyup', up);
      window.removeEventListener('blur', endHold);
      window.removeEventListener('click', click);
    };
  }, []);
}
