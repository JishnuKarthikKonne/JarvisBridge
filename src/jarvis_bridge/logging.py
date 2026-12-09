"""Structured JSONL logging with automatic secret redaction for JarvisBridge."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from jarvis_bridge.config import LoggingConfig, assert_path_allowed

REDACTED = "[REDACTED]"

SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "access_token",
    "refresh_token",
    "id_token",
    "client_secret",
    "api_key",
    "apikey",
    "authorization",
    "bearer",
    "password",
    "passwd",
    "secret",
    "token",
    "cookie",
    "set-cookie",
    "credential",
    "private_key",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), rf"\1{REDACTED}"),
    (re.compile(r"(?i)(Authorization\s*[:=]\s*)(?:Basic|Bearer|Token)\s+\S+"), rf"\1{REDACTED}"),
    (re.compile(r"\bya29\.[A-Za-z0-9\-_]{12,}\b"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}\b"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"), REDACTED),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"), REDACTED),
)

_STANDARD_LOG_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


def is_sensitive_key(key: str) -> bool:
    """Return True if a field key indicates a secret or credential."""
    lowered = key.strip().lower()
    return any(token in lowered for token in SENSITIVE_KEY_TOKENS)


def redact_string(value: str) -> str:
    """Scrub known credential/token patterns from free-form strings."""
    scrubbed = value
    for pattern, replacement in _SECRET_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


def redact_value(value: Any, *, key_hint: str | None = None) -> Any:
    """Recursively redact secrets in nested mappings, sequences, and strings."""
    if key_hint is not None and is_sensitive_key(key_hint):
        return REDACTED

    if isinstance(value, dict):
        return {
            str(k): redact_value(v, key_hint=str(k))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_string(value)
    if isinstance(value, (bytes, bytearray)):
        return REDACTED
    return value


class JsonlFormatter(logging.Formatter):
    """Formats LogRecord entries as single-line redacted JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_string(record.getMessage()),
        }

        for key, value in record.__dict__.items():
            if key in _STANDARD_LOG_ATTRS or key.startswith("_"):
                continue
            payload[key] = redact_value(value, key_hint=key)

        if record.exc_info:
            payload["exception"] = redact_string(self.formatException(record.exc_info))

        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(
    config: LoggingConfig,
    *,
    bridge_root: Path,
    logger_name: str = "jarvis_bridge",
) -> logging.Logger:
    """Configure a rotating JSONL logger strictly inside bridge_root."""
    log_path = config.log_file
    if not log_path.is_absolute():
        log_path = bridge_root / log_path

    safe_log_path = assert_path_allowed(
        log_path, bridge_root=bridge_root, require_within_bridge=True
    )
    safe_log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(logger_name)
    logger.setLevel(getattr(logging, config.level))
    logger.propagate = False

    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    handler = RotatingFileHandler(
        safe_log_path,
        maxBytes=config.max_bytes,
        backupCount=config.backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(JsonlFormatter())
    logger.addHandler(handler)
    return logger


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    **fields: Any,
) -> None:
    """Emit a structured JSONL event with automatic field redaction."""
    logger.log(level, event, extra={"event": event, **redact_value(fields)})
