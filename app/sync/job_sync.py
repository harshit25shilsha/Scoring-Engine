from datetime import datetime, timedelta, timezone

from app.config import settings
from app.utils.timezone_utils import to_mysql_naive
from app.config.logging import logger
from app.database.mysql import MySQLSessionLocal
from app.database.postgres import PostgresSessionLocal
from app.repositories.mysql.job_repository import (
    DEFAULT_SYNC_PAGE_SIZE,
    JobRepository as MySQLJobRepo,
)
from app.repositories.postgres.job_repository import JobRepository as PGJobRepo
from app.repositories.postgres.sync_repository import SyncRepository
from app.core.cache import invalidate_ranked_candidates_cache
from app.services.job_retention_service import JobRetentionService
from app.observability.metrics import record_sync

ENTITY_NAME = "job"
STATUS_ENTITY_NAME = "job_status"
SOURCE_ID_RECONCILIATION_ENTITY_NAME = "job_source_id_reconciliation"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SYNC_PAGE_SIZE = DEFAULT_SYNC_PAGE_SIZE


class JobSyncService:

    async def _reconcile_posting_statuses(
        self, mysql_repo: MySQLJobRepo, pg_repo: PGJobRepo
    ) -> int:
        after_job_id = None
        snapshot_count = 0
        updated_job_ids = set()
        while True:
            statuses = await mysql_repo.get_posting_statuses_page(
                after_job_id, SYNC_PAGE_SIZE
            )
            if not statuses:
                break

            for row in statuses:
                job_id = row.get("job_id")
                if (
                    job_id is None
                    or "job_status" not in row
                    or "jobs_posted_status" not in row
                ):
                    raise ValueError("Incomplete job posting-status snapshot")
            page_job_id = int(statuses[-1]["job_id"])
            if after_job_id is not None and page_job_id <= after_job_id:
                raise ValueError("Job status snapshot cursor did not advance")

            snapshot_count += len(statuses)
            updated_job_ids.update(await pg_repo.update_posting_statuses(statuses))
            after_job_id = page_job_id

        for job_id in sorted(updated_job_ids):
            await invalidate_ranked_candidates_cache(job_id)

        logger.info(
            f"[job status sync] snapshot={snapshot_count} changed={len(updated_job_ids)}"
        )
        return len(updated_job_ids)

    async def _reconcile_missing_source_ids(
        self, mysql_repo: MySQLJobRepo, pg_repo: PGJobRepo
    ) -> tuple[int, int]:
        after_job_id = None
        scanned_count = 0
        missing_count = 0
        batch_size = settings.SOURCE_ID_RECONCILIATION_BATCH_SIZE

        while True:
            job_ids = await pg_repo.get_job_id_page(after_job_id, batch_size)
            if not job_ids:
                break

            source_ids = await mysql_repo.get_existing_ids(job_ids)
            missing_ids = sorted(set(job_ids) - source_ids)
            if missing_ids:
                missing_count += len(missing_ids)
                changed_job_ids = await pg_repo.mark_source_missing(missing_ids)
                for job_id in changed_job_ids:
                    await invalidate_ranked_candidates_cache(job_id)
                logger.warning(
                    f"[job source reconciliation] source rows missing "
                    f"from MySQL count={len(missing_ids)} ids={missing_ids}; "
                    "locally soft-deactivated"
                )

            scanned_count += len(job_ids)
            after_job_id = job_ids[-1]

        logger.info(
            f"[job source reconciliation] scanned={scanned_count} "
            f"missing={missing_count}"
        )
        return scanned_count, missing_count

    async def _repair_missing_local_rows(
        self, mysql_repo: MySQLJobRepo, pg_repo: PGJobRepo
    ) -> int:
        after_job_id = None
        repaired = 0
        batch_size = settings.SOURCE_ID_RECONCILIATION_BATCH_SIZE

        while True:
            source_ids = await mysql_repo.get_active_ids_page(after_job_id, batch_size)
            if not source_ids:
                break
            local_ids = await pg_repo.get_existing_ids(source_ids)
            previously_missing = await pg_repo.get_source_missing_ids(source_ids)
            repair_ids = [
                job_id for job_id in source_ids
                if job_id not in local_ids or job_id in previously_missing
            ]
            if repair_ids:
                rows = await mysql_repo.get_by_ids(repair_ids)
                repaired += await pg_repo.upsert_many(rows)
            after_job_id = source_ids[-1]

        if repaired:
            logger.warning(
                f"[job source reconciliation] imported {repaired} active POSTED "
                "source row(s) that were missing locally"
            )
        return repaired
    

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
            await sync_repo.update_last_sync_time(STATUS_ENTITY_NAME, start_time)
            await sync_repo.update_last_sync_time(ENTITY_NAME, start_time)

            logger.info(f"[job initial migration] synced={count}")
            record_sync("job", count)
            return count

    async def run_incremental_sync(self) -> int:
        
        async with MySQLSessionLocal() as mysql_db, PostgresSessionLocal() as pg_db:
            mysql_repo = MySQLJobRepo(mysql_db)
            pg_repo = PGJobRepo(pg_db)
            sync_repo = SyncRepository(pg_db)
            last_sync = await sync_repo.get_last_sync_time(ENTITY_NAME) or EPOCH
            since = to_mysql_naive(
                last_sync - timedelta(minutes=settings.SYNC_OVERLAP_MINUTES)
            )

            start_time = datetime.now(timezone.utc)

            count = 0
            rows_seen = 0
            after_updated_at = None
            after_job_id = None
            while True:
                jobs = await mysql_repo.get_updated_since(
                    since,
                    after_updated_at=after_updated_at,
                    after_job_id=after_job_id,
                    limit=SYNC_PAGE_SIZE,
                )
                if not jobs:
                    break

                last_row = jobs[-1]
                page_updated_at = last_row.get("updated_at")
                page_job_id = last_row.get("job_id")
                if not isinstance(page_updated_at, datetime) or page_job_id is None:
                    raise ValueError(
                        "Incremental job row is missing updated_at or job_id"
                    )
                page_cursor = (page_updated_at, int(page_job_id))
                if (
                    after_updated_at is not None
                    and after_job_id is not None
                    and page_cursor <= (
                        after_updated_at,
                        after_job_id,
                    )
                ):
                    raise ValueError("Incremental job page cursor did not advance")

                rows_seen += len(jobs)
                count += await pg_repo.upsert_many(jobs)
                after_updated_at, after_job_id = page_cursor

            status_rows_seen = 0
            after_status_updated_at = None
            after_status_job_id = None
            while True:
                statuses = await mysql_repo.get_updated_statuses_since(
                    since,
                    after_updated_at=after_status_updated_at,
                    after_job_id=after_status_job_id,
                    limit=SYNC_PAGE_SIZE,
                )
                if not statuses:
                    break

                last_status = statuses[-1]
                page_updated_at = last_status.get("updated_at")
                page_job_id = last_status.get("job_id")
                if not isinstance(page_updated_at, datetime) or page_job_id is None:
                    raise ValueError(
                        "Incremental job status row is missing updated_at or job_id"
                    )
                page_cursor = (page_updated_at, int(page_job_id))
                if (
                    after_status_updated_at is not None
                    and after_status_job_id is not None
                    and page_cursor <= (
                        after_status_updated_at,
                        after_status_job_id,
                    )
                ):
                    raise ValueError("Incremental job status page cursor did not advance")

                status_rows_seen += len(statuses)
                updated_job_ids = await pg_repo.update_posting_statuses(statuses)
                for job_id in updated_job_ids:
                    await invalidate_ranked_candidates_cache(job_id)
                after_status_updated_at, after_status_job_id = page_cursor

            status_last_sync = await sync_repo.get_last_sync_time(STATUS_ENTITY_NAME)
            if self._reconciliation_due(
                status_last_sync,
                start_time,
                settings.STATUS_RECONCILIATION_INTERVAL_HOURS,
            ):
                await self._reconcile_posting_statuses(mysql_repo, pg_repo)
                await sync_repo.update_last_sync_time(STATUS_ENTITY_NAME, start_time)

            await JobRetentionService(pg_db).purge_due_jobs()
            await sync_repo.update_last_sync_time(ENTITY_NAME, start_time)

            source_id_last_sync = await sync_repo.get_last_sync_time(
                SOURCE_ID_RECONCILIATION_ENTITY_NAME
            )
            if self._reconciliation_due(
                source_id_last_sync,
                start_time,
                settings.SOURCE_ID_RECONCILIATION_INTERVAL_HOURS,
            ):
                await self._reconcile_missing_source_ids(mysql_repo, pg_repo)
                await self._repair_missing_local_rows(mysql_repo, pg_repo)
                await sync_repo.update_last_sync_time(
                    SOURCE_ID_RECONCILIATION_ENTITY_NAME,
                    datetime.now(timezone.utc),
                )

            logger.info(
                f"[job incremental sync] since={since} "
                f"content_rows_seen={rows_seen} status_rows_seen={status_rows_seen} "
                f"changed={count}"
            )
            record_sync("job", count)
            return count

    @staticmethod
    def _reconciliation_due(
        last_sync: datetime | None, now: datetime, interval_hours: int
    ) -> bool:
        if last_sync is None:
            return True
        if last_sync.tzinfo is None:
            last_sync = last_sync.replace(tzinfo=timezone.utc)
        return (
            now - last_sync
        ).total_seconds() >= interval_hours * 3600