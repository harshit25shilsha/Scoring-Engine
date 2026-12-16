import asyncio
from unittest.mock import AsyncMock

import pytest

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


@pytest.mark.asyncio
async def test_due_scoring_runs_sync_processing_and_scoring_in_order(monkeypatch):
    events = []
    _mock_scheduler_logs(monkeypatch)

    class FakeSyncService:
        async def run_incremental_sync(self):
            events.append("candidate_sync")
            return 1

    class FakeJobSyncService:
        async def run_incremental_sync(self):
            events.append("job_sync")
            return 2

    class FakeBatchService:
        def __init__(self, db):
            pass

        async def process_all_resumes(self):
            events.append("resume_processing")
            return {"failed": 0}

        async def process_all_jobs(self):
            events.append("job_processing")
            return {"failed": 0}

    class FakeScoringService:
        def __init__(self, db):
            pass

        async def run_scoring_cycle(self):
            events.append("scoring")
            return {"status": "completed"}

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    monkeypatch.setattr(scheduler, "candidate_sync_service", FakeSyncService())
    monkeypatch.setattr(scheduler, "job_sync_service", FakeJobSyncService())
    monkeypatch.setattr(scheduler, "BatchProcessingService", FakeBatchService)
    monkeypatch.setattr(scheduler, "AutoScoringService", FakeScoringService)
    monkeypatch.setattr(scheduler, "PostgresSessionLocal", FakeSession)
    monkeypatch.setattr(
        scheduler,
        "redis_client",
        FakeStageRedis({
            "workflow:last_completed:sync": "0",
            "workflow:last_completed:processing": "0",
            "workflow:last_completed:scoring": "0",
        }),
    )

    await scheduler._run_pipeline_tick()

    assert events == [
        "candidate_sync",
        "job_sync",
        "resume_processing",
        "job_processing",
        "scoring",
    ]
    assert scheduler.update_scheduler_execution.await_args.kwargs["status"] == "success"


@pytest.mark.asyncio
async def test_sync_tick_does_not_run_processing_or_scoring_when_not_due(monkeypatch):
    events = []
    _mock_scheduler_logs(monkeypatch)

    class FakeSyncService:
        async def run_incremental_sync(self):
            events.append("candidate_sync")
            return 1

    class FakeJobSyncService:
        async def run_incremental_sync(self):
            events.append("job_sync")
            return 2

    monkeypatch.setattr(scheduler, "candidate_sync_service", FakeSyncService())
    monkeypatch.setattr(scheduler, "job_sync_service", FakeJobSyncService())
    monkeypatch.setattr(
        scheduler,
        "redis_client",
        FakeStageRedis({
            "workflow:last_completed:sync": "0",
            "workflow:last_completed:processing": "999",
            "workflow:last_completed:scoring": "999",
        }),
    )

    await scheduler._run_pipeline_tick()
    await scheduler._run_pipeline_tick()

    assert events == ["candidate_sync", "job_sync"]


@pytest.mark.asyncio
async def test_scoring_is_deferred_when_processing_reports_failures(monkeypatch):
    events = []
    _mock_scheduler_logs(monkeypatch)
    stage_redis = FakeStageRedis({
        "workflow:last_completed:sync": "0",
        "workflow:last_completed:processing": "0",
        "workflow:last_completed:scoring": "0",
    })

    class FakeSyncService:
        async def run_incremental_sync(self):
            events.append("candidate_sync")
            return 0

    class FakeJobSyncService:
        async def run_incremental_sync(self):
            events.append("job_sync")
            return 0

    class FakeBatchService:
        def __init__(self, db):
            pass

        async def process_all_resumes(self):
            events.append("resume_processing")
            return {"failed": 1, "failed_ids": [71]}

        async def process_all_jobs(self):
            events.append("job_processing")
            return {"failed": 0, "failed_ids": []}

    class FakeScoringService:
        def __init__(self, db):
            pass

        async def run_scoring_cycle(self):
            events.append("scoring")
            return {"status": "completed"}

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

    monkeypatch.setattr(scheduler, "candidate_sync_service", FakeSyncService())
    monkeypatch.setattr(scheduler, "job_sync_service", FakeJobSyncService())
    monkeypatch.setattr(scheduler, "BatchProcessingService", FakeBatchService)
    monkeypatch.setattr(scheduler, "AutoScoringService", FakeScoringService)
    monkeypatch.setattr(scheduler, "PostgresSessionLocal", FakeSession)
    monkeypatch.setattr(scheduler, "redis_client", stage_redis)

    await scheduler._run_pipeline_tick()

    assert events == [
        "candidate_sync",
        "job_sync",
        "resume_processing",
        "job_processing",
    ]
    assert stage_redis.values["workflow:last_completed:scoring"] == "1000.0"
    final_update = scheduler.update_scheduler_execution.await_args
    assert final_update.kwargs["status"] == "partial"
    assert final_update.kwargs["details"]["stages"]["scoring"]["status"] == "deferred"


@pytest.mark.asyncio
async def test_scheduler_shutdown_waits_for_active_pipeline_before_stopping(monkeypatch):
    events = []
    release_workflow = asyncio.Event()

    class FakeScheduler:
        running = True

        def pause(self):
            events.append("paused")

        def shutdown(self, wait):
            events.append("shutdown")

    async def active_workflow():
        events.append("workflow_started")
        await release_workflow.wait()
        events.append("workflow_finished")

    async def release_after_yield():
        await asyncio.sleep(0)
        release_workflow.set()

    monkeypatch.setattr(scheduler, "scheduler", FakeScheduler())
    task = asyncio.create_task(active_workflow())
    scheduler._active_pipeline_tasks.add(task)
    release_task = asyncio.create_task(release_after_yield())

    try:
        await scheduler.shutdown_scheduler()
        await release_task
    finally:
        scheduler._active_pipeline_tasks.discard(task)

    assert events == [
        "paused",
        "workflow_started",
        "workflow_finished",
        "shutdown",
    ]


@pytest.mark.asyncio
async def test_due_scheduler_tick_is_queued(monkeypatch):
    fake_redis = FakeStageRedis({
        "workflow:last_completed:sync": "0",
        "workflow:last_completed:processing": "0",
        "workflow:last_completed:scoring": "0",
    })
    enqueue = AsyncMock()
    monkeypatch.setattr(scheduler, "redis_client", fake_redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)

    await scheduler.run_scheduled_pipeline()

    enqueue.assert_awaited_once_with(
        "scheduled_pipeline",
        {},
        trigger_source="scheduler",
    )


@pytest.mark.asyncio
async def test_idle_scheduler_tick_does_not_enqueue(monkeypatch):
    fake_redis = FakeStageRedis({
        "workflow:last_completed:sync": "999",
        "workflow:last_completed:processing": "999",
        "workflow:last_completed:scoring": "999",
    })
    enqueue = AsyncMock()
    monkeypatch.setattr(scheduler, "redis_client", fake_redis)
    monkeypatch.setattr(scheduler, "enqueue_workflow_run", enqueue)

    await scheduler.run_scheduled_pipeline()

    enqueue.assert_not_awaited()
