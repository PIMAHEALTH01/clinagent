"""OpenAI-compatible chat-completions adapter and provider settings."""
from __future__ import annotations

import os
import json
from dataclasses import dataclass, field
from typing import Any

from dotenv import load_dotenv

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_MODEL = "openrouter/free"
DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"


class LLMError(RuntimeError):
    """An LLM request failed or did not return usable text."""


@dataclass(frozen=True)
class ProviderToolCall:
    name: str
    arguments: str


@dataclass(frozen=True)
class ProviderCompletion:
    content: str | None
    tool_calls: list[ProviderToolCall]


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
            raise LLMError("Provider returned invalid JSON.") from None
        if not isinstance(result, dict):
            raise LLMError("Provider returned a non-object JSON response.")
        return result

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
        try:
            response = self._client.chat.completions.create(**request)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            detail = f" (HTTP {status})" if isinstance(status, int) else ""
            error_type = type(exc).__name__
            raise LLMError(
                f"{self._settings.provider} request failed{detail} "
                f"({error_type})."
            ) from None

        choices = getattr(response, "choices", None)
        finish_reason = (
            getattr(choices[0], "finish_reason", None) if choices else None
        )
        if json_mode and finish_reason == "length":
            raise LLMError(
                "Provider JSON response hit the token limit "
                f"(finish_reason=length, max_tokens={max_tokens})."
            )
        if json_mode and finish_reason == "content_filter":
            raise LLMError(
                "Provider blocked the JSON response "
                "(finish_reason=content_filter)."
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
        return ProviderCompletion(content, tool_calls)
