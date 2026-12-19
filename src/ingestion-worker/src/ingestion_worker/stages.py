"""ADR-0005 stages: stub extraction fan-out/in plus real graph/embedding writes.

Ontology extraction (``extract_ontology``) and per-file entity extraction
(``extract_entities``) remain stubs: the uploaded JSON already contains the
complete schema, nodes/entities and relationships, so those stages only advance
the ``index_file``/``index_job`` counters and preserve the fan-out/fan-in shape
for a future real extractor. They perform no storage reads and no parsing.

``construct_graph`` and ``embed_nodes`` consume the pre-extracted components
directly from each file's JSON in object storage (see
``ingestion_worker.ingestion.payload``): the temporary ``schema`` block builds
registry rows, ``nodes``/``relationships`` build the graph and node embeddings.
A single malformed file fails the whole job (partial-failure policy is still
ADR-0005 Q4); transient provider/storage errors are classified by
``jobs.run_stage`` into retries.

Celery-free, like `dispatcher.dispatch_queued_jobs`: each function takes a
`session` and an injected `publish(task_name, args)` callable, and commits
before publishing - the same convention, and the same documented reconciler
gap (a crash between commit and publish leaves state durable but the next
stage never enqueued). Each stage skips a missing job, one that isn't
`running` (already completed/failed/redelivered after terminal state), or one
of the other `kind`.

A `kind="unpublish"` job skips the ingestion DAG entirely: its single stage,
``unpublish_knowledge_base``, removes the knowledge base's graph data and
returns it to `draft`. `entry_task_name` maps a job's kind to its first task.
"""

import logging

from ingestion_worker.ingestion.payload import (
    UploadedKbFile,
    parse_uploaded_file,
    to_knowledge_base,
    to_node_embedding_records,
    to_schema_registry_records,
    validate_envelopes,
)
from ingestion_worker.job_store import (
    FILE_TERMINAL_STATUSES,
    JOB_KIND_PUBLISH,
    JOB_KIND_UNPUBLISH,
    JOB_RUNNING,
    KB_DRAFT,
    KB_PUBLISHED,
    IndexJobRow,
    IndexJobStore,
)

logger = logging.getLogger(__name__)

EXTRACT_ONTOLOGY_TASK_NAME = "ingestion_worker.tasks.extract_ontology"
EXTRACT_ENTITIES_TASK_NAME = "ingestion_worker.tasks.extract_entities"
CONSTRUCT_GRAPH_TASK_NAME = "ingestion_worker.tasks.construct_graph"
EMBED_NODES_TASK_NAME = "ingestion_worker.tasks.embed_nodes"
UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME = "ingestion_worker.tasks.unpublish_knowledge_base"
RUN_CLEANUP_JOB_TASK_NAME = "ingestion_worker.tasks.run_cleanup_job"

_ENTRY_TASK_NAMES = {
    JOB_KIND_PUBLISH: EXTRACT_ONTOLOGY_TASK_NAME,
    JOB_KIND_UNPUBLISH: UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME,
}


def entry_task_name(kind: str) -> str:
    """The first task of a job of `kind`, published by dispatcher/reconciler."""
    try:
        return _ENTRY_TASK_NAMES[kind]
    except KeyError:
        raise ValueError(f"unknown index job kind {kind!r}") from None


async def _running_job(
    store: IndexJobStore, job_id: str, kind: str, stage: str
) -> IndexJobRow | None:
    """Fetch a job for `stage`, or None when it's missing, not running or of another kind."""
    job = await store.get_job(job_id)
    if job is None or job.status != JOB_RUNNING or job.kind != kind:
        logger.info(
            "%s: job %s missing, not running or not a %s job; skipping",
            stage,
            job_id,
            kind,
        )
        return None
    return job


