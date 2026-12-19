"""Async data access for the API-owned `cleanup_job` outbox table."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ingestion_worker.models.cleanup_job import CleanupJob

CLEANUP_QUEUED = "queued"
CLEANUP_RUNNING = "running"
CLEANUP_COMPLETED = "completed"
CLEANUP_FAILED = "failed"

CLEANUP_KIND_KNOWLEDGE_BASE = "knowledge_base"
CLEANUP_KIND_ORGANIZATION = "organization"


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class CleanupJobRow:
    id: str
    organization_id: str
    knowledge_base_id: str | None
    graph_name: str
    kind: str
    status: str
    error: str | None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class CleanupJobStore:
    """Guarded transitions over `cleanup_job`, bound to one async session."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def claim_queued_jobs(self, limit: int = 10) -> list[str]:
        """Claim queued cleanup ids with `FOR UPDATE SKIP LOCKED`."""
        stmt = (
            select(CleanupJob.id)
            .where(CleanupJob.status == CLEANUP_QUEUED)
            .order_by(CleanupJob.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def mark_job_running(self, cleanup_id: str) -> bool:
        """Move `queued` -> `running`, stamping started_at; guarded."""
        result = await self.session.execute(
            update(CleanupJob)
            .where(
                CleanupJob.id == cleanup_id,
                CleanupJob.status == CLEANUP_QUEUED,
            )
            .values(status=CLEANUP_RUNNING, started_at=_now())
        )
        return result.rowcount > 0

    async def get_job(self, cleanup_id: str) -> CleanupJobRow | None:
        """Fetch one cleanup row, or None when missing."""
        row = (
            await self.session.execute(
                select(CleanupJob).where(CleanupJob.id == cleanup_id)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return CleanupJobRow(
            id=row.id,
            organization_id=row.organization_id,
            knowledge_base_id=row.knowledge_base_id,
            graph_name=row.graph_name,
            kind=row.kind,
            status=row.status,
            error=row.error,
            created_at=row.created_at,
            started_at=row.started_at,
            completed_at=row.completed_at,
        )

    async def mark_completed(self, cleanup_id: str) -> bool:
        """Move `running` -> `completed`; guarded."""
        result = await self.session.execute(
            update(CleanupJob)
            .where(
                CleanupJob.id == cleanup_id,
                CleanupJob.status == CLEANUP_RUNNING,
            )
            .values(status=CLEANUP_COMPLETED, completed_at=_now())
        )
        return result.rowcount > 0

    async def mark_failed(self, cleanup_id: str, error: str) -> bool:
        """Move a queued/running cleanup to `failed`; guarded against terminals."""
        result = await self.session.execute(
            update(CleanupJob)
            .where(
                CleanupJob.id == cleanup_id,
                CleanupJob.status.in_((CLEANUP_QUEUED, CLEANUP_RUNNING)),
            )
            .values(status=CLEANUP_FAILED, error=error, completed_at=_now())
        )
        return result.rowcount > 0

    async def find_stale_running_jobs(
        self, older_than: datetime, limit: int = 10
    ) -> list[str]:
        """Return running cleanup ids whose started_at predates older_than."""
        stmt = (
            select(CleanupJob.id)
            .where(
                CleanupJob.status == CLEANUP_RUNNING,
                CleanupJob.started_at < older_than,
            )
            .order_by(CleanupJob.started_at)
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())


__all__ = [
    "CleanupJobStore",
    "CleanupJobRow",
    "CLEANUP_QUEUED",
    "CLEANUP_RUNNING",
    "CLEANUP_COMPLETED",
    "CLEANUP_FAILED",
    "CLEANUP_KIND_KNOWLEDGE_BASE",
    "CLEANUP_KIND_ORGANIZATION",
]
