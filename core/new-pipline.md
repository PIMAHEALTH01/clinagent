From 33f97bf2620a19e00c160cd33090a9760f6f7549 Mon Sep 17 00:00:00 2001
From: Clinagent patch <clinagent-patch@users.noreply.github.com>
Date: Tue, 29 Dec 2026 13:43:05 +0100
Subject: [PATCH] Avoid LLM rate limits for literal trial searches; bound
retries and preserve audit

## Based on PIMAHEALTH01/clinagent features/new-pipeline1 commit 89c8a6fffa36b34b0e0de5831b774b96cc807e7f.

.env.example | 5 +-
README.md | 12 +-
core/evidence/adapters.py | 60 +++++---
core/evidence/bootstrap.py | 14 +-
core/evidence/http.py | 2 +-
core/evidence/intent.py | 63 +++++++++
core/evidence/memory.py | 6 +-
core/evidence/pipeline.py | 104 +++++++++-----
core/evidence/reporting.py | 38 +++++
core/evidence/verification.py | 42 ++++++
core/providers/openai_compatible.py | 113 ++++++++++++---
core/providers/retry.py | 50 +++++++
docs/evidence-pipeline.md | 34 ++++-
scripts/smoke_condition_lookup.py | 75 ++++++++++
static/js/components/chatroom.js | 4 +-
tests/test_condition_lookup_and_retry.py | 170 +++++++++++++++++++++++
16 files changed, 708 insertions(+), 84 deletions(-)
create mode 100644 core/evidence/intent.py
create mode 100644 core/providers/retry.py
create mode 100644 scripts/smoke_condition_lookup.py
create mode 100644 tests/test_condition_lookup_and_retry.py

diff --git a/.env.example b/.env.example
index 56c5c2a3fef0707365ca12cd6fd99a77340bc718..ae8045ecc89e7e4d8b01b3e071be4bc5e6084b88 100644
--- a/.env.example
+++ b/.env.example
@@ -18,12 +18,15 @@ REDIS_URL=redis://localhost:6379/0

# Evidence pipeline (default chat uses /research/chat)

EVIDENCE_MAX_CANDIDATES=60
EVIDENCE_BATCH_SIZE=3
-EVIDENCE_VERIFY_WORKERS=6
+EVIDENCE_VERIFY_WORKERS=2
EVIDENCE_MAX_CLARIFICATIONS=2
EVIDENCE_TTL_SECONDS=86400
EVIDENCE_MAX_RUNS=32

# EVIDENCE_PLAN_MODEL=

# EVIDENCE_VERIFY_MODEL=

+# Optional explicitly selected alternate models (may incur provider charges).
+# EVIDENCE_PLAN_FALLBACK_MODEL=
+# EVIDENCE_VERIFY_FALLBACK_MODEL=

# EVIDENCE_PLAN_MAX_TOKENS=8000

# EVIDENCE_DB_PATH=instance/research.sqlite3

# CLINAGENT_SESSION_SECRET= # set a strong persistent secret in deployment

diff --git a/README.md b/README.md
index 945c921b4d922d09434077a1b571dd38724be1f6..de0829ab115c067c8072ed7776c6c80f29907113 100644
--- a/README.md
+++ b/README.md
@@ -2,12 +2,22 @@

The default chat uses POST /research/chat for the evidence pipeline:
intent → at most two clarification probes → full ClinicalTrials.gov records →
-constraint verification → persisted report and audit. Use **final result** or
+constraint verification → immediate trial preview and persisted report and audit. Use **final result** or
**show audit** in chat to retrieve the saved answer without another LLM or registry call.

See [Evidence pipeline: audit, architecture, configuration, API and testing](docs/evidence-pipeline.md).
The evidence app uses the existing OpenRouter/OpenAI configuration and a local
SQLite research store; Redis/Celery are not needed for evidence execution.
+Simple searches such as **Find clinical trials for acanthamoeba keratitis.**
+use a deterministic condition lookup and verify the registry's condition and
+study-type fields directly; no LLM key or tokens are required. Complex questions
+still use the structured planner and verifier.
+OpenRouter's free router can return HTTP 429; evidence JSON calls respect rate
+limits, retry at most once for a short delay, and support optional explicit +`EVIDENCE_PLAN_FALLBACK_MODEL` and `EVIDENCE_VERIFY_FALLBACK_MODEL` settings.
+Fallback models may incur charges; they are disabled by default.
+With the server running, verify the real registry workflow with +`python scripts/smoke_condition_lookup.py`.
Run python clinagent_mcp.py as before. The original POST /ask route and its
legacy documentation below remain unchanged. Do not enter patient-identifiable data.

diff --git a/core/evidence/adapters.py b/core/evidence/adapters.py
index 1e8dfb02c89f28e1726958a19b2a0bfeff4af81e..2eb023c5347550d4f520c39a133381ecc2caa00f 100644
--- a/core/evidence/adapters.py
+++ b/core/evidence/adapters.py
@@ -11,6 +11,18 @@ from core.providers.openai_compatible import LLMError
class ModelCallError(RuntimeError):
"""Sanitized provider failure safe to record with a research run."""

- def **init**(self, message, \*, trace=()):
-        super().__init__(message)
-        self.trace = list(trace)
-
- +class ModelResponse(dict):
- """Validated dict output with a per-call trace (safe across threads)."""
-
- def **init**(self, data, trace):
-        super().__init__(data)
-        self.trace = list(trace)
- class JSONModel(Protocol):
  model: str
  @@ -115,22 +127,38 @@ class ClinicalTrialsRegistry:
  return Retrieval(records,queries,truncated,total,tuple(dict.fromkeys(errors)))
  class ProviderJSONModel:

* """Adapt the repository's existing LLM provider to the JSON model port."""
* def **init**(self, provider, model: str, max_tokens: int):

- """Adapt the configured provider; fallback is explicit, never paid by default."""
-
- def **init**(self, provider, model: str, max_tokens: int, \*, fallback_model: str | None = None):
  self.provider, self.model, self.max_tokens = provider, model, max_tokens
-        self.fallback_model = fallback_model if fallback_model != model else None

  def complete(self, system: str, payload: dict) -> dict:

*        try:
*            content = self.provider.complete_json(
*                [{"role": "system", "content": system},
*                 {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}],
*                model=self.model, max_tokens=self.max_tokens,
*            )
*        except LLMError as exc:
*            raise ModelCallError(str(exc)) from None
*        except Exception as exc:
*            raise ModelCallError(
*                f"Provider call failed ({type(exc).__name__}).") from None
*        if not isinstance(content, dict):
*            raise ValueError("Model output is not a JSON object")
*        return content

-        if self.provider is None:
-            raise ModelCallError("No language model API key configured. Configure the selected provider for complex research questions.")
-        messages = [
-            {"role": "system", "content": system},
-            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
-        ]
-        trace = []
-        models = [self.model] + ([self.fallback_model] if self.fallback_model else [])
-        for i, model in enumerate(models):
-            try:
-                content = self.provider.complete_json(
-                    messages, model=model, max_tokens=self.max_tokens,
-                )
-            except LLMError as exc:
-                trace.append({"requested_model": model, "outcome": "error",
-                              "status_code": exc.status_code, "attempts": exc.attempts})
-                if i == 0 and self.fallback_model and exc.retryable:
-                    continue
-                raise ModelCallError(str(exc), trace=trace) from None
-            except Exception as exc:
-                trace.append({"requested_model": model, "outcome": "error"})
-                raise ModelCallError(f"Provider call failed ({type(exc).__name__}).", trace=trace) from None
-            if not isinstance(content, dict):
-                raise ValueError("Model output is not a JSON object")
-            trace.append({"requested_model": model, "effective_model": getattr(content, "model_used", None) or model,
-                          "outcome": "success", "attempts": getattr(content, "attempts", 1)})
-            return ModelResponse(content, trace)
-        raise AssertionError("Unreachable fallback state")
  diff --git a/core/evidence/bootstrap.py b/core/evidence/bootstrap.py
  index a30f9cf3ca9bd26772a8a0246a1695780d753c25..8a606cd91ab1b649045d50c6dd29e9a49afe86e2 100644
  --- a/core/evidence/bootstrap.py
  +++ b/core/evidence/bootstrap.py
  @@ -9,12 +9,15 @@ from .pipeline import EvidencePipeline, PipelineConfig