async def extract_ontology(
    session, publish, job_id: str, *, cache=None, repository=None, storage=None
) -> None:
    """Stub ontology stage: fan out one `extract_entities` per non-terminal file.

    Intentionally reads no file content: schema arrives pre-extracted in the
    upload and is consumed by `construct_graph`.
    """
    store = IndexJobStore(session)
    job = await _running_job(store, job_id, JOB_KIND_PUBLISH, "extract_ontology")
    if job is None:
        return

    from ingestion_worker.config import resolve_embedding_model_for_job

    # Fail before fanning out: later stages need the organization's model.
    await resolve_embedding_model_for_job(session, job)

    logger.info("extract_ontology stub running for job %s", job_id)

    files = await store.list_files(job_id)
    pending = [f for f in files if f.status not in FILE_TERMINAL_STATUSES]
    if not pending:
        # Nothing to fan out (empty job or all file rows already terminal):
        # advance the guarded fan-in so construct_graph still runs/recovers.
        claimed = await store.claim_graph_dispatch(job_id)
        await session.commit()
        if claimed:
            publish(CONSTRUCT_GRAPH_TASK_NAME, [job_id])
        return
    await session.commit()

    for file_row in pending:
        publish(EXTRACT_ENTITIES_TASK_NAME, [job_id, file_row.id])


async def extract_entities(
    session,
    publish,
    job_id: str,
    file_row_id: str,
    *,
    cache=None,
    repository=None,
    storage=None,
) -> None:
    """Stub entity stage for one file: complete it, then attempt the fan-in claim.

    Only counts this file toward the fan-in when `complete_file` reports it
    actually performed the `pending`/`extracting` -> `extracted` transition, so
    a redelivery of the same (job_id, file_row_id) can't double-count. The
    fan-in claim is always attempted regardless, since a previous crash could
    have incremented the counter without publishing `construct_graph`.

    Intentionally parses no entities: they arrive pre-extracted in the upload
    and are consumed by `construct_graph`/`embed_nodes`.
    """
    store = IndexJobStore(session)
    job = await _running_job(store, job_id, JOB_KIND_PUBLISH, "extract_entities")
    if job is None:
        return

    logger.info(
        "extract_entities stub running for job %s file %s", job_id, file_row_id
    )

    transitioned = await store.complete_file(file_row_id, job_id=job_id)
    if transitioned:
        await store.record_file_done(job_id)
    claimed = await store.claim_graph_dispatch(job_id)
    await session.commit()

    if transitioned and cache is not None:
        await cache.invalidate_job(
            job.organization_id, job.knowledge_base_id, job.id
        )

    if claimed:
        try:
            publish(CONSTRUCT_GRAPH_TASK_NAME, [job_id])
        except Exception:
            # The claim was committed before the broker publish; release it so
            # Celery's retry can re-claim and publish rather than stalling until
            # the reconciler's stale-job timeout.
            try:
                await store.clear_graph_dispatch(job_id)
                await session.commit()
            except Exception:  # noqa: BLE001 - preserve the publish failure
                try:
                    await session.rollback()
                except Exception:  # noqa: BLE001
                    pass
                logger.warning(
                    "could not release graph dispatch claim for job %s after publish failure",
                    job_id,
                    exc_info=True,
                )
            raise


async def _load_envelopes(store: IndexJobStore, storage, job: IndexJobRow) -> list[UploadedKbFile]:
    """Read and parse every file of a job from object storage.

    Raises:
        ValueError: On a missing `File` row, unreadable bytes, or malformed
            JSON. Permanent input failures; `run_stage` classifies them as
            non-retryable.
    """
    files = await store.list_files(job.id)
    envelopes: list[UploadedKbFile] = []
    for file_row in sorted(files, key=lambda row: row.id):
        key = await store.get_file_storage_key(file_row.file_id, job.organization_id)
        if key is None:
            raise ValueError(
                f"file {file_row.file_id!r} for job {job.id!r} has no stored object"
            )
        raw = await storage.read_bytes(key)
        envelopes.append(
            parse_uploaded_file(raw, allow_cross_file_references=True)
        )
    validate_envelopes(envelopes)
    return envelopes


