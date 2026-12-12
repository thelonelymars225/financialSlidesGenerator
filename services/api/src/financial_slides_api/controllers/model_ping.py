"""TEMPORARY: a button-sized check that the hosted model answers.

The web app's "Test DeepSeek" button calls POST /api/diagnostics/model-ping, which sends
the configured model a tiny prompt and returns its reply, the model name and the
response time, or the exact error. It never returns the API key. Remove this module,
its router in main.py and the web button once the connection has been checked.
"""

import asyncio
import os
import time
from collections.abc import Callable, Mapping

import httpx2
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from financial_slides_api.infrastructure.hosted_analysis import (
    OpenAICompatibleAnalysisProvider,
    analysis_provider_from_environment,
)

PING_PROMPT = "Reply with exactly one word: pong"
PING_TIMEOUT_SECONDS = 30.0
PING_COOLDOWN_SECONDS = 5.0
MAX_ERROR_CHARS = 300


class ModelPingResponse(BaseModel):
    ok: bool
    provider: str
    model: str | None
    reply: str | None
    duration_ms: float | None
    status_code: int | None
    input_tokens: int | None
    output_tokens: int | None
    error: str | None


def _failure(provider: str, model: str | None, error: str, **fields) -> ModelPingResponse:
    values: dict = {
        "ok": False,
        "provider": provider,
        "model": model,
        "reply": None,
        "duration_ms": None,
        "status_code": None,
        "input_tokens": None,
        "output_tokens": None,
        "error": error,
    }
    values.update(fields)
    return ModelPingResponse(**values)


def _redact(text: str, secret: str) -> str:
    if secret:
        text = text.replace(secret, "[redacted]")
    return text[:MAX_ERROR_CHARS]


def _error_detail(response: httpx2.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip() or response.reason_phrase
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    if isinstance(error, str):
        return error
    return str(body)


async def ping_model(
    environment: Mapping[str, str],
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    timer: Callable[[], float] = time.perf_counter,
) -> ModelPingResponse:
    provider_name = environment.get("MODEL_PROVIDER", "deterministic").strip().lower() or (
        "deterministic"
    )
    try:
        provider = analysis_provider_from_environment(environment, transport=transport)
    except RuntimeError as error:
        return _failure(provider_name, None, f"The model is not configured: {error}")
    if not isinstance(provider, OpenAICompatibleAnalysisProvider):
        return _failure(provider_name, None, "No hosted model is configured; MODEL_PROVIDER is "
                        f"{provider_name!r}.")

    config = provider._config
    started = timer()
    try:
        async with httpx2.AsyncClient(
            timeout=min(config.timeout_seconds, PING_TIMEOUT_SECONDS),
            transport=transport,
        ) as client:
            response = await client.post(
                f"{config.base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": config.model,
                    "messages": [{"role": "user", "content": PING_PROMPT}],
                    "max_tokens": 16,
                },
            )
    except httpx2.TimeoutException:
        return _failure(
            provider.name,
            config.model,
            f"The model did not answer within {min(config.timeout_seconds, PING_TIMEOUT_SECONDS):.0f}"
            " seconds.",
            duration_ms=(timer() - started) * 1000,
        )
    except httpx2.HTTPError as error:
        return _failure(
            provider.name,
            config.model,
            _redact(f"Could not reach {config.base_url}: {type(error).__name__}: {error}",
                    config.api_key),
            duration_ms=(timer() - started) * 1000,
        )
    duration_ms = (timer() - started) * 1000

    if response.status_code >= 400:
        return _failure(
            provider.name,
            config.model,
            _redact(f"HTTP {response.status_code}: {_error_detail(response)}", config.api_key),
            duration_ms=duration_ms,
            status_code=response.status_code,
        )
    try:
        body = response.json()
        reply = str(body["choices"][0]["message"]["content"]).strip()
    except (ValueError, KeyError, IndexError, TypeError):
        return _failure(
            provider.name,
            config.model,
            "The model answered, but not in the expected chat-completion format.",
            duration_ms=duration_ms,
            status_code=response.status_code,
        )
    usage = body.get("usage") or {}
    return ModelPingResponse(
        ok=True,
        provider=provider.name,
        model=str(body.get("model") or config.model),
        reply=_redact(reply, config.api_key),
        duration_ms=duration_ms,
        status_code=response.status_code,
        input_tokens=usage.get("prompt_tokens"),
        output_tokens=usage.get("completion_tokens"),
        error=None,
    )


def model_ping_router(
    environment: Mapping[str, str] = os.environ,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> APIRouter:
    router = APIRouter(prefix="/diagnostics", tags=["diagnostics"])
    lock = asyncio.Lock()
    last_ping: list[float] = []

    @router.post("/model-ping", response_model=ModelPingResponse)
    async def model_ping() -> ModelPingResponse:
        # Each press makes one paid model call, so presses are spaced out.
        async with lock:
            now = clock()
            if last_ping and now - last_ping[-1] < PING_COOLDOWN_SECONDS:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Wait a few seconds before testing the model again.",
                )
            last_ping[:] = [now]
        return await ping_model(environment, transport=transport)

    return router
