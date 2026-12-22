import asyncio
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.utils.timezone_utils import to_mysql_naive
from app.config.logging import logger
from app.database.mysql import MySQLSessionLocal
from app.database.postgres import PostgresSessionLocal
from app.repositories.mysql.candidate_repository import (
    DEFAULT_SYNC_PAGE_SIZE,
    CandidateRepository as MySQLCandidateRepo,
)
from app.repositories.postgres.candidate_repository import CandidateRepository as PGCandidateRepo
from app.repositories.postgres.sync_repository import SyncRepository
from app.core.cache import invalidate_ranked_candidates_cache
from app.services.s3_service import S3ObjectNotFoundError, S3Service
from app.observability.metrics import record_sync

ENTITY_NAME = "candidate"
STATUS_ENTITY_NAME = "candidate_status"
SOURCE_ID_RECONCILIATION_ENTITY_NAME = "candidate_source_id_reconciliation"
RESUME_S3_RECONCILIATION_ENTITY_NAME = "candidate_resume_s3_reconciliation"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SYNC_PAGE_SIZE = DEFAULT_SYNC_PAGE_SIZE


class CandidateSyncService:

    async def _reconcile_active_statuses(
        self, mysql_repo: MySQLCandidateRepo, pg_repo: PGCandidateRepo
    ) -> int:
        after_candidate_id = None
        snapshot_count = 0
        affected_job_ids = set()
        while True:
            statuses = await mysql_repo.get_active_statuses_page(
                after_candidate_id, SYNC_PAGE_SIZE
            )
            if not statuses:
                break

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
            page_candidate_id = int(statuses[-1]["candidate_id"])
            if after_candidate_id is not None and page_candidate_id <= after_candidate_id:
                raise ValueError("Candidate status snapshot cursor did not advance")

            snapshot_count += len(statuses)
            affected_job_ids.update(await pg_repo.update_active_statuses(statuses))
            after_candidate_id = page_candidate_id

        for job_id in sorted(affected_job_ids):
            await invalidate_ranked_candidates_cache(job_id)

        logger.info(
            f"[candidate status sync] snapshot={snapshot_count} "
            f"affected_jobs={len(affected_job_ids)}"
        )
        return len(affected_job_ids)

    async def _reconcile_missing_source_ids(
        self, mysql_repo: MySQLCandidateRepo, pg_repo: PGCandidateRepo
    ) -> tuple[int, int]:
        after_candidate_id = None
        scanned_count = 0
        missing_count = 0
        batch_size = settings.SOURCE_ID_RECONCILIATION_BATCH_SIZE

        while True:
            candidate_ids = await pg_repo.get_candidate_id_page(
                after_candidate_id, batch_size
            )
            if not candidate_ids:
                break

            source_ids = await mysql_repo.get_existing_ids(candidate_ids)
            missing_ids = sorted(set(candidate_ids) - source_ids)
            if missing_ids:
                missing_count += len(missing_ids)
                affected_job_ids = await pg_repo.mark_source_missing(missing_ids)
                for job_id in affected_job_ids:
                    await invalidate_ranked_candidates_cache(job_id)
                logger.warning(
                    f"[candidate source reconciliation] source rows missing "
                    f"from MySQL count={len(missing_ids)} ids={missing_ids}; "
                    "locally soft-deactivated"
                )

            scanned_count += len(candidate_ids)
            after_candidate_id = candidate_ids[-1]

        logger.info(
            f"[candidate source reconciliation] scanned={scanned_count} "
            f"missing={missing_count}"
        )
        return scanned_count, missing_count

    async def _repair_missing_local_rows(
        self, mysql_repo: MySQLCandidateRepo, pg_repo: PGCandidateRepo
    ) -> int:
        after_candidate_id = None
        repaired = 0
        batch_size = settings.SOURCE_ID_RECONCILIATION_BATCH_SIZE

        while True:
            source_ids = await mysql_repo.get_active_ids_page(
                after_candidate_id, batch_size
            )
            if not source_ids:
                break
            local_ids = await pg_repo.get_existing_ids(source_ids)
            previously_missing = await pg_repo.get_source_missing_ids(source_ids)
            repair_ids = [
                candidate_id for candidate_id in source_ids
                if candidate_id not in local_ids or candidate_id in previously_missing
            ]
            if repair_ids:
                rows = await mysql_repo.get_by_ids(repair_ids)
                repaired += await pg_repo.upsert_many(rows)
            after_candidate_id = source_ids[-1]

        if repaired:
            logger.warning(
                f"[candidate source reconciliation] imported {repaired} active "
                "source row(s) that were missing locally"
            )
        return repaired

    async def _reconcile_resume_s3_changes(
        self, pg_repo: PGCandidateRepo
    ) -> tuple[int, int]:
        after_candidate_id = None
        scanned_count = 0
        changed_count = 0
        batch_size = settings.SOURCE_ID_RECONCILIATION_BATCH_SIZE
        semaphore = asyncio.Semaphore(settings.S3_HEAD_CHECK_CONCURRENCY)
        s3 = S3Service()

        async def inspect_object(row):
            candidate_id, file_url, _, stored_fingerprint, parse_status = row
            async with semaphore:
                try:
                    fingerprint = await asyncio.to_thread(
                        s3.get_file_fingerprint, file_url
                    )
                except S3ObjectNotFoundError:
                    fingerprint = None
            changed = (
                parse_status != "SOURCE_MISSING"
                if fingerprint is None
                else fingerprint != stored_fingerprint
            )
            return candidate_id, changed

        while True:
            rows = await pg_repo.get_resume_source_page(
                after_candidate_id, batch_size
            )
            if not rows:
                break
            checks = await asyncio.gather(*(inspect_object(row) for row in rows))
            changed_ids = [
                candidate_id for candidate_id, changed in checks if changed
            ]
            if changed_ids:
                changed_count += len(changed_ids)
                affected_job_ids = await pg_repo.mark_resume_source_changed(
                    changed_ids
                )
                for job_id in affected_job_ids:
                    await invalidate_ranked_candidates_cache(job_id)
            scanned_count += len(rows)
            page_cursor = rows[-1][0]
            if (
                after_candidate_id is not None
                and page_cursor <= after_candidate_id
            ):
                raise ValueError("S3 resume reconciliation cursor did not advance")
            after_candidate_id = page_cursor

        logger.info(
            f"[candidate S3 reconciliation] scanned={scanned_count} "
            f"changed={changed_count}"
        )
        return scanned_count, changed_count
    
    async def run_initial_migration(self) -> int:
        async with MySQLSessionLocal() as mysql_db, PostgresSessionLocal() as pg_db:
            mysql_repo = MySQLCandidateRepo(mysql_db)
            pg_repo = PGCandidateRepo(pg_db)
            sync_repo = SyncRepository(pg_db)

            start_time = datetime.now(timezone.utc)
            candidates = await mysql_repo.get_all_active()
            count = await pg_repo.upsert_many(candidates)
            await self._reconcile_active_statuses(mysql_repo, pg_repo)
            await sync_repo.update_last_sync_time(STATUS_ENTITY_NAME, start_time)
            await sync_repo.update_last_sync_time(ENTITY_NAME, start_time)

            logger.info(f"[candidate initial migration] synced={count}")
            record_sync("candidate", count)
            return count

    async def run_incremental_sync(self) -> int:
        async with MySQLSessionLocal() as mysql_db, PostgresSessionLocal() as pg_db:
            mysql_repo = MySQLCandidateRepo(mysql_db)
            pg_repo = PGCandidateRepo(pg_db)
            sync_repo = SyncRepository(pg_db)
            
            last_sync = await sync_repo.get_last_sync_time(ENTITY_NAME) or EPOCH
            since = to_mysql_naive(
                last_sync - timedelta(minutes=settings.SYNC_OVERLAP_MINUTES)
            )
            start_time = datetime.now(timezone.utc)

            count = 0
            rows_seen = 0
            after_updated_at = None
            after_candidate_id = None
            while True:
                candidates = await mysql_repo.get_updated_since(
                    since,
                    after_updated_at=after_updated_at,
                    after_candidate_id=after_candidate_id,
                    limit=SYNC_PAGE_SIZE,
                )
                if not candidates:
                    break

                last_row = candidates[-1]
                page_updated_at = last_row.get("updated_at")
                page_candidate_id = last_row.get("candidate_id")
                if not isinstance(page_updated_at, datetime) or page_candidate_id is None:
                    raise ValueError(
                        "Incremental candidate row is missing updated_at or candidate_id"
                    )
                page_cursor = (page_updated_at, int(page_candidate_id))
                if (
                    after_updated_at is not None
                    and after_candidate_id is not None
                    and page_cursor <= (
                        after_updated_at,
                        after_candidate_id,
                    )
                ):
                    raise ValueError("Incremental candidate page cursor did not advance")

                rows_seen += len(candidates)
                count += await pg_repo.upsert_many(candidates)
                after_updated_at, after_candidate_id = page_cursor

            status_last_sync = await sync_repo.get_last_sync_time(STATUS_ENTITY_NAME)
            if self._reconciliation_due(
                status_last_sync,
                start_time,
                settings.STATUS_RECONCILIATION_INTERVAL_HOURS,
            ):
                await self._reconcile_active_statuses(mysql_repo, pg_repo)
                await sync_repo.update_last_sync_time(STATUS_ENTITY_NAME, start_time)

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

            s3_last_sync = await sync_repo.get_last_sync_time(
                RESUME_S3_RECONCILIATION_ENTITY_NAME
            )
            if self._reconciliation_due(
                s3_last_sync,
                start_time,
                settings.RESUME_S3_RECONCILIATION_INTERVAL_HOURS,
            ):
                await self._reconcile_resume_s3_changes(pg_repo)
                await sync_repo.update_last_sync_time(
                    RESUME_S3_RECONCILIATION_ENTITY_NAME,
                    datetime.now(timezone.utc),
                )

            logger.info(
                f"[candidate incremental sync] since={since} "
                f"rows_seen={rows_seen} changed={count}"
            )
            record_sync("candidate", count)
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
