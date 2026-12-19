"""Tests for the Celery app configuration and RabbitMQ topology."""

from ingestion_worker.celery_app import STAGES, app, build_task_queues
from ingestion_worker.dispatcher import DISPATCH_TASK_NAME
from ingestion_worker.tasks import (
    CONSTRUCT_GRAPH_TASK_NAME,
    EMBED_NODES_TASK_NAME,
    EXTRACT_ENTITIES_TASK_NAME,
    EXTRACT_ONTOLOGY_TASK_NAME,
    RUN_CLEANUP_JOB_TASK_NAME,
    UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME,
)


def test_acknowledgement_and_no_result_backend():
    assert app.conf.task_acks_late is True
    assert app.conf.task_reject_on_worker_lost is True
    assert app.conf.worker_prefetch_multiplier == 1
    assert app.conf.task_ignore_result is True
    assert app.conf.result_backend in (None, "")


def test_per_stage_queues_including_retry_and_dlq():
    names = {queue.name for queue in build_task_queues()}
    for stage in STAGES:
        assert f"q.{stage}" in names
        assert f"q.{stage}.retry" in names
        assert f"q.{stage}.dlq" in names


def test_each_stage_task_routes_to_its_own_queue():
    expected = {
        EXTRACT_ONTOLOGY_TASK_NAME: ("q.ontology", "ingestion.ontology"),
        EXTRACT_ENTITIES_TASK_NAME: ("q.entity", "ingestion.entity"),
        CONSTRUCT_GRAPH_TASK_NAME: ("q.graph", "ingestion.graph"),
        EMBED_NODES_TASK_NAME: ("q.embedding", "ingestion.embedding"),
        UNPUBLISH_KNOWLEDGE_BASE_TASK_NAME: ("q.graph", "ingestion.graph"),
        RUN_CLEANUP_JOB_TASK_NAME: ("q.graph", "ingestion.graph"),
    }
    for task_name, (queue, routing_key) in expected.items():
        route = app.conf.task_routes[task_name]
        assert route["queue"] == queue
        assert route["routing_key"] == routing_key


def test_beat_schedules_the_dispatcher():
    assert "dispatch-queued-jobs" in app.conf.beat_schedule
    schedule = app.conf.beat_schedule["dispatch-queued-jobs"]
    assert schedule["task"] == DISPATCH_TASK_NAME
    assert schedule["schedule"] > 0