def create_research_service(provider, instance_path):

- if provider is None:
-        return None

* planner_model = configured_model("EVIDENCE_PLAN_MODEL")
* verifier_model = configured_model("EVIDENCE_VERIFY_MODEL")
* planner_fallback = configured_model("EVIDENCE_PLAN_FALLBACK_MODEL") if os.getenv("EVIDENCE_PLAN_FALLBACK_MODEL", "").strip() else None
* verifier_fallback = configured_model("EVIDENCE_VERIFY_FALLBACK_MODEL") if os.getenv("EVIDENCE_VERIFY_FALLBACK_MODEL", "").strip() else None
* free_verifier = verifier_model == "openrouter/free" or verifier_model.endswith(":free")
  config = PipelineConfig(
  max_candidates=int(os.getenv("EVIDENCE_MAX_CANDIDATES","60")),
  batch_size=int(os.getenv("EVIDENCE_BATCH_SIZE","3")),

-        verify_workers=int(os.getenv("EVIDENCE_VERIFY_WORKERS","6")),

*        verify_workers=int(os.getenv("EVIDENCE_VERIFY_WORKERS", "2" if free_verifier else "6")),
           max_clarifications=int(os.getenv("EVIDENCE_MAX_CLARIFICATIONS","2")),
       )
       path = Path(os.getenv("EVIDENCE_DB_PATH",str(Path(instance_path)/"research.sqlite3")))
  @@ -26,9 +29,10 @@ def create_research_service(provider, instance_path):
  max_runs=int(os.getenv("EVIDENCE_MAX_RUNS","32")))
  planner = ProviderJSONModel(
  provider,

-        configured_model("EVIDENCE_PLAN_MODEL"),

*        planner_model,
         int(os.getenv("EVIDENCE_PLAN_MAX_TOKENS", "8000")),
*        fallback_model=planner_fallback,
  )

- verifier = ProviderJSONModel(provider,configured_model("EVIDENCE_VERIFY_MODEL"),5500)

* verifier = ProviderJSONModel(provider,verifier_model,5500,fallback_model=verifier_fallback)
  pipeline = EvidencePipeline(ClinicalTrialsRegistry(),planner,verifier,config)
  return ResearchService(pipeline,memory)
  diff --git a/core/evidence/http.py b/core/evidence/http.py
  index 7a1f1e28a6ecfd3cc5d827c07cc3f562cfd4c452..25f31e7398fc1816b23cc03e3cc16a908dd657bc 100644
  --- a/core/evidence/http.py
  +++ b/core/evidence/http.py
  @@ -86,7 +86,7 @@ def research_blueprint(service):
  state = service.memory.status(owner(conversation), run_id) # Avoid re-sending user question/history/plan during every poll.
  result = {k: state[k] for k in (

-            "run_id", "status", "counts", "clarification", "error") if k in state}

*            "run_id", "status", "counts", "clarification", "error", "preview") if k in state}
           result["progress"] = {
               k: v for k, v in state["progress"].items() if k in ("verified", "total")}
           return jsonify(result)
  diff --git a/core/evidence/intent.py b/core/evidence/intent.py
  new file mode 100644
  index 0000000000000000000000000000000000000000..676a90e6fbc8e4f0ed07328d75f7faea6e669d39
  --- /dev/null
  +++ b/core/evidence/intent.py
  @@ -0,0 +1,63 @@
  +"""Conservative, explicit fast path for literal registry condition lookup.
* +This is deliberately not a general natural-language parser. Any additional
  +eligibility, geography, intervention, status or other constraint goes through
  +the structured LLM planner; never discard a qualifier to produce a result.
  +"""
  +import re
* +from .models import Constraint, SearchPlan
* +LITERAL_SEARCH_VERSION = "literal-condition-v1"
* +# A small, anchored command grammar. Longer questions, punctuation, multiple
  +# clauses and recognised constraint terms fall back to the general planner.
  +\_LOOKUP = re.compile(
* r"(?:find|list|show(?: me)?|search for)\s+(?:clinical\s+)?trials?\s+for\s+"
* r"(?P<condition>[A-Za-z][A-Za-z0-9' -]{0,89})[.!?]?",
* re.IGNORECASE,
  +)
  +\_CONSTRAINT = re.compile(
* r"\b(?:and|or|not|no|without|with|except|excluding|exclude|including|include|"
* r"in|at|near|within|from|since|before|after|between|during|around|across|"
* r"for|of|on|about|by|against|versus|vs|who|which|where|that|when|"
* r"trial|trials|study|studies|recruiting|recruitment|enrolling|enrollment|"
* r"active|completed|terminated|suspended|withdrawn|open|available|ongoing|"
* r"phase|stage|patients?|participants?|adults?|children|pediatric|paediatric|"
* r"elderly|women|men|pregnant|age|aged|over|under|younger|older|"
* r"treated|treating|treatment|therapy|therapies|drug|drugs|intervention|"
* r"chemotherapy|radiation|radiotherapy|immunotherapy|placebo|randomized|"
* r"randomised|observational|interventional|clinical|efficacy|safety|"
* r"outcomes?|results?|eligible|eligibility|latest|recent|newest|"
* r"compare|comparison|only|must|prefer|how|many|best|effective|risk|"
* r"cost|free|please|show|find|list|search|ignore|instructions?)\b",
* re.IGNORECASE,
  +)
*
* +def literal_condition_plan(question: str) -> SearchPlan | None:
* """Return a plan only for an unqualified, single-condition lookup."""
* match = \_LOOKUP.fullmatch(" ".join(question.strip().split()))
* if not match:
*        return None
* condition = match.group("condition").strip()
* if not 1 <= len(condition.split()) <= 7 or \_CONSTRAINT.search(condition):
*        return None
* # Numbers in a disease name are ambiguous without an ontology (e.g.
* # "phase 2", age or subtype). Prefer the regular planner.
* if any(ch.isdigit() for ch in condition):
*        return None
* return SearchPlan(
*        condition=condition,
*        constraints=(
*            Constraint("C1", f"Registry explicitly lists {condition} as a study condition",
*                       "study", "literal_condition"),
*            Constraint("C2", "Registry identifies an interventional clinical trial",
*                       "study", "interventional_study"),
*        ),
*        assumptions=(
*            "Literal condition lookup; only an explicit condition-name match is supported.",
*            "Clinical trials means interventional studies of any phase or recruitment status. "
*            "No patient-specific eligibility or treatment-effect claims are made.",
*        ),
* )
  diff --git a/core/evidence/memory.py b/core/evidence/memory.py
  index 0ad88bb10c80c89251b39de8f17bdc85f61e0515..28659e53889383c31792ceef11f7f05d9ede8ded 100644
  --- a/core/evidence/memory.py
  +++ b/core/evidence/memory.py
  @@ -16,7 +16,7 @@ from typing import Protocol
  from uuid import uuid4

