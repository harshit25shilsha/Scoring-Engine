from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel


class WorkflowRunAccepted(BaseModel):
    run_id: UUID
    workflow_type: str
    status: Literal["queued", "running", "succeeded", "partial", "failed"]
    status_url: str


class WorkflowRunStatus(BaseModel):
    run_id: UUID
    workflow_type: str
    trigger_source: str
    status: Literal["queued", "running", "succeeded", "partial", "failed"]
    attempt_count: int
    current_stage: str | None
    processed_count: int
    total_count: int | None
    progress_percentage: float | None
    progress_updated_at: datetime | None
    deadline_at: datetime | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    result: Any | None
    error: str | None
