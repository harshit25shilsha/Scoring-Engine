import json

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.candidate_routes import get_candidate_scores
from app.database.models import (
    CandidateJobScore,
    CandidateRaw,
    JobProcessed,
    JobRaw,
    ResumeProcessed,
)
from app.services.final_scoring_service import FinalScoringService


async def open_scoring_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(JobRaw.__table__.create)
        await connection.run_sync(CandidateRaw.__table__.create)
        await connection.run_sync(CandidateJobScore.__table__.create)
        await connection.run_sync(ResumeProcessed.__table__.create)
        await connection.run_sync(JobProcessed.__table__.create)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    return engine, session


@pytest.mark.asyncio
async def test_ranked_results_sort_and_filter_by_effective_override(monkeypatch):
    engine, db = await open_scoring_session()
    monkeypatch.setattr(
        "app.services.final_scoring_service.get_cached_ranked_candidates",
        lambda *args: _none(),
    )
    monkeypatch.setattr(
        "app.services.final_scoring_service.set_cached_ranked_candidates",
        lambda *args: _done(),
    )
    monkeypatch.setattr(
        "app.services.final_scoring_service.invalidate_ranked_candidates_cache",
        lambda *args: _done(),
    )
    try:
        db.add(JobRaw(
            job_id=101,
            job_status=True,
            jobs_posted_status="POSTED",
            jd_processed=True,
        ))
        db.add_all([
            CandidateRaw(candidate_id=1, active_status=True, is_rejected=False, available_for_work=True, profile_completeness="COMPLETE", resume_processed=True),
            CandidateRaw(candidate_id=2, active_status=True, is_rejected=False, available_for_work=True, profile_completeness="COMPLETE", resume_processed=True),
            CandidateRaw(candidate_id=3, active_status=True, is_rejected=False, available_for_work=True, profile_completeness="COMPLETE", resume_processed=False),
        ])
        db.add_all([
            ResumeProcessed(candidate_id=candidate_id, structured_json="{}", parse_status="STRUCTURED")
            for candidate_id in (1, 2)
        ])
        db.add(ResumeProcessed(
            candidate_id=3,
            structured_json=None,
            parse_status="PARSED_ONLY",
        ))
        db.add(JobProcessed(job_id=101, structured_json="{}", parse_status="STRUCTURED"))
        db.add_all([
            CandidateJobScore(
                candidate_id=1, job_id=101, overall_score=80, override_score=95
            ),
            CandidateJobScore(candidate_id=2, job_id=101, overall_score=90),
            CandidateJobScore(
                candidate_id=3, job_id=101, overall_score=100, override_score=70
            ),
        ])
        await db.commit()

        service = FinalScoringService(db)
        ranked = await service.get_ranked_candidates(101, page_size=10)
        filtered = await service.get_ranked_candidates(
            101, page_size=10, min_score=92
        )

        assert [row["candidate_id"] for row in ranked["results"]] == [1, 2]
        assert [row["effective_score"] for row in ranked["results"]] == [95, 90]
        assert ranked["results"][0]["overall_score"] == 80
        assert [row["candidate_id"] for row in filtered["results"]] == [1]
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_candidate_score_history_uses_effective_score_order():
    engine, db = await open_scoring_session()
    try:
        db.add(CandidateRaw(candidate_id=1, active_status=True, is_rejected=False, available_for_work=True, profile_completeness="COMPLETE"))
        db.add_all([
            CandidateJobScore(
                candidate_id=1, job_id=101, overall_score=80, override_score=95
            ),
            CandidateJobScore(candidate_id=1, job_id=102, overall_score=90),
        ])
        await db.commit()

        history = await get_candidate_scores(1, db)

        assert [row["job_id"] for row in history["results"]] == [101, 102]
        assert [row["effective_score"] for row in history["results"]] == [95, 90]
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalization_preserves_override_as_effective_score(monkeypatch):
    engine, db = await open_scoring_session()
    monkeypatch.setattr(
        "app.services.final_scoring_service.invalidate_ranked_candidates_cache",
        lambda *args: _done(),
    )
    try:
        db.add(JobRaw(
            job_id=101,
            job_status=True,
            jobs_posted_status="POSTED",
            jd_processed=True,
        ))
        db.add(CandidateRaw(
            candidate_id=1,
            active_status=True,
            is_rejected=False,
            available_for_work=True,
            profile_completeness="COMPLETE",
            resume_processed=True,
        ))
        db.add(ResumeProcessed(
            candidate_id=1,
            structured_json="{}",
            parse_status="STRUCTURED",
        ))
        db.add(JobProcessed(
            job_id=101,
            structured_json="{}",
            parse_status="STRUCTURED",
        ))
        db.add(CandidateJobScore(
            candidate_id=1,
            job_id=101,
            rule_score=80,
            semantic_score=90,
            override_score=95,
            overall_score=None,
        ))
        await db.commit()

        result = await FinalScoringService(db).finalize_scores_for_job(101)
        score = (await db.execute(
            select(CandidateJobScore).where(CandidateJobScore.candidate_id == 1)
        )).scalar_one()

        assert result["finalized"] == 1
        assert score.overall_score == 83
        assert score.override_score == 95
        assert score.score_source == "manual_override"
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalization_caps_role_mismatch_without_multiplying_rule_score(
    monkeypatch,
):
    engine, db = await open_scoring_session()
    monkeypatch.setattr(
        "app.services.final_scoring_service.invalidate_ranked_candidates_cache",
        lambda *args: _done(),
    )
    try:
        db.add(JobRaw(
            job_id=101,
            job_status=True,
            jobs_posted_status="POSTED",
            jd_processed=True,
        ))
        db.add(CandidateRaw(
            candidate_id=1,
            active_status=True,
            is_rejected=False,
            available_for_work=True,
            profile_completeness="COMPLETE",
            resume_processed=True,
        ))
        db.add(ResumeProcessed(
            candidate_id=1,
            structured_json="{}",
            parse_status="STRUCTURED",
        ))
        db.add(JobProcessed(
            job_id=101,
            structured_json="{}",
            parse_status="STRUCTURED",
        ))
        db.add(CandidateJobScore(
            candidate_id=1,
            job_id=101,
            rule_score=85,
            semantic_score=100,
            evidence=json.dumps({"role": {"score": 25}}),
            llm_reviewed=False,
            overall_score=None,
        ))
        await db.commit()

        result = await FinalScoringService(db).finalize_scores_for_job(101)
        score = (await db.execute(
            select(CandidateJobScore).where(CandidateJobScore.candidate_id == 1)
        )).scalar_one()

        assert result["finalized"] == 1
        assert score.overall_score == 55.0
        assert "Moderate fit" in score.recommendation
    finally:
        await db.close()
        await engine.dispose()


async def _none():
    return None


async def _done():
    return None
