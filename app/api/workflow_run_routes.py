from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from app.schemas.workflow_run import WorkflowRunStatus
from app.services.workflow_run_service import get_workflow_run

router = APIRouter(prefix="/workflow-runs", tags=["workflow-runs"])


@router.get(
    "/{run_id}",
    response_model=WorkflowRunStatus,
    summary="Get workflow run status",
)
async def workflow_run_status(run_id: UUID):
    run = await get_workflow_run(run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow run not found.",
        )
    progress_percentage = None
    if run.total_count:
        progress_percentage = min(
            100.0,
            round(run.processed_count / run.total_count * 100, 2),
        )
    return WorkflowRunStatus(
        run_id=run.id,
        workflow_type=run.workflow_type,
        trigger_source=run.trigger_source,
        status=run.status,
        attempt_count=run.attempt_count,
        current_stage=run.current_stage,
        processed_count=run.processed_count,
        total_count=run.total_count,
        progress_percentage=progress_percentage,
        progress_updated_at=run.progress_updated_at,
        deadline_at=run.deadline_at,
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        result=run.result,
        error=run.error,
    )
