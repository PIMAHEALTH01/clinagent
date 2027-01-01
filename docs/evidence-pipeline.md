# Evidence-first research pipeline

## Audit before change (main 498dd55c1403fba6a7fc8c20cfc3df46fdc9bda1)

| Existing component                           | Finding                                                                                                                                     | Decision                                                                                |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| clinagent_mcp.py /ask                        | Single tool-selection prompt converts each turn directly into registry query; no structured conversational intent state.                    | Preserve the existing /ask route; expose evidence workflow at /research/chat.           |
| core/clinicaltrials.py, core/preprocessor.py | Field projections and normalized summaries can omit arm descriptions, intervention links, primary purpose, eligibility and outcome context. | Retrieve original v2 JSON without a field projection; keep record snapshots.            |
| core/tasks.py, core/pipeline.py              | Parallel chunk summarization improves throughput, but summarization isn't verification; aggregation is another model call.                  | Parallel constraint verification; deterministic report; legacy Celery untouched.        |
| core/cache.py                                | Job/chunk summary and raw-result cache is not conversation-scoped evidence memory.                                                          | Use an explicit run store with ownership, status, expiry and terminal snapshots.        |
| core/llm_provider.py                         | Existing OpenAI/OpenRouter provider abstraction is useful.                                                                                  | Extend it with validated JSON completion; no second SDK or provider.                    |
| static/js/components/chatroom.js             | Existing poller stops on done without necessarily loading the final aggregate; no clarification state.                                      | Poll research status sequentially, stop for probes and allow explicit report retrieval. |

## Current flow and proposed changes

```mermaid
flowchart LR
  subgraph CURRENT["Current pipeline"]
    U1[User query] --> A1["POST /ask"]
    A1 --> P1["Query refinement"]
    P1 --> R1["ClinicalTrials.gov<br/>projected or normalized results"]
    R1 --> C1["Chunk into groups"]
    C1 --> L1["Parallel LLM chunk summaries<br/>Celery group"]
    L1 --> K1["Redis or memory cache"]
    K1 --> UI1["UI polls status and loads pages"]
    L1 --> G1["LLM aggregation"]
    G1 --> K1
    UI1 --> F1["Final summary"]
  end

  subgraph PROPOSED["Proposed pipeline"]
    U2[User query] --> A2["POST /research/chat"]
    A2 --> S2["ResearchService<br/>conversation-scoped run"]
    S2 --> PL2["Structured intent planner"]
    PL2 --> Q2{"Needs clarification?"}
    Q2 -- Yes --> WAIT2["Pause for answer<br/>up to 2 probes"]
    WAIT2 --> PL2
    Q2 -- No --> R2["ClinicalTrials.gov<br/>bounded full-record retrieval"]
    R2 --> V2["Deterministic exclusions<br/>+ bounded parallel verification"]
    V2 --> E2["Validate IDs, fields and exact quotes"]
    E2 --> REP2["Deterministic evidence report"]
    REP2 --> DB2["SQLite run snapshot and audit"]
    DB2 --> UI2["UI polls research status"]
    UI2 --> OUT2["User requests final result or audit"]
  end
```

The existing `/ask` route remains the prior workflow. The new evidence flow is available at
`/research/chat`, which the default frontend uses. Chunk summarization and model aggregation
are replaced by constraint verification and deterministic reporting in that new flow.
Existing chunk/status endpoints remain for the prior workflow.

## Evidence pipeline implementation flow

```mermaid
flowchart TD
  CHAT["Chat / POST /research/chat"] --> SERVICE["ResearchService"]
  SERVICE --> RUN["Create conversation-scoped run"]
  RUN --> PLAN["Planner returns structured condition,<br/>constraints and assumptions"]
  PLAN --> CLARIFY{"Clarification needed?"}
  CLARIFY -- "Yes, budget remains" --> PAUSE["Save pending probe"]
  PAUSE --> ANSWER["User answers, skips, or cancels"]
  ANSWER --> PLAN
  CLARIFY -- "No" --> FETCH["Fetch complete registry records<br/>with bounded pagination and candidate cap"]
  FETCH --> SCREEN["Apply narrow deterministic exclusions"]
  SCREEN --> BATCH["Verify remaining candidates<br/>in bounded parallel batches"]
  BATCH --> CHECK["Validate candidate IDs,<br/>constraint IDs and verbatim source quotes"]
  CHECK --> CLASSIFY["Classify supported / needs review / excluded"]
  CLASSIFY --> REPORT["Render report deterministically"]
  REPORT --> SAVE["Persist run, source records,<br/>progress and audit snapshot"]
  SAVE --> STATUS["Status endpoint"]
  SAVE --> RESULT["Final-result / audit retrieval"]
```

## Architecture and principles

    Flask/chat adapter
      -> ResearchService (session, commands, bounded research jobs)
         -> RunStore port -> SQLite ResearchMemory (persistent snapshot)
         -> EvidencePipeline (use case)
            -> JSONModel ports -> existing LLMProvider (planner + verifier)
            -> Registry port -> ClinicalTrials.gov API v2
            -> domain evidence validation -> deterministic report

