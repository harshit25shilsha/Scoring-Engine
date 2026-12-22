from sqlalchemy import Boolean, Integer, String, Text, DateTime

from sqlalchemy.orm import Mapped
from sqlalchemy.orm import mapped_column

from app.database.base import Base
from app.database.models.base_model import TimestampMixin


class CandidateRaw(Base, TimestampMixin):
    __tablename__ = "candidate_raw"

    candidate_id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(255))

    current_designation: Mapped[str | None] = mapped_column(String(255))

    currently_working_company_name: Mapped[str | None] = mapped_column(
        String(255)
    )

    key_experience: Mapped[str | None] = mapped_column(String(100))

    key_experience_in_month: Mapped[int | None] = mapped_column(Integer)

    overview: Mapped[str | None] = mapped_column(Text)

    resume_file_name: Mapped[str | None] = mapped_column(String(500))

    resume_file_url: Mapped[str | None] = mapped_column(Text)

    city: Mapped[str | None] = mapped_column(String(100))
    state: Mapped[str | None] = mapped_column(String(100))
    country: Mapped[str | None] = mapped_column(String(100))

    active_status: Mapped[bool] = mapped_column(Boolean)

    is_rejected: Mapped[bool] = mapped_column(Boolean)

    # These values are nullable because the source system may not have supplied
    # them yet.  A NULL is deliberately not eligible for scoring; see
    # candidate_eligibility.py.
    available_for_work: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    profile_completeness: Mapped[str | None] = mapped_column(
        String(50), nullable=True
    )

    candidate_type: Mapped[str | None] = mapped_column(String(50))

    vendor_id: Mapped[int | None] = mapped_column(Integer)

    sync_status: Mapped[str] = mapped_column(
        String(20),
        default="PENDING",
    )

    resume_processed: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
    )

    resume_processing_owner: Mapped[str | None] = mapped_column(String(36), nullable=True)
    resume_processing_claimed_at: Mapped[DateTime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_synced_at: Mapped[DateTime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
