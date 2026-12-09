"""SQLite memory store with cosine recall, dedupe, and read-only Jarvis import."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.embeddings import (
    EmbeddingClient,
    cosine_similarity,
    pack_vector,
    unpack_vector,
)

MemoryKind = Literal["fact", "episodic", "lesson", "preference"]
VALID_MEMORY_KINDS: frozenset[str] = frozenset({"fact", "episodic", "lesson", "preference"})
_WS_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def normalize_memory_text(text: str) -> str:
    """Normalize text for deterministic deduplication."""
    return _WS_RE.sub(" ", text.strip()).lower()


def compute_text_hash(kind: str, text: str) -> str:
    """Compute SHA-256 dedupe hash over memory kind + normalized text."""
    canonical = f"{kind.strip().lower()}::{normalize_memory_text(text)}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MemoryRecord:
    """Persisted memory entry."""

    id: str
    kind: str
    text: str
    source: str
    importance: float
    created_at: str
    last_used_at: str
    deduped: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "text": self.text,
            "source": self.source,
            "importance": self.importance,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "deduped": self.deduped,
        }


@dataclass(frozen=True)
class MemoryMatch:
    """Ranked memory recall result."""

    record: MemoryRecord
    score: float
    similarity: float

    def to_dict(self) -> dict[str, Any]:
        data = self.record.to_dict()
        data["score"] = round(self.score, 4)
        data["similarity"] = round(self.similarity, 4)
        return data


class MemoryStore:
    """Manages persistent memories in SQLite with vector + importance + recency ranking."""

    def __init__(
        self,
        *,
        db: CoreDatabase,
        embedder: EmbeddingClient | None = None,
    ) -> None:
        self.db = db
        self.embedder = embedder or EmbeddingClient()

    def add(
        self,
        text: str,
        *,
        kind: MemoryKind = "fact",
        source: str = "core",
        importance: float = 0.5,
    ) -> MemoryRecord:
        """Store a memory or deduplicate against an existing normalized hash."""
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Memory text cannot be empty.")
        if kind not in VALID_MEMORY_KINDS:
            raise ValueError(f"Unsupported memory kind: {kind}")
        clamped_imp = max(0.0, min(1.0, float(importance)))
        text_hash = compute_text_hash(kind, cleaned)
        now = datetime.now(tz=UTC).isoformat()

        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT id, kind, text, source, importance, created_at, last_used_at "
                "FROM memories WHERE text_hash = ? LIMIT 1",
                (text_hash,),
            ).fetchone()
            if existing is not None:
                new_imp = max(float(existing["importance"]), clamped_imp)
                conn.execute(
                    "UPDATE memories SET last_used_at = ?, importance = ? WHERE id = ?",
                    (now, new_imp, existing["id"]),
                )
                return MemoryRecord(
                    id=str(existing["id"]),
                    kind=str(existing["kind"]),
                    text=str(existing["text"]),
                    source=str(existing["source"]),
                    importance=new_imp,
                    created_at=str(existing["created_at"]),
                    last_used_at=now,
                    deduped=True,
                )

            vec = self.embedder.embed(cleaned)
            blob = pack_vector(vec)
            mem_id = f"mem-{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO memories "
                "(id, kind, text, text_hash, embedding, source, importance, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (mem_id, kind, cleaned, text_hash, blob, source.strip() or "core", clamped_imp, now, now),
            )
            return MemoryRecord(
                id=mem_id,
                kind=kind,
                text=cleaned,
                source=source.strip() or "core",
                importance=clamped_imp,
                created_at=now,
                last_used_at=now,
                deduped=False,
            )

    def recall(
        self,
        query: str,
        *,
        k: int = 5,
        kind: MemoryKind | None = None,
    ) -> list[MemoryMatch]:
        """Retrieve top-k memories ranked by cosine similarity, importance, and recency."""
        cleaned = query.strip()
        if not cleaned:
            return []
        limit = max(1, min(int(k), 50))
        q_vec = self.embedder.embed(cleaned)
        q_tokens = set(_TOKEN_RE.findall(cleaned.lower()))
        now_dt = datetime.now(tz=UTC)

        with self.db.connect() as conn:
            if kind is not None:
                if kind not in VALID_MEMORY_KINDS:
                    raise ValueError(f"Unsupported memory kind: {kind}")
                rows = conn.execute(
                    "SELECT id, kind, text, embedding, source, importance, created_at, last_used_at "
                    "FROM memories WHERE kind = ?",
                    (kind,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, kind, text, embedding, source, importance, created_at, last_used_at "
                    "FROM memories"
                ).fetchall()

        scored: list[MemoryMatch] = []
        for row in rows:
            m_vec = unpack_vector(row["embedding"])
            sim = cosine_similarity(q_vec, m_vec)
            if q_tokens:
                m_tokens = set(_TOKEN_RE.findall(str(row["text"]).lower()))
                overlap = len(q_tokens & m_tokens) / max(1, len(q_tokens))
            else:
                overlap = 0.0
            try:
                used_dt = datetime.fromisoformat(str(row["last_used_at"]))
                if used_dt.tzinfo is None:
                    used_dt = used_dt.replace(tzinfo=UTC)
                age_hours = max(0.0, (now_dt - used_dt).total_seconds() / 3600.0)
            except ValueError:
                age_hours = 24.0
            recency = math.exp(-age_hours / 168.0)  # 7-day half-life scale
            importance = float(row["importance"])
            combined = 0.55 * max(0.0, sim) + 0.15 * overlap + 0.15 * importance + 0.15 * recency
            rec = MemoryRecord(
                id=str(row["id"]),
                kind=str(row["kind"]),
                text=str(row["text"]),
                source=str(row["source"]),
                importance=importance,
                created_at=str(row["created_at"]),
                last_used_at=str(row["last_used_at"]),
            )
            scored.append(MemoryMatch(record=rec, score=combined, similarity=sim))

        scored.sort(key=lambda m: m.score, reverse=True)
        top = scored[:limit]
        if top:
            now_iso = now_dt.isoformat()
            with self.db.connect() as conn:
                for match in top:
                    conn.execute(
                        "UPDATE memories SET last_used_at = ? WHERE id = ?",
                        (now_iso, match.record.id),
                    )
        return top

    def list(
        self,
        *,
        kind: MemoryKind | None = None,
        limit: int = 50,
    ) -> list[MemoryRecord]:
        """List stored memories ordered by recency and importance."""
        capped = max(1, min(int(limit), 200))
        with self.db.connect() as conn:
            if kind is not None:
                if kind not in VALID_MEMORY_KINDS:
                    raise ValueError(f"Unsupported memory kind: {kind}")
                rows = conn.execute(
                    "SELECT id, kind, text, source, importance, created_at, last_used_at "
                    "FROM memories WHERE kind = ? ORDER BY last_used_at DESC LIMIT ?",
                    (kind, capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, kind, text, source, importance, created_at, last_used_at "
                    "FROM memories ORDER BY last_used_at DESC LIMIT ?",
                    (capped,),
                ).fetchall()
        return [
            MemoryRecord(
                id=str(r["id"]),
                kind=str(r["kind"]),
                text=str(r["text"]),
                source=str(r["source"]),
                importance=float(r["importance"]),
                created_at=str(r["created_at"]),
                last_used_at=str(r["last_used_at"]),
            )
            for r in rows
        ]

    def forget(self, memory_id: str) -> bool:
        """Delete a memory by ID; returns True if deleted."""
        cleaned = memory_id.strip()
        if not cleaned:
            return False
        with self.db.connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (cleaned,))
            return cur.rowcount > 0

    def import_jarvis_memory_json(self, jarvis_data_dir: Path) -> dict[str, int]:
        """Read-only idempotent import of facts from C:\\Users\\jishn\\Jarvis\\Data\\memory.json."""
        memory_file = Path(jarvis_data_dir) / "memory.json"
        if not memory_file.is_file():
            return {"found": 0, "imported": 0, "deduped": 0}
        try:
            raw = json.loads(memory_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"found": 0, "imported": 0, "deduped": 0}

        facts = raw.get("facts", []) if isinstance(raw, dict) else []
        imported = 0
        deduped = 0
        for item in facts:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                text = item["text"].strip()
                if not text:
                    continue
                rec = self.add(
                    text,
                    kind="fact",
                    source="jarvis_memory",
                    importance=0.7,
                )
                if rec.deduped:
                    deduped += 1
                else:
                    imported += 1
        return {"found": len(facts), "imported": imported, "deduped": deduped}
