import asyncio
import runpy
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import alembic

from app.config.settings import Settings
from app.services import workflow_dispatcher
from app.workers import scheduler, workflow_queue_worker


def _mock_scheduler_logs(monkeypatch):
    monkeypatch.setattr(
        scheduler,
        "start_scheduler_execution",
        AsyncMock(return_value=17),
    )
    monkeypatch.setattr(
        scheduler,
        "update_scheduler_execution",
        AsyncMock(),
    )
    monkeypatch.setattr(
        scheduler,
        "record_scheduler_execution",
        AsyncMock(),
    )
    monkeypatch.setattr(
        scheduler,
        "record_pipeline_stage",
        lambda *args: None,
    )


def test_postgres_url_encodes_password():
    settings = Settings.model_construct(
        POSTGRES_USER="scoring",
        POSTGRES_PASSWORD="p@ss#word",
        POSTGRES_HOST="localhost",
        POSTGRES_PORT=5432,
        POSTGRES_DB="scoring_engine",
    )

    assert settings.postgres_url == (
        "postgresql+asyncpg://scoring:p%40ss%23word"
        "@localhost:5432/scoring_engine"
    )


def test_alembic_env_escapes_encoded_password(monkeypatch):
    encoded_url = (
        "postgresql+asyncpg://scoring:p%40ss%23word"
        "@localhost:5432/scoring_engine"
    )
    set_main_options = {}

    class FakeConfig:
        config_file_name = None

        def set_main_option(self, key, value):
            set_main_options[key] = value

    class FakeContext:
        config = FakeConfig()

        def is_offline_mode(self):
            return True

        def configure(self, **_kwargs):
            pass

        def begin_transaction(self):
            return nullcontext()

        def run_migrations(self):
            pass

    monkeypatch.setattr(alembic, "context", FakeContext())
    monkeypatch.setattr(
        Settings,
        "postgres_url",
        property(lambda _self: encoded_url),
    )

    runpy.run_path("alembic/env.py")

    assert set_main_options["sqlalchemy.url"] == encoded_url.replace("%", "%%")


class FakeStageRedis:
    def __init__(self, values):
        self.values = values

    async def get(self, key):
        return self.values.get(key)

    async def time(self):
        return 1000, 0

    async def set(self, key, value, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def delete(self, key):
        return int(self.values.pop(key, None) is not None)


def _queued_run(workflow_type):
    return SimpleNamespace(
        id=f"run-{workflow_type}",
        workflow_type=workflow_type,
        status="queued",
    )


@pytest.mark.asyncio
async def test_due_sync_is_queued_before_downstream_stages(monkeypatch):
    redis = FakeStageRedis({
        scheduler._stage_state_key("sync", "last_completed"): "0",
        scheduler._stage_state_key("processing", "last_completed"): "0",
        scheduler._stage_state_key("scoring", "last_completed"): "0",
    })
    enqueue = AsyncMock(side_effect=lambda workflow_type, *_args, **_kwargs: (
        _queued_run(workflow_type)
    ))
    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)
    monkeypatch.setattr(
        scheduler,
        "_has_active_scheduled_stage",
        AsyncMock(return_value=False),
    )

    result = await scheduler._run_pipeline_tick()

    enqueue.assert_awaited_once_with(
        "scheduled_sync",
        {},
        trigger_source="scheduler",
    )
    assert result["stages"]["sync"]["status"] == "queued"
    assert result["stages"]["processing"]["status"] == "waiting_for_sync"
    assert result["stages"]["scoring"]["status"] == "waiting_for_sync"


@pytest.mark.asyncio
async def test_processing_and_scoring_are_queued_independently(monkeypatch):
    redis = FakeStageRedis({
        scheduler._stage_state_key("sync", "last_completed"): "999",
        scheduler._stage_state_key("processing", "last_completed"): "0",
        scheduler._stage_state_key("scoring", "last_completed"): "0",
    })
    enqueue = AsyncMock(side_effect=lambda workflow_type, *_args, **_kwargs: (
        _queued_run(workflow_type)
    ))
    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)
    monkeypatch.setattr(
        scheduler,
        "_has_active_scheduled_stage",
        AsyncMock(return_value=False),
    )

    result = await scheduler._run_pipeline_tick()

    assert [
        call.args[0]
        for call in enqueue.await_args_list
    ] == ["scheduled_processing", "scheduled_scoring"]
    assert result["stages"]["processing"]["status"] == "queued"
    assert result["stages"]["scoring"]["status"] == "queued"


