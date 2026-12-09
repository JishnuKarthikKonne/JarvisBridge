"""CLI entrypoints for JarvisBridge service and read-only diagnostics."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from jarvis_bridge.adapters.base import BridgeAdapter
from jarvis_bridge.app import build_runtime_components, create_app
from jarvis_bridge.config import load_config
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.core.brief import BriefWriter, SecondBrainReader
from jarvis_bridge.core.db import CoreDatabase
from jarvis_bridge.core.embeddings import EmbeddingClient
from jarvis_bridge.core.kill_switch import KillSwitch
from jarvis_bridge.core.llm import LlmClient
from jarvis_bridge.core.loop import AgentLoop
from jarvis_bridge.core.mcp_tools import CoreMcpContext
from jarvis_bridge.core.memory import MemoryStore
from jarvis_bridge.core.suggestions import SuggestionEngine
from jarvis_bridge.core.tools import ToolRegistry
from jarvis_bridge.credentials import CredentialStore
from jarvis_bridge.diagnostics.audio import run_audio_diagnostics, run_audio_events_harness
from jarvis_bridge.diagnostics.hotkeys import run_hotkey_diagnostics
from jarvis_bridge.health import HealthMonitor
from jarvis_bridge.logging import configure_logging
from jarvis_bridge.mcp_server import create_mcp_server
from jarvis_bridge.security.approval import ApprovalGate


def diag_main(argv: Sequence[str] | None = None) -> int:
    """Run read-only OS diagnostics (audio / hotkeys)."""
    parser = argparse.ArgumentParser(
        prog="bridge-diag",
        description="Read-only Windows audio and hotkey diagnostics for JarvisBridge.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    audio_p = sub.add_parser("audio", help="Inspect microphone devices and Windows audio state.")
    audio_p.add_argument("--json", action="store_true", help="Emit JSON output.")
    audio_p.add_argument(
        "--events",
        action="store_true",
        help="Run the read-only audio EVENTS harness (drift, exclusive lock, privacy, comms role).",
    )
    audio_p.add_argument(
        "--watch",
        type=float,
        default=0.0,
        help="Optional seconds to watch for live audio transition events (with --events).",
    )

    hotkeys_p = sub.add_parser(
        "hotkeys", help="Inspect Ctrl+Shift toggle, StickyKeys, UIPI, and hotkey availability."
    )
    hotkeys_p.add_argument("--json", action="store_true", help="Emit JSON output.")
    hotkeys_p.add_argument(
        "--no-probe",
        action="store_true",
        help="Skip temporary RegisterHotKey availability check.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "audio":
        if args.events or args.watch > 0:
            ev_report = run_audio_events_harness(watch_seconds=max(0.0, args.watch))
            if args.json:
                print(json.dumps(ev_report.to_dict(), indent=2))
            else:
                b = ev_report.latest
                print(
                    f"Audio EVENTS Harness ({b.platform}) - samples={ev_report.samples_collected}, "
                    f"Audiosrv={b.audiosrv_state}, reopen_probe={b.reopen_probe_status}"
                )
                print(
                    f"Defaults: WaveIn[0]='{b.default_wavein_device}' | "
                    f"Console='{b.default_console_endpoint}' | "
                    f"Comms='{b.default_comms_endpoint}' | Ducking={b.ducking_preference}"
                )
                if ev_report.watch_analysis is not None:
                    wa = ev_report.watch_analysis
                    print(
                        f"Re-open Timing (ms): min={wa.reopen_latency_min_ms}, "
                        f"avg={wa.reopen_latency_avg_ms}, max={wa.reopen_latency_max_ms}, "
                        f"stalls={wa.reopen_stall_count}"
                    )
                print(
                    f"Mic Consent (User/NonPackaged/Machine): "
                    f"{b.mic_consent_user}/{b.mic_consent_non_packaged}/{b.mic_consent_machine} | "
                    f"Other Active Mic Sessions: {b.active_other_mic_sessions}"
                )
                print(f"Events ({len(ev_report.events)}):")
                for ev in ev_report.events:
                    print(f"  * [{ev.severity.upper()}] {ev.event_type}: {ev.detail}")
                if ev_report.recommendations:
                    print("Recommendations:")
                    for rec in ev_report.recommendations:
                        print(f"  -> {rec}")
            return 0

        report = run_audio_diagnostics()
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(f"Audio Diagnostics ({report.platform}) - Audiosrv: {report.audiosrv_state}")
            print(
                f"Mic Consent (User / NonPackaged / Machine): "
                f"{report.mic_consent_user} / {report.mic_consent_non_packaged} / {report.mic_consent_machine}"
            )
            print(f"Capture Devices ({len(report.capture_devices)}):")
            for dev in report.capture_devices:
                bt_tag = " [Bluetooth/HFP]" if dev.bluetooth_suspected else ""
                print(f"  - [{dev.device_id}] {dev.name} ({dev.channels} ch){bt_tag}")
            print("Findings:")
            for item in report.findings:
                print(f"  * {item}")
            if report.recommendations:
                print("Recommendations:")
                for rec in report.recommendations:
                    print(f"  -> {rec}")
        return 0

    if args.command == "hotkeys":
        report = run_hotkey_diagnostics(probe_hotkeys=not args.no_probe)
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(f"Hotkey Diagnostics ({report.platform})")
            print(
                f"Layout Toggle: code={report.layout_hotkey_code} ({report.layout_hotkey_meaning})"
            )
            print(
                f"Language Hotkey: {report.language_hotkey_code} | "
                f"StickyKeys Enabled: {report.sticky_keys_enabled} (Flags={report.sticky_keys_flags})"
            )
            if report.foreground_window:
                fw = report.foreground_window
                print(
                    f"Foreground Window: {fw.process_name} (pid={fw.pid}, elevated={fw.elevated})"
                )
            if report.hotkey_probes:
                print("RegisterHotKey Probes:")
                for probe in report.hotkey_probes:
                    print(f"  - {probe.shortcut}: {probe.status} (win32_error={probe.win32_error})")
            print("Findings:")
            for item in report.findings:
                print(f"  * {item}")
            if report.recommendations:
                print("Recommendations:")
                for rec in report.recommendations:
                    print(f"  -> {rec}")
        return 0

    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run the JarvisBridge CLI."""
    parser = argparse.ArgumentParser(
        prog="jarvis-bridge",
        description="JarvisBridge local loopback service CLI (Phase 0).",
    )
    parser.add_argument("--config", type=str, default=None, help="Optional path to TOML config.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health", help="Print local liveness and readiness JSON without starting server.")
    sub.add_parser("serve", help="Start the loopback-only HTTP + MCP service.")
    sub.add_parser("mcp-stdio", help="Run the MCP gateway over stdio for MCP clients.")
    sub.add_parser(
        "verify-stdio",
        help="Verify end-to-end MCP stdio handshake, tool list, and bridge.health.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    cfg = load_config(args.config)

    if args.command == "health":
        comps = build_runtime_components(cfg)
        store: CredentialStore = comps["store"]  # type: ignore[assignment]
        adapters: list[BridgeAdapter] = comps["adapters"]  # type: ignore[assignment]
        monitor = HealthMonitor(
            config=cfg,
            credential_store=store,
            adapters=adapters,
        )
        ready, readiness = monitor.readiness()
        print(json.dumps({"liveness": monitor.liveness(), "readiness": readiness}, indent=2))
        return 0 if ready else 1

    if args.command == "serve":
        app = create_app(cfg)
        uvicorn.run(
            app,
            host=cfg.service.host,
            port=cfg.service.port,
            log_level=cfg.logging.level.lower(),
        )
        return 0

    if args.command == "mcp-stdio":
        comps = build_runtime_components(cfg)
        store = comps["store"]  # type: ignore[assignment]
        gate: ApprovalGate = comps["gate"]  # type: ignore[assignment]
        adapters = comps["adapters"]  # type: ignore[assignment]
        monitor = HealthMonitor(
            config=cfg,
            credential_store=store,
            adapters=adapters,
        )
        logger = configure_logging(cfg.logging, bridge_root=cfg.bridge_root)
        schema_file = cfg.bridge_root / "SCHEMA.sql"
        db = CoreDatabase(
            cfg.core.db_path,
            schema_path=schema_file if schema_file.is_file() else None,
        )
        db.initialize()
        audit = AuditLogger(log_path=cfg.core.audit_log_path, db=db)
        stopper = KillSwitch(
            stop_files=[cfg.core.stop_file, *cfg.core.extra_stop_files],
            poll_interval_s=cfg.core.kill_poll_interval_s,
        )
        embedder = EmbeddingClient(
            ollama_base=cfg.core.llm.ollama_base,
            model=cfg.core.llm.embed_model,
            timeout_s=min(0.5, cfg.core.llm.timeout_s),
        )
        memories = MemoryStore(db=db, embedder=embedder)
        brief = BriefWriter(
            db=db,
            memory_store=memories,
            second_brain=SecondBrainReader(cfg.core.second_brain_root),
            brief_dir=cfg.core.brief_dir,
            mirror_to_second_brain=cfg.core.mirror_brief_to_second_brain,
            gmail_adapter=comps["gmail"] if cfg.gmail.enabled else None,  # type: ignore[arg-type]
            outlook_adapter=comps["outlook"] if cfg.outlook.enabled else None,  # type: ignore[arg-type]
        )
        llm = LlmClient(config=cfg.core.llm, credential_store=store, audit_logger=audit)
        tools = ToolRegistry(
            approval_gate=gate,
            audit_logger=audit,
            kill_switch=stopper,
            db=db,
            memory_store=memories,
            files_adapter=comps["files"] if cfg.files.enabled else None,  # type: ignore[arg-type]
            gmail_adapter=comps["gmail"] if cfg.gmail.enabled else None,  # type: ignore[arg-type]
            outlook_adapter=comps["outlook"] if cfg.outlook.enabled else None,  # type: ignore[arg-type]
            whatsapp_adapter=comps["whatsapp"] if cfg.whatsapp.enabled else None,  # type: ignore[arg-type]
            screen_adapter=comps["screen"] if cfg.screen.enabled else None,  # type: ignore[arg-type]
        )
        loop = AgentLoop(
            db=db,
            llm=llm,
            tools=tools,
            memories=memories,
            audit=audit,
            kill_switch=stopper,
            config=cfg.core.loop,
        )
        suggestions = SuggestionEngine(
            db=db,
            llm=llm,
            audit=audit,
            config=cfg.core.suggestions,
        )
        core_ctx = CoreMcpContext(
            db=db,
            audit=audit,
            kill_switch=stopper,
            memories=memories,
            brief_writer=brief,
            goals=loop.goals,
            tools=tools,
            loop=loop,
            suggestions=suggestions,
            approval_gate=gate,
        )
        mcp_server = create_mcp_server(
            health_monitor=monitor,
            gmail_adapter=comps["gmail"],  # type: ignore[arg-type]
            approval_gate=gate,
            logger=logger,
            outlook_adapter=comps["outlook"] if cfg.outlook.enabled else None,  # type: ignore[arg-type]
            whatsapp_adapter=comps["whatsapp"] if cfg.whatsapp.enabled else None,  # type: ignore[arg-type]
            files_adapter=comps["files"] if cfg.files.enabled else None,  # type: ignore[arg-type]
            screen_adapter=comps["screen"] if cfg.screen.enabled else None,  # type: ignore[arg-type]
            core_context=core_ctx,
        )
        mcp_server.run(transport="stdio")
        return 0

    if args.command == "verify-stdio":
        result = asyncio.run(_run_verify_stdio(args.config))
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1

    return 1


async def _run_verify_stdio(config_arg: str | None) -> dict[str, object]:
    """Spawn `mcp-stdio` over stdio and verify initialize, list_tools, and bridge.health."""
    stdio_args = ["-m", "jarvis_bridge.cli"]
    if config_arg:
        stdio_args.extend(["--config", str(Path(config_arg).resolve())])
    stdio_args.append("mcp-stdio")

    params = StdioServerParameters(
        command=sys.executable,
        args=stdio_args,
        env=dict(os.environ),
    )
    async with (
        stdio_client(params) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
            init_res = await asyncio.wait_for(session.initialize(), timeout=10.0)
            tools_res = await asyncio.wait_for(session.list_tools(), timeout=10.0)
            tool_names = sorted(tool.name for tool in tools_res.tools)
            health_res = await asyncio.wait_for(
                session.call_tool("bridge.health", {}), timeout=10.0
            )
            structured = getattr(health_res, "structured_content", None) or getattr(
                health_res, "structuredContent", None
            )
            health_payload = (
                structured
                if isinstance(structured, dict)
                else json.loads(health_res.content[0].text)
            )
            return {
                "ok": health_payload.get("liveness", {}).get("status") == "ok"
                and health_payload.get("readiness", {}).get("status") == "ready",
                "transport": "stdio",
                "server_name": init_res.server_info.name,
                "server_version": init_res.server_info.version,
                "tool_count": len(tool_names),
                "tools": tool_names,
                "bridge_health": health_payload,
            }


if __name__ == "__main__":
    raise SystemExit(main())
