import { useEffect, useState } from 'react';
import { getStatus } from '../api/client';
import type { StatusResponse } from '../types';

export const STATUS_POLL_MS = 30_000;

/** Server state: undefined until the first answer, null while the API does not answer. */
export function useStatus(): StatusResponse | null | undefined {
  const [status, setStatus] = useState<StatusResponse | null>();
  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;
    const poll = async () => {
      let next: StatusResponse | null = null;
      try {
        next = await getStatus(controller.signal);
      } catch {
        // unreachable
      }
      if (controller.signal.aborted) return;
      setStatus(next);
      timer = window.setTimeout(poll, STATUS_POLL_MS);
    };
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, []);
  return status;
}
