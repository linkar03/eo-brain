"""
eo_brain/api/chat_stream.py - The chat reply as NDJSON, one event per line.

The agent runs in a worker thread; its progress events are sent as they
happen, then one "done" or "error" line. The run belongs to the server, not to
the connection: it finishes, and its jobs start, also when the client leaves.
Importing this module needs no FastAPI.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any, AsyncIterator, Callable, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

# Strong references: the event loop keeps only weak ones to its tasks.
_workers: "set[asyncio.Task]" = set()


def _finite(value: Any) -> Any:
    """NaN and Infinity as null: the browser's JSON.parse rejects them."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def ndjson_line(event: Mapping[str, Any]) -> bytes:
    text = json.dumps(_finite(dict(event)), ensure_ascii=False, allow_nan=False, default=str)
    return (text + "\n").encode("utf-8", errors="replace")


def done_event(result: Mapping[str, Any], session_id: str) -> Dict[str, Any]:
    """The closing event: the fields POST /api/chat returns."""
    return {
        "type": "done", "text": result.get("text", ""), "spoken_text": result.get("spoken_text"),
        "job_id": result.get("job_id"), "bbox": result.get("bbox"), "query": result.get("query"),
        "tool_trace": result.get("tool_trace") or [], "skills_loaded": result.get("skills_loaded") or [],
        "model": result.get("model"), "clarify": result.get("clarify"), "session_id": session_id,
    }


def once_per_job(schedule: Callable[[str], None]) -> Callable[[Dict[str, Any]], None]:
    """
    A handler of "job_created" events, to be run on the event loop: ``schedule``
    once per job; a failure to schedule is logged and goes no further.
    """
    scheduled: "set[str]" = set()

    def start(event: Dict[str, Any]) -> None:
        job_id = str(event.get("job_id"))
        if job_id in scheduled:
            return
        scheduled.add(job_id)
        try:
            schedule(job_id)
        except Exception:
            logger.error(f"Could not schedule job {job_id}", exc_info=True)

    return start


async def chat_events(
    chat: Callable[..., Mapping[str, Any]],
    *,
    message: str,
    session_id: str,
    response_mode: str,
    schedule: Callable[[str], None],
    input_mode: str = "text",
) -> AsyncIterator[bytes]:
    """
    Run ``chat`` and yield its events as lines. ``schedule`` is called on the
    event loop for every job the run creates, whether or not anyone is reading.
    """
    loop = asyncio.get_running_loop()
    queue: "asyncio.Queue[Optional[Dict[str, Any]]]" = asyncio.Queue()
    start_job = once_per_job(schedule)

    def forward(event: Dict[str, Any]) -> None:
        if event.get("type") == "job_created":
            start_job(event)
        else:
            queue.put_nowait(event)

    def on_event(event: Dict[str, Any]) -> None:  # called in the worker thread
        loop.call_soon_threadsafe(forward, dict(event))

    async def run_chat() -> Mapping[str, Any]:
        try:
            return await asyncio.to_thread(
                chat, message=message, session_id=session_id, response_mode=response_mode,
                input_mode=input_mode, on_event=on_event,
            )
        finally:
            # A thread that finished at once makes the await return without yielding:
            # let the events it queued go out before the closing line.
            await asyncio.sleep(0)

    async def work() -> None:
        try:
            queue.put_nowait(done_event(await run_chat(), session_id))
        except Exception as e:
            logger.error(f"Agent chat failed: {e}", exc_info=True)
            queue.put_nowait({"type": "error", "detail": f"Agent error: {type(e).__name__}"})
        finally:
            queue.put_nowait(None)

    worker = asyncio.create_task(work())
    _workers.add(worker)
    worker.add_done_callback(_workers.discard)
    while (event := await queue.get()) is not None:
        yield ndjson_line(event)
