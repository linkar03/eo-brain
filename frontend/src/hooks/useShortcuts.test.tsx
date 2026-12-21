// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import { useShortcuts, type Shortcuts } from './useShortcuts';
import { cleanup, keyboard, renderHook } from '../test/fakes';

let calls: { [K in keyof Shortcuts]: ReturnType<typeof vi.fn<() => void>> };
let extra: HTMLDivElement;

beforeEach(() => {
  calls = {
    onPushStart: vi.fn(), onPushEnd: vi.fn(), onEnter: vi.fn(), onEscape: vi.fn(),
    onMute: vi.fn(), onChat: vi.fn(), onLayers: vi.fn(),
  };
  renderHook(() => useShortcuts(calls));
  extra = document.createElement('div');
  extra.innerHTML = '<input><textarea></textarea><select></select><div contenteditable="true"></div>'
    + '<button>b</button><a href="#x">a</a><details><summary>s</summary></details><div role="tab">t</div>';
  document.body.appendChild(extra);
});

afterEach(() => {
  cleanup();
  extra.remove();
});

const at = (selector: string) => extra.querySelector<HTMLElement>(selector)!;
const press = (key: string, init?: KeyboardEventInit, target?: EventTarget) => keyboard('keydown', key, init, target);
const total = () => Object.values(calls).reduce((n, f) => n + f.mock.calls.length, 0);

describe('useShortcuts', () => {
  it('maps the keys', () => {
    press(' ');
    keyboard('keyup', ' ');
    press('Enter');
    press('Escape');
    press('m');
    press('C');
    press('l');
    for (const call of Object.values(calls)) expect(call).toHaveBeenCalledOnce();
  });

  it.each(['input', 'textarea', 'select', '[contenteditable]'])('does nothing while typing in %s, except Esc', selector => {
    for (const key of [' ', 'Enter', 'm', 'c', 'l']) press(key, {}, at(selector));
    expect(total()).toBe(0);
    press('Escape', {}, at(selector));
    expect(calls.onEscape).toHaveBeenCalledOnce();
  });

  it.each(['button', 'a', 'summary', '[role="tab"]'])('leaves Space and Enter to %s', selector => {
    const space = press(' ', {}, at(selector));
    press('Enter', {}, at(selector));
    expect(total()).toBe(0);
    expect(space.defaultPrevented).toBe(false);
  });

  it.each([{ ctrlKey: true }, { altKey: true }, { metaKey: true }, { isComposing: true }])('ignores %o', init => {
    for (const key of [' ', 'Enter', 'm', 'c', 'Escape']) press(key, init);
    expect(total()).toBe(0);
  });

  it('ignores key repeat but keeps Space from scrolling', () => {
    press(' ');
    const repeat = press(' ', { repeat: true });
    press('m', { repeat: true });
    expect(calls.onPushStart).toHaveBeenCalledOnce();
    expect(repeat.defaultPrevented).toBe(true);
    expect(calls.onMute).not.toHaveBeenCalled();
  });

  it('ends a hold when the window loses focus, once', () => {
    press(' ');
    act(() => { window.dispatchEvent(new Event('blur')); });
    keyboard('keyup', ' ');
    expect(calls.onPushEnd).toHaveBeenCalledOnce();
  });

  it('blurs a button clicked with a pointer, not one activated by keyboard', () => {
    const button = at('button');
    button.focus();
    act(() => { button.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 0 })); });
    expect(document.activeElement).toBe(button);
    act(() => { button.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 1 })); });
    expect(document.activeElement).not.toBe(button);
  });
});