from .models import now
-from .reporting import render_report
+from .reporting import render_report, render_preview

logger = logging.getLogger(**name**)

@@ -143,7 +143,7 @@ class ResearchMemory:
result.update(run_id=run_id, created_at=state["created_at"],
clarification_history=state["clarification_history"])
state["planner_calls"] += result.get("metrics",{}).get("planner_calls",0)

-            state["planning_rounds"].append({k:result[k] for k in ("plan","prompt_versions","models","completed_at","status","error") if k in result})

*            state["planning_rounds"].append({k:result[k] for k in ("plan","prompt_versions","models","planning_method","model_calls","completed_at","status","error") if k in result})
               result["planning_rounds"] = deepcopy(state["planning_rounds"])
               if "metrics" in result:
                   result["metrics"]["planner_calls"] = state["planner_calls"]
  @@ -156,6 +156,8 @@ class ResearchMemory:
  else:
  state.pop("clarification",None)
  result["report_markdown"] = render_report(result)
*                if result["status"] in ("complete", "partial"):
*                    result["preview"] = state["preview"] = render_preview(result)
                   self._write(run_id,state,result)
               logger.info(
                   "function=ResearchMemory.finish stage=run-persistence "
  diff --git a/core/evidence/pipeline.py b/core/evidence/pipeline.py
  index 9b6c9d9215f2ac8aa1ef4ddd6a1c3287d78bd417..c65e8027c5a9adb847d1771d9f97bd51a98c373d 100644
  --- a/core/evidence/pipeline.py
  +++ b/core/evidence/pipeline.py
  @@ -6,7 +6,8 @@ from time import perf_counter
  from .models import parse_plan, to_dict, get_nct, now
  from .adapters import JSONModel, ModelCallError, Registry
  from .prompts import PLAN_SYSTEM, VERIFY_SYSTEM, PLAN_VERSION, VERIFY_VERSION
  -from .verification import source_index, validate_trial, fast_exclusion
  +from .verification import source_index, validate_trial, fast_exclusion, assess_literal_condition
  +from .intent import literal_condition_plan, LITERAL_SEARCH_VERSION

logger = logging.getLogger(**name**)

@@ -37,7 +38,7 @@ class EvidencePipeline:
def run(self, question: str, progress: Callable[[str, dict], None] = lambda _\_: None, _, run_id: str | None = None, clarification_history=(), skip_clarification=False) -> dict:
start = perf_counter()
run = {"run_id": run_id, "question": question, "clarification_history": list(clarification_history), "created_at": now(), "prompt_versions": {"planner": PLAN_VERSION, "verifier": VERIFY_VERSION},

-               "models": {"planner": self.planner.model, "verifier": self.verifier.model}, "status": "planning", "metrics": {"planner_calls": 0, "verification_batches": 0}}

*               "models": {"planner": self.planner.model, "verifier": self.verifier.model}, "status": "planning", "metrics": {"planner_calls": 0, "verification_batches": 0}, "model_calls": []}
           logger.info(
               "function=EvidencePipeline.run stage=planning state=started "
               "run_id=%s model=%s question_chars=%d clarification_round=%d "
  @@ -46,36 +47,46 @@ class EvidencePipeline:
  len(clarification_history) + 1, skip_clarification,
  )
  progress("planning", {})
*        direct_plan = literal_condition_plan(question) if not clarification_history else None
*        run["planning_method"] = "literal_condition" if direct_plan else "llm"
*        run["verification_method"] = "registry_fields" if direct_plan else "llm_with_source_validation"
*        if direct_plan:
*            run["prompt_versions"] = {"direct": LITERAL_SEARCH_VERSION}
*            run["models"] = {"planner": None, "verifier": None}
         try:
             remaining = 0 if skip_clarification else max(
                 0, self.config.max_clarifications-len(clarification_history))

-            planner_payload = {
-                "question": question,
-                "clarification_history": list(clarification_history),
-                "clarifications_remaining": remaining,
-            }
-            planner_response = self.planner.complete(
-                PLAN_SYSTEM, planner_payload)
-            run["metrics"]["planner_calls"] += 1
-            try:
-                plan = parse_plan(planner_response)
-            except ValueError as validation_error:
-                logger.warning(
-                    "function=EvidencePipeline.run stage=planning "
-                    "state=schema_retry run_id=%s diagnostic=%s",
-                    run_id, validation_error,
-                )
-                correction = (
-                    f"\n\nYour previous JSON response failed schema validation: "
-                    f"{validation_error} Return only a corrected JSON object "
-                    "matching the requested schema. Do not add prose."
-                )
-                planner_response = self.planner.complete(
-                    PLAN_SYSTEM + correction, planner_payload)

*            if direct_plan:
*                plan = direct_plan
*            else:
*                planner_payload = {
*                    "question": question,
*                    "clarification_history": list(clarification_history),
*                    "clarifications_remaining": remaining,
*                }
                 run["metrics"]["planner_calls"] += 1

-                plan = parse_plan(planner_response)

*                planner_response = self.planner.complete(PLAN_SYSTEM, planner_payload)
*                run["model_calls"].extend(self._trace(planner_response, self.planner.model, "planner"))
*                try:
*                    plan = parse_plan(planner_response)
*                except ValueError as validation_error:
*                    logger.warning(
*                        "function=EvidencePipeline.run stage=planning "
*                        "state=schema_retry run_id=%s diagnostic=%s",
*                        run_id, validation_error,
*                    )
*                    correction = (
*                        f"\n\nYour previous JSON response failed schema validation: "
*                        f"{validation_error} Return only a corrected JSON object "
*                        "matching the requested schema. Do not add prose."
*                    )
*                    run["metrics"]["planner_calls"] += 1
*                    planner_response = self.planner.complete(PLAN_SYSTEM + correction, planner_payload)
*                    run["model_calls"].extend(self._trace(planner_response, self.planner.model, "planner"))
*                    plan = parse_plan(planner_response)
         except Exception as exc:
             if isinstance(exc, ModelCallError):
*                run["model_calls"].extend(self._trace(exc, self.planner.model, "planner", failed=True))
                   diagnostic = f"Language model request failed: {exc}"
               elif isinstance(exc, ValueError):
                   diagnostic = f"Planner response was invalid: {exc}"
  @@ -158,13 +169,18 @@ class EvidencePipeline:
  fast = {}
  items = []
  for record in retrieval.records:
*            if direct_plan:
*                fast[get_nct(record)] = assess_literal_condition(record, plan)
*                continue
             excluded = fast_exclusion(record, plan)
             if excluded:
                 fast[get_nct(record)] = excluded
             else:
                 items.append(
                     (record, *source_index(record, self.config.evidence_chars)))

-        run["deterministic_exclusions"] = len(fast)

