from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.models import (
    CandidateJobScore,
    JobProcessed,
    JobRaw,
    JobStatusRetention,
)
from app.repositories.mysql.job_repository import JobRepository as MySQLJobRepository
from app.repositories.postgres.job_repository import JobRepository as PostgresJobRepository
from app.repositories.postgres import job_repository as pg_job_repository
from app.services.auto_scoring_service import AutoScoringService
from app.services.final_scoring_service import FinalScoringService
from app.services.batch_processing_service import BatchProcessingService
from app.services.job_processing_service import JobProcessingService
from app.services.job_eligibility import is_job_posted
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
async def test_posting_status_query_includes_job_and_posting_statuses_for_all_jobs():
    db = SimpleNamespace(execute=AsyncMock())
    db.execute.return_value = []

    await MySQLJobRepository(db).get_all_posting_statuses()

    statement = str(db.execute.await_args.args[0]).upper()
    assert "SELECT JOB_ID, JOB_STATUS, JOBS_POSTED_STATUS" in statement
    assert "FROM JOBS" in statement
    assert "WHERE" not in statement


@pytest.mark.asyncio
async def test_initial_job_query_filters_to_active_posted_jobs():
    db = SimpleNamespace(execute=AsyncMock(return_value=[]))

    await MySQLJobRepository(db).get_all_active()

    statement = str(db.execute.await_args.args[0]).upper()
    assert "WHERE JOB_STATUS = 1" in statement
    assert "JOBS_POSTED_STATUS = 'POSTED'" in statement


@pytest.mark.asyncio
async def test_incremental_job_content_query_is_filtered_and_keyset_paged():
    db = SimpleNamespace(execute=AsyncMock(return_value=[]))

    await MySQLJobRepository(db).get_updated_since(
        datetime(2026, 1, 1),
        after_updated_at=datetime(2026, 1, 2),
        after_job_id=20,
        limit=50,
    )

    statement = str(db.execute.await_args.args[0]).upper()
    assert "JOB_STATUS = 1" in statement
    assert "JOBS_POSTED_STATUS = 'POSTED'" in statement
    assert "UPDATED_AT >=" in statement
    assert "JOB_ID >" in statement
    assert "ORDER BY UPDATED_AT, JOB_ID" in statement
    assert db.execute.await_args.args[1]["limit"] == 50


@pytest.mark.asyncio
async def test_incremental_status_query_reads_metadata_for_disqualified_changes():
    db = SimpleNamespace(execute=AsyncMock(return_value=[]))

    await MySQLJobRepository(db).get_updated_statuses_since(
        datetime(2026, 1, 1),
        after_updated_at=datetime(2026, 1, 2),
        after_job_id=20,
        limit=50,
    )

    statement = str(db.execute.await_args.args[0]).upper()
    assert "SELECT JOB_ID, JOB_STATUS, JOBS_POSTED_STATUS, UPDATED_AT" in statement
    assert "JOB_DESCRIPTION" not in statement
    assert "JOB_STATUS = 1" not in statement
    assert "JOBS_POSTED_STATUS = 'POSTED'" not in statement
    assert "ORDER BY UPDATED_AT, JOB_ID" in statement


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
            {"job_id": 101, "job_status": False, "jobs_posted_status": "EXPIRED"},
            {"job_id": 102, "job_status": False, "jobs_posted_status": "CLOSED"},
            {"job_id": 999, "job_status": False, "jobs_posted_status": "EXPIRED"},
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
            {"job_id": 101, "job_status": False, "jobs_posted_status": "CLOSED"},
        ])
        first_observed = await db.get(JobStatusRetention, 101)
        assert first_observed.non_posted_since == first_observed_at

        await PostgresJobRepository(db).update_posting_statuses([
            {"job_id": 101, "job_status": True, "jobs_posted_status": "POSTED"},
        ])
        assert await db.get(JobStatusRetention, 101) is None
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_inactive_posted_job_is_status_updated_and_made_ineligible():
    engine, db = await open_sqlite_session(
        JobRaw.__table__,
        JobStatusRetention.__table__,
    )
    try:
        db.add(JobRaw(
            job_id=103,
            job_status=True,
            jobs_posted_status="POSTED",
            job_description="Existing JD",
            jd_processed=True,
        ))
        await db.commit()

        updated = await PostgresJobRepository(db).update_posting_statuses([{
            "job_id": 103,
            "job_status": 0,
            "jobs_posted_status": "POSTED",
        }])

        job = await db.get(JobRaw, 103)
        assert updated == [103]
        assert job.job_status is False
        assert job.job_description == "Existing JD"
        assert job.jd_processed is True
        assert await is_job_posted(db, 103) is False
        assert await db.get(JobStatusRetention, 103) is not None
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_status_snapshot_failure_or_incomplete_rows_do_not_update_postgres():
    pg_repo = SimpleNamespace(update_posting_statuses=AsyncMock())
    service = JobSyncService()

    failing_mysql_repo = SimpleNamespace(
        get_posting_statuses_page=AsyncMock(
            side_effect=RuntimeError("source unavailable")
        )
    )
    with pytest.raises(RuntimeError, match="source unavailable"):
        await service._reconcile_posting_statuses(failing_mysql_repo, pg_repo)
    pg_repo.update_posting_statuses.assert_not_awaited()

    incomplete_mysql_repo = SimpleNamespace(
        get_posting_statuses_page=AsyncMock(return_value=[
        {"job_id": 101, "jobs_posted_status": "POSTED"},
        ])
    )
    with pytest.raises(ValueError, match="Incomplete"):
        await service._reconcile_posting_statuses(incomplete_mysql_repo, pg_repo)
    pg_repo.update_posting_statuses.assert_not_awaited()


