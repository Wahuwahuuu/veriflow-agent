"""Structured JSON logger with trace_id/run_id contextvars and automatic secret redaction."""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")
run_id_var: ContextVar[str] = ContextVar("run_id", default="-")
task_id_var: ContextVar[str] = ContextVar("task_id", default="-")

_SECRETS_TO_REDACT: list[str] = []


def register_redacted_secrets(secrets: list[str]) -> None:
    """Register secret values so they can never appear in structured logs."""
    _SECRETS_TO_REDACT.clear()
    _SECRETS_TO_REDACT.extend(s for s in secrets if len(s) >= 6)


def redact_text(text: str) -> str:
    out = text
    for secret in _SECRETS_TO_REDACT:
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    return out


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_text(record.getMessage()),
            "trace_id": trace_id_var.get(),
            "run_id": run_id_var.get(),
            "task_id": task_id_var.get(),
        }
        if record.exc_info:
            payload["exc"] = redact_text(self.formatException(record.exc_info))
        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            payload["fields"] = {
                k: redact_text(v) if isinstance(v, str) else v for k, v in extra_fields.items()
            }
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO", secrets: list[str] | None = None) -> None:
    if secrets:
        register_redacted_secrets(secrets)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("veriflow")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    root.propagate = False
