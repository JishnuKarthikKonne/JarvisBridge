"""Second Brain reader and 5-bullet grounded Morning Brief writer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis_bridge.adapters.gmail import GmailAdapter
from jarvis_bridge.adapters.outlook import OutlookAdapter
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.memory import MemoryStore

_ALLOWED_SUBFOLDERS: tuple[str, ...] = ("_context", "_research", "projects")
_READABLE_EXTS: frozenset[str] = frozenset({".md", ".txt"})


@dataclass(frozen=True)
class SecondBrainNote:
    """Summary of a single note inside jishn OS."""

    folder: str
    name: str
    relative_path: str
    modified_at: str
    excerpt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "folder": self.folder,
            "name": self.name,
            "relative_path": self.relative_path,
            "modified_at": self.modified_at,
            "excerpt": self.excerpt,
        }


class SecondBrainReader:
    """Strictly read-only scanner over _context, _research, and projects in jishn OS."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def scan(self, *, max_notes: int = 15) -> list[SecondBrainNote]:
        """Return recent readable notes across allowed Second Brain subfolders."""
        if not self.root.is_dir():
            return []

        collected: list[tuple[float, SecondBrainNote]] = []
        for sub in _ALLOWED_SUBFOLDERS:
            folder_path = self.root / sub
            if not folder_path.is_dir():
                continue
            for item in folder_path.rglob("*"):
                if not item.is_file() or item.suffix.lower() not in _READABLE_EXTS:
                    continue
                try:
                    stat = item.stat()
                    text = item.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                excerpt = " | ".join(lines[:3])[:220] if lines else "(empty note)"
                rel = str(item.relative_to(self.root)).replace("\\", "/")
                mod = datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat()
                collected.append(
                    (
                        stat.st_mtime,
                        SecondBrainNote(
                            folder=sub,
                            name=item.name,
                            relative_path=rel,
                            modified_at=mod,
                            excerpt=excerpt,
                        ),
                    )
                )

        collected.sort(key=lambda pair: pair[0], reverse=True)
        return [note for _, note in collected[: max(1, max_notes)]]


@dataclass(frozen=True)
class BriefBullet:
    """One grounded Morning Brief bullet citing its exact source."""

    category: str
    text: str
    source: str
    available: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "text": self.text,
            "source": self.source,
            "available": self.available,
        }


