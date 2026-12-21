"""
eo_brain/api/voice_models.py - What speech-to-text and text-to-speech share.

Model ids come from the environment only. A request walks a chain of models;
one that ran out of quota goes to the back of the chain for a while.
Importing this module needs neither FastAPI nor google-genai.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

_client: Any = None
_client_lock = threading.Lock()


class VoiceError(Exception):
    """A voice request that cannot be served: the HTTP status and a message safe to show."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def model_ids(*names: str, env: Optional[Mapping[str, str]] = None) -> List[str]:
    """The model ids in the environment variables ``names``, in order and without duplicates."""
    env = os.environ if env is None else env
    ids = ((env.get(name) or "").strip().removeprefix("models/") for name in names)
    return [m for m in dict.fromkeys(ids) if m]


def api_key_set() -> bool:
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


def voice_client() -> Any:
    """The google-genai client for the speech models, built once."""
    global _client
    with _client_lock:
        if _client is None:
            from google import genai  # lazy: optional dependency
            from google.genai import types

            # v1beta: on the default version (v1) the speech models answer 404 or reject
            # speechConfig. One attempt, so that the fallback model gets its turn at once.
            _client = genai.Client(
                api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
                http_options=types.HttpOptions(
                    api_version="v1beta", timeout=15_000,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        return _client


class Cooldown:
    """Models that ran out of quota are tried last until their cooldown ends."""

    COOLDOWN_S = 600.0

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._until: Dict[str, float] = {}

    def ordered(self, models: Sequence[str]) -> List[str]:
        """The models not cooling down first. None is dropped: a cooling model beats no answer."""
        now = self._clock()
        return sorted(models, key=lambda m: self._until.get(m, now) > now)

    def failed(self, kind: str, model: str, exc: BaseException) -> None:
        # Type and code only: an SDK error's text can quote the request.
        code = getattr(exc, "code", None)
        code = code if isinstance(code, int) else None
        logger.warning(f"{kind} model {model} failed: {type(exc).__name__} code={code}")
        if code == 429 or "RESOURCE_EXHAUSTED" in str(exc):
            self._until[model] = self._clock() + self.COOLDOWN_S

    def clear(self) -> None:
        self._until.clear()
