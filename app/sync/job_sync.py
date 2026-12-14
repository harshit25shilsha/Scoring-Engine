from datetime import datetime, timezone

from app.utils.timezone_utils import to_mysql_naive
from app.config.logging import logger
from app.database.mysql import MySQLSessionLocal
from app.database.postgres import PostgresSessionLocal
from app.repositories.mysql.job_repository import JobRepository as MySQLJobRepo
from app.repositories.postgres.job_repository import JobRepository as PGJobRepo
from app.repositories.postgres.sync_repository import SyncRepository
from app.core.cache import invalidate_ranked_candidates_cache
from app.services.job_retention_service import JobRetentionService

ENTITY_NAME = "job"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class JobSyncService:

    async def _reconcile_posting_statuses(
        self, mysql_repo: MySQLJobRepo, pg_repo: PGJobRepo
    ) -> int:
        statuses = await mysql_repo.get_all_posting_statuses()
        seen_job_ids = set()
        for row in statuses:
            job_id = row.get("job_id")
            if job_id is None or "jobs_posted_status" not in row:
                raise ValueError("Incomplete job posting-status snapshot")
            if job_id in seen_job_ids:
                raise ValueError(f"Duplicate job_id in posting-status snapshot: {job_id}")
            seen_job_ids.add(job_id)

        updated_job_ids = await pg_repo.update_posting_statuses(statuses)
        for job_id in updated_job_ids:
            await invalidate_ranked_candidates_cache(job_id)

        logger.info(
            f"[job status sync] snapshot={len(statuses)} changed={len(updated_job_ids)}"
        )
        return len(updated_job_ids)

    async def run_initial_migration(self) -> int:
        
        async with MySQLSessionLocal() as mysql_db, PostgresSessionLocal() as pg_db:
            mysql_repo = MySQLJobRepo(mysql_db)
            pg_repo = PGJobRepo(pg_db)
            sync_repo = SyncRepository(pg_db)

            start_time = datetime.now(timezone.utc)
            jobs = await mysql_repo.get_all_active()
            count = await pg_repo.upsert_many(jobs)
            await self._reconcile_posting_statuses(mysql_repo, pg_repo)
            await JobRetentionService(pg_db).purge_due_jobs()
            await sync_repo.update_last_sync_time(ENTITY_NAME, start_time)

            logger.info(f"[job initial migration] synced={count}")
            return count

    async def run_incremental_sync(self) -> int:
        
        async with MySQLSessionLocal() as mysql_db, PostgresSessionLocal() as pg_db:
            mysql_repo = MySQLJobRepo(mysql_db)
            pg_repo = PGJobRepo(pg_db)
            sync_repo = SyncRepository(pg_db)
            last_sync = await sync_repo.get_last_sync_time(ENTITY_NAME) or EPOCH
            last_sync = to_mysql_naive(last_sync)

            start_time = datetime.now(timezone.utc)

            jobs = await mysql_repo.get_updated_since(last_sync)
            count = await pg_repo.upsert_many(jobs)
            await self._reconcile_posting_statuses(mysql_repo, pg_repo)
            await JobRetentionService(pg_db).purge_due_jobs()
            await sync_repo.update_last_sync_time(ENTITY_NAME, start_time)

            logger.info(f"[job incremental sync] since={last_sync} synced={count}")
            return count