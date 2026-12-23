import asyncio
from collections import OrderedDict
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from app.embeddings.embedding_service import EmbeddingService
from app.services import (
    auto_scoring_service,
    rule_scoring_service,
    semantic_scoring_service,
)
from app.services.auto_scoring_service import AutoScoringService
from app.services.rule_scoring_service import RuleScoringService
from app.services.semantic_scoring_service import SemanticScoringService
from app.scoring.similarity import blend_fallback_score


async def _run_without_redis_lock(operation, *, lock_name):
    return await operation()


@pytest.mark.asyncio
async def test_scoring_cycle_reports_failed_job_ids_and_stops_incomplete_jobs(monkeypatch):
    service = AutoScoringService.__new__(AutoScoringService)
    service.db = SimpleNamespace(rollback=AsyncMock())
    service.find_jobs_needing_scoring = AsyncMock(return_value=[101, 102])
    service._execute_job = AsyncMock(side_effect=[
        {
            "job_id": 101,
            "status": "partial",
            "rule": {"status": "completed", "scored": 5, "skipped": 1},
        },
        {"job_id": 102, "status": "job_not_ready"},
    ])
    monkeypatch.setattr(auto_scoring_service, "has_sufficient_budget", lambda: True)
    monkeypatch.setattr(
        auto_scoring_service, "run_with_execution_lock", _run_without_redis_lock
    )

    result = await service.run_scoring_cycle()

    assert result["status"] == "partial"
    assert result["jobs_attempted"] == 2
    assert result["jobs_processed"] == 0
    assert result["failed_job_ids"] == [101, 102]
    assert result["details"][0]["status"] == "partial"
    assert result["details"][1]["status"] == "job_not_ready"
    assert service._execute_job.await_count == 2


@pytest.mark.asyncio
async def test_job_scoring_stops_when_rule_stage_is_not_ready():
    service = AutoScoringService.__new__(AutoScoringService)
    service.rule_service = SimpleNamespace(
        score_job_against_all_candidates=AsyncMock(
            return_value={"status": "job_not_ready"}
        )
    )
    service.semantic_service = SimpleNamespace(
        generate_semantic_scores_for_job=AsyncMock()
    )
    service.final_service = SimpleNamespace(finalize_scores_for_job=AsyncMock())

    result = await service._score_job(102)

    assert result == {
        "job_id": 102,
        "status": "job_not_ready",
        "rule": {"status": "job_not_ready"},
    }
    service.semantic_service.generate_semantic_scores_for_job.assert_not_awaited()
    service.final_service.finalize_scores_for_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_semantic_cycle_still_finalizes_completed_pairs():
    service = AutoScoringService.__new__(AutoScoringService)
    service.rule_service = SimpleNamespace(
        score_job_against_all_candidates=AsyncMock(
            return_value={"status": "completed", "scored": 1, "skipped": 0}
        )
    )
    service.semantic_service = SimpleNamespace(
        generate_semantic_scores_for_job=AsyncMock(
            return_value={"status": "partial", "remaining": 1}
        )
    )
    service.final_service = SimpleNamespace(
        finalize_scores_for_job=AsyncMock(
            return_value={"status": "completed", "finalized": 1}
        )
    )

    result = await service._score_job(101)

    assert result["status"] == "partial"
    assert result["final"]["finalized"] == 1
    service.final_service.finalize_scores_for_job.assert_awaited_once_with(101)


