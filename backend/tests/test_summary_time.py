"""The professional summary does not state years or dates."""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.career_tenure import strip_time_from_summary  # noqa: E402


def test_summary_drops_year_count_and_career_span():
    raw = (
        "Senior Full Stack Software Engineer with 13+ years of experience (Node.js / React) "
        "— career span 10/2013 through Present. I design and deliver Node.js backends. "
        "Delivered features that reduced the incident rate by 45% for a production user base of 10,000+."
    )
    cleaned = strip_time_from_summary(raw)
    assert "13+" not in cleaned
    assert "years" not in cleaned.lower()
    assert "career span" not in cleaned.lower()
    assert "10/2013" not in cleaned
    assert "Present" not in cleaned
    assert "Node.js" in cleaned
    assert "45%" in cleaned
    assert "10,000+" in cleaned


def test_summary_drops_a_career_spanning_clause():
    raw = (
        "Data Engineer with 3+ years of experience, a career spanning 10/2013 through Present, "
        "experienced in building production data platforms."
    )
    cleaned = strip_time_from_summary(raw)
    assert "3+" not in cleaned
    assert "2013" not in cleaned
    assert "experienced in building production data platforms." in cleaned
