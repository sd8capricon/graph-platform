"""Async orchestration glue for the ADR-0005 stage pipeline.

`run_stage` opens the worker's real DB resources (mirroring the old `run_job`)
and calls one Celery-free stage function from `stages.py`, so the Celery task
wrappers in `tasks.py` stay thin translators of errors into retry/DLQ policy.
`fail_job` records a terminal failure once a task's retries are exhausted.
"""

from ingestion_worker.job_store import (
    JOB_QUEUED,
    JOB_RUNNING,
    KB_FAILED,
    IndexJobStore,
)


async def fail_job(job_id: str, error: str) -> None:
    """Record a terminal failure on a job and its knowledge base.

    Called from the Celery task's `on_failure` hook once retries are exhausted.
    Opens its own short-lived session/resources.
    """
    from ingestion_worker.db import open_job_resources
    from ingestion_worker.cache import open_cache_invalidator

    async with open_cache_invalidator() as cache:
        async with open_job_resources() as (session, _repository):
            store = IndexJobStore(session)
            job = await store.get_job(job_id)
            failed = False
            if job is not None and job.status in (JOB_QUEUED, JOB_RUNNING):
                files_failed = await store.fail_job_files(job_id, error)
                failed = await store.mark_job_failed(
                    job_id, error, failed_files_added=files_failed
                )
                if failed:
                    await store.set_knowledge_base_state(
                        job.knowledge_base_id, KB_FAILED
                    )
            await session.commit()
            if failed and job is not None and cache is not None:
                await cache.invalidate_knowledge_base(
                    job.organization_id, job.knowledge_base_id, job_id=job.id
                )


async def fail_cleanup_job(cleanup_id: str, error: str) -> None:
    """Record a terminal failure on an API-initiated cleanup outbox row."""
    from ingestion_worker.cleanup_store import CleanupJobStore
    from ingestion_worker.db import open_job_resources

    async with open_job_resources() as (session, _repository):
        store = CleanupJobStore(session)
        await store.mark_failed(cleanup_id, error)
        await session.commit()


async def run_stage(fn, publish, *args) -> None:
    """Open the worker's DB resources and run one stage function.

    `fn` is one of `stages.py`'s Celery-free stage coroutines, called as
    `fn(session, publish, *args, cache=..., repository=..., storage=...)`.
    Provider/storage errors are classified into retryable vs terminal via
    `errors.classify_exception`, so Celery's `autoretry_for` policy applies.
    This is the Celery entrypoint each task in `tasks.py` awaits via
    `asyncio.run`.
    """
    from ingestion_worker.db import open_job_resources
    from ingestion_worker.errors import classify_exception

    from ingestion_worker.cache import open_cache_invalidator
    from ingestion_worker.storage import open_storage_service

    try:
        async with open_cache_invalidator() as cache:
            async with open_job_resources() as (session, repository):
                async with open_storage_service() as storage:
                    await fn(
                        session,
                        publish,
                        *args,
                        cache=cache,
                        repository=repository,
                        storage=storage,
                    )
    except Exception as exc:
        raise classify_exception(exc) from exc


__all__ = ["fail_job", "fail_cleanup_job", "run_stage"]
