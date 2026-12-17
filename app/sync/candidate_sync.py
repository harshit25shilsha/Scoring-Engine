from datetime import datetime, timezone
from app.utils.timezone_utils import to_mysql_naive
from app.config.logging import logger
from app.database.mysql import MySQLSessionLocal
from app.database.postgres import PostgresSessionLocal
from app.repositories.mysql.candidate_repository import CandidateRepository as MySQLCandidateRepo
from app.repositories.postgres.candidate_repository import CandidateRepository as PGCandidateRepo
from app.repositories.postgres.sync_repository import SyncRepository
from app.core.cache import invalidate_ranked_candidates_cache

ENTITY_NAME = "candidate"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class CandidateSyncService:

    async def _reconcile_active_statuses(
        self, mysql_repo: MySQLCandidateRepo, pg_repo: PGCandidateRepo
    ) -> int:
        statuses = await mysql_repo.get_all_active_statuses()
        seen_candidate_ids = set()
        for row in statuses:
            candidate_id = row.get("candidate_id")
            if (
                candidate_id is None
                or "active_status" not in row
                or "is_rejected" not in row
                or "available_for_work" not in row
                or "profile_completeness" not in row
            ):
                raise ValueError("Incomplete candidate eligibility-status snapshot")
            if candidate_id in seen_candidate_ids:
                raise ValueError(
                    f"Duplicate candidate_id in active-status snapshot: {candidate_id}"
                )
            seen_candidate_ids.add(candidate_id)

        affected_job_ids = await pg_repo.update_active_statuses(statuses)
        for job_id in affected_job_ids:
            await invalidate_ranked_candidates_cache(job_id)

        logger.info(
            f"[candidate status sync] snapshot={len(statuses)} "
            f"affected_jobs={len(affected_job_ids)}"
        )
        return len(affected_job_ids)

    async def run_initial_migration(self) -> int:
        async with MySQLSessionLocal() as mysql_db, PostgresSessionLocal() as pg_db:
            mysql_repo = MySQLCandidateRepo(mysql_db)
            pg_repo = PGCandidateRepo(pg_db)
            sync_repo = SyncRepository(pg_db)

            start_time = datetime.now(timezone.utc)
            candidates = await mysql_repo.get_all_active()
            count = await pg_repo.upsert_many(candidates)
            await self._reconcile_active_statuses(mysql_repo, pg_repo)
            await sync_repo.update_last_sync_time(ENTITY_NAME, start_time)

            logger.info(f"[candidate initial migration] synced={count}")
            return count

    async def run_incremental_sync(self) -> int:
        async with MySQLSessionLocal() as mysql_db, PostgresSessionLocal() as pg_db:
            mysql_repo = MySQLCandidateRepo(mysql_db)
            pg_repo = PGCandidateRepo(pg_db)
            sync_repo = SyncRepository(pg_db)
            
            last_sync = await sync_repo.get_last_sync_time(ENTITY_NAME) or EPOCH
            last_sync = to_mysql_naive(last_sync)
            
            start_time = datetime.now(timezone.utc)

            candidates = await mysql_repo.get_updated_since(last_sync)
            count = await pg_repo.upsert_many(candidates)
            await self._reconcile_active_statuses(mysql_repo, pg_repo)
            await sync_repo.update_last_sync_time(ENTITY_NAME, start_time)

            logger.info(f"[candidate incremental sync] since={last_sync} synced={count}")
            return count