@pytest.mark.asyncio
async def test_job_status_snapshot_runs_on_reconciliation_cadence(monkeypatch):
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

        async def get_updated_since(self, since, **kwargs):
            calls.append("incremental_content")
            return []

        async def get_updated_statuses_since(self, since, **kwargs):
            return []

        async def get_posting_statuses_page(self, after_id, limit):
            if after_id is not None:
                return []
            calls.append("status_snapshot")
            return [{
                "job_id": 101,
                "job_status": 1,
                "jobs_posted_status": "POSTED",
            }]
            
        async def get_active_ids_page(self, after_id, limit):
            return []

    class FakePostgresRepository:
        def __init__(self, db):
            pass

        async def upsert_many(self, jobs):
            calls.append("content_upsert")
            return len(jobs)

        async def update_posting_statuses(self, statuses):
            assert statuses == [
                {
                    "job_id": 101,
                    "job_status": 1,
                    "jobs_posted_status": "POSTED",
                }
            ]
            calls.append("status_update")
            return []

        async def get_source_missing_ids(self, job_ids):
            return set()

    class FakeRetentionService:
        def __init__(self, db):
            pass

        async def purge_due_jobs(self):
            calls.append("retention_cleanup")
            return {"jobs_deleted": 0}

    class FakeSyncRepository:
        def __init__(self, db):
            pass

        status_sync_times = {}

        async def get_last_sync_time(self, entity_name):
            if entity_name == job_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME:
                return datetime.now(timezone.utc)
            if entity_name == job_sync.STATUS_ENTITY_NAME:
                return self.status_sync_times.get(entity_name)
            return datetime(2026, 1, 1)

        async def update_last_sync_time(self, entity_name, sync_time):
            self.status_sync_times[entity_name] = sync_time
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
    FakeSyncRepository.status_sync_times[job_sync.STATUS_ENTITY_NAME] = (
        datetime.now(timezone.utc) - timedelta(days=2)
    )
    await service.run_incremental_sync()

    assert calls.count("status_snapshot") == 2
    assert calls.count("status_update") == 2
    assert calls.count("retention_cleanup") == 3
    assert calls.count("content_upsert") == 1


