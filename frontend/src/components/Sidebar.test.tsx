// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';
import { Sidebar } from './Sidebar';
import apiClient from '../api/client';
import type { ResultLayer, StoredJob } from '../types';
import { advance, buttonNamed, cleanup, click, jsonResponse, render } from '../test/fakes';

const stored = (job_id: string, extra: Partial<StoredJob> = {}): StoredJob => ({
  job_id, status: 'completed', algorithm: 'ndvi', progress: 100, created_at: '2026-12-01T10:00:00',
  location: 'Fiesole', start_date: '2026-11-01T00:00:00', end_date: '2026-11-30T23:59:59',
  completed_at: '2026-12-01T10:05:00', bbox: null, coverage_pct: 98.4, low_coverage: false, ...extra,
});

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(apiClient, 'getAlgorithms').mockResolvedValue({});
  fetchMock = vi.fn(async () => jsonResponse([
    stored('old'),
    stored('new', { location: null, completed_at: '2026-12-05T10:00:00', coverage_pct: 41, low_coverage: true }),
  ]));
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const props = (extra: Partial<ComponentProps<typeof Sidebar>> = {}): ComponentProps<typeof Sidebar> => ({
  open: true, onClose: () => {}, onOpenJob: vi.fn(), historyKey: 0, selectedBBox: null, onAnalyze: () => {},
  onClear: () => {}, job: null, isLoading: false, error: null, resultLayers: [], onToggleLayer: () => {},
  onToggleVectorLayer: () => {}, onRemoveLayer: () => {}, onLayerOpacity: () => {}, ...extra,
});

async function setup(extra: Partial<ComponentProps<typeof Sidebar>> = {}) {
  const view = render(<Sidebar {...props(extra)} />);
  await advance();
  return view;
}
const tab = (c: Element) => buttonNamed(c, 'Storico PostGIS')!;
const items = (c: Element) => [...c.querySelectorAll('[data-history-job]')];

describe('Sidebar history', () => {
  it('loads when the tab opens, newest first, with the details', async () => {
    const view = await setup();
    expect(tab(view.container).getAttribute('role')).toBe('tab');
    expect(fetchMock).not.toHaveBeenCalled();
    click(tab(view.container));
    await advance();
    expect(tab(view.container).getAttribute('aria-selected')).toBe('true');
    expect(fetchMock.mock.calls[0][0]).toContain('/jobs?limit=50&status=completed');
    expect(items(view.container).map(e => e.getAttribute('data-history-job'))).toEqual(['new', 'old']);
    expect(items(view.container)[0].textContent).toContain('Area senza nome');
    expect(items(view.container)[0].textContent).toContain('parziale');
    expect(items(view.container)[1].textContent).toContain('NDVI · 2026-11-01 → 2026-11-30');
    expect(items(view.container)[1].textContent).toContain('Copertura 98%');
    expect(items(view.container)[1].textContent).not.toContain('parziale');
  });

  it('reloads when a job completes, and opens a job on click', async () => {
    const onOpenJob = vi.fn();
    const view = await setup({ onOpenJob });
    click(tab(view.container));
    await advance();
    view.rerender(<Sidebar {...props({ onOpenJob, historyKey: 1 })} />);
    await advance();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    click(items(view.container)[1]);
    await advance();
    expect(onOpenJob).toHaveBeenCalledWith(expect.objectContaining({ job_id: 'old' }));
  });

  it('says when a job cannot be opened', async () => {
    const view = await setup({ onOpenJob: async () => { throw new Error('Job not found'); } });
    click(tab(view.container));
    await advance();
    click(items(view.container)[0]);
    await advance();
    expect(view.container.querySelector('[role="alert"]')?.textContent).toContain('Job not found');
  });

  it('has loading, empty and error states', async () => {
    fetchMock
      .mockImplementationOnce(() => new Promise(() => {}))
      .mockResolvedValueOnce(jsonResponse([]))
      .mockResolvedValueOnce(jsonResponse({ detail: 'Database unavailable' }, 503));
    const view = await setup();
    click(tab(view.container));
    expect(view.container.textContent).toContain('Caricamento');
    view.rerender(<Sidebar {...props({ historyKey: 1 })} />);
    await advance();
    expect(view.container.textContent).toContain('Nessuna analisi salvata');
    view.rerender(<Sidebar {...props({ historyKey: 2 })} />);
    await advance();
    expect(view.container.textContent).toContain('Database unavailable');
    expect(buttonNamed(view.container, 'Riprova')).toBeTruthy();
  });
});

const layer = (extra: Partial<ResultLayer> = {}): ResultLayer => ({
  id: 'w', tileUrl: '/t', bbox: [1, 2, 3, 4], algorithm: 'ndwi', createdAt: '2026-12-01T10:00:00Z', visible: true, ...extra,
});

describe('Sidebar legend and layer list', () => {
  beforeEach(() => {
    vi.spyOn(apiClient, 'getAlgorithms').mockResolvedValue({
      ndvi: { description: 'v', output_type: 'continuous', required_bands: [] },
      ndwi: { description: 'w', output_type: 'continuous', required_bands: [] },
      flood: { description: 'f', output_type: 'discrete', required_bands: [] },
    });
  });
  const legend = (c: Element) => [...c.querySelectorAll('h3')].find(h => h.textContent!.startsWith('Legenda'))!.textContent;

  it('describes the topmost visible layer, and the form only without one', async () => {
    const view = await setup({ resultLayers: [layer()] });
    expect(view.container.querySelector<HTMLSelectElement>('select')!.value).toBe('ndvi');
    expect(legend(view.container)).toBe('Legenda NDWI');
    view.rerender(<Sidebar {...props({ resultLayers: [layer({ visible: false })] })} />);
    expect(legend(view.container)).toBe('Legenda NDVI');
    view.rerender(<Sidebar {...props({ resultLayers: [layer({ visible: false }), layer({ id: 'f', algorithm: 'flood' })] })} />);
    expect(legend(view.container)).toBe('Legenda Flood');
    view.rerender(<Sidebar {...props({ resultLayers: [layer({ algorithm: 'mndwi' }), layer({ id: 'f', algorithm: 'flood' })] })} />);
    expect(legend(view.container)).toBe('Legenda MNDWI');
  });

  it('tells layers apart by place and period, else by time', async () => {
    const place = 'Fiesole, Florence, Tuscany';
    const view = await setup({ resultLayers: [layer({ location: place, startDate: '2025-09-01', endDate: '2025-09-15' })] });
    expect(view.container.querySelector(`[title="${place} · 2025-09-01 → 2025-09-15"]`)).not.toBeNull();
    view.rerender(<Sidebar {...props({ resultLayers: [layer()] })} />);
    expect(view.container.textContent).toContain(new Date('2026-12-01T10:00:00Z').toLocaleTimeString());
  });
});
