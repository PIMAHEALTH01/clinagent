import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.llm import refine_query, summarize_studies_json
from core.llm_provider import configured_model, configured_provider
from core.providers.openai_compatible import (
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENROUTER_MODEL,
    OPENROUTER_BASE_URL,
    LLMError,
    LLMSettings,
    OpenAICompatibleProvider,
)


class ProviderConfigurationTests(unittest.TestCase):
    def test_openrouter_is_default_and_uses_its_own_key(self):
        with patch.dict(
            os.environ,
            {"OPENROUTER_API_KEY": "router-key", "OPENAI_API_KEY": "openai-key"},
            clear=True,
        ), patch("core.providers.openai_compatible.load_dotenv"):
            settings = LLMSettings.from_env()

        self.assertEqual(settings.provider, "openrouter")
        self.assertEqual(settings.api_key, "router-key")
        self.assertEqual(settings.model_for(), DEFAULT_OPENROUTER_MODEL)
        self.assertEqual(DEFAULT_OPENROUTER_MODEL, "openrouter/free")
        self.assertEqual(settings.base_url, OPENROUTER_BASE_URL)
        self.assertNotIn("router-key", repr(settings))

    def test_openai_can_be_selected_with_legacy_key_name(self):
        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "openai", "OPEN_AI_KEY": "legacy-key"},
            clear=True,
        ), patch("core.providers.openai_compatible.load_dotenv"):
            settings = LLMSettings.from_env()

        self.assertEqual(settings.provider, "openai")
        self.assertEqual(settings.api_key, "legacy-key")
        self.assertEqual(settings.model_for(), DEFAULT_OPENAI_MODEL)
        self.assertIsNone(settings.base_url)

    def test_stage_model_override_is_used(self):
        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "openrouter",
                "OPENROUTER_MODEL": "provider/default",
                "CHUNK_SUMMARIZER_MODEL": "provider/chunk",
            },
            clear=True,
        ), patch("core.providers.openai_compatible.load_dotenv"):
            self.assertEqual(
                configured_model("CHUNK_SUMMARIZER_MODEL"), "provider/chunk"
            )

    def test_legacy_openai_model_overrides_work_with_openrouter(self):
        with patch.dict(
            os.environ,
            {
                "LLM_PROVIDER": "openrouter",
                "OPENROUTER_MODEL": DEFAULT_OPENROUTER_MODEL,
                "FINAL_SUMMARIZER_MODEL": "gpt-4.1-mini",
                "CHUNK_SUMMARIZER_MODEL": "gpt-3.5-turbo",
            },
            clear=True,
        ), patch("core.providers.openai_compatible.load_dotenv"):
            self.assertEqual(
                configured_model("FINAL_SUMMARIZER_MODEL"),
                "openai/gpt-4.1-mini",
            )
            self.assertEqual(
                configured_model("CHUNK_SUMMARIZER_MODEL"),
                "openai/gpt-3.5-turbo",
            )

    def test_unknown_provider_is_rejected(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "unknown"}, clear=True), patch(
            "core.providers.openai_compatible.load_dotenv"
        ):
            with self.assertRaisesRegex(ValueError, "LLM_PROVIDER"):
                LLMSettings.from_env()

    def test_missing_openrouter_key_does_not_use_openai_key(self):
        with patch.dict(
            os.environ, {"OPENAI_API_KEY": "openai-key"}, clear=True
        ), patch("core.providers.openai_compatible.load_dotenv"):
            self.assertIsNone(configured_provider())


class LLMWorkflowTests(unittest.TestCase):
    def test_summarization_uses_configured_provider_contract(self):
        provider = Mock()
        provider.complete.return_value = "Clinical trial summary"

        result = summarize_studies_json(
            query="phase 3 diabetes",
            studies=[{"NCTId": "NCT00000000"}],
            model="openai/gpt-4o-mini",
            provider=provider,
        )

        self.assertEqual(result, "Clinical trial summary")
        call = provider.complete.call_args.kwargs
        self.assertEqual(call["model"], "openai/gpt-4o-mini")
        self.assertEqual(call["temperature"], 0.4)
        self.assertIn("NCT00000000", call["messages"][1]["content"])

    def test_query_refinement_uses_configured_provider_contract(self):
        provider = Mock()
        provider.complete.return_value = (
            '{"refined_query":"diabetes","filters":{"phase":"Phase 3"}}'
        )

        result = refine_query("phase 3 diabetes trials", provider=provider)

        self.assertEqual(
            result,
            {
                "refined_query": "diabetes",
                "filters": {"phase": "Phase 3"},
            },
        )
        self.assertEqual(provider.complete.call_args.kwargs["temperature"], 0.0)


