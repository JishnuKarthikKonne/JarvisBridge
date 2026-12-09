"""Tests for JSONL structured logging and secret redaction."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from jarvis_bridge.config import LoggingConfig
from jarvis_bridge.logging import REDACTED, configure_logging, log_event, redact_string


def test_redact_string_scrubs_common_tokens() -> None:
    raw = "Authorization: Bearer super_secret_token_12345 and ya29.a0AfH6SM_very_secret_google_token"
    scrubbed = redact_string(raw)
    assert "super_secret_token_12345" not in scrubbed
    assert "ya29.a0AfH6SM_very_secret_google_token" not in scrubbed
    assert REDACTED in scrubbed


def test_jsonl_logger_writes_valid_jsonl_and_redacts_nested_secrets(tmp_path: Path) -> None:
    cfg = LoggingConfig(level="DEBUG", log_file=Path("logs/test.jsonl"))
    logger = configure_logging(cfg, bridge_root=tmp_path, logger_name="test_jarvis_bridge_logger")

    try:
        log_event(
            logger,
            logging.INFO,
            "oauth_attempt",
            request_id="req-42",
            access_token="secret-access-value",
            nested={
                "client_secret": "top-secret-client",
                "safe_field": "ok-value",
                "header": "Bearer abcdefghijklmnop",
            },
        )
    finally:
        for handler in list(logger.handlers):
            handler.flush()
            logger.removeHandler(handler)
            handler.close()

    log_file = tmp_path / "logs" / "test.jsonl"
    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "oauth_attempt"
    assert record["request_id"] == "req-42"
    assert record["access_token"] == REDACTED
    assert record["nested"]["client_secret"] == REDACTED
    assert record["nested"]["safe_field"] == "ok-value"
    assert "abcdefghijklmnop" not in record["nested"]["header"]
    assert REDACTED in record["nested"]["header"]
