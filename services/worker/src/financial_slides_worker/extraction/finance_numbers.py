"""Small deterministic enrichment for financial numeric context."""

from __future__ import annotations

import re
from typing import Any

CURRENCY_CODES = {"USD", "SAR", "AED", "QAR", "KWD", "BHD", "OMR", "EUR", "GBP"}
# U+20C1 is the Saudi riyal sign that newer reports print beside amounts.
CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "\u20c1": "SAR"}
SCALE_FACTORS = {
    "k": 1_000,
    "thousand": 1_000,
    "m": 1_000_000,
    "mn": 1_000_000,
    "million": 1_000_000,
    "b": 1_000_000_000,
    "bn": 1_000_000_000,
    "billion": 1_000_000_000,
}

_NUMBER = re.compile(
    r"(?<!\w)(?P<open>\()?\s*"
    r"(?P<currency>\$|€|£|\u20c1|USD|SAR|AED|QAR|KWD|BHD|OMR|EUR|GBP)?\s*"
    r"(?P<number>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<suffix>%|bn|mn|m|k|b|billion|million|thousand)?\s*"
    r"(?P<close>\))?(?!\w)",
    flags=re.IGNORECASE,
)
_PERIOD_PATTERNS = (
    re.compile(r"\bQ[1-4]\s*20\d{2}\b", flags=re.IGNORECASE),
    re.compile(r"\bFY\s*20\d{2}\b", flags=re.IGNORECASE),
    re.compile(r"\bH[12]\s*20\d{2}\b", flags=re.IGNORECASE),
    re.compile(r"\b6M\s*20\d{2}\b", flags=re.IGNORECASE),
    re.compile(r"\b20\d{2}\b"),
)
_SCALE = re.compile(r"\b(billion|million|thousand|bn|mn|m|k)\b", flags=re.IGNORECASE)
_CURRENCY = re.compile(r"\b(USD|SAR|AED|QAR|KWD|BHD|OMR|EUR|GBP)\b", flags=re.IGNORECASE)


_ORDINAL_QUARTERS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
                     "fourth": 4, "4th": 4}
_WORDED_QUARTER = re.compile(
    r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter(?:\s+(?:of|ended|ending|in))?"
    r"\s+(20\d{2})\b",
    flags=re.IGNORECASE,
)
_WORDED_YEAR = re.compile(
    r"\b(?:twelve months|full[- ]year)(?:\s+(?:of|ended|ending|in))?\s+(20\d{2})\b",
    flags=re.IGNORECASE,
)
_BARE_QUARTER_AFTER = re.compile(
    r"^\W{0,3}(?:(?:for|in)\s+)?Q([1-4])\b(?!\s*20\d{2})", flags=re.IGNORECASE
)
_SENTENCE_BREAK = re.compile(r"[.;](?:\s|$)")
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
# "Three Months Ended Dec 31, 2025", "twelve months ended 31 December 2025"
_MONTHS_ENDED = re.compile(
    r"\b(three|six|nine|twelve)\s+months\s+ended\s+(?:\d{1,2}\s+)?"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?(?:\s+\d{1,2})?,?\s+(20\d{2})\b",
    flags=re.IGNORECASE,
)
# Two-digit fiscal years: "FY 25", "FY25", "4Q 25", "Q4-FY25"
_SHORT_YEAR_QUARTER = re.compile(
    r"\b(?:([1-4])Q|Q([1-4]))[\s-]*(?:FY)?\s*['’]?(\d{2})\b", flags=re.IGNORECASE
)
_SHORT_FISCAL_YEAR = re.compile(r"\bFY\s*['’]?(\d{2})\b", flags=re.IGNORECASE)


def _months_ended_label(span: str, month: int, year: str) -> str:
    if span == "three":
        return f"Q{(month + 2) // 3} {year}"
    if span == "six":
        return f"H{1 if month <= 6 else 2} {year}"
    if span == "nine":
        return f"9M {year}"
    return f"FY {year}"