class OpenAICompatibleProviderTests(unittest.TestCase):
    def test_openrouter_request_uses_configured_endpoint_and_model(self):
        sdk = Mock()
        sdk.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=" summary "))]
        )
        with patch("openai.OpenAI", return_value=sdk) as openai_client:
            provider = OpenAICompatibleProvider(
                LLMSettings(
                    provider="openrouter",
                    api_key="router-key",
                    model=DEFAULT_OPENROUTER_MODEL,
                    base_url=OPENROUTER_BASE_URL,
                    key_variable="OPENROUTER_API_KEY",
                )
            )

        self.assertEqual(
            openai_client.call_args.kwargs,
            {
                "api_key": "router-key",
                "base_url": OPENROUTER_BASE_URL,
                "timeout": 60.0,
            },
        )
        self.assertEqual(
            provider.complete([{"role": "user", "content": "query"}]),
            "summary",
        )
        sdk.chat.completions.create.assert_called_once_with(
            model=DEFAULT_OPENROUTER_MODEL,
            messages=[{"role": "user", "content": "query"}],
            temperature=0.0,
        )

    def test_tool_calls_are_returned_in_provider_neutral_shape(self):
        sdk = Mock()
        sdk.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                function=SimpleNamespace(
                                    name="search", arguments='{"term":"trials"}'
                                )
                            )
                        ],
                    )
                )
            ]
        )
        provider = OpenAICompatibleProvider(
            LLMSettings(
                "openrouter",
                "router-key",
                DEFAULT_OPENROUTER_MODEL,
                OPENROUTER_BASE_URL,
                "OPENROUTER_API_KEY",
            ),
            client=sdk,
        )

        result = provider.complete_with_tools(
            [{"role": "user", "content": "find trials"}],
            tools=[{"type": "function"}],
            tool_choice="required",
        )

        self.assertIsNone(result.content)
        self.assertEqual(result.tool_calls[0].name, "search")
        self.assertEqual(result.tool_calls[0].arguments, '{"term":"trials"}')

    def test_openrouter_routes_bare_model_override_to_openai(self):
        sdk = Mock()
        provider = OpenAICompatibleProvider(
            LLMSettings(
                "openrouter",
                "router-key",
                DEFAULT_OPENROUTER_MODEL,
                OPENROUTER_BASE_URL,
                "OPENROUTER_API_KEY",
            ),
            client=sdk,
        )

        sdk.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
        )
        self.assertEqual(provider.complete([], model="gpt-4o-mini"), "ok")
        self.assertEqual(
            sdk.chat.completions.create.call_args.kwargs["model"],
            "openai/gpt-4o-mini",
        )

    def test_json_completion_validates_object_and_reports_token_limit(self):
        sdk = Mock()
        provider = OpenAICompatibleProvider(
            LLMSettings("openrouter", "router-key", DEFAULT_OPENROUTER_MODEL,
                        OPENROUTER_BASE_URL, "OPENROUTER_API_KEY"), client=sdk)
        sdk.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"trials":[]}'),finish_reason="stop")])
        self.assertEqual(provider.complete_json([],max_tokens=1200),{"trials":[]})
        args=sdk.chat.completions.create.call_args.kwargs
        self.assertEqual(args["response_format"],{"type":"json_object"})
        self.assertEqual(args["max_tokens"],1200)
        sdk.chat.completions.create.return_value.choices[0].finish_reason="length"
        with self.assertRaisesRegex(
                LLMError,
                r"finish_reason=length, max_tokens=4000") as caught:
            provider.complete_json([])
        self.assertIn("token limit", str(caught.exception))

    def test_json_completion_reports_content_filter(self):
        sdk = Mock()
        sdk.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=None),
                finish_reason="content_filter",
            )]
        )
        provider = OpenAICompatibleProvider(
            LLMSettings("openrouter", "router-key", DEFAULT_OPENROUTER_MODEL,
                        OPENROUTER_BASE_URL, "OPENROUTER_API_KEY"), client=sdk)
        with self.assertRaisesRegex(
                LLMError, "finish_reason=content_filter"):
            provider.complete_json([])

    def test_json_completion_reports_safe_http_failure_details(self):
        class SDKError(Exception):
            status_code = 401

        sdk = Mock()
        sdk.chat.completions.create.side_effect = SDKError("private response body")
        provider = OpenAICompatibleProvider(
            LLMSettings("openrouter", "router-key", DEFAULT_OPENROUTER_MODEL,
                        OPENROUTER_BASE_URL, "OPENROUTER_API_KEY"), client=sdk)
        with self.assertRaisesRegex(LLMError, "HTTP 401") as caught:
            provider.complete_json([])
        self.assertNotIn("private response body", str(caught.exception))

    def test_missing_key_is_reported(self):
        with self.assertRaisesRegex(LLMError, "OPENROUTER_API_KEY"):
            OpenAICompatibleProvider(
                LLMSettings(
                    "openrouter",
                    "",
                    DEFAULT_OPENROUTER_MODEL,
                    OPENROUTER_BASE_URL,
                    "OPENROUTER_API_KEY",
                )
            )


if __name__ == "__main__":
    unittest.main()
