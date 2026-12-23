import time

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    start_http_server,
)

from app.config import settings

REGISTRY = CollectorRegistry()

_PROCESS_ROLE = "api"

WORKFLOW_RUNS = Counter(
    "scoring_engine_workflow_runs_total",
    "Workflow attempts by type and outcome.",
    ("workflow_type", "outcome", "process_role"),
    registry=REGISTRY,
)
WORKFLOW_DURATION = Histogram(
    "scoring_engine_workflow_duration_seconds",
    "Workflow execution duration.",
    ("workflow_type", "process_role"),
    registry=REGISTRY,
)
WORKFLOW_QUEUE_DEPTH = Gauge(
    "scoring_engine_workflow_queue_depth",
    "Current queued or running workflow count.",
    ("status", "process_role"),
    registry=REGISTRY,
)
PIPELINE_STAGE_RUNS = Counter(
    "scoring_engine_pipeline_stage_runs_total",
    "Pipeline stage outcomes.",
    ("stage", "outcome", "process_role"),
    registry=REGISTRY,
)
PIPELINE_STAGE_DURATION = Histogram(
    "scoring_engine_pipeline_stage_duration_seconds",
    "Pipeline stage duration.",
    ("stage", "process_role"),
    registry=REGISTRY,
)
SYNC_ROWS_CHANGED = Counter(
    "scoring_engine_sync_rows_changed_total",
    "Rows changed by incremental and initial synchronization.",
    ("entity", "process_role"),
    registry=REGISTRY,
)
SYNC_LAST_SUCCESS = Gauge(
    "scoring_engine_sync_last_success_timestamp_seconds",
    "Unix timestamp of the most recent successful sync.",
    ("entity", "process_role"),
    registry=REGISTRY,
)
SYNC_FRESHNESS_TARGET = Gauge(
    "scoring_engine_sync_freshness_target_seconds",
    "Configured target maximum sync age.",
    ("entity", "process_role"),
    registry=REGISTRY,
)
RULE_SCORE_BATCHES = Counter(
    "scoring_engine_rule_score_batches_total",
    "Persisted batches of deterministic rule scores.",
    ("process_role",),
    registry=REGISTRY,
)
RULE_SCORE_ROWS = Counter(
    "scoring_engine_rule_score_rows_total",
    "Deterministic rule scores persisted.",
    ("process_role",),
    registry=REGISTRY,
)
SCORING_JOBS = Counter(
    "scoring_engine_scoring_jobs_total",
    "Per-job scoring pipeline outcomes.",
    ("outcome", "process_role"),
    registry=REGISTRY,
)
SCORING_JOB_DURATION = Histogram(
    "scoring_engine_scoring_job_duration_seconds",
    "Per-job scoring pipeline duration.",
    ("process_role",),
    registry=REGISTRY,
)
CACHE_INVALIDATIONS = Counter(
    "scoring_engine_cache_invalidations_total",
    "Ranking cache invalidation attempts.",
    ("outcome", "process_role"),
    registry=REGISTRY,
)
EMBEDDING_CACHE_EVENTS = Counter(
    "scoring_engine_embedding_cache_events_total",
    "Embedding cache hits, misses, and evictions.",
    ("outcome", "process_role"),
    registry=REGISTRY,
)
EMBEDDING_CACHE_ENTRIES = Gauge(
    "scoring_engine_embedding_cache_entries",
    "Current number of entries in the embedding cache.",
    ("process_role",),
    registry=REGISTRY,
)

WORKFLOW_QUEUE_WAIT = Histogram(
    "scoring_engine_workflow_queue_wait_seconds",
    "Time from enqueue to first claim by a worker.",
    ("workflow_type", "process_role"),
    registry=REGISTRY,
)
SCORE_ROWS_INVALIDATED = Counter(
    "scoring_engine_score_rows_invalidated_total",
    "Score rows reset by source or processing changes.",
    ("process_role",),
    registry=REGISTRY,
)
RANKING_QUERY_DURATION = Histogram(
    "scoring_engine_ranking_query_duration_seconds",
    "Ranked-candidate count plus page query duration (cache misses only).",
    ("process_role",),
    registry=REGISTRY,
)

def set_process_role(role: str) -> None:
    global _PROCESS_ROLE
    _PROCESS_ROLE = role


def record_workflow(workflow_type: str, outcome: str, duration_seconds: float) -> None:
    WORKFLOW_RUNS.labels(workflow_type, outcome, _PROCESS_ROLE).inc()
    WORKFLOW_DURATION.labels(workflow_type, _PROCESS_ROLE).observe(duration_seconds)


def set_queue_depth(status: str, depth: int) -> None:
    WORKFLOW_QUEUE_DEPTH.labels(status, _PROCESS_ROLE).set(depth)


def record_pipeline_stage(stage: str, outcome: str, duration_seconds: float) -> None:
    PIPELINE_STAGE_RUNS.labels(stage, outcome, _PROCESS_ROLE).inc()
    PIPELINE_STAGE_DURATION.labels(stage, _PROCESS_ROLE).observe(duration_seconds)


def record_sync(entity: str, rows_changed: int) -> None:
    SYNC_ROWS_CHANGED.labels(entity, _PROCESS_ROLE).inc(rows_changed)
    SYNC_LAST_SUCCESS.labels(entity, _PROCESS_ROLE).set(time.time())
    SYNC_FRESHNESS_TARGET.labels(entity, _PROCESS_ROLE).set(
        settings.SYNC_FRESHNESS_TARGET_MINUTES * 60
    )


def record_rule_score_batch(rows: int) -> None:
    RULE_SCORE_BATCHES.labels(_PROCESS_ROLE).inc()
    RULE_SCORE_ROWS.labels(_PROCESS_ROLE).inc(rows)


def record_scoring_job(outcome: str, duration_seconds: float) -> None:
    SCORING_JOBS.labels(outcome, _PROCESS_ROLE).inc()
    SCORING_JOB_DURATION.labels(_PROCESS_ROLE).observe(duration_seconds)


def record_cache_invalidation(succeeded: bool) -> None:
    outcome = "success" if succeeded else "failure"
    CACHE_INVALIDATIONS.labels(outcome, _PROCESS_ROLE).inc()


def record_embedding_cache_event(outcome: str) -> None:
    EMBEDDING_CACHE_EVENTS.labels(outcome, _PROCESS_ROLE).inc()


def record_embedding_cache_size(entries: int) -> None:
    EMBEDDING_CACHE_ENTRIES.labels(_PROCESS_ROLE).set(entries)

def record_queue_wait(workflow_type: str, wait_seconds: float) -> None:
    WORKFLOW_QUEUE_WAIT.labels(workflow_type, _PROCESS_ROLE).observe(wait_seconds)


def record_score_invalidation(rows: int) -> None:
    if rows > 0:
        SCORE_ROWS_INVALIDATED.labels(_PROCESS_ROLE).inc(rows)


def record_ranking_query(duration_seconds: float) -> None:
    RANKING_QUERY_DURATION.labels(_PROCESS_ROLE).observe(duration_seconds)

def metrics_payload() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def start_worker_metrics_server():
    return start_http_server(
        settings.WORKER_METRICS_PORT,
        addr=settings.WORKER_METRICS_HOST,
        registry=REGISTRY,
    )


def stop_metrics_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
