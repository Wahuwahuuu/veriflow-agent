"""Prometheus metrics registry for VeriFlow Agent."""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

LLM_REQUESTS_TOTAL = Counter(
    "veriflow_llm_requests_total",
    "Total LLM API calls",
    ["model", "status", "fallback"],
)

LLM_TTFT_SECONDS = Histogram(
    "veriflow_llm_ttft_seconds",
    "Time to first token (TTFT) in seconds",
    ["model"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0),
)

LLM_TOKENS_TOTAL = Counter(
    "veriflow_llm_tokens_total",
    "Total LLM tokens consumed",
    ["model", "kind"],  # prompt | completion
)

SANDBOX_EXEC_SECONDS = Histogram(
    "veriflow_sandbox_exec_seconds",
    "Sandbox execution latency in seconds",
    ["backend", "outcome"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0),
)

SANDBOX_POOL_IDLE = Gauge(
    "veriflow_sandbox_pool_idle",
    "Number of idle warm containers currently available",
    ["backend"],
)

TASK_OUTCOMES_TOTAL = Counter(
    "veriflow_task_outcomes_total",
    "Completed tasks by final status and failure category",
    ["mode", "status", "failure_category"],
)

CIRCUIT_BREAKER_TRIPS_TOTAL = Counter(
    "veriflow_circuit_breaker_trips_total",
    "Number of times harness circuit breakers triggered",
    ["reason"],
)

CONTEXT_COMPRESSION_RATIO = Histogram(
    "veriflow_context_compression_ratio",
    "Compressed stderr length divided by raw stderr length (lower = better savings)",
    buckets=(0.05, 0.1, 0.2, 0.35, 0.5, 0.75, 1.0, 1.5, 2.0),
)


DIAGNOSTIC_CHARS_TOTAL = Counter(
    "veriflow_diagnostic_chars_total",
    "Captured, compact and wrapped diagnostic character counts on failed self-tests",
    ["stage"],
)
INJECTION_DETECTIONS_TOTAL = Counter(
    "veriflow_injection_detections_total",
    "Self-test outputs flagged as suspected prompt injection before truncation",
)
REPAIR_REQUESTS_TOTAL = Counter(
    "veriflow_repair_requests_total",
    "Completed repair requests by policy",
    ["strategy"],
)


def render_prometheus_metrics() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST
