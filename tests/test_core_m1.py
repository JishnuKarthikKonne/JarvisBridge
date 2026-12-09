"""P1 acceptance tests: MemoryStore, embeddings fallback, Second Brain, and 5-bullet /brief."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from jarvis_bridge.app import create_app
from jarvis_bridge.config import (
    BridgeConfig,
    CoreConfig,
    CoreLlmConfig,
    FilesConfig,
    GmailConfig,
    OutlookConfig,
    ScreenConfig,
    WhatsAppConfig,
)
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.embeddings import EmbeddingClient, cosine_similarity
from jarvis_bridge.core.memory import MemoryStore
from jarvis_bridge.credentials import InMemoryCredentialStore


def _close_app_loggers(app) -> None:
    for handler in list(app.state.logger.handlers):
        app.state.logger.removeHandler(handler)
        handler.close()


def test_embedding_fallback_when_ollama_unreachable() -> None:
    client = EmbeddingClient(ollama_base="http://127.0.0.1:59999", timeout_s=0.2)
    v1 = client.embed("VLSI testing unit 1 scan chain")
    v2 = client.embed("VLSI unit 1 scan chain fault simulation")
    v3 = client.embed("grocery shopping bananas milk")
    assert client.last_backend == "bow_fallback"
    assert client.ollama_online is False
    assert len(v1) == 128
    assert cosine_similarity(v1, v2) > cosine_similarity(v1, v3)


def test_memory_roundtrip_dedupe_and_jarvis_readonly_import(tmp_path: Path) -> None:
    jarvis_dir = tmp_path / "jarvis_readonly"
    jarvis_dir.mkdir(parents=True)
    mem_json = jarvis_dir / "memory.json"
    original_payload = {
        "version": 1,
        "facts": [
            {"id": "f1", "text": "Jishn is preparing for a test on VLSI Testing Unit 1."},
            {"id": "f2", "text": "Jishn prefers step by step explanations."},
        ],
    }
    mem_json.write_text(json.dumps(original_payload), encoding="utf-8")
    before_mtime = mem_json.stat().st_mtime_ns
    before_bytes = mem_json.read_bytes()

    db = CoreDatabase(tmp_path / "data" / "core.db")
    db.initialize()
    store = MemoryStore(
        db=db,
        embedder=EmbeddingClient(allow_ollama=False),
    )

    stats1 = store.import_jarvis_memory_json(jarvis_dir)
    assert stats1 == {"found": 2, "imported": 2, "deduped": 0}
    stats2 = store.import_jarvis_memory_json(jarvis_dir)
    assert stats2 == {"found": 2, "imported": 0, "deduped": 2}
    # Assert Jarvis memory.json was NEVER modified.
    assert mem_json.stat().st_mtime_ns == before_mtime
    assert mem_json.read_bytes() == before_bytes
    assert list(jarvis_dir.iterdir()) == [mem_json]

    # Dedupe on normalized whitespace + casing.
    r1 = store.add("  Finish   VLSI slides  ", kind="lesson", importance=0.6)
    r2 = store.add("finish vlsi slides", kind="lesson", importance=0.9)
    assert r1.deduped is False
    assert r2.deduped is True
    assert r2.id == r1.id
    assert r2.importance == 0.9

    recalled = store.recall("VLSI Testing Unit 1", k=2)
    assert len(recalled) >= 1
    assert "VLSI" in recalled[0].record.text

    assert store.forget(r1.id) is True
    assert store.forget(r1.id) is False


def test_brief_endpoints_and_memory_api_with_five_sourced_bullets(tmp_path: Path) -> None:
    brain_dir = tmp_path / "jishn_os"
    (brain_dir / "_context").mkdir(parents=True)
    (brain_dir / "_research").mkdir(parents=True)
    (brain_dir / "projects").mkdir(parents=True)
    note_file = brain_dir / "_context" / "vlsi-notes.md"
    note_file.write_text("# VLSI Unit 1\nFault models and ATPG basics.\n", encoding="utf-8")

    jarvis_dir = tmp_path / "jarvis_ro"
    jarvis_dir.mkdir(parents=True)
    (jarvis_dir / "memory.json").write_text(
        json.dumps({"facts": [{"text": "Jishn uses a second monitor."}]}),
        encoding="utf-8",
    )

    cfg = BridgeConfig(
        bridge_root=tmp_path,
        gmail=GmailConfig(enabled=True, transport="mock"),
        outlook=OutlookConfig(enabled=False),
        whatsapp=WhatsAppConfig(enabled=False),
        files=FilesConfig(enabled=False),
        screen=ScreenConfig(enabled=False),
        core=CoreConfig(
            extra_stop_files=[],
            second_brain_root=brain_dir,
            jarvis_data_dir=jarvis_dir,
            mirror_brief_to_second_brain=False,
            llm=CoreLlmConfig(ollama_base="http://127.0.0.1:59999", timeout_s=0.2),
        ),
    )
    app = create_app(cfg, credential_store=InMemoryCredentialStore())

    try:
        with TestClient(app) as client:
            # Memory endpoints
            rem = client.post(
                "/core/remember",
                json={"text": "Prefer concise morning briefs.", "kind": "preference", "importance": 0.8},
            )
            assert rem.status_code == 200
            assert rem.json()["kind"] == "preference"

            listed = client.get("/core/memory")
            assert listed.status_code == 200
            assert listed.json()["count"] >= 2  # 1 imported + 1 remembered

            rec = client.post("/core/recall", json={"query": "morning briefs", "k": 3})
            assert rec.status_code == 200
            assert rec.json()["count"] >= 1
            assert "morning briefs" in rec.json()["matches"][0]["text"]

            # Seed an open task directly to verify SQLite task bullet
            with app.state.core_db.connect() as conn:
                conn.execute(
                    "INSERT INTO tasks (id, goal_id, title, status, attempt, created_at, updated_at) "
                    "VALUES ('t1', NULL, 'Revise ATPG notes', 'pending', 0, '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')"
                )

            brief_json = client.get("/brief")
            assert brief_json.status_code == 200
            payload = brief_json.json()
            assert len(payload["bullets"]) == 5
            categories = [b["category"] for b in payload["bullets"]]
            assert categories == ["calendar", "urgent_mail", "tasks", "opportunity", "question"]
            for bullet in payload["bullets"]:
                assert bullet["source"]
                assert bullet["text"]
            assert payload["bullets"][0]["available"] is False  # Calendar unavailable, not invented
            assert payload["bullets"][1]["available"] is True   # Mock Gmail used
            assert "gmail:inbox" in payload["bullets"][1]["source"]
            assert "Revise ATPG notes" in payload["bullets"][2]["text"]
            assert Path(payload["path"]).is_file()
            assert payload["mirrored_path"] is None
            # Second Brain was not written when mirror_brief_to_second_brain=False
            assert [p.name for p in (brain_dir / "_context").iterdir()] == ["vlsi-notes.md"]

            brief_md = client.get("/brief?format=markdown")
            assert brief_md.status_code == 200
            assert "# Jarvis Morning Brief" in brief_md.text

            # Verify mirroring works only when explicitly enabled
            app.state.brief_writer.mirror_to_second_brain = True
            mirrored = client.get("/brief").json()
            assert mirrored["mirrored_path"] is not None
            assert Path(mirrored["mirrored_path"]).is_file()
    finally:
        _close_app_loggers(app)
