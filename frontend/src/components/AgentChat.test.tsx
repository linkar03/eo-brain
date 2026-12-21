// @vitest-environment happy-dom
// The chat drawer driven by the real chat state, against a scripted backend.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { AgentChat, DEMO_CHIPS } from './AgentChat';
import { JobStatusBadge } from './JobStatusBadge';
import { useAgentChat, type AgentChatOptions, type ChatMessage } from '../hooks/useAgentChat';
import {
  advance, buttonNamed, change, cleanup, click, doneEvent, jsonResponse, keyboard, liveStream, ndjson, render,
} from '../test/fakes';

let fetchMock: ReturnType<typeof vi.fn>;
let replies: Response[];
let listened: ChatMessage[];

beforeEach(() => {
  vi.useFakeTimers();
  replies = [];
  listened = [];
  fetchMock = vi.fn(async (url: string) => {
    if (url.includes('/api/chat/stream')) return replies.shift()!;
    const id = url.split('/jobs/')[1];
    return jsonResponse({ job_id: id, status: 'completed', progress: 100, message: `Done ${id}`, result: null });
  });
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function Harness(options: AgentChatOptions) {
  const chat = useAgentChat(options);
  const [draft, setDraft] = useState('');
  return (
    <AgentChat
      open onClose={() => {}} messages={chat.messages} busy={chat.busy} lang="it"
      draft={draft} onDraftChange={setDraft}
      onSendDraft={() => { if (chat.send(draft)) setDraft(''); }}
      onSend={text => { chat.send(text); }}
      onListen={m => listened.push(m)}
    />
  );
}

const textarea = (c: Element) => c.querySelector<HTMLTextAreaElement>('textarea')!;
const body = (call: number) => JSON.parse(
  fetchMock.mock.calls.filter(c => String(c[0]).includes('/api/chat/stream'))[call][1].body);

async function type(c: Element, text: string) {
  change(textarea(c), text);
  keyboard('keydown', 'Enter', {}, textarea(c));
  await advance();
}

describe('AgentChat', () => {
  it('shows each finished step while the reply streams, then the reply', async () => {
    const stream = liveStream();
    replies.push(stream.response);
    const { container } = render(<Harness />);
    await type(container, 'analisi salvate');
    const activity = () => container.querySelector('[data-role="assistant"] [role="status"]')?.textContent;
    expect(activity()).toBe('Thinking...');
    stream.event({ type: 'skill', name: 'eo-postgis-analytics', level: 'L2' });
    await advance();
    expect(activity()).toBe('Skill eo-postgis-analytics loaded');
    stream.event({ type: 'tool', name: 'run_catalog_query', source: 'mcp_toolbox', ok: true, ms: 11 });
    await advance();
    expect(activity()).toBe('MCP Toolbox answered in 11 ms');
    stream.event(doneEvent({ text: 'Ecco **due** analisi. [JOB_CREATED:x]' }));
    stream.end();
    await advance();
    expect(activity()).toBeUndefined();
    expect(container.querySelector('[data-role="assistant"] strong')?.textContent).toBe('due');
    expect(container.textContent).not.toContain('JOB_CREATED');
    expect(container.querySelectorAll('[data-role="assistant"]')).toHaveLength(1);
    click(buttonNamed(container, 'Ascolta'));
    expect(listened[0].text).toContain('Ecco');
  });

  it('opens the inspector with skills, tools, model and the rows as sent', async () => {
    replies.push(ndjson([doneEvent({
      skills_loaded: ['eo-postgis-analytics', 'eo-postgis-analytics/references/schema.md'],
      tool_trace: [
        { name: 'run_catalog_query', source: 'mcp_toolbox', ok: true, ms: 11, args_summary: "query='x'" },
        { name: 'query_database', source: 'data_agent_sql', ok: false, ms: 5 },
        { name: 'launch_analysis', source: 'native', ok: true, ms: 900 },
        { name: 'get_job_status', source: 'native', ok: true, ms: 2 },
      ],
      model: 'gemini-x',
      query: { sql: 'SELECT 1', tool: 'list_recent_analyses', params: { limit_rows: 2 }, columns: ['place', 'pct'],
        rows: [['Fiesole', 45.5], ['Pisa', null]], row_count: 2, truncated: true },
    })]));
    const { container } = render(<Harness />);
    await type(container, 'q');

    const inspector = buttonNamed(container, 'Agent Inspector')!;
    expect(inspector.getAttribute('aria-expanded')).toBe('true');   // there are rows
    const text = container.textContent!;
    for (const expected of ['L2 eo-postgis-analytics', 'L3 eo-postgis-analytics · schema.md', 'MCP Toolbox',
      'SQL Gate', 'STAC/Geo', 'EO Brain', 'failed', '11 ms', 'gemini-x', '2 rows (truncated)', 'SELECT 1',
      'list_recent_analyses {"limit_rows":2}']) {
      expect(text).toContain(expected);
    }
    expect([...container.querySelectorAll('td')].map(td => td.textContent)).toEqual(['Fiesole', '45.5', 'Pisa', '-']);
    expect(container.querySelector('li[title="query=\'x\'"]')).not.toBeNull();
    click(inspector);
    expect(container.querySelector('table')).toBeNull();
  });

  it('keeps the inspector closed without rows', async () => {
    replies.push(ndjson([doneEvent({ model: 'm' })]));
    const { container } = render(<Harness />);
    await type(container, 'q');
    expect(buttonNamed(container, 'Agent Inspector')!.getAttribute('aria-expanded')).toBe('false');
  });

  it('follows two jobs of one message, one badge each, and done.job_id adds no third', async () => {
    replies.push(ndjson([
      { type: 'ui', bbox: [1, 2, 3, 4], job_id: 'a', load_layer: null },
      { type: 'ui', bbox: [5, 6, 7, 8], job_id: 'b', load_layer: null },
      doneEvent({ job_id: 'a', bbox: [1, 2, 3, 4] }),
    ]));
    const onJobCompleted = vi.fn(), onFlyTo = vi.fn();
    const { container } = render(<Harness onJobCompleted={onJobCompleted} onFlyTo={onFlyTo} />);
    await type(container, 'due analisi');
    const badges = () => [...container.querySelectorAll('[data-job-status]')].map(e => e.getAttribute('data-job-status'));
    expect(badges()).toEqual(['pending', 'pending']);
    expect(onFlyTo.mock.calls.map(c => c[0])).toEqual([[1, 2, 3, 4], [5, 6, 7, 8]]);
    await advance(2000);
    expect(badges()).toEqual(['completed', 'completed']);
    expect(onJobCompleted.mock.calls.map(c => c[0])).toEqual(['a', 'b']);
  });

  it('offers vegetation or water and sends the choice as typed text', async () => {
    const clarify = { kind: 'index', heard: 'ndvi', options: ['ndvi', 'ndwi'] };
    replies.push(ndjson([doneEvent({ text: 'Vegetazione o acqua?', clarify })]), ndjson([doneEvent()]));
    const { container } = render(<Harness voiceOn />);
    await type(container, 'NDVI Fiesole');
    click(buttonNamed(container, 'Acqua (NDWI)'));
    await advance();
    expect(body(1)).toEqual({ message: 'Acqua (NDWI)', session_id: 's1', response_mode: 'text', input_mode: 'text' });
    expect(buttonNamed(container, 'Acqua (NDWI)')).toBeUndefined();   // answered
  });

  it('sends with Enter, keeps Shift+Enter for a new line, and one request at a time', async () => {
    replies.push(liveStream().response);
    const { container } = render(<Harness />);
    change(textarea(container), 'a');
    keyboard('keydown', 'Enter', { shiftKey: true }, textarea(container));
    expect(fetchMock).not.toHaveBeenCalled();
    await type(container, 'a');
    await type(container, 'b');
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(textarea(container).value).toBe('b');
  });

  it('offers demo requests on an empty chat', async () => {
    replies.push(ndjson([doneEvent()]));
    const { container } = render(<Harness />);
    expect(container.querySelectorAll('[data-demo-chip]')).toHaveLength(DEMO_CHIPS.length);
    click(container.querySelector('[data-demo-chip]'));
    await advance();
    expect(body(0).message).toBe(DEMO_CHIPS[0]);
    expect(container.querySelectorAll('[data-demo-chip]')).toHaveLength(0);
  });

  it('shows the server detail when the stream fails', async () => {
    replies.push(ndjson([{ type: 'error', detail: 'Agent error: ValueError' }]));
    const { container } = render(<Harness />);
    await type(container, 'x');
    expect(container.textContent).toContain('Agent error: ValueError');
  });

  it('says so when the server is unreachable', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    const { container } = render(<Harness />);
    await type(container, 'x');
    expect(container.textContent).toContain('Unable to reach the server');
  });
});

describe('job status badge', () => {
  function badge(props: Parameters<typeof JobStatusBadge>[0]) {
    return render(<JobStatusBadge {...props} />).container.querySelector<HTMLElement>('[data-job-status]')!;
  }

  it('shows the completion message with the coverage', () => {
    const el = badge({ status: 'completed', progress: 100,
      message: 'Completed: cloud-free data covers 99.9% of the requested area.' });
    expect(el.dataset.jobStatus).toBe('completed');
    expect(el.textContent).toContain('Map updated');
    expect(el.textContent).toContain('covers 99.9% of the requested area');
  });

  it('flags a low-coverage result and shows its reason', () => {
    const el = badge({ status: 'completed', progress: 100, lowCoverage: true,
      message: 'Completed with partial coverage: only 5.3% of the requested area.' });
    expect(el.dataset.jobStatus).toBe('partial');
    expect(el.textContent).toContain('Map updated: partial coverage');
    expect(el.textContent).toContain('only 5.3%');
  });

  it('shows why a job failed', () => {
    const el = badge({ status: 'failed', progress: 30, message: 'No cloud-free pixels over the requested area' });
    expect(el.textContent).toContain('Failed');
    expect(el.textContent).toContain('No cloud-free pixels');
  });

  it('shows progress messages only while running', () => {
    const el = badge({ status: 'processing', progress: 40, message: 'Loading 8 scenes...' });
    expect(el.textContent).toContain('40%');
    expect(el.textContent).toContain('Loading 8 scenes...');
  });
});