- **SRP:** planner contract, registry transport, constraint validator, reporting, persistence,
  delivery and composition each live in separate modules. No Flask dependency in the use case.
- **OCP/DIP/LSP:** replace models or registry through narrow typed ports; an alternate
  run store must honor ownership, atomic resume, TTL and state transitions.
- **ISP:** evidence JSON and registry contracts are narrower than the legacy tool workflow.
- **Encapsulate what varies:** versioned prompts in prompts.py, adapter settings in
  bootstrap.py, domain rules in verification.py, bounded limits in PipelineConfig.
- This is workflow orchestration, not an open-ended agent loop.

## Behavior

1. Planner emits validated structured intent with condition, atomic study/arm constraints,
   assumptions, or one clarification probe.
2. If necessary, pause without contacting ClinicalTrials.gov. The next message resumes
   the same run with the original question and probe/answer pairs. At most two probes
   (configurable 0–2); after the last answer, safe stated assumptions or explicit scope
   failure. Never silently remove criteria. **skip clarification** forces the remaining
   budget to zero; **cancel clarification** deletes the pending run; **new research: ...**
   abandons a pending probe and starts a new question.
3. Fetch complete records from https://clinicaltrials.gov/api/v2/studies using pagination,
   deduplicating by NCT ID. For chemotherapy-exclusion requests, reserve one third of
   the candidate budget for positive chemotherapy-free terminology, plus a broad condition
   search for the remainder. No negative keyword filter; a retrieval hit is only a candidate.
4. Exclude explicitly non-treatment designs for treatment questions before model work.
   Verify remaining constraints using compact field paths in bounded parallel batches.
   For negation, missing wording is unknown, not a match. The chemotherapy predicate
   requires explicit arm wording, exact label and all listed intervention evidence; prior
   treatment, cross-arm evidence and explicitly identified ADC wording fail closed.
5. Validate model record IDs, constraint IDs, exact field paths and verbatim substrings.
   Unsupported/unverifiable claims become unknown; a model error cannot become a match.
6. Deterministically render the final report with supported, needs-review and excluded buckets.
   Persist the record snapshot, clarification history, planning rounds, queries, counts,
   coverage flags, model/prompt versions, quotes, verdicts, timestamps and timings.
7. **final result** / **show audit** fetch the stored snapshot; neither invokes a model or registry.
   **final result RUN_ID**, **audit RUN_ID** and **status RUN_ID** address older saved runs.
   The chat reports completion counts before rendering the longer report on demand.

An exact citation test checks source integrity, not semantic entailment. This is automated
public-record research, not clinical eligibility adjudication, efficacy assessment, or independent
medical validation. Review underlying records. Do not submit identifiable patient data.

## Run and configuration

Use Python 3.10+ (3.12 recommended), install existing dependencies and copy .env.example
to .env. Configure LLM_PROVIDER=openrouter, OPENROUTER_API_KEY and a JSON-object-capable
OPENROUTER_MODEL (or use existing OpenAI configuration). Both stage models inherit the
provider; optional EVIDENCE_PLAN_MODEL and EVIDENCE_VERIFY_MODEL override them.
No key is required for unqualified literal condition searches, but complex questions need a configured provider.
Optional EVIDENCE_PLAN_FALLBACK_MODEL and EVIDENCE_VERIFY_FALLBACK_MODEL select alternate models only on
retryable transport errors; fallback is disabled by default and may incur charges.
Launch python clinagent_mcp.py, browse http://127.0.0.1:5050.
The evidence path uses native SQLite and a two-job local executor, not Celery or Redis;
legacy routes still import existing dependencies.

| Setting                     |                                  Default |
| --------------------------- | ---------------------------------------: |
| EVIDENCE_MAX_CANDIDATES     |                             60 (max 250) |
| EVIDENCE_BATCH_SIZE         |                                        3 |
| EVIDENCE_VERIFY_WORKERS     | 2 free, otherwise 6 (shared across runs) |
| EVIDENCE_MAX_CLARIFICATIONS |                                        2 |
| EVIDENCE_TTL_SECONDS        |                                    86400 |
| EVIDENCE_MAX_RUNS           |                                       32 |
| EVIDENCE_PLAN_MAX_TOKENS    |                                     8000 |
| EVIDENCE_DB_PATH            |          Flask instance/research.sqlite3 |

Single app process only: don't use multiple Gunicorn workers sharing this database; the
executor is process-local and on restart interrupted jobs are marked failed. Completed snapshots
and pending probes survive restart if the database and session secret are retained. Use a strong
CLINAGENT_SESSION_SECRET and secure cookies behind HTTPS. A local key is generated and saved
in the ignored instance directory otherwise. The cookie is session ownership, not enterprise
authentication; no regulated data, production compliance or distributed deployment claim.
TTL is lazy (pruned on storage access), capacity may evict old completed runs, and the disk
file is not encrypted by this implementation. Export audits before expiry if required.
Replace the store and job executor with coordinated durable workers before multi-instance scaling.

