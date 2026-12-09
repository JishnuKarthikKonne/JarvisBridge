"""Jarvis Core autonomous personal AI layer integrated with JarvisBridge."""

from __future__ import annotations

from jarvis_bridge.core.audit import AuditEntry, AuditLogger
from jarvis_bridge.core.brief import BriefBullet, BriefWriter, SecondBrainNote, SecondBrainReader
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.embeddings import EmbeddingClient
from jarvis_bridge.core.kill_switch import KillStatus, KillSwitch
from jarvis_bridge.core.memory import MemoryKind, MemoryMatch, MemoryRecord, MemoryStore

__all__ = [
    "AuditEntry",
    "AuditLogger",
    "BriefBullet",
    "BriefWriter",
    "CoreDatabase",
    "EmbeddingClient",
    "KillStatus",
    "KillSwitch",
    "MemoryKind",
    "MemoryMatch",
    "MemoryRecord",
    "MemoryStore",
    "SecondBrainNote",
    "SecondBrainReader",
]
