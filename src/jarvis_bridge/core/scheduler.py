"""Persistent APScheduler engine and proactive triggers for Jarvis Core."""

from __future__ import annotations

import contextlib
import ctypes
import sys
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler

from jarvis_bridge.adapters.gmail import GmailAdapter
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.brief import BriefWriter
from jarvis_bridge.core.kill_switch import KillSwitch
from jarvis_bridge.core.loop import GoalManager
from jarvis_bridge.core.suggestions import SuggestionEngine
from jarvis_bridge.core.voice import VoiceEngine

_SCHEDULER_REGISTRY: dict[str, CoreScheduler] = {}
_REGISTRY_LOCK = threading.Lock()


def _dispatch_job(scheduler_id: str, job_name: str) -> None:
    """Module-level pickle-safe APScheduler entrypoint."""
    with _REGISTRY_LOCK:
        sched = _SCHEDULER_REGISTRY.get(scheduler_id)
    if sched is not None:
        sched.run_job(job_name)


def get_windows_idle_seconds() -> float:
    """Return seconds since last user input on Windows (0.0 on other OS)."""
    if sys.platform != "win32":
        return 0.0

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    tick = ctypes.windll.kernel32.GetTickCount()
    return max(0.0, float((tick - lii.dwTime) & 0xFFFFFFFF) / 1000.0)


