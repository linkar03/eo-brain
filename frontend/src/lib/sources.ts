import type { TraceEntry } from '../types';

const JOB_TOOLS = ['launch_analysis', 'rerun_with_different_algorithm'];

/** Where a tool's answer came from, as shown to the user. */
export function sourceLabel({ name, source }: Pick<TraceEntry, 'name' | 'source'>): string {
  if (source === 'mcp_toolbox') return 'MCP Toolbox';
  if (source === 'data_agent_sql') return 'SQL Gate';
  if (source === 'native' && JOB_TOOLS.includes(name)) return 'STAC/Geo';
  return 'EO Brain';
}
