from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class JobStatusRetention(Base):
    __tablename__ = "job_status_retention"

    job_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("jobs_raw.job_id", ondelete="CASCADE"),
        primary_key=True,
    )
    non_posted_since: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
