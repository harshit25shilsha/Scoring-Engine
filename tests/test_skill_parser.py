import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import or_, select

from app.database.models import CandidateRaw, JobRaw, ResumeProcessed, JobProcessed
from app.database.postgres import PostgresSessionLocal
from app.parsers import skill_parser
from app.parsers.skill_parser import find_skill_evidence
from app.scoring.rule_engine import score_skills

TARGET_DATE_START = datetime(2026, 8, 31, 0, 0, tzinfo=timezone.utc)
TARGET_DATE_END = TARGET_DATE_START + timedelta(days=1)


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _normalize_skill_list(value):
    skills = []
    for item in _as_list(value):
        if isinstance(item, str) and item.strip():
            skills.append(item.strip())
    return skills


async def _fetch_resume_rows_for_target_date():
    try:
        async with PostgresSessionLocal() as session:
            resume_stmt = select(ResumeProcessed).where(
                ResumeProcessed.processed_at >= TARGET_DATE_START,
                ResumeProcessed.processed_at < TARGET_DATE_END,
            )
            rows = (await session.execute(resume_stmt)).scalars().all()
            if rows:
                return rows

            candidate_stmt = select(CandidateRaw).where(
                CandidateRaw.last_synced_at >= TARGET_DATE_START,
                CandidateRaw.last_synced_at < TARGET_DATE_END,
            )
            candidate_rows = (await session.execute(candidate_stmt)).scalars().all()
            if not candidate_rows:
                return []

            candidate_ids = [row.candidate_id for row in candidate_rows]
            resume_by_candidate_stmt = select(ResumeProcessed).where(
                ResumeProcessed.candidate_id.in_(candidate_ids)
            )
            return (await session.execute(resume_by_candidate_stmt)).scalars().all()
    except Exception as exc:
        pytest.skip(f"Database not available for resume validation: {exc}")


async def _fetch_job_rows_for_target_date():
    try:
        async with PostgresSessionLocal() as session:
            job_stmt = select(JobProcessed).where(
                JobProcessed.processed_at >= TARGET_DATE_START,
                JobProcessed.processed_at < TARGET_DATE_END,
            )
            rows = (await session.execute(job_stmt)).scalars().all()
            if rows:
                return rows

            job_raw_stmt = select(JobRaw).where(
                JobRaw.last_synced_at >= TARGET_DATE_START,
                JobRaw.last_synced_at < TARGET_DATE_END,
            )
            job_rows = (await session.execute(job_raw_stmt)).scalars().all()
            if not job_rows:
                return []

            job_ids = [row.job_id for row in job_rows]
            job_by_id_stmt = select(JobProcessed).where(JobProcessed.job_id.in_(job_ids))
            return (await session.execute(job_by_id_stmt)).scalars().all()
    except Exception as exc:
        pytest.skip(f"Database not available for job validation: {exc}")


@pytest.mark.asyncio(loop_scope="module")
async def test_resume_processed_rows_for_2026_08_31_have_valid_json_skills():
    rows = await _fetch_resume_rows_for_target_date()
    if not rows:
        pytest.skip("No resume_processed records found for 2026-08-31")

    for row in rows:
        assert row.structured_json is not None, f"Resume {row.candidate_id} has no structured_json"
        payload = json.loads(row.structured_json)
        skills = _normalize_skill_list(payload.get("skills", []))
        assert isinstance(skills, list)
        assert all(isinstance(skill, str) for skill in skills)


@pytest.mark.asyncio(loop_scope="module")
async def test_job_processed_rows_for_2026_08_31_have_valid_skill_requirements():
    rows = await _fetch_job_rows_for_target_date()
    if not rows:
        pytest.skip("No job_processed records found for 2026-08-31")

    for row in rows:
        assert row.structured_json is not None, f"Job {row.job_id} has no structured_json"
        payload = json.loads(row.structured_json)
        required = _normalize_skill_list(payload.get("required_skills", []))
        preferred = _normalize_skill_list(payload.get("preferred_skills", []))
        assert isinstance(required, list)
        assert isinstance(preferred, list)
        assert required or preferred, f"job {row.job_id} has no extracted skills"


@pytest.mark.asyncio(loop_scope="module")
async def test_real_resume_and_job_skill_matches_on_2026_08_31():
    resume_rows = await _fetch_resume_rows_for_target_date()
    job_rows = await _fetch_job_rows_for_target_date()

    if not resume_rows or not job_rows:
        pytest.skip("No resume/job processed data found for 2026-08-31")

    resume_payloads = []
    for row in resume_rows:
        payload = json.loads(row.structured_json)
        resume_payloads.append(_normalize_skill_list(payload.get("skills", [])))

    job_payloads = []
    for row in job_rows:
        payload = json.loads(row.structured_json)
        required = _normalize_skill_list(payload.get("required_skills", []))
        preferred = _normalize_skill_list(payload.get("preferred_skills", []))
        job_payloads.append(required + preferred)

    assert resume_payloads
    assert job_payloads

    for candidate_skills in resume_payloads:
        if not candidate_skills:
            continue
        for job_skills in job_payloads:
            if not job_skills:
                continue
            result = score_skills(candidate_skills, job_skills)
            assert isinstance(result["score"], float)
            assert "matched" in result
            assert "missing" in result


def test_find_skill_evidence_cache_reuses_only_matching_arguments(monkeypatch):
    calls = []

    def fake_uncached(raw_skill, text, fuzzy_threshold, max_spans):
        calls.append((raw_skill, text, fuzzy_threshold, max_spans))
        return "cached result"

    monkeypatch.setattr(skill_parser, "_find_skill_evidence_uncached", fake_uncached)
    text = "cache-key-isolation-test"

    assert find_skill_evidence("Kubernetes", text, 0.88, 256) == "cached result"
    assert find_skill_evidence("Kubernetes", text, 0.88, 256) == "cached result"
    assert find_skill_evidence("Kubernetes", text, 0.90, 256) == "cached result"
    assert find_skill_evidence("Kubernetes", text, 0.88, 128) == "cached result"
    assert find_skill_evidence(
        "Kubernetes",
        text + " different",
        0.88,
        256,
    ) == "cached result"

    assert len(calls) == 4


def test_find_skill_evidence_quick_ratio_filter_preserves_exact_match(monkeypatch):
    class FakeMatcher:
        def __init__(self, _isjunk, target, phrase):
            assert target == "kubernetes"
            assert phrase == "kubernets"

        def real_quick_ratio(self):
            return 0.95

        def quick_ratio(self):
            return 0.95

        def ratio(self):
            return 0.95

    monkeypatch.setattr(skill_parser, "SequenceMatcher", FakeMatcher)
    assert find_skill_evidence(
        "Kubernetes",
        "Kubernets in production preserve",
        0.88,
        256,
    ) == "Kubernets in production preserve"


def test_find_skill_evidence_quick_ratio_filter_skips_exact_ratio(monkeypatch):
    class FakeMatcher:
        ratio_called = False

        def __init__(self, _isjunk, target, phrase):
            assert target == "kubernetes"

        def real_quick_ratio(self):
            return 0.50

        def quick_ratio(self):
            return 0.90

        def ratio(self):
            type(self).ratio_called = True
            return 0.95

    monkeypatch.setattr(skill_parser, "SequenceMatcher", FakeMatcher)
    assert find_skill_evidence(
        "Kubernetes",
        "Kubernets in production skip",
        0.88,
        256,
    ) is None
    assert not FakeMatcher.ratio_called
