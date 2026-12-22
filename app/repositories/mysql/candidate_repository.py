from datetime import datetime
from typing import Sequence

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_SYNC_PAGE_SIZE = 500

CANDIDATE_COLUMNS = [
    "candidate_id", "first_name", "last_name", "email",
    "current_designation", "currently_working_company_name",
    "key_experience", "key_experience_in_month", "overview",
    "resume_file_name", "resume_file_url", "city", "state", "country",
    "active_status", "is_rejected", "available_for_work", "profile_completeness",
    "candidate_type", "vendor_id",
    "created_at", "updated_at",
]


class CandidateRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_all_active(self) -> Sequence[dict]:
        query = text(f"""
            SELECT {", ".join(CANDIDATE_COLUMNS)}
            FROM candidate
            WHERE active_status = 1
        """)
        result = await self.db.execute(query)
        return [dict(row._mapping) for row in result]

    async def get_updated_since(
        self,
        since: datetime,
        *,
        after_updated_at: datetime | None = None,
        after_candidate_id: int | None = None,
        limit: int = DEFAULT_SYNC_PAGE_SIZE,
    ) -> Sequence[dict]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if (after_updated_at is None) != (after_candidate_id is None):
            raise ValueError("both page cursor values must be provided together")

        page_condition = ""
        parameters: dict[str, object] = {"since": since, "limit": limit}
        if after_updated_at is not None and after_candidate_id is not None:
            page_condition = """
              AND (
                    updated_at > :after_updated_at
                    OR (updated_at = :after_updated_at
                        AND candidate_id > :after_candidate_id)
              )
            """
            parameters["after_updated_at"] = after_updated_at
            parameters["after_candidate_id"] = after_candidate_id

        query = text(f"""
            SELECT {", ".join(CANDIDATE_COLUMNS)}
            FROM candidate
            WHERE updated_at >= :since
              {page_condition}
            ORDER BY updated_at, candidate_id
            LIMIT :limit
        """)
        result = await self.db.execute(query, parameters)
        return [dict(row._mapping) for row in result]

    async def get_all_active_statuses(self) -> Sequence[dict]:
        query = text("""
            SELECT candidate_id, active_status, is_rejected,
                   available_for_work, profile_completeness
            FROM candidate
        """)
        result = await self.db.execute(query)
        return [dict(row._mapping) for row in result]

    async def get_active_statuses_page(
        self, after_candidate_id: int | None, limit: int
    ) -> Sequence[dict]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        query = text("""
            SELECT candidate_id, active_status, is_rejected,
                   available_for_work, profile_completeness
            FROM candidate
            WHERE candidate_id > :after_id
            ORDER BY candidate_id
            LIMIT :limit
        """)
        result = await self.db.execute(
            query, {"after_id": after_candidate_id or 0, "limit": limit}
        )
        return [dict(row._mapping) for row in result]

    async def get_existing_ids(self, candidate_ids: Sequence[int]) -> set[int]:
        if not candidate_ids:
            return set()
        query = text("""
            SELECT candidate_id
            FROM candidate
            WHERE candidate_id IN :candidate_ids
        """).bindparams(bindparam("candidate_ids", expanding=True))
        result = await self.db.execute(
            query, {"candidate_ids": list(candidate_ids)}
        )
        return {int(row[0]) for row in result.all()}

    async def get_active_ids_page(
        self, after_candidate_id: int | None, limit: int
    ) -> list[int]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        query = text("""
            SELECT candidate_id
            FROM candidate
            WHERE active_status = 1 AND candidate_id > :after_id
            ORDER BY candidate_id
            LIMIT :limit
        """)
        result = await self.db.execute(
            query, {"after_id": after_candidate_id or 0, "limit": limit}
        )
        return [int(row[0]) for row in result.all()]

    async def get_by_ids(self, candidate_ids: Sequence[int]) -> Sequence[dict]:
        if not candidate_ids:
            return []
        query = text(f"""
            SELECT {", ".join(CANDIDATE_COLUMNS)}
            FROM candidate
            WHERE candidate_id IN :candidate_ids
        """).bindparams(bindparam("candidate_ids", expanding=True))
        result = await self.db.execute(
            query, {"candidate_ids": list(candidate_ids)}
        )
        return [dict(row._mapping) for row in result]