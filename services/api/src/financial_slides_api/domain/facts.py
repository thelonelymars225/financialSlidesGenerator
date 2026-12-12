"""Check a figure against the words of the report it cites.

The model reads each figure, with its scale, currency and period, from the report.
These checks confirm that what it wrote is actually stated there. They replace the
older rule that a figure had to equal an automatic first reading of the text, which
could pick the wrong period ("Revenue for FY 2025 was $1,240, up from $1,105 in
FY 2024" read $1,240 as FY 2024) and then reject a correct answer.
"""

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_QUARTER = re.compile(r"\bQ\s*([1-4])\b|\b([1-4])\s*Q\b", flags=re.IGNORECASE)
_HALF = re.compile(r"\bH\s*([12])\b|\b([12])\s*H\b", flags=re.IGNORECASE)
_ORDINALS = {1: "first|1st", 2: "second|2nd", 3: "third|3rd", 4: "fourth|4th"}
_CURRENCY_WORDS = {
    "USD": r"\$|\bUSD\b|\bUS\s?dollars?\b|\bdollars?\b",
    "SAR": r"\bSAR\b|\bSR\b|\briyals?\b|\bryals?\b",
    "EUR": r"€|\bEUR\b|\beuros?\b",
    "GBP": r"£|\bGBP\b|\bpounds?\b",
    "AED": r"\bAED\b|\bdirhams?\b",
}
_SCALE_WORDS = {
    1_000: r"\bthousands?\b|['’]000s?\b|\d\s*k\b",
    1_000_000: r"\bmillions?\b|\bmn\b|\bmm\b|\d\s*m\b",
    1_000_000_000: r"\bbillions?\b|\bbn\b|\d\s*b\b",
}


def _search(pattern: str, *texts: str) -> bool:
    return any(re.search(pattern, text, flags=re.IGNORECASE) for text in texts)


def written_number(displayed_value: str) -> tuple[str, float] | None:
    """The number as written in a displayed value, with its digits as text."""

    match = _NUMBER.search(displayed_value)
    if match is None:
        return None
    digits = match.group(0).rstrip(",")
    return digits, float(digits.replace(",", ""))


def number_stated(number: float, text: str) -> bool:
    """True when the text writes this number, with or without thousands separators."""

    return any(
        math.isclose(float(token.rstrip(",").replace(",", "")), number, rel_tol=1e-12)
        for token in _NUMBER.findall(text)
    )


def period_stated(label: str, text: str) -> bool:
    """True when the text states the year, and any quarter or half, of a period label."""

    years = _YEAR.findall(label)
    if not years:
        return " ".join(label.lower().split()) in " ".join(text.lower().split())
    for year in years:
        short = year[2:]
        if not _search(rf"(?<!\d){year}(?!\d)|\bFY\s?['’]?{short}\b", text):
            return False
    quarter = _QUARTER.search(label)
    if quarter:
        number = int(quarter.group(1) or quarter.group(2))
        if not _search(
            rf"\bQ\s*{number}\b|\b{number}\s*Q\b|\b(?:{_ORDINALS[number]})\s+quarter\b",
            text,
        ):
            return False
    half = _HALF.search(label)
    if half:
        number = int(half.group(1) or half.group(2))
        words = "first half|1st half|six months|6M" if number == 1 else "second half|2nd half"
        if not _search(rf"\bH\s*{number}\b|\b(?:{words})\b", text):
            return False
    return True


def currency_stated(code: str, *texts: str) -> bool:
    return _search(_CURRENCY_WORDS.get(code, rf"\b{re.escape(code)}\b"), *texts)


def scale_stated(scale_factor: float, *texts: str) -> bool:
    pattern = next(
        (words for factor, words in _SCALE_WORDS.items() if math.isclose(factor, scale_factor)),
        None,
    )
    return pattern is not None and _search(pattern, *texts)


@dataclass(frozen=True)
class CitedText:
    """The text a figure cites, from the narrowest place to the widest."""

    blocks: tuple[str, ...]
    page: str
    document: str

    @property
    def block(self) -> str:
        return "\n".join(self.blocks)


def figure_errors(metric: dict[str, Any], cited: CitedText) -> tuple[str, ...]:
    """Reasons a direct figure is not stated by the text it cites, as repair feedback."""

    owner = f"metric {metric.get('id', '<unknown>')}"
    displayed = str(metric.get("displayedValue", ""))
    unit = metric.get("unit") or {}
    scale = float(unit.get("scaleFactor") or 1)
    written = written_number(displayed)
    if written is None:
        return (f"{owner} displayedValue must contain the figure as the report writes it",)
    digits, number = written
    errors: list[str] = []

    if not number_stated(number, cited.block):
        errors.append(f"{owner} figure {digits} is not written in its cited block")
    value = float(metric.get("value", math.nan))
    if not math.isclose(abs(value), number, rel_tol=1e-9, abs_tol=1e-9):
        errors.append(
            f"{owner} value must be the number as written ({digits}); "
            "put any thousands, millions or billions in unit.scaleFactor"
        )
    if not math.isclose(
        value * scale,
        float(metric.get("normalizedValue", math.nan)),
        rel_tol=1e-9,
        abs_tol=1e-9,
    ):
        errors.append(f"{owner} normalizedValue must equal value multiplied by unit.scaleFactor")

    kind = unit.get("kind")
    wide = (displayed, cited.block, cited.page, cited.document)
    if kind == "currency" and not currency_stated(str(unit.get("code", "")), *wide):
        errors.append(f"{owner} currency {unit.get('code')} is not stated in the report")
    if kind in {"currency", "count"} and scale > 1 and not scale_stated(scale, *wide):
        errors.append(f"{owner} scale {scale:g} is not stated in the report")
    if kind == "percentage" and not _search(r"%|\bper\s?cent\b", displayed, cited.block):
        errors.append(f"{owner} is not written as a percentage in its cited block")

    label = str((metric.get("period") or {}).get("label", ""))
    # A block that names any year decides the period itself; a block that names
    # none, such as one table row, takes it from the rest of its page.
    scope = cited.block if _YEAR.search(cited.block) else f"{cited.block}\n{cited.page}"
    if not label or not period_stated(label, scope):
        errors.append(f"{owner} period {label!r} is not stated for it in the report")
    return tuple(errors)


def cited_text(
    evidence: Iterable[dict[str, Any]],
    blocks: dict[tuple[int, str], str],
) -> CitedText | None:
    """Gather a figure's cited blocks with their pages and the whole document."""

    cited = [
        (item.get("pageNumber"), blocks[(item.get("pageNumber"), item.get("blockId"))])
        for item in evidence
        if (item.get("pageNumber"), item.get("blockId")) in blocks
    ]
    if not cited:
        return None
    pages = {page for page, _ in cited}
    return CitedText(
        blocks=tuple(text for _, text in cited),
        page="\n".join(text for (page, _), text in blocks.items() if page in pages),
        document="\n".join(blocks.values()),
    )