@pytest.mark.asyncio
async def test_active_sync_defers_due_processing_and_scoring(monkeypatch):
    redis = FakeStageRedis({
        scheduler._stage_state_key("sync", "last_completed"): "999",
        scheduler._stage_state_key("processing", "last_completed"): "0",
        scheduler._stage_state_key("scoring", "last_completed"): "0",
    })
    enqueue = AsyncMock()
    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)
    monkeypatch.setattr(
        scheduler,
        "_has_active_scheduled_stage",
        AsyncMock(return_value=True),
    )

    result = await scheduler._run_pipeline_tick()

    enqueue.assert_not_awaited()
    assert result["status"] == "waiting_for_sync"
    assert result["stages"]["processing"]["status"] == "waiting_for_sync"
    assert result["stages"]["scoring"]["status"] == "waiting_for_sync"


def test_scheduler_intervals_remain_configured():
    assert scheduler._STAGE_INTERVALS == {
        "sync": 5,
        "processing": 10,
        "scoring": 15,
    }


def test_dispatcher_recovers_from_short_scheduler_misfires(monkeypatch):
    class FakeScheduler:
        def add_job(self, _function, **kwargs):
            self.job_options = kwargs

        def start(self):
            pass

    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler, "scheduler", fake_scheduler)

    scheduler.start_scheduler()

    assert fake_scheduler.job_options["misfire_grace_time"] == 60
    assert fake_scheduler.job_options["coalesce"] is True
    assert fake_scheduler.job_options["max_instances"] == 1


@pytest.mark.asyncio
async def test_retry_claim_clears_previous_worker_shutdown_error(monkeypatch):
    now = datetime.now(timezone.utc)
    run = SimpleNamespace(
        id="run-1",
        workflow_type="scheduled_scoring",
        payload={},
        status="queued",
        attempt_count=1,
        available_at=now,
        created_at=now,
        started_at=now,
        error="Worker stopped before the workflow completed.",
        lease_token=None,
        lease_expires_at=None,
    )

    class FakeSession:
        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: run)

        async def commit(self):
            pass

    class FakeSessionContext:
        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr(
        workflow_queue_worker,
        "PostgresSessionLocal",
        lambda: FakeSessionContext(),
    )

    claim = await workflow_queue_worker._claim_next_run()

    assert claim is not None
    assert run.status == "running"
    assert run.error is None


@pytest.mark.asyncio
async def test_scheduled_scoring_run_does_not_use_stage_wide_redis_lock(monkeypatch):
    claim = workflow_queue_worker.ClaimedWorkflowRun(
        run_id=uuid4(),
        workflow_type="scheduled_scoring",
        payload={},
        lease_token=uuid4(),
    )
    mark_started = AsyncMock()
    execute = AsyncMock(return_value={"status": "completed"})
    acquire_lock = AsyncMock()

    async def keep_lease_alive(*_args):
        await asyncio.Event().wait()

    monkeypatch.setattr(workflow_queue_worker, "_mark_attempt_started", mark_started)
    monkeypatch.setattr(workflow_queue_worker, "_renew_lease", keep_lease_alive)
    monkeypatch.setattr(workflow_queue_worker, "execute_workflow", execute)
    monkeypatch.setattr(
        workflow_queue_worker,
        "run_with_execution_lock",
        acquire_lock,
    )

    result = await workflow_queue_worker._run_with_lease(claim)

    assert result == {"status": "completed"}
    mark_started.assert_awaited_once_with(claim.run_id, claim.lease_token)
    execute.assert_awaited_once_with("scheduled_scoring", {})
    acquire_lock.assert_not_awaited()


@pytest.mark.asyncio
async def test_stage_timing_state_is_scoped_to_database(monkeypatch):
    monkeypatch.setattr(scheduler.settings, "POSTGRES_DB", "new_database")
    redis = FakeStageRedis({"workflow:old_database:last_completed:processing": "0"})
    monkeypatch.setattr(scheduler, "redis_client", redis)

    completed_at = await scheduler._get_stage_completion("processing", 1000)

    assert completed_at == 1000
    assert redis.values[
        "workflow:new_database:last_completed:processing"
    ] == "1000"


