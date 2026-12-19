"""ORM model for the API-owned `cleanup_job` outbox table.

The API inserts one FK-free cleanup request in the same transaction that
hard-deletes a failed Knowledge Base or an organization. The worker claims it
and removes graph claims/side-table rows after the API rows are gone.
"""

from datetime import datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ingestion_worker.models.base import IndexJobBase


class CleanupJob(IndexJobBase):
    """One durable graph-cleanup request created by the management API."""

    __tablename__ = "cleanup_job"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String(255), nullable=False, index=True
    )
    knowledge_base_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    graph_name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


__all__ = ["CleanupJob"]
