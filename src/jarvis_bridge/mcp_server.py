"""MCP gateway exposing bridge.health and all Phase 2 adapters."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer

from jarvis_bridge.adapters.files import FilesAdapter
from jarvis_bridge.adapters.gmail import GmailAdapter
from jarvis_bridge.adapters.outlook import OutlookAdapter
from jarvis_bridge.adapters.screen import ScreenAdapter
from jarvis_bridge.adapters.whatsapp import WhatsAppAdapter
from jarvis_bridge.core.mcp_tools import CoreMcpContext, register_core_mcp_tools
from jarvis_bridge.health import HealthMonitor
from jarvis_bridge.logging import log_event
from jarvis_bridge.resilience import BridgeError, BridgeErrorCode
from jarvis_bridge.security.approval import ApprovalGate, ApprovalRequiredError


def _safe_mcp_call(
    logger: logging.Logger,
    event_name: str,
    fn: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    try:
        return fn()
    except BridgeError as exc:
        log_event(
            logger,
            logging.WARNING,
            f"{event_name}_error",
            error_code=exc.code.value,
            retryable=exc.retryable,
        )
        return exc.to_dict()
    except ApprovalRequiredError as exc:
        err = BridgeError(BridgeErrorCode.APPROVAL_REQUIRED, str(exc))
        log_event(logger, logging.WARNING, f"{event_name}_approval_blocked")
        return err.to_dict()
    except ValueError as exc:
        err = BridgeError(BridgeErrorCode.INVALID_INPUT, str(exc))
        return err.to_dict()


def create_mcp_server(
    *,
    health_monitor: HealthMonitor,
    gmail_adapter: GmailAdapter,
    approval_gate: ApprovalGate,
    logger: logging.Logger,
    outlook_adapter: OutlookAdapter | None = None,
    whatsapp_adapter: WhatsAppAdapter | None = None,
    files_adapter: FilesAdapter | None = None,
    screen_adapter: ScreenAdapter | None = None,
    core_context: CoreMcpContext | None = None,
) -> MCPServer:
    """Create the JarvisBridge MCPServer with Phase 1+2 tools."""
    mcp = MCPServer(
        name="jarvisbridge",
        title="JarvisBridge",
        version="0.2.0",
        description=(
            "Separate local bridge exposing health checks and approval-gated "
            "external app adapters over MCP."
        ),
    )

    @mcp.tool(
        name="bridge.health",
        description="Return bridge liveness, readiness, and status for all adapters.",
    )
    def bridge_health() -> dict[str, Any]:
        ready, readiness = health_monitor.readiness()
        log_event(logger, logging.INFO, "mcp_bridge_health", ready=ready)
        return {
            "liveness": health_monitor.liveness(),
            "readiness": readiness,
            "pending_approvals": approval_gate.pending_count(),
        }

    # --- Gmail ---
    @mcp.tool(name="gmail.search", description="READ: Search Gmail messages by query.")
    def gmail_search(query: str, max_results: int = 10) -> dict[str, Any]:
        return _safe_mcp_call(
            logger,
            "mcp_gmail_search",
            lambda: gmail_adapter.search(query, max_results=max_results),
        )

    @mcp.tool(name="gmail.list", description="READ: List recent Gmail inbox messages.")
    def gmail_list(max_results: int = 10) -> dict[str, Any]:
        return _safe_mcp_call(
            logger,
            "mcp_gmail_list",
            lambda: gmail_adapter.list_messages(max_results=max_results),
        )

    @mcp.tool(name="gmail.read", description="READ: Read a single Gmail message by message_id.")
    def gmail_read(message_id: str) -> dict[str, Any]:
        return _safe_mcp_call(
            logger,
            "mcp_gmail_read",
            lambda: gmail_adapter.read_message(message_id),
        )

    @mcp.tool(name="gmail.drafts.list", description="READ: List existing Gmail drafts.")
    def gmail_drafts_list(max_results: int = 10) -> dict[str, Any]:
        return _safe_mcp_call(
            logger,
            "mcp_gmail_drafts_list",
            lambda: gmail_adapter.list_drafts(max_results=max_results),
        )

    @mcp.tool(
        name="gmail.draft.create",
        description="MUTATE_LOW: Preview a Gmail draft; requires approved approval_id to commit.",
    )
    def gmail_draft_create(
        to: str, subject: str, body: str, approval_id: str | None = None
    ) -> dict[str, Any]:
        return _safe_mcp_call(
            logger,
            "mcp_gmail_draft_create",
            lambda: gmail_adapter.create_draft(
                to=to, subject=subject, body=body, approval_id=approval_id
            ),
        )

    @mcp.tool(
        name="gmail.send",
        description="HIGH_RISK: Blocked until Jishn approves exact approval_id + payload_hash.",
    )
    def gmail_send(
        to: str, subject: str, body: str, approval_id: str | None = None
    ) -> dict[str, Any]:
        return _safe_mcp_call(
            logger,
            "mcp_gmail_send",
            lambda: gmail_adapter.send_message(
                to=to, subject=subject, body=body, approval_id=approval_id
            ),
        )

    @mcp.tool(
        name="gmail.delete",
        description="HIGH_RISK: Blocked until Jishn approves exact approval_id + payload_hash.",
    )
    def gmail_delete(message_id: str, approval_id: str | None = None) -> dict[str, Any]:
        return _safe_mcp_call(
            logger,
            "mcp_gmail_delete",
            lambda: gmail_adapter.delete_message(message_id=message_id, approval_id=approval_id),
        )

    # --- Outlook ---
    if outlook_adapter is not None:

        @mcp.tool(name="outlook.search", description="READ: Search Outlook messages.")
        def outlook_search(query: str, max_results: int = 10) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_outlook_search",
                lambda: outlook_adapter.search(query, max_results=max_results),
            )

        @mcp.tool(name="outlook.list", description="READ: List recent Outlook inbox messages.")
        def outlook_list(max_results: int = 10) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_outlook_list",
                lambda: outlook_adapter.list_messages(max_results=max_results),
            )

        @mcp.tool(name="outlook.read", description="READ: Read an Outlook message by ID.")
        def outlook_read(message_id: str) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_outlook_read",
                lambda: outlook_adapter.read_message(message_id),
            )

        @mcp.tool(
            name="outlook.draft.create",
            description="MUTATE_LOW: Preview Outlook draft; requires approved approval_id to commit.",
        )
        def outlook_draft_create(
            to: str, subject: str, body: str, approval_id: str | None = None
        ) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_outlook_draft_create",
                lambda: outlook_adapter.create_draft(
                    to=to, subject=subject, body=body, approval_id=approval_id
                ),
            )

        @mcp.tool(
            name="outlook.send",
            description="HIGH_RISK: Blocked until Jishn approves exact approval_id + payload_hash.",
        )
        def outlook_send(
            to: str, subject: str, body: str, approval_id: str | None = None
        ) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_outlook_send",
                lambda: outlook_adapter.send_message(
                    to=to, subject=subject, body=body, approval_id=approval_id
                ),
            )

        @mcp.tool(
            name="outlook.delete",
            description="HIGH_RISK: Blocked until Jishn approves exact approval_id + payload_hash.",
        )
        def outlook_delete(message_id: str, approval_id: str | None = None) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_outlook_delete",
                lambda: outlook_adapter.delete_message(
                    message_id=message_id, approval_id=approval_id
                ),
            )

    # --- WhatsApp (skeleton) ---
    if whatsapp_adapter is not None:

        @mcp.tool(name="whatsapp.status", description="READ: Check WhatsApp skeleton status.")
        def whatsapp_status() -> dict[str, Any]:
            return _safe_mcp_call(logger, "mcp_whatsapp_status", whatsapp_adapter.status)

        @mcp.tool(
            name="whatsapp.draft.create",
            description="MUTATE_LOW: Preview WhatsApp draft; requires approved approval_id.",
        )
        def whatsapp_draft_create(
            to: str, body: str, approval_id: str | None = None
        ) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_whatsapp_draft_create",
                lambda: whatsapp_adapter.create_draft(to=to, body=body, approval_id=approval_id),
            )

        @mcp.tool(
            name="whatsapp.send",
            description="HIGH_RISK: Blocked (no auto-send; live send disabled in skeleton).",
        )
        def whatsapp_send(to: str, body: str, approval_id: str | None = None) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_whatsapp_send",
                lambda: whatsapp_adapter.send_message(to=to, body=body, approval_id=approval_id),
            )

    # --- Files (strictly scoped) ---
    if files_adapter is not None:

        @mcp.tool(name="files.list", description="READ: List directory inside approved roots.")
        def files_list(path: str = ".") -> dict[str, Any]:
            return _safe_mcp_call(
                logger, "mcp_files_list", lambda: files_adapter.list_dir(path)
            )

        @mcp.tool(name="files.search", description="READ: Search files inside approved roots.")
        def files_search(pattern: str = "*", root: str = ".") -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_files_search",
                lambda: files_adapter.search_files(pattern, root=root),
            )

        @mcp.tool(name="files.read", description="READ: Read text file inside approved roots.")
        def files_read(path: str) -> dict[str, Any]:
            return _safe_mcp_call(
                logger, "mcp_files_read", lambda: files_adapter.read_file(path)
            )

        @mcp.tool(
            name="files.write",
            description="MUTATE_LOW: Preview file write inside approved roots; requires approval_id.",
        )
        def files_write(
            path: str, content: str, approval_id: str | None = None
        ) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_files_write",
                lambda: files_adapter.write_file(
                    path=path, content=content, approval_id=approval_id
                ),
            )

        @mcp.tool(
            name="files.delete",
            description="HIGH_RISK: Blocked until Jishn approves exact file deletion.",
        )
        def files_delete(path: str, approval_id: str | None = None) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_files_delete",
                lambda: files_adapter.delete_file(path=path, approval_id=approval_id),
            )

    # --- Screen (read-only) ---
    if screen_adapter is not None:

        @mcp.tool(name="screen.displays", description="READ: List connected OS displays.")
        def screen_displays() -> dict[str, Any]:
            return _safe_mcp_call(logger, "mcp_screen_displays", screen_adapter.list_displays)

        @mcp.tool(name="screen.active_window", description="READ: Inspect active window metadata.")
        def screen_active_window() -> dict[str, Any]:
            return _safe_mcp_call(
                logger, "mcp_screen_active_window", screen_adapter.active_window
            )

        @mcp.tool(
            name="screen.capture",
            description="READ: Capture primary display PNG metadata (optionally save inside bridge).",
        )
        def screen_capture(save_file: bool = False) -> dict[str, Any]:
            return _safe_mcp_call(
                logger,
                "mcp_screen_capture",
                lambda: screen_adapter.capture_screen(save_file=save_file),
            )

    if core_context is not None:
        register_core_mcp_tools(mcp, ctx=core_context, logger=logger)

    return mcp
