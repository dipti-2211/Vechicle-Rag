"""Shared Gemini client, sanitized upstream failures and bounded embedding retries."""
import asyncio
import logging
import random
from functools import lru_cache
from time import monotonic

import httpx
from google import genai
from google.genai import types

from app.config import get_settings

logger = logging.getLogger(__name__)


class UpstreamError(RuntimeError):
    def __init__(self, message, status=503, transient=False):
        super().__init__(message)
        self.status = status
        self.transient = transient


def classify(exc):
    code = getattr(exc, 'code', None)
    detail = str(exc).lower()
    if code == 429:
        daily = any(term in detail for term in ('perday', 'per_day', 'per day', 'limit: 0'))
        return UpstreamError('Gemini quota exhausted.' if daily else 'Gemini rate limit reached.', 429, not daily)
    if code in (401, 403) or 'api_key_invalid' in detail:
        return UpstreamError('Gemini credentials were rejected.')
    if code == 404:
        return UpstreamError('Configured Gemini model is unavailable.')
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return UpstreamError('Gemini request timed out.', 504, True)
    if isinstance(exc, httpx.TransportError) or code in (500, 502, 503, 504):
        return UpstreamError('Gemini connection unavailable.', 503, True)
    return UpstreamError('Gemini rejected the request.', 502)


@lru_cache(maxsize=1)
def client():
    settings = get_settings()
    if not settings.gemini_api_key:
        raise UpstreamError('Gemini credentials are missing.')
    async def set_connect_timeout(request):
        # SDK 1.14 passes its scalar timeout on every request. HTTPX hooks run after that.
        request.extensions["timeout"]["connect"] = 8.0

    return genai.Client(api_key=settings.gemini_api_key, http_options=types.HttpOptions(
        timeout=60000, async_client_args={"event_hooks": {"request": [set_connect_timeout]}}))


async def start_generation(call):
    # A network timeout can follow acceptance. Retry only an explicit refusal.
    for attempt in range(3):
        try:
            return await call()
        except Exception as exc:
            failure = classify(exc)
            if getattr(exc, "code", None) not in (429, 503) or not failure.transient or attempt == 2:
                raise failure from None
            logger.warning("generation_retry", extra={"extra_data": {"attempt": attempt+1, "cause": str(failure)}})
            await asyncio.sleep(2**attempt + random.random())


async def embed(inputs):
    settings = get_settings()
    start = monotonic()
    for attempt in range(3):
        try:
            response = await asyncio.wait_for(client().aio.models.embed_content(
                model=settings.gemini_embedding_model,
                contents=[types.Content(parts=[types.Part(text=item)]) for item in inputs],
                config=types.EmbedContentConfig(output_dimensionality=settings.gemini_embedding_dimensions),
            ), 60)
            vectors = [item.values for item in response.embeddings]
            if len(vectors) != len(inputs) or any(len(v) != settings.gemini_embedding_dimensions for v in vectors):
                raise UpstreamError('Embedding response shape mismatch.', 502)
            logger.info('embedding_complete', extra={'extra_data': {'count': len(inputs), 'duration_ms': round((monotonic()-start)*1000)}})
            return vectors
        except UpstreamError:
            raise
        except Exception as exc:
            failure = classify(exc)
            logger.warning('embedding_failure', extra={'extra_data': {'attempt': attempt+1, 'cause': str(failure)}})
            if not failure.transient or attempt == 2:
                raise failure from None
            await asyncio.sleep(2**attempt + random.random())
