from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
import logging
from typing import Callable
from time import perf_counter
from .models import parse_plan, to_dict, get_nct, now
from .adapters import JSONModel, ModelCallError, Registry
from .prompts import PLAN_SYSTEM, VERIFY_SYSTEM, PLAN_VERSION, VERIFY_VERSION
from .verification import source_index, validate_trial, fast_exclusion, assess_literal_condition
from .intent import literal_condition_plan, LITERAL_SEARCH_VERSION

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineConfig:
    max_candidates: int = 60
    batch_size: int = 3
    verify_workers: int = 6
    evidence_chars: int = 16000
    max_clarifications: int = 2

    def __post_init__(self):
        if not 0 <= self.max_clarifications <= 2 or not 1 <= self.max_candidates <= 250 or not 1 <= self.batch_size <= 10 or not 1 <= self.verify_workers <= 12 or not 1000 <= self.evidence_chars <= 60000:
            raise ValueError("Pipeline limits out of range")


class EvidencePipeline:
    def __init__(self, registry: Registry, planner: JSONModel, verifier: JSONModel, config=PipelineConfig()):
        self.registry, self.planner, self.verifier, self.config = registry, planner, verifier, config
        # Shared executor across runs makes concurrency globally bounded.
        self.pool = ThreadPoolExecutor(
            max_workers=config.verify_workers, thread_name_prefix="trial-verify")

    def close(self):
        self.pool.shutdown(wait=True)

    def run(self, question: str, progress: Callable[[str, dict], None] = lambda *_: None, *, run_id: str | None = None, clarification_history=(), skip_clarification=False) -> dict:
        start = perf_counter()
        run = {"run_id": run_id, "question": question, "clarification_history": list(clarification_history), "created_at": now(), "prompt_versions": {"planner": PLAN_VERSION, "verifier": VERIFY_VERSION},
               "models": {"planner": self.planner.model, "verifier": self.verifier.model}, "status": "planning", "metrics": {"planner_calls": 0, "verification_batches": 0}, "model_calls": []}
        logger.info(
            "function=EvidencePipeline.run stage=planning state=started "
            "run_id=%s model=%s question_chars=%d clarification_round=%d "
            "skip_clarification=%s",
            run_id, self.planner.model, len(question),
            len(clarification_history) + 1, skip_clarification,
        )
        progress("planning", {})
        direct_plan = literal_condition_plan(
            question) if not clarification_history else None
        run["planning_method"] = "literal_condition" if direct_plan else "llm"
        run["verification_method"] = "registry_fields" if direct_plan else "llm_with_source_validation"
        if direct_plan:
            run["prompt_versions"] = {"direct": LITERAL_SEARCH_VERSION}
            run["models"] = {"planner": None, "verifier": None}
        try:
            remaining = 0 if skip_clarification else max(
                0, self.config.max_clarifications-len(clarification_history))
            if direct_plan:
                plan = direct_plan
            else:
                planner_payload = {
                    "question": question,
                    "clarification_history": list(clarification_history),
                    "clarifications_remaining": remaining,
                }
                run["metrics"]["planner_calls"] += 1
                planner_response = self.planner.complete(
                    PLAN_SYSTEM, planner_payload)
                run["model_calls"].extend(self._trace(
                    planner_response, self.planner.model, "planner"))
                try:
                    plan = parse_plan(planner_response)
                except ValueError as validation_error:
                    logger.warning(
                        "function=EvidencePipeline.run stage=planning "
                        "state=schema_retry run_id=%s diagnostic=%s",
                        run_id, validation_error,
                    )
                    correction = (
                        f"\n\nYour previous JSON response failed schema validation: "
                        f"{validation_error} Return only a corrected JSON object "
                        "matching the requested schema. Do not add prose."
                    )
                    planner_response = self.planner.complete(
                        PLAN_SYSTEM + correction, planner_payload)
                    run["model_calls"].extend(self._trace(
                        planner_response, self.planner.model, "planner"))
                    run["metrics"]["planner_calls"] += 1
                    plan = parse_plan(planner_response)
        except Exception as exc:
            if isinstance(exc, ModelCallError):
                run["model_calls"].extend(self._trace(
                    exc, self.planner.model, "planner", failed=True))
                diagnostic = f"Language model request failed: {exc}"
            elif isinstance(exc, ValueError):
                diagnostic = f"Planner response was invalid: {exc}"
            else:
                diagnostic = f"Unexpected planning error ({type(exc).__name__})."
            diagnostic = " ".join(diagnostic.split())[:300]
            logger.error(
                "function=EvidencePipeline.run stage=planning state=failed "
                "run_id=%s error_type=%s diagnostic=%s",
                run_id, type(exc).__name__, diagnostic,
            )
            run.update(
                status="failed",
                error=f"{diagnostic} No search conclusion can be drawn.",
            )
            return self._finish(run, start)
        run["metrics"]["planning_seconds"] = round(perf_counter()-start, 3)
        run["plan"] = to_dict(plan)
        logger.info(
            "function=EvidencePipeline.run stage=planning state=completed "
            "run_id=%s constraint_count=%d duration_seconds=%.3f",
            run_id, len(plan.constraints), run["metrics"]["planning_seconds"],
        )
        if plan.clarification:
            if remaining:
                run.update(status="needs_clarification",
                           clarification=plan.clarification)
                logger.info(
                    "function=EvidencePipeline.run stage=clarification "
                    "state=required run_id=%s remaining=%d",
                    run_id, remaining,
                )
            else:
                run.update(status="failed", error="A responsible search scope could not be established within the clarification limit. Start a new research question with the required detail.")
                logger.warning(
                    "function=EvidencePipeline.run stage=clarification "
                    "state=limit_reached run_id=%s",
                    run_id,
                )
            return self._finish(run, start)
        progress("retrieving", {"plan": run["plan"]})
        retrieval_start = perf_counter()
        logger.info(
            "function=EvidencePipeline.run stage=registry-retrieval "
            "state=started run_id=%s candidate_limit=%d",
            run_id, self.config.max_candidates,
        )
        try:
            # Positive terminology can improve yield within the bounded sample.
            # The broad query still runs; exact chemotherapy status is verified later.
            priority = ('"chemotherapy-free" OR "without chemotherapy" OR "no chemotherapy" OR "without conventional chemotherapy"'
                        if any(c.predicate == "chemotherapy_free_arm" for c in plan.constraints) else None)
            retrieval = self.registry.search(
                plan.condition, self.config.max_candidates, priority_terms=priority)
        except Exception as exc:
            logger.error(
                "function=EvidencePipeline.run stage=registry-retrieval "
                "state=failed run_id=%s error_type=%s",
                run_id, type(exc).__name__,
            )
            run.update(
                status="failed", error=f"Registry retrieval failed ({type(exc).__name__}). No search conclusion can be drawn.")
            return self._finish(run, start)
        run["metrics"]["retrieval_seconds"] = round(
            perf_counter()-retrieval_start, 3)
        logger.info(
            "function=EvidencePipeline.run stage=registry-retrieval "
            "state=completed run_id=%s records=%d total_count=%s "
            "truncated=%s query_count=%d error_count=%d duration_seconds=%.3f",
            run_id, len(retrieval.records), retrieval.total_count,
            retrieval.truncated, len(retrieval.queries), len(retrieval.errors),
            run["metrics"]["retrieval_seconds"],
        )
        verify_start = perf_counter()
        run["retrieval"] = {"queries": retrieval.queries, "candidate_count": len(retrieval.records),
                            "total_count": retrieval.total_count, "truncated": retrieval.truncated,
                            "errors": list(retrieval.errors), "retrieved_at": now(), "priority_terms": priority}
        run["source_records"] = {get_nct(r): r for r in retrieval.records}
        progress("verifying", {"retrieval": run["retrieval"], "verified": 0})
        fast = {}
        items = []
        for record in retrieval.records:
            if direct_plan:
                fast[get_nct(record)] = assess_literal_condition(record, plan)
                continue
            excluded = fast_exclusion(record, plan)
            if excluded:
                fast[get_nct(record)] = excluded
            else:
                items.append(
                    (record, *source_index(record, self.config.evidence_chars)))
        run["deterministic_assessments"] = len(fast)
        run["deterministic_exclusions"] = sum(
            assessment.classification == "excluded_by_record" for assessment in fast.values())
        progress("verifying", {"verified": len(fast),
                 "total": len(retrieval.records)})
        batches = [items[i:i+self.config.batch_size]
                   for i in range(0, len(items), self.config.batch_size)]
        run["metrics"]["verification_batches"] = len(batches)
        logger.info(
            "function=EvidencePipeline.run stage=verification state=started "
            "run_id=%s candidate_count=%d deterministic_exclusions=%d "
            "batch_count=%d batch_size=%d",
            run_id, len(items), run["deterministic_exclusions"], len(
                batches), self.config.batch_size,
        )
        # Futures run in parallel; preserve deterministic candidate order in report.
        from concurrent.futures import as_completed
        futures = {self.pool.submit(self._batch, run_id, question, plan, batch_index, batch): batch_index
                   for batch_index, batch in enumerate(batches, 1)}
        results, errors, traces, verified = {}, [], {}, len(fast)
        for future in as_completed(futures):
            i = futures[future]
            try:
                batch_results, batch_error, trace = future.result()
            except Exception as exc:
                batch_results = [validate_trial(
                    r, plan, idx, trunc, None) for r, idx, trunc in batches[i-1]]
                batch_error = f"Batch {i} failed ({type(exc).__name__})."
                trace = self._trace(exc, self.verifier.model,
                                    "verifier", failed=True, batch=i)
                logger.error(
                    "function=EvidencePipeline.run stage=verification "
                    "state=batch_failed run_id=%s batch=%d error_type=%s",
                    run_id, i, type(exc).__name__,
                )
            results[i] = batch_results
            traces[i] = trace
            if batch_error:
                errors.append(batch_error)
            verified += len(batch_results)
            progress("verifying", {"verified": verified,
                     "total": len(retrieval.records)})
            logger.info(
                "function=EvidencePipeline.run stage=verification "
                "state=batch_completed run_id=%s batch=%d verified=%d total=%d "
                "batch_error=%s",
                run_id, i, verified, len(retrieval.records), bool(batch_error),
            )
        for i in sorted(traces):
            run["model_calls"].extend(traces[i])
        assessed = {a.nct_id: a for i in sorted(results) for a in results[i]}
        assessed.update(fast)
        assessments = [to_dict(assessed[get_nct(r)])
                       for r in retrieval.records]
        run["metrics"]["verification_seconds"] = round(
            perf_counter()-verify_start, 3)
        run["assessments"] = assessments
        run["verification_errors"] = errors
        run["status"] = "partial" if retrieval.truncated or retrieval.errors or errors or any(
            a["classification"] == "needs_review" for a in assessments) else "complete"
        run["counts"] = {k: sum(a["classification"] == k for a in assessments)
                         for k in ("record_supported", "needs_review", "excluded_by_record")}
        logger.info(
            "function=EvidencePipeline.run stage=verification state=completed "
            "run_id=%s batches=%d records=%d record_supported=%d "
            "needs_review=%d excluded_by_record=%d duration_seconds=%.3f",
            run_id, len(batches), len(assessments),
            run["counts"]["record_supported"], run["counts"]["needs_review"],
            run["counts"]["excluded_by_record"],
            run["metrics"]["verification_seconds"],
        )
        return self._finish(run, start)

    def _batch(self, run_id, question, plan, batch_index, batch):
        logger.info(
            "function=EvidencePipeline._batch stage=llm-verification "
            "state=started run_id=%s batch=%s record_count=%d",
            run_id, batch_index, len(batch),
        )
        payload = {"question": question, "plan": to_dict(plan),
                   "trials": [{"nct_id": get_nct(r), "truncated": trunc, "fields": idx} for r, idx, trunc in batch]}
        error, trace = None, []
        try:
            response = self.verifier.complete(VERIFY_SYSTEM, payload)
            trace = self._trace(response, self.verifier.model,
                                "verifier", batch=batch_index)
            rows = response.get("trials")
            if not isinstance(rows, list):
                raise ValueError("Missing trial list")
        except Exception as exc:
            if not trace:
                trace = self._trace(exc, self.verifier.model,
                                    "verifier", failed=True, batch=batch_index)
            if (isinstance(exc, ModelCallError)
                    and "finish_reason=length" in str(exc)
                    and len(batch) > 1):
                midpoint = len(batch) // 2
                logger.warning(
                    "function=EvidencePipeline._batch stage=llm-verification "
                    "state=split_for_token_limit run_id=%s batch=%s "
                    "record_count=%d",
                    run_id, batch_index, len(batch),
                )
                left, left_error, left_trace = self._batch(
                    run_id, question, plan, f"{batch_index}.1", batch[:midpoint])
                right, right_error, right_trace = self._batch(
                    run_id, question, plan, f"{batch_index}.2", batch[midpoint:])
                split_errors = [error for error in (left_error, right_error)
                                if error]
                return left + right, "; ".join(split_errors) or None, trace + left_trace + right_trace

            rows = []
            if isinstance(exc, ModelCallError):
                diagnostic = str(exc)
            elif isinstance(exc, ValueError):
                diagnostic = f"Verifier response was invalid: {exc}"
            else:
                diagnostic = f"Verifier call failed ({type(exc).__name__})."
            diagnostic = " ".join(diagnostic.split())[:300]
            error = (
                f"Verification batch unavailable: {diagnostic}; "
                "affected results require review."
            )
            logger.error(
                "function=EvidencePipeline._batch stage=llm-verification "
                "state=failed run_id=%s batch=%s error_type=%s diagnostic=%s",
                run_id, batch_index, type(exc).__name__, diagnostic,
            )
        by_id = {}
        expected = {get_nct(r) for r, _, _ in batch}
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("nct_id"), str) and row["nct_id"] in expected:
                by_id.setdefault(row["nct_id"], []).append(row)
            else:
                error = "Verifier returned unexpected record IDs; unrelated output ignored."
        if any(len(by_id.get(nct, [])) != 1 for nct in expected):
            error = error or "Verifier omitted or duplicated candidate assessments; affected results require review."
        assessed = [validate_trial(r, plan, idx, trunc, by_id[get_nct(r)][0] if len(by_id.get(get_nct(r), [])) == 1 else None)
                    for r, idx, trunc in batch]
        logger.info(
            "function=EvidencePipeline._batch stage=evidence-validation "
            "state=completed run_id=%s batch=%s record_count=%d "
            "error=%s",
            run_id, batch_index, len(assessed), bool(error),
        )
        return assessed, error, trace

    @staticmethod
    def _trace(response, model, stage, *, failed=False, batch=None):
        trace = getattr(response, "trace", None)
        if trace is None:
            trace = [{"requested_model": model,
                      "outcome": "error" if failed else "success"}]
        return [dict(entry, stage=stage, **({"batch": batch} if batch is not None else {}))
                for entry in trace]

    @staticmethod
    def _finish(run, start):
        run["metrics"]["provider_requests"] = sum(
            entry.get("attempts", 0) for entry in run.get("model_calls", []))
        run["completed_at"] = now()
        run["elapsed_seconds"] = round(perf_counter() - start, 3)
        logger.info(
            "function=EvidencePipeline._finish stage=pipeline "
            "state=%s run_id=%s elapsed_seconds=%.3f",
            run["status"], run.get("run_id"), run["elapsed_seconds"],
        )
        return run
