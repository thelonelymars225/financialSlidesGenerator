"""TEMPORARY: tests for the "Test DeepSeek" button's endpoint. Remove with it."""

import asyncio
import json

import httpx2
from fastapi import FastAPI
from fastapi.testclient import TestClient

from financial_slides_api.controllers.model_ping import model_ping_router, ping_model
from financial_slides_api.main import create_app

SECRET = "sk-test-secret"
DEEPSEEK = {
    "MODEL_PROVIDER": "deepseek",
    "MODEL_API_KEY": SECRET,
    "MODEL_DATA_RETENTION_DISABLED": "true",
}


def _transport(handler) -> httpx2.MockTransport:
    return httpx2.MockTransport(handler)


def _ping(handler, environment=DEEPSEEK):
    return asyncio.run(ping_model(environment, transport=_transport(handler)))


def test_a_reply_from_deepseek_reports_connected() -> None:
    sent = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(
            200,
            json={
                "model": "deepseek-v4-flash",
                "choices": [{"message": {"content": " pong "}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 1},
            },
        )

    result = _ping(handler)

    assert result.ok is True
    assert result.provider == "deepseek"
    assert result.model == "deepseek-v4-flash"
    assert result.reply == "pong"
    assert result.status_code == 200
    assert (result.input_tokens, result.output_tokens) == (12, 1)
    assert result.duration_ms is not None and result.duration_ms >= 0
    assert str(sent[0].url) == "https://api.deepseek.com/chat/completions"
    assert sent[0].headers["Authorization"] == f"Bearer {SECRET}"
    assert json.loads(sent[0].content)["model"] == "deepseek-v4-flash"


def test_a_rejected_key_shows_the_exact_error_without_the_key() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            401,
            json={"error": {"message": f"Authentication Fails, key {SECRET} is invalid"}},
        )

    result = _ping(handler)

    assert result.ok is False
    assert result.status_code == 401
    assert result.error == "HTTP 401: Authentication Fails, key [redacted] is invalid"
    assert SECRET not in result.model_dump_json()


def test_an_unreachable_model_reports_the_network_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    result = _ping(handler)

    assert result.ok is False
    assert result.status_code is None
    assert "Could not reach https://api.deepseek.com" in (result.error or "")
    assert "ConnectError" in (result.error or "")


def test_a_timeout_is_reported_as_one() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    result = _ping(handler)

    assert result.ok is False
    assert "did not answer within" in (result.error or "")


def test_an_unexpected_answer_is_not_called_connected() -> None:
    result = _ping(lambda request: httpx2.Response(200, json={"unexpected": True}))

    assert result.ok is False
    assert result.status_code == 200
    assert "expected chat-completion format" in (result.error or "")


def test_no_hosted_model_means_no_call() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("no model call expected")

    result = _ping(handler, environment={"MODEL_PROVIDER": "deterministic"})

    assert result.ok is False
    assert result.provider == "deterministic"
    assert "No hosted model is configured" in (result.error or "")


def test_a_missing_key_is_reported_as_configuration() -> None:
    result = _ping(lambda request: httpx2.Response(500),
                   environment={"MODEL_PROVIDER": "deepseek"})

    assert result.ok is False
    assert "not configured" in (result.error or "")
    assert "MODEL_API_KEY" in (result.error or "")


def test_the_endpoint_spaces_out_presses() -> None:
    now = [100.0]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

    application = FastAPI()
    application.include_router(
        model_ping_router(DEEPSEEK, transport=_transport(handler), clock=lambda: now[0]),
        prefix="/api",
    )
    client = TestClient(application)

    assert client.post("/api/diagnostics/model-ping").json()["ok"] is True
    assert client.post("/api/diagnostics/model-ping").status_code == 429
    now[0] += 6
    assert client.post("/api/diagnostics/model-ping").status_code == 200


def test_the_app_serves_the_endpoint() -> None:
    client = TestClient(create_app({"MODEL_PROVIDER": "deterministic"}))

    response = client.post("/api/diagnostics/model-ping")

    assert response.status_code == 200
    assert response.json()["ok"] is False
