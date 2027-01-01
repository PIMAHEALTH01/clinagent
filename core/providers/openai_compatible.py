"""OpenAI-compatible chat-completions adapter and provider settings."""
from __future__ import annotations

import os
import json
import math
from threading import Lock
from time import monotonic, sleep
from dataclasses import dataclass, field
from typing import Any

from dotenv import load_dotenv

from .retry import retry_hint

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "openrouter/free"
DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"


class LLMError(RuntimeError):
    """Sanitized error with machine-readable retry information."""

    def __init__(self, message, *, status_code=None, retry_after=None,
                 retryable=False, attempts=1):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = retryable
        self.attempts = attempts


class JSONCompletion(dict):
    """Dict-compatible parsed output with transport provenance."""

    def __init__(self, data, *, model_used=None, attempts=1):
        super().__init__(data)
        self.model_used = model_used
        self.attempts = attempts


@dataclass(frozen=True)
class ProviderToolCall:
    name: str
    arguments: str


@dataclass(frozen=True)
class ProviderCompletion:
    content: str | None
    tool_calls: list[ProviderToolCall]
    model_used: str | None = None
    attempts: int = 1


@dataclass(frozen=True)
class LLMSettings:
    provider: str
    api_key: str = field(repr=False)
    model: str
    base_url: str | None
    key_variable: str

    @classmethod
    def from_env(cls) -> LLMSettings:
        load_dotenv()
        provider = os.getenv("LLM_PROVIDER", "openrouter").strip().lower()
        if provider == "openrouter":
            key_variable = "OPENROUTER_API_KEY"
            model_variable = "OPENROUTER_MODEL"
            default_model = DEFAULT_OPENROUTER_MODEL
            base_url = OPENROUTER_BASE_URL
        elif provider == "openai":
            key_variable = "OPENAI_API_KEY"
            model_variable = "OPENAI_MODEL"
            default_model = DEFAULT_OPENAI_MODEL
            base_url = None
        else:
            raise ValueError(
                "LLM_PROVIDER must be either 'openrouter' or 'openai'.")

        api_key = os.getenv(key_variable, "").strip()
        if provider == "openai" and not api_key:
            api_key = os.getenv("OPEN_AI_KEY", "").strip()
        model = os.getenv(model_variable, "").strip() or default_model
        return cls(provider, api_key, model, base_url, key_variable)

    def model_for(self, stage: str | None = None) -> str:
        model = os.getenv(stage, "").strip() if stage else ""
        model = model or self.model
        if not model:
            raise ValueError("The configured LLM model cannot be empty.")
        return self.normalize_model(model)

    def normalize_model(self, model: str) -> str:
        model = model.strip()
        if self.provider != "openrouter":
            return model
        if "/" not in model:
            model = f"openai/{model}"
        if not all(model.split("/")):
            raise ValueError(
                "OpenRouter model IDs must use provider/model format."
            )
        return model