class BriefWriter:
    """Produces a 5-bullet grounded morning brief and writes brief-YYYY-MM-DD.md."""

    def __init__(
        self,
        *,
        db: CoreDatabase,
        memory_store: MemoryStore,
        second_brain: SecondBrainReader,
        brief_dir: Path,
        mirror_to_second_brain: bool = False,
        gmail_adapter: GmailAdapter | None = None,
        outlook_adapter: OutlookAdapter | None = None,
        calendar_provider: Any | None = None,
    ) -> None:
        self.db = db
        self.memory_store = memory_store
        self.second_brain = second_brain
        self.brief_dir = Path(brief_dir)
        self.mirror_to_second_brain = mirror_to_second_brain
        self.gmail_adapter = gmail_adapter
        self.outlook_adapter = outlook_adapter
        self.calendar_provider = calendar_provider

    def _bullet_calendar(self) -> BriefBullet:
        if self.calendar_provider is None:
            return BriefBullet(
                category="calendar",
                text="Calendar unavailable (no calendar adapter configured).",
                source="calendar:unavailable",
                available=False,
            )
        try:
            events = self.calendar_provider.list_today()
            if not events:
                return BriefBullet(
                    category="calendar",
                    text="No calendar events scheduled for today.",
                    source="calendar:today",
                    available=True,
                )
            summary = "; ".join(
                f"{e.get('time', '?')} {e.get('title', 'Untitled')}" for e in events[:3]
            )
            return BriefBullet(
                category="calendar",
                text=f"Today's calendar ({len(events)}): {summary}",
                source="calendar:today",
                available=True,
            )
        except Exception as exc:  # noqa: BLE001
            return BriefBullet(
                category="calendar",
                text=f"Calendar unavailable ({exc}).",
                source="calendar:error",
                available=False,
            )

    def _bullet_mail(self) -> BriefBullet:
        if self.gmail_adapter is not None:
            health = self.gmail_adapter.health_check()
            if health.ok and (not self.gmail_adapter.transport.is_live or health.configured):
                try:
                    res = self.gmail_adapter.list_messages(max_results=5)
                    msgs = res.get("messages", [])
                    if not msgs:
                        return BriefBullet(
                            category="urgent_mail",
                            text="No urgent unread Gmail messages in inbox.",
                            source="gmail:inbox",
                            available=True,
                        )
                    top = msgs[0]
                    sender = top.get("from", "unknown")
                    subject = top.get("subject", "(no subject)")
                    return BriefBullet(
                        category="urgent_mail",
                        text=f"{len(msgs)} inbox message(s); top from {sender}: '{subject}'.",
                        source="gmail:inbox",
                        available=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    return BriefBullet(
                        category="urgent_mail",
                        text=f"Mail unavailable ({exc}).",
                        source="gmail:error",
                        available=False,
                    )
        if self.outlook_adapter is not None:
            health = self.outlook_adapter.health_check()
            if health.ok and health.configured:
                try:
                    res = self.outlook_adapter.list_messages(max_results=5)
                    msgs = res.get("messages", [])
                    if not msgs:
                        return BriefBullet(
                            category="urgent_mail",
                            text="No urgent Outlook messages in inbox.",
                            source="outlook:inbox",
                            available=True,
                        )
                    top = msgs[0]
                    return BriefBullet(
                        category="urgent_mail",
                        text=(
                            f"{len(msgs)} Outlook message(s); top from "
                            f"{top.get('from', 'unknown')}: '{top.get('subject', '(no subject)')}'."
                        ),
                        source="outlook:inbox",
                        available=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    return BriefBullet(
                        category="urgent_mail",
                        text=f"Mail unavailable ({exc}).",
                        source="outlook:error",
                        available=False,
                    )

        return BriefBullet(
            category="urgent_mail",
            text="Mail unavailable (no authenticated Gmail/Outlook adapter active).",
            source="mail:unavailable",
            available=False,
        )

    def _bullet_tasks(self) -> BriefBullet:
        with self.db.connect() as conn:
            tasks = conn.execute(
                "SELECT id, title, status FROM tasks WHERE status != 'done' "
                "ORDER BY updated_at DESC LIMIT 5"
            ).fetchall()
            goals = conn.execute(
                "SELECT id, title, due, priority FROM goals WHERE status = 'active' "
                "ORDER BY priority ASC, created_at ASC LIMIT 3"
            ).fetchall()
        if not tasks and not goals:
            return BriefBullet(
                category="tasks",
                text="No open tasks or active goals recorded yet.",
                source="sqlite:tasks+goals",
                available=True,
            )
        parts: list[str] = []
        if tasks:
            parts.append(
                f"{len(tasks)} open task(s): " + ", ".join(str(t["title"]) for t in tasks[:2])
            )
        if goals:
            parts.append(
                f"{len(goals)} active goal(s): " + ", ".join(str(g["title"]) for g in goals[:2])
            )
        return BriefBullet(
            category="tasks",
            text="; ".join(parts) + ".",
            source="sqlite:tasks+goals",
            available=True,
        )

    def _bullet_opportunity(self, notes: list[SecondBrainNote]) -> BriefBullet:
        if notes:
            top = notes[0]
            return BriefBullet(
                category="opportunity",
                text=(
                    f"Recent Second Brain focus in '{top.relative_path}': {top.excerpt}"
                ),
                source=f"second_brain:{top.relative_path}",
                available=True,
            )
        facts = self.memory_store.list(kind="fact", limit=3)
        if facts:
            top_fact = facts[0]
            return BriefBullet(
                category="opportunity",
                text=f"Follow up on remembered context: {top_fact.text}",
                source=f"memories:{top_fact.source}",
                available=True,
            )
        return BriefBullet(
            category="opportunity",
            text="Opportunity unavailable (no Second Brain notes or facts indexed).",
            source="opportunity:unavailable",
            available=False,
        )

    def _bullet_question(self, notes: list[SecondBrainNote]) -> BriefBullet:
        goals_txt = self.memory_store.recall("test exam presentation project", k=2)
        if goals_txt:
            top = goals_txt[0].record
            return BriefBullet(
                category="question",
                text=f"Sir, would you like to block 30 minutes next for: '{top.text}'?",
                source=f"memories:{top.id}",
                available=True,
            )
        if notes:
            return BriefBullet(
                category="question",
                text=f"Sir, should I turn '{notes[0].name}' into a tracked goal today?",
                source=f"second_brain:{notes[0].relative_path}",
                available=True,
            )
        return BriefBullet(
            category="question",
            text="Sir, what is your top priority for today so I can track it as a goal?",
            source="core:default_prompt",
            available=True,
        )

    def generate(self, *, today: datetime | None = None) -> dict[str, Any]:
        """Generate the 5-bullet grounded brief, save markdown, and optionally mirror."""
        now = today or datetime.now(tz=UTC)
        date_str = now.strftime("%Y-%m-%d")
        notes = self.second_brain.scan(max_notes=10)

        bullets = [
            self._bullet_calendar(),
            self._bullet_mail(),
            self._bullet_tasks(),
            self._bullet_opportunity(notes),
            self._bullet_question(notes),
        ]

        lines = [
            f"# Jarvis Morning Brief ({date_str})",
            "",
            f"_Generated at {now.isoformat()}_",
            "",
        ]
        for idx, b in enumerate(bullets, start=1):
            lines.append(f"{idx}. **{b.category}** [{b.source}]: {b.text}")
        markdown = "\n".join(lines) + "\n"

        self.brief_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.brief_dir / f"brief-{date_str}.md"
        out_path.write_text(markdown, encoding="utf-8")

        mirrored_path: str | None = None
        if self.mirror_to_second_brain and self.second_brain.root.is_dir():
            ctx_dir = self.second_brain.root / "_context"
            ctx_dir.mkdir(parents=True, exist_ok=True)
            mirror_file = ctx_dir / f"brief-{date_str}.md"
            mirror_file.write_text(markdown, encoding="utf-8")
            mirrored_path = str(mirror_file)

        return {
            "date": date_str,
            "path": str(out_path),
            "mirrored_path": mirrored_path,
            "bullets": [b.to_dict() for b in bullets],
            "second_brain_notes_scanned": len(notes),
            "markdown": markdown,
        }
