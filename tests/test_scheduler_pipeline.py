import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import workflow_dispatcher
from app.workers import scheduler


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
        "workflow:last_completed:sync": "0",
        "workflow:last_completed:processing": "0",
        "workflow:last_completed:scoring": "0",
    })
    enqueue = AsyncMock(side_effect=lambda workflow_type, *_args, **_kwargs: (
        _queued_run(workflow_type)
    ))
    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)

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
        "workflow:last_completed:sync": "999",
        "workflow:last_completed:processing": "0",
        "workflow:last_completed:scoring": "0",
    })
    enqueue = AsyncMock(side_effect=lambda workflow_type, *_args, **_kwargs: (
        _queued_run(workflow_type)
    ))
    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)
    monkeypatch.setattr(
        scheduler,
        "_has_active_scheduled_sync",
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
        "workflow:last_completed:sync": "999",
        "workflow:last_completed:processing": "0",
        "workflow:last_completed:scoring": "0",
    })
    enqueue = AsyncMock()
    monkeypatch.setattr(scheduler, "redis_client", redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)
    monkeypatch.setattr(
        scheduler,
        "_has_active_scheduled_sync",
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
async def test_scoring_starts_while_processing_is_still_running(monkeypatch):
    _mock_scheduler_logs(monkeypatch)
    monkeypatch.setattr(
        scheduler,
        "redis_client",
        FakeStageRedis({
            "workflow:last_completed:processing": "0",
            "workflow:last_completed:scoring": "0",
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
    assert "workflow:retry_after:processing" not in redis.values
    assert redis.values["workflow:last_completed:processing"] == "1000.0"
    assert redis.values["workflow:last_completed:scoring"] == "1000.0"


@pytest.mark.asyncio
async def test_due_stages_wait_until_retry_delay_expires(monkeypatch):
    redis = FakeStageRedis({
        "workflow:last_completed:sync": "0",
        "workflow:last_completed:processing": "0",
        "workflow:last_completed:scoring": "0",
        "workflow:retry_after:sync": "1060",
        "workflow:retry_after:processing": "1060",
        "workflow:retry_after:scoring": "1060",
    })
    monkeypatch.setattr(scheduler, "redis_client", redis)

    assert await scheduler._has_due_stages() is False


@pytest.mark.asyncio
async def test_failed_stage_retries_after_delay_without_prior_completion_marker(
    monkeypatch,
):
    redis = FakeStageRedis({"workflow:retry_after:processing": "1060"})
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
        "workflow:last_completed:sync": "999",
        "workflow:last_completed:processing": "999",
        "workflow:last_completed:scoring": "999",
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
    assert redis.values["workflow:retry_after:processing"] == "1060.0"
    await scheduler._mark_stage_failed("processing")
    assert redis.values["workflow:retry_after:processing"] == "1120.0"

    await scheduler._mark_stage_completed("processing")
    assert "workflow:failures:processing" not in redis.values
    assert "workflow:retry_after:processing" not in redis.values