from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.models import (
    CandidateJobScore,
    CandidateRaw,
    JobProcessed,
    JobRaw,
    ResumeProcessed,
)
from app.llm import resume_extractor
from app.llm.resume_extractor import ResumeExtractor
from app.repositories.mysql.candidate_repository import (
    CandidateRepository as MySQLCandidateRepository,
)
from app.repositories.postgres.candidate_repository import (
    CandidateRepository as PostgresCandidateRepository,
)
from app.repositories.postgres import candidate_repository as pg_candidate_repository
from app.services.auto_scoring_service import AutoScoringService
from app.services.final_scoring_service import FinalScoringService
from app.services.rule_scoring_service import RuleScoringService
from app.services.semantic_scoring_service import SemanticScoringService
from app.services.candidate_eligibility import is_candidate_eligible
from app.services.candidate_eligibility import is_candidate_resume_ready
from app.services import resume_processing_service
from app.services import resume_span_embedding_backfill_service
from app.services.resume_processing_service import ResumeProcessingService
from app.sync import candidate_sync
from app.sync.candidate_sync import CandidateSyncService


async def open_sqlite_session(*tables):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        for table in tables:
            await connection.run_sync(table.create)
    session = async_sessionmaker(engine, expire_on_commit=False)()
    return engine, session


@pytest.mark.asyncio
async def test_mysql_candidate_status_snapshot_includes_inactive_candidates():
    db = SimpleNamespace(execute=AsyncMock(return_value=[]))
    repository = MySQLCandidateRepository(db)

    await repository.get_all_active_statuses()

    statement = str(db.execute.await_args.args[0]).upper()
    assert "SELECT CANDIDATE_ID, ACTIVE_STATUS, IS_REJECTED" in statement
    assert "FROM CANDIDATE" in statement
    assert "WHERE" not in statement
    assert "AVAILABLE_FOR_WORK" in statement
    assert "PROFILE_COMPLETENESS" in statement

    await repository.get_all_active()
    content_query = str(db.execute.await_args.args[0]).upper()
    assert "ACTIVE_STATUS = 1" in content_query
    assert "IS_REJECTED =" not in content_query
    assert "AVAILABLE_FOR_WORK" in content_query
    assert "PROFILE_COMPLETENESS" in content_query

    await repository.get_updated_since(
        datetime(2026, 1, 1),
        after_updated_at=datetime(2026, 1, 2),
        after_candidate_id=20,
        limit=50,
    )
    incremental_query = str(db.execute.await_args.args[0]).upper()
    assert "ACTIVE_STATUS = 1" not in incremental_query
    assert "UPDATED_AT >=" in incremental_query
    assert "CANDIDATE_ID >" in incremental_query
    assert "ORDER BY UPDATED_AT, CANDIDATE_ID" in incremental_query
    assert db.execute.await_args.args[1]["limit"] == 50


@pytest.mark.asyncio
async def test_candidate_upsert_maps_source_fields_with_null_legacy_rejection_flag():
    empty_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [])
    )
    db = SimpleNamespace(
        execute=AsyncMock(return_value=empty_result),
        commit=AsyncMock(),
    )

    await PostgresCandidateRepository(db).upsert_many([{
        "candidate_id": 21,
        "active_status": 1,
        "is_rejected": None,
        "available_for_work": 1,
        "profile_completeness": "COMPLETE",
    }])

    statement = db.execute.await_args_list[-1].args[0]
    parameters = statement.compile().params
    assert parameters["active_status_m0"] is True
    assert parameters["is_rejected_m0"] is False
    assert parameters["available_for_work_m0"] is True
    assert parameters["profile_completeness_m0"] == "COMPLETE"


