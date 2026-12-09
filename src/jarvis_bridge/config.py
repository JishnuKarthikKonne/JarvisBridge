"""Configuration schema and strict boundary guards for JarvisBridge."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def default_bridge_root() -> Path:
    """Return the root directory of the JarvisBridge workspace."""
    return Path(__file__).resolve().parents[2]


def _normalize_win_path(path: Path | str) -> Path:
    expanded = os.path.expandvars(str(path))
    return Path(expanded).expanduser().resolve(strict=False)


def _is_within(candidate: Path, parent: Path) -> bool:
    try:
        candidate.relative_to(parent)
        return True
    except ValueError:
        return False


def build_protected_paths() -> tuple[Path, ...]:
    """Return protected paths that JarvisBridge must never touch."""
    user_home = Path.home()
    appdata = Path(os.environ.get("APPDATA", user_home / "AppData" / "Roaming"))
    local_appdata = Path(os.environ.get("LOCALAPPDATA", user_home / "AppData" / "Local"))
    win_dir = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    program_files_x86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    program_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))

    candidates = [
        user_home / "Jarvis",
        Path(r"C:\Users\jishn\Jarvis"),
        appdata / "Jarvis",
        local_appdata / "Jarvis",
        local_appdata / "Programs" / "Jarvis",
        win_dir,
        program_files,
        program_files_x86,
        program_data,
    ]
    deduped: list[Path] = []
    for p in candidates:
        norm = _normalize_win_path(p)
        if norm not in deduped:
            deduped.append(norm)
    return tuple(deduped)


class PathBoundaryError(ValueError):
    """Raised when a configured path violates JarvisBridge boundary rules."""


def assert_path_allowed(
    path: Path | str,
    *,
    bridge_root: Path | None = None,
    require_within_bridge: bool = False,
    protected_paths: tuple[Path, ...] | None = None,
) -> Path:
    """Validate that a path does not touch Jarvis, AppData Jarvis, or system folders."""
    norm = _normalize_win_path(path)
    root = _normalize_win_path(bridge_root or default_bridge_root())
    blocked = protected_paths or build_protected_paths()

    for forbidden in blocked:
        if _is_within(norm, forbidden):
            raise PathBoundaryError(
                f"Path '{norm}' is inside protected directory '{forbidden}'."
            )

    # Extra defense-in-depth: check real AppData\...\Jarvis directories (not Temp files).
    parts_lower = [part.lower() for part in norm.parts]
    for idx, part in enumerate(parts_lower):
        if part == "appdata" and idx + 2 < len(parts_lower):
            scope = parts_lower[idx + 1]
            app_dir = parts_lower[idx + 2]
            if scope in ("local", "roaming", "locallow") and app_dir == "jarvis":
                raise PathBoundaryError(
                    f"Path '{norm}' references an AppData Jarvis directory, which is forbidden."
                )
            if (
                scope == "local"
                and app_dir == "programs"
                and idx + 3 < len(parts_lower)
                and parts_lower[idx + 3] == "jarvis"
            ):
                raise PathBoundaryError(
                    f"Path '{norm}' references an AppData Jarvis directory, which is forbidden."
                )

    if require_within_bridge and not _is_within(norm, root):
        raise PathBoundaryError(
            f"Path '{norm}' must remain inside JarvisBridge root '{root}'."
        )

    return norm


class ServiceConfig(BaseModel):
    """Loopback HTTP service settings."""

    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8765, ge=1024, le=65535)
    request_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)

    @field_validator("host")
    @classmethod
    def validate_loopback_host(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in LOOPBACK_HOSTS:
            raise ValueError(
                f"Service host must be loopback ({', '.join(sorted(LOOPBACK_HOSTS))}), got '{value}'."
            )
        return normalized


class LoggingConfig(BaseModel):
    """JSONL structured logging settings confined to JarvisBridge."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_file: Path = Field(default=Path("logs/bridge.jsonl"))
    max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=100 * 1024 * 1024)
    backup_count: int = Field(default=5, ge=1, le=30)