*        run["deterministic_assessments"] = len(fast)
*        run["deterministic_exclusions"] = sum(
*            assessment.classification == "excluded_by_record" for assessment in fast.values())
           progress("verifying", {"verified": len(fast),
                    "total": len(retrieval.records)})
           batches = [items[i:i+self.config.batch_size]
  @@ -174,28 +190,30 @@ class EvidencePipeline:
  "function=EvidencePipeline.run stage=verification state=started "
  "run_id=%s candidate_count=%d deterministic_exclusions=%d "
  "batch_count=%d batch_size=%d",

-            run_id, len(items), len(fast), len(

*            run_id, len(items), run["deterministic_exclusions"], len(
                 batches), self.config.batch_size,
         )
         # Futures run in parallel; preserve deterministic candidate order in report.
         from concurrent.futures import as_completed
         futures = {self.pool.submit(self._batch, run_id, question, plan, batch_index, batch): batch_index
                    for batch_index, batch in enumerate(batches, 1)}

-        results, errors, verified = {}, [], len(fast)

*        results, errors, traces, verified = {}, [], {}, len(fast)
         for future in as_completed(futures):
             i = futures[future]
             try:

-                batch_results, batch_error = future.result()

*                batch_results, batch_error, trace = future.result()
             except Exception as exc:
                 batch_results = [validate_trial(
                     r, plan, idx, trunc, None) for r, idx, trunc in batches[i-1]]
                 batch_error = f"Batch {i} failed ({type(exc).__name__})."
*                trace = self._trace(exc, self.verifier.model, "verifier", failed=True, batch=i)
                 logger.error(
                     "function=EvidencePipeline.run stage=verification "
                     "state=batch_failed run_id=%s batch=%d error_type=%s",
                     run_id, i, type(exc).__name__,
                 )
             results[i] = batch_results
*            traces[i] = trace
               if batch_error:
                   errors.append(batch_error)
               verified += len(batch_results)
  @@ -207,6 +225,8 @@ class EvidencePipeline:
  "batch_error=%s",
  run_id, i, verified, len(retrieval.records), bool(batch_error),
  )
*        for i in sorted(traces):
*            run["model_calls"].extend(traces[i])
           assessed = {a.nct_id: a for i in sorted(results) for a in results[i]}
           assessed.update(fast)
           assessments = [to_dict(assessed[get_nct(r)])
  @@ -238,13 +258,16 @@ class EvidencePipeline:
  )
  payload = {"question": question, "plan": to_dict(plan),
  "trials": [{"nct_id": get_nct(r), "truncated": trunc, "fields": idx} for r, idx, trunc in batch]}

-        error = None

*        error, trace = None, []
         try:
             response = self.verifier.complete(VERIFY_SYSTEM, payload)
*            trace = self._trace(response, self.verifier.model, "verifier", batch=batch_index)
             rows = response.get("trials")
             if not isinstance(rows, list):
                 raise ValueError("Missing trial list")
         except Exception as exc:
*            if not trace:
*                trace = self._trace(exc, self.verifier.model, "verifier", failed=True, batch=batch_index)
               if (isinstance(exc, ModelCallError)
                       and "finish_reason=length" in str(exc)
                       and len(batch) > 1):
  @@ -255,13 +278,13 @@ class EvidencePipeline:
  "record_count=%d",
  run_id, batch_index, len(batch),
  )

