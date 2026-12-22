"""Secretless deterministic provider for tests and local development.

It builds a small analysis from labelled, dated figures in the source. A figure
qualifies only when the text around it names what it measures and the source states
its period; the provider never invents a label or a year, and it fails explicitly
when no figure qualifies instead of padding the deck with context-free values.
"""

import json
import re
from calendar import monthrange
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from financial_slides_api.domain.analysis import (
    AnalysisError,
    AnalysisFailureCode,
    AnalysisRequest,
    AnalysisSourceBlock,
    ProviderAnalysis,
    ProviderTelemetry,
    SourceNumber,
    is_scale_statement,
    stated_scale,
    with_stated_scale,
)
from financial_slides_api.domain.facts import cited_text, figure_errors

_QUARTER = re.compile(r"\bQ[1-4]\s+20\d{2}\b", flags=re.IGNORECASE)
_YEAR = re.compile(r"\b(?:FY\s?)?20\d{2}\b", flags=re.IGNORECASE)
_BARE_YEAR = re.compile(r"\W*(?:19|20)\d{2}\W*")
_ORDINAL_QUARTERS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
                     "fourth": 4, "4th": 4}
_WORDED_QUARTER = re.compile(
    r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter(?:\s+(?:of|ended|ending|in))?"
    r"\s+(20\d{2})\b",
    flags=re.IGNORECASE,
)
_WORDED_YEAR = re.compile(
    r"\b(?:twelve months|full[- ]year|fiscal year)(?:\s+(?:of|ended|ending|in))?\s+(20\d{2})\b",
    flags=re.IGNORECASE,
)
_SHORT_QUARTER = re.compile(r"\bQ([1-4])\b(?:\s+(20\d{2})\b)?", flags=re.IGNORECASE)
# A phrase that only says when a figure applies, cut from labels such as
# "Operating costs for the twelve months of 2025".
_PERIOD_PHRASE = re.compile(
    r"\b(?:for|in|during|over|of)\s+the\s+(?:(?:first|second|third|fourth|1st|2nd|3rd|4th)"
    r"\s+quarter|(?:three|six|nine|twelve)\s+months|full[- ]year|year|period)\b.*$",
    flags=re.IGNORECASE,
)
# Figures that compare against another period or state a goal, not the reported value.
_COMPARISON = re.compile(
    r"\b(?:compared|consistent|versus|vs\.?|relative|end of|prior|previous|target)\b",
    flags=re.IGNORECASE,
)
_TARGET_AFTER = re.compile(r"^\W*by\s+20\d{2}\b", flags=re.IGNORECASE)
_CLAUSE_BREAK = re.compile(r"[.;,!?]")
_SEPARATORS = re.compile(r"[|:=()\[\]–—•·*/]+|\s-\s")
_MAX_LABEL_WORDS = 8
_MAX_HEADER_CHARACTERS = 80
_LOWEST_PRIORITY = 5  # analysis-v0.2 caps slide-intent priority at 5
# Words that link a label to its figure ("Revenue increased to $12.4m") rather than
# describe what is measured.
_CONNECTORS = frozenset(
    """
    a about amounted an and approximately are around at by came closed declined
    decreased down ended fell for from grew in increased is nearly of on over
    recorded remained reported reached reaching rose stood the to totaled totalled
    totaling totalling under up was were with
    """.split()
)


def _identifier(value: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value).strip("-")
    return normalized if normalized[:1].isalpha() else f"id-{normalized or 'value'}"


def _period(label: str) -> dict:
    quarter = re.fullmatch(r"Q([1-4])\s+(\d{4})", label, flags=re.IGNORECASE)
    if quarter:
        quarter_number, year = map(int, quarter.groups())
        start_month = (quarter_number - 1) * 3 + 1
        end_month = start_month + 2
        return {
            "type": "quarter",
            "label": label,
            "startDate": date(year, start_month, 1).isoformat(),
            "endDate": date(year, end_month, monthrange(year, end_month)[1]).isoformat(),
        }
    year = int(re.search(r"20\d{2}", label).group(0))
    return {
        "type": "year",
        "label": label,
        "startDate": date(year, 1, 1).isoformat(),
        "endDate": date(year, 12, 31).isoformat(),
    }


def _unit(number: SourceNumber) -> dict:
    if number.currency:
        return {
            "kind": "currency",
            "code": number.currency,
            "scaleFactor": number.scale_factor or 1,
        }
    return {"kind": "percentage", "code": "%", "scaleFactor": 0.01}


def _is_financial(number: SourceNumber) -> bool:
    return bool(number.currency) or number.unit == "%"


def _words(clause: str, keep_connectors: bool = False) -> list[str]:
    clause = _PERIOD_PHRASE.sub(" ", clause)
    clause = _SEPARATORS.sub(" ", _YEAR.sub(" ", _QUARTER.sub(" ", clause)))
    words = clause.split()
    if keep_connectors:
        return words
    while words and words[-1].lower() in _CONNECTORS:
        words.pop()
    while words and words[0].lower() in _CONNECTORS:
        words.pop(0)
    return words