async def construct_graph(
    session, publish, job_id: str, *, cache=None, repository=None, storage=None
) -> None:
    """Merge pre-extracted nodes/relationships and upsert the temp schema block."""
    from common.services.knowledge_base_service import KnowledgeBaseService

    from ingestion_worker.config import resolve_embedding_model_for_job
    from ingestion_worker.ingestion.graph import merge_knowledge_base
    from ingestion_worker.ingestion.writer import upsert_schema_registry

    store = IndexJobStore(session)
    job = await _running_job(store, job_id, JOB_KIND_PUBLISH, "construct_graph")
    if job is None:
        return
    if repository is None:
        raise ValueError("construct_graph requires a graph repository")
    if storage is None:
        raise ValueError("construct_graph requires object storage")

    logger.info("construct_graph running for job %s", job_id)
    try:
        model = await resolve_embedding_model_for_job(session, job)
        envelopes = await _load_envelopes(store, storage, job)

        kb_record = await store.read_knowledge_base(job.knowledge_base_id)
        kb_name = kb_record.name if kb_record is not None else job.knowledge_base_id

        # A failed earlier publish is editable and republishable; release any
        # previous claims/side-table rows first so removed nodes, edges, schema
        # labels or embeddings from that attempt cannot linger alongside the new
        # payload (the operation is idempotent and also tolerates a missing graph).
        service = KnowledgeBaseService(repository)
        await service.delete_knowledge_base(
            session,
            job.knowledge_base_id,
            job.graph_name,
            job.organization_id,
        )
        await service.create_graph(job.graph_name)
        knowledge_bases = []
        for envelope in envelopes:
            if envelope.id and envelope.id != job.knowledge_base_id:
                logger.warning(
                    "construct_graph job %s: file kb id %r overridden by job kb id %r",
                    job_id,
                    envelope.id,
                    job.knowledge_base_id,
                )
            knowledge_bases.append(
                to_knowledge_base(envelope, job.knowledge_base_id, kb_name)
            )
        # Merge every node before any relationship so an edge in one uploaded
        # file can reference a node declared in another regardless of file order,
        # and collapse duplicate node ids deterministically (first envelope wins
        # under the stable envelope order).
        nodes = []
        seen_node_ids: set[str] = set()
        for kb in knowledge_bases:
            for node in kb.nodes:
                if node.id is not None and node.id in seen_node_ids:
                    continue
                if node.id is not None:
                    seen_node_ids.add(node.id)
                nodes.append(node)
        relationships = [
            relationship for kb in knowledge_bases for relationship in kb.relationships
        ]
        if nodes or relationships:
            from common.schemas.knowledge_base import KnowledgeBase

            await merge_knowledge_base(
                repository,
                KnowledgeBase(
                    id=job.knowledge_base_id,
                    name=kb_name,
                    nodes=nodes,
                    relationships=relationships,
                ),
                job.graph_name,
            )

        schema_records = []
        for envelope in envelopes:
            schema_records.extend(
                to_schema_registry_records(
                    envelope, job.graph_name, job.organization_id, job.knowledge_base_id
                )
            )
        if schema_records:
            await upsert_schema_registry(session, schema_records, model=model)
        await session.commit()
    except Exception:
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001 - rollback is best-effort before re-raise
            logger.debug("construct_graph rollback failed for job %s", job_id, exc_info=True)
        raise

    publish(EMBED_NODES_TASK_NAME, [job_id, "0"])


async def embed_nodes(
    session, publish, job_id: str, batch_id: str, *, cache=None, repository=None, storage=None
) -> None:
    """Upsert node embeddings from pre-extracted nodes, then complete the job.

    Guarded by `mark_job_completed`'s own `running -> completed` transition, so
    a redelivered batch neither re-completes the job nor re-publishes the
    knowledge base's state.
    """
    from ingestion_worker.config import resolve_embedding_model_for_job
    from ingestion_worker.ingestion.writer import upsert_node_embeddings

    store = IndexJobStore(session)
    job = await _running_job(store, job_id, JOB_KIND_PUBLISH, "embed_nodes")
    if job is None:
        return
    if storage is None:
        raise ValueError("embed_nodes requires object storage")

    logger.info("embed_nodes running for job %s batch %s", job_id, batch_id)
    try:
        model = await resolve_embedding_model_for_job(session, job)
        envelopes = await _load_envelopes(store, storage, job)
        records = []
        for envelope in envelopes:
            records.extend(
                to_node_embedding_records(
                    envelope, job.graph_name, job.organization_id, job.knowledge_base_id
                )
            )
        if records:
            await upsert_node_embeddings(session, records, model=model)

        completed = await store.mark_job_completed(job_id)
        if completed:
            await store.set_knowledge_base_state(job.knowledge_base_id, KB_PUBLISHED)
        await session.commit()
    except Exception:
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001 - rollback is best-effort before re-raise
            logger.debug("embed_nodes rollback failed for job %s", job_id, exc_info=True)
        raise

    if completed and cache is not None:
        await cache.invalidate_knowledge_base(
            job.organization_id, job.knowledge_base_id, job_id=job.id
        )


