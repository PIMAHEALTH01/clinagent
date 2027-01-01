"""Fast-path correctness and bounded provider fault-injection regressions."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.evidence.adapters import ModelCallError, ProviderJSONModel
from core.evidence.intent import literal_condition_plan
from core.evidence.pipeline import EvidencePipeline
from core.providers.openai_compatible import (
    LLMError, LLMSettings, OpenAICompatibleProvider, OPENROUTER_BASE_URL,
)
from core.providers.retry import retry_hint
from test_evidence_pipeline import Registry, Verifier, PLAN, record, QUESTION


QUERY = "Find clinical trials for acanthamoeba keratitis."


class ConditionLookupTests(unittest.TestCase):
    def test_only_unqualified_lookup_uses_fast_path(self):
        self.assertEqual(literal_condition_plan(
            QUERY).condition, "acanthamoeba keratitis")
        for question in (
            "Find clinical trials for breast cancer without chemotherapy.",
            "Find clinical trials for breast cancer in Nigeria.",
            "Find clinical trials for recruiting breast cancer trials.",
            "Find trials for breast cancer and lung cancer.",
            "Find trials for diabetes phase 3.",
            "Find clinical trials for children with diabetes.",
            "Find trials for diabetes cost.",
            "Find trials for diabetes chemotherapy-free.",
            QUESTION,
        ):
            with self.subTest(question=question):
                self.assertIsNone(literal_condition_plan(question))

    def test_literal_query_never_calls_provider(self):
        studies = [
            record("NCT00000001"),
            record("NCT00000002", "OBSERVATIONAL"),
            record("NCT00000003"),
            record("NCT00000004"),
        ]
        studies[2]["protocolSection"]["conditionsModule"]["conditions"] = [
            "Mammary carcinoma"]
        del studies[3]["protocolSection"]["designModule"]["studyType"]
        registry = Registry(studies)
        provider = Mock()
        model = ProviderJSONModel(provider, "openrouter/free", 1000)
        pipe = EvidencePipeline(registry, model, model)
        try:
            run = pipe.run("Find clinical trials for breast cancer.")
            self.assertEqual(run["counts"], {
                "record_supported": 1, "excluded_by_record": 1, "needs_review": 2,
            })
            self.assertEqual(run["planning_method"], "literal_condition")
            self.assertEqual(run["metrics"]["provider_requests"], 0)
            provider.complete_json.assert_not_called()
        finally:
            pipe.close()


class SDKError(Exception):
    def __init__(self, status, headers=None):
        super().__init__("private provider response not for logs")
        self.status_code = status
        self.response = SimpleNamespace(headers=headers or {})


def completion(data=None):
    return SimpleNamespace(model="provider/actual", choices=[
        SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
            content=json.dumps(data if data is not None else {"ok": True})))])


def provider_with_sdk(*effects):
    sdk = Mock()
    sdk.chat.completions.create.side_effect = list(effects)
    return OpenAICompatibleProvider(
        LLMSettings("openrouter", "test-key", "openrouter/free",
                    OPENROUTER_BASE_URL, "OPENROUTER_API_KEY"), client=sdk), sdk


class RateLimitTests(unittest.TestCase):
    def test_short_429_retries_once_and_records_attempts(self):
        provider, sdk = provider_with_sdk(
            SDKError(429, {"Retry-After": "0"}), completion())
        response = ProviderJSONModel(
            provider, "openrouter/free", 1000).complete("system", {})
        self.assertEqual(response, {"ok": True})
        self.assertEqual(response.trace[0]["attempts"], 2)
        self.assertEqual(response.trace[0]
                         ["effective_model"], "provider/actual")
        self.assertEqual(sdk.chat.completions.create.call_count, 2)

    def test_long_429_fails_fast_and_cooldown_stops_new_requests(self):
        provider, sdk = provider_with_sdk(
            SDKError(429, {"Retry-After": "120"}))
        with patch("core.providers.openai_compatible.sleep") as delay:
            for attempts in (1, 0):
                with self.assertRaises(LLMError) as raised:
                    provider.complete_json([])
                self.assertEqual(raised.exception.status_code, 429)
                self.assertEqual(raised.exception.attempts, attempts)
            delay.assert_not_called()
        self.assertEqual(sdk.chat.completions.create.call_count, 1)

    def test_explicit_fallback_on_429(self):
        provider, sdk = provider_with_sdk(
            SDKError(429, {"Retry-After": "120"}), completion(PLAN))
        model = ProviderJSONModel(
            provider, "openrouter/free", 1000, fallback_model="provider/alternate")
        pipe = EvidencePipeline(Registry([record()]), model, Verifier())
        try:
            run = pipe.run(QUESTION)
            trace = run["model_calls"]
            self.assertEqual(trace[0]["requested_model"], "openrouter/free")
            self.assertEqual(trace[0]["status_code"], 429)
            self.assertEqual(trace[1]["requested_model"], "provider/alternate")
            self.assertEqual(sdk.chat.completions.create.call_count, 2)
        finally:
            pipe.close()

    def test_auth_and_nonretryable_429_never_fall_back(self):
        for error in (SDKError(401), SDKError(402), SDKError(429, {"X-Should-Retry": "false"})):
            with self.subTest(status=error.status_code):
                provider, sdk = provider_with_sdk(error)
                model = ProviderJSONModel(provider, "openrouter/free", 1000,
                                          fallback_model="provider/alternate")
                with self.assertRaises(ModelCallError):
                    model.complete("system", {})
                self.assertEqual(sdk.chat.completions.create.call_count, 1)

    def test_platform_reset_header_is_read_as_milliseconds(self):
        now = 1_800_000_000
        hint = retry_hint(
            SDKError(429, {"X-RateLimit-Reset": str((now + 60) * 1000)}), now=now)
        self.assertEqual(hint.delay, 60)
        self.assertTrue(hint.retryable)


if __name__ == "__main__":
    unittest.main()