@pytest.mark.asyncio
async def test_job_source_id_reconciliation_reports_missing_ids_only(monkeypatch):
    class FakePostgresRepository:
        def __init__(self):
            self.pages = {
                None: [101, 102],
                102: [104],
                104: [],
            }

        async def get_job_id_page(self, after_job_id, limit):
            assert limit == 2
            return self.pages[after_job_id]

        async def mark_source_missing(self, job_ids):
            return []

    class FakeMySQLRepository:
        async def get_existing_ids(self, job_ids):
            return {job_id for job_id in job_ids if job_id != 102}
        
        async def get_active_ids_page(self, after_id, limit):
            return []

    warnings = []
    monkeypatch.setattr(job_sync.settings, "SOURCE_ID_RECONCILIATION_BATCH_SIZE", 2)
    monkeypatch.setattr(
        job_sync.logger, "warning", lambda message: warnings.append(message)
    )

    scanned, missing = await JobSyncService()._reconcile_missing_source_ids(
        FakeMySQLRepository(), FakePostgresRepository()
    )

    assert (scanned, missing) == (3, 1)
    assert len(warnings) == 1
    assert "ids=[102]" in warnings[0]


@pytest.mark.asyncio
async def test_job_incremental_sync_runs_source_reconciliation_when_due(monkeypatch):
    class Context:
        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    calls = []

    class FakeMySQLRepository:
        def __init__(self, db):
            pass

        async def get_updated_since(self, since, **kwargs):
            return []

        async def get_updated_statuses_since(self, since, **kwargs):
            return []

        async def get_existing_ids(self, job_ids):
            calls.append(tuple(job_ids))
            return set(job_ids)
        
        async def get_active_ids_page(self, after_id, limit):
            return []

    class FakePostgresRepository:
        def __init__(self, db):
            pass

        async def get_job_id_page(self, after_job_id, limit):
            if after_job_id is None:
                return [107]
            return []

        async def mark_source_missing(self, job_ids):
            return []

        async def get_source_missing_ids(self, job_ids):
            return set()

    class FakeRetentionService:
        def __init__(self, db):
            pass

        async def purge_due_jobs(self):
            return {"jobs_deleted": 0}

    class FakeSyncRepository:
        def __init__(self, db):
            pass

        markers = {}

        async def get_last_sync_time(self, entity_name):
            if entity_name == job_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME:
                return self.markers.get(entity_name)
            return datetime.now(timezone.utc)

        async def update_last_sync_time(self, entity_name, sync_time):
            self.markers[entity_name] = sync_time

    monkeypatch.setattr(job_sync, "MySQLSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(job_sync, "PostgresSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(job_sync, "MySQLJobRepo", FakeMySQLRepository)
    monkeypatch.setattr(job_sync, "PGJobRepo", FakePostgresRepository)
    monkeypatch.setattr(job_sync, "SyncRepository", FakeSyncRepository)
    monkeypatch.setattr(job_sync, "JobRetentionService", FakeRetentionService)

    service = JobSyncService()
    await service.run_incremental_sync()
    first_marker = FakeSyncRepository.markers[
        job_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME
    ]
    await service.run_incremental_sync()

    assert calls == [(107,)]
    assert FakeSyncRepository.markers[
        job_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME
    ] == first_marker
    


@pytest.mark.asyncio
async def test_job_id_page_is_ordered_and_bounded():
    engine, db = await open_sqlite_session(JobRaw.__table__)
    try:
        db.add_all([
            JobRaw(job_id=job_id, job_status=True)
            for job_id in (105, 101, 103)
        ])
        await db.commit()
        repository = PostgresJobRepository(db)

        assert await repository.get_job_id_page(None, 2) == [101, 103]
        assert await repository.get_job_id_page(103, 2) == [105]
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_mysql_job_existing_ids_uses_bounded_id_lookup():
    result = SimpleNamespace(all=lambda: [(101,), (103,)])
    db = SimpleNamespace(execute=AsyncMock(return_value=result))

    found = await MySQLJobRepository(db).get_existing_ids([101, 102, 103])

    assert found == {101, 103}
    statement, parameters = db.execute.await_args.args
    assert "JOB_ID IN" in str(statement).upper()
    assert parameters == {"job_ids": [101, 102, 103]}


def _job_source_row(**changes):
    row = {
        "job_id": 101,
        "job_status": True,
        "jobs_posted_status": "POSTED",
    }
    row.update(changes)
    return row


@pytest.mark.asyncio
async def test_job_posting_status_only_upsert_preserves_processing_and_scores(monkeypatch):
    engine, db = await open_sqlite_session(
        JobRaw.__table__,
        JobStatusRetention.__table__,
        CandidateJobScore.__table__,
    )
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(pg_job_repository, "insert", sqlite_insert)
    monkeypatch.setattr(
        pg_job_repository, "invalidate_ranked_candidates_cache", invalidate_cache
    )
    try:
        db.add(JobRaw(
            job_id=101,
            job_status=True,
            jobs_posted_status="POSTED",
            job_description="Same JD",
            sync_status="SYNCED",
            jd_processed=True,
        ))
        db.add(CandidateJobScore(job_id=101, candidate_id=9001, overall_score=88))
        await db.commit()

        changed = await PostgresJobRepository(db).upsert_many([
            _job_source_row(
                jobs_posted_status="EXPIRED",
                job_description="Same JD",
            ),
        ])

        job = await db.get(JobRaw, 101)
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        retention = await db.get(JobStatusRetention, 101)
        assert changed == 1
        assert job.jobs_posted_status == "EXPIRED"
        assert job.jd_processed is True
        assert score.overall_score == 88
        assert retention is not None
        invalidate_cache.assert_awaited_once_with(101)
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_job_description_change_resets_processing_and_invalidates_scores(
    monkeypatch,
):
    engine, db = await open_sqlite_session(
        JobRaw.__table__,
        JobStatusRetention.__table__,
        CandidateJobScore.__table__,
    )
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(pg_job_repository, "insert", sqlite_insert)
    monkeypatch.setattr(
        pg_job_repository, "invalidate_ranked_candidates_cache", invalidate_cache
    )
    try:
        db.add(JobRaw(
            job_id=101,
            job_status=True,
            jobs_posted_status="POSTED",
            job_description="Old JD",
            sync_status="SYNCED",
            jd_processed=True,
        ))
        db.add(CandidateJobScore(
            job_id=101, candidate_id=9001, overall_score=88, rule_score=80
        ))
        await db.commit()

        await PostgresJobRepository(db).upsert_many([
            _job_source_row(job_description="New JD"),
        ])

        job = await db.get(JobRaw, 101)
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        assert job.jd_processed is False
        assert score.overall_score is None
        assert score.rule_score is None
        invalidate_cache.assert_awaited_once_with(101)
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_job_location_change_invalidates_scores_without_reprocessing(monkeypatch):
    engine, db = await open_sqlite_session(
        JobRaw.__table__,
        JobStatusRetention.__table__,
        CandidateJobScore.__table__,
    )
    monkeypatch.setattr(pg_job_repository, "insert", sqlite_insert)
    monkeypatch.setattr(
        pg_job_repository, "invalidate_ranked_candidates_cache", AsyncMock()
    )
    try:
        db.add(JobRaw(
            job_id=101,
            job_status=True,
            jobs_posted_status="POSTED",
            job_location="Old City",
            sync_status="SYNCED",
            jd_processed=True,
        ))
        db.add(CandidateJobScore(job_id=101, candidate_id=9001, overall_score=88))
        await db.commit()

        await PostgresJobRepository(db).upsert_many([
            _job_source_row(job_location="New City"),
        ])

        job = await db.get(JobRaw, 101)
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        assert job.jd_processed is True
        assert score.overall_score is None
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_reconciliation_invalidates_rankings_for_changed_status(monkeypatch):
    mysql_repo = SimpleNamespace(
        get_posting_statuses_page=AsyncMock(side_effect=[
            [{
                "job_id": 101,
                "job_status": 1,
                "jobs_posted_status": "EXPIRED",
            }],
            [],
        ])
    )
    pg_repo = SimpleNamespace(update_posting_statuses=AsyncMock(return_value=[101]))
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(job_sync, "invalidate_ranked_candidates_cache", invalidate_cache)

    await JobSyncService()._reconcile_posting_statuses(mysql_repo, pg_repo)

    invalidate_cache.assert_awaited_once_with(101)


@pytest.mark.asyncio
async def test_automatic_selector_includes_only_active_posted_jobs():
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
                    profile_completeness TEXT,
                    resume_processed BOOLEAN
                )
            """))
            await connection.execute(text("""
                CREATE TABLE resume_processed (
                    candidate_id INTEGER,
                    structured_json TEXT,
                    parse_status TEXT
                )
            """))
            await connection.execute(text("""
                CREATE TABLE job_processed (
                    job_id INTEGER,
                    structured_json TEXT,
                    parse_status TEXT
                )
            """))
            await connection.execute(text("""
                INSERT INTO jobs_raw VALUES
                    (101, 1, 'POSTED', 1),
                    (102, 1, 'EXPIRED', 1),
                    (103, 1, 'CLOSED', 1)
            """))
            await connection.execute(text("""
                INSERT INTO resume_processed
                    (candidate_id, structured_json, parse_status)
                VALUES (9001, '{}', 'STRUCTURED')
            """))
            await connection.execute(text("""
                INSERT INTO candidate_raw VALUES (9001, 1, 0, 1, 'COMPLETE', 1)
            """))
            await connection.execute(text("""
                INSERT INTO job_processed VALUES
                    (101, '{}', 'STRUCTURED'),
                    (102, '{}', 'STRUCTURED'),
                    (103, '{}', 'STRUCTURED')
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
        scalar=AsyncMock(return_value=False),
    )
    service = JobProcessingService.__new__(JobProcessingService)
    service.db = db

    result = await service.process_job(101)

    assert result["status"] == "job_not_eligible"
    db.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_purge_deletes_old_non_posted_or_inactive_jd_but_retains_scores(monkeypatch):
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
            JobRaw(
                job_id=304,
                job_status=False,
                jobs_posted_status="POSTED",
                job_description="Inactive JD",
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
            JobStatusRetention(
                job_id=304,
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
            VALUES
                (301, 'vector'), (302, 'vector'),
                (303, 'vector'), (304, 'vector')
        """))
        await db.commit()

        invalidate_cache = AsyncMock()
        monkeypatch.setattr(
            "app.services.job_retention_service.invalidate_ranked_candidates_cache",
            invalidate_cache,
        )

        result = await JobRetentionService(db).purge_due_jobs(now=now)

        assert result == {"jobs_deleted": 2}
        assert await db.get(JobRaw, 301) is None
        assert await db.get(JobRaw, 302) is not None
        assert await db.get(JobRaw, 303) is not None
        assert await db.get(JobRaw, 304) is None
        assert (await db.execute(text(
            "SELECT job_id FROM job_processed ORDER BY job_id"
        ))).all() == [(302,), (303,)]
        assert (await db.execute(select(JobStatusRetention.job_id).order_by(
            JobStatusRetention.job_id
        ))).scalars().all() == [302, 303]
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        assert score.job_id == 301
        assert score.overall_score == 88
        assert [call.args[0] for call in invalidate_cache.await_args_list] == [301, 304]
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
        scalar=AsyncMock(return_value=False),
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
        jd_processed=True,
    )
    processed_job = JobProcessed(
        job_id=101,
        structured_json="{}",
        parse_status="STRUCTURED",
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
        get=AsyncMock(side_effect=[posted_job, processed_job]),
        scalar=AsyncMock(side_effect=[True, False]),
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
        jd_processed=True,
    )
    processed_job = JobProcessed(
        job_id=101,
        structured_json="{}",
        parse_status="STRUCTURED",
    )
    db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, processed_job]),
        scalar=AsyncMock(side_effect=[True, False]),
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
async def test_inactive_posted_job_fails_rule_scoring_eligibility_gate():
    posted_job = JobRaw(
        job_id=101,
        job_status=False,
        jobs_posted_status="POSTED",
        jd_processed=True,
    )
    db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, None]),
        scalar=AsyncMock(return_value=False),
        execute=AsyncMock(),
    )

    result = await RuleScoringService(db).score_job_against_all_candidates(101)

    assert result["status"] == "job_not_eligible"
    assert db.get.await_count == 1