def _period_matches(text: str) -> list[tuple[int, int, str]]:
    """Every period the text states, with its span, earliest first."""

    found: list[tuple[int, int, str]] = []
    for match in _MONTHS_ENDED.finditer(text):
        month = _MONTHS[match.group(2).lower()[:3]]
        label = _months_ended_label(match.group(1).lower(), month, match.group(3))
        found.append((match.start(), match.end(), label))
    for match in _SHORT_YEAR_QUARTER.finditer(text):
        quarter = match.group(1) or match.group(2)
        found.append((match.start(), match.end(), f"Q{quarter} 20{match.group(3)}"))
    for match in _SHORT_FISCAL_YEAR.finditer(text):
        if not any(start <= match.start() < end for start, end, _ in found):
            found.append((match.start(), match.end(), f"FY 20{match.group(1)}"))
    for match in _WORDED_QUARTER.finditer(text):
        if not any(start <= match.start() < end for start, end, _ in found):
            quarter = _ORDINAL_QUARTERS[match.group(1).lower()]
            found.append((match.start(), match.end(), f"Q{quarter} {match.group(2)}"))
    for match in _WORDED_YEAR.finditer(text):
        if not any(start <= match.start() < end for start, end, _ in found):
            found.append((match.start(), match.end(), f"FY {match.group(1)}"))
    for pattern in _PERIOD_PATTERNS:
        for match in pattern.finditer(text):
            if any(start <= match.start() and match.end() <= end for start, end, _ in found):
                continue
            found.append((match.start(), match.end(), re.sub(r"\s+", " ", match.group(0)).strip()))
    return sorted(found)


def _period(text: str) -> str | None:
    found = _period_matches(text)
    return found[0][2] if found else None


def _figure_period(
    text: str,
    start: int,
    end: int,
    periods: list[tuple[int, int, str]],
    fallback: str | None,
    figure_starts: tuple[int, ...] = (),
) -> str | None:
    """Pick the period stated nearest a figure within its sentence.

    "$104.7 billion (FY 2025) / $25.1 billion (Q4)" gives FY 2025 and Q4 2025, not
    FY 2025 twice; a bare "Q4" takes the year only when the text states one year.
    A period after another figure belongs to that figure: in "Revenue for FY 2025 was
    $1,240, up from $1,105 in FY 2024", $1,240 is FY 2025 and $1,105 is FY 2024.
    """

    bare = _BARE_QUARTER_AFTER.match(text[end:])
    if bare:
        quarters = {label for _, _, label in periods if label.upper().startswith("Q")}
        years = {
            label[-4:]
            for _, _, label in periods
            if not label.upper().startswith("Q")
        }
        return f"Q{bare.group(1)} {years.pop()}" if len(years) == 1 and not quarters else None
    after = [
        label
        for period_start, _, label in periods
        if period_start >= end
        and not _SENTENCE_BREAK.search(text[end:period_start])
        and not any(end <= other < period_start for other in figure_starts)
    ]
    if after:
        return after[0]
    before = [
        label
        for _, period_end, label in periods
        if period_end <= start and not _SENTENCE_BREAK.search(text[period_end:start])
    ]
    return before[-1] if before else fallback


def _currency(text: str) -> str | None:
    for symbol, code in CURRENCY_SYMBOLS.items():
        if symbol in text:
            return code
    match = _CURRENCY.search(text)
    if not match:
        return None
    code = match.group(1).upper()
    return code if code in CURRENCY_CODES else None


def _scale(text: str) -> int | None:
    match = _SCALE.search(text)
    return SCALE_FACTORS.get(match.group(1).lower()) if match else None


