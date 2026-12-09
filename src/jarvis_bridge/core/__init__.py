"""Jarvis Core autonomous personal AI layer integrated with JarvisBridge."""

from __future__ import annotations

from jarvis_bridge.core.audit import AuditEntry, AuditLogger
from jarvis_bridge.core.brief import BriefBullet, BriefWriter, SecondBrainNote, SecondBrainReader
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.embeddings import EmbeddingClient
from jarvis_bridge.core.kill_switch import KillStatus, KillSwitch
from jarvis_bridge.core.llm import LlmClient, LlmError, LlmResponse
from jarvis_bridge.core.loop import AgentLoop, GoalManager, GoalRecord
from jarvis_bridge.core.memory import MemoryKind, MemoryMatch, MemoryRecord, MemoryStore
from jarvis_bridge.core.scheduler import CoreScheduler
from jarvis_bridge.core.suggestions import NudgeDecision, SuggestionEngine
from jarvis_bridge.core.tools import ToolRegistry, ToolSpec
from jarvis_bridge.core.voice import VoiceEngine

__all__ = [
    "AgentLoop",
    "AuditEntry",
    "AuditLogger",
    "BriefBullet",
    "BriefWriter",
    "CoreDatabase",
    "CoreScheduler",
    "EmbeddingClient",
    "GoalManager",
    "GoalRecord",
    "KillStatus",
    "KillSwitch",
    "LlmClient",
    "LlmError",
    "LlmResponse",
    "MemoryKind",
    "MemoryMatch",
    "MemoryRecord",
    "MemoryStore",
    "NudgeDecision",
    "SecondBrainNote",
    "SecondBrainReader",
    "SuggestionEngine",
    "ToolRegistry",
    "ToolSpec",
    "VoiceEngine",
]
