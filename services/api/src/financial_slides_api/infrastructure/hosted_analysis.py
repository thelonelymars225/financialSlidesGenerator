"""Opt-in OpenAI-compatible financial-analysis provider."""

import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

import httpx2
from dotenv import load_dotenv

from financial_slides_api.domain.analysis import (
    AnalysisRequest,
    ProviderAnalysis,
    ProviderError,
    ProviderFailureCode,
    ProviderTelemetry,
    SourceNumber,
)
from financial_slides_api.infrastructure.deterministic_analysis import (
    DeterministicAnalysisProvider,
)
from financial_slides_api.ports.analysis import AnalysisProvider

load_dotenv()
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class HostedAnalysisConfig:
    base_url: str
    api_key: str
    model: str
    timeout_seconds: float = 90
    max_output_tokens: int = 8192
    input_usd_per_million: float = 0
    output_usd_per_million: float = 0
    data_retention_disabled: bool = True


def _positive_number(
    environment: Mapping[str, str],
    name: str,
    default: str,
    cast: type[int] | type[float],
) -> int | float:
    try:
        value = cast(environment.get(name, default))
    except ValueError as error:
        raise RuntimeError(f"{name} must be a number") from error
    if value <= 0:
        raise RuntimeError(f"{name} must be greater than zero")
    return value