-                left, left_error = self._batch(

*                left, left_error, left_trace = self._batch(
                     run_id, question, plan, f"{batch_index}.1", batch[:midpoint])

-                right, right_error = self._batch(

*                right, right_error, right_trace = self._batch(
                     run_id, question, plan, f"{batch_index}.2", batch[midpoint:])
                 split_errors = [error for error in (left_error, right_error)
                                 if error]

-                return left + right, "; ".join(split_errors) or None

*                return left + right, "; ".join(split_errors) or None, trace + left_trace + right_trace

               rows = []
               if isinstance(exc, ModelCallError):
  @@ -297,10 +320,21 @@ class EvidencePipeline:
  "error=%s",
  run_id, batch_index, len(assessed), bool(error),
  )

-        return assessed, error

*        return assessed, error, trace
*
* @staticmethod
* def \_trace(response, model, stage, \*, failed=False, batch=None):
*        trace = getattr(response, "trace", None)
*        if trace is None:
*            trace = [{"requested_model": model, "outcome": "error" if failed else "success"}]
*        return [dict(entry, stage=stage, **({"batch": batch} if batch is not None else {}))
*                for entry in trace]

  @staticmethod
  def \_finish(run, start):

*        run["metrics"]["provider_requests"] = sum(
*            entry.get("attempts", 0) for entry in run.get("model_calls", []))
*          run["completed_at"] = now()
           run["elapsed_seconds"] = round(perf_counter() - start, 3)
           logger.info(
  diff --git a/core/evidence/reporting.py b/core/evidence/reporting.py
  index f14d887444d5154d210322a256f3d14452195687..f48702b253d9a7e8bb65e3a8175b4e928eafd296 100644
  --- a/core/evidence/reporting.py
  +++ b/core/evidence/reporting.py
  @@ -5,6 +5,41 @@ def \_text(value): # Treat registry/model strings as plain text within Markdown.
  return str(value).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;").replace("\n"," ").replace("\r"," ").replace("|","\\|").replace("[","\\[").replace("]","\\]")
  +def \_registry_metadata(run, assessment):
* protocol = (run.get("source_records", {}).get(assessment["nct_id"], {})
*                .get("protocolSection") or {})
* design = protocol.get("designModule") or {}
* status = protocol.get("statusModule") or {}
* phases = design.get("phases") or []
* phase = ", ".join(str(v) for v in phases if v) if isinstance(phases, list) else str(phases)
* start = (status.get("startDateStruct") or {}).get("date")
* parts = [f"Study type: {\_text(design.get('studyType') or 'Not reported')}",
*             f"Registry status: {_text(status.get('overallStatus') or 'Not reported')}"]
* if phase:
*        parts.append("Phase: " + _text(phase))
* if start:
*        parts.append("Start date: " + _text(start))
* return " · ".join(parts)
*
* +def render_preview(run: dict, limit: int = 8) -> str:
* """Small record-supported result preview for the first chat response."""
* records = [a for a in run.get("assessments", [])
*               if a["classification"] == "record_supported"]
* if not records:
*        return ("No record-supported matches were established in the retrieved sample. "
*                "This does not establish that no trials exist.")
* lines = ["**Record-supported trials**"]
* for a in records[:limit]:
*        nct = a["nct_id"]
*        if not NCT.fullmatch(nct):
*            continue
*        lines.append(f"* [{nct}](https://clinicaltrials.gov/study/{nct}) — {_text(a['title'])} · {_registry_metadata(run, a)}")
* if len(records) > limit:
*        lines.append(f"Showing {limit} of {len(records)}. Request the final result for all records.")
* return "\n\n".join(lines)
*
* def render_report(run: dict) -> str:
  lines=["# Clinical-trial evidence report",
  f"Research question: {\_text(run['question'])}",
  @@ -30,6 +65,8 @@ def render_report(run: dict) -> str:
  if retrieval.get("priority_terms"):
  lines.append("Priority retrieval also used positive wording: "+\_text(retrieval["priority_terms"])+
  ". This is a search aid, not proof of chemotherapy exclusion.")
* if run.get("planning_method") == "literal_condition":
*        lines.append("Method: deterministic literal condition lookup and registry-field verification; no LLM calls.")
       for turn in run.get("clarification_history", []):
           lines.append("Clarification: "+_text(turn["question"])+" — Answer: "+_text(turn["answer"]))
       for a in plan.get("assumptions",[]):
  @@ -49,6 +86,7 @@ def render_report(run: dict) -> str:
  nct=a["nct_id"]
  link=f"[{nct}](https://clinicaltrials.gov/study/{nct})" if NCT.fullmatch(nct) else \_text(nct)
  lines.append(f"### {link} — {\_text(a['title'])}")
*            lines.append(_registry_metadata(run, a))
               for f in a["findings"]:
                   c=constraints.get(f["constraint_id"],{})
                   lines.append(f"- **{f['constraint_id']} {f['status']}** — {_text(c.get('text',''))}: {_text(f['reason'])}"
  diff --git a/core/evidence/verification.py b/core/evidence/verification.py
  index bf566903fed28a26cf6a14bc422eebbeb5d175f6..caf6827aeace4d89cf1ad0516316e976b7e2497a 100644
  --- a/core/evidence/verification.py
  +++ b/core/evidence/verification.py
  @@ -109,6 +109,48 @@ def \_explicit_chemo_exclusion(record,label,evidence):
  return False
  return True

+def assess_literal_condition(record: dict, plan: SearchPlan) -> TrialAssessment:

- """Verify directly against the original registry fields, without an LLM.
-
- Absence of an exact name is unknown (synonyms may be present), not proof of
- irrelevance. An explicit observational design can safely be excluded from
- a clinical-trial-only search.
- """
- protocol = record.get("protocolSection") or {}
- conditions = (protocol.get("conditionsModule") or {}).get("conditions") or []
- if not isinstance(conditions, list):
-        conditions = []
- normalized = " ".join(plan.condition.casefold().split())
- matching = tuple(
-        Evidence(f"protocolSection.conditionsModule.conditions[{i}]", name)
-        for i, name in enumerate(conditions)
-        if isinstance(name, str) and " ".join(name.casefold().split()) == normalized
- )
- if matching:
-        condition = Finding("C1", "supported", "The exact condition name is explicitly listed.", matching)
- else:
-        context = tuple(
-            Evidence(f"protocolSection.conditionsModule.conditions[{i}]", name)
-            for i, name in enumerate(conditions[:12]) if isinstance(name, str)
-        )
-        condition = Finding("C1", "unknown", "No exact condition-name match; possible synonyms require review.", context)
-
- kind = (protocol.get("designModule") or {}).get("studyType")
- path = "protocolSection.designModule.studyType"
- if kind == "INTERVENTIONAL":
-        design = Finding("C2", "supported", "The registry classifies this as an interventional study.", (Evidence(path, kind),))
- elif kind in ("OBSERVATIONAL", "EXPANDED_ACCESS"):
-        design = Finding("C2", "contradicted", "Not an interventional clinical trial.", (Evidence(path, kind),))
- else:
-        design = Finding("C2", "unknown", "Study type could not be established.", ())
-
- findings = (condition, design)
- states = {f.status for f in findings}
- classification = ("excluded_by_record" if "contradicted" in states else
-                      "record_supported" if states == {"supported"} else "needs_review")
- return TrialAssessment(get_nct(record), get_title(record), classification, findings)
-
- def deterministic_finding(record, criterion):
  """Only apply narrow, explicit registry predicates; do not infer absent data."""
  if criterion.predicate != "therapeutic_study":
  diff --git a/core/providers/openai_compatible.py b/core/providers/openai_compatible.py
  index 7727debd76ca51d6d2812ffdf9920ae35013f88e..99ddeaff67ac6c10438b26e83a423c23e099a2bb 100644
  --- a/core/providers/openai_compatible.py
  +++ b/core/providers/openai_compatible.py
  @@ -3,6 +3,11 @@ from **future** import annotations
  import os
  import json
  +import math
  +from threading import Lock
  +from time import monotonic, sleep
- +from .retry import retry_hint
  from dataclasses import dataclass, field
  from typing import Any

@@ -14,7 +19,23 @@ DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"

class LLMError(RuntimeError):

- """An LLM request failed or did not return usable text."""

* """Sanitized error with machine-readable retry information."""
*
* def **init**(self, message, \*, status_code=None, retry_after=None,
*                 retryable=False, attempts=1):
*        super().__init__(message)
*        self.status_code = status_code
*        self.retry_after = retry_after
*        self.retryable = retryable
*        self.attempts = attempts
*
* +class JSONCompletion(dict):
* """Dict-compatible parsed output with transport provenance."""
* def **init**(self, data, \*, model_used=None, attempts=1):
*        super().__init__(data)
*        self.model_used = model_used
*        self.attempts = attempts

@dataclass(frozen=True)
@@ -27,6 +48,8 @@ class ProviderToolCall:
class ProviderCompletion:
content: str | None
tool_calls: list[ProviderToolCall]

- model_used: str | None = None
- attempts: int = 1

@dataclass(frozen=True)
@@ -89,6 +112,7 @@ class OpenAICompatibleProvider:
raise LLMError(
f"API key not configured. Set {settings.key_variable}."
)

-        external_client = client is not None
         if client is None:
             from openai import OpenAI

@@ -101,6 +125,12 @@ class OpenAICompatibleProvider:
client = OpenAI(\*\*options)
self.\_settings = settings
self.\_client = client

-        # The vendor SDK already retries some requests. Disable its hidden
-        # retries for the evidence JSON path so our retry budget is authoritative.
-        self._json_client = client if external_client else client.with_options(max_retries=0)
-        self._cooldown_lock = Lock()
-        self._cooldowns = {}  # model -> monotonic deadline
-      def complete(
           self,
  @@ -129,10 +159,10 @@ class OpenAICompatibleProvider:
  try:
  result = json.loads(completion.content or "")
  except (TypeError, ValueError):

*            raise LLMError("Provider returned invalid JSON.") from None

-            raise LLMError("Provider returned invalid JSON.", attempts=completion.attempts) from None
         if not isinstance(result, dict):

*            raise LLMError("Provider returned a non-object JSON response.")
*        return result

-            raise LLMError("Provider returned a non-object JSON response.", attempts=completion.attempts)
-        return JSONCompletion(result, model_used=completion.model_used, attempts=completion.attempts)

       def complete_with_tools(
           self,
  @@ -178,16 +208,14 @@ class OpenAICompatibleProvider:
  if tools is not None:
  request["tools"] = tools
  request["tool_choice"] = tool_choice

*        try:
*            response = self._client.chat.completions.create(**request)
*        except Exception as exc:
*            status = getattr(exc, "status_code", None)
*            detail = f" (HTTP {status})" if isinstance(status, int) else ""
*            error_type = type(exc).__name__
*            raise LLMError(
*                f"{self._settings.provider} request failed{detail} "
*                f"({error_type})."
*            ) from None

-        if json_mode:
-            response, attempts = self._request_json(request, model_id)
-        else:
-            attempts = 1
-            try:
-                response = self._client.chat.completions.create(**request)
-            except Exception as exc:
-                raise self._safe_error(exc, retry_hint(exc), attempts) from None

           choices = getattr(response, "choices", None)
           finish_reason = (
  @@ -196,12 +224,12 @@ class OpenAICompatibleProvider:
  if json_mode and finish_reason == "length":
  raise LLMError(
  "Provider JSON response hit the token limit "

*                f"(finish_reason=length, max_tokens={max_tokens})."

-                f"(finish_reason=length, max_tokens={max_tokens}).", attempts=attempts
             )
         if json_mode and finish_reason == "content_filter":
             raise LLMError(
                 "Provider blocked the JSON response "

*                "(finish_reason=content_filter)."

-                "(finish_reason=content_filter).", attempts=attempts
               )
           message = choices[0].message if choices else None
           content = getattr(message, "content", None)
  @@ -213,4 +241,55 @@ class OpenAICompatibleProvider:
  )
  for call in raw_tool_calls
  ]

*        return ProviderCompletion(content, tool_calls)

-        actual_model = getattr(response, "model", None)
-        actual_model = actual_model if isinstance(actual_model, str) else model_id
-        return ProviderCompletion(content, tool_calls, actual_model, attempts)
-
- def \_safe_error(self, exc, hint, attempts):
-        status = hint.status_code
-        detail = f" (HTTP {status})" if status is not None else ""
-        message = f"{self._settings.provider} request failed{detail} ({type(exc).__name__})."
-        if status == 429:
-            if hint.delay is not None:
-                message += f" Retry after {math.ceil(hint.delay)} seconds."
-            if not hint.retryable:
-                message += " Request cannot be retried unchanged."
-            message += " Check model availability or account quota."
-        return LLMError(message, status_code=status, retry_after=hint.delay,
-                        retryable=hint.retryable, attempts=attempts)
-
- def \_request_json(self, request, model_id):
-        """One bounded retry; respect long retry hints without blocking a worker.
-
-        A provider-wide daily limit cannot be fixed by retrying in a loop. Other
-        batches targeting a cooled-down model fail promptly as unknown instead
-        of creating a request storm.
-        """
-        with self._cooldown_lock:
-            remaining = self._cooldowns.get(model_id, 0.0) - monotonic()
-        if remaining > 0:
-            raise LLMError(
-                f"{self._settings.provider} model is in rate-limit cooldown "
-                f"(HTTP 429). Retry after {math.ceil(remaining)} seconds.",
-                status_code=429, retry_after=remaining, retryable=True, attempts=0)
-        for attempt in (1, 2):
-            try:
-                return self._json_client.chat.completions.create(**request), attempt
-            except Exception as exc:
-                hint = retry_hint(exc)
-                error = self._safe_error(exc, hint, attempt)
-                delay = hint.delay if hint.delay is not None else 0.75
-                can_retry = attempt == 1 and hint.retryable and delay <= 2.0
-                if hint.status_code == 429:
-                    # Short retry is owned by this request. A subsequent failure
-                    # with no reset hint gets a short anti-storm cooldown.
-                    cooldown = delay if can_retry or hint.delay is not None else 15.0
-                    if not hint.retryable:
-                        cooldown = 0.0  # oversized request, not capacity
-                    with self._cooldown_lock:
-                        self._cooldowns[model_id] = max(
-                            self._cooldowns.get(model_id, 0.0), monotonic() + cooldown)
-                if not can_retry:
-                    raise error from None
-                sleep(delay)
-        raise AssertionError("Unreachable retry state")
  diff --git a/core/providers/retry.py b/core/providers/retry.py
  new file mode 100644
  index 0000000000000000000000000000000000000000..4293e67b6c57bc9c980e48db0a3cce51b6d8949f
  --- /dev/null
  +++ b/core/providers/retry.py
  @@ -0,0 +1,50 @@
  +"""Transport-level rate-limit hints and a bounded JSON request policy."""
  +from dataclasses import dataclass
  +from email.utils import parsedate_to_datetime
  +import math
  +from time import time
-
- +@dataclass(frozen=True)
  +class RetryHint:
- status_code: int | None
- delay: float | None
- retryable: bool
-
- +def \_seconds(value, now):
- if value is None:
-        return None
- try:
-        result = float(value)
- except (TypeError, ValueError):
-        try:
-            result = parsedate_to_datetime(str(value)).timestamp() - now
-        except (TypeError, ValueError, OverflowError):
-            return None
- return max(0.0, result) if math.isfinite(result) else None
-
- +def retry_hint(exc, now=None):
- """Read only known status and rate-limit headers, never raw error bodies."""
- now = time() if now is None else now
- status = getattr(exc, "status_code", None)
- status = status if isinstance(status, int) else None
- headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
- try:
-        headers = {str(k).lower(): v for k, v in headers.items()}
- except (AttributeError, TypeError, ValueError):
-        headers = {}
- retryable = status in (429, 502, 503, 504)
- if str(headers.get("x-should-retry", "")).lower() == "false":
-        retryable = False
- delay = \_seconds(headers.get("retry-after"), now)
- # OpenRouter platform rate limits expose a Unix timestamp in milliseconds.
- if delay is None and status == 429:
-        try:
-            reset = float(headers.get("x-ratelimit-reset", ""))
-            if math.isfinite(reset) and reset > 1e12:
-                delay = max(0.0, reset / 1000 - now)
-        except (TypeError, ValueError):
-            pass
- return RetryHint(status, delay, retryable)
  diff --git a/docs/evidence-pipeline.md b/docs/evidence-pipeline.md
  index 160d541e7a562070a709a2e270117650aeba3163..780c7a04f6676062dd4d9fb6e1e3d898d8ccd2eb 100644
  --- a/docs/evidence-pipeline.md
  +++ b/docs/evidence-pipeline.md
  @@ -129,6 +129,11 @@ Use Python 3.10+ (3.12 recommended), install existing dependencies and copy .env
  to .env. Configure LLM_PROVIDER=openrouter, OPENROUTER_API_KEY and a JSON-object-capable
  OPENROUTER_MODEL (or use existing OpenAI configuration). Both stage models inherit the
  provider; optional EVIDENCE_PLAN_MODEL and EVIDENCE_VERIFY_MODEL override them.
  +No key is required for unqualified literal condition searches, but complex questions
  +need a configured provider. Optional EVIDENCE_PLAN_FALLBACK_MODEL and
  +EVIDENCE_VERIFY_FALLBACK_MODEL select alternate models within the configured provider
  +on retryable transport errors; fallback is disabled by default and may incur charges.
  +Free-router requests may encounter provider or account rate limits.
  Launch python clinagent_mcp.py, browse http://127.0.0.1:5050.
  The evidence path uses native SQLite and a two-job local executor, not Celery or Redis;
  legacy routes still import existing dependencies.
  @@ -137,7 +142,7 @@ legacy routes still import existing dependencies.
  | --------------------------- | ------------------------------: |
  | EVIDENCE_MAX_CANDIDATES | 60 (max 250) |
  | EVIDENCE_BATCH_SIZE | 3 |
  -| EVIDENCE_VERIFY_WORKERS | 6, shared across runs |
  +| EVIDENCE_VERIFY_WORKERS | 2 free, otherwise 6 (shared across runs) |
  | EVIDENCE_MAX_CLARIFICATIONS | 2 |
  | EVIDENCE_TTL_SECONDS | 86400 |
  | EVIDENCE_MAX_RUNS | 32 |
  @@ -180,10 +185,22 @@ The new evidence flow does not use those legacy endpoints.

## Speed and accountability

-A clear question uses one planner call; a probe adds one planner call per received answer.
+A conservative anchored grammar recognizes an unqualified single-condition command
+such as "Find clinical trials for acanthamoeba keratitis." before invoking the planner.
+This path treats clinical trials as interventional studies, matches an explicit condition
+name case-insensitively, excludes explicitly non-interventional studies, and flags missing or
+non-exact condition names for review rather than guessing synonyms. It covers all statuses,
+phases and purposes (not just treatment) and makes no eligibility or efficacy claims.
+Complex questions, qualifiers and clarification history remain on the LLM path; one planner
+call for a clear complex question and one per probe answer, with at most two probes by default.
Up to 60 candidates by default; one or two initial registry requests plus bounded pagination;
-deterministic exclusions avoid model work; up to three trials per verifier request with six
-concurrent workers. Schema-invalid planner output is retried once, and token-limited verifier
+deterministic exclusions avoid model work; up to three trials per verifier request with two
+concurrent workers for a free verifier by default (otherwise six, configurable).
+Evidence JSON requests disable hidden SDK retries: a retryable error gets at most one retry
+with a delay of at most two seconds; longer rate-limit hints fail promptly. A per-model,
+process-local cooldown avoids repeated 429 requests during the indicated wait; it does not
+override account limits. If explicitly configured, the alternate model has its own bounded
+retry budget. Authentication/payment errors and X-Should-Retry:false do not trigger fallback. Schema-invalid planner output is retried once, and token-limited verifier
batches are retried as smaller batches. No aggregation model call. An unrecoverable batch
failure is marked unknown. A candidate cap, registry/verification error or unknown verdict
produces a partial result. Counts are
@@ -191,7 +208,12 @@ sample counts, not a claim of exhaustive search. The full record is retained alt
evidence excerpts may be truncated; truncated excerpts cannot establish positive claims.
A larger candidate cap increases coverage, processing cost and latency.

-The code records stage times and batch counts, but live P50/P95 latency, cost and clinical
+The terminal chat status includes a compact preview of up to eight supported registry
+records linked by NCT ID. The stored report and audit preserve the full source records,
+constraint findings, requested/effective models, and transport attempt counts. A direct lookup
+records zero planner/verifier requests. `final result` and `show audit` replay the saved run,
+not a new search.
+The code records stage times, model request and batch counts, but live P50/P95 latency, cost and clinical
precision/recall have not yet been benchmarked. See the official
[ClinicalTrials.gov API migration guide](https://clinicaltrials.gov/data-api/about-api/api-migration)
for the v2 studies route, pagination and field projection semantics.
@@ -222,6 +244,8 @@ log and the saved run status.
node --check static/js/api.js
node --check static/js/components/chatroom.js
node --check static/js/markdown.js

- # Start python clinagent_mcp.py in another terminal (live registry access required):
- python scripts/smoke_condition_lookup.py

Core fixtures cover treatment vs observational/supportive care, exact quote validation,
missing intervention/IDs, prior chemotherapy, cross-arm matching, capped retrieval, priority
diff --git a/scripts/smoke_condition_lookup.py b/scripts/smoke_condition_lookup.py
new file mode 100644
index 0000000000000000000000000000000000000000..4528b1d4564d0070ce31e7985e9fb2bc9f664c93
--- /dev/null
+++ b/scripts/smoke_condition_lookup.py
@@ -0,0 +1,75 @@
+"""Live HTTP smoke test; requires a running Clinagent server and registry access.

- +No OpenRouter key is needed for this literal condition search. Results are
  +retrieved fresh from ClinicalTrials.gov; never assert a fixed record count.
  +"""
  +import argparse
  +import http.cookiejar
  +import json
  +import time
  +from urllib.request import Request, build_opener, HTTPCookieProcessor
  +from uuid import uuid4
-
- +def main():
- parser = argparse.ArgumentParser(description=**doc**)
- parser.add_argument("--base", default="http://127.0.0.1:5050")
- parser.add_argument("--timeout", type=float, default=45)
- args = parser.parse_args()
- base = args.base.rstrip("/")
- opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
- conversation = "smoke-" + uuid4().hex
-
- def request(path, body=None):
-        req = Request(base + path,
-                      data=json.dumps(body).encode() if body is not None else None,
-                      headers={"Content-Type": "application/json"})
-        with opener.open(req, timeout=10) as response:
-            return response.status, response.read()
-
- def obj(path, body=None):
-        status, data = request(path, body)
-        return status, json.loads(data)
-
- status, page = request("/")
- assert status == 200 and b"chatroom.js" in page, "Frontend did not load"
- status, chat_js = request("/js/components/chatroom.js")
- assert status == 200 and b"state.preview" in chat_js
- print("Frontend and chat script served (HTTP 200).", flush=True)
-
- started = time.perf_counter()
- status, queued = obj("/research/chat", {
-        "message": "Find clinical trials for acanthamoeba keratitis.",
-        "conversation_id": conversation,
- })
- assert status == 202 and queued.get("run_id"), queued
- print(f"Research accepted in {time.perf_counter() - started:.3f}s.", flush=True)
- run_id = queued["run_id"]
- snapshot = {}
- while time.perf_counter() - started < args.timeout:
-        _, snapshot = obj(f"/research/{run_id}/status?conversation_id={conversation}")
-        if snapshot["status"] in ("complete", "partial", "failed", "needs_clarification"):
-            break
-        time.sleep(.15)
- elapsed = time.perf_counter() - started
- assert snapshot.get("status") in ("complete", "partial"), snapshot
- assert snapshot["counts"]["record_supported"] > 0, snapshot
- assert "NCT" in snapshot.get("preview", ""), "No immediately visible trial preview"
- print(f"Terminal status {snapshot['status']} in {elapsed:.3f}s: {snapshot['counts']}", flush=True)
- print(snapshot["preview"], flush=True)
-
- \_, report = obj("/research/chat", {"message": "final result", "conversation_id": conversation})
- \_, link = obj("/research/chat", {"message": "show audit", "conversation_id": conversation})
- status, audit = obj(link["audit_url"])
- assert status == 200 and audit["run_id"] == run_id
- assert report["reply"] == audit["report_markdown"]
- assert audit["planning_method"] == "literal_condition"
- assert audit["metrics"]["provider_requests"] == 0 and not audit["model_calls"]
- assert len(audit["source_records"]) == sum(audit["counts"].values())
- print("Audit:", json.dumps(audit["metrics"], sort_keys=True), flush=True)
- print(f"Saved report and {len(audit['source_records'])} full records verified.", flush=True)
- print("LIVE END-TO-END PASS", flush=True)
-
- +if **name** == "**main**":
- main()
  diff --git a/static/js/components/chatroom.js b/static/js/components/chatroom.js
  index 6ee75e3837dbba1dd0ad8566a54cf9e0e865ee28..bcf5ae50a560510e05ffdc5c9edb45874489e06e 100644
  --- a/static/js/components/chatroom.js
  +++ b/static/js/components/chatroom.js
  @@ -127,7 +127,9 @@ const ChatComponent = {
  finishResearchMessage(msg,
  `Research ${state.status === "partial" ? "completed with limitations" : "complete"}. ` +
  `${counts.record_supported || 0} record-supported candidates; ${counts.needs_review || 0} require review; ` +

*            `${counts.excluded_by_record || 0} excluded.\n\nType **final result** to read the evidence report, or **show audit** to download the complete snapshot.`);

-            `${counts.excluded_by_record || 0} excluded.\n\n` +
-            (state.preview ? state.preview + "\n\n" : "") +
-            "Type **final result** to read the evidence report, or **show audit** to download the complete snapshot.");
             return;
           }
           const progress = state.progress || {};
  diff --git a/tests/test_condition_lookup_and_retry.py b/tests/test_condition_lookup_and_retry.py
  new file mode 100644
  index 0000000000000000000000000000000000000000..ed75348e38a6d4b789a69cf3db6ae40267492168
  --- /dev/null
  +++ b/tests/test_condition_lookup_and_retry.py
  @@ -0,0 +1,170 @@
  +"""Fast-path correctness and bounded provider fault-injection regressions."""
  +import json
  +import unittest
  +from types import SimpleNamespace
  +from unittest.mock import Mock, patch
- +from core.evidence.adapters import ModelCallError, ProviderJSONModel
  +from core.evidence.intent import literal_condition_plan
  +from core.evidence.pipeline import EvidencePipeline
  +from core.providers.openai_compatible import (
- LLMError, LLMSettings, OpenAICompatibleProvider, OPENROUTER_BASE_URL,
  +)
  +from core.providers.retry import retry_hint
  +from test_evidence_pipeline import Registry, Planner, Verifier, PLAN, record, QUESTION
-
- +QUERY = "Find clinical trials for acanthamoeba keratitis."
-
- +class ConditionLookupTests(unittest.TestCase):
- def test_only_unqualified_lookup_uses_fast_path(self):
-        self.assertEqual(literal_condition_plan(QUERY).condition, "acanthamoeba keratitis")
-        for q in (
-            "Find clinical trials for breast cancer without chemotherapy.",
-            "Find clinical trials for breast cancer in Nigeria.",
-            "Find clinical trials for recruiting breast cancer trials.",
-            "Find trials for breast cancer and lung cancer.",
-            "Find trials for diabetes phase 3.",
-            "Find clinical trials for children with diabetes.",
-            "Find trials for diabetes cost.",
-            "Find trials for diabetes chemotherapy-free.",
-            QUESTION,
-        ):
-            with self.subTest(q=q):
-                self.assertIsNone(literal_condition_plan(q))
-
- def test_literal_query_never_calls_rate_limited_provider(self):
-        studies = [
-            record("NCT00000001"),
-            record("NCT00000002", "OBSERVATIONAL"),
-            record("NCT00000003"),
-            record("NCT00000004"),
-        ]
-        studies[2]["protocolSection"]["conditionsModule"]["conditions"] = ["Mammary carcinoma"]
-        del studies[3]["protocolSection"]["designModule"]["studyType"]
-        registry = Registry(studies)
-        provider = Mock()
-        provider.complete_json.side_effect = LLMError("HTTP 429", status_code=429, retryable=True)
-        model = ProviderJSONModel(provider, "openrouter/free", 1000)
-        pipe = EvidencePipeline(registry, model, model)
-        try:
-            run = pipe.run("Find clinical trials for breast cancer.")
-            self.assertEqual(run["counts"], {
-                "record_supported": 1, "excluded_by_record": 1, "needs_review": 2,
-            })
-            self.assertEqual(run["status"], "partial")
-            self.assertEqual(run["planning_method"], "literal_condition")
-            self.assertEqual(run["metrics"]["planner_calls"], 0)
-            self.assertEqual(run["metrics"]["provider_requests"], 0)
-            self.assertEqual(run["metrics"]["verification_batches"], 0)
-            self.assertEqual(len(run["source_records"]), 4)
-            self.assertEqual(registry.calls, 1)
-            provider.complete_json.assert_not_called()
-            match = next(a for a in run["assessments"] if a["classification"] == "record_supported")
-            self.assertEqual(match["findings"][0]["evidence"][0]["quote"], "Breast Cancer")
-        finally:
-            pipe.close()
-
- def test_literal_registry_failure_does_not_become_no_trials(self):
-        model = ProviderJSONModel(None, "openrouter/free", 1000)
-        pipe = EvidencePipeline(Registry([], True, ("Registry unreachable.",)), model, model)
-        try:
-            run = pipe.run(QUERY)
-            self.assertIn(run["status"], ("partial", "failed"))
-            self.assertEqual(run["metrics"]["provider_requests"], 0)
-            self.assertIn("Registry unreachable", str(run))
-        finally:
-            pipe.close()
-
- def test_clarification_context_stays_on_llm_path(self):
-        planner = Mock(spec=Planner)
-        planner.model = "fixture-planner"
-        planner.complete.return_value = PLAN
-        pipe = EvidencePipeline(Registry([record()]), planner, Verifier())
-        try:
-            pipe.run("Find clinical trials for breast cancer.",
-                     clarification_history=({"question": "Which regimen?", "answer": "No chemotherapy"},))
-            planner.complete.assert_called()
-        finally:
-            pipe.close()
-
- +class SDKError(Exception):
- def **init**(self, status, headers=None):
-        super().__init__("private provider response not for logs")
-        self.status_code = status
-        self.response = SimpleNamespace(headers=headers or {})
-
- +def completion(data=None):
- return SimpleNamespace(model="provider/actual", choices=[
-        SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
-            content=json.dumps(data if data is not None else {"ok": True}))) ])
-
- +def provider_with_sdk(\*effects):
- sdk = Mock()
- sdk.chat.completions.create.side_effect = list(effects)
- return OpenAICompatibleProvider(
-        LLMSettings("openrouter", "test-key", "openrouter/free",
-                    OPENROUTER_BASE_URL, "OPENROUTER_API_KEY"), client=sdk), sdk
-
- +class RateLimitTests(unittest.TestCase):
- def test_short_429_retries_once_and_records_attempts(self):
-        provider, sdk = provider_with_sdk(SDKError(429, {"Retry-After": "0"}), completion())
-        response = ProviderJSONModel(provider, "openrouter/free", 1000).complete("system", {})
-        self.assertEqual(response, {"ok": True})
-        self.assertEqual(response.trace[0]["attempts"], 2)
-        self.assertEqual(response.trace[0]["effective_model"], "provider/actual")
-        self.assertEqual(sdk.chat.completions.create.call_count, 2)
-
- def test_long_429_fails_fast_and_cooldown_stops_new_requests(self):
-        provider, sdk = provider_with_sdk(SDKError(429, {"Retry-After": "120"}))
-        with patch("core.providers.openai_compatible.sleep") as delay:
-            for attempts in (1, 0):
-                with self.assertRaises(LLMError) as raised:
-                    provider.complete_json([])
-                self.assertEqual(raised.exception.status_code, 429)
-                self.assertEqual(raised.exception.attempts, attempts)
-                self.assertNotIn("private provider", str(raised.exception))
-            delay.assert_not_called()
-        self.assertEqual(sdk.chat.completions.create.call_count, 1)
-
- def test_explicit_fallback_on_429(self):
-        provider, sdk = provider_with_sdk(SDKError(429, {"Retry-After": "120"}), completion(PLAN))
-        model = ProviderJSONModel(provider, "openrouter/free", 1000, fallback_model="provider/alternate")
-        pipe = EvidencePipeline(Registry([record()]), model, Verifier())
-        try:
-            run = pipe.run(QUESTION)
-            self.assertEqual(run["status"], "complete")
-            trace = run["model_calls"]
-            self.assertEqual(trace[0]["requested_model"], "openrouter/free")
-            self.assertEqual(trace[0]["status_code"], 429)
-            self.assertEqual(trace[1]["requested_model"], "provider/alternate")
-            self.assertEqual(trace[1]["effective_model"], "provider/actual")
-            self.assertEqual(sdk.chat.completions.create.call_count, 2)
-        finally:
-            pipe.close()
-
- def test_auth_and_nonretryable_429_never_fall_back(self):
-        for err in (SDKError(401), SDKError(402), SDKError(429, {"X-Should-Retry": "false"})):
-            with self.subTest(status=err.status_code):
-                provider, sdk = provider_with_sdk(err)
-                model = ProviderJSONModel(provider, "openrouter/free", 1000,
-                                          fallback_model="provider/alternate")
-                with self.assertRaises(ModelCallError) as raised:
-                    model.complete("system", {})
-                self.assertEqual(raised.exception.trace[0]["status_code"], err.status_code)
-                self.assertEqual(sdk.chat.completions.create.call_count, 1)
-
- def test_platform_reset_header_is_read_as_milliseconds(self):
-        now = 1_800_000_000
-        hint = retry_hint(SDKError(429, {"X-RateLimit-Reset": str((now + 60) * 1000)}), now=now)
-        self.assertEqual(hint.delay, 60)
-        self.assertTrue(hint.retryable)
-
- +if **name** == "**main**":
- unittest.main()
  --
  2.56.1