class CoreScheduler:
    """Single-instance APScheduler managing proactive triggers and event processing."""

    def __init__(
        self,
        *,
        scheduler_db_path: Path,
        suggestions: SuggestionEngine,
        voice: VoiceEngine,
        brief_writer: BriefWriter,
        goals: GoalManager,
        kill_switch: KillSwitch,
        audit: AuditLogger,
        gmail_adapter: GmailAdapter | None = None,
        calendar_provider: Any | None = None,
        enable_background_scheduler: bool = True,
    ) -> None:
        self.scheduler_db_path = Path(scheduler_db_path)
        self.suggestions = suggestions
        self.voice = voice
        self.brief_writer = brief_writer
        self.goals = goals
        self.kill_switch = kill_switch
        self.audit = audit
        self.gmail_adapter = gmail_adapter
        self.calendar_provider = calendar_provider
        self.enable_background_scheduler = enable_background_scheduler

        self.instance_id = f"sched-{uuid.uuid4().hex[:10]}"
        self._lock = threading.Lock()
        self._started = False
        self._scheduler: BackgroundScheduler | None = None
        self._jobstore: SQLAlchemyJobStore | None = None
        self._morning_brief_date: str | None = None
        self._seen_mail_ids: set[str] = set()

    def start(self) -> None:
        """Start APScheduler with persistent SQLite jobstore."""
        with self._lock:
            if self._started:
                return
            with _REGISTRY_LOCK:
                _SCHEDULER_REGISTRY[self.instance_id] = self

            if self.enable_background_scheduler:
                self.scheduler_db_path.parent.mkdir(parents=True, exist_ok=True)
                db_url = f"sqlite:///{self.scheduler_db_path.resolve().as_posix()}"
                self._jobstore = SQLAlchemyJobStore(url=db_url)
                self._scheduler = BackgroundScheduler(
                    jobstores={"default": self._jobstore},
                    timezone="UTC",
                )
                self._scheduler.start()
                self._register_jobs()

            self._started = True
            self.audit.record(
                actor="scheduler",
                action="scheduler_started",
                payload={"db_path": str(self.scheduler_db_path), "background": self.enable_background_scheduler},
                result="ok",
            )

    def stop(self) -> None:
        """Stop APScheduler and release SQLite engine handles cleanly."""
        with self._lock:
            with _REGISTRY_LOCK:
                _SCHEDULER_REGISTRY.pop(self.instance_id, None)
            if self._scheduler is not None:
                with contextlib.suppress(Exception):
                    self._scheduler.shutdown(wait=False)
                self._scheduler = None
            if self._jobstore is not None:
                with contextlib.suppress(Exception):
                    self._jobstore.engine.dispose()
                self._jobstore = None
            self._started = False

    def _register_jobs(self) -> None:
        if self._scheduler is None:
            return
        jobs = (
            ("morning_brief", "interval", {"minutes": 15}),
            ("calendar_30m_check", "interval", {"minutes": 5}),
            ("vip_mail_poll", "interval", {"minutes": 1}),
            ("idle_check", "interval", {"minutes": 15}),
            ("end_of_day_summary", "cron", {"hour": 18, "minute": 30}),
        )
        for name, trigger, kwargs in jobs:
            self._scheduler.add_job(
                _dispatch_job,
                trigger=trigger,
                id=name,
                args=[self.instance_id, name],
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                **kwargs,
            )

    def job_ids(self) -> list[str]:
        if self._scheduler is None:
            return []
        return sorted(job.id for job in self._scheduler.get_jobs())

    def process_event(
        self,
        *,
        source: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        build_running: bool = False,
        now: datetime | None = None,
        speak: bool = True,
    ) -> dict[str, Any]:
        """Score a live or simulated event, queue a nudge, and speak if warranted."""
        if self.kill_switch.is_halted():
            return {"halted": True, "interrupt": False, "suppressed": "kill_switch"}

        decision = self.suggestions.evaluate_event(
            source=source,
            event_type=event_type,
            payload=payload,
            build_running=build_running,
            now=now,
        )
        voice_res: dict[str, Any] | None = None
        if decision.interrupt and decision.nudge_id and speak:
            voice_res = self.voice.speak(decision.message)
            if voice_res.get("spoken"):
                self.suggestions.mark_spoken(decision.nudge_id)

        out = decision.to_dict()
        out["voice"] = voice_res
        return out

    def run_job(self, job_name: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Execute one scheduled check synchronously (also used by APScheduler jobs)."""
        if self.kill_switch.is_halted():
            return {"job": job_name, "skipped": "kill_switch"}

        now_dt = now or datetime.now(tz=UTC)
        if job_name == "morning_brief":
            today = now_dt.strftime("%Y-%m-%d")
            if self._morning_brief_date == today:
                return {"job": job_name, "skipped": "already_generated_today"}
            brief = self.brief_writer.generate(today=now_dt)
            self._morning_brief_date = today
            return self.process_event(
                source="scheduler",
                event_type="morning_brief",
                payload={"summary": f"Morning brief ready with {len(brief['bullets'])} items."},
                now=now_dt,
            )

        if job_name == "vip_mail_poll":
            if self.gmail_adapter is None:
                return {"job": job_name, "skipped": "no_gmail"}
            health = self.gmail_adapter.health_check()
            if not (health.ok and (not self.gmail_adapter.transport.is_live or health.configured)):
                return {"job": job_name, "skipped": "gmail_unconfigured"}
            msgs = self.gmail_adapter.list_messages(max_results=5).get("messages", [])
            results = []
            for m in msgs:
                mid = str(m.get("id", ""))
                if not mid or mid in self._seen_mail_ids:
                    continue
                self._seen_mail_ids.add(mid)
                subj = str(m.get("subject", "")).lower()
                sender = str(m.get("from", "")).lower()
                is_vip = any(tok in subj or tok in sender for tok in ("urgent", "vip", "deadline", "exam"))
                if is_vip:
                    results.append(
                        self.process_event(
                            source="gmail",
                            event_type="vip_email",
                            payload=m,
                            now=now_dt,
                        )
                    )
            return {"job": job_name, "nudges": results}

        if job_name == "calendar_30m_check":
            if self.calendar_provider is None:
                return {"job": job_name, "skipped": "no_calendar"}
            upcoming = self.calendar_provider.list_within_minutes(30)
            results = [
                self.process_event(
                    source="calendar",
                    event_type="calendar_upcoming",
                    payload=ev,
                    now=now_dt,
                )
                for ev in upcoming
            ]
            return {"job": job_name, "nudges": results}

        if job_name == "idle_check":
            idle_s = get_windows_idle_seconds()
            if idle_s >= 7200.0 and 9 <= now_dt.hour < 18:
                goals = self.goals.list_goals(status="active", limit=1)
                next_goal = goals[0].title if goals else "your next priority"
                return self.process_event(
                    source="os_idle",
                    event_type="idle_over_2h",
                    payload={"idle_seconds": idle_s, "next_goal": next_goal},
                    now=now_dt,
                )
            return {"job": job_name, "idle_seconds": idle_s, "skipped": "not_idle"}

        if job_name == "end_of_day_summary":
            active = self.goals.list_goals(status="active", limit=5)
            return self.process_event(
                source="scheduler",
                event_type="end_of_day",
                payload={"active_goals": [g.title for g in active]},
                now=now_dt,
                speak=False,
            )

        return {"job": job_name, "skipped": "unknown_job"}
