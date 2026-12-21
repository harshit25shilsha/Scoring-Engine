from datetime import datetime
from typing import Sequence

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_SYNC_PAGE_SIZE = 500

JOB_COLUMNS = [
    "job_id", "job_title", "company_name", "job_description",
    "minimum_experience", "maximum_experience", "minimum_qualification",
    "preffered_qualification", "employment_type", "work_type",
    "job_location", "city", "state", "country", "notice_period",
    "job_status", "jobs_posted_status", "vendor_id",
    "created_at", "updated_at",
]


class JobRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_all_active(self) -> Sequence[dict]:
        query = text(f"""
            SELECT {", ".join(JOB_COLUMNS)}
            FROM jobs
            WHERE job_status = 1
              AND jobs_posted_status = 'POSTED'
        """)
        result = await self.db.execute(query)
        return [dict(row._mapping) for row in result]

    async def get_updated_since(
        self,
        since: datetime,
        *,
        after_updated_at: datetime | None = None,
        after_job_id: int | None = None,
        limit: int = DEFAULT_SYNC_PAGE_SIZE,
    ) -> Sequence[dict]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if (after_updated_at is None) != (after_job_id is None):
            raise ValueError("both page cursor values must be provided together")

        page_condition = ""
        parameters: dict[str, object] = {"since": since, "limit": limit}
        if after_updated_at is not None and after_job_id is not None:
            page_condition = """
              AND (
                    updated_at > :after_updated_at
                    OR (updated_at = :after_updated_at
                        AND job_id > :after_job_id)
              )
            """
            parameters["after_updated_at"] = after_updated_at
            parameters["after_job_id"] = after_job_id

        query = text(f"""
            SELECT {", ".join(JOB_COLUMNS)}
            FROM jobs
            WHERE updated_at >= :since
              AND job_status = 1
              AND jobs_posted_status = 'POSTED'
              {page_condition}
            ORDER BY updated_at, job_id
            LIMIT :limit
        """)
        result = await self.db.execute(query, parameters)
        return [dict(row._mapping) for row in result]

    async def get_updated_statuses_since(
        self,
        since: datetime,
        *,
        after_updated_at: datetime | None = None,
        after_job_id: int | None = None,
        limit: int = DEFAULT_SYNC_PAGE_SIZE,
    ) -> Sequence[dict]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if (after_updated_at is None) != (after_job_id is None):
            raise ValueError("both page cursor values must be provided together")

        page_condition = ""
        parameters: dict[str, object] = {"since": since, "limit": limit}
        if after_updated_at is not None and after_job_id is not None:
            page_condition = """
              AND (
                    updated_at > :after_updated_at
                    OR (updated_at = :after_updated_at
                        AND job_id > :after_job_id)
              )
            """
            parameters["after_updated_at"] = after_updated_at
            parameters["after_job_id"] = after_job_id

        query = text(f"""
            SELECT job_id, job_status, jobs_posted_status, updated_at
            FROM jobs
            WHERE updated_at >= :since
              {page_condition}
            ORDER BY updated_at, job_id
            LIMIT :limit
        """)
        result = await self.db.execute(query, parameters)
        return [dict(row._mapping) for row in result]

    async def get_all_posting_statuses(self) -> Sequence[dict]:
        query = text("""
            SELECT job_id, job_status, jobs_posted_status
            FROM jobs
        """)
        result = await self.db.execute(query)
        return [dict(row._mapping) for row in result]

    async def get_posting_statuses_page(
        self, after_job_id: int | None, limit: int
    ) -> Sequence[dict]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        query = text("""
            SELECT job_id, job_status, jobs_posted_status
            FROM jobs
            WHERE job_id > :after_id
            ORDER BY job_id
            LIMIT :limit
        """)
        result = await self.db.execute(
            query, {"after_id": after_job_id or 0, "limit": limit}
        )
        return [dict(row._mapping) for row in result]

    async def get_existing_ids(self, job_ids: Sequence[int]) -> set[int]:
        if not job_ids:
            return set()
        query = text("""
            SELECT job_id
            FROM jobs
            WHERE job_id IN :job_ids
        """).bindparams(bindparam("job_ids", expanding=True))
        result = await self.db.execute(query, {"job_ids": list(job_ids)})
        return {int(row[0]) for row in result.all()}
    
    async def get_active_ids_page(
        self, after_job_id: int | None, limit: int
    ) -> list[int]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        query = text("""
            SELECT job_id
            FROM jobs
            WHERE job_status = 1
              AND jobs_posted_status = 'POSTED'
              AND job_id > :after_id
            ORDER BY job_id
            LIMIT :limit
        """)
        result = await self.db.execute(
            query, {"after_id": after_job_id or 0, "limit": limit}
        )
        return [int(row[0]) for row in result.all()]

    async def get_by_ids(self, job_ids: Sequence[int]) -> Sequence[dict]:
        if not job_ids:
            return []
        query = text(f"""
            SELECT {", ".join(JOB_COLUMNS)}
            FROM jobs
            WHERE job_id IN :job_ids
              AND job_status = 1
              AND jobs_posted_status = 'POSTED'
        """).bindparams(bindparam("job_ids", expanding=True))
        result = await self.db.execute(query, {"job_ids": list(job_ids)})
        return [dict(row._mapping) for row in result]