class OpenAICompatibleProvider:
    """Chat Completions adapter shared by OpenAI and OpenRouter."""

    def __init__(self, settings: LLMSettings, *, client: Any = None):
        if not settings.api_key:
            raise LLMError(
                f"API key not configured. Set {settings.key_variable}."
            )
        external_client = client is not None
        if client is None:
            from openai import OpenAI

            options: dict[str, Any] = {
                "api_key": settings.api_key,
                "timeout": 60.0,
            }
            if settings.base_url:
                options["base_url"] = settings.base_url
            client = OpenAI(**options)
        self._settings = settings
        self._client = client
        self._json_client = client if external_client else client.with_options(
            max_retries=0)
        self._cooldown_lock = Lock()
        self._cooldowns = {}

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
    ) -> str:
        completion = self._create_completion(
            messages, model=model, temperature=temperature
        )
        content = completion.content
        if not isinstance(content, str) or not content.strip():
            raise LLMError(
                f"{self._settings.provider} returned no usable text.")
        return content.strip()

    def complete_json(
        self, messages: list[dict[str, str]], *, model: str | None = None,
        max_tokens: int = 4000,
    ) -> dict:
        completion = self._create_completion(
            messages, model=model, temperature=0.0, json_mode=True,
            max_tokens=max_tokens,
        )
        try:
            result = json.loads(completion.content or "")
        except (TypeError, ValueError):
            raise LLMError("Provider returned invalid JSON.",
                           attempts=completion.attempts) from None
        if not isinstance(result, dict):
            raise LLMError(
                "Provider returned a non-object JSON response.", attempts=completion.attempts)
        return JSONCompletion(result, model_used=completion.model_used, attempts=completion.attempts)

    def complete_with_tools(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        tools: list[dict],
        tool_choice: str,
    ) -> ProviderCompletion:
        return self._create_completion(
            messages,
            model=model,
            tools=tools,
            tool_choice=tool_choice,
        )

    def _create_completion(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        json_mode: bool = False,
        max_tokens: int | None = None,
    ) -> ProviderCompletion:

        model_id = (
            self._settings.model_for()
            if model is None
            else self._settings.normalize_model(model)
        )

        request: dict[str, Any] = {"model": model_id, "messages": messages}
        if temperature is not None:
            request["temperature"] = temperature
        if json_mode:
            request["response_format"] = {"type": "json_object"}
            request["timeout"] = 35.0
        if max_tokens is not None:
            request["max_tokens"] = max_tokens
        if tools is not None:
            request["tools"] = tools
            request["tool_choice"] = tool_choice
        if json_mode:
            response, attempts = self._request_json(request, model_id)
        else:
            attempts = 1
            try:
                response = self._client.chat.completions.create(**request)
            except Exception as exc:
                raise self._safe_error(
                    exc, retry_hint(exc), attempts) from None

        choices = getattr(response, "choices", None)
        finish_reason = (
            getattr(choices[0], "finish_reason", None) if choices else None
        )
        if json_mode and finish_reason == "length":
            raise LLMError(
                "Provider JSON response hit the token limit "
                f"(finish_reason=length, max_tokens={max_tokens}).",
                attempts=attempts,
            )
        if json_mode and finish_reason == "content_filter":
            raise LLMError(
                "Provider blocked the JSON response "
                "(finish_reason=content_filter).",
                attempts=attempts,
            )
        message = choices[0].message if choices else None
        content = getattr(message, "content", None)
        raw_tool_calls = getattr(message, "tool_calls", None) or []
        tool_calls = [
            ProviderToolCall(
                name=call.function.name,
                arguments=call.function.arguments,
            )
            for call in raw_tool_calls
        ]
        actual_model = getattr(response, "model", None)
        actual_model = actual_model if isinstance(
            actual_model, str) else model_id
        return ProviderCompletion(content, tool_calls, actual_model, attempts)

    def _safe_error(self, exc, hint, attempts):
        status = hint.status_code
        detail = f" (HTTP {status})" if status is not None else ""
        message = f"{self._settings.provider} request failed{detail} ({type(exc).__name__})."
        if status == 429:
            if hint.delay is not None:
                message += f" Retry after {math.ceil(hint.delay)} seconds."
            if not hint.retryable:
                message += " Request cannot be retried unchanged."
            message += " Check model availability or account quota."
        return LLMError(message, status_code=status, retry_after=hint.delay,
                        retryable=hint.retryable, attempts=attempts)

    def _request_json(self, request, model_id):
        with self._cooldown_lock:
            remaining = self._cooldowns.get(model_id, 0.0) - monotonic()
        if remaining > 0:
            raise LLMError(
                f"{self._settings.provider} model is in rate-limit cooldown "
                f"(HTTP 429). Retry after {math.ceil(remaining)} seconds.",
                status_code=429, retry_after=remaining, retryable=True, attempts=0)
        for attempt in (1, 2):
            try:
                return self._json_client.chat.completions.create(**request), attempt
            except Exception as exc:
                hint = retry_hint(exc)
                error = self._safe_error(exc, hint, attempt)
                delay = hint.delay if hint.delay is not None else 0.75
                can_retry = attempt == 1 and hint.retryable and delay <= 2.0
                if hint.status_code == 429:
                    cooldown = delay if can_retry or hint.delay is not None else 15.0
                    if not hint.retryable:
                        cooldown = 0.0
                    with self._cooldown_lock:
                        self._cooldowns[model_id] = max(
                            self._cooldowns.get(model_id, 0.0), monotonic() + cooldown)
                if not can_retry:
                    raise error from None
                sleep(delay)
        raise AssertionError("Unreachable retry state")
