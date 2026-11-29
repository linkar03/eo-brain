// @vitest-environment happy-dom
// A link to a job (?job=<id>, the view_url of the MCP endpoint) opens it on the
// map once it completes, like a chat result; a bad link says why it shows nothing.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { JobLink, jobFromSearch } from './JobLink';
import { API_BASE } from '../api/config';

const JOB = '0b8a1f52-3c4d-4e5f-8a9b-1c2d3e4f5a6b';
const BBOX = [11.15, 43.72, 11.33, 43.83];

let container: HTMLDivElement;
let root: Root | undefined;
let fetchMock: ReturnType<typeof vi.fn>;

function reply(status: number, body: unknown = {}) {
  return Promise.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });
}

function job(status: string, extra: Record<string, unknown> = {}) {
  return reply(200, { job_id: JOB, status, progress: 0, message: null, result: null, ...extra });
}

async function render(search: string, onJobCompleted = vi.fn(), onFlyTo = vi.fn()) {
  container = document.createElement('div');
  document.body.appendChild(container);
  const created = createRoot(container);
  root = created;
  await act(async () => {
    created.render(<JobLink search={search} onJobCompleted={onJobCompleted} onFlyTo={onFlyTo} />);
  });
  return { onJobCompleted, onFlyTo };
}

async function wait(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

const banner = () => container.querySelector<HTMLElement>('[data-job-link]');

beforeEach(() => {
  vi.useFakeTimers();
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  if (root) {
    const rendered = root;
    act(() => rendered.unmount());
    container.remove();
    root = undefined;
  }
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('jobFromSearch', () => {
  it('reads the job parameter', () => {
    expect(jobFromSearch(`?job=${JOB}`)).toBe(JOB);
    expect(jobFromSearch('?foo=1')).toBeNull();
    expect(jobFromSearch('')).toBeNull();
  });
});

describe('JobLink', () => {
  it('waits while the job is pending or running, then adds its layer and flies to it', async () => {
    const result = { tile_url: '/tiles/x/{z}/{x}/{y}.png', bbox: BBOX, coverage: { low_coverage: false } };
    fetchMock
      .mockReturnValueOnce(job('pending'))
      .mockReturnValueOnce(job('processing', { progress: 40, message: 'Loading scenes' }))
      .mockReturnValueOnce(job('completed', { progress: 100, result, message: 'Done: 98% of the area covered.' }));
    const { onJobCompleted, onFlyTo } = await render(`?job=${JOB}`);

    expect(fetchMock).toHaveBeenCalledWith(`${API_BASE}/jobs/${JOB}`);
    expect(banner()?.dataset.jobLink).toBe('waiting');
    expect(banner()?.querySelector('[data-job-status]')?.getAttribute('data-job-status')).toBe('pending');

    await wait(2000);
    expect(banner()?.textContent).toContain('40%');
    expect(banner()?.textContent).toContain('Loading scenes');
    expect(onJobCompleted).not.toHaveBeenCalled();

    await wait(2000);
    expect(onJobCompleted).toHaveBeenCalledOnce();
    expect(onJobCompleted).toHaveBeenCalledWith(JOB, result);
    expect(onFlyTo).toHaveBeenCalledWith(BBOX);
    expect(banner()?.dataset.jobLink).toBe('completed');
    expect(banner()?.textContent).toContain('Done: 98% of the area covered.');

    await wait(10000);
    expect(fetchMock).toHaveBeenCalledTimes(3);   // polling stopped
  });

  it('says so when the job does not exist, and stops', async () => {
    fetchMock.mockReturnValue(reply(404, { detail: 'Job not found' }));
    const { onJobCompleted } = await render(`?job=${JOB}`);
    expect(banner()?.dataset.jobLink).toBe('error');
    expect(banner()?.textContent).toContain('was not found');
    await wait(10000);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(onJobCompleted).not.toHaveBeenCalled();
  });

  it('shows the message of a failed job and adds nothing', async () => {
    fetchMock.mockReturnValue(job('failed', { message: 'No usable scene in the period.' }));
    const { onJobCompleted, onFlyTo } = await render(`?job=${JOB}`);
    expect(banner()?.dataset.jobLink).toBe('failed');
    expect(banner()?.textContent).toContain('No usable scene in the period.');
    expect(onJobCompleted).not.toHaveBeenCalled();
    expect(onFlyTo).not.toHaveBeenCalled();
  });

  it('keeps trying while the API is unreachable', async () => {
    fetchMock
      .mockReturnValueOnce(Promise.reject(new TypeError('Failed to fetch')))
      .mockReturnValueOnce(job('completed', { result: { tile_url: '/t', bbox: BBOX } }));
    const { onJobCompleted } = await render(`?job=${JOB}`);
    expect(onJobCompleted).not.toHaveBeenCalled();
    await wait(2000);
    expect(onJobCompleted).toHaveBeenCalledOnce();
  });

  it('rejects a link that names no valid job ID without calling the API', async () => {
    await render('?job=not-a-job');
    expect(banner()?.dataset.jobLink).toBe('error');
    expect(banner()?.textContent).toContain('does not name a valid job ID');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('renders nothing and calls nothing without a job link', async () => {
    await render('');
    expect(banner()).toBeNull();
    await wait(5000);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('can be dismissed', async () => {
    fetchMock.mockReturnValue(job('failed', { message: 'x' }));
    await render(`?job=${JOB}`);
    await act(async () => { container.querySelector<HTMLButtonElement>('button[aria-label="Dismiss"]')!.click(); });
    expect(banner()).toBeNull();
  });
});