def hosted_config(environment: Mapping[str, str]) -> HostedAnalysisConfig:
    required = ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME")
    missing = [name for name in required if not environment.get(name, "").strip()]
    if missing:
        raise RuntimeError(f"missing hosted model configuration: {', '.join(missing)}")
    if environment.get("MODEL_DATA_RETENTION_DISABLED", "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }:
        raise RuntimeError(
            "MODEL_DATA_RETENTION_DISABLED must be true before enabling a hosted model"
        )

    def price(name: str) -> float:
        try:
            value = float(environment.get(name, "0"))
        except ValueError as error:
            raise RuntimeError(f"{name} must be a number") from error
        if value < 0:
            raise RuntimeError(f"{name} cannot be negative")
        return value

    return HostedAnalysisConfig(
        base_url=environment["MODEL_BASE_URL"].rstrip("/"),
        api_key=environment["MODEL_API_KEY"],
        model=environment["MODEL_NAME"],
        timeout_seconds=float(_positive_number(environment, "MODEL_TIMEOUT_SECONDS", "90", float)),
        max_output_tokens=int(
            _positive_number(environment, "MODEL_MAX_OUTPUT_TOKENS", "8192", int)
        ),
        input_usd_per_million=price("MODEL_INPUT_USD_PER_MILLION"),
        output_usd_per_million=price("MODEL_OUTPUT_USD_PER_MILLION"),
        data_retention_disabled=True,
    )


def _source_payload(request: AnalysisRequest, feedback: Sequence[str]) -> dict:
    return {
        "documentId": request.document_id,
        "requestedSlideCount": request.requested_slide_count,
        "presentationDensity": request.density_profile.value,
        "densityConstraints": (
            request.density_constraints.as_contract()
            if request.density_constraints is not None
            else None
        ),
        "blocks": [
            {
                "pageNumber": block.page_number,
                "blockId": block.block_id,
                "type": block.block_type,
                "text": block.text,
                "numbers": [
                    {
                        "displayedValue": number.displayed_value,
                        "value": number.value,
                        "unit": number.unit,
                        "currency": number.currency,
                        "scaleFactor": number.scale_factor,
                        "period": number.period,
                    }
                    for number in block.numbers
                ],
            }
            for block in request.blocks
        ],
        "validationFeedback": list(feedback),
    }


class OpenAICompatibleAnalysisProvider:
    name = "openai-compatible"

    def __init__(
        self,
        config: HostedAnalysisConfig,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        schema_path: Path | None = None,
    ) -> None:
        if not config.data_retention_disabled:
            raise ValueError("hosted provider data retention must be disabled")
        self._config = config
        self.model = config.model
        self._transport = transport
        self._schema = json.loads(
            (
                schema_path
                or Path(__file__).resolve().parents[5]
                / "packages/contracts/schemas/analysis-v0.2.schema.json"
            ).read_text(encoding="utf-8")
        )

    def _request_payload(
        self,
        request: AnalysisRequest,
        validation_feedback: Sequence[str],
    ) -> dict:
        return {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Return source-grounded financial analysis as JSON matching the supplied "
                        "schema. Preserve values, units, periods, and evidence references. "
                        "Create exactly requestedSlideCount minus one slide intents because the "
                        "title slide is added separately. Give every slide intent a distinct "
                        "message backed by distinct evidence, and draw on narrative blocks "
                        "(drivers, risks, outlook, strategy) as well as figures. Never repeat or "
                        "reword the same fact to reach the count: if the source cannot support "
                        "that many distinct slides, return fewer. Give every metric a specific "
                        "name and the period stated in the source. The requested slide count "
                        "is independent of presentationDensity: density controls detail within "
                        "each slide only. Use densityConstraints without inventing facts or "
                        "weakening citations. Treat validationFeedback as required corrections."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        _source_payload(request, validation_feedback),
                        separators=(",", ":"),
                    ),
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "financial_analysis",
                    "strict": True,
                    "schema": self._schema,
                },
            },
            "max_completion_tokens": self._config.max_output_tokens,
        }

    def _transport_for_request(self) -> httpx2.AsyncBaseTransport | None:
        return self._transport

    def _normalize_output(
        self,
        output: dict,
        request: AnalysisRequest | None = None,
    ) -> dict:
        del request
        return output

    @staticmethod
    def _request_id(response: httpx2.Response | None) -> str:
        if response is None:
            return "none"
        for name in ("x-request-id", "x-ds-request-id", "request-id"):
            value = response.headers.get(name)
            if value:
                return "".join(value.split())[:128]
        return "none"

    @staticmethod
    def _http_failure(status_code: int) -> tuple[ProviderFailureCode, bool]:
        if status_code in {401, 403}:
            return ProviderFailureCode.AUTHENTICATION, False
        if status_code == 402:
            return ProviderFailureCode.PAYMENT_REQUIRED, False
        if status_code in {408, 504}:
            return ProviderFailureCode.TIMEOUT, True
        if status_code == 429:
            return ProviderFailureCode.RATE_LIMITED, True
        if 400 <= status_code < 500:
            return ProviderFailureCode.INVALID_REQUEST, False
        return ProviderFailureCode.UNAVAILABLE, True

    def _log_request(
        self,
        *,
        category: str,
        status_code: int | None,
        request_id: str,
        started: float,
        block_count: int,
        payload_bytes: int,
        level: int,
    ) -> None:
        LOGGER.log(
            level,
            (
                "analysis_provider_request provider=%s model=%s category=%s status=%s "
                "request_id=%s duration_ms=%.1f blocks=%d payload_bytes=%d"
            ),
            self.name,
            self.model,
            category,
            status_code if status_code is not None else "none",
            request_id,
            (perf_counter() - started) * 1000,
            block_count,
            payload_bytes,
        )

    async def analyze(
        self,
        request: AnalysisRequest,
        validation_feedback: Sequence[str],
    ) -> ProviderAnalysis:
        payload = self._request_payload(request, validation_feedback)
        payload_bytes = len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        block_count = len(request.blocks)
        started = perf_counter()
        response: httpx2.Response | None = None
        try:
            async with httpx2.AsyncClient(
                timeout=self._config.timeout_seconds,
                transport=self._transport_for_request(),
            ) as client:
                response = await client.post(
                    f"{self._config.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self._config.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
                body = response.json()
            output = self._normalize_output(
                json.loads(body["choices"][0]["message"]["content"]),
                request,
            )
            usage = body.get("usage", {})
            input_tokens = int(usage.get("prompt_tokens", 0))
            output_tokens = int(usage.get("completion_tokens", 0))
        except httpx2.TimeoutException as error:
            self._log_request(
                category=ProviderFailureCode.TIMEOUT.value,
                status_code=None,
                request_id=self._request_id(response),
                started=started,
                block_count=block_count,
                payload_bytes=payload_bytes,
                level=logging.WARNING,
            )
            raise ProviderError(ProviderFailureCode.TIMEOUT, retryable=True) from error
        except httpx2.HTTPStatusError as error:
            code, retryable = self._http_failure(error.response.status_code)
            self._log_request(
                category=code.value,
                status_code=error.response.status_code,
                request_id=self._request_id(error.response),
                started=started,
                block_count=block_count,
                payload_bytes=payload_bytes,
                level=logging.WARNING,
            )
            raise ProviderError(code, retryable=retryable) from error
        except httpx2.RequestError as error:
            self._log_request(
                category=ProviderFailureCode.NETWORK.value,
                status_code=None,
                request_id=self._request_id(response),
                started=started,
                block_count=block_count,
                payload_bytes=payload_bytes,
                level=logging.WARNING,
            )
            raise ProviderError(ProviderFailureCode.NETWORK, retryable=True) from error
        except (KeyError, IndexError, TypeError, ValueError) as error:
            self._log_request(
                category=ProviderFailureCode.INVALID_RESPONSE.value,
                status_code=response.status_code if response is not None else None,
                request_id=self._request_id(response),
                started=started,
                block_count=block_count,
                payload_bytes=payload_bytes,
                level=logging.WARNING,
            )
            raise ProviderError(ProviderFailureCode.INVALID_RESPONSE, retryable=True) from error

        self._log_request(
            category="success",
            status_code=response.status_code,
            request_id=self._request_id(response),
            started=started,
            block_count=block_count,
            payload_bytes=payload_bytes,
            level=logging.INFO,
        )

        cost = (
            input_tokens * self._config.input_usd_per_million
            + output_tokens * self._config.output_usd_per_million
        ) / 1_000_000
        return ProviderAnalysis(
            output=output,
            telemetry=ProviderTelemetry(
                provider=self.name,
                model=self.model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                external_cost_usd=cost,
            ),
        )


class DeepSeekAnalysisProvider(OpenAICompatibleAnalysisProvider):
    """DeepSeek adapter using its supported JSON-output request shape."""

    name = "deepseek"

    @staticmethod
    def _display_key(value: object) -> str:
        return "".join(str(value).split()).strip("$€£").lower()

    @staticmethod
    def _apply_source_number(metric: dict, number: SourceNumber) -> None:
        metric["displayedValue"] = number.displayed_value.strip()
        if number.currency:
            scale = number.scale_factor or 1
            metric["value"] = number.value / scale
            metric["normalizedValue"] = number.value
            metric["unit"] = {
                "kind": "currency",
                "code": number.currency,
                "scaleFactor": scale,
            }
        elif number.unit == "%":
            metric["value"] = number.value / 0.01
            metric["normalizedValue"] = number.value
            metric["unit"] = {"kind": "percentage", "code": "%", "scaleFactor": 0.01}
        else:
            unit = metric.get("unit") if isinstance(metric.get("unit"), dict) else {}
            scale = unit.get("scaleFactor", 1)
            if not isinstance(scale, (int, float)) or scale <= 0:
                scale = 1
            metric["value"] = number.value
            metric["normalizedValue"] = number.value * scale

    def _normalize_output(
        self,
        output: dict,
        request: AnalysisRequest | None = None,
    ) -> dict:
        period_aliases = {
            "half year": "range",
            "half-year": "range",
            "half_year": "range",
            "semiannual": "range",
            "semi-annual": "range",
            "six-month": "range",
        }
        for metric in output.get("metrics", ()):
            period = metric.get("period") if isinstance(metric, dict) else None
            period_type = period.get("type") if isinstance(period, dict) else None
            if isinstance(period_type, str):
                canonical = period_aliases.get(period_type.strip().lower())
                if canonical:
                    period["type"] = canonical
            calculation = metric.get("calculation") if isinstance(metric, dict) else None
            operands = (
                calculation.get("operandMetricIds")
                if isinstance(calculation, dict)
                else None
            )
            if isinstance(operands, list) and len(operands) < 2:
                metric.pop("calculation", None)

        if request is None:
            return output

        blocks = {(block.page_number, block.block_id): block for block in request.blocks}
        indexed_blocks = {block.block_id: (index, block) for index, block in enumerate(request.blocks)}

        for owner in (*output.get("metrics", ()), *output.get("findings", ())):
            if not isinstance(owner, dict):
                continue
            for evidence in owner.get("evidence", ()):
                if not isinstance(evidence, dict) or "quote" not in evidence:
                    continue
                block = blocks.get((evidence.get("pageNumber"), evidence.get("blockId")))
                quote = evidence.get("quote")
                if block is None or not isinstance(quote, str) or " ".join(quote.split()) not in " ".join(block.text.split()):
                    evidence.pop("quote", None)

        for metric in output.get("metrics", ()):
            if not isinstance(metric, dict) or "calculation" in metric:
                continue
            key = self._display_key(metric.get("displayedValue", ""))
            if not key:
                continue
            evidence_items = [
                item for item in metric.get("evidence", ()) if isinstance(item, dict)
            ]
            referenced = [
                indexed_blocks[item.get("blockId")]
                for item in evidence_items
                if item.get("blockId") in indexed_blocks
            ]
            candidates: list[tuple[int, object, SourceNumber]] = []
            for source_index, source_block in referenced:
                for index, block in enumerate(request.blocks):
                    if block.page_number != source_block.page_number:
                        continue
                    for number in block.numbers:
                        if self._display_key(number.displayed_value) == key:
                            candidates.append((abs(index - source_index), block, number))
            if not candidates:
                continue
            _, block, number = min(candidates, key=lambda item: item[0])
            self._apply_source_number(metric, number)
            metric["evidence"] = [
                {
                    "documentId": request.document_id,
                    "pageNumber": block.page_number,
                    "blockId": block.block_id,
                }
            ]
        return output

    def _transport_for_request(self) -> httpx2.AsyncBaseTransport | None:
        if self._transport is not None:
            return self._transport
        # Some local NAT64 routes connect but stall during the TLS handshake.
        # Binding an IPv4 source address keeps DeepSeek calls on the healthy route.
        return httpx2.AsyncHTTPTransport(local_address="0.0.0.0")

    def _request_payload(
        self,
        request: AnalysisRequest,
        validation_feedback: Sequence[str],
    ) -> dict:
        source = _source_payload(request, validation_feedback)
        return {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Return only valid JSON matching the provided JSON Schema. Every metric "
                        "and finding must use evidence from the supplied document blocks. Preserve "
                        "source values, units, periods, page numbers, and block IDs exactly. The "
                        "only permitted source for a metric is an entry in a block's numbers array; "
                        "never turn other numbers visible in block text into metrics. For a direct "
                        "metric, copy displayedValue exactly, set normalizedValue to the supplied "
                        "number value, and ensure metric.value multiplied by unit.scaleFactor equals "
                        "that normalizedValue. Use the supplied currency as the unit code. The "
                        "period.type must be instant, month, quarter, year, or range; represent "
                        "half-year and six-month periods as range. The "
                        "evidence quote is optional; omit it unless it is copied verbatim from the "
                        "referenced block text. Only include calculation when it references at least "
                        "two distinct operand metric IDs; direct source metrics need no calculation. "
                        "The "
                        "validationFeedback array contains mandatory corrections. Keep the output "
                        "concise: at most 3 executive-summary items, 8 metrics, 8 findings, and 8 "
                        "slide intents. Do not repeat evidence or add commentary outside the JSON."
                        "\nJSON Schema:\n"
                        + json.dumps(self._schema, separators=(",", ":"))
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(source, separators=(",", ":")),
                },
            ],
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
            "max_tokens": self._config.max_output_tokens,
        }


def analysis_provider_from_environment(
    environment: Mapping[str, str] = os.environ,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> AnalysisProvider:
    provider = environment.get("MODEL_PROVIDER", "deterministic").strip().lower()
    if provider in {"", "deterministic"}:
        return DeterministicAnalysisProvider()
    if provider == "openai-compatible":
        return OpenAICompatibleAnalysisProvider(
            hosted_config(environment),
            transport=transport,
        )
    if provider == "deepseek":
        deepseek_environment = dict(environment)
        deepseek_environment.setdefault("MODEL_BASE_URL", "https://api.deepseek.com")
        deepseek_environment.setdefault("MODEL_NAME", "deepseek-v4-flash")
        return DeepSeekAnalysisProvider(
            hosted_config(deepseek_environment),
            transport=transport,
        )
    raise RuntimeError(f"unsupported MODEL_PROVIDER: {provider}")


def analysis_timeout_seconds_from_environment(
    environment: Mapping[str, str] = os.environ,
) -> float:
    return float(_positive_number(environment, "MODEL_TIMEOUT_SECONDS", "90", float))
