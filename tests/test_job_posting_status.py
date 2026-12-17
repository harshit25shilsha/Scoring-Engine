from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.models import (
    CandidateJobScore,
    JobRaw,
    JobStatusRetention,
)
from app.repositories.mysql.job_repository import JobRepository as MySQLJobRepository
from app.repositories.postgres.job_repository import JobRepository as PostgresJobRepository
from app.services.auto_scoring_service import AutoScoringService
from app.services.final_scoring_service import FinalScoringService
from app.services.batch_processing_service import BatchProcessingService
from app.services.job_processing_service import JobProcessingService
from app.services.job_retention_service import JobRetentionService
from app.services.rule_scoring_service import RuleScoringService
from app.services.semantic_scoring_service import SemanticScoringService
from app.sync import job_sync
from app.sync.job_sync import JobSyncService


async def open_sqlite_session(*tables):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        for table in tables:
            await connection.run_sync(table.create)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    return engine, session


@pytest.mark.asyncio
async def test_posting_status_query_includes_all_jobs_without_filters():
    db = SimpleNamespace(execute=AsyncMock())
    db.execute.return_value = []

    await MySQLJobRepository(db).get_all_posting_statuses()

    statement = str(db.execute.await_args.args[0]).upper()
    assert "SELECT JOB_ID, JOBS_POSTED_STATUS" in statement
    assert "FROM JOBS" in statement
    assert "WHERE" not in statement


@pytest.mark.asyncio
async def test_status_reconciliation_changes_only_status_and_preserves_history():
    engine, db = await open_sqlite_session(
        JobRaw.__table__,
        JobStatusRetention.__table__,
        CandidateJobScore.__table__,
    )
    try:
        db.add_all([
            JobRaw(
                job_id=101,
                job_status=False,
                jobs_posted_status="POSTED",
                job_description="Historical JD",
                jd_processed=True,
            ),
            JobRaw(
                job_id=102,
                job_status=False,
                jobs_posted_status="POSTED",
                job_description="Another historical JD",
                jd_processed=True,
            ),
        ])
        db.add(CandidateJobScore(
            job_id=101, candidate_id=9001, overall_score=88, rule_score=80
        ))
        await db.commit()

        updated = await PostgresJobRepository(db).update_posting_statuses([
            {"job_id": 101, "jobs_posted_status": "EXPIRED"},
            {"job_id": 102, "jobs_posted_status": "CLOSED"},
            {"job_id": 999, "jobs_posted_status": "EXPIRED"},
        ])

        assert set(updated) == {101, 102}
        job = await db.get(JobRaw, 101)
        assert job.jobs_posted_status == "EXPIRED"
        assert job.job_status is False
        assert job.job_description == "Historical JD"
        assert job.jd_processed is True
        assert await db.get(JobRaw, 102) is not None
        assert await db.get(JobRaw, 999) is None
        score = (await db.execute(
            select(CandidateJobScore).where(CandidateJobScore.job_id == 101)
        )).scalar_one()
        assert score.overall_score == 88

        first_observed = await db.get(JobStatusRetention, 101)
        assert first_observed is not None
        first_observed_at = first_observed.non_posted_since

        await PostgresJobRepository(db).update_posting_statuses([
            {"job_id": 101, "jobs_posted_status": "CLOSED"},
        ])
        first_observed = await db.get(JobStatusRetention, 101)
        assert first_observed.non_posted_since == first_observed_at

        await PostgresJobRepository(db).update_posting_statuses([
            {"job_id": 101, "jobs_posted_status": "POSTED"},
        ])
        assert await db.get(JobStatusRetention, 101) is None
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_status_snapshot_failure_or_incomplete_rows_do_not_update_postgres():
    pg_repo = SimpleNamespace(update_posting_statuses=AsyncMock())
    service = JobSyncService()

    failing_mysql_repo = SimpleNamespace(
        get_all_posting_statuses=AsyncMock(side_effect=RuntimeError("source unavailable"))
    )
    with pytest.raises(RuntimeError, match="source unavailable"):
        await service._reconcile_posting_statuses(failing_mysql_repo, pg_repo)
    pg_repo.update_posting_statuses.assert_not_awaited()

    incomplete_mysql_repo = SimpleNamespace(
        get_all_posting_statuses=AsyncMock(return_value=[
            {"job_id": 101},
        ])
    )
    with pytest.raises(ValueError, match="Incomplete"):
        await service._reconcile_posting_statuses(incomplete_mysql_repo, pg_repo)
    pg_repo.update_posting_statuses.assert_not_awaited()