@pytest.mark.asyncio
async def test_active_processing_is_not_enqueued_again(monkeypatch):
    redis = FakeStageRedis({
        scheduler._stage_state_key("sync", "last_completed"): "999",
        scheduler._stage_state_key("processing", "last_completed"): "0",
        scheduler._stage_state_key("scoring", "last_completed"): "0",
    })
    enqueue = AsyncMock(side_effect=lambda workflow_type, *_args, **_kwargs: (
        _queued_run(workflow_type)
    ))

    async def has_active_run(stage):
        return stage == "processing"

    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)
    monkeypatch.setattr(scheduler, "_has_active_scheduled_stage", has_active_run)

    result = await scheduler._run_pipeline_tick()

    assert result["stages"]["processing"]["status"] == "already_running"
    assert result["stages"]["scoring"]["status"] == "queued"
    assert [
        call.args[0]
        for call in enqueue.await_args_list
    ] == ["scheduled_scoring"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workflow_type", "stage"),
    [
        ("scheduled_sync", "sync"),
        ("scheduled_processing", "processing"),
        ("scheduled_scoring", "scoring"),
    ],
)
async def test_scheduled_workflow_dispatches_its_stage(
    monkeypatch, workflow_type, stage
):
    execute_stage = AsyncMock(return_value={"status": "completed"})
    monkeypatch.setattr(scheduler, "_run_scheduled_stage", execute_stage)

    result = await workflow_dispatcher.execute_workflow(workflow_type, {})

    assert result == {"status": "completed"}
    execute_stage.assert_awaited_once_with(stage)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule_skipped", "semantic_status", "final_status", "expected"),
    [
        (0, "completed", "completed", "completed"),
        (1, "completed", "completed", "partial"),
        (0, "job_not_ready", "completed", "partial"),
        (0, "completed", "job_not_eligible", "partial"),
    ],
)
async def test_rescore_job_reports_partial_when_stages_are_not_completed(
    monkeypatch,
    rule_skipped,
    semantic_status,
    final_status,
    expected,
):
    class FakeSessionContext:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            pass

    class FakeRuleService:
        def __init__(self, _db):
            pass

        async def score_job_against_all_candidates(
            self, _job_id, progress_callback=None
        ):
            return {
                "status": "completed",
                "skipped": rule_skipped,
            }

    class FakeSemanticService:
        def __init__(self, _db):
            pass

        async def generate_semantic_scores_for_job(self, _job_id):
            return {"status": semantic_status}

    class FakeFinalService:
        def __init__(self, _db):
            pass

        async def finalize_scores_for_job(self, _job_id):
            return {"status": final_status}

    monkeypatch.setattr(
        workflow_dispatcher,
        "PostgresSessionLocal",
        lambda: FakeSessionContext(),
    )
    monkeypatch.setattr(
        workflow_dispatcher,
        "RuleScoringService",
        FakeRuleService,
    )
    monkeypatch.setattr(
        workflow_dispatcher,
        "SemanticScoringService",
        FakeSemanticService,
    )
    monkeypatch.setattr(
        workflow_dispatcher,
        "FinalScoringService",
        FakeFinalService,
    )
    monkeypatch.setattr(
        workflow_dispatcher,
        "has_sufficient_budget",
        lambda: True,
    )

    result = await workflow_dispatcher.execute_workflow(
        "rescore_job",
        {"job_id": 101},
    )

    assert result["status"] == expected


@pytest.mark.asyncio
async def test_scoring_starts_while_processing_is_still_running(monkeypatch):
    _mock_scheduler_logs(monkeypatch)
    monkeypatch.setattr(
        scheduler,
        "redis_client",
        FakeStageRedis({
            scheduler._stage_state_key("processing", "last_completed"): "0",
            scheduler._stage_state_key("scoring", "last_completed"): "0",
        }),
    )

    processing_started = asyncio.Event()
    finish_processing = asyncio.Event()
    scoring_started = asyncio.Event()

    async def process_stage():
        processing_started.set()
        await finish_processing.wait()
        return {"status": "completed", "succeeded": 1}

    async def score_stage():
        await processing_started.wait()
        scoring_started.set()
        return {"status": "completed", "jobs_processed": 1}

    monkeypatch.setitem(scheduler._STAGE_RUNNERS, "processing", process_stage)
    monkeypatch.setitem(scheduler._STAGE_RUNNERS, "scoring", score_stage)

    processing_task = asyncio.create_task(
        scheduler._run_scheduled_stage("processing")
    )
    scoring_task = None
    try:
        await asyncio.wait_for(processing_started.wait(), timeout=5)
        scoring_task = asyncio.create_task(
            scheduler._run_scheduled_stage("scoring")
        )
        await asyncio.wait_for(scoring_started.wait(), timeout=5)
        assert not processing_task.done()
    finally:
        finish_processing.set()
        tasks = [processing_task]
        if scoring_task is not None:
            tasks.append(scoring_task)
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_partial_processing_waits_for_next_interval_without_affecting_scoring(
    monkeypatch,
):
    _mock_scheduler_logs(monkeypatch)
    redis = FakeStageRedis({})
    monkeypatch.setattr(scheduler, "redis_client", redis)

    async def partial_processing():
        return {"status": "partial", "resumes": {"failed": 1}}

    async def scoring():
        return {"status": "completed", "jobs_processed": 1}

    monkeypatch.setitem(scheduler._STAGE_RUNNERS, "processing", partial_processing)
    monkeypatch.setitem(scheduler._STAGE_RUNNERS, "scoring", scoring)

    processing_result, scoring_result = await asyncio.gather(
        scheduler._run_scheduled_stage("processing"),
        scheduler._run_scheduled_stage("scoring"),
    )

    assert processing_result["status"] == "partial"
    assert scoring_result["status"] == "completed"
    assert scheduler._stage_state_key("processing", "retry_after") not in redis.values
    assert redis.values[
        scheduler._stage_state_key("processing", "last_completed")
    ] == "1000.0"
    assert redis.values[
        scheduler._stage_state_key("scoring", "last_completed")
    ] == "1000.0"


