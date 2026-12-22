from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from botocore.exceptions import ClientError
from sqlalchemy.dialects import postgresql

from app.config import settings
from app.database.models import CandidateRaw, JobRaw
from app.services import (
    batch_processing_service,
    job_processing_service,
    resume_processing_service,
)
from app.services.batch_processing_service import BatchProcessingService
from app.services.job_processing_service import JobProcessingService
from app.services.processing_claim_service import (
    claim_pending_jobs,
    claim_pending_resumes,
    release_job_claim,
)
from app.services.resume_processing_service import ResumeProcessingService
from app.services.s3_service import S3Service
from app.services.s3_service import S3ObjectNotFoundError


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
    assert "resume_processed.processed_at" in sql
    assert "resume_processed.processed_at >" in sql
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
    assert "job_processed.processed_at >" in sql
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


@pytest.mark.parametrize(
    ("source", "expected_bucket", "expected_key"),
    [
        (
            "https://ebench-prod.s3.ap-south-1.amazonaws.com/"
            "resume/Ananya_Mishra_MA191882/Ashish_Resume_(1)_1797487753710.pdf",
            "ebench-prod",
            "resume/Ananya_Mishra_MA191882/Ashish_Resume_(1)_1797487753710.pdf",
        ),
        (
            "https://ebench-prod.s3.ap-south-1.amazonaws.com/"
            "veenayak_Resume_2025.pdf",
            "ebench-prod",
            "veenayak_Resume_2025.pdf",
        ),
        (
            "https://ebench-prod.s3.ap-south-1.amazonaws.com/"
            "resume/Priya_Sharma_SP816880/resume-demo_1797590782176.pdf",
            "ebench-prod",
            "resume/Priya_Sharma_SP816880/resume-demo_1797590782176.pdf",
        ),
        (
            "https://ebench-prod.s3.ap-south-1.amazonaws.com/resume_(1).pdf",
            "ebench-prod",
            "resume_(1).pdf",
        ),
        (
            "https://s3.ap-south-1.amazonaws.com/ebench-prod/resume/file%20name.pdf",
            "ebench-prod",
            "resume/file name.pdf",
        ),
        (
            "s3://ebench-prod/resume/file.pdf",
            "ebench-prod",
            "resume/file.pdf",
        ),
        (
            "https://cdn.example.com/resume/file.pdf?download=1",
            "configured-bucket",
            "resume/file.pdf",
        ),
        (
            "resume/file%20name.pdf",
            "configured-bucket",
            "resume/file%20name.pdf",
        ),
    ],
)
def test_s3_url_uses_url_bucket_and_decodes_object_key(
    source, expected_bucket, expected_key
):
    assert S3Service._extract_location(
        source,
        default_bucket="configured-bucket",
    ) == (expected_bucket, expected_key)


def test_s3_download_uses_bucket_from_full_object_url():
    service = S3Service.__new__(S3Service)
    service.bucket = "configured-bucket"
    service.client = MagicMock()
    body = MagicMock()
    body.read.return_value = b"resume bytes"
    service.client.get_object.return_value = {"Body": body}

    result = service.download_file(
        "https://ebench-prod.s3.ap-south-1.amazonaws.com/"
        "resume/candidate/resume.pdf"
    )

    assert result == b"resume bytes"
    service.client.get_object.assert_called_once_with(
        Bucket="ebench-prod",
        Key="resume/candidate/resume.pdf",
    )


def test_s3_missing_key_raises_a_classifiable_error():
    service = S3Service.__new__(S3Service)
    service.bucket = "configured-bucket"
    service.client = MagicMock()
    service.client.get_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey", "Message": "missing"}},
        "GetObject",
    )

    with pytest.raises(S3ObjectNotFoundError, match="bucket=ebench-prod"):
        service.download_file(
            "https://ebench-prod.s3.ap-south-1.amazonaws.com/"
            "resume/candidate/resume.pdf"
        )


@pytest.mark.asyncio
async def test_missing_s3_object_is_quarantined_until_source_changes(monkeypatch):
    service = ResumeProcessingService.__new__(ResumeProcessingService)
    service.db = SimpleNamespace()
    service._store_result = AsyncMock()
    service._mark_candidate_processed = AsyncMock()
    monkeypatch.setattr(
        resume_processing_service,
        "refresh_resume_claims",
        AsyncMock(return_value=1),
    )

    result = await service.record_source_missing(
        425,
        "claim-owner",
        S3ObjectNotFoundError("S3 object not found"),
    )

    assert result["status"] == "source_missing"
    service._store_result.assert_awaited_once()
    assert service._store_result.await_args.kwargs["parse_status"] == "SOURCE_MISSING"
    service._mark_candidate_processed.assert_awaited_once_with(
        425,
        True,
        claim_owner="claim-owner",
    )


@pytest.mark.asyncio
async def test_parallel_resume_batch_persists_missing_s3_object_terminally(monkeypatch):
    candidate = SimpleNamespace(
        candidate_id=425,
        resume_file_url="https://ebench-prod.s3.ap-south-1.amazonaws.com/missing.pdf",
        resume_file_name="missing.pdf",
    )
    db = FakeSession([candidate])
    service = BatchProcessingService.__new__(BatchProcessingService)
    service.db = db

    class FakeResumeService:
        def __init__(self):
            self.record_source_missing = AsyncMock(
                return_value={"candidate_id": 425, "status": "source_missing"}
            )

        @staticmethod
        def fetch_and_clean_sync(*_args):
            raise S3ObjectNotFoundError("S3 object not found")

    service.resume_service = FakeResumeService()
    claim = AsyncMock(side_effect=[[425], []])
    monkeypatch.setattr(batch_processing_service, "claim_pending_resumes", claim)
    monkeypatch.setattr(
        batch_processing_service,
        "refresh_resume_claims",
        AsyncMock(return_value=1),
    )
    monkeypatch.setattr(
        batch_processing_service,
        "release_resume_claim",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        batch_processing_service.settings,
        "GROQ_BATCH_DELAY_SECONDS",
        0,
    )

    summary = await service.process_all_resumes_parallel_fetch()

    assert summary["status"] == "partial"
    assert summary["failed"] == 1
    assert "S3 object not found" in summary["failed_details"][0]["reason"]
    service.resume_service.record_source_missing.assert_awaited_once()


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
async def test_empty_resume_text_is_recorded_as_failure_without_model_calls(monkeypatch):
    service = ResumeProcessingService.__new__(ResumeProcessingService)
    service.db = SimpleNamespace(get=AsyncMock(return_value=None))
    service.extractor = SimpleNamespace(extract=MagicMock())
    service.embedder = SimpleNamespace(generate=MagicMock())
    service._store_result = AsyncMock()
    service._mark_candidate_processed = AsyncMock()
    monkeypatch.setattr(
        resume_processing_service,
        "refresh_resume_claims",
        AsyncMock(return_value=1),
    )

    outcome = await service.structure_and_store(
        282,
        raw_text="",
        cleaned="",
        content_hash="empty-resume",
        claim_owner="worker-token",
    )

    assert outcome["status"] == "failed"
    service.extractor.extract.assert_not_called()
    service.embedder.generate.assert_not_called()
    assert service._store_result.await_args.kwargs["parse_status"] == "FAILED"
    assert "No text could be extracted" in (
        service._store_result.await_args.kwargs["parse_error"]
    )
    service._mark_candidate_processed.assert_awaited_once_with(
        282,
        False,
        claim_owner="worker-token",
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