@pytest.mark.asyncio
async def test_candidate_status_reconciliation_updates_all_eligibility_statuses():
    engine, db = await open_sqlite_session(CandidateRaw.__table__, CandidateJobScore.__table__)
    try:
        db.add_all([
            CandidateRaw(
                candidate_id=10,
                active_status=True,
                is_rejected=False,
                available_for_work=True,
                profile_completeness="COMPLETE",
                resume_file_url="s3://bucket/resume.pdf",
                resume_processed=True,
            ),
            CandidateRaw(
                candidate_id=11,
                active_status=False,
                is_rejected=False,
                available_for_work=True,
                profile_completeness="COMPLETE",
                resume_file_url="s3://bucket/other.pdf",
                resume_processed=True,
            ),
        ])
        db.add_all([
            CandidateJobScore(candidate_id=10, job_id=1001, overall_score=80),
            CandidateJobScore(candidate_id=10, job_id=1002, overall_score=75),
            CandidateJobScore(candidate_id=11, job_id=1002, overall_score=90),
        ])
        await db.commit()

        affected_jobs = await PostgresCandidateRepository(db).update_active_statuses([
            {"candidate_id": 10, "active_status": False, "is_rejected": False, "available_for_work": True, "profile_completeness": "COMPLETE"},
            {"candidate_id": 11, "active_status": True, "is_rejected": True, "available_for_work": True, "profile_completeness": "COMPLETE"},
            {"candidate_id": 999, "active_status": False, "is_rejected": False, "available_for_work": True, "profile_completeness": "COMPLETE"},
        ])

        assert affected_jobs == [1001, 1002]
        inactive_candidate = await db.get(CandidateRaw, 10)
        assert inactive_candidate.active_status is False
        assert inactive_candidate.is_rejected is False
        assert inactive_candidate.available_for_work is True
        assert inactive_candidate.profile_completeness == "COMPLETE"
        assert inactive_candidate.resume_file_url == "s3://bucket/resume.pdf"
        assert inactive_candidate.resume_processed is True
        assert (await db.get(CandidateRaw, 11)).active_status is True
        assert (await db.get(CandidateRaw, 11)).is_rejected is True
        assert await db.get(CandidateRaw, 999) is None
        preserved_scores = (await db.execute(
            select(CandidateJobScore).where(CandidateJobScore.candidate_id == 10)
        )).scalars().all()
        assert [row.overall_score for row in preserved_scores] == [80, 75]
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_candidate_status_snapshot_runs_on_reconciliation_cadence(monkeypatch):
    calls = []

    class Context:
        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    class FakeMySQLRepository:
        def __init__(self, db):
            pass

        async def get_all_active(self):
            calls.append("initial_content")
            return []

        async def get_updated_since(self, since, **kwargs):
            calls.append("incremental_content")
            return []

        async def get_active_statuses_page(self, after_id, limit):
            if after_id is not None:
                return []
            calls.append("status_snapshot")
            return [{
                "candidate_id": 11,
                "active_status": False,
                "is_rejected": False,
                "available_for_work": True,
                "profile_completeness": "COMPLETE",
            }]
            
        async def get_active_ids_page(self, after_id, limit):
            return []

    class FakePostgresRepository:
        def __init__(self, db):
            pass

        async def upsert_many(self, candidates):
            calls.append("content_upsert")
            return 0

        async def update_active_statuses(self, statuses):
            assert statuses == [{
                "candidate_id": 11,
                "active_status": False,
                "is_rejected": False,
                "available_for_work": True,
                "profile_completeness": "COMPLETE",
            }]
            calls.append("status_update")
            return [1001]

        async def get_resume_source_page(self, after_id, limit):
            return []

    class FakeSyncRepository:
        def __init__(self, db):
            pass

        status_sync_times = {}

        async def get_last_sync_time(self, entity_name):
            if entity_name == candidate_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME:
                return datetime.now(timezone.utc)
            if entity_name == candidate_sync.STATUS_ENTITY_NAME:
                return self.status_sync_times.get(entity_name)
            if entity_name == candidate_sync.RESUME_S3_RECONCILIATION_ENTITY_NAME:
                return datetime.now(timezone.utc)
            return datetime(2026, 1, 1)

        async def update_last_sync_time(self, entity_name, sync_time):
            self.status_sync_times[entity_name] = sync_time
            calls.append("sync_cursor")

    async def invalidate(job_id):
        calls.append(("invalidate", job_id))

    monkeypatch.setattr(candidate_sync, "MySQLSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(candidate_sync, "PostgresSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(candidate_sync, "MySQLCandidateRepo", FakeMySQLRepository)
    monkeypatch.setattr(candidate_sync, "PGCandidateRepo", FakePostgresRepository)
    monkeypatch.setattr(candidate_sync, "SyncRepository", FakeSyncRepository)
    monkeypatch.setattr(candidate_sync, "invalidate_ranked_candidates_cache", invalidate)

    service = CandidateSyncService()
    await service.run_initial_migration()
    await service.run_incremental_sync()
    FakeSyncRepository.status_sync_times[candidate_sync.STATUS_ENTITY_NAME] = (
        datetime.now(timezone.utc) - timedelta(days=2)
    )
    await service.run_incremental_sync()

    assert calls.count("status_snapshot") == 2
    assert calls.count("status_update") == 2
    assert calls.count("content_upsert") == 1
    assert calls.count(("invalidate", 1001)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_second_page", [False, True])
async def test_candidate_sync_pages_equal_timestamps_and_advances_cursor_safely(
    monkeypatch, fail_second_page
):
    class Context:
        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    updated_at = datetime(2026, 1, 2, 12, 0)
    pages = [
        [
            {"candidate_id": candidate_id, "updated_at": updated_at}
            for candidate_id in range(1, 501)
        ],
        [{"candidate_id": 501, "updated_at": updated_at}],
    ]
    page_calls = []
    upserted_rows = []
    cursor_updates = []

    class FakeMySQLRepository:
        def __init__(self, db):
            pass

        async def get_updated_since(self, since, **kwargs):
            page_calls.append(kwargs)
            page_index = len(page_calls) - 1
            if page_index == 1 and fail_second_page:
                raise RuntimeError("source page failed")
            return pages[page_index] if page_index < len(pages) else []
        
        async def get_active_ids_page(self, after_id, limit):
            return []

        async def get_active_statuses_page(self, after_id, limit):
            return []
    class FakePostgresRepository:
        def __init__(self, db):
            pass

        async def upsert_many(self, candidates):
            upserted_rows.append(len(candidates))
            return len(candidates)

        async def get_resume_source_page(self, after_id, limit):
            return []

    class FakeSyncRepository:
        def __init__(self, db):
            pass

        async def get_last_sync_time(self, entity_name):
            if entity_name == candidate_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME:
                return datetime.now(timezone.utc)
            if entity_name == candidate_sync.STATUS_ENTITY_NAME:
                return datetime.now(timezone.utc)
            if entity_name == candidate_sync.RESUME_S3_RECONCILIATION_ENTITY_NAME:
                return datetime.now(timezone.utc)
            return datetime(2026, 1, 1)

        async def update_last_sync_time(self, entity_name, sync_time):
            cursor_updates.append((entity_name, sync_time))

    monkeypatch.setattr(candidate_sync, "MySQLSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(candidate_sync, "PostgresSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(candidate_sync, "MySQLCandidateRepo", FakeMySQLRepository)
    monkeypatch.setattr(candidate_sync, "PGCandidateRepo", FakePostgresRepository)
    monkeypatch.setattr(candidate_sync, "SyncRepository", FakeSyncRepository)

    service = CandidateSyncService()
    if fail_second_page:
        with pytest.raises(RuntimeError, match="source page failed"):
            await service.run_incremental_sync()
        assert len(page_calls) == 2
        assert upserted_rows == [500]
        assert cursor_updates == []
        return

    assert await service.run_incremental_sync() == 501
    assert [call["after_candidate_id"] for call in page_calls] == [None, 500, 501]
    assert [call["after_updated_at"] for call in page_calls] == [
        None,
        updated_at,
        updated_at,
    ]
    assert upserted_rows == [500, 1]
    assert [entity for entity, _ in cursor_updates] == [candidate_sync.ENTITY_NAME]


@pytest.mark.asyncio
async def test_candidate_source_id_reconciliation_reports_missing_ids_only(monkeypatch):
    class FakePostgresRepository:
        def __init__(self):
            self.pages = {
                None: [1, 2],
                2: [4],
                4: [],
            }

        async def get_candidate_id_page(self, after_candidate_id, limit):
            assert limit == 2
            return self.pages[after_candidate_id]

        async def mark_source_missing(self, candidate_ids):
            return []

    class FakeMySQLRepository:
        async def get_existing_ids(self, candidate_ids):
            return {candidate_id for candidate_id in candidate_ids if candidate_id != 2}
        
        async def get_active_ids_page(self, after_id, limit):
            return []

    warnings = []
    monkeypatch.setattr(
        candidate_sync.settings, "SOURCE_ID_RECONCILIATION_BATCH_SIZE", 2
    )
    monkeypatch.setattr(
        candidate_sync.logger, "warning", lambda message: warnings.append(message)
    )

    scanned, missing = await CandidateSyncService()._reconcile_missing_source_ids(
        FakeMySQLRepository(), FakePostgresRepository()
    )

    assert (scanned, missing) == (3, 1)
    assert len(warnings) == 1
    assert "ids=[2]" in warnings[0]


@pytest.mark.asyncio
async def test_candidate_incremental_sync_runs_source_reconciliation_when_due(
    monkeypatch,
):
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

        async def get_existing_ids(self, candidate_ids):
            calls.append(tuple(candidate_ids))
            return set(candidate_ids)

        async def get_active_ids_page(self, after_id, limit):
            return []

    class FakePostgresRepository:
        def __init__(self, db):
            pass

        async def get_candidate_id_page(self, after_candidate_id, limit):
            if after_candidate_id is None:
                return [7]
            return []

        async def get_resume_source_page(self, after_id, limit):
            return []

        async def mark_source_missing(self, candidate_ids):
            return []

    class FakeSyncRepository:
        def __init__(self, db):
            pass

        markers = {}

        async def get_last_sync_time(self, entity_name):
            if entity_name == candidate_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME:
                return self.markers.get(entity_name)
            return datetime.now(timezone.utc)

        async def update_last_sync_time(self, entity_name, sync_time):
            self.markers[entity_name] = sync_time

    monkeypatch.setattr(candidate_sync, "MySQLSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(candidate_sync, "PostgresSessionLocal", lambda: Context(object()))
    monkeypatch.setattr(candidate_sync, "MySQLCandidateRepo", FakeMySQLRepository)
    monkeypatch.setattr(candidate_sync, "PGCandidateRepo", FakePostgresRepository)
    monkeypatch.setattr(candidate_sync, "SyncRepository", FakeSyncRepository)

    service = CandidateSyncService()
    await service.run_incremental_sync()
    first_marker = FakeSyncRepository.markers[
        candidate_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME
    ]
    await service.run_incremental_sync()

    assert calls == [(7,)]
    assert FakeSyncRepository.markers[
        candidate_sync.SOURCE_ID_RECONCILIATION_ENTITY_NAME
    ] == first_marker


@pytest.mark.asyncio
async def test_candidate_id_page_is_ordered_and_bounded():
    engine, db = await open_sqlite_session(CandidateRaw.__table__)
    try:
        db.add_all([
            CandidateRaw(
                candidate_id=candidate_id,
                active_status=True,
                is_rejected=False,
            )
            for candidate_id in (5, 1, 3)
        ])
        await db.commit()
        repository = PostgresCandidateRepository(db)

        assert await repository.get_candidate_id_page(None, 2) == [1, 3]
        assert await repository.get_candidate_id_page(3, 2) == [5]
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_mysql_candidate_existing_ids_uses_bounded_id_lookup():
    result = SimpleNamespace(all=lambda: [(1,), (3,)])
    db = SimpleNamespace(execute=AsyncMock(return_value=result))

    found = await MySQLCandidateRepository(db).get_existing_ids([1, 2, 3])

    assert found == {1, 3}
    statement, parameters = db.execute.await_args.args
    assert "CANDIDATE_ID IN" in str(statement).upper()
    assert parameters == {"candidate_ids": [1, 2, 3]}


def _candidate_source_row(**changes):
    row = {
        "candidate_id": 10,
        "active_status": True,
        "is_rejected": False,
        "available_for_work": True,
        "profile_completeness": "COMPLETE",
    }
    row.update(changes)
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_changes", "expected_active_status", "expected_rejected"),
    [
        ({"active_status": False}, False, False),
        ({"is_rejected": True}, True, True),
    ],
)
async def test_candidate_status_only_upsert_preserves_processing_and_scores(
    monkeypatch, source_changes, expected_active_status, expected_rejected
):
    engine, db = await open_sqlite_session(
        CandidateRaw.__table__, CandidateJobScore.__table__
    )
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(pg_candidate_repository, "insert", sqlite_insert)
    monkeypatch.setattr(
        pg_candidate_repository, "invalidate_ranked_candidates_cache", invalidate_cache
    )
    try:
        db.add(CandidateRaw(
            candidate_id=10,
            active_status=True,
            is_rejected=False,
            available_for_work=True,
            profile_completeness="COMPLETE",
            sync_status="SYNCED",
            resume_processed=True,
        ))
        db.add(CandidateJobScore(candidate_id=10, job_id=1001, overall_score=80))
        await db.commit()

        changed = await PostgresCandidateRepository(db).upsert_many([
            _candidate_source_row(**source_changes),
        ])

        candidate = await db.get(CandidateRaw, 10)
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        assert changed == 1
        assert candidate.active_status is expected_active_status
        assert candidate.is_rejected is expected_rejected
        assert candidate.resume_processed is True
        assert score.overall_score == 80
        invalidate_cache.assert_awaited_once_with(1001)
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_candidate_scoring_input_change_invalidates_scores_without_reprocessing(
    monkeypatch,
):
    engine, db = await open_sqlite_session(
        CandidateRaw.__table__, CandidateJobScore.__table__
    )
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(pg_candidate_repository, "insert", sqlite_insert)
    monkeypatch.setattr(
        pg_candidate_repository, "invalidate_ranked_candidates_cache", invalidate_cache
    )
    try:
        db.add(CandidateRaw(
            candidate_id=10,
            active_status=True,
            is_rejected=False,
            available_for_work=True,
            profile_completeness="COMPLETE",
            city="Old City",
            sync_status="SYNCED",
            resume_processed=True,
        ))
        db.add(CandidateJobScore(
            candidate_id=10, job_id=1001, overall_score=80, rule_score=75
        ))
        await db.commit()

        changed = await PostgresCandidateRepository(db).upsert_many([
            _candidate_source_row(city="New City"),
        ])

        candidate = await db.get(CandidateRaw, 10)
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        assert changed == 1
        assert candidate.city == "New City"
        assert candidate.resume_processed is True
        assert score.overall_score is None
        assert score.rule_score is None
        invalidate_cache.assert_awaited_once_with(1001)
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_candidate_resume_input_change_resets_processing_and_scores(monkeypatch):
    engine, db = await open_sqlite_session(
        CandidateRaw.__table__, CandidateJobScore.__table__
    )
    monkeypatch.setattr(pg_candidate_repository, "insert", sqlite_insert)
    monkeypatch.setattr(
        pg_candidate_repository, "invalidate_ranked_candidates_cache", AsyncMock()
    )
    try:
        db.add(CandidateRaw(
            candidate_id=10,
            active_status=True,
            is_rejected=False,
            available_for_work=True,
            profile_completeness="COMPLETE",
            resume_file_url="s3://bucket/old.pdf",
            sync_status="SYNCED",
            resume_processed=True,
        ))
        db.add(CandidateJobScore(candidate_id=10, job_id=1001, overall_score=80))
        await db.commit()

        await PostgresCandidateRepository(db).upsert_many([
            _candidate_source_row(resume_file_url="s3://bucket/new.pdf"),
        ])

        candidate = await db.get(CandidateRaw, 10)
        score = (await db.execute(select(CandidateJobScore))).scalar_one()
        assert candidate.resume_processed is False
        assert score.overall_score is None
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_failed_or_incomplete_candidate_snapshot_does_not_update_target():
    pg_repo = SimpleNamespace(update_active_statuses=AsyncMock())
    service = CandidateSyncService()

    failing_mysql_repo = SimpleNamespace(
        get_active_statuses_page=AsyncMock(
            side_effect=RuntimeError("source unavailable")
        )
    )
    with pytest.raises(RuntimeError, match="source unavailable"):
        await service._reconcile_active_statuses(failing_mysql_repo, pg_repo)
    pg_repo.update_active_statuses.assert_not_awaited()

    incomplete_mysql_repo = SimpleNamespace(
        get_active_statuses_page=AsyncMock(return_value=[{"candidate_id": 10}])
    )
    with pytest.raises(ValueError, match="Incomplete"):
        await service._reconcile_active_statuses(incomplete_mysql_repo, pg_repo)
    pg_repo.update_active_statuses.assert_not_awaited()


@pytest.mark.asyncio
async def test_automatic_scoring_selector_counts_active_candidates_only():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.execute(text("""
                CREATE TABLE jobs_raw (
                    job_id INTEGER PRIMARY KEY,
                    jd_processed BOOLEAN,
                    job_status BOOLEAN,
                    jobs_posted_status TEXT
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
                CREATE TABLE candidate_job_scores (
                    job_id INTEGER,
                    candidate_id INTEGER,
                    overall_score FLOAT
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
                INSERT INTO jobs_raw VALUES (101, 1, 1, 'POSTED')
            """))
            await connection.execute(text("""
                INSERT INTO jobs_raw VALUES (102, 1, 1, 'POSTED')
            """))
            await connection.execute(text("""
                INSERT INTO candidate_raw VALUES
                    (10, 1, 0, 1, 'COMPLETE', 1),
                    (11, 0, 0, 1, 'COMPLETE', 1),
                    (12, 1, 0, 1, 'COMPLETE', 0)
            """))
            await connection.execute(text("""
                INSERT INTO resume_processed VALUES
                    (10, '{}', 'STRUCTURED'),
                    (11, '{}', 'STRUCTURED'),
                    (12, '{}', 'STRUCTURED')
            """))
            await connection.execute(text("""
                INSERT INTO job_processed VALUES
                    (101, '{}', 'STRUCTURED'), (102, '{}', 'STRUCTURED')
            """))
            await connection.execute(text("""
                INSERT INTO candidate_job_scores VALUES
                    (102, 10, 80), (102, 12, NULL)
            """))

        async with async_sessionmaker(engine)() as db:
            service = AutoScoringService.__new__(AutoScoringService)
            service.db = db
            assert await service.find_jobs_needing_scoring(10) == [101]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_automatic_scoring_selector_ignores_legacy_rejection_flag():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.execute(text("""
                CREATE TABLE jobs_raw (
                    job_id INTEGER PRIMARY KEY,
                    jd_processed BOOLEAN,
                    job_status BOOLEAN,
                    jobs_posted_status TEXT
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
                CREATE TABLE candidate_job_scores (
                    job_id INTEGER,
                    candidate_id INTEGER,
                    overall_score FLOAT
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
            await connection.execute(text(
                "INSERT INTO jobs_raw VALUES (101, 1, 1, 'POSTED')"
            ))
            await connection.execute(text(
                "INSERT INTO candidate_raw VALUES (10, 1, 1, 1, 'COMPLETE', 1)"
            ))
            await connection.execute(text(
                "INSERT INTO resume_processed VALUES (10, '{}', 'STRUCTURED')"
            ))
            await connection.execute(text(
                "INSERT INTO job_processed VALUES (101, '{}', 'STRUCTURED')"
            ))

        async with async_sessionmaker(engine)() as db:
            service = AutoScoringService.__new__(AutoScoringService)
            service.db = db
            assert await service.find_jobs_needing_scoring(10) == [101]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_candidate_resume_readiness_requires_current_structured_processing():
    engine, db = await open_sqlite_session(
        CandidateRaw.__table__, ResumeProcessed.__table__
    )
    try:
        db.add_all([
            CandidateRaw(
                candidate_id=31,
                active_status=True,
                is_rejected=False,
                available_for_work=True,
                profile_completeness="COMPLETE",
                resume_processed=True,
            ),
            CandidateRaw(
                candidate_id=32,
                active_status=True,
                is_rejected=False,
                available_for_work=True,
                profile_completeness="COMPLETE",
                resume_processed=False,
            ),
        ])
        db.add_all([
            ResumeProcessed(
                candidate_id=31,
                structured_json="{}",
                parse_status="STRUCTURED",
            ),
            ResumeProcessed(
                candidate_id=32,
                structured_json="{}",
                parse_status="STRUCTURED",
            ),
        ])
        await db.commit()

        assert await is_candidate_resume_ready(db, 31) is True
        assert await is_candidate_resume_ready(db, 32) is False
    finally:
        await db.close()
        await engine.dispose()


def test_resume_extractor_preserves_all_skills_and_input(monkeypatch):
    calls = []
    extracted_skills = [
        *[f"model-skill-{index}" for index in range(60)],
        "MODEL-SKILL-0",
        "detected-skill",
        "model-skill-1",
    ]

    def extract_json(*, system_prompt, user_content):
        calls.append((system_prompt, user_content))
        if system_prompt == resume_extractor.RESUME_EXTRACTION_SYSTEM_PROMPT:
            return {"full_name": "Test Candidate"}
        return {"skills": extracted_skills}

    monkeypatch.setattr(
        resume_extractor,
        "extract_known_skills",
        lambda _: ["detected-skill", "model-skill-1"],
    )
    extractor = ResumeExtractor.__new__(ResumeExtractor)
    extractor.groq = SimpleNamespace(extract_json=extract_json)

    result = extractor.extract("Resume content and keyword list")

    assert result["skills"] == [
        *[f"model-skill-{index}" for index in range(60)],
        "detected-skill",
    ]
    assert len(result["skills"]) == len(
        set(skill.casefold() for skill in result["skills"])
    )
    assert calls[0] == (
        resume_extractor.RESUME_EXTRACTION_SYSTEM_PROMPT,
        "Resume content and keyword list",
    )
    assert calls[1] == (
        resume_extractor.SKILL_EXTRACTION_SYSTEM_PROMPT,
        "Resume content and keyword list",
    )
    assert "Do not impose a count limit" in calls[1][0]
    assert "appended keyword taxonomies" in calls[1][0]
    assert result["full_name"] == "Test Candidate"


def test_resume_extractor_covers_full_text_with_overlapping_skill_chunks(monkeypatch):
    text = "resume-content-" * 1000
    calls = []

    def extract_json(*, system_prompt, user_content):
        if system_prompt == resume_extractor.RESUME_EXTRACTION_SYSTEM_PROMPT:
            return {}
        calls.append(user_content)
        return {"skills": [f"skill-{len(calls)}"]}

    monkeypatch.setattr(resume_extractor, "extract_known_skills", lambda _: [])
    extractor = ResumeExtractor.__new__(ResumeExtractor)
    extractor.groq = SimpleNamespace(extract_json=extract_json)

    result = extractor.extract(text)

    rebuilt_text = calls[0] + "".join(
        chunk[resume_extractor.SKILL_EXTRACTION_CHUNK_OVERLAP_CHARS :]
        for chunk in calls[1:]
    )
    assert rebuilt_text == text
    assert result["skills"] == [
        f"skill-{index}" for index in range(1, len(calls) + 1)
    ]


@pytest.mark.asyncio
async def test_resume_processing_result_change_invalidates_existing_scores(monkeypatch):
    existing = SimpleNamespace(
        structured_json='{"skills":["old"]}',
        parse_status="STRUCTURED",
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=existing),
        commit=AsyncMock(),
        add=AsyncMock(),
    )
    invalidate_scores = AsyncMock(return_value=[101, 102])
    invalidate_cache = AsyncMock()
    monkeypatch.setattr(
        resume_processing_service,
        "invalidate_candidate_scores",
        invalidate_scores,
    )
    monkeypatch.setattr(
        resume_processing_service,
        "invalidate_ranked_candidates_cache",
        invalidate_cache,
    )

    await ResumeProcessingService(db)._store_result(
        candidate_id=340,
        resume_text="resume",
        cleaned_text="clean resume",
        structured_json=None,
        embedding=None,
        resume_hash="same-content",
        parse_status="PARSED_ONLY",
        parse_error="output limit reached",
    )

    invalidate_scores.assert_awaited_once_with(db, [340])
    assert invalidate_cache.await_args_list[0].args == (101,)
    assert invalidate_cache.await_args_list[1].args == (102,)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resume_processing_stores_span_embeddings(monkeypatch):
    existing = SimpleNamespace(
        structured_json='{"skills":["old"]}',
        parse_status="STRUCTURED",
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=existing),
        commit=AsyncMock(),
    )
    store_embeddings = AsyncMock()
    monkeypatch.setattr(
        resume_processing_service,
        "store_resume_span_embeddings",
        store_embeddings,
    )
    monkeypatch.setattr(
        resume_processing_service,
        "invalidate_candidate_scores",
        AsyncMock(return_value=[]),
    )

    await ResumeProcessingService(db)._store_result(
        candidate_id=340,
        resume_text="resume",
        cleaned_text="clean resume",
        structured_json='{"skills":["new"]}',
        embedding=[1.0, 0.0],
        resume_hash="resume-hash",
        parse_status="STRUCTURED",
        parse_error=None,
        span_embeddings={"Clean resume": [1.0, 0.0]},
    )

    store_embeddings.assert_awaited_once_with(
        db,
        340,
        "resume-hash",
        {"Clean resume": [1.0, 0.0]},
    )
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resume_span_embedding_backfill_stores_all_resume_spans(monkeypatch):
    resume = SimpleNamespace(
        candidate_id=340,
        resume_hash="resume-hash",
        cleaned_text="clean resume",
        resume_text="raw resume",
    )
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: [resume])
            )
        ),
        commit=AsyncMock(),
    )

    class FakeEmbedder:
        def generate_batch(self, texts):
            return [[float(index), 1.0] for index, _ in enumerate(texts)]

    store_embeddings = AsyncMock()
    monkeypatch.setattr(
        resume_span_embedding_backfill_service,
        "EmbeddingService",
        lambda: FakeEmbedder(),
    )
    monkeypatch.setattr(
        resume_span_embedding_backfill_service,
        "split_text_spans",
        lambda *_args: ["Clean resume", "Second span"],
    )
    monkeypatch.setattr(
        resume_span_embedding_backfill_service,
        "store_resume_span_embeddings",
        store_embeddings,
    )

    result = await resume_span_embedding_backfill_service.backfill_resume_span_embeddings(
        db,
        commit_batch_size=1,
    )

    assert result == {"candidates": 1, "spans": 2}
    store_embeddings.assert_awaited_once_with(
        db,
        340,
        "resume-hash",
        {
            "Clean resume": [0.0, 1.0],
            "Second span": [1.0, 1.0],
        },
    )
    assert db.commit.await_count == 2


@pytest.mark.asyncio
async def test_resume_processor_retries_same_hash_when_prior_result_was_not_structured():
    existing = SimpleNamespace(
        resume_hash="same-content",
        structured_json='{"skills":["stale"]}',
        parse_status="PARSED_ONLY",
    )
    service = ResumeProcessingService.__new__(ResumeProcessingService)
    service.db = SimpleNamespace(get=AsyncMock(return_value=existing))
    service.extractor = SimpleNamespace(
        extract=lambda _: {"skills": ["python"]}
    )
    service.embedder = SimpleNamespace(generate=lambda _: None)
    service._store_result = AsyncMock()
    service._mark_candidate_processed = AsyncMock()

    outcome = await service.structure_and_store(
        candidate_id=340,
        raw_text="resume",
        cleaned="clean resume",
        content_hash="same-content",
    )

    assert outcome["status"] == "structured"
    service._store_result.assert_awaited_once()
    assert service._store_result.await_args.kwargs["parse_status"] == "STRUCTURED"
    service._mark_candidate_processed.assert_awaited_once_with(340, True, None)


@pytest.mark.asyncio
async def test_resume_processor_persists_generated_span_embeddings(monkeypatch):
    existing = SimpleNamespace(
        resume_hash="same-content",
        structured_json=None,
        parse_status="PARSED_ONLY",
    )
    service = ResumeProcessingService.__new__(ResumeProcessingService)
    service.db = SimpleNamespace(get=AsyncMock(return_value=existing))
    service.extractor = SimpleNamespace(
        extract=lambda _: {"skills": ["python"]}
    )

    class FakeEmbedder:
        def generate(self, _text):
            return [1.0, 0.0]

        def generate_batch(self, texts):
            return [[float(index), 1.0] for index, _ in enumerate(texts)]

    service.embedder = FakeEmbedder()
    service._store_result = AsyncMock()
    service._mark_candidate_processed = AsyncMock()
    monkeypatch.setattr(
        resume_processing_service,
        "split_text_spans",
        lambda *_args: ["Clean resume"],
    )

    outcome = await service.structure_and_store(
        candidate_id=340,
        raw_text="resume",
        cleaned="clean resume",
        content_hash="same-content",
    )

    assert outcome["status"] == "structured"
    assert service._store_result.await_args.kwargs["span_embeddings"] == {
        "Clean resume": [0.0, 1.0]
    }


@pytest.mark.asyncio
async def test_rule_semantic_and_final_queries_apply_candidate_eligibility(monkeypatch):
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
        embedding=None,
    )
    empty_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: []),
        all=lambda: [],
        scalar_one=lambda: 0,
    )

    rule_db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, processed_job]),
        scalar=AsyncMock(return_value=True),
        execute=AsyncMock(return_value=empty_result),
    )
    rule_result = await RuleScoringService(rule_db).score_job_against_all_candidates(101)
    rule_query = str(rule_db.execute.await_args_list[0].args[0])
    assert "candidate_raw.active_status IS true" in rule_query
    assert "candidate_raw.is_rejected" not in rule_query
    assert "candidate_raw.available_for_work IS true" in rule_query
    assert "candidate_raw.profile_completeness = :profile_completeness_1" in rule_query
    assert "candidate_raw.resume_processed IS true" in rule_query
    assert "resume_processed.parse_status = :parse_status_1" in rule_query
    assert rule_result["scored"] == 0

    semantic_db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, processed_job]),
        scalar=AsyncMock(return_value=True),
        execute=AsyncMock(return_value=empty_result),
    )
    semantic_result = await SemanticScoringService(
        semantic_db, matcher=object()
    ).generate_semantic_scores_for_job(101)
    semantic_query = str(semantic_db.execute.await_args.args[0])
    assert "candidate_raw.active_status IS true" in semantic_query
    assert "candidate_raw.is_rejected" not in semantic_query
    assert "candidate_raw.available_for_work IS true" in semantic_query
    assert "candidate_raw.profile_completeness = :profile_completeness_1" in semantic_query
    assert "candidate_raw.resume_processed IS true" in semantic_query
    assert "resume_processed.parse_status = :parse_status_1" in semantic_query
    assert semantic_result["status"] == "completed"
    assert semantic_result["llm_reviewed"] == 0

    monkeypatch.setattr(
        "app.services.final_scoring_service.get_cached_ranked_candidates",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "app.services.final_scoring_service.set_cached_ranked_candidates",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "app.services.final_scoring_service.invalidate_ranked_candidates_cache",
        AsyncMock(),
    )
    final_db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, processed_job]),
        scalar=AsyncMock(return_value=True),
        execute=AsyncMock(return_value=empty_result),
    )
    await FinalScoringService(final_db).get_ranked_candidates(101)
    count_query, page_query = [
        call.args[0] for call in final_db.execute.await_args_list
    ]
    assert "count(" in str(count_query).lower()
    assert "LIMIT" in str(page_query)
    assert "OFFSET" in str(page_query)
    final_query = str(page_query)
    assert "candidate_raw.active_status IS true" in final_query
    assert "candidate_raw.is_rejected" not in final_query
    assert "candidate_raw.available_for_work IS true" in final_query
    assert "candidate_raw.profile_completeness = :profile_completeness_1" in final_query
    assert "candidate_raw.resume_processed IS true" in final_query
    assert "resume_processed.parse_status = :parse_status_1" in final_query


@pytest.mark.asyncio
async def test_eligibility_uses_three_fields_and_ignores_legacy_rejection_flag():
    engine, db = await open_sqlite_session(
        CandidateRaw.__table__, CandidateJobScore.__table__
    )
    try:
        db.add_all([
            CandidateRaw(candidate_id=1, active_status=True, is_rejected=False,
                         available_for_work=True, profile_completeness="COMPLETE"),
            CandidateRaw(candidate_id=2, active_status=True, is_rejected=False,
                         available_for_work=False, profile_completeness="COMPLETE"),
            CandidateRaw(candidate_id=3, active_status=True, is_rejected=False,
                         available_for_work=True, profile_completeness=None),
            CandidateRaw(candidate_id=4, active_status=True, is_rejected=False,
                         available_for_work=None, profile_completeness="COMPLETE"),
            CandidateRaw(candidate_id=5, active_status=True, is_rejected=True,
                         available_for_work=True, profile_completeness="COMPLETE"),
            CandidateRaw(candidate_id=6, active_status=False, is_rejected=False,
                         available_for_work=True, profile_completeness="COMPLETE"),
            CandidateRaw(candidate_id=7, active_status=True, is_rejected=False,
                         available_for_work=True, profile_completeness="INCOMPLETE"),
        ])
        await db.commit()

        assert await is_candidate_eligible(db, 1) is True
        assert await is_candidate_eligible(db, 5) is True
        for candidate_id in (2, 3, 4, 6, 7):
            assert await is_candidate_eligible(db, candidate_id) is False

        repo = PostgresCandidateRepository(db)
        await repo.update_active_statuses([{
            "candidate_id": 1,
            "active_status": True,
            "is_rejected": None,
            "available_for_work": False,
            "profile_completeness": "COMPLETE",
        }])
        assert await is_candidate_eligible(db, 1) is False
        assert (await db.get(CandidateRaw, 1)).is_rejected is False

        await repo.update_active_statuses([{
            "candidate_id": 1,
            "active_status": True,
            "is_rejected": False,
            "available_for_work": True,
            "profile_completeness": "COMPLETE",
        }])
        assert await is_candidate_eligible(db, 1) is True
    finally:
        await db.close()
        await engine.dispose()