@pytest.mark.asyncio
async def test_due_stages_wait_until_retry_delay_expires(monkeypatch):
    redis = FakeStageRedis({
        scheduler._stage_state_key("sync", "last_completed"): "0",
        scheduler._stage_state_key("processing", "last_completed"): "0",
        scheduler._stage_state_key("scoring", "last_completed"): "0",
        scheduler._stage_state_key("sync", "retry_after"): "1060",
        scheduler._stage_state_key("processing", "retry_after"): "1060",
        scheduler._stage_state_key("scoring", "retry_after"): "1060",
    })
    monkeypatch.setattr(scheduler, "redis_client", redis)

    assert await scheduler._has_due_stages() is False


@pytest.mark.asyncio
async def test_failed_stage_retries_after_delay_without_prior_completion_marker(
    monkeypatch,
):
    redis = FakeStageRedis({
        scheduler._stage_state_key("processing", "retry_after"): "1060"
    })
    monkeypatch.setattr(scheduler, "redis_client", redis)

    assert await scheduler._stage_is_due("processing", 1059) is False
    assert await scheduler._stage_is_due("processing", 1060) is True


@pytest.mark.asyncio
async def test_scheduler_shutdown_waits_for_active_dispatcher(monkeypatch):
    events = []
    release_dispatch = asyncio.Event()

    class FakeScheduler:
        running = True

        def pause(self):
            events.append("paused")

        def shutdown(self, wait):
            events.append("shutdown")

    async def active_dispatch():
        events.append("dispatch_started")
        await release_dispatch.wait()
        events.append("dispatch_finished")

    async def release_after_yield():
        await asyncio.sleep(0)
        release_dispatch.set()

    monkeypatch.setattr(scheduler, "scheduler", FakeScheduler())
    task = asyncio.create_task(active_dispatch())
    scheduler._active_pipeline_tasks.add(task)
    release_task = asyncio.create_task(release_after_yield())

    try:
        await scheduler.shutdown_scheduler()
        await release_task
    finally:
        scheduler._active_pipeline_tasks.discard(task)

    assert events == [
        "paused",
        "dispatch_started",
        "dispatch_finished",
        "shutdown",
    ]


@pytest.mark.asyncio
async def test_idle_scheduler_tick_does_not_enqueue(monkeypatch):
    redis = FakeStageRedis({
        scheduler._stage_state_key("sync", "last_completed"): "999",
        scheduler._stage_state_key("processing", "last_completed"): "999",
        scheduler._stage_state_key("scoring", "last_completed"): "999",
    })
    enqueue = AsyncMock()
    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)

    await scheduler.run_scheduled_pipeline()

    enqueue.assert_not_awaited()


def test_retry_delay_backs_off_and_is_capped_at_stage_interval():
    assert [scheduler._retry_delay_seconds("sync", n) for n in (1, 2, 3, 4, 9)] == [
        60, 120, 240, 300, 300
    ]
    assert scheduler._retry_delay_seconds("scoring", 20) == 900


@pytest.mark.asyncio
async def test_failure_backoff_grows_and_resets_on_success(monkeypatch):
    class BackoffRedis(FakeStageRedis):
        async def incr(self, key):
            self.values[key] = str(int(self.values.get(key, 0)) + 1)
            return int(self.values[key])

        async def expire(self, key, seconds):
            return True

    redis = BackoffRedis({})
    monkeypatch.setattr(scheduler, "redis_client", redis)

    await scheduler._mark_stage_failed("processing")
    assert redis.values[
        scheduler._stage_state_key("processing", "retry_after")
    ] == "1060.0"
    await scheduler._mark_stage_failed("processing")
    assert redis.values[
        scheduler._stage_state_key("processing", "retry_after")
    ] == "1120.0"

    await scheduler._mark_stage_completed("processing")
    assert scheduler._stage_state_key("processing", "failures") not in redis.values
    assert scheduler._stage_state_key("processing", "retry_after") not in redis.values