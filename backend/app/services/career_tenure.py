"""Career dates from master-CV employment periods.

Job dates are still parsed for tech-era checks. The professional summary
does not state a year count, a career span, or employment dates.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

_RANGE_SPLIT_RE = re.compile(r"\s*(?:[-–—]|to)\s*", re.IGNORECASE)
_PRESENT_RE = re.compile(r"^(present|current|now|ongoing)$", re.IGNORECASE)
_NUMERIC_DATE_RE = re.compile(r"^(0?[1-9]|1[0-2])/((?:19|20)\d{2})$")
_YEAR_ONLY_RE = re.compile(r"^((?:19|20)\d{2})$")
_NAMED_MONTH_RE = re.compile(
    r"^(Jan(?:uary)?|Feb(?:ruary|urary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|"
    r"Dec(?:ember)?)[a-z]*\.?\s+((?:19|20)\d{2})$",
    re.IGNORECASE,
)
_MONTH_NUM = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
def _month_start_today() -> date:
    today = date.today()
    return date(today.year, today.month, 1)


def _parse_month_year(token: str, *, end: bool) -> date | None:
    raw = (token or "").strip(" .")
    if not raw:
        return None
    if _PRESENT_RE.match(raw):
        return _month_start_today()
    numeric = _NUMERIC_DATE_RE.match(raw)
    if numeric:
        month, year = int(numeric.group(1)), int(numeric.group(2))
        return date(year, month, 1)
    named = _NAMED_MONTH_RE.match(raw)
    if named:
        month = _MONTH_NUM[named.group(1)[:3].lower()]
        year = int(named.group(2))
        return date(year, month, 1)
    year_only = _YEAR_ONLY_RE.match(raw)
    if year_only:
        year = int(year_only.group(1))
        return date(year, 12 if end else 1, 1)
    return None


def parse_job_date_range(dates: str) -> tuple[date, date] | None:
    """Return (start, end) month dates from a CV employment period string."""
    text = " ".join((dates or "").replace("\n", " ").split())
    if not text:
        return None
    parts = _RANGE_SPLIT_RE.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    start = _parse_month_year(parts[0], end=False)
    end = _parse_month_year(parts[1], end=True)
    if start is None or end is None:
        return None
    if end < start:
        start, end = end, start
    return start, end


def _career_span(experience: Any) -> tuple[date, date] | None:
    """Earliest start month through latest end month (end capped at today)."""
    starts: list[date] = []
    ends: list[date] = []
    for entry in experience or []:
        parsed = parse_job_date_range(getattr(entry, "dates", "") or "")
        if parsed is None:
            continue
        starts.append(parsed[0])
        ends.append(parsed[1])
    if not starts:
        return None
    start, end = min(starts), max(ends)
    today = _month_start_today()
    if end > today:
        end = today
    if end < start:
        return None
    return start, end


def _span_months(experience: Any) -> int | None:
    span = _career_span(experience)
    if span is None:
        return None
    start, end = span
    # Inclusive of the end month: "Jan 2020 – Dec 2023" is 4 years, not 3+.
    return (end.year - start.year) * 12 + (end.month - start.month) + 1


def career_span_years(experience: Any) -> int | None:
    """Whole years from the earliest start month to the latest end month."""
    months = _span_months(experience)
    if months is None:
        return None
    return months // 12


def career_tenure_phrase(experience: Any) -> str | None:
    """Display form for the summary, e.g. '12 years' or '12+ years'."""
    months = _span_months(experience)
    if months is None:
        return None
    years, leftover = divmod(months, 12)
    if years <= 0:
        return "under 1 year"
    if leftover:
        return f"{years}+ years"
    return f"{years} years"


# Time phrases that must not appear in the professional summary. Impact
# figures ("45%", "10,000+") are not dates and are left alone.
_SUMMARY_TIME_RE = re.compile(
    r"(?i)(?:"
    r"\s*[—–-]\s*career\s+span(?:ning)?\s+\d{1,2}/\d{4}\s+(?:through|to|[-–—])\s*(?:\d{1,2}/\d{4}|present|current)"
    r"|(?:,\s*)?(?:a\s+)?career\s+span(?:ning)?\s+\d{1,2}/\d{4}\s+(?:through|to|[-–—])\s*(?:\d{1,2}/\d{4}|present|current)"
    r"|\bwith\s+(?:(?:over|more than|nearly|about|around|approximately)\s+)?\d+\+?\s*(?:years?|yrs)(?:\s+of\s+experience)?"
    r"|\b(?:over|more than|nearly|about|around|approximately)\s+\d+\+?\s*(?:years?|yrs)(?:\s+of\s+experience)?"
    r"|\b\d+\+?\s*(?:years?|yrs)\s+of\s+experience\b"
    r"|\b(?:since|from)\s+(?:[A-Za-z]+\.?\s+)?(?:19|20)\d{2}\b"
    r"|\b\d{1,2}/\d{4}\s*(?:through|to|[-–—])\s*(?:\d{1,2}/\d{4}|present|current)\b"
    r")"
)


def strip_time_from_summary(summary: str) -> str:
    """Drop year counts, career spans, and employment dates from a summary."""
    text = _SUMMARY_TIME_RE.sub(" ", summary or "")
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r"(?:,\s*){2,}", ", ", text)
    text = re.sub(r"\s{2,}", " ", text)
    text = re.sub(r"\s+([.;])", r"\1", text)
    text = re.sub(r"\(\s+", "(", text)
    text = re.sub(r"\s+\)", ")", text)
    text = re.sub(r"\s+[—–-]\s*(?=[.;]|$)", "", text)
    return text.strip(" ,")


def apply_career_years_to_summary(summary: str, experience: Any) -> str:
    """Remove time from the summary. Experience dates stay on the jobs."""
    del experience
    return strip_time_from_summary(summary)
