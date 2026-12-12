"""Checks that the deployed app really sends reports to DeepSeek.

This test calls a running API, so it is skipped unless LIVE_API_BASE_URL is set:

    LIVE_API_BASE_URL=https://financialslidesgenerator-production.up.railway.app \
        uv run pytest services/api/tests/test_live_deepseek.py -s

`/health` only shows that a model is configured. This test goes further: it builds a
small deck from a made-up report and checks that the slides came from a DeepSeek answer
that passed the app's checks, not from the deterministic fallback. The app records the
provider only after DeepSeek answers successfully, and a failed DeepSeek call fails the
job rather than switching providers.

It needs no API key. The report is fictional, so nothing real is sent to the model.
"""

import os
import time
import uuid

import httpx2
import pytest

BASE_URL = os.environ.get("LIVE_API_BASE_URL", "").rstrip("/")
OWNER = {"X-Owner-ID": "live-deepseek-check"}
EXPECTED_PROVIDER = os.environ.get("LIVE_EXPECTED_PROVIDER", "deepseek")

# Slide-job failure codes that mean the model was never reached or never answered.
# Other failures, like analysis_ungrounded_output, come after the model answered.
CONNECTION_FAILURES = {
    "analysis_authentication_failed",
    "analysis_payment_required",
    "analysis_rate_limited",
    "analysis_invalid_request",
    "analysis_timeout",
    "analysis_network_failure",
    "analysis_provider_failure",
}

pytestmark = pytest.mark.skipif(not BASE_URL, reason="LIVE_API_BASE_URL is not set")

# One figure and one period per line: this checks the connection, not how the app reads
# comparisons like "up from $1,105 in FY 2024".
REPORT = """Northwind Trading Company - FY 2025 results (fictional sample report)
All amounts in millions of US dollars unless otherwise stated.

FY 2025 revenue was $1,240 as volumes grew in all regions.
FY 2025 operating profit was $310 as costs grew more slowly than sales.
FY 2025 net income was $214.
FY 2025 operating cash flow was $356.
FY 2025 capital expenditure was $122.
FY 2025 free cash flow was $234 and funded the dividend.
Management expects higher capital expenditure in the next year to add two warehouses.
"""


def _wait(client: httpx2.Client, path: str, done: set[str], timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        response = client.get(path)
        response.raise_for_status()
        body = response.json()
        if body["status"] in done:
            return body
        if time.monotonic() > deadline:
            pytest.fail(f"{path} still {body['status']} after {timeout:.0f}s")
        time.sleep(3)


def test_the_deployed_app_builds_slides_from_a_deepseek_answer() -> None:
    with httpx2.Client(base_url=BASE_URL, headers=OWNER, timeout=60) as client:
        health = client.get("/health").json()
        print(f"health: {health}")
        assert health["analysis_provider"] == EXPECTED_PROVIDER
        assert health["analysis_ready"] is True

        created = client.post(
            "/api/jobs",
            json={
                "input_mode": "text",
                "source_text": REPORT,
                "deck_purpose": "management-review",
                "slide_count": 4,
                "request_key": f"live-check-{uuid.uuid4()}",
            },
        )
        created.raise_for_status()
        extraction_id = created.json()["id"]
        slide_job_id = None
        try:
            extraction = _wait(
                client,
                f"/api/jobs/{extraction_id}",
                {"succeeded", "failed", "cancelled"},
                timeout=180,
            )
            assert extraction["status"] == "succeeded", extraction

            started = client.post(
                f"/api/jobs/{extraction_id}/slides",
                json={"deck_type": "management-review", "density": "concise"},
            )
            started.raise_for_status()
            slide_job_id = started.json()["id"]
            job = _wait(
                client,
                f"/api/slide-jobs/{slide_job_id}",
                {"succeeded", "failed"},
                timeout=300,
            )
            analysis = job["analysis"]
            print(f"slide job: status={job['status']} failure={job['failure']}")
            print(f"analysis: {analysis}")

            failure = job["failure"] or {}
            assert failure.get("code") not in CONNECTION_FAILURES, (
                f"the app could not reach {EXPECTED_PROVIDER}: {failure}"
            )
            assert job["status"] == "succeeded", (
                f"{EXPECTED_PROVIDER} answered, but the app rejected its answer: {failure}"
            )
            assert analysis is not None
            assert analysis["mode"] == "hosted"
            assert analysis["provider"] == EXPECTED_PROVIDER
            assert analysis["fallback_used"] is False
            assert analysis["provider_calls"] >= 1
        finally:
            if slide_job_id:
                client.delete(f"/api/slide-jobs/{slide_job_id}/output")
            client.delete(f"/api/jobs/{extraction_id}/data")
