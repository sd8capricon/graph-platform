"""Tests for the ingestion job-state store (ADR-0005)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import insert
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from common.models.knowledge_base import KnowledgeBase
from common.models.file import File
from common.models.knowledge_base_file import KnowledgeBaseFile
from common.schemas.file import FileStatus
from common.schemas.knowledge_base import KnowledgeBaseRecordDTO

from ingestion_worker.job_store import (
    JOB_COMPLETED,
    JOB_RUNNING,
    IndexJobStore,
)
from ingestion_worker.models.base import create_job_tables
from ingestion_worker.models.index_job import IndexJob

knowledge_base = KnowledgeBase.__table__
file_table = File.__table__
knowledge_base_file = KnowledgeBaseFile.__table__


async def _store_engine(**kwargs):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: create_job_tables(c, include_knowledge_base=True)
        )
    return engine


async def _insert_job(session, **overrides):
    values = {
        "id": "job-1",
        "organization_id": "org-1",
        "knowledge_base_id": "kb-1",
        "graph_name": "demo_graph",
        "status": "queued",
        "total_files": 0,
        "processed_files": 0,
        "failed_files": 0,
        "graph_dispatched": False,
        "created_at": datetime.now(UTC),
    }
    values.update(overrides)
    await session.execute(insert(IndexJob).values(**values))
    await session.commit()


async def test_claim_and_run_transitions_are_guarded():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session)
        store = IndexJobStore(session)

        assert await store.claim_queued_jobs() == ["job-1"]
        assert await store.mark_job_running("job-1") is True
        # A redelivered claim must not transition an already-running job.
        assert await store.mark_job_running("job-1") is False

        job = await store.get_job("job-1")
        assert job is not None
        assert job.status == JOB_RUNNING

    await engine.dispose()


async def test_find_stale_running_jobs_filters_status_and_age():
    engine = await _store_engine()
    now = datetime.now(UTC)
    async with AsyncSession(engine) as session:
        await _insert_job(
            session,
            id="stale-not-dispatched",
            status="running",
            started_at=now - timedelta(seconds=1000),
            graph_dispatched=False,
        )
        await _insert_job(
            session,
            id="stale-dispatched",
            status="running",
            started_at=now - timedelta(seconds=1000),
            graph_dispatched=True,
        )
        await _insert_job(
            session,
            id="stale-unpublish",
            kind="unpublish",
            status="running",
            started_at=now - timedelta(seconds=1000),
        )
        await _insert_job(
            session,
            id="fresh",
            status="running",
            started_at=now - timedelta(seconds=10),
        )
        await _insert_job(
            session,
            id="stale-but-completed",
            status="completed",
            started_at=now - timedelta(seconds=1000),
        )

        store = IndexJobStore(session)
        cutoff = now - timedelta(seconds=900)
        stale = await store.find_stale_running_jobs(cutoff)

        assert sorted(stale) == [
            ("stale-dispatched", "publish", True),
            ("stale-not-dispatched", "publish", False),
            ("stale-unpublish", "unpublish", False),
        ]

    await engine.dispose()


async def test_create_file_increments_total_and_fan_in_claims_once():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session, status="running")
        store = IndexJobStore(session)

        file_row_id = await store.create_file("job-1", "kb-1")
        job = await store.get_job("job-1")
        assert job.total_files == 1

        assert await store.complete_file(file_row_id) is True
        await store.record_file_done("job-1")
        assert await store.claim_graph_dispatch("job-1") is True
        # The one-shot gate must never fire twice.
        assert await store.claim_graph_dispatch("job-1") is False
        await session.commit()

    await engine.dispose()


async def test_complete_file_is_guarded_and_reports_the_transition():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session, status="running")
        store = IndexJobStore(session)
        file_row_id = await store.create_file("job-1", "kb-1")

        assert await store.complete_file(file_row_id) is True
        # A redelivered completion of the same file must not re-transition it.
        assert await store.complete_file(file_row_id) is False
        await session.commit()

    await engine.dispose()


async def test_list_files_returns_every_file_row_for_a_job():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session, status="running")
        store = IndexJobStore(session)
        first = await store.create_file("job-1", "kb-1")
        second = await store.create_file("job-1", "kb-2")
        await session.commit()

        rows = await store.list_files("job-1")
        assert {row.id for row in rows} == {first, second}

    await engine.dispose()


async def test_mark_job_completed_sets_processed_from_total():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session, status="running", total_files=2)
        store = IndexJobStore(session)

        assert await store.mark_job_completed("job-1") is True
        job = await store.get_job("job-1")
        assert job.status == JOB_COMPLETED
        assert job.processed_files == 2
        assert job.completed_at is not None

        # Guarded on `running`: a redelivered completion is a no-op.
        assert await store.mark_job_completed("job-1") is False

    await engine.dispose()


async def test_read_and_set_knowledge_base_state():
    engine = await _store_engine()
    now = datetime.now(UTC)
    async with AsyncSession(engine) as session:
        await session.execute(
            knowledge_base.insert().values(
                Id="kb-1",
                OrganizationId="org-1",
                Name="F1",
                State="indexing",
                CreatedAtUtc=now,
                UpdatedAtUtc=now,
            )
        )
        await session.commit()

        store = IndexJobStore(session)
        kb = await store.read_knowledge_base("kb-1")
        assert kb is not None
        assert isinstance(kb, KnowledgeBaseRecordDTO)
        assert kb.name == "F1"
        assert kb.organization_id == "org-1"

        await store.set_knowledge_base_state("kb-1", "published")
        kb = await store.read_knowledge_base("kb-1")
        assert kb.state == "published"

    await engine.dispose()


async def test_read_knowledge_base_includes_its_files_oldest_first():
    engine = await _store_engine()
    earlier = datetime(2026, 9, 25, 8, tzinfo=UTC)
    later = datetime(2026, 9, 25, 9, tzinfo=UTC)
    async with AsyncSession(engine) as session:
        await session.execute(
            knowledge_base.insert().values(
                Id="kb-1",
                OrganizationId="org-1",
                Name="F1",
                State="indexing",
                CreatedAtUtc=earlier,
                UpdatedAtUtc=earlier,
            )
        )
        for file_id, created_at in (("file-2", later), ("file-1", earlier)):
            await session.execute(
                file_table.insert().values(
                    Id=file_id,
                    OrganizationId="org-1",
                    FileName=f"{file_id}.pdf",
                    ContentType="application/pdf",
                    Size=10,
                    StorageKey=f"organizations/org-1/files/{file_id}/content",
                    Status="uploaded",
                    CreatedAtUtc=created_at,
                    UpdatedAtUtc=created_at,
                )
            )
            await session.execute(
                knowledge_base_file.insert().values(FileId=file_id, KnowledgeBaseId="kb-1")
            )
        await session.commit()

    async with AsyncSession(engine) as session:
        kb = await IndexJobStore(session).read_knowledge_base("kb-1")

    assert kb is not None
    assert [file.id for file in kb.files] == ["file-1", "file-2"]
    assert kb.files[0].storage_key.endswith("/files/file-1/content")
    assert kb.files[0].status is FileStatus.UPLOADED

    await engine.dispose()


class _FakeResult:
    def scalars(self):
        return self

    def all(self):
        return []


class _CapturingSession:
    def __init__(self):
        self.stmt = None

    async def execute(self, stmt):
        self.stmt = stmt
        return _FakeResult()


async def test_mark_job_failed_is_guarded_and_records_file_failures():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session, status="completed")
        store = IndexJobStore(session)
        assert await store.mark_job_failed("job-1", "stale failure") is False
        assert (await store.get_job("job-1")).status == "completed"

    async with AsyncSession(engine) as session:
        await _insert_job(session, id="job-2", status="running")
        store = IndexJobStore(session)
        file_row_id = await store.create_file("job-2", "file-1")
        await session.commit()
        failed_files = await store.fail_job_files("job-2", "boom")
        assert failed_files == 1
        assert await store.mark_job_failed(
            "job-2", "boom", failed_files_added=failed_files
        )
        job = await store.get_job("job-2")
        assert job.status == "failed"
        assert job.failed_files == 1
        rows = await store.list_files("job-2")
        assert rows[0].id == file_row_id
        assert rows[0].status == "failed"
        assert rows[0].attempts == 1
        assert rows[0].error == "boom"

        assert await store.mark_job_failed("job-2", "again") is False

    await engine.dispose()


async def test_complete_file_is_scoped_to_the_job():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session, id="job-1", status="running")
        await _insert_job(session, id="job-2", status="running")
        store = IndexJobStore(session)
        job1_file = await store.create_file("job-1", "file-1")
        await session.commit()

        assert await store.complete_file(job1_file, job_id="job-2") is False
        assert (await store.list_files("job-1"))[0].status == "pending"
        assert await store.complete_file(job1_file, job_id="job-1") is True
        assert (await store.list_files("job-1"))[0].status == "extracted"

    await engine.dispose()


async def test_clear_graph_dispatch_releases_only_a_running_claim():
    engine = await _store_engine()
    async with AsyncSession(engine) as session:
        await _insert_job(session, status="running", graph_dispatched=True)
        store = IndexJobStore(session)

        assert await store.clear_graph_dispatch("job-1") is True
        assert (await store.get_job("job-1")).graph_dispatched is False
        assert await store.clear_graph_dispatch("job-1") is False

    await engine.dispose()


async def test_claim_compiles_to_for_update_skip_locked_on_postgres():
    session = _CapturingSession()
    await IndexJobStore(session).claim_queued_jobs()

    compiled = str(session.stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in compiled
    assert "index_job.status = " in compiled