def _numbers(text: str, context: str = "") -> list[dict[str, Any]]:
    periods = _period_matches(text)
    distinct = {label for _, _, label in periods}
    fallback = _period(context) if not periods else (distinct.pop() if len(distinct) == 1 else None)
    # Currency and scale words that belong to another figure ("$104.7 billion") are not
    # context for the figures beside it.
    free_text = _NUMBER.sub(" ", text)
    combined = f"{free_text} {context}".strip()
    context_currency = _currency(combined)
    context_scale = _scale(combined)
    occupied_periods = [(start, end) for start, end, _ in periods]
    figure_starts = tuple(
        match.start()
        for match in _NUMBER.finditer(text)
        if not any(
            start <= match.start("number") and match.end("number") <= end
            for start, end in occupied_periods
        )
    )
    values: list[dict[str, Any]] = []

    for match in _NUMBER.finditer(text):
        number_start, number_end = match.span("number")
        number_end -= len(match.group("number")) - len(match.group("number").rstrip(","))
        if any(start <= number_start and number_end <= end for start, end in occupied_periods):
            continue

        suffix = (match.group("suffix") or "").lower()
        displayed = match.group(0).strip()
        if match.group("number").endswith(","):
            # "$1,240, up from" ends the figure at its last digit, not at the comma.
            displayed = displayed.rstrip(", ")
        has_context = bool(
            match.group("currency")
            or suffix
            or context_currency
            or context_scale
            or "," in match.group("number")
            or "." in match.group("number")
            or (match.group("open") and match.group("close"))
        )
        if not has_context:
            continue

        raw_value = float(match.group("number").replace(",", ""))
        if match.group("open") and match.group("close"):
            raw_value = -raw_value

        value: dict[str, Any] = {"displayedValue": displayed, "value": raw_value}
        if suffix == "%":
            value["value"] = raw_value / 100
            value["unit"] = "%"
            value["scaleFactor"] = 0.01
        else:
            scale = SCALE_FACTORS.get(suffix) or context_scale
            currency = _currency(match.group("currency") or "") or context_currency
            if scale:
                value["value"] = raw_value * scale
                value["scaleFactor"] = scale
            if currency:
                value["currency"] = currency
        period = _figure_period(
            text, match.start(), match.end(), periods, fallback, figure_starts
        )
        if period:
            value["period"] = period
        values.append(value)
    return values


def _table_context(cells: list[dict[str, Any]], cell: dict[str, Any], caption: str) -> str:
    row = int(cell["row"])
    column = int(cell["column"])
    above = sorted(
        (
            item
            for item in cells
            if int(item["column"]) == column and int(item["row"]) < row and item.get("text")
        ),
        key=lambda item: int(item["row"]),
        reverse=True,
    )
    left = sorted(
        (
            item
            for item in cells
            if int(item["row"]) == row and int(item["column"]) < column and item.get("text")
        ),
        key=lambda item: int(item["column"]),
        reverse=True,
    )
    # The column's header and the table's corner cell ("(mn)", "SAR million") apply to
    # every value below and beside them, however far down the row is.
    header = above[-1:] if len(above) > 2 else []
    corner = [
        item
        for item in cells
        if int(item["row"]) == 0 and int(item["column"]) == 0 and item.get("text")
        and item is not cell and column > 0
    ]
    parts = [str(item["text"]) for item in (*above[:2], *header, *left[:2], *corner)]
    if caption:
        parts.append(caption)
    return " | ".join(parts)


def enrich_financial_numbers(document: dict[str, Any]) -> dict[str, Any]:
    """Populate v0.1 numeric metadata without replacing extracted text or cells."""

    for page in document.get("pages", ()):
        for block in page.get("blocks", ()):
            if block.get("type") == "text" and not block.get("numericValues"):
                values: list[dict[str, Any]] = []
                for line in str(block.get("text", "")).splitlines() or (str(block.get("text", "")),):
                    values.extend(_numbers(line))
                if values:
                    block["numericValues"] = values
            elif block.get("type") == "table":
                cells = list(block.get("cells", ()))
                caption = str(block.get("caption", ""))
                for cell in cells:
                    if cell.get("numericValue") or not str(cell.get("text", "")).strip():
                        continue
                    values = _numbers(
                        str(cell["text"]),
                        _table_context(cells, cell, caption),
                    )
                    if len(values) == 1:
                        cell["numericValue"] = values[0]
    return document
