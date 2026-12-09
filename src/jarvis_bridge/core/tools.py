"""ToolRegistry wrapping JarvisBridge adapters with risk tiers, allowlists, and approval gates."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from jarvis_bridge.adapters.files import FilesAdapter
from jarvis_bridge.adapters.gmail import GmailAdapter
from jarvis_bridge.adapters.outlook import OutlookAdapter
from jarvis_bridge.adapters.screen import ScreenAdapter
from jarvis_bridge.adapters.whatsapp import WhatsAppAdapter
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.kill_switch import KillSwitch
from jarvis_bridge.core.memory import MemoryStore
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate, ApprovalRequiredError, RiskTier

RiskLevel = Literal["low", "med", "high"]

_SHELL_DENY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bformat\b"),
    re.compile(r"(?i)\bdiskpart\b"),
    re.compile(r"(?i)\bbcdedit\b"),
    re.compile(r"(?i)\bregedit\b"),
    re.compile(r"(?i)(^|\s)reg\s+(add|delete|import)"),
    re.compile(r"(?i)\bshutdown\b"),
    re.compile(r"(?i)\brm\s+-rf\b"),
    re.compile(r"(?i)\brmdir\s+/s\b"),
    re.compile(r"(?i)\bdel\s+/[sqf]"),
    re.compile(r"(?i)\bgit\s+push\s+.*(--force|-f)\b"),
    re.compile(r"(?i)\bpowershell\b.*-enc"),
)
_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_PDF_TEXT_RE = re.compile(r"\(([^()\\]*(?:\\.[^()\\]*)*)\)\s*Tj")


def _extract_pdf_text_bytes(raw: bytes) -> str:
    """Best-effort pure-Python PDF text extractor for uncompressed/FlateDecode streams."""
    chunks: list[str] = []
    for match in _PDF_STREAM_RE.finditer(raw):
        stream_data = match.group(1)
        decoded = stream_data
        try:
            decoded = zlib.decompress(stream_data)
        except zlib.error:
            pass
        text_layer = decoded.decode("latin-1", errors="ignore")
        for tmatch in _PDF_TEXT_RE.finditer(text_layer):
            s = tmatch.group(1).replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
            if s.strip():
                chunks.append(s)
    if not chunks:
        # Fallback: scan direct Tj literals outside streams
        text_layer = raw.decode("latin-1", errors="ignore")
        for tmatch in _PDF_TEXT_RE.finditer(text_layer):
            s = tmatch.group(1).replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
            if s.strip():
                chunks.append(s)
    return "\n".join(chunks).strip()


@dataclass(frozen=True)
class ToolSpec:
    """Registered tool metadata and handler."""

    name: str
    description: str
    risk: RiskLevel
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any], str | None], dict[str, Any]]
    builtin_gate: bool = False


class ToolRegistry:
    """Unified tool registry enforcing kill switch, risk tiers, and approval gates."""

    def __init__(
        self,
        *,
        approval_gate: ApprovalGate,
        audit_logger: AuditLogger,
        kill_switch: KillSwitch,
        db: CoreDatabase | None = None,
        memory_store: MemoryStore | None = None,
        files_adapter: FilesAdapter | None = None,
        gmail_adapter: GmailAdapter | None = None,
        outlook_adapter: OutlookAdapter | None = None,
        whatsapp_adapter: WhatsAppAdapter | None = None,
        screen_adapter: ScreenAdapter | None = None,
    ) -> None:
        self.approval_gate = approval_gate
        self.audit_logger = audit_logger
        self.kill_switch = kill_switch
        self.db = db
        self.memory_store = memory_store
        self.files_adapter = files_adapter
        self.gmail_adapter = gmail_adapter
        self.outlook_adapter = outlook_adapter
        self.whatsapp_adapter = whatsapp_adapter
        self.screen_adapter = screen_adapter
        self._tools: dict[str, ToolSpec] = {}
        self._register_defaults()

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "risk": t.risk,
                "parameters": t.parameters,
            }
            for t in sorted(self._tools.values(), key=lambda x: x.name)
        ]

    def _record_approval_ticket(self, result: dict[str, Any]) -> None:
        ticket = result.get("ticket")
        if self.db is None or not isinstance(ticket, dict):
            return
        approval_id = str(ticket.get("approval_id", ""))
        if not approval_id:
            return
        import json

        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO approvals (id, action, payload_json, status, decided_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    approval_id,
                    f"{ticket.get('adapter', 'core')}.{ticket.get('action', '')}",
                    json.dumps(ticket, ensure_ascii=False, default=str),
                    str(ticket.get("status", "pending")),
                    ticket.get("decided_at"),
                ),
            )

    def execute(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        approval_id: str | None = None,
        dry_run: bool = False,
        actor: str = "agent_loop",
    ) -> dict[str, Any]:
        """Execute a tool safely, checking kill switch and approval policy first."""
        if self.kill_switch.is_halted():
            self.audit_logger.record(
                actor=actor,
                action=f"tool:{tool_name}",
                payload={"args": args or {}},
                result="blocked_kill_switch",
            )
            raise BridgeError(
                BridgeErrorCode.PHASE_CAP_BLOCKED,
                "Execution halted by global kill switch.",
            )

        spec = self._tools.get(tool_name)
        if spec is None:
            raise BridgeError(BridgeErrorCode.NOT_FOUND, f"Unknown tool '{tool_name}'.")

        clean_args = dict(args or {})

        # Dry-run or unapproved med/high tools without built-in gate use ApprovalGate here.
        if not spec.builtin_gate and spec.risk in ("med", "high"):
            tier = RiskTier.MUTATE_LOW if spec.risk == "med" else RiskTier.HIGH_RISK
            if dry_run or approval_id is None:
                decision = self.approval_gate.evaluate(
                    adapter="core",
                    action=tool_name,
                    risk_tier=tier,
                    params=clean_args,
                    summary=f"{tool_name} ({spec.risk} risk)",
                    preview=clean_args,
                )
                out = decision.to_dict()
                self._record_approval_ticket(out)
                self.audit_logger.record(
                    actor=actor,
                    action=f"tool:{tool_name}",
                    payload=clean_args,
                    result=out["status"],
                )
                return out
            self.approval_gate.consume_approved(
                approval_id,
                adapter="core",
                action=tool_name,
                params=clean_args,
            )

        if spec.builtin_gate and dry_run:
            # Built-in gated tools preview when approval_id is omitted.
            effective_approval = None
        else:
            effective_approval = approval_id

        try:
            result = spec.handler(clean_args, effective_approval)
        except ApprovalRequiredError as exc:
            self.audit_logger.record(
                actor=actor,
                action=f"tool:{tool_name}",
                payload=clean_args,
                result="approval_required",
            )
            raise BridgeError(BridgeErrorCode.APPROVAL_REQUIRED, str(exc)) from exc
        except BridgeError as exc:
            self.audit_logger.record(
                actor=actor,
                action=f"tool:{tool_name}",
                payload=clean_args,
                result=f"error:{exc.code.value}",
            )
            raise
        except (ValueError, OSError, subprocess.SubprocessError, httpx.HTTPError) as exc:
            self.audit_logger.record(
                actor=actor,
                action=f"tool:{tool_name}",
                payload=clean_args,
                result=f"error:{type(exc).__name__}",
            )
            raise BridgeError(BridgeErrorCode.INTERNAL_ERROR, str(exc)) from exc

        if isinstance(result, dict) and result.get("ticket"):
            self._record_approval_ticket(result)

        self.audit_logger.record(
            actor=actor,
            action=f"tool:{tool_name}",
            payload=clean_args,
            result=str(result.get("status", "ok")) if isinstance(result, dict) else "ok",
        )
        return result

    def _register_defaults(self) -> None:
        if self.files_adapter is not None:
            fa = self.files_adapter
            self.register(
                ToolSpec(
                    name="files.list",
                    description="List files and subdirectories inside allowlisted roots.",
                    risk="low",
                    parameters={"path": "string (default '.')"},
                    handler=lambda args, _app: fa.list_dir(str(args.get("path", "."))),
                )
            )
            self.register(
                ToolSpec(
                    name="files.search",
                    description="Search files matching a glob pattern inside allowlisted roots.",
                    risk="low",
                    parameters={"pattern": "string", "root": "string (default '.')"},
                    handler=lambda args, _app: fa.search_files(
                        str(args.get("pattern", "*")),
                        root=str(args.get("root", ".")),
                    ),
                )
            )
            self.register(
                ToolSpec(
                    name="files.read",
                    description="Read a text file inside allowlisted roots.",
                    risk="low",
                    parameters={"path": "string"},
                    handler=lambda args, _app: fa.read_file(str(args["path"])),
                )
            )
            self.register(
                ToolSpec(
                    name="files.write",
                    description="Write a file inside allowlisted roots (preview-only until approved).",
                    risk="med",
                    parameters={"path": "string", "content": "string"},
                    handler=lambda args, app_id: fa.write_file(
                        path=str(args["path"]),
                        content=str(args.get("content", "")),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )
            self.register(
                ToolSpec(
                    name="files.delete",
                    description="Delete a file inside allowlisted roots (HIGH risk, requires approval).",
                    risk="high",
                    parameters={"path": "string"},
                    handler=lambda args, app_id: fa.delete_file(
                        path=str(args["path"]),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )
            self.register(
                ToolSpec(
                    name="files.move",
                    description="Move/organize a file inside allowlisted roots (preview-only until approved).",
                    risk="med",
                    parameters={"src": "string", "dst": "string"},
                    handler=self._handle_files_move,
                )
            )
            self.register(
                ToolSpec(
                    name="pdf.extract_text",
                    description="Extract readable text from a PDF inside allowlisted roots.",
                    risk="low",
                    parameters={"path": "string"},
                    handler=self._handle_pdf_extract,
                )
            )

        if self.gmail_adapter is not None:
            ga = self.gmail_adapter
            self.register(
                ToolSpec(
                    name="gmail.list",
                    description="List recent Gmail inbox messages.",
                    risk="low",
                    parameters={"max_results": "int (default 10)"},
                    handler=lambda args, _app: ga.list_messages(
                        max_results=int(args.get("max_results", 10))
                    ),
                )
            )
            self.register(
                ToolSpec(
                    name="gmail.search",
                    description="Search Gmail messages by query.",
                    risk="low",
                    parameters={"query": "string", "max_results": "int"},
                    handler=lambda args, _app: ga.search(
                        str(args.get("query", "")),
                        max_results=int(args.get("max_results", 10)),
                    ),
                )
            )
            self.register(
                ToolSpec(
                    name="gmail.read",
                    description="Read a Gmail message by ID.",
                    risk="low",
                    parameters={"message_id": "string"},
                    handler=lambda args, _app: ga.read_message(str(args["message_id"])),
                )
            )
            self.register(
                ToolSpec(
                    name="gmail.draft",
                    description="Create a Gmail draft (preview-only until approved).",
                    risk="med",
                    parameters={"to": "string", "subject": "string", "body": "string"},
                    handler=lambda args, app_id: ga.create_draft(
                        to=str(args["to"]),
                        subject=str(args.get("subject", "")),
                        body=str(args.get("body", "")),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )
            self.register(
                ToolSpec(
                    name="gmail.send",
                    description="Send an email via Gmail (HIGH risk, requires approval).",
                    risk="high",
                    parameters={"to": "string", "subject": "string", "body": "string"},
                    handler=lambda args, app_id: ga.send_message(
                        to=str(args["to"]),
                        subject=str(args.get("subject", "")),
                        body=str(args.get("body", "")),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )

        if self.outlook_adapter is not None:
            oa = self.outlook_adapter
            self.register(
                ToolSpec(
                    name="outlook.list",
                    description="List recent Outlook messages.",
                    risk="low",
                    parameters={"max_results": "int"},
                    handler=lambda args, _app: oa.list_messages(
                        max_results=int(args.get("max_results", 10))
                    ),
                )
            )
            self.register(
                ToolSpec(
                    name="outlook.draft",
                    description="Create an Outlook draft (preview-only until approved).",
                    risk="med",
                    parameters={"to": "string", "subject": "string", "body": "string"},
                    handler=lambda args, app_id: oa.create_draft(
                        to=str(args["to"]),
                        subject=str(args.get("subject", "")),
                        body=str(args.get("body", "")),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )
            self.register(
                ToolSpec(
                    name="outlook.send",
                    description="Send an Outlook email (HIGH risk, requires approval).",
                    risk="high",
                    parameters={"to": "string", "subject": "string", "body": "string"},
                    handler=lambda args, app_id: oa.send_message(
                        to=str(args["to"]),
                        subject=str(args.get("subject", "")),
                        body=str(args.get("body", "")),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )

        if self.whatsapp_adapter is not None:
            wa = self.whatsapp_adapter
            self.register(
                ToolSpec(
                    name="whatsapp.status",
                    description="Check WhatsApp adapter status.",
                    risk="low",
                    parameters={},
                    handler=lambda _args, _app: wa.status(),
                )
            )
            self.register(
                ToolSpec(
                    name="whatsapp.draft",
                    description="Create a WhatsApp draft (preview-only until approved).",
                    risk="med",
                    parameters={"to": "string", "body": "string"},
                    handler=lambda args, app_id: wa.create_draft(
                        to=str(args["to"]),
                        body=str(args.get("body", "")),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )
            self.register(
                ToolSpec(
                    name="whatsapp.send",
                    description="Send WhatsApp message (HIGH risk, requires approval).",
                    risk="high",
                    parameters={"to": "string", "body": "string"},
                    handler=lambda args, app_id: wa.send_message(
                        to=str(args["to"]),
                        body=str(args.get("body", "")),
                        approval_id=app_id,
                    ),
                    builtin_gate=True,
                )
            )

        if self.screen_adapter is not None:
            sa = self.screen_adapter
            self.register(
                ToolSpec(
                    name="screen.active_window",
                    description="Inspect active window title and process metadata.",
                    risk="low",
                    parameters={},
                    handler=lambda _args, _app: sa.active_window(),
                )
            )

        if self.memory_store is not None:
            ms = self.memory_store
            self.register(
                ToolSpec(
                    name="memory.remember",
                    description="Store a memory item in SQLite.",
                    risk="low",
                    parameters={"text": "string", "kind": "fact|episodic|lesson|preference"},
                    handler=lambda args, _app: ms.add(
                        str(args["text"]),
                        kind=args.get("kind", "fact"),
                        source=str(args.get("source", "agent")),
                        importance=float(args.get("importance", 0.6)),
                    ).to_dict(),
                )
            )
            self.register(
                ToolSpec(
                    name="memory.recall",
                    description="Recall relevant memories.",
                    risk="low",
                    parameters={"query": "string", "k": "int"},
                    handler=lambda args, _app: {
                        "matches": [
                            m.to_dict()
                            for m in ms.recall(
                                str(args["query"]),
                                k=int(args.get("k", 5)),
                            )
                        ]
                    },
                )
            )

        self.register(
            ToolSpec(
                name="shell.run",
                description="Run a bounded shell command inside allowlisted roots (HIGH risk, deny-listed).",
                risk="high",
                parameters={"command": "string", "cwd": "string", "timeout_s": "float"},
                handler=self._handle_shell_run,
            )
        )
        self.register(
            ToolSpec(
                name="web.fetch",
                description="Fetch text from an HTTP/HTTPS URL with strict timeout and size cap.",
                risk="low",
                parameters={"url": "string", "max_bytes": "int"},
                handler=self._handle_web_fetch,
            )
        )

    def _handle_files_move(self, args: dict[str, Any], _approval_id: str | None) -> dict[str, Any]:
        if self.files_adapter is None:
            raise BridgeError(BridgeErrorCode.TRANSPORT_UNAVAILABLE, "Files adapter disabled.")
        src = self.files_adapter._resolve_scoped_path(str(args["src"]))
        dst = self.files_adapter._resolve_scoped_path(str(args["dst"]))
        if not src.exists():
            raise BridgeError(BridgeErrorCode.NOT_FOUND, f"Source not found: '{src}'.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return {"status": "moved", "src": str(src), "dst": str(dst)}

    def _handle_pdf_extract(self, args: dict[str, Any], _approval_id: str | None) -> dict[str, Any]:
        if self.files_adapter is None:
            raise BridgeError(BridgeErrorCode.TRANSPORT_UNAVAILABLE, "Files adapter disabled.")
        target = self.files_adapter._resolve_scoped_path(str(args["path"]))
        if not target.is_file():
            raise BridgeError(BridgeErrorCode.NOT_FOUND, f"PDF not found: '{target}'.")
        raw = target.read_bytes()
        text = _extract_pdf_text_bytes(raw)
        if not text and b"%PDF" not in raw[:16]:
            text = raw.decode("utf-8", errors="replace")
        return {
            "status": "ok",
            "path": str(target),
            "char_count": len(text),
            "text": text[:20_000],
        }

    def _handle_shell_run(self, args: dict[str, Any], _approval_id: str | None) -> dict[str, Any]:
        command = str(args.get("command", "")).strip()
        if not command:
            raise ValueError("command cannot be empty")
        for pat in _SHELL_DENY_PATTERNS:
            if pat.search(command):
                raise BridgeError(
                    BridgeErrorCode.PATH_FORBIDDEN,
                    f"Command blocked by shell deny-list: '{command}'.",
                )
        cwd_path: Path | None = None
        if self.files_adapter is not None:
            cwd_raw = str(args.get("cwd", "."))
            cwd_path = self.files_adapter._resolve_scoped_path(cwd_raw)
        timeout_s = max(0.5, min(float(args.get("timeout_s", 10.0)), 15.0))
        run_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(cwd_path) if cwd_path else None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=dict(os.environ),
            check=False,
            **run_kwargs,
        )
        return {
            "status": "ok" if proc.returncode == 0 else "nonzero_exit",
            "returncode": proc.returncode,
            "stdout": proc.stdout[:4000],
            "stderr": proc.stderr[:2000],
        }

    @staticmethod
    def _handle_web_fetch(args: dict[str, Any], _approval_id: str | None) -> dict[str, Any]:
        url = str(args.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        max_bytes = max(512, min(int(args.get("max_bytes", 32_768)), 131_072))
        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            resp = client.get(url)
            resp.raise_for_status()
            body = resp.text[:max_bytes]
        return {
            "status": "ok",
            "status_code": resp.status_code,
            "url": url,
            "length": len(body),
            "content": body,
        }
