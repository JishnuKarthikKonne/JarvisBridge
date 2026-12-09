"""Local TTS voice output adapter: VoiceStudio/OmniVoice -> Windows SAPI -> log-only."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import httpx

from jarvis_bridge.config import CoreVoiceConfig
from jarvis_bridge.core.audit import AuditLogger


class VoiceEngine:
    """Speaks briefs/nudges locally; never claims spoken unless audio output succeeded."""

    def __init__(
        self,
        *,
        config: CoreVoiceConfig | None = None,
        audit: AuditLogger | None = None,
        omnivoice_post: Callable[[str, str], bool] | None = None,
        sapi_speak: Callable[[str], bool] | None = None,
    ) -> None:
        self.config = config or CoreVoiceConfig()
        self.audit = audit
        self._omnivoice_post = omnivoice_post or self._default_omnivoice_post
        self._sapi_speak = sapi_speak or self._default_sapi_speak

    @staticmethod
    def _default_omnivoice_post(base_url: str, text: str) -> bool:
        url = base_url.rstrip("/") + "/speak"
        try:
            with httpx.Client(timeout=1.0) as client:
                resp = client.post(url, json={"text": text})
                return 200 <= resp.status_code < 300
        except (httpx.HTTPError, OSError):
            return False

    @staticmethod
    def _default_sapi_speak(text: str) -> bool:
        if sys.platform != "win32":
            return False
        env = os.environ.copy()
        env["JARVIS_SPEAK_TEXT"] = text
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.Rate = 1; "
            "$s.Speak($env:JARVIS_SPEAK_TEXT)"
        )
        run_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10.0,
                env=env,
                check=False,
                **run_kwargs,
            )
            return proc.returncode == 0
        except (subprocess.SubprocessError, OSError):
            return False

    def speak(self, text: str) -> dict[str, Any]:
        """Attempt local TTS according to config; fall back cleanly without lying."""
        cleaned = text.strip()
        if not cleaned:
            return {"spoken": False, "provider": "none", "reason": "empty_text"}

        if not self.config.enabled or self.config.provider == "log_only":
            res = {
                "spoken": False,
                "provider": "log_only",
                "text": cleaned,
                "reason": "voice_disabled_or_log_only",
            }
            if self.audit is not None:
                self.audit.record(actor="voice", action="speak", payload=res, result="logged_only")
            return res

        order = (
            ["omnivoice", "sapi"]
            if self.config.provider == "auto"
            else [self.config.provider]
        )
        for prov in order:
            if prov == "omnivoice" and self._omnivoice_post(self.config.omnivoice_url, cleaned):
                res = {"spoken": True, "provider": "omnivoice", "text": cleaned}
                if self.audit is not None:
                    self.audit.record(actor="voice", action="speak", payload=res, result="spoken")
                return res
            if prov == "sapi" and self._sapi_speak(cleaned):
                res = {"spoken": True, "provider": "sapi", "text": cleaned}
                if self.audit is not None:
                    self.audit.record(actor="voice", action="speak", payload=res, result="spoken")
                return res

        fallback = {
            "spoken": False,
            "provider": "log_only",
            "text": cleaned,
            "reason": "all_tts_providers_unavailable",
        }
        if self.audit is not None:
            self.audit.record(actor="voice", action="speak", payload=fallback, result="logged_only")
        return fallback
