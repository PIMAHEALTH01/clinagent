"""Provider contract and application-level LLM configuration."""
from __future__ import annotations

from typing import Protocol

from .providers.openai_compatible import (
    LLMSettings,
    OpenAICompatibleProvider,
    ProviderCompletion,
)


class LLMProvider(Protocol):
    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
    ) -> str: ...

    def complete_json(
        self, messages: list[dict[str, str]], *, model: str | None = None,
        max_tokens: int = 4000,
    ) -> dict: ...

    def complete_with_tools(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        tools: list[dict],
        tool_choice: str,
    ) -> ProviderCompletion: ...


def configured_provider() -> LLMProvider | None:
    settings = LLMSettings.from_env()
    if not settings.api_key:
        return None
    return OpenAICompatibleProvider(settings)


def llm_is_configured() -> bool:
    return bool(LLMSettings.from_env().api_key)


def configured_model(stage: str | None = None) -> str:
    return LLMSettings.from_env().model_for(stage)


def configured_provider_name() -> str:
    return LLMSettings.from_env().provider


def configured_key_variable() -> str:
    return LLMSettings.from_env().key_variable
