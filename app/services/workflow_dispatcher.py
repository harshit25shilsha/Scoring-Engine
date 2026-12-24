from collections.abc import Awaitable, Callable
from typing import Any

from app.core.token_budget import has_sufficient_budget, get_remaining_budget
from app.database.postgres import PostgresSessionLocal
from app.schemas.sync import SyncResult
from app.services.batch_processing_service import BatchProcessingService
from app.services.final_scoring_service import FinalScoringService
from app.services.job_processing_service import JobProcessingService
from app.services.resume_processing_service import ResumeProcessingService
from app.services.rule_scoring_service import RuleScoringService
from app.services.semantic_scoring_service import SemanticScoringService
from app.sync import CandidateSyncService, JobSyncService


class WorkflowPermanentlyFailed(Exception):
    pass


WorkflowProgressCallback = Callable[
    [str, int, int | None],
    Awaitable[None],
]


def _sync_result(entity: str, mode: str, count: int) -> dict[str, Any]:
    return SyncResult(
        entity=entity,
        mode=mode,
        synced_count=count,
    ).model_dump()


async def execute_workflow(
    workflow_type: str,
    payload: dict[str, Any],
    *,
    progress_callback: WorkflowProgressCallback | None = None,
) -> Any:
    if workflow_type == "sync_initial_candidates":
        count = await CandidateSyncService().run_initial_migration()
        return _sync_result("candidate", "initial", count)
    if workflow_type == "sync_initial_jobs":
        count = await JobSyncService().run_initial_migration()
        return _sync_result("job", "initial", count)
    if workflow_type == "sync_initial_all":
        candidates = await CandidateSyncService().run_initial_migration()
        jobs = await JobSyncService().run_initial_migration()
        return [
            _sync_result("candidate", "initial", candidates),
            _sync_result("job", "initial", jobs),
        ]
    if workflow_type == "sync_incremental_candidates":
        count = await CandidateSyncService().run_incremental_sync()
        return _sync_result("candidate", "incremental", count)
    if workflow_type == "sync_incremental_jobs":
        count = await JobSyncService().run_incremental_sync()
        return _sync_result("job", "incremental", count)
    if workflow_type == "sync_incremental_all":
        candidates = await CandidateSyncService().run_incremental_sync()
        jobs = await JobSyncService().run_incremental_sync()
        return [
            _sync_result("candidate", "incremental", candidates),
            _sync_result("job", "incremental", jobs),
        ]
    if workflow_type == "process_resume_batch":
        async with PostgresSessionLocal() as db:
            return await BatchProcessingService(db).process_all_resumes()
    if workflow_type == "process_resume_batch_parallel":
        async with PostgresSessionLocal() as db:
            return await BatchProcessingService(db).process_all_resumes_parallel_fetch()
    if workflow_type == "process_resume":
        async with PostgresSessionLocal() as db:
            return await ResumeProcessingService(db).process_candidate(payload["candidate_id"])
    if workflow_type == "process_job_batch":
        async with PostgresSessionLocal() as db:
            return await BatchProcessingService(db).process_all_jobs()
    if workflow_type == "retry_failed_jobs":
        async with PostgresSessionLocal() as db:
            return await BatchProcessingService(db).retry_failed_job_structuring()
    if workflow_type == "process_job":
        async with PostgresSessionLocal() as db:
            return await JobProcessingService(db).process_job(payload["job_id"])
    if workflow_type == "generate_rule_score":
        async with PostgresSessionLocal() as db:
            return await RuleScoringService(db).score_job_against_all_candidates(
                payload["job_id"],
                progress_callback=progress_callback,
            )
    if workflow_type == "generate_semantic_score":
        async with PostgresSessionLocal() as db:
            return await SemanticScoringService(db).generate_semantic_scores_for_job(
                payload["job_id"]
            )
    if workflow_type == "finalize_score":
        async with PostgresSessionLocal() as db:
            return await FinalScoringService(db).finalize_scores_for_job(
                payload["job_id"]
            )
    if workflow_type == "rescore_job":
        if not has_sufficient_budget():
            remaining = get_remaining_budget()
            raise WorkflowPermanentlyFailed(
                f"Insufficient Groq token budget remaining ({remaining} tokens)."
            )
        async with PostgresSessionLocal() as db:
            rule_service = RuleScoringService(db)
            semantic_service = SemanticScoringService(db)
            final_service = FinalScoringService(db)
            job_id = payload["job_id"]
            if progress_callback is not None:
                await progress_callback("rule_scoring", 0, None)
            rule_result = await rule_service.score_job_against_all_candidates(
                job_id,
                progress_callback=progress_callback,
            )
            if progress_callback is not None:
                await progress_callback("semantic_scoring", 0, None)
            semantic_result = await semantic_service.generate_semantic_scores_for_job(job_id)
            if progress_callback is not None:
                await progress_callback("final_scoring", 0, None)
            final_result = await final_service.finalize_scores_for_job(job_id)
            stages = (rule_result, semantic_result, final_result)
            completed = all(
                result.get("status") == "completed" for result in stages
            )
            status = (
                "completed"
                if completed and not rule_result.get("skipped")
                else "partial"
            )
            return {
                "job_id": job_id,
                "status": status,
                "rule": rule_result,
                "semantic": semantic_result,
                "final": final_result,
            }
    if workflow_type == "scheduled_pipeline":
        from app.workers.scheduler import _run_pipeline_tick

        return await _run_pipeline_tick()
    if workflow_type in {
        "scheduled_sync",
        "scheduled_processing",
        "scheduled_scoring",
    }:
        from app.workers.scheduler import _run_scheduled_stage

        stage = workflow_type.removeprefix("scheduled_")
        return await _run_scheduled_stage(stage)

    raise WorkflowPermanentlyFailed(f"Unknown workflow type: {workflow_type}")