@pytest.mark.asyncio
async def test_initial_and_incremental_sync_both_reconcile_statuses(monkeypatch):
    calls = []

    class Context:
        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    mysql_db = object()
    pg_db = object()

    class FakeMySQLRepository:
        def __init__(self, db):
            pass

        async def get_all_active(self):
            calls.append("initial_content")
            return []

        async def get_updated_since(self, since):
            calls.append("incremental_content")
            return []

        async def get_all_posting_statuses(self):
            calls.append("status_snapshot")
            return [{"job_id": 101, "jobs_posted_status": "POSTED"}]

    class FakePostgresRepository:
        def __init__(self, db):
            pass

        async def upsert_many(self, jobs):
            calls.append("content_upsert")
            return len(jobs)

        async def update_posting_statuses(self, statuses):
            assert statuses == [
                {"job_id": 101, "jobs_posted_status": "POSTED"}
            ]
            calls.append("status_update")
            return []

    class FakeRetentionService:
        def __init__(self, db):
            pass

        async def purge_due_jobs(self):
            calls.append("retention_cleanup")
            return {"jobs_deleted": 0}

    class FakeSyncRepository:
        def __init__(self, db):
            pass

        async def get_last_sync_time(self, entity_name):
            return datetime(2026, 1, 1)

        async def update_last_sync_time(self, entity_name, sync_time):
            calls.append("sync_marker")

    monkeypatch.setattr(job_sync, "MySQLSessionLocal", lambda: Context(mysql_db))
    monkeypatch.setattr(job_sync, "PostgresSessionLocal", lambda: Context(pg_db))
    monkeypatch.setattr(job_sync, "MySQLJobRepo", FakeMySQLRepository)
    monkeypatch.setattr(job_sync, "PGJobRepo", FakePostgresRepository)
    monkeypatch.setattr(job_sync, "SyncRepository", FakeSyncRepository)
    monkeypatch.setattr(job_sync, "JobRetentionService", FakeRetentionService)

    service = JobSyncService()
    await service.run_initial_migration()
    await service.run_incremental_sync()

    assert calls.count("status_snapshot") == 2
    assert calls.count("status_update") == 2
    assert calls.count("retention_cleanup") == 2
    assert calls.count("content_upsert") == 2


@pytest.mark.asyncio
async def test_reconciliation_invalidates_rankings_for_changed_status(monkeypatch):
    mysql_repo = SimpleNamespace(
        get_all_posting_statuses=AsyncMock(return_value=[
            {"job_id": 101, "jobs_posted_status": "EXPIRED"},
        ])
    )
    pg_repo = SimpleNamespace(update_posting_statuses=AsyncMock(return_value=[101]))
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(job_sync, "invalidate_ranked_candidates_cache", invalidate_cache)

    await JobSyncService()._reconcile_posting_statuses(mysql_repo, pg_repo)

    invalidate_cache.assert_awaited_once_with(101)


@pytest.mark.asyncio
async def test_automatic_selector_only_includes_posted_jobs_not_job_status():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.execute(text("""
                CREATE TABLE jobs_raw (
                    job_id INTEGER PRIMARY KEY,
                    jd_processed BOOLEAN,
                    jobs_posted_status TEXT,
                    job_status BOOLEAN
                )
            """))
            await connection.execute(text("""
                CREATE TABLE candidate_job_scores (
                    job_id INTEGER,
                    candidate_id INTEGER,
                    overall_score FLOAT
                )
            """))
            await connection.execute(text("""
                CREATE TABLE candidate_raw (
                    candidate_id INTEGER PRIMARY KEY,
                    active_status BOOLEAN,
                    is_rejected BOOLEAN,
                    available_for_work BOOLEAN,
                    profile_completeness TEXT
                )
            """))
            await connection.execute(text("""
                CREATE TABLE resume_processed (
                    candidate_id INTEGER,
                    structured_json TEXT
                )
            """))
            await connection.execute(text("""
                INSERT INTO jobs_raw VALUES
                    (101, 1, 'POSTED', 0),
                    (102, 1, 'EXPIRED', 1),
                    (103, 1, 'CLOSED', 1)
            """))
            await connection.execute(text("""
                INSERT INTO resume_processed VALUES (9001, '{}')
            """))
            await connection.execute(text("""
                INSERT INTO candidate_raw VALUES (9001, 1, 0, 1, 'COMPLETE')
            """))

        async with async_sessionmaker(engine)() as db:
            service = AutoScoringService.__new__(AutoScoringService)
            service.db = db
            assert await service.find_jobs_needing_scoring(10) == [101]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_job_batch_and_retry_queries_skip_non_posted_jobs():
    db = SimpleNamespace(
        commit=AsyncMock(),
        execute=AsyncMock(return_value=SimpleNamespace(
            all=lambda: [],
            scalars=lambda: SimpleNamespace(all=lambda: []),
        ))
    )
    batch_service = BatchProcessingService.__new__(BatchProcessingService)
    batch_service.db = db
    batch_service.job_service = SimpleNamespace(process_job=AsyncMock())

    await batch_service.process_all_jobs()
    batch_query = db.execute.await_args.args[0]
    batch_statement = str(batch_query)
    assert "jobs_posted_status" in batch_statement
    assert "POSTED" in batch_query.compile().params.values()

    await batch_service.retry_failed_job_structuring()
    retry_query = db.execute.await_args.args[0]
    retry_statement = str(retry_query)
    assert "jobs_posted_status" in retry_statement
    assert "POSTED" in retry_query.compile().params.values()


