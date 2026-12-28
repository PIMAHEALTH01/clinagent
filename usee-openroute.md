From 5fe56e3ee8b0f95ff549c5a02af5fa6c1023f231 Mon Sep 17 00:00:00 2001
From: Codex <codex@openai.com>
Date: Fri, 18 Dec 2026 20:13:01 +0100
Subject: [PATCH] Integrate OpenRouter behind an LLM provider contract

---

.env.example | 4 ++
README.md | 72 +++++++++++++++++++
clinagent.py | 3 +-
clinagent_chat.py | 28 ++++----
clinagent_crewai.py | 20 ++----
core/llm.py | 31 +++-----
core/llm_provider.py | 29 ++++++++
core/providers/**init**.py | 1 +
core/providers/openrouter.py | 88 +++++++++++++++++++++++
requirements.txt | 6 +-
tests/test_llm.py | 136 +++++++++++++++++++++++++++++++++++
11 files changed, 366 insertions(+), 52 deletions(-)
create mode 100644 README.md
create mode 100644 core/llm_provider.py
create mode 100644 core/providers/**init**.py
create mode 100644 core/providers/openrouter.py
create mode 100644 tests/test_llm.py

diff --git a/.env.example b/.env.example
index e69de29..bf771a1 100644
--- a/.env.example
+++ b/.env.example
@@ -0,0 +1,4 @@
+# Copy to .env and insert your own OpenRouter API key. Never commit .env.
+OPENROUTER_API_KEY=
+# Use a provider/model slug from https://openrouter.ai/models
+OPENROUTER_MODEL=openai/gpt-4o-mini
diff --git a/README.md b/README.md
new file mode 100644
index 0000000..d30e393
--- /dev/null
+++ b/README.md
@@ -0,0 +1,72 @@
+# ClinAgent

- +ClinicalTrials.gov search, query refinement, and public clinical trial summarization.
- +## OpenRouter setup
- +Requires Python 3.10+ (use a Python version supported by your installed CrewAI release).
- +1. Create an API key at [OpenRouter](https://openrouter.ai/settings/keys).
  +2. Create an isolated Python environment and install dependencies:
-
- ```sh

  ```
- python -m venv .venv
- source .venv/bin/activate
- python -m pip install -r requirements.txt
- cp .env.example .env
- ```

  ```
- +3. Edit `.env` locally with your key and a model ID:
-
- ```dotenv

  ```
- OPENROUTER_API_KEY=your-key-here
- OPENROUTER_MODEL=openai/gpt-4o-mini
- ```

  ```
-
- Never commit the key. The model ID must use the slug listed in the
- [OpenRouter catalog](https://openrouter.ai/models). Choose a model with
- tool-calling support for CrewAI. There is no silent fallback to a direct
- OpenAI account. Without a key, core search/refinement retains its existing
- offline behavior but AI summaries and CrewAI require configuration.
- +## Run
- +`sh
+python clinagent.py --help
+python clinagent_chat.py
+python clinagent_crewai.py "phase 3 diabetes trials" --page-size 5
+`
- +For a minimal live connectivity check with a non-sensitive prompt:
- +`sh
+python -c "from core.llm_provider import configured_provider; p = configured_provider(); assert p is not None, 'Set OPENROUTER_API_KEY'; print(p.complete([{'role': 'user', 'content': 'Reply with OK'}]))"
+`
- +This makes a real billed API call. The offline tests below do not.
- +`sh
+python -m unittest discover -s tests -v
+`
- +## Architecture
- +- `core/llm.py`: clinical research prompts and response parsing; accepts any
- implementation of `LLMProvider` for testing or future integrations.
  +- `core/llm_provider.py`: application composition and provider contract.
  +- `core/providers/openrouter.py`: key/model loading, OpenRouter Chat
- Completions adapter, timeout, and CrewAI configuration translation.
  +- `core/clinicaltrials.py`: clinical trial retrieval; independent from the LLM.
- +The existing OpenAI Python SDK is used as an OpenRouter-compatible HTTP client,
  +not as a direct OpenAI service. CrewAI uses its OpenRouter provider ID convention.
  +The default model matches the original application's model family; model changes
  +are configuration changes, not clinical workflow changes.
- +Use public trial data and non-identifying research queries only. Do not submit
  +patient-identifiable information; clinical validation and privacy/compliance
  +review are separate from successful API integration. Verify AI-generated results
  +against ClinicalTrials.gov records.
- +References: [OpenRouter quickstart](https://openrouter.ai/docs/quickstart), +[CrewAI LLM configuration](https://docs.crewai.com/en/concepts/llms).
  diff --git a/clinagent.py b/clinagent.py
  index 346474e..455fb1c 100644
  --- a/clinagent.py
  +++ b/clinagent.py
  @@ -21,8 +21,7 @@ from flask import Flask, request, jsonify, render_template_string
  # Load environment if present
  load_dotenv()
  -# Allow OPENAI_API_KEY (preferred) or OPEN_AI_KEY (fallback)
  -# Core module handles OpenAI client; we just ensure env is loaded.
  +# LLM provider configuration is handled by core.llm_provider.
  def fetch_trials(term: str, page_size: int = 5) -> List[Dict[str, Any]]:
  diff --git a/clinagent_chat.py b/clinagent_chat.py
  index b387f5b..f1c6975 100644
  --- a/clinagent_chat.py
  +++ b/clinagent_chat.py
  @@ -1,15 +1,12 @@
  -import os
  import re
  -from typing import Dict, Any, List, Tuple
  +from typing import Dict, Any, List
  import gradio as gr
  -from dotenv import load_dotenv
  from core.clinicaltrials import fetch_trials, apply_filters_dict as apply_filters, format_trials, simplify_term, sort_trials
  from core.llm import llm_summarize, refine_query
  -# Load environment variables from .env if present
  -load_dotenv()
  +from core.llm_provider import llm_is_configured
  """
  @@ -17,14 +14,14 @@ Frontend (Gradio) that uses shared core functions:
  - fetch_trials: ClinicalTrials.gov fetch + normalization
  - apply_filters: dict-based filtering wrapper
  - format_trials: pretty listing for chat
    -- llm_summarize: OpenAI summary
    +- llm_summarize: LLM summary
    """
  # Chatbot state per session
  # state = {"query": str, "page_size": int, "filters": {phase/status/condition}}
  -def handle_message(message: str, history: List[Tuple[str, str]], state: Dict[str, Any]):
  +def handle_message(message: str, history: List[Dict[str, Any]], state: Dict[str, Any]):
  if state is None or not isinstance(state, dict):
  state = {"query": "", "page_size": 5, "filters": {}}

@@ -127,7 +124,10 @@ def handle_message(message: str, history: List[Tuple[str, str]], state: Dict[str
except Exception:
limit = 0
listing = format_trials(trials, limit=limit or 10)

-        summary = llm_summarize(trials, query)

*        try:
*            summary = llm_summarize(trials, query)
*        except Exception:
*            summary = "LLM summary unavailable. The trial listing is still available."
         reply = f"{listing}\n\nSummary:\n{summary}"
         return reply, state

@@ -137,17 +137,17 @@ def handle_message(message: str, history: List[Tuple[str, str]], state: Dict[str
def build_ui():
with gr.Blocks(title="Clinical Trials Chatbot") as demo:
gr.Markdown("# Clinical Trials Chatbot\nAsk about trials (e.g., 'phase 3 diabetes'). Type 'help' for commands.")

-        chat = gr.ChatInterface(

*        state = gr.State({"query": "", "page_size": 5, "filters": {}})
*        gr.ChatInterface(
             fn=handle_message,

-            additional_inputs=[gr.State({"query": "", "page_size": 5, "filters": {}})],
-            type="messages",

*            additional_inputs=[state],
*            additional_outputs=[state],
         )
  return demo

if **name** == "**main**":

- has_key = bool(os.getenv("OPENAI_API_KEY") or os.getenv("OPEN_AI_KEY"))
- if not has_key:
-        print("WARNING: OPENAI_API_KEY not set. Export OPENAI_API_KEY or OPEN_AI_KEY before running.")

* if not llm_is_configured():
*        print("WARNING: OPENROUTER_API_KEY not set. Configure it in .env before running.")
       ui = build_ui()
       ui.launch(server_name="127.0.0.1", server_port=7860)
  diff --git a/clinagent_crewai.py b/clinagent_crewai.py
  index ee38fd2..f5a325a 100644
  --- a/clinagent_crewai.py
  +++ b/clinagent_crewai.py
  @@ -1,11 +1,10 @@
  -import os
  import json
  import argparse
  from typing import List, Dict, Any

import requests
-from dotenv import load_dotenv
-from crewai import Agent, Task, Crew, Process
+from crewai import Agent, Task, Crew, Process, LLM
+from core.providers.openrouter import OpenRouterSettings, crewai_llm_options
try:
from crewai_tools import tool as crewai_tool
except Exception:
@@ -20,12 +19,6 @@ try:
except Exception:
crewai_tool_alt = None

-load_dotenv()
-# Let both names work to match your current env
-OPENAI_API_KEY = os.getenv("OPENAI_API_KEY") or os.getenv("OPEN_AI_KEY")
-if not OPENAI_API_KEY:

- print("WARNING: OPENAI_API_KEY not set. Set OPENAI_API_KEY or OPEN_AI_KEY.")
- API_URL = "https://clinicaltrials.gov/api/v2/studies"

@@ -121,7 +114,8 @@ def make_search_tool():
)

-def build_crew(model: str = "gpt-4o-mini") -> Crew:
+def build_crew(model: str | None = None) -> Crew:

- llm = LLM(\*\*crewai_llm_options(OpenRouterSettings.from_env(), model))
  search_tool = make_search_tool()
       researcher = Agent(
  @@ -134,7 +128,7 @@ def build_crew(model: str = "gpt-4o-mini") -> Crew:
  tools=[search_tool],
  allow_delegation=False,
  verbose=True,

*        llm=model,

-        llm=llm,
       )

       writer = Agent(
  @@ -145,7 +139,7 @@ def build_crew(model: str = "gpt-4o-mini") -> Crew:
  ),
  allow_delegation=False,
  verbose=True,

*        llm=model,

-        llm=llm,
       )

       research_task = Task(
  @@ -186,7 +180,7 @@ def main() -> int:
  parser = argparse.ArgumentParser(description="CrewAI clinical trials agent")
  parser.add_argument("query", nargs="?", help="Search query, e.g. 'phase 3 diabetes trials'")
  parser.add_argument("--page-size", type=int, default=5, help="Number of trials to fetch (default 5)")

* parser.add_argument("--model", default="gpt-4o-mini", help="OpenAI model to use (default gpt-4o-mini)")

- parser.add_argument("--model", default=None, help="OpenRouter model ID (defaults to OPENROUTER_MODEL)")
  args = parser.parse_args()
       q = args.query or input("Enter your goal (e.g., 'phase 3 diabetes trials'): ")
  diff --git a/core/llm.py b/core/llm.py
  index 7b1b3d9..5ed9999 100644
  --- a/core/llm.py
  +++ b/core/llm.py
  @@ -1,25 +1,17 @@
  from **future** import annotations

-import os
from typing import List, Dict, Any
import json

-from dotenv import load_dotenv
-from openai import OpenAI
+from .llm_provider import LLMProvider, configured_provider

-# Load .env if present
-load_dotenv()

-# Prefer OPENAI_API_KEY; fallback to OPEN_AI_KEY
-\_API_KEY = os.getenv("OPENAI_API_KEY") or os.getenv("OPEN_AI_KEY")
-\_client = OpenAI(api_key=\_API_KEY) if \_API_KEY else None

-
- -def llm_summarize(trials: List[Dict[str, Any]], query: str, \*, model: str = "gpt-4o-mini", temperature: float = 0.4) -> str:
- if not \_client:
-        return "OpenAI API key not configured. Set OPENAI_API_KEY and retry."
  +def llm_summarize(trials: List[Dict[str, Any]], query: str, \*, model: str | None = None, temperature: float = 0.4, provider: LLMProvider | None = None) -> str:
  if not trials:
  return "No studies found."

* provider = provider if provider is not None else configured_provider()
* if provider is None:
*        return "LLM not configured. Set OPENROUTER_API_KEY and retry."

       trial_text = "\n".join([
           f"- {t['title']} (Phase: {t['phase']}, Status: {t['status']}, Condition: {t['condition']})"
  @@ -36,22 +28,22 @@ def llm_summarize(trials: List[Dict[str, Any]], query: str, \*, model: str = "gpt
  {trial_text}
  """

- completion = \_client.chat.completions.create(

* return provider.complete(
  model=model,
  messages=[{"role": "user", "content": prompt}],
  temperature=temperature,
  )

- return completion.choices[0].message.content.strip()

-def refine_query(user_query: str, _, model: str = "gpt-4o-mini", temperature: float = 0.0) -> Dict[str, Any]:
+def refine_query(user_query: str, _, model: str | None = None, temperature: float = 0.0, provider: LLMProvider | None = None) -> Dict[str, Any]:
"""Use the LLM to rewrite the user's query into a better API search term and optional filters.

     Returns dict: {"refined_query": str, "filters": {"phase": str, "status": str, "condition": str}}
     Falls back to simple heuristics if API key is not set.
     """

- # Fallback if no client
- if not \_client:

* # Preserve offline query refinement when no key is configured.
* provider = provider if provider is not None else configured_provider()
* if provider is None:
  try: # Lazy import to avoid circulars at import time
  from .clinicaltrials import extract_from_sentence # type: ignore
  @@ -77,7 +69,7 @@ def refine_query(user_query: str, \*, model: str = "gpt-4o-mini", temperature: fl - Only return JSON.
  """

- completion = \_client.chat.completions.create(

* content = provider.complete(
  model=model,
  messages=[
  {"role": "system", "content": system},
  @@ -85,7 +77,6 @@ def refine_query(user_query: str, *, model: str = "gpt-4o-mini", temperature: fl
  ],
  temperature=temperature,
  )

- content = completion.choices[0].message.content.strip()
  try:
  data = json.loads(content)
  refined = str(data.get("refined_query") or user_query).strip()
  diff --git a/core/llm_provider.py b/core/llm_provider.py
  new file mode 100644
  index 0000000..8667d7e
  --- /dev/null
  +++ b/core/llm_provider.py
  @@ -0,0 +1,29 @@
  +"""Provider contract and application composition boundary."""
  +from **future** import annotations

* +from typing import Protocol
*
* +class LLMProvider(Protocol):
* def complete(
*        self,
*        messages: list[dict[str, str]],
*        *,
*        model: str | None = None,
*        temperature: float = 0.0,
* ) -> str: ...
*
* +def configured_provider() -> LLMProvider | None:
* from .providers.openrouter import OpenRouterProvider, OpenRouterSettings
*
* settings = OpenRouterSettings.from_env()
* if not settings.api_key:
*        return None
* return OpenRouterProvider(settings)
*
* +def llm_is_configured() -> bool:
* from .providers.openrouter import OpenRouterSettings
*
* return bool(OpenRouterSettings.from_env().api_key)
  diff --git a/core/providers/**init**.py b/core/providers/**init**.py
  new file mode 100644
  index 0000000..c69fe20
  --- /dev/null
  +++ b/core/providers/**init**.py
  @@ -0,0 +1 @@
  +"""Adapters for external LLM services."""
  diff --git a/core/providers/openrouter.py b/core/providers/openrouter.py
  new file mode 100644
  index 0000000..8c57776
  --- /dev/null
  +++ b/core/providers/openrouter.py
  @@ -0,0 +1,88 @@
  +"""OpenRouter-specific transport and configuration."""
  +from **future** import annotations
* +import os
  +from dataclasses import dataclass, field
  +from typing import Any, Mapping
* +from dotenv import load_dotenv
* +BASE_URL = "https://openrouter.ai/api/v1"
  +DEFAULT_MODEL = "openai/gpt-4o-mini"
*
* +class LLMError(RuntimeError):
* """An LLM request failed or did not return usable text."""
*
* +@dataclass(frozen=True)
  +class OpenRouterSettings:
* api_key: str = field(repr=False)
* model: str = DEFAULT_MODEL
*
* @classmethod
* def from_env(cls) -> OpenRouterSettings:
*        load_dotenv()
*        return cls(
*            api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
*            model=os.getenv("OPENROUTER_MODEL", "").strip() or DEFAULT_MODEL,
*        )
*
* def model_id(self, override: str | None = None) -> str:
*        model = self.model if override is None else override.strip()
*        if "/" not in model or not all(model.split("/")):
*            raise ValueError("Use an OpenRouter model ID in provider/model format.")
*        return model
*
* def require_key(self) -> str:
*        if not self.api_key:
*            raise LLMError("OpenRouter API key not configured. Set OPENROUTER_API_KEY.")
*        return self.api_key
*
* +class OpenRouterProvider:
* """Chat Completions adapter; the SDK stays outside clinical logic."""
*
* def **init**(self, settings: OpenRouterSettings, \*, client: Any = None):
*        self._settings = settings
*        key = settings.require_key()
*        if client is None:
*            from openai import OpenAI
*
*            client = OpenAI(api_key=key, base_url=BASE_URL, timeout=60.0)
*        self._client = client
*
* def complete(
*        self,
*        messages: list[dict[str, str]],
*        *,
*        model: str | None = None,
*        temperature: float = 0.0,
* ) -> str:
*        model_id = self._settings.model_id(model)
*        try:
*            completion = self._client.chat.completions.create(
*                model=model_id,
*                messages=messages,
*                temperature=temperature,
*            )
*        except Exception as exc:
*            # Do not expose SDK response bodies (which may include user input).
*            status = getattr(exc, "status_code", None)
*            detail = f" (HTTP {status})" if isinstance(status, int) else ""
*            raise LLMError(f"OpenRouter request failed{detail}.") from None
*        choices = getattr(completion, "choices", None)
*        content = choices[0].message.content if choices else None
*        if not isinstance(content, str) or not content.strip():
*            raise LLMError("OpenRouter returned no usable text.")
*        return content.strip()
*
* +def crewai_llm_options(settings: OpenRouterSettings, model: str | None = None) -> Mapping[str, Any]:
* """Translate our model ID into CrewAI's provider-qualified configuration."""
* return {
*        "model": f"openrouter/{settings.model_id(model)}",
*        "base_url": BASE_URL,
*        "api_key": settings.require_key(),
*        "timeout": 60,
* }
  diff --git a/requirements.txt b/requirements.txt
  index f1ce8c1..56e9ec3 100644
  --- a/requirements.txt
  +++ b/requirements.txt
  @@ -1,7 +1,7 @@
  Flask>=3.0
  -openai>=1.44,<2
  +openai>=1.44,<3
  requests>=2.32
  python-dotenv>=1.0
  -gradio>=4.0
  -crewai
  +gradio>=6.0,<7
  +crewai[litellm]
  crewai-tools
  diff --git a/tests/test_llm.py b/tests/test_llm.py
  new file mode 100644
  index 0000000..93df776
  --- /dev/null
  +++ b/tests/test_llm.py
  @@ -0,0 +1,136 @@
  +import os
  +import json
  +import unittest
  +from types import SimpleNamespace
  +from unittest.mock import Mock, patch
* +from core.llm import llm_summarize, refine_query
  +from core.llm_provider import configured_provider, llm_is_configured
  +from core.providers.openrouter import (
* BASE_URL, DEFAULT_MODEL, LLMError, OpenRouterProvider,
* OpenRouterSettings, crewai_llm_options,
  +)
* +TRIAL = {"title": "Public study", "phase": "Phase 3", "status": "Recruiting", "condition": "Diabetes"}
*
* +class FakeProvider:
* def **init**(self, response):
*        self.response = response
*        self.calls = []
*
* def complete(self, messages, \*, model=None, temperature=0):
*        self.calls.append((messages, model, temperature))
*        return self.response
*
* +class WorkflowTests(unittest.TestCase):
* def test_summarizer_uses_injected_provider(self):
*        provider = FakeProvider("One recruiting study")
*        self.assertEqual(llm_summarize([TRIAL], "diabetes", provider=provider), "One recruiting study")
*        messages, model, temperature = provider.calls[0]
*        self.assertIn("Public study", messages[0]["content"])
*        self.assertIsNone(model)
*        self.assertEqual(temperature, 0.4)
*
* def test_refiner_parses_json(self):
*        provider = FakeProvider('{"refined_query":"diabetes","filters":{"phase":"Phase 3"}}')
*        self.assertEqual(refine_query("phase 3 diabetes", provider=provider),
*                         {"refined_query": "diabetes", "filters": {"phase": "Phase 3"}})
*
* def test_refiner_preserves_query_on_invalid_json(self):
*        self.assertEqual(refine_query("diabetes", provider=FakeProvider("invalid")),
*                         {"refined_query": "diabetes", "filters": {}})
*
* def test_empty_trials_do_not_call_provider(self):
*        with patch("core.llm.configured_provider") as factory:
*            self.assertEqual(llm_summarize([], "diabetes"), "No studies found.")
*            factory.assert_not_called()
*
* def test_missing_key_keeps_offline_behavior(self):
*        with patch("core.llm.configured_provider", return_value=None):
*            self.assertIn("OPENROUTER_API_KEY", llm_summarize([TRIAL], "diabetes"))
*            self.assertEqual(refine_query("diabetes")["refined_query"], "diabetes")
*
* +class OpenRouterTests(unittest.TestCase):
* def setUp(self):
*        self.client = Mock()
*        self.client.chat.completions.create.return_value = SimpleNamespace(
*            choices=[SimpleNamespace(message=SimpleNamespace(content=" answer "))]
*        )
*        self.settings = OpenRouterSettings("test-key")
*
* def test_uses_configured_model(self):
*        provider = OpenRouterProvider(self.settings, client=self.client)
*        messages = [{"role": "user", "content": "Public research query"}]
*        self.assertEqual(provider.complete(messages), "answer")
*        self.client.chat.completions.create.assert_called_once_with(
*            model=DEFAULT_MODEL, messages=messages, temperature=0.0
*        )
*
* def test_actual_sdk_request_uses_openrouter_url(self):
*        import httpx
*        from openai import OpenAI
*
*        def handle(request):
*            self.assertEqual(str(request.url), BASE_URL + "/chat/completions")
*            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
*            self.assertEqual(json.loads(request.content)["model"], DEFAULT_MODEL)
*            return httpx.Response(200, json={
*                "id": "gen-test", "object": "chat.completion", "created": 0,
*                "model": DEFAULT_MODEL,
*                "choices": [{"index": 0, "finish_reason": "stop",
*                             "message": {"role": "assistant", "content": "OK"}}],
*            })
*
*        with httpx.Client(transport=httpx.MockTransport(handle)) as http_client:
*            sdk = OpenAI(api_key="test-key", base_url=BASE_URL, http_client=http_client)
*            provider = OpenRouterProvider(self.settings, client=sdk)
*            self.assertEqual(provider.complete([{"role": "user", "content": "Test"}]), "OK")
*
* def test_explicit_override(self):
*        provider = OpenRouterProvider(self.settings, client=self.client)
*        provider.complete([], model="example/other")
*        self.assertEqual(self.client.chat.completions.create.call_args.kwargs["model"], "example/other")
*
* def test_invalid_model_rejected_before_request(self):
*        provider = OpenRouterProvider(self.settings, client=self.client)
*        with self.assertRaises(ValueError):
*            provider.complete([], model="gpt-4o-mini")
*        self.client.chat.completions.create.assert_not_called()
*
* def test_empty_response(self):
*        self.client.chat.completions.create.return_value = SimpleNamespace(choices=[])
*        with self.assertRaisesRegex(LLMError, "no usable text"):
*            OpenRouterProvider(self.settings, client=self.client).complete([])
*
* def test_provider_error_redacts_response(self):
*        self.client.chat.completions.create.side_effect = RuntimeError("private request body")
*        with self.assertRaisesRegex(LLMError, "^OpenRouter request failed"):
*            OpenRouterProvider(self.settings, client=self.client).complete([])
*
* def test_crew_uses_same_key_and_model(self):
*        self.assertEqual(crewai_llm_options(self.settings),
*                         {"api_key": "test-key", "base_url": BASE_URL,
*                          "model": f"openrouter/{DEFAULT_MODEL}", "timeout": 60})
*
* def test_no_key_rejects_crew(self):
*        with self.assertRaisesRegex(LLMError, "OPENROUTER_API_KEY"):
*            crewai_llm_options(OpenRouterSettings(""))
*
* def test_env_configuration_and_secret_repr(self):
*        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-secret", "OPENROUTER_MODEL": "example/model"}, clear=True), patch("core.providers.openrouter.load_dotenv"):
*            settings = OpenRouterSettings.from_env()
*            self.assertEqual(settings.model, "example/model")
*            self.assertTrue(llm_is_configured())
*            self.assertNotIn("test-secret", repr(settings))
*
* def test_no_silent_direct_openai_fallback(self):
*        with patch.dict(os.environ, {"OPENAI_API_KEY": "not-openrouter"}, clear=True), patch("core.providers.openrouter.load_dotenv"):
*            self.assertFalse(llm_is_configured())
*            self.assertIsNone(configured_provider())
*
* +if **name** == "**main**":
* unittest.main()
  --
  2.56.1