## API

    POST /research/chat  {"message":"Are there breast cancer trials without chemotherapy?", "conversation_id":"demo"}
    => 202 {"run_id":"...", "status":"queued", "reply":"Research started..."}
    GET /research/RUN_ID/status?conversation_id=demo
    => {"status":"needs_clarification", "clarification":"...", ...}
    POST /research/chat  {"message":"Conventional chemotherapy only", "conversation_id":"demo"}
    => 202 same run_id
    GET /research/RUN_ID/status?conversation_id=demo
    => {"status":"complete" or "partial", "counts":{...}}
    POST /research/chat  {"message":"final result", "conversation_id":"demo"}
    => 200 {"status":"done", "reply":"# Clinical-trial evidence report..."}
    GET /research/RUN_ID/audit?conversation_id=demo
    => downloadable JSON (terminal runs only)
    DELETE /research/RUN_ID?conversation_id=demo
    => delete a non-active run

Keep the signed session cookie and same conversation ID throughout. A different session or
conversation gets 404 for protected snapshots.
The browser generates a UUID conversation ID and retains it in local storage. Browser chat
messages themselves are currently in-memory only; the SQLite store persists research runs and reports.
Legacy /ask, /job_status, /chunk_page, and /final_summary retain their previous contract.
The new evidence flow does not use those legacy endpoints.

## Speed and accountability

A conservative anchored grammar recognizes an unqualified single-condition command before invoking the planner.
It matches explicit condition names and interventional status directly, excludes explicit observational and
expanded-access records, and sends qualifiers or missing exact matches through the regular planner or review path.
A clear complex question uses one planner call; a probe adds one call per received answer.
Up to 60 candidates by default; one or two initial registry requests plus bounded pagination;
deterministic exclusions avoid model work; up to three trials per verifier request with at most two
concurrent workers for a free verifier. Evidence JSON requests disable hidden SDK retries and allow at most
one short retry. Per-model process-local cooldowns suppress repeated requests during an indicated 429 wait.
Explicit fallback models have their own bounded retry budget.
Schema-invalid planner output is retried once, and token-limited verifier
batches are retried as smaller batches. No aggregation model call. An unrecoverable batch
failure is marked unknown. A candidate cap, registry/verification error or unknown verdict
produces a partial result. Counts are
sample counts, not a claim of exhaustive search. The full record is retained although compact
evidence excerpts may be truncated; truncated excerpts cannot establish positive claims.
A larger candidate cap increases coverage, processing cost and latency.

Terminal status includes a compact preview of supported records. Saved reports and audits preserve source
records, findings, requested/effective models, and transport attempts. Direct literal lookups record zero provider requests.
The code records stage times and batch counts, but live P50/P95 latency, cost and clinical
precision/recall have not yet been benchmarked. See the official
[ClinicalTrials.gov API migration guide](https://clinicaltrials.gov/data-api/about-api/api-migration)
for the v2 studies route, pagination and field projection semantics.

## Following a run in logs

The app's terminal logs include `function`, `stage`, `state`, and `run_id` fields. Start with
the `run_id` returned by `POST /research/chat` and follow these owners in order:

1. `ResearchService.submit` and `ResearchService._execute` — queued and worker started.
2. `EvidencePipeline.run` — planning, registry retrieval, and verification start/completion.
3. `EvidencePipeline._batch` — each parallel verifier batch and source-validation completion.
4. `ResearchMemory.progress` and `ResearchMemory.finish` — saved progress and terminal snapshot.
5. `ResearchService.handle_message` — final-result, audit, or status retrieval.

Verification batches run concurrently, so batch log lines may appear out of order. They are
numbered and share the same run ID. Logs deliberately omit question text, clarification answers,
full source records, and quoted evidence.
Planner failures retain sanitized provider diagnostics (for example, an HTTP status) in the
failed run status so the chat can show actionable errors without logging the request payload.
JSON response stop reasons are distinguished: `length` reports the configured token limit,
while `content_filter` reports provider filtering. These appear in both the planning failure
log and the saved run status.

## Tests

    python -m unittest discover -s tests -v
    node --check static/js/api.js
    node --check static/js/components/chatroom.js
    node --check static/js/markdown.js

Core fixtures cover treatment vs observational/supportive care, exact quote validation,
missing intervention/IDs, prior chemotherapy, cross-arm matching, capped retrieval, priority
and broad queries, bounded probes, atomic resume, snapshot persistence, expiry, isolation,
parallelism and report replay without network calls. Flask integration and provider contract
tests require project dependencies. Run real OpenRouter + ClinicalTrials.gov smoke tests
and adjudicate a benchmark corpus before advertising clinical accuracy or production speed.
