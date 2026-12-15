from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import auto_scoring_service
from app.services.auto_scoring_service import AutoScoringService


@pytest.mark.asyncio
async def test_scoring_cycle_reports_failed_job_ids_and_stops_incomplete_jobs(monkeypatch):
    service = AutoScoringService.__new__(AutoScoringService)
    service.db = SimpleNamespace(rollback=AsyncMock())
    service.find_jobs_needing_scoring = AsyncMock(return_value=[101, 102])
    service.rule_service = SimpleNamespace(
        score_job_against_all_candidates=AsyncMock(
            side_effect=[
                {"status": "completed", "scored": 5, "skipped": 1},
                {"status": "job_not_ready"},
            ]
        )
    )
    service.semantic_service = SimpleNamespace(
        generate_semantic_scores_for_job=AsyncMock(
            return_value={
                "status": "completed",
                "llm_failed": 0,
                "llm_reviewed": 5,
                "fallback_scored": 0,
            }
        )
    )
    service.final_service = SimpleNamespace(
        finalize_scores_for_job=AsyncMock(
            return_value={"status": "completed", "finalized": 5}
        )
    )
    monkeypatch.setattr(auto_scoring_service, "has_sufficient_budget", lambda: True)

    result = await service.run_scoring_cycle()

    assert result["status"] == "partial"
    assert result["jobs_attempted"] == 2
    assert result["jobs_processed"] == 0
    assert result["failed_job_ids"] == [101, 102]
    assert result["details"][0]["status"] == "partial"
    assert result["details"][1]["status"] == "job_not_ready"
    service.semantic_service.generate_semantic_scores_for_job.assert_awaited_once_with(101)
    service.final_service.finalize_scores_for_job.assert_awaited_once_with(101)
