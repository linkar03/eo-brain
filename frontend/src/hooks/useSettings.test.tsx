// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import { DEFAULT_SETTINGS, SETTINGS_KEY, useSettings } from './useSettings';
import { cleanup, renderHook } from '../test/fakes';

const setup = () => renderHook(() => useSettings());

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe('useSettings', () => {
  it('starts from the defaults and stores changes', () => {
    const hook = setup();
    expect(hook.result.current[0]).toEqual(DEFAULT_SETTINGS);
    expect(DEFAULT_SETTINGS.autoSend).toBe(true);
    act(() => hook.result.current[1]({ voice: 'Aoede', autoSend: false }));
    expect(JSON.parse(localStorage.getItem(SETTINGS_KEY)!)).toMatchObject({ voice: 'Aoede', autoSend: false });
    expect(setup().result.current[0].voice).toBe('Aoede');
  });

  it('ignores unknown values', () => {
    localStorage.setItem(SETTINGS_KEY, JSON.stringify({ voice: 'Robot', sttLang: 'de', muted: 'yes', autoSend: false, other: 1 }));
    expect(setup().result.current[0]).toEqual({ ...DEFAULT_SETTINGS, autoSend: false });
  });

  it.each(['not json', 'null', '3'])('survives a stored %s', raw => {
    localStorage.setItem(SETTINGS_KEY, raw);
    expect(setup().result.current[0]).toEqual(DEFAULT_SETTINGS);
  });

  it('works when the storage is blocked', () => {
    vi.spyOn(localStorage, 'getItem').mockImplementation(() => { throw new Error('blocked'); });
    vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('blocked'); });
    const hook = setup();
    act(() => hook.result.current[1]({ muted: true }));
    expect(hook.result.current[0].muted).toBe(true);
  });
});
