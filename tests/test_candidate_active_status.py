from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.models import CandidateJobScore, CandidateRaw, JobProcessed, JobRaw
from app.repositories.mysql.candidate_repository import (
    CandidateRepository as MySQLCandidateRepository,
)
from app.repositories.postgres.candidate_repository import (
    CandidateRepository as PostgresCandidateRepository,
)
from app.services.auto_scoring_service import AutoScoringService
from app.services.final_scoring_service import FinalScoringService
from app.services.rule_scoring_service import RuleScoringService
from app.services.semantic_scoring_service import SemanticScoringService
from app.services.candidate_eligibility import is_candidate_eligible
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
async def test_candidate_initial_and_incremental_sync_reconcile_full_snapshot(monkeypatch):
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

        async def get_updated_since(self, since):
            calls.append("incremental_content")
            return []

        async def get_all_active_statuses(self):
            calls.append("status_snapshot")
            return [{
                "candidate_id": 11,
                "active_status": False,
                "is_rejected": False,
                "available_for_work": True,
                "profile_completeness": "COMPLETE",
            }]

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

    class FakeSyncRepository:
        def __init__(self, db):
            pass

        async def get_last_sync_time(self, entity_name):
            return datetime(2026, 1, 1)

        async def update_last_sync_time(self, entity_name, sync_time):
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

    assert calls.count("status_snapshot") == 2
    assert calls.count("status_update") == 2
    assert calls.count("content_upsert") == 2
    assert calls.count(("invalidate", 1001)) == 2


@pytest.mark.asyncio
async def test_failed_or_incomplete_candidate_snapshot_does_not_update_target():
    pg_repo = SimpleNamespace(update_active_statuses=AsyncMock())
    service = CandidateSyncService()

    failing_mysql_repo = SimpleNamespace(
        get_all_active_statuses=AsyncMock(side_effect=RuntimeError("source unavailable"))
    )
    with pytest.raises(RuntimeError, match="source unavailable"):
        await service._reconcile_active_statuses(failing_mysql_repo, pg_repo)
    pg_repo.update_active_statuses.assert_not_awaited()

    incomplete_mysql_repo = SimpleNamespace(
        get_all_active_statuses=AsyncMock(return_value=[{"candidate_id": 10}])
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
                    jobs_posted_status TEXT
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
                CREATE TABLE candidate_job_scores (
                    job_id INTEGER,
                    candidate_id INTEGER,
                    overall_score FLOAT
                )
            """))
            await connection.execute(text("""
                CREATE TABLE resume_processed (
                    candidate_id INTEGER,
                    structured_json TEXT
                )
            """))
            await connection.execute(text("""
                INSERT INTO jobs_raw VALUES (101, 1, 'POSTED')
            """))
            await connection.execute(text("""
                INSERT INTO candidate_raw VALUES (10, 1, 0, 1, 'COMPLETE'), (11, 0, 0, 1, 'COMPLETE')
            """))
            await connection.execute(text("""
                INSERT INTO resume_processed VALUES (10, '{}'), (11, '{}')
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
                    jobs_posted_status TEXT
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
                CREATE TABLE candidate_job_scores (
                    job_id INTEGER,
                    candidate_id INTEGER,
                    overall_score FLOAT
                )
            """))
            await connection.execute(text("""
                CREATE TABLE resume_processed (
                    candidate_id INTEGER,
                    structured_json TEXT
                )
            """))
            await connection.execute(text(
                "INSERT INTO jobs_raw VALUES (101, 1, 'POSTED')"
            ))
            await connection.execute(text(
                "INSERT INTO candidate_raw VALUES (10, 1, 1, 1, 'COMPLETE')"
            ))
            await connection.execute(text(
                "INSERT INTO resume_processed VALUES (10, '{}')"
            ))

        async with async_sessionmaker(engine)() as db:
            service = AutoScoringService.__new__(AutoScoringService)
            service.db = db
            assert await service.find_jobs_needing_scoring(10) == [101]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rule_semantic_and_final_queries_apply_candidate_eligibility(monkeypatch):
    posted_job = JobRaw(job_id=101, job_status=True, jobs_posted_status="POSTED")
    processed_job = JobProcessed(job_id=101, structured_json="{}", embedding=None)
    empty_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: []),
        all=lambda: [],
    )

    rule_db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, processed_job]),
        scalar=AsyncMock(return_value="POSTED"),
        execute=AsyncMock(return_value=empty_result),
    )
    rule_result = await RuleScoringService(rule_db).score_job_against_all_candidates(101)
    rule_query = str(rule_db.execute.await_args_list[0].args[0])
    assert "candidate_raw.active_status IS true" in rule_query
    assert "candidate_raw.is_rejected" not in rule_query
    assert "candidate_raw.available_for_work IS true" in rule_query
    assert "candidate_raw.profile_completeness = :profile_completeness_1" in rule_query
    assert rule_result["scored"] == 0

    semantic_db = SimpleNamespace(
        get=AsyncMock(side_effect=[posted_job, processed_job]),
        scalar=AsyncMock(return_value="POSTED"),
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
        get=AsyncMock(return_value=posted_job),
        scalar=AsyncMock(return_value="POSTED"),
        execute=AsyncMock(return_value=empty_result),
    )
    await FinalScoringService(final_db).get_ranked_candidates(101)
    final_query = str(final_db.execute.await_args.args[0])
    assert "candidate_raw.active_status IS true" in final_query
    assert "candidate_raw.is_rejected" not in final_query
    assert "candidate_raw.available_for_work IS true" in final_query
    assert "candidate_raw.profile_completeness = :profile_completeness_1" in final_query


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
