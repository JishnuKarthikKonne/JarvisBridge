"""P3 acceptance tests: APScheduler, proactive suggestions, rate-limit, quiet hours, and voice."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    CoreConfig,
    CoreLlmConfig,
    CoreSuggestionsConfig,
    CoreVoiceConfig,
    FilesConfig,
    GmailConfig,
    OutlookConfig,
    ScreenConfig,
    WhatsAppConfig,
)
from jarvis_bridge.core.voice import VoiceEngine
from jarvis_bridge.credentials import InMemoryCredentialStore


def _close_app_loggers(app) -> None:
    for handler in list(app.state.logger.handlers):
        app.state.logger.removeHandler(handler)
        handler.close()


def _make_cfg(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=True, transport="mock"),
        outlook=OutlookConfig(enabled=False),
        whatsapp=WhatsAppConfig(enabled=False),
        files=FilesConfig(enabled=False),
        screen=ScreenConfig(enabled=False),
        core=CoreConfig(
            extra_stop_files=[],
            auto_import_jarvis_memory=False,
            llm=CoreLlmConfig(ollama_base="http://127.0.0.1:59999", timeout_s=0.1, max_retries=0),
            suggestions=CoreSuggestionsConfig(
                threshold=0.75,
                min_gap_min=20,
                quiet_hours="22:00-07:00",
            ),
            voice=CoreVoiceConfig(provider="log_only", enabled=True),
        ),
    )


def test_scheduler_registers_jobs_and_vip_event_nudges_under_60s(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    spoken_msgs: list[str] = []
    fake_voice = VoiceEngine(
        config=CoreVoiceConfig(provider="auto", enabled=True),
        omnivoice_post=lambda _url, _txt: False,
        sapi_speak=lambda txt: (spoken_msgs.append(txt), True)[1],
    )
    app = create_app(
        cfg,
        credential_store=InMemoryCredentialStore(),
        voice_engine=fake_voice,
    )
    try:
        with TestClient(app) as client:
            jobs = app.state.scheduler.job_ids()
            assert set(jobs) == {
                "calendar_30m_check",
                "end_of_day_summary",
                "idle_check",
                "morning_brief",
                "vip_mail_poll",
            }
            assert cfg.core.scheduler_db_path.is_file()

            # Simulate VIP email during daytime (10:00 UTC) so quiet hours do not suppress
            daytime = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
            t0 = time.monotonic()
            res = app.state.scheduler.process_event(
                source="gmail",
                event_type="vip_email",
                payload={"from": "advisor@uni.edu", "subject": "URGENT: VLSI exam room change"},
                now=daytime,
            )
            elapsed = time.monotonic() - t0
            assert elapsed < 60.0
            assert res["interrupt"] is True
            assert res["score"] >= 0.75
            assert res["voice"]["spoken"] is True
            assert len(spoken_msgs) == 1

            nudges = client.get("/core/nudges").json()
            assert nudges["count"] == 1
            nid = nudges["nudges"][0]["id"]
            assert nudges["nudges"][0]["status"] == "spoken"

            dis = client.post(f"/core/nudges/{nid}/dismiss")
            assert dis.status_code == 200
            assert client.get("/core/nudges?status=dismissed").json()["count"] == 1
    finally:
        _close_app_loggers(app)


def test_rate_limit_dedupe_quiet_hours_and_long_build_suppression(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, credential_store=InMemoryCredentialStore(), enable_scheduler=False)
    try:
        with TestClient(app) as client:
            eng = app.state.suggestion_engine
            day_10 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
            night_23 = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)

            # Quiet hours suppresses interruption
            q_res = eng.evaluate_event(
                source="gmail",
                event_type="vip_email",
                payload={"from": "vip@x.com", "subject": "Urgent night note"},
                now=night_23,
            )
            assert q_res.interrupt is False
            assert q_res.suppressed == "quiet_hours"

            # Long build active suppresses interruption
            b_res = eng.evaluate_event(
                source="calendar",
                event_type="calendar_upcoming",
                payload={"title": "Standup", "minutes_until": 15},
                build_running=True,
                now=day_10,
            )
            assert b_res.interrupt is False
            assert b_res.suppressed == "long_build_active"

            # First daytime urgent event succeeds
            ok1 = eng.evaluate_event(
                source="gmail",
                event_type="vip_email",
                payload={"from": "dean@uni.edu", "subject": "Urgent scholarship"},
                now=day_10,
            )
            assert ok1.interrupt is True

            # Duplicate event suppressed
            dup = eng.evaluate_event(
                source="gmail",
                event_type="vip_email",
                payload={"from": "dean@uni.edu", "subject": "Urgent scholarship"},
                now=datetime(2026, 12, 10, 11, 0, tzinfo=UTC),
            )
            assert dup.interrupt is False
            assert dup.suppressed == "duplicate"

            # Different urgent event within 20 min suppressed by rate limit
            rate = eng.evaluate_event(
                source="calendar",
                event_type="calendar_upcoming",
                payload={"title": "Lab viva", "minutes_until": 20},
                now=datetime(2026, 12, 10, 10, 5, tzinfo=UTC),
            )
            assert rate.interrupt is False
            assert rate.suppressed == "rate_limited"

            # Speak endpoint works cleanly in log_only mode without claiming spoken=True
            sp = client.post("/core/speak", json={"text": "Hello sir"}).json()
            assert sp["spoken"] is False
            assert sp["provider"] == "log_only"
    finally:
        _close_app_loggers(app)


def test_voice_engine_fallback_never_lies_when_audio_unavailable() -> None:
    voice = VoiceEngine(
        config=CoreVoiceConfig(provider="auto", enabled=True),
        omnivoice_post=lambda _u, _t: False,
        sapi_speak=lambda _t: False,
    )
    res = voice.speak("Testing audio fallback")
    assert res["spoken"] is False
    assert res["provider"] == "log_only"
    assert res["reason"] == "all_tts_providers_unavailable"

    omni_voice = VoiceEngine(
        config=CoreVoiceConfig(provider="auto", enabled=True),
        omnivoice_post=lambda _u, _t: True,
        sapi_speak=lambda _t: False,
    )
    res2 = omni_voice.speak("OmniVoice active")
    assert res2["spoken"] is True
    assert res2["provider"] == "omnivoice"
