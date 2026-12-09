"""Multi-provider LLM client: Ollama primary -> OpenRouter -> Gemini with 429 backoff."""

from __future__ import annotations

import json
import os
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from jarvis_bridge.config import CoreLlmConfig
from jarvis_bridge.core.audit import AuditLogger
from jarvis_bridge.credentials import CredentialStore, CredentialTarget

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


class LlmError(RuntimeError):
    """Raised when all configured LLM providers fail or return invalid output."""

    def __init__(self, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.rate_limited = rate_limited


@dataclass(frozen=True)
class LlmResponse:
    """Normalized LLM completion response."""

    text: str
    provider: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    repaired: bool = False


HttpPostFn = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, Any], dict[str, str]]]


def _default_http_post(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_s: float,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    with httpx.Client(timeout=timeout_s) as client:
        resp = client.post(url, headers=headers, json=payload)
        try:
            body = resp.json() if resp.content else {}
        except ValueError:
            body = {"raw": resp.text[:500]}
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status_code, body if isinstance(body, dict) else {"data": body}, resp_headers


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    cleaned = raw_text.strip()
    match = _CODE_FENCE_RE.match(cleaned)
    if match:
        cleaned = match.group(1).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise TypeError("Expected JSON object at top level.")
    return parsed


class LlmClient:
    """Resilient LLM client routing Ollama -> OpenRouter -> Gemini."""

    def __init__(
        self,
        *,
        config: CoreLlmConfig | None = None,
        credential_store: CredentialStore | None = None,
        audit_logger: AuditLogger | None = None,
        http_post: HttpPostFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config or CoreLlmConfig()
        self.credential_store = credential_store
        self.audit_logger = audit_logger
        self._http_post = http_post or _default_http_post
        self._sleep = sleep_fn
        self.provider_health: dict[str, str] = {
            "ollama": "unknown",
            "openrouter": "unknown",
            "gemini": "unknown",
        }

    def _provider_chain(self) -> list[str]:
        all_providers = ["ollama", "openrouter", "gemini"]
        chain = [self.config.primary]
        for p in all_providers:
            if p not in chain:
                chain.append(p)
        return chain

    def _get_secret(self, env_names: tuple[str, ...], adapter_key: str) -> str | None:
        for name in env_names:
            val = os.environ.get(name, "").strip()
            if val:
                return val
        if self.credential_store is not None:
            info = self.credential_store.backend_info()
            if info.get("mutating_ops_enabled"):
                target = CredentialTarget(adapter=adapter_key, account="default", namespace="JarvisBridge")
                val = self.credential_store.get_secret(target)
                if val:
                    return val.strip()
        return None

    def _build_request(
        self,
        provider: str,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
        json_mode: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any], str]:
        if provider == "ollama":
            base = self.config.ollama_base.rstrip("/")
            url = f"{base}/chat/completions"
            payload: dict[str, Any] = {
                "model": self.config.ollama_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "max_tokens": max_tokens,
                "stream": False,
            }
            if json_mode:
                payload["format"] = "json"
            return url, {"Content-Type": "application/json"}, payload, self.config.ollama_model

        if provider == "openrouter":
            api_key = self._get_secret(("OPENROUTER_API_KEY",), "openrouter")
            if not api_key:
                self.provider_health["openrouter"] = "auth_missing"
                raise PermissionError("OPENROUTER_API_KEY missing")
            url = "https://openrouter.ai/api/v1/chat/completions"
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": self.config.openrouter_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "max_tokens": max_tokens,
            }
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            return url, headers, payload, self.config.openrouter_model

        if provider == "gemini":
            api_key = self._get_secret(("GEMINI_API_KEY", "GOOGLE_API_KEY"), "gemini")
            if not api_key:
                self.provider_health["gemini"] = "auth_missing"
                raise PermissionError("GEMINI_API_KEY missing")
            model = self.config.gemini_model
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                f"?key={api_key}"
            )
            gen_cfg: dict[str, Any] = {"maxOutputTokens": max_tokens}
            if json_mode:
                gen_cfg["responseMimeType"] = "application/json"
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_cfg,
            }
            return url, {"Content-Type": "application/json"}, payload, model

        raise ValueError(f"Unknown provider: {provider}")

    @staticmethod
    def _parse_provider_body(provider: str, body: dict[str, Any], model: str) -> LlmResponse:
        if provider in ("ollama", "openrouter"):
            choices = body.get("choices") or []
            if not choices:
                raise ValueError(f"{provider} returned empty choices")
            msg = choices[0].get("message", {})
            content = str(msg.get("content", "")).strip()
            usage = body.get("usage") or {}
            return LlmResponse(
                text=content,
                provider=provider,
                model=model,
                tokens_in=int(usage.get("prompt_tokens", 0) or 0),
                tokens_out=int(usage.get("completion_tokens", 0) or 0),
            )

        candidates = body.get("candidates") or []
        if not candidates:
            raise ValueError("gemini returned empty candidates")
        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(str(p.get("text", "")) for p in parts).strip()
        usage = body.get("usageMetadata") or {}
        return LlmResponse(
            text=text,
            provider="gemini",
            model=model,
            tokens_in=int(usage.get("promptTokenCount", 0) or 0),
            tokens_out=int(usage.get("candidatesTokenCount", 0) or 0),
        )

    def _call_provider_with_retry(
        self,
        provider: str,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
        json_mode: bool,
        deadline: float,
    ) -> LlmResponse:
        url, headers, payload, model = self._build_request(
            provider,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        attempts = 1 + max(0, self.config.max_retries)
        last_err: str = "unknown error"
        saw_rate_limit = False

        for attempt in range(1, attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError(f"{provider} exceeded per-call time budget")
            call_timeout = min(self.config.timeout_s, remaining)
            try:
                status, body, resp_headers = self._http_post(url, headers, payload, call_timeout)
                if status == 429:
                    saw_rate_limit = True
                    self.provider_health[provider] = "rate_limited"
                    last_err = f"HTTP 429 rate limited from {provider}"
                    if attempt < attempts:
                        retry_after = resp_headers.get("retry-after")
                        delay = min(
                            2.0,
                            float(retry_after)
                            if retry_after and retry_after.replace(".", "", 1).isdigit()
                            else 0.15 * (2 ** (attempt - 1)),
                        )
                        jitter = delay * 0.2 * random.uniform(0.0, 1.0)
                        wait_for = min(delay + jitter, max(0.0, deadline - time.monotonic()))
                        if wait_for > 0:
                            self._sleep(wait_for)
                        continue
                    raise LlmError(last_err, rate_limited=True)
                if status >= 500:
                    self.provider_health[provider] = "error"
                    last_err = f"HTTP {status} from {provider}"
                    if attempt < attempts:
                        wait_for = min(0.1 * (2 ** (attempt - 1)), max(0.0, deadline - time.monotonic()))
                        if wait_for > 0:
                            self._sleep(wait_for)
                        continue
                    raise LlmError(last_err)
                if status >= 400:
                    self.provider_health[provider] = "error"
                    raise LlmError(f"HTTP {status} from {provider}")

                parsed = self._parse_provider_body(provider, body, model)
                self.provider_health[provider] = "online"
                return parsed
            except (httpx.HTTPError, OSError, TimeoutError) as exc:
                self.provider_health[provider] = "offline"
                last_err = str(exc) or type(exc).__name__
                if attempt < attempts:
                    wait_for = min(0.1 * attempt, max(0.0, deadline - time.monotonic()))
                    if wait_for > 0:
                        self._sleep(wait_for)
                    continue
                raise LlmError(f"{provider} unreachable: {last_err}") from exc

        raise LlmError(last_err, rate_limited=saw_rate_limit)

    def complete(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1024,
        max_time_s: float | None = None,
        json_mode: bool = False,
    ) -> LlmResponse:
        """Complete prompt across the provider fallback chain."""
        budget_s = max_time_s if max_time_s is not None else self.config.timeout_s * 2.0
        deadline = time.monotonic() + max(0.2, budget_s)
        errors: list[str] = []
        any_rate_limited = False

        for provider in self._provider_chain():
            if time.monotonic() >= deadline:
                errors.append(f"{provider}:time_budget_exceeded")
                break
            try:
                return self._call_provider_with_retry(
                    provider,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_tokens=max_tokens,
                    json_mode=json_mode,
                    deadline=deadline,
                )
            except PermissionError as exc:
                errors.append(f"{provider}:{exc}")
            except LlmError as exc:
                if exc.rate_limited:
                    any_rate_limited = True
                errors.append(f"{provider}:{exc}")
            except (TimeoutError, ValueError) as exc:
                errors.append(f"{provider}:{exc}")

        summary = "; ".join(errors) if errors else "no providers configured"
        if self.audit_logger is not None:
            self.audit_logger.record(
                actor="llm",
                action="llm_all_providers_failed",
                payload={"errors": errors, "provider_health": dict(self.provider_health)},
                result="rate_limited" if any_rate_limited else "error",
            )
        raise LlmError(f"All LLM providers failed: {summary}", rate_limited=any_rate_limited)

    def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 1024,
        max_time_s: float | None = None,
    ) -> tuple[dict[str, Any], LlmResponse]:
        """Request strict JSON with at most one automatic repair attempt."""
        resp = self.complete(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=max_tokens,
            max_time_s=max_time_s,
            json_mode=True,
        )
        try:
            return _extract_json_object(resp.text), resp
        except (json.JSONDecodeError, ValueError, TypeError) as first_err:
            repair_prompt = (
                f"Your previous output was not valid JSON ({first_err}). "
                f"Return ONLY valid JSON for the original request.\n"
                f"Previous output:\n{resp.text[:800]}"
            )
            repaired_resp = self.complete(
                system_prompt=system_prompt,
                user_prompt=repair_prompt,
                max_tokens=max_tokens,
                max_time_s=max_time_s,
                json_mode=True,
            )
            try:
                parsed = _extract_json_object(repaired_resp.text)
            except (json.JSONDecodeError, ValueError, TypeError) as second_err:
                if self.audit_logger is not None:
                    self.audit_logger.record(
                        actor="llm",
                        action="llm_json_parse_failed",
                        payload={"provider": repaired_resp.provider, "error": str(second_err)},
                        result="error",
                    )
                raise LlmError(f"Invalid JSON after repair attempt: {second_err}") from second_err

            combined = LlmResponse(
                text=repaired_resp.text,
                provider=repaired_resp.provider,
                model=repaired_resp.model,
                tokens_in=resp.tokens_in + repaired_resp.tokens_in,
                tokens_out=resp.tokens_out + repaired_resp.tokens_out,
                repaired=True,
            )
            return parsed, combined
