"""Celery task wrappers for the ADR-0005 ingestion stage pipeline.

Thin, synchronous Celery tasks - the four ingestion stages plus the single
unpublish stage - around the async, Celery-free stage
functions in `stages.py`. Celery is synchronous, so each task bridges with
`asyncio.run`. Retry policy lives here: retryable failures use Celery's
exponential backoff with jitter; when retries are exhausted (or a
non-retryable error occurs) the task's `on_failure` hook records the terminal
failure on the job.
"""

import asyncio
import logging

from celery import Task

from ingestion_worker import stages
from ingestion_worker.celery_app import app
from ingestion_worker.config import load_worker_config
from ingestion_worker.errors import RetryableIngestionError
from ingestion_worker.jobs import fail_cleanup_job, fail_job, run_stage

logger = logging.getLogger(__name__)

EXTRACT_ONTOLOGY_TASK_NAME = "ingestion_worker.tasks.extract_ontology"
EXTRACT_ENTITIES_TASK_NAME = "ingestion_worker.tasks.extract_entities"
CONSTRUCT_GRAPH_TASK_NAME = "ingestion_worker.tasks.construct_graph"
EMBED_NODES_TASK_NAME = "ingestion_worker.tasks.embed_nodes"
UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME = "ingestion_worker.tasks.unpublish_knowledge_base"
RUN_CLEANUP_JOB_TASK_NAME = "ingestion_worker.tasks.run_cleanup_job"

MAX_RETRIES = 5


class IngestionTask(Task):
    """Task base that records a terminal failure on the job row."""

    acks_late = True

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        job_id = args[0] if args else None
        if not job_id:
            return
        try:
            asyncio.run(fail_job(str(job_id), str(exc)))
        except Exception:  # noqa: BLE001 - never mask the original failure
            logger.exception("could not record failure for job %s", job_id)


def _publish(task_name: str, args: list) -> None:
    app.send_task(task_name, args=args)


@app.task(
    bind=True,
    base=IngestionTask,
    name=EXTRACT_ONTOLOGY_TASK_NAME,
    autoretry_for=(RetryableIngestionError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=MAX_RETRIES,
)
def extract_ontology(self, job_id: str) -> None:
    """Ontology stage: fan out one `extract_entities` per file."""
    load_worker_config()
    asyncio.run(run_stage(stages.extract_ontology, _publish, job_id))


@app.task(
    bind=True,
    base=IngestionTask,
    name=EXTRACT_ENTITIES_TASK_NAME,
    autoretry_for=(RetryableIngestionError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=MAX_RETRIES,
)
def extract_entities(self, job_id: str, file_row_id: str) -> None:
    """Entity stage for one file, guarded fan-in into `construct_graph`."""
    load_worker_config()
    asyncio.run(run_stage(stages.extract_entities, _publish, job_id, file_row_id))


@app.task(
    bind=True,
    base=IngestionTask,
    name=CONSTRUCT_GRAPH_TASK_NAME,
    autoretry_for=(RetryableIngestionError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=MAX_RETRIES,
)
def construct_graph(self, job_id: str) -> None:
    """Graph-construction stage; merges pre-extracted nodes/edges and schema, then publishes embedding."""
    load_worker_config()
    asyncio.run(run_stage(stages.construct_graph, _publish, job_id))


@app.task(
    bind=True,
    base=IngestionTask,
    name=EMBED_NODES_TASK_NAME,
    autoretry_for=(RetryableIngestionError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=MAX_RETRIES,
)
def embed_nodes(self, job_id: str, batch_id: str) -> None:
    """Embedding stage; upserts node embeddings from pre-extracted nodes and completes the job."""
    load_worker_config()
    asyncio.run(run_stage(stages.embed_nodes, _publish, job_id, batch_id))


@app.task(
    bind=True,
    base=IngestionTask,
    name=UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME,
    autoretry_for=(RetryableIngestionError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=MAX_RETRIES,
)
def unpublish_knowledge_base(self, job_id: str) -> None:
    """Unpublish stage; removes the knowledge base's graph data and returns it to draft."""
    load_worker_config()
    asyncio.run(run_stage(stages.unpublish_knowledge_base, _publish, job_id))


class CleanupTask(Task):
    """Task base that records a terminal cleanup failure on the outbox row."""

    acks_late = True

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        cleanup_id = args[0] if args else None
        if not cleanup_id:
            return
        try:
            asyncio.run(fail_cleanup_job(str(cleanup_id), str(exc)))
        except Exception:  # noqa: BLE001 - never mask the original failure
            logger.exception("could not record cleanup failure for %s", cleanup_id)


@app.task(
    bind=True,
    base=CleanupTask,
    name=RUN_CLEANUP_JOB_TASK_NAME,
    autoretry_for=(RetryableIngestionError,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=MAX_RETRIES,
)
def run_cleanup_job(self, cleanup_id: str) -> None:
    """Cleanup stage for an API-deleted failed Knowledge Base or organization."""
    load_worker_config()
    asyncio.run(run_stage(stages.run_cleanup_job, _publish, cleanup_id))


__all__ = [
    "extract_ontology",
    "extract_entities",
    "construct_graph",
    "embed_nodes",
    "unpublish_knowledge_base",
    "run_cleanup_job",
    "IngestionTask",
    "CleanupTask",
    "EXTRACT_ONTOLOGY_TASK_NAME",
    "EXTRACT_ENTITIES_TASK_NAME",
    "CONSTRUCT_GRAPH_TASK_NAME",
    "EMBED_NODES_TASK_NAME",
    "UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME",
    "RUN_CLEANUP_JOB_TASK_NAME",
]