def _has_words(text: str, keep_connectors: bool = False) -> bool:
    return any(len(word) > 1 and word.isalpha() for word in _words(text, keep_connectors))


def _label(segment: str) -> str | None:
    """Turn the words before a figure into a short label, or None if there are none.

    The clause must open like a subject ("Operating costs ..."); a clause that starts
    mid-sentence ("in line with guidance and") describes something else.
    """

    clause = _CLAUSE_BREAK.split(segment)[-1]
    opening = _SEPARATORS.sub(" ", clause).split()
    if not opening or not opening[0][:1].isupper():
        return None
    words = _words(clause)[-_MAX_LABEL_WORDS:]
    if not any(len(word) > 1 and word.isalpha() for word in words):
        return None
    label = " ".join(words)
    return label[:1].upper() + label[1:]


def _quarter_free_years(text: str) -> set[str]:
    without_quarters = _SHORT_QUARTER.sub(" ", _WORDED_QUARTER.sub(" ", text))
    return {match for match in re.findall(r"\b20\d{2}\b", without_quarters)}


def _stated_period(text: str, context: str) -> str | None:
    """Read the period a phrase states, taking a bare quarter's year from its context."""

    worded = _WORDED_QUARTER.search(text)
    if worded:
        return f"Q{_ORDINAL_QUARTERS[worded.group(1).lower()]} {worded.group(2)}"
    worded_year = _WORDED_YEAR.search(text)
    if worded_year:
        return f"FY {worded_year.group(1)}"
    explicit = _YEAR.search(text)
    short = _SHORT_QUARTER.search(text)
    if short and short.group(2):
        return f"Q{short.group(1)} {short.group(2)}"
    if short and not explicit:
        years = _quarter_free_years(context)
        return f"Q{short.group(1)} {years.pop()}" if len(years) == 1 else None
    if explicit:
        return " ".join(explicit.group(0).split()).upper()
    return None


def _unique_year(text: str) -> str | None:
    years = {" ".join(match.split()).upper() for match in _YEAR.findall(text)}
    return years.pop() if len(years) == 1 else None


def _header(block: AnalysisSourceBlock) -> str | None:
    text = " ".join(block.text.split())
    if block.numbers or not text or len(text) > _MAX_HEADER_CHARACTERS:
        return None
    if is_scale_statement(text):
        return None
    return _label(text)


@dataclass(frozen=True)
class _Fact:
    block: AnalysisSourceBlock
    number: SourceNumber
    label: str
    period: str


def _block_facts(block: AnalysisSourceBlock, header: str | None) -> list[_Fact]:
    pending = [
        number
        for number in block.numbers
        if _is_financial(number) and not _BARE_YEAR.fullmatch(number.displayed_value)
    ]
    facts: list[_Fact] = []
    for line in block.text.splitlines() or [block.text]:
        located = []
        cursor = 0
        for number in list(pending):
            position = line.find(number.displayed_value, cursor)
            if position < 0:
                continue
            pending.remove(number)
            located.append((position, number))
            cursor = position + len(number.displayed_value)
        cursor = 0
        lead: str | None = None
        skipping = False  # the figure before was left out, so its companions are too
        for index, (position, number) in enumerate(located):
            segment = line[cursor:position]
            end = position + len(number.displayed_value)
            following = line[end : located[index + 1][0] if index + 1 < len(located) else None]
            cursor = end
            clause = _CLAUSE_BREAK.split(segment)[-1]
            own_label = _label(segment)
            if (
                _COMPARISON.search(clause)
                or _TARGET_AFTER.match(following)
                or (own_label is None and (_has_words(clause, keep_connectors=True) or skipping))
            ):
                # A comparison, a target, or a figure inside a sentence that started
                # elsewhere ("to SAR 11,654 for the third quarter") is not a headline.
                skipping = True
                continue
            skipping = False
            lead = lead or own_label
            # A section header labels only a figure that sits in a labelled row
            # ("Q1 2026 | $2.2m"), not one that opens a wrapped line of prose.
            label = own_label or lead or (header if segment.strip() else None)
            stated = _stated_period(following, line) or _stated_period(segment, line)
            if stated or _SHORT_QUARTER.search(following):
                # The words beside a figure decide its period, as the figure checks
                # read them; a bare "Q4" whose year the line doesn't give stays unset.
                period = stated
            else:
                period = number.period or _unique_year(line) or _unique_year(block.text)
            if label and period:
                facts.append(_Fact(block, number, label, period))
    return facts


def _metric(fact: _Fact) -> dict:
    unit = _unit(fact.number)
    return {
        "name": fact.label,
        "displayedValue": fact.number.displayed_value,
        "value": fact.number.value / unit["scaleFactor"],
        "normalizedValue": fact.number.value,
        "unit": unit,
        "period": _period(fact.period),
    }