class CredentialsConfig(BaseModel):
    """Windows Credential Manager store settings (Phase 0 stub)."""

    namespace: str = Field(default="JarvisBridge", min_length=3, max_length=64)
    mode: Literal["stub", "windows_vault", "memory"] = "stub"

    @field_validator("namespace")
    @classmethod
    def validate_namespace(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith("JarvisBridge"):
            raise ValueError("Credential namespace must be scoped under 'JarvisBridge'.")
        return cleaned


class PathGuardConfig(BaseModel):
    """Path isolation configuration for bridge-owned and user-approved files."""

    allowed_roots: list[Path] = Field(default_factory=lambda: [Path("workspace")])
    user_approved_roots: list[Path] = Field(default_factory=list)


class ApprovalConfig(BaseModel):
    """Per-action approval gate configuration."""

    ttl_seconds: int = Field(default=300, ge=30, le=3600)
    max_pending: int = Field(default=100, ge=10, le=1000)


class ResilienceConfig(BaseModel):
    """Retry/backoff and circuit-breaker configuration."""

    max_attempts: int = Field(default=3, ge=1, le=6)
    base_delay_s: float = Field(default=0.2, ge=0.0, le=5.0)
    max_delay_s: float = Field(default=2.0, ge=0.05, le=30.0)
    failure_threshold: int = Field(default=3, ge=1, le=20)
    recovery_timeout_s: float = Field(default=30.0, ge=1.0, le=300.0)


class GmailConfig(BaseModel):
    """Safe Gmail adapter settings (read/search/draft; send/delete gated)."""

    enabled: bool = True
    transport: Literal["cli", "oauth_rest", "mock"] = "cli"
    account: str = Field(default="default", min_length=1, max_length=128)
    cli_path: str | None = Field(default=None)
    max_results_cap: int = Field(default=20, ge=1, le=50)
    cli_timeout_s: float = Field(default=15.0, gt=0.5, le=60.0)


class OutlookConfig(BaseModel):
    """Safe Outlook adapter settings (Microsoft Graph or mock)."""

    enabled: bool = True
    transport: Literal["graph_rest", "mock"] = "graph_rest"
    account: str = Field(default="default", min_length=1, max_length=128)
    max_results_cap: int = Field(default=20, ge=1, le=50)
    timeout_s: float = Field(default=15.0, gt=0.5, le=60.0)


class WhatsAppConfig(BaseModel):
    """Safe WhatsApp adapter skeleton (status + approval-gated drafts; no auto-send)."""

    enabled: bool = True
    transport: Literal["cloud_api", "mock"] = "cloud_api"
    account: str = Field(default="default", min_length=1, max_length=128)
    phone_number_id: str = Field(default="", max_length=64)
    timeout_s: float = Field(default=15.0, gt=0.5, le=60.0)


class FilesConfig(BaseModel):
    """Strictly scoped Files adapter configuration."""

    enabled: bool = True
    max_read_bytes: int = Field(default=262_144, ge=1024, le=5_242_880)
    max_search_results: int = Field(default=50, ge=1, le=200)


class ScreenConfig(BaseModel):
    """Read-only Screen adapter configuration."""

    enabled: bool = True
    capture_dir: Path = Field(default=Path("workspace/captures"))
    allow_capture_file: bool = True


class CoreLlmConfig(BaseModel):
    """LLM routing configuration (Ollama primary -> OpenRouter -> Gemini)."""

    primary: Literal["ollama", "openrouter", "gemini"] = "ollama"
    ollama_base: str = Field(
        default_factory=lambda: os.environ.get("JARVIS_CORE_OLLAMA_BASE", "http://127.0.0.1:11434/v1")
    )
    ollama_model: str = Field(
        default_factory=lambda: os.environ.get("JARVIS_CORE_OLLAMA_MODEL", "llama3.2:3b")
    )
    embed_model: str = Field(
        default_factory=lambda: os.environ.get("JARVIS_CORE_EMBED_MODEL", "nomic-embed-text")
    )
    openrouter_model: str = Field(
        default_factory=lambda: os.environ.get("JARVIS_CORE_OPENROUTER_MODEL", "openrouter/free")
    )
    gemini_model: str = Field(
        default_factory=lambda: os.environ.get("JARVIS_CORE_GEMINI_MODEL", "gemini-2.5-flash")
    )
    timeout_s: float = Field(default=15.0, ge=0.1, le=120.0)
    max_retries: int = Field(default=3, ge=0, le=6)


class CoreLoopConfig(BaseModel):
    """Per-run execution budgets and circuit breaker settings."""

    max_turns: int = Field(default=12, ge=1, le=50)
    max_tokens: int = Field(default=20_000, ge=500, le=200_000)
    max_seconds: float = Field(default=120.0, gt=1.0, le=1800.0)
    circuit_breaker_failures: int = Field(default=2, ge=1, le=10)


class CoreSuggestionsConfig(BaseModel):
    """Proactive nudge scoring, rate limits, and quiet hours."""

    threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    min_gap_min: int = Field(default=20, ge=0, le=240)
    quiet_hours: str = Field(default="22:00-07:00")


class CoreVoiceConfig(BaseModel):
    """Local TTS voice output configuration."""

    provider: Literal["auto", "omnivoice", "sapi", "log_only"] = "auto"
    enabled: bool = True
    omnivoice_url: str = Field(
        default_factory=lambda: os.environ.get("JARVIS_CORE_OMNIVOICE_URL", "http://127.0.0.1:8780")
    )


class CoreConfig(BaseModel):
    """Jarvis Core autonomy layer configuration."""

    enabled: bool = True
    db_path: Path = Field(default=Path("data/core.db"))
    audit_log_path: Path = Field(default=Path("data/audit.jsonl"))
    scheduler_db_path: Path = Field(default=Path("data/scheduler.db"))
    brief_dir: Path = Field(default=Path("data/briefs"))
    mirror_brief_to_second_brain: bool = False
    auto_import_jarvis_memory: bool = True
    stop_file: Path = Field(default=Path("STOP"))
    extra_stop_files: list[Path] = Field(
        default_factory=lambda: [Path(r"C:\Users\jishn\JarvisCore\STOP")]
    )
    kill_poll_interval_s: float = Field(default=0.1, ge=0.02, le=1.0)
    second_brain_root: Path = Field(
        default=Path(r"C:\Users\jishn\OneDrive\Documents\Pictures\Desktop\jishn OS")
    )
    jarvis_data_dir: Path = Field(default=Path(r"C:\Users\jishn\Jarvis\Data"))
    llm: CoreLlmConfig = Field(default_factory=CoreLlmConfig)
    loop: CoreLoopConfig = Field(default_factory=CoreLoopConfig)
    suggestions: CoreSuggestionsConfig = Field(default_factory=CoreSuggestionsConfig)
    voice: CoreVoiceConfig = Field(default_factory=CoreVoiceConfig)


class BridgeConfig(BaseModel):
    """Top-level JarvisBridge configuration."""

    bridge_root: Path = Field(default_factory=default_bridge_root)
    service: ServiceConfig = Field(default_factory=ServiceConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    credentials: CredentialsConfig = Field(default_factory=CredentialsConfig)
    approval: ApprovalConfig = Field(default_factory=ApprovalConfig)
    resilience: ResilienceConfig = Field(default_factory=ResilienceConfig)
    gmail: GmailConfig = Field(default_factory=GmailConfig)
    outlook: OutlookConfig = Field(default_factory=OutlookConfig)
    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    files: FilesConfig = Field(default_factory=FilesConfig)
    screen: ScreenConfig = Field(default_factory=ScreenConfig)
    path_guard: PathGuardConfig = Field(default_factory=PathGuardConfig)
    core: CoreConfig = Field(default_factory=CoreConfig)

    @model_validator(mode="after")
    def validate_all_paths(self) -> BridgeConfig:
        root = assert_path_allowed(self.bridge_root, require_within_bridge=False)
        self.bridge_root = root

        log_path = self.logging.log_file
        if not log_path.is_absolute():
            log_path = root / log_path
        self.logging.log_file = assert_path_allowed(
            log_path, bridge_root=root, require_within_bridge=True
        )

        capture_path = self.screen.capture_dir
        if not capture_path.is_absolute():
            capture_path = root / capture_path
        self.screen.capture_dir = assert_path_allowed(
            capture_path, bridge_root=root, require_within_bridge=True
        )

        validated_roots: list[Path] = []
        for entry in self.path_guard.allowed_roots:
            candidate = entry if entry.is_absolute() else (root / entry)
            validated_roots.append(
                assert_path_allowed(
                    candidate, bridge_root=root, require_within_bridge=True
                )
            )
        self.path_guard.allowed_roots = validated_roots

        approved_external: list[Path] = []
        home_norm = _normalize_win_path(Path.home())
        for entry in self.path_guard.user_approved_roots:
            if not entry.is_absolute():
                raise PathBoundaryError(
                    f"user_approved_roots entry '{entry}' must be an explicit absolute path."
                )
            norm = assert_path_allowed(entry, bridge_root=root, require_within_bridge=False)
            # Refuse broad roots (drive root or user profile root) to keep blast radius narrow.
            if norm == Path(norm.anchor) or norm == home_norm:
                raise PathBoundaryError(
                    f"user_approved_roots entry '{norm}' is too broad; pick a specific subfolder."
                )
            approved_external.append(norm)
        self.path_guard.user_approved_roots = approved_external

        # Validate Jarvis Core paths (contained within bridge_root for writable runtime files).
        core_db = self.core.db_path
        if not core_db.is_absolute():
            core_db = root / core_db
        self.core.db_path = assert_path_allowed(
            core_db, bridge_root=root, require_within_bridge=True
        )

        core_audit = self.core.audit_log_path
        if not core_audit.is_absolute():
            core_audit = root / core_audit
        self.core.audit_log_path = assert_path_allowed(
            core_audit, bridge_root=root, require_within_bridge=True
        )

        core_sched = self.core.scheduler_db_path
        if not core_sched.is_absolute():
            core_sched = root / core_sched
        self.core.scheduler_db_path = assert_path_allowed(
            core_sched, bridge_root=root, require_within_bridge=True
        )

        core_briefs = self.core.brief_dir
        if not core_briefs.is_absolute():
            core_briefs = root / core_briefs
        self.core.brief_dir = assert_path_allowed(
            core_briefs, bridge_root=root, require_within_bridge=True
        )

        core_stop = self.core.stop_file
        if not core_stop.is_absolute():
            core_stop = root / core_stop
        self.core.stop_file = assert_path_allowed(
            core_stop, bridge_root=root, require_within_bridge=True
        )

        validated_extra_stops: list[Path] = []
        for entry in self.core.extra_stop_files:
            validated_extra_stops.append(
                assert_path_allowed(entry, bridge_root=root, require_within_bridge=False)
            )
        self.core.extra_stop_files = validated_extra_stops

        self.core.second_brain_root = assert_path_allowed(
            self.core.second_brain_root, bridge_root=root, require_within_bridge=False
        )
        # jarvis_data_dir is strictly read-only metadata root (settings/memory/mcp only);
        # normalize without modifying or opening write paths into C:\Users\jishn\Jarvis.
        self.core.jarvis_data_dir = _normalize_win_path(self.core.jarvis_data_dir)
        return self


def load_config(config_path: Path | str | None = None) -> BridgeConfig:
    """Load BridgeConfig from an optional TOML file, or return validated defaults."""
    if config_path is None:
        return BridgeConfig()

    resolved = assert_path_allowed(config_path, require_within_bridge=False)
    with resolved.open("rb") as fh:
        raw = tomllib.load(fh)
    return BridgeConfig.model_validate(raw)
