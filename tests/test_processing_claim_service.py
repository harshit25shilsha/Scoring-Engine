from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.database.models import CandidateRaw, JobRaw
from app.services import job_processing_service, resume_processing_service
from app.services.job_processing_service import JobProcessingService
from app.services.processing_claim_service import (
    claim_pending_jobs,
    claim_pending_resumes,
    release_job_claim,
)
from app.services.resume_processing_service import ResumeProcessingService


class FakeResult:
    def __init__(self, values=None, rowcount=0):
        self.values = values or []
        self.rowcount = rowcount

    def scalars(self):
        return self

    def all(self):
        return self.values


class FakeSession:
    def __init__(self, values=None, rowcount=0):
        self.values = values or []
        self.rowcount = rowcount
        self.statement = None
        self.parameters = None
        self.commits = 0

    async def execute(self, statement, parameters=None):
        self.statement = statement
        self.parameters = parameters
        return FakeResult(self.values, self.rowcount)

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_resume_claim_is_atomic_skips_locked_rows_and_recovers_stale_claims():
    db = FakeSession([11, 12])

    claimed = await claim_pending_resumes(db, "worker-token", limit=2)
    sql = str(db.statement.compile(dialect=postgresql.dialect()))

    assert claimed == [11, 12]
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "resume_processing_owner" in sql
    assert "resume_processing_claimed_at" in sql
    assert "resume_processed IS false" in sql
    assert "candidate_raw.active_status IS true" in sql
    assert "candidate_raw.is_rejected" not in sql
    assert "INTERVAL '1 minute'" in sql
    assert "resume_processing_owner IS NULL" in sql
    assert db.parameters == {
        "stale_minutes": settings.PROCESSING_CLAIM_TIMEOUT_MINUTES
    }
    assert db.commits == 1


@pytest.mark.asyncio
async def test_job_claim_only_selects_posted_unprocessed_jds():
    db = FakeSession([42])

    claimed = await claim_pending_jobs(db, "worker-token", limit=1)
    sql = str(db.statement.compile(dialect=postgresql.dialect()))

    assert claimed == [42]
    assert "jobs_raw.jd_processed IS false" in sql
    assert "jobs_raw.jobs_posted_status = %(jobs_posted_status_1)s" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql


@pytest.mark.asyncio
async def test_claim_release_requires_matching_owner():
    db = FakeSession(rowcount=1)

    released = await release_job_claim(db, 42, "worker-token")
    sql = str(db.statement.compile(dialect=postgresql.dialect()))

    assert released
    assert "jobs_raw.jd_processing_owner = %(jd_processing_owner_1)s" in sql
    assert "jd_processing_claimed_at" in sql
    assert db.statement.compile(dialect=postgresql.dialect()).params[
        "jd_processing_claimed_at"
    ] is None
    assert db.commits == 1


def test_processing_claim_fields_are_persisted_on_raw_models():
    assert "resume_processing_owner" in CandidateRaw.__table__.columns
    assert "resume_processing_claimed_at" in CandidateRaw.__table__.columns
    assert "jd_processing_owner" in JobRaw.__table__.columns
    assert "jd_processing_claimed_at" in JobRaw.__table__.columns


@pytest.mark.asyncio
async def test_direct_resume_processing_skips_record_claimed_by_another_worker(monkeypatch):
    candidate = CandidateRaw(
        candidate_id=17,
        resume_file_url="s3://bucket/resume.pdf",
        resume_file_name="resume.pdf",
    )
    db = SimpleNamespace(get=AsyncMock(return_value=candidate))
    service = ResumeProcessingService.__new__(ResumeProcessingService)
    service.db = db
    monkeypatch.setattr(
        resume_processing_service, "is_candidate_eligible", AsyncMock(return_value=True)
    )
    acquire = AsyncMock(return_value=False)
    monkeypatch.setattr(resume_processing_service, "claim_resume", acquire)

    outcome = await service.process_candidate(17)

    assert outcome["status"] == "already_processing"
    acquire.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_resume_processing_does_not_filter_legacy_rejection_flag(monkeypatch):
    candidate = CandidateRaw(
        candidate_id=17,
        active_status=True,
        is_rejected=True,
        resume_file_url="s3://bucket/resume.pdf",
        resume_file_name="resume.pdf",
    )
    db = SimpleNamespace(get=AsyncMock(return_value=candidate))
    service = ResumeProcessingService.__new__(ResumeProcessingService)
    service.db = db
    monkeypatch.setattr(
        resume_processing_service, "is_candidate_eligible", AsyncMock(return_value=True)
    )
    acquire = AsyncMock(return_value=False)
    monkeypatch.setattr(resume_processing_service, "claim_resume", acquire)

    outcome = await service.process_candidate(17)

    assert outcome["status"] == "already_processing"
    acquire.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_job_processing_skips_record_claimed_by_another_worker(monkeypatch):
    job = JobRaw(
        job_id=29,
        job_description="A posted job description",
        jobs_posted_status="POSTED",
    )
    db = SimpleNamespace(get=AsyncMock(return_value=job))
    service = JobProcessingService.__new__(JobProcessingService)
    service.db = db
    acquire = AsyncMock(return_value=False)
    monkeypatch.setattr(job_processing_service, "claim_job", acquire)
    monkeypatch.setattr(
        job_processing_service, "is_job_posted", AsyncMock(return_value=True)
    )

    outcome = await service.process_job(29)

    assert outcome["status"] == "already_processing"
    acquire.assert_awaited_once()


@pytest.mark.asyncio
async def test_same_hash_parsed_only_resume_is_retried_not_marked_unchanged():
    existing = SimpleNamespace(resume_hash="same-hash", structured_json=None)
    service = ResumeProcessingService.__new__(ResumeProcessingService)
    service.db = SimpleNamespace(get=AsyncMock(return_value=existing))
    service.extractor = SimpleNamespace(extract=MagicMock(return_value=None))
    service.embedder = SimpleNamespace()
    service._store_result = AsyncMock()
    service._mark_candidate_processed = AsyncMock()

    outcome = await service.structure_and_store(
        71,
        "raw text",
        "clean text",
        "same-hash",
    )

    assert outcome["status"] == "parsed_only"
    service.extractor.extract.assert_called_once_with("clean text")
    service._store_result.assert_awaited_once()
    service._mark_candidate_processed.assert_awaited_once_with(
        71,
        False,
        None,
    )


@pytest.mark.asyncio
async def test_same_hash_parsed_only_job_is_retried_and_stays_pending(monkeypatch):
    job = SimpleNamespace(
        job_id=83,
        job_description="same JD",
        jobs_posted_status="POSTED",
    )
    existing = SimpleNamespace(jd_hash="same-hash", structured_json=None)
    service = JobProcessingService.__new__(JobProcessingService)
    service.db = SimpleNamespace(
        get=AsyncMock(side_effect=[job, existing]),
    )
    service.extractor = SimpleNamespace(extract=MagicMock(return_value=None))
    service.embedder = SimpleNamespace()
    service._store_result = AsyncMock()
    service._mark_job_processed = AsyncMock()
    monkeypatch.setattr(job_processing_service, "hash_text", lambda _: "same-hash")
    monkeypatch.setattr(
        job_processing_service, "is_job_posted", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        job_processing_service, "refresh_job_claims", AsyncMock(return_value=1)
    )

    outcome = await service._process_claimed_job(83, "worker-token")

    assert outcome["status"] == "parsed_only"
    service.extractor.extract.assert_called_once_with("same JD")
    service._store_result.assert_awaited_once()
    service._mark_job_processed.assert_awaited_once_with(
        83,
        False,
        "worker-token",
    )