def _passes_figure_checks(fact: _Fact, request: AnalysisRequest) -> bool:
    """Keep only figures that pass the same checks as the model's figures."""

    texts = {(block.page_number, block.block_id): block.text for block in request.blocks}
    evidence = [{"pageNumber": fact.block.page_number, "blockId": fact.block.block_id}]
    cited = cited_text(evidence, texts)
    return cited is not None and not figure_errors(_metric(fact), cited)


def _spread_across_pages(facts: list[_Fact], limit: int) -> list[_Fact]:
    """Take facts page by page in turn so one dense page cannot fill the deck."""

    by_page: dict[int, list[_Fact]] = {}
    for fact in facts:
        by_page.setdefault(fact.block.page_number, []).append(fact)
    queues = [by_page[page] for page in sorted(by_page)]
    selected: list[_Fact] = []
    while len(selected) < limit and any(queues):
        for queue in queues:
            if queue and len(selected) < limit:
                selected.append(queue.pop(0))
    order = {id(fact): index for index, fact in enumerate(facts)}
    return sorted(selected, key=lambda fact: order[id(fact)])


class DeterministicAnalysisProvider:
    """Build a grounded KPI for each labelled, dated figure the deck can show."""

    name = "deterministic"
    model = "fixture-v1"

    async def analyze(
        self,
        request: AnalysisRequest,
        validation_feedback: Sequence[str],
    ) -> ProviderAnalysis:
        del validation_feedback
        facts: list[_Fact] = []
        seen: set[tuple[str, str]] = set()
        headers: dict[int, str | None] = {}
        for block in request.blocks:
            for fact in _block_facts(block, headers.get(block.page_number)):
                # One slide per measure and period: the same figure is often stated
                # twice (in two currencies, or in a table and in the narrative).
                key = (fact.label.lower(), fact.period.upper())
                if key not in seen and _passes_figure_checks(fact, request):
                    seen.add(key)
                    facts.append(fact)
            headers[block.page_number] = _header(block) or headers.get(block.page_number)
        facts = _spread_across_pages(facts, request.requested_slide_count - 1)
        if not facts:
            raise AnalysisError(
                AnalysisFailureCode.INSUFFICIENT_EVIDENCE,
                "The source has no labelled, dated financial figures to build slides from.",
            )

        scale = stated_scale(block.text for block in request.blocks)
        metrics, findings, intents = [], [], []
        for index, fact in enumerate(facts, start=1):
            metric = _metric(fact)
            unit = metric["unit"]
            displayed = metric["displayedValue"]
            if fact.number.currency and not fact.number.scale_factor:
                displayed = with_stated_scale(displayed, scale)
            suffix = f"{fact.block.block_id}-{index}"
            metric_id = _identifier(f"metric-{suffix}")
            finding_id = _identifier(f"finding-{suffix}")
            title = f"{fact.label}, {fact.period}"
            evidence = [
                {
                    "documentId": request.document_id,
                    "pageNumber": fact.block.page_number,
                    "blockId": fact.block.block_id,
                }
            ]
            metrics.append(
                {
                    "id": metric_id,
                    "name": fact.label,
                    "displayedValue": displayed,
                    "value": metric["value"],
                    "normalizedValue": metric["normalizedValue"],
                    "unit": unit,
                    "period": _period(fact.period),
                    "evidence": evidence,
                    "confidence": 1,
                }
            )
            findings.append(
                {
                    "id": finding_id,
                    "kind": "fact",
                    "title": title,
                    "statement": (
                        f"{fact.label} was {displayed} in {fact.period}."
                    ),
                    "metricIds": [metric_id],
                    "evidence": evidence,
                    "confidence": 1,
                }
            )
            intents.append(
                {
                    "id": _identifier(f"slide-{suffix}"),
                    "purpose": "kpi",
                    "title": title,
                    "findingIds": [finding_id],
                    "metricIds": [metric_id],
                    "preferredVisual": "kpi",
                    "priority": min(index, _LOWEST_PRIORITY),
                }
            )

        named = list(dict.fromkeys(fact.label for fact in facts))
        listed = ", ".join(named[:3]) + (" and more" if len(named) > 3 else "")
        output = {
            "schemaVersion": "0.2",
            "analysisId": _identifier(f"analysis-{request.document_id}"),
            "sourceDocumentIds": [request.document_id],
            "executiveSummary": [f"Reported figures include {listed}."],
            "metrics": metrics,
            "findings": findings,
            "slideIntents": intents,
        }
        input_tokens = sum(len(item.text.split()) for item in request.blocks)
        output_tokens = max(1, len(json.dumps(output)) // 4)
        return ProviderAnalysis(
            output=output,
            telemetry=ProviderTelemetry(
                provider=self.name,
                model=self.model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            ),
        )