@pytest.mark.asyncio
async def test_direct_job_processing_skips_non_posted_job():
    expired_job = JobRaw(
        job_id=101,
        job_status=False,
        jobs_posted_status="EXPIRED",
        job_description="Description should not be processed",
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=expired_job),
        scalar=AsyncMock(return_value="EXPIRED"),
    )
    service = JobProcessingService.__new__(JobProcessingService)
    service.db = db

    result = await service.process_job(101)

    assert result["status"] == "job_not_eligible"
    db.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_purge_deletes_old_non_posted_jd_but_retains_scores(monkeypatch):
    engine, db = await open_sqlite_session(
        JobRaw.__table__,
        JobStatusRetention.__table__,
        CandidateJobScore.__table__,
    )
    now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
    try:
        await db.execute(text("""
            CREATE TABLE job_processed (
                job_id INTEGER PRIMARY KEY,
                embedding TEXT
            )
        """))
        db.add_all([
            JobRaw(
                job_id=301,
                job_status=False,
                jobs_posted_status="EXPIRED",
                job_description="Old JD",
                jd_processed=True,
            ),
            JobRaw(
                job_id=302,
                job_status=False,
                jobs_posted_status="CLOSED",
                job_description="Recent JD",
                jd_processed=True,
            ),
            JobRaw(
                job_id=303,
                job_status=True,
                jobs_posted_status="POSTED",
                job_description="Reposted JD",
                jd_processed=True,
            ),
        ])
        db.add_all([
            JobStatusRetention(
                job_id=301,
                non_posted_since=now - timedelta(hours=25),
            ),
            JobStatusRetention(
                job_id=302,
                non_posted_since=now - timedelta(hours=23),
            ),
            JobStatusRetention(
                job_id=303,
                non_posted_since=now - timedelta(hours=25),
            ),
        ])
        db.add(CandidateJobScore(
            job_id=301,
            candidate_id=9001,
            overall_score=88,
        ))
        await db.execute(text("""
            INSERT INTO job_processed (job_id, embedding)
            VALUES (301, 'vector'), (302, 'vector'), (303, 'vector')
        """))
        await db.commit()

        invalidate_cache = AsyncMock()
        monkeypatch.setattr(
            "app.services.job_retention_service.invalidate_ranked_candidates_cache",
            invalidate_cache,
        )

        result = await JobRetentionService(db).purge_due_jobs(now=now)

        assert result == {"jobs_deleted": 1}
        assert await db.get(JobRaw, 301) is None
        assert await db.get(JobRaw, 302) is not None
        assert await db.get(JobRaw, 303) is not None
        assert (await db.execute(text(
            "SELECT job_id FROM job_processed ORDER BY job_id"
        ))).all() == [(302,), (303,)]
        assert (await db.execute(select(JobStatusRetention.job_id).order_by(
            JobStatusRetention.job_id
        ))).scalars().all() == [302, 303]
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        assert score.job_id == 301
        assert score.overall_score == 88
        invalidate_cache.assert_awaited_once_with(301)
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_scoring_services_reject_non_posted_jobs_before_work_or_cache(monkeypatch):
    expired_job = JobRaw(
        job_id=101,
        job_status=False,
        jobs_posted_status="EXPIRED",
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=expired_job),
        scalar=AsyncMock(return_value="EXPIRED"),
        execute=AsyncMock(),
        commit=AsyncMock(),
    )
    cache_lookup = AsyncMock(return_value={"results": [{"candidate_id": 9001}]})
    monkeypatch.setattr(
        "app.services.final_scoring_service.get_cached_ranked_candidates",
        cache_lookup,
    )
    monkeypatch.setattr(
        "app.services.final_scoring_service.invalidate_ranked_candidates_cache",
        AsyncMock(),
    )

    rule_result = await RuleScoringService(db).score_job_against_all_candidates(101)
    semantic_result = await SemanticScoringService(db, matcher=object()).generate_semantic_scores_for_job(101)
    final_service = FinalScoringService(db)
    final_result = await final_service.finalize_scores_for_job(101)
    ranked_result = await final_service.get_ranked_candidates(101)

    assert all(
        result["status"] == "job_not_eligible"
        for result in (rule_result, semantic_result, final_result, ranked_result)
    )
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()
    cache_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_finalization_rolls_back_if_job_expires_before_commit(monkeypatch):
    posted_job = JobRaw(
        job_id=101,
        job_status=True,
        jobs_posted_status="POSTED",
    )
    score = SimpleNamespace(
        rule_score=80,
        semantic_score=90,
        overall_score=None,
        generated_at=None,
        override_score=None,
    )
    result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [score])
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=posted_job),
        scalar=AsyncMock(side_effect=["POSTED", "EXPIRED"]),
        execute=AsyncMock(return_value=result),
        rollback=AsyncMock(),
        commit=AsyncMock(),
    )
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(
        "app.services.final_scoring_service.invalidate_ranked_candidates_cache",
        invalidate_cache,
    )

    response = await FinalScoringService(db).finalize_scores_for_job(101)

    assert response["status"] == "job_not_eligible"
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    invalidate_cache.assert_awaited_once_with(101)


@pytest.mark.asyncio
async def test_rankings_revalidate_after_cache_lookup(monkeypatch):
    posted_job = JobRaw(
        job_id=101,
        job_status=True,
        jobs_posted_status="POSTED",
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=posted_job),
        scalar=AsyncMock(side_effect=["POSTED", "CLOSED"]),
    )
    cache_lookup = AsyncMock(return_value={"results": [{"candidate_id": 9001}]})
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(
        "app.services.final_scoring_service.get_cached_ranked_candidates",
        cache_lookup,
    )
    monkeypatch.setattr(
        "app.services.final_scoring_service.invalidate_ranked_candidates_cache",
        invalidate_cache,
    )

    response = await FinalScoringService(db).get_ranked_candidates(101)

    assert response["status"] == "job_not_eligible"
    assert response["results"] == []
    invalidate_cache.assert_awaited_once_with(101)


@pytest.mark.asyncio
async def test_posted_job_passes_rule_scoring_eligibility_gate():
    posted_job = JobRaw(
        job_id=101,
        job_status=False,
        jobs_posted_status="POSTED",
    )
    db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, None]),
        scalar=AsyncMock(return_value="POSTED"),
        execute=AsyncMock(),
    )

    result = await RuleScoringService(db).score_job_against_all_candidates(101)

    assert result["status"] == "job_not_ready"
    assert db.get.await_count == 2