async def unpublish_knowledge_base(
    session, publish, job_id: str, *, cache=None, repository=None, storage=None
) -> None:
    """Remove a knowledge base's nodes, relationships and embeddings, then complete the job.

    `KnowledgeBaseService.delete_knowledge_base` detach-deletes the nodes found
    through the knowledge base's `NodeEmbedding` rows (taking their edges with
    them), deletes those rows and prunes its schema registry claims. A
    redelivery re-reads whatever embedding rows remain, so replaying it after a
    partial failure is safe. The guarded `running -> completed` transition
    returns the knowledge base to `draft` exactly once.
    """
    from common.services.knowledge_base_service import KnowledgeBaseService

    store = IndexJobStore(session)
    job = await _running_job(store, job_id, JOB_KIND_UNPUBLISH, "unpublish_knowledge_base")
    if job is None:
        return
    if repository is None:
        raise ValueError("unpublish_knowledge_base requires a graph repository")

    logger.info("unpublish_knowledge_base running for job %s", job_id)
    try:
        await KnowledgeBaseService(repository).delete_knowledge_base(
            session, job.knowledge_base_id, job.graph_name, job.organization_id
        )
        completed = await store.mark_job_completed(job_id)
        if completed:
            await store.set_knowledge_base_state(job.knowledge_base_id, KB_DRAFT)
        await session.commit()
    except Exception:
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001 - rollback is best-effort before re-raise
            logger.debug(
                "unpublish_knowledge_base rollback failed for job %s", job_id, exc_info=True
            )
        raise

    if completed and cache is not None:
        await cache.invalidate_knowledge_base(
            job.organization_id, job.knowledge_base_id, job_id=job.id
        )


async def run_cleanup_job(
    session, publish, cleanup_id: str, *, cache=None, repository=None, storage=None
) -> None:
    """Process one API-initiated graph/side-table cleanup outbox row.

    The API rows are already deleted (the cleanup row is deliberately FK-free),
    so this releases a deleted Knowledge Base's graph claim or drops the whole
    organization graph, then clears the matching Python-owned side-table rows.
    """
    from common.services.knowledge_base_service import KnowledgeBaseService

    from ingestion_worker.cleanup_store import (
        CLEANUP_KIND_KNOWLEDGE_BASE,
        CLEANUP_KIND_ORGANIZATION,
        CLEANUP_RUNNING,
        CleanupJobStore,
    )

    store = CleanupJobStore(session)
    job = await store.get_job(cleanup_id)
    if job is None or job.status != CLEANUP_RUNNING:
        logger.info(
            "run_cleanup_job: cleanup %s missing or not running; skipping",
            cleanup_id,
        )
        return
    if repository is None:
        raise ValueError("run_cleanup_job requires a graph repository")

    logger.info(
        "run_cleanup_job running for cleanup %s kind %s graph %s",
        cleanup_id,
        job.kind,
        job.graph_name,
    )
    try:
        service = KnowledgeBaseService(repository)
        if job.kind == CLEANUP_KIND_KNOWLEDGE_BASE:
            if not job.knowledge_base_id:
                raise ValueError(
                    "knowledge_base cleanup job has no knowledge_base_id"
                )
            await service.delete_knowledge_base(
                session,
                job.knowledge_base_id,
                job.graph_name,
                job.organization_id,
            )
        elif job.kind == CLEANUP_KIND_ORGANIZATION:
            await service.delete_graph(
                session, job.graph_name, job.organization_id
            )
        else:
            raise ValueError(f"unknown cleanup job kind {job.kind!r}")
        await store.mark_completed(cleanup_id)
        await session.commit()
    except Exception:
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001 - rollback is best-effort before re-raise
            logger.debug(
                "run_cleanup_job rollback failed for cleanup %s",
                cleanup_id,
                exc_info=True,
            )
        raise


__all__ = [
    "extract_ontology",
    "extract_entities",
    "construct_graph",
    "embed_nodes",
    "unpublish_knowledge_base",
    "run_cleanup_job",
    "entry_task_name",
    "EXTRACT_ONTOLOGY_TASK_NAME",
    "EXTRACT_ENTITIES_TASK_NAME",
    "CONSTRUCT_GRAPH_TASK_NAME",
    "EMBED_NODES_TASK_NAME",
    "UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME",
    "RUN_CLEANUP_JOB_TASK_NAME",
]
