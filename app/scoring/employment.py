"""Employment history: tenure, short stints, gaps and progression, from the resume.

Reuses the date parsing in rule_engine. Internships and study periods are never
treated as job hopping, and nothing here disqualifies a candidate: every effect is
a bounded penalty that feeds the rule score.
"""
import re
from datetime import date
from typing import Any

from app.config import settings
from app.scoring.rule_engine import _experience_interval, _parse_month

_SENIORITY = {
    "intern": 0, "junior": 1, "mid": 2, "senior": 3,
    "lead": 4, "manager": 5, "executive": 6,
}
_PROGRESSION_SCORES = {"growth": 100.0, "flat": 70.0, "decline": 40.0}
_INTERN_RE = re.compile(r"\bintern(ship)?\b", re.IGNORECASE)


def _is_internship(entry: dict) -> bool:
    kind = str(entry.get("employment_type") or "").strip().lower()
    title = str(entry.get("designation") or entry.get("title") or "")
    return kind == "internship" or bool(_INTERN_RE.search(title))


def _education_end(education: Any, as_of: date) -> int | None:
    """Month index of the latest education end date, if any can be read."""
    ends = []
    for item in education if isinstance(education, list) else []:
        if not isinstance(item, dict):
            continue
        year = str(item.get("year") or "").strip()
        interval = _experience_interval({"duration": year}, as_of)
        if interval:
            ends.append(interval[1])
            continue
        month = _parse_month(year, end_of_period=True)
        if month:
            ends.append(month[0] * 12 + month[1] - 1)
    return max(ends) if ends else None


def assess_employment(candidate: dict, as_of: date | None = None) -> dict | None:
    """Stability and progression, or None when the resume has no usable dates."""
    as_of = as_of or date.today()
    now = as_of.year * 12 + as_of.month - 1

    jobs = []
    work = candidate.get("work_experience")
    for entry in work if isinstance(work, list) else []:
        if not isinstance(entry, dict):
            continue
        interval = _experience_interval(entry, as_of)
        if interval is None:
            continue
        start, end = interval
        jobs.append({
            "company": entry.get("company"),
            "start": start,
            "end": end,
            "months": end - start + 1,
            "internship": _is_internship(entry),
            "current": end >= now,
            "seniority": _SENIORITY.get(str(entry.get("seniority") or "").strip().lower()),
        })

    graduation = _education_end(candidate.get("education"), as_of)
    if not jobs and graduation is None:
        return None

    full = sorted((job for job in jobs if not job["internship"]), key=lambda job: job["start"])

    gaps = []
    previous_end = None
    for job in full:
        if previous_end is not None:
            months = job["start"] - previous_end - 1
            if months >= settings.GAP_MIN_MONTHS:
                gaps.append({"type": "between_jobs", "months": months})
        previous_end = job["end"] if previous_end is None else max(previous_end, job["end"])
    if full and graduation is not None:
        months = full[0]["start"] - graduation - 1
        if months >= settings.GAP_MIN_MONTHS:
            gaps.append({"type": "after_education", "months": months})

    # The resume date is unknown, so a gap that runs up to today counts at a reduced rate.
    last_active = max([job["end"] for job in jobs] + ([graduation] if graduation is not None else []))
    trailing = now - last_active - 1
    if trailing >= settings.GAP_MIN_MONTHS:
        gaps.append({"type": "since_last_activity", "months": trailing})

    counted = sum(
        gap["months"] * (settings.TRAILING_GAP_FACTOR if gap["type"] == "since_last_activity" else 1)
        for gap in gaps
    )
    gap_penalty = min(settings.GAP_PENALTY_CAP, counted * settings.GAP_PENALTY_PER_MONTH)

    short = [
        job for job in full
        if not job["current"] and job["months"] < settings.SHORT_STINT_MONTHS
    ]
    # One short job is not a pattern; switching is judged from two or more jobs.
    switch_penalty = (
        min(settings.SWITCH_PENALTY_CAP, settings.SWITCH_PENALTY_PER_STINT * len(short))
        if len(full) >= 2 else 0.0
    )

    job_changes = max(0, len(full) - 1)
    career_span_months = (
        max(job["end"] for job in full) - min(job["start"] for job in full) + 1
        if full else 0
    )
    switches_per_year = (
        job_changes / (career_span_months / 12)
        if career_span_months > 0
        else 0.0
    )
    excess_switches = max(
        0.0,
        switches_per_year - settings.JOB_CHANGE_RATE_THRESHOLD_PER_YEAR,
    )
    frequency_penalty = min(
        settings.JOB_CHANGE_PENALTY_CAP,
        excess_switches * settings.JOB_CHANGE_PENALTY_PER_CHANGE,
    )

    levels = [job["seniority"] for job in full if job["seniority"] is not None]
    progression = None
    if len(levels) >= 2:
        if levels[-1] > levels[0] and all(a <= b for a, b in zip(levels, levels[1:])):
            progression = "growth"
        elif levels[-1] < levels[0] and all(a >= b for a, b in zip(levels, levels[1:])):
            progression = "decline"
        else:
            progression = "flat"

    return {
        "stability_score": round(
            max(0.0, 100.0 - gap_penalty - switch_penalty - frequency_penalty),
            2,
        ),
        "progression": progression,
        "progression_score": _PROGRESSION_SCORES.get(progression),
        "avg_tenure_months": (
            round(sum(job["months"] for job in full) / len(full), 1) if full else None
        ),
        "short_stints": len(short),
        "job_changes": job_changes,
        "job_change_frequency": round(switches_per_year, 2),
        "career_span_months": career_span_months,
        "frequency_penalty": round(frequency_penalty, 2),
        "gaps": gaps,
        "jobs": [
            {"company": job["company"], "months": job["months"], "internship": job["internship"]}
            for job in jobs
        ],
    }