@pytest.mark.asyncio
async def test_rule_scoring_flush_counts_persisted_scores_without_error(monkeypatch):
    job = SimpleNamespace(jd_processed=True, last_synced_at=None)
    processed_job = SimpleNamespace(
        parse_status="STRUCTURED",
        structured_json="{}",
        embedding=None,
        processed_at=None,
        jd_hash=None,
    )
    resume = SimpleNamespace(candidate_id=1, processed_at=None, resume_hash=None)
    candidate = SimpleNamespace(candidate_id=1, last_synced_at=None)
    resume_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [resume])
    )
    candidate_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [candidate])
    )
    db = SimpleNamespace(
        get=AsyncMock(side_effect=[job, processed_job]),
        execute=AsyncMock(side_effect=[resume_result, candidate_result]),
    )
    service = RuleScoringService(db)
    service._fetch_bulk_similarities = AsyncMock(return_value={})
    service._score_pair = AsyncMock(return_value={"candidate_id": 1, "job_id": 101})
    service._persist_score_batch = AsyncMock(return_value=1)
    monkeypatch.setattr(
        rule_scoring_service, "is_job_posted", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        rule_scoring_service, "invalidate_ranked_candidates_cache", AsyncMock()
    )

    result = await service.score_job_against_all_candidates(101)

    assert result == {
        "job_id": 101,
        "status": "completed",
        "scored": 1,
        "skipped": 0,
    }
    assert "candidate_job_scores.rule_score IS NOT NULL" in str(
        db.execute.await_args_list[0].args[0]
    )
    service._persist_score_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_rule_scoring_uses_configured_page_size(monkeypatch):
    job = SimpleNamespace(jd_processed=True, last_synced_at=None)
    processed_job = SimpleNamespace(
        parse_status="STRUCTURED",
        structured_json="{}",
        embedding=None,
        processed_at=None,
        jd_hash=None,
    )
    resume = SimpleNamespace(candidate_id=1, processed_at=None, resume_hash=None)
    candidate = SimpleNamespace(candidate_id=1, last_synced_at=None)
    resume_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [resume])
    )
    candidate_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [candidate])
    )
    empty_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [])
    )
    db = SimpleNamespace(
        get=AsyncMock(side_effect=[job, processed_job]),
        execute=AsyncMock(
            side_effect=[resume_result, candidate_result, empty_result]
        ),
    )
    service = RuleScoringService(db)
    service._fetch_bulk_similarities = AsyncMock(return_value={})
    service._score_pair = AsyncMock(return_value={"candidate_id": 1, "job_id": 101})
    service._persist_score_batch = AsyncMock(return_value=1)
    monkeypatch.setattr(
        rule_scoring_service, "is_job_posted", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        rule_scoring_service, "invalidate_ranked_candidates_cache", AsyncMock()
    )
    monkeypatch.setattr(rule_scoring_service.settings, "RULE_SCORE_PAGE_SIZE", 1)

    result = await service.score_job_against_all_candidates(101)

    assert result["status"] == "completed"
    assert db.execute.await_count == 3
    service._persist_score_batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_rule_scoring_reports_page_progress(monkeypatch):
    job = SimpleNamespace(jd_processed=True, last_synced_at=None)
    processed_job = SimpleNamespace(
        parse_status="STRUCTURED",
        structured_json="{}",
        embedding=None,
        processed_at=None,
        jd_hash=None,
    )
    resume = SimpleNamespace(candidate_id=1, processed_at=None, resume_hash=None)
    candidate = SimpleNamespace(candidate_id=1, last_synced_at=None)
    count_result = SimpleNamespace(scalar_one=lambda: 1)
    resume_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [resume])
    )
    candidate_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [candidate])
    )
    empty_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [])
    )
    db = SimpleNamespace(
        get=AsyncMock(side_effect=[job, processed_job]),
        execute=AsyncMock(
            side_effect=[
                count_result,
                resume_result,
                candidate_result,
                empty_result,
            ]
        ),
    )
    service = RuleScoringService(db)
    service._fetch_bulk_similarities = AsyncMock(return_value={})
    service._score_pair = AsyncMock(return_value={"candidate_id": 1, "job_id": 101})
    service._persist_score_batch = AsyncMock(return_value=1)
    progress_callback = AsyncMock()
    monkeypatch.setattr(
        rule_scoring_service, "is_job_posted", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        rule_scoring_service, "invalidate_ranked_candidates_cache", AsyncMock()
    )
    monkeypatch.setattr(rule_scoring_service.settings, "RULE_SCORE_PAGE_SIZE", 1)

    await service.score_job_against_all_candidates(
        101,
        progress_callback=progress_callback,
    )

    assert progress_callback.await_args_list == [
        call("rule_scoring", 0, 1),
        call("rule_scoring", 1, 1),
    ]


@pytest.mark.asyncio
async def test_rule_persistence_does_not_reset_completed_score(monkeypatch):
    existing = SimpleNamespace(candidate_id=1, rule_score=90.0)
    result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [existing])
    )
    eligible_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [1])
    )
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[eligible_result, result]),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    service = RuleScoringService(db)
    record_batch = AsyncMock()
    monkeypatch.setattr(rule_scoring_service, "record_rule_score_batch", record_batch)

    persisted = await service._persist_score_batch(
        [{
            "candidate_id": 1,
            "job_id": 101,
            "rule_score": 50.0,
            "generated_at": None,
        }]
    )

    assert persisted == 0
    assert existing.rule_score == 90.0
    db.commit.assert_awaited_once()
    record_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_llm_review_gets_fallback_and_completes_ready_pair(monkeypatch):
    pending = SimpleNamespace(
        id=11,
        candidate_id=3,
        rule_score=90.0,
        embedding_similarity=85.0,
        evidence="{}",
        missing_skills="[]",
    )
    claimed = SimpleNamespace(
        id=11,
        candidate_id=3,
        rule_score=90.0,
        embedding_similarity=85.0,
        evidence="{}",
        missing_skills="[]",
    )
    fallback = SimpleNamespace(
        id=11,
        candidate_id=3,
        rule_score=90.0,
        embedding_similarity=85.0,
        semantic_score=None,
    )
    resume = SimpleNamespace(
        candidate_id=3,
        structured_json='{"skills":[]}',
        cleaned_text="Python experience",
        resume_text="Python experience",
    )

    def scalar_result(rows):
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: rows)
        )

    class VersionRow(tuple):
        def __new__(cls, candidate_id, last_synced_at, processed_at, resume_hash):
            return super().__new__(
                cls, (candidate_id, last_synced_at, processed_at, resume_hash)
            )

        candidate_id = property(lambda self: self[0])

    db = SimpleNamespace(
        get=AsyncMock(
            side_effect=[
                SimpleNamespace(jd_processed=True, last_synced_at=None),
                SimpleNamespace(
                    parse_status="STRUCTURED",
                    structured_json="{}",
                    processed_at=None,
                    jd_hash=None,
                ),
            ]
        ),
        execute=AsyncMock(side_effect=[
            scalar_result([pending]),
            SimpleNamespace(all=lambda: [VersionRow(3, None, None, None)]),
            scalar_result([resume]),
            SimpleNamespace(scalar_one_or_none=lambda: claimed),
            scalar_result([fallback]),
            SimpleNamespace(one_or_none=lambda: (None, None, None)),
            SimpleNamespace(one_or_none=lambda: (None, None, None)),
            SimpleNamespace(scalar_one=lambda: 0),
        ]),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    service = SemanticScoringService(db, matcher=object())
    service._compare = AsyncMock(side_effect=RuntimeError("LLM unavailable"))
    monkeypatch.setattr(
        semantic_scoring_service, "is_job_posted", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        semantic_scoring_service,
        "is_candidate_eligible",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        semantic_scoring_service,
        "is_candidate_resume_ready",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        semantic_scoring_service.settings,
        "SEMANTIC_REVIEW_MIN_RULE_SCORE",
        0,
    )
    monkeypatch.setattr(
        semantic_scoring_service.settings,
        "SEMANTIC_REVIEW_TOP_N_PER_JOB",
        5,
    )
    monkeypatch.setattr(
        semantic_scoring_service.settings,
        "GROQ_BATCH_DELAY_SECONDS",
        0,
    )

    result = await service.generate_semantic_scores_for_job(101)

    assert result["status"] == "completed"
    assert result["llm_failed"] == 1
    assert result["fallback_scored"] == 1
    assert fallback.semantic_score == blend_fallback_score(85.0, 90.0)
    assert fallback.score_source == "embedding_fallback"
    db.rollback.assert_awaited_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_rule_embedding_work_does_not_block_event_loop(monkeypatch):
    started = Event()
    release = Event()

    def blocking_generate_batch(_self, texts):
        started.set()
        if not release.wait(timeout=2):
            raise TimeoutError("test did not release embedding work")
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(EmbeddingService, "__init__", lambda _self: None)
    monkeypatch.setattr(
        EmbeddingService,
        "generate_batch",
        blocking_generate_batch,
    )
    monkeypatch.setattr(
        rule_scoring_service,
        "split_text_spans",
        lambda *_args: ["Python in production"],
    )

    task = asyncio.create_task(
        RuleScoringService._semantic_skill_evidence(
            ["Python"], ["Python"], "Python in production"
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=1)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    matches, _, _ = await task
    assert matches


@pytest.mark.asyncio
async def test_rule_embedding_evidence_reuses_persistent_span_vectors(monkeypatch):
    load_calls = []
    store_calls = []
    generated_texts = []

    async def load_vectors(db, candidate_id, resume_hash, spans):
        load_calls.append((db, candidate_id, resume_hash, spans))
        return {"Stored span": [1.0, 0.0]}

    async def store_vectors(db, candidate_id, resume_hash, vectors):
        store_calls.append((db, candidate_id, resume_hash, vectors))

    def generate_batch(_self, texts):
        generated_texts.extend(texts)
        return [[1.0, 0.0] if text == "Python" else [0.0, 1.0] for text in texts]

    monkeypatch.setattr(
        rule_scoring_service,
        "load_resume_span_embeddings",
        load_vectors,
    )
    monkeypatch.setattr(
        rule_scoring_service,
        "store_resume_span_embeddings",
        store_vectors,
    )
    monkeypatch.setattr(
        rule_scoring_service,
        "split_text_spans",
        lambda *_args: ["Stored span", "New span"],
    )
    monkeypatch.setattr(EmbeddingService, "__init__", lambda _self: None)
    monkeypatch.setattr(EmbeddingService, "generate_batch", generate_batch)

    db = AsyncMock()
    await RuleScoringService._semantic_skill_evidence(
        ["Python"],
        ["Python"],
        "resume text",
        db=db,
        candidate_id=123,
        resume_hash="resume-hash",
    )

    assert load_calls == [
        (db, 123, "resume-hash", ["Stored span", "New span"])
    ]
    assert generated_texts == ["Python", "New span"]
    assert store_calls == [
        (db, 123, "resume-hash", {"New span": [0.0, 1.0]})
    ]


def test_embedding_batch_reuses_cached_and_duplicate_text_embeddings(monkeypatch):
    class FakeModel:
        def __init__(self):
            self.encoded_batches = []

        def encode(self, texts, *, normalize_embeddings, batch_size):
            assert normalize_embeddings is True
            assert batch_size == 32
            self.encoded_batches.append(texts)
            return [[float(len(text)), 1.0] for text in texts]

    model = FakeModel()
    monkeypatch.setattr(EmbeddingService, "_model", model)
    monkeypatch.setattr(EmbeddingService, "_embedding_cache", OrderedDict())
    monkeypatch.setattr(
        "app.embeddings.embedding_service.settings.EMBEDDING_MODEL_NAME",
        "test-model",
    )
    monkeypatch.setattr(
        "app.embeddings.embedding_service.settings.EMBEDDINGS_DIMENSIONS",
        2,
    )
    cache_events = []
    cache_sizes = []
    monkeypatch.setattr(
        "app.embeddings.embedding_service.record_embedding_cache_event",
        cache_events.append,
    )
    monkeypatch.setattr(
        "app.embeddings.embedding_service.record_embedding_cache_size",
        cache_sizes.append,
    )

    service = EmbeddingService()
    first = service.generate_batch(["resume span", "resume span", "job skill"])
    second = service.generate_batch(["resume span", "new span", ""])

    assert first[0] == first[1]
    assert first[0] == [11.0, 1.0]
    assert second[0] == first[0]
    assert second[1] == [8.0, 1.0]
    assert second[2] == [0.0, 0.0]
    assert model.encoded_batches == [
        ["resume span", "job skill"],
        ["new span"],
    ]
    assert cache_events == ["miss", "miss", "miss", "hit", "miss"]
    assert cache_sizes == [2, 3]


def test_embedding_cache_records_eviction(monkeypatch):
    class FakeModel:
        def encode(self, texts, *, normalize_embeddings, batch_size):
            return [[float(len(text)), 1.0] for text in texts]

    monkeypatch.setattr(EmbeddingService, "_model", FakeModel())
    monkeypatch.setattr(EmbeddingService, "_embedding_cache", OrderedDict())
    monkeypatch.setattr(EmbeddingService, "_cache_max_entries", 1)
    monkeypatch.setattr(
        "app.embeddings.embedding_service.settings.EMBEDDING_MODEL_NAME",
        "test-model",
    )
    monkeypatch.setattr(
        "app.embeddings.embedding_service.settings.EMBEDDINGS_DIMENSIONS",
        2,
    )
    cache_events = []
    cache_sizes = []
    monkeypatch.setattr(
        "app.embeddings.embedding_service.record_embedding_cache_event",
        cache_events.append,
    )
    monkeypatch.setattr(
        "app.embeddings.embedding_service.record_embedding_cache_size",
        cache_sizes.append,
    )

    service = EmbeddingService()
    service.generate_batch(["first", "second"])

    assert cache_events == ["miss", "miss", "eviction"]
    assert cache_sizes == [1]


@pytest.mark.asyncio
async def test_scoring_cycle_respects_configured_concurrency(monkeypatch):
    service = AutoScoringService.__new__(AutoScoringService)
    service.db = SimpleNamespace(rollback=AsyncMock())
    service.find_jobs_needing_scoring = AsyncMock(
        return_value=[101, 102, 103, 104, 105, 106]
    )
    active = 0
    maximum_active = 0

    async def execute_job(job_id):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"job_id": job_id, "status": "completed"}

    service._execute_job = AsyncMock(side_effect=execute_job)
    monkeypatch.setattr(auto_scoring_service, "has_sufficient_budget", lambda: True)
    monkeypatch.setattr(
        auto_scoring_service, "run_with_execution_lock", _run_without_redis_lock
    )
    monkeypatch.setattr(
        auto_scoring_service.settings, "MAX_CONCURRENT_SCORING_JOBS", 3
    )

    result = await service.run_scoring_cycle()

    assert result["status"] == "completed"
    assert result["jobs_processed"] == 6
    assert maximum_active == 3

def test_groq_slot_waits_for_next_window_when_over_limit(monkeypatch):
    from app.core import groq_rate_limit

    clock = [30.0]
    sleeps = []
    entries = []

    class FakeRedis:
        def eval(self, script, numkeys, key, limit, member):
            now_ms = int(clock[0] * 1000)
            entries[:] = [
                (score, existing_member)
                for score, existing_member in entries
                if score > now_ms - 60_000
            ]
            if len(entries) < int(limit):
                entries.append((now_ms, member))
                return [1, 0]
            oldest = min(score for score, _ in entries)
            return [0, max(1, oldest + 60_000 - now_ms)]

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(groq_rate_limit, "_sync_redis", FakeRedis())
    monkeypatch.setattr(
        groq_rate_limit,
        "time",
        SimpleNamespace(time=lambda: clock[0], sleep=fake_sleep),
    )
    monkeypatch.setattr(groq_rate_limit.settings, "GROQ_MAX_REQUESTS_PER_MINUTE", 2)

    for _ in range(3):
        groq_rate_limit.wait_for_groq_slot()

    assert len(sleeps) == 1