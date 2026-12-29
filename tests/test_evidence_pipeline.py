import unittest
import tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from time import sleep, monotonic
from threading import Lock
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit
from core.evidence.adapters import (
    ModelCallError,
    ProviderJSONModel,
    Retrieval,
    ClinicalTrialsRegistry,
)
from core.evidence.pipeline import EvidencePipeline, PipelineConfig
from core.evidence.memory import ResearchMemory, ResearchService, RunNotFound, MemoryFull
from core.evidence.models import parse_plan
from core.evidence.verification import source_index, validate_trial

LABEL = "Endocrine-only arm"
NCT = "NCT00000001"
QUESTION = "Are there breast cancer trials without chemotherapy?"
PLAN = {"condition": "breast cancer", "constraints": [
    {"text": "Breast cancer is explicitly studied", "scope": "study"},
    {"text": "Therapeutic interventional study",
        "scope": "study", "predicate": "therapeutic_study"},
    {"text": "An arm explicitly uses a regimen without conventional chemotherapy",
        "scope": "arm", "predicate": "chemotherapy_free_arm"}
], "assumptions": ["Treat as therapeutic studies; conventional chemotherapy exclusion within a single arm. Cytotoxic exposure and unclear ADCs require review."], "clarification": None}
BASE = "protocolSection."
ARM = BASE+"armsInterventionsModule.armGroups[0]"
CONDITION = BASE+"conditionsModule.conditions[0]"


def record(nct=NCT, study_type="INTERVENTIONAL", purpose="TREATMENT"):
    return {"protocolSection": {"identificationModule": {"nctId": nct, "briefTitle": "Synthetic breast cancer research"},
                                "conditionsModule": {"conditions": ["Breast Cancer"]}, "designModule": {"studyType": study_type, "designInfo": {"primaryPurpose": purpose}},
                                "armsInterventionsModule": {"armGroups": [{"label": LABEL, "interventionNames": ["Drug: Test endocrine therapy"],
                                                                           "description": "This synthetic arm uses endocrine therapy alone; no conventional chemotherapy."}],
                                                            "interventions": [{"type": "DRUG", "name": "Test endocrine therapy", "armGroupLabels": [LABEL]}]},
                                "statusModule": {"overallStatus": "RECRUITING"}}}


def evidence(path, quote):
    return {"path": path, "quote": quote}


def finding(cid, status, reason, ev, arm=None):
    return {"constraint_id": cid, "status": status, "reason": reason, "evidence": ev, "arm": arm}


def good(nct=NCT):
    return {"nct_id": nct, "findings": [finding("C1", "supported", "Condition explicitly listed.", [evidence(CONDITION, "Breast Cancer")]),
                                        finding("C2", "supported",
                                                "Treatment study", []),
                                        finding("C3", "supported", "Synthetic explicitly endocrine-only regimen.", [
                                            evidence(ARM+".label", LABEL), evidence(
                                                ARM+".interventionNames[0]", "Drug: Test endocrine therapy"),
                                            evidence(
                                                ARM+".description", "no conventional chemotherapy"),
                                            evidence(BASE+"armsInterventionsModule.interventions[0].name", "Test endocrine therapy")], LABEL)]}


class Registry:
    def __init__(self, records, truncated=False, errors=()):
        self.records = records
        self.truncated = truncated
        self.errors = errors
        self.calls = 0

    def search(self, condition, max_records, **kwargs):
        self.calls += 1
        return Retrieval(self.records, [{"query.cond": condition}], self.truncated, len(self.records), self.errors)


class Planner:
    model = "fixture-plan"
    def complete(self, *args): return deepcopy(PLAN)


class Verifier:
    model = "fixture-verify"

    def __init__(self, fn=None):
        self.calls = 0
        self.lock = Lock()
        self.fn = fn or (
            lambda p: {"trials": [good(t["nct_id"]) for t in p["trials"]]})

    def complete(self, system, payload):
        with self.lock:
            self.calls += 1
        return self.fn(payload)


class Tests(unittest.TestCase):
    def test_pipeline_logs_stages_without_logging_question_text(self):
        private_question = "log-check-question-do-not-record"
        pipe = EvidencePipeline(Registry([record()]), Planner(), Verifier())
        try:
            with self.assertLogs("core.evidence.pipeline", level="INFO") as captured:
                result = pipe.run(private_question, run_id="run-log-check")
            output = "\n".join(captured.output)
            self.assertEqual(result["status"], "complete")
            self.assertIn("function=EvidencePipeline.run stage=planning state=started", output)
            self.assertIn("stage=registry-retrieval state=completed", output)
            self.assertIn("stage=verification state=completed", output)
            self.assertIn("function=EvidencePipeline._finish", output)
            self.assertNotIn(private_question, output)
        finally:
            pipe.close()

    def test_planner_failure_keeps_safe_provider_diagnostic(self):
        class FailingPlanner:
            model = "fixture-plan"

            def complete(self, *_):
                raise ModelCallError(
                    "Provider JSON response hit the token limit "
                    "(finish_reason=length, max_tokens=1400).")

        registry = Registry([record()])
        pipe = EvidencePipeline(registry, FailingPlanner(), Verifier())
        try:
            result = pipe.run(QUESTION, run_id="run-planner-failed")
            self.assertEqual(result["status"], "failed")
            self.assertIn("finish_reason=length", result["error"])
            self.assertIn("max_tokens=1400", result["error"])
            self.assertIn("No search conclusion can be drawn", result["error"])
            self.assertEqual(registry.calls, 0)
        finally:
            pipe.close()

    def test_planner_retries_once_for_invalid_schema_without_guessing(self):
        invalid_plan = deepcopy(PLAN)
        invalid_plan["constraints"][0]["scope"] = "trial"

        class InvalidFirstPlanner:
            model = "fixture-plan"

            def __init__(self):
                self.calls = 0

            def complete(self, *_):
                self.calls += 1
                return invalid_plan if self.calls == 1 else deepcopy(PLAN)

        planner = InvalidFirstPlanner()
        pipe = EvidencePipeline(Registry([record()]), planner, Verifier())
        try:
            result = pipe.run(QUESTION, run_id="run-planner-schema-retry")
            self.assertEqual(result["status"], "complete")
            self.assertEqual(planner.calls, 2)
            self.assertEqual(result["metrics"]["planner_calls"], 2)
        finally:
            pipe.close()

    def test_provider_adapter_preserves_sanitized_llm_error(self):
        from core.providers.openai_compatible import LLMError

        class FailingProvider:
            def complete_json(self, *_args, **_kwargs):
                raise LLMError("openrouter request failed (HTTP 401).")

        model = ProviderJSONModel(FailingProvider(), "fixture-model", 100)
        with self.assertRaisesRegex(ModelCallError, "HTTP 401"):
            model.complete("system", {"question": "fixture"})

    def test_verifier_failure_preserves_safe_provider_diagnostic(self):
        class FailingVerifier:
            model = "fixture-verify"

            def complete(self, *_):
                raise ModelCallError(
                    "Provider JSON response hit the token limit "
                    "(finish_reason=length, max_tokens=5500).")

        pipe = EvidencePipeline(Registry([record()]), Planner(), FailingVerifier())
        try:
            result = pipe.run(QUESTION, run_id="run-verifier-failed")
            self.assertEqual(result["status"], "partial")
            self.assertIn("finish_reason=length", result["verification_errors"][0])
            self.assertIn("max_tokens=5500", result["verification_errors"][0])
            self.assertEqual(result["counts"]["needs_review"], 1)
        finally:
            pipe.close()

    def test_verifier_splits_batch_after_output_token_limit(self):
        class SplitVerifier:
            model = "fixture-verify"

            def complete(self, _system, payload):
                trials = payload["trials"]
                if len(trials) > 1:
                    raise ModelCallError(
                        "Provider JSON response hit the token limit "
                        "(finish_reason=length, max_tokens=5500).")
                return {"trials": [good(trials[0]["nct_id"])]}

        pipe = EvidencePipeline(
            Registry([record(), record("NCT00000002")]),
            Planner(),
            SplitVerifier(),
            PipelineConfig(batch_size=2, verify_workers=1),
        )
        try:
            result = pipe.run(QUESTION, run_id="run-verifier-split")
            self.assertEqual(result["counts"]["record_supported"], 2)
            self.assertEqual(result["verification_errors"], [])
        finally:
            pipe.close()

    def test_therapeutic_vs_observational_and_complete_report(self):
        records = [record(), record("NCT00000002", "OBSERVATIONAL"),
                   record("NCT00000003", purpose="SUPPORTIVE_CARE")]
        verifier = Verifier()
        pipe = EvidencePipeline(Registry(records), Planner(), verifier)
        try:
            r = pipe.run(QUESTION)
            self.assertEqual(r["counts"], {
                             "record_supported": 1, "needs_review": 0, "excluded_by_record": 2})
            self.assertEqual(r["deterministic_exclusions"], 2)
            self.assertEqual(verifier.calls, 1)
            self.assertEqual(len(r["source_records"]), 3)
        finally:
            pipe.close()

    def test_bad_quote_and_missing_id_fail_closed(self):
        r = record()
        idx, t = source_index(r)
        data = good()
        data["findings"][2]["evidence"][0]["quote"] = "invented arm"
        result = validate_trial(r, parse_plan(PLAN), idx, t, data)
        self.assertEqual(result.classification, "needs_review")
        self.assertEqual(result.findings[2].status, "unknown")

    def test_arm_evidence_unlinked_is_unknown(self):
        r = record()
        idx, t = source_index(r)
        data = good()
        data["findings"][2]["evidence"] = [
            evidence(ARM+".description", "no conventional chemotherapy")]
        self.assertEqual(validate_trial(r, parse_plan(
            PLAN), idx, t, data).classification, "needs_review")

    def test_absence_of_word_is_not_explicit_chemotherapy_exclusion(self):
        r = record()
        d = good()
        d["findings"][2]["evidence"] = [e for e in d["findings"][2]
                                        ["evidence"] if not e["path"].endswith(".description")]
        idx, t = source_index(r)
        self.assertEqual(validate_trial(r, parse_plan(
            PLAN), idx, t, d).classification, "needs_review")

    def test_cherry_picked_intervention_is_unknown(self):
        r = record()
        d = good()
        r["protocolSection"]["armsInterventionsModule"]["armGroups"][0]["interventionNames"].append(
            "Drug: Other treatment")
        idx, t = source_index(r)
        self.assertEqual(validate_trial(r, parse_plan(
            PLAN), idx, t, d).classification, "needs_review")

    def test_missing_arm_interventions_unknown(self):
        r = record()
        r["protocolSection"]["armsInterventionsModule"]["armGroups"][0].pop(
            "interventionNames")
        r["protocolSection"]["armsInterventionsModule"]["interventions"] = []
        idx, t = source_index(r)
        self.assertEqual(validate_trial(r, parse_plan(
            PLAN), idx, t, good()).classification, "needs_review")

    def test_cross_arm_constraints_unknown(self):
        r = record()
        second = deepcopy(r["protocolSection"]
                          ["armsInterventionsModule"]["armGroups"][0])
        second["label"] = "Other arm"
        r["protocolSection"]["armsInterventionsModule"]["armGroups"].append(
            second)
        plan = deepcopy(PLAN)
        plan["constraints"].append(
            {"text": "Second arm-specific condition", "scope": "arm"})
        data = good()
        p = BASE+"armsInterventionsModule.armGroups[1]"
        data["findings"].append(finding("C4", "supported", "Other arm", [
            evidence(p+".label", "Other arm"), evidence(p+".interventionNames[0]", "Drug: Test endocrine therapy")], "Other arm"))
        idx, t = source_index(r)
        self.assertEqual(validate_trial(r, parse_plan(
            plan), idx, t, data).classification, "needs_review")

    def test_truncated_evidence_unknown(self):
        r = record()
        idx, t = source_index(r)
        self.assertEqual(validate_trial(r, parse_plan(
            PLAN), idx, True, good()).classification, "needs_review")

    def test_no_coverage_falsely_reported_as_complete(self):
        pipe = EvidencePipeline(
            Registry([], True, ("timeout",)), Planner(), Verifier())
        try:
            r = pipe.run(QUESTION)
            self.assertEqual(r["status"], "partial")
            self.assertEqual(r["counts"]["record_supported"], 0)
        finally:
            pipe.close()

    def test_model_omission_and_fake_id(self):
        pipe = EvidencePipeline(Registry([record()]), Planner(), Verifier(
            lambda _: {"trials": [good("NCT99999999")]}))
        try:
            r = pipe.run(QUESTION)
            self.assertEqual(r["status"], "partial")
            self.assertEqual(r["counts"]["needs_review"], 1)
        finally:
            pipe.close()

    def test_memory_retrieval_without_model_calls_and_isolation(self):
        v = Verifier()
        pipe = EvidencePipeline(Registry([record()]), Planner(), v)
        service = ResearchService(pipe)
        try:
            rid = service.submit("alice", QUESTION)
            deadline = monotonic()+3
            while service.memory.status("alice", rid)["status"] in ("queued", "planning", "retrieving", "verifying") and monotonic() < deadline:
                sleep(.005)
            a = service.memory.get("alice", rid)
            b = service.memory.get("alice", rid)
            self.assertEqual(a["report_markdown"], b["report_markdown"])
            self.assertEqual(v.calls, 1)
            reply = service.handle_message("alice", "Final result")
            self.assertEqual(reply["reply"], a["report_markdown"])
            self.assertEqual(v.calls, 1)
            self.assertEqual(service.handle_message("alice", "show audit")[
                             "audit_url"], f"/research/{rid}/audit")
            self.assertEqual(pipe.registry.calls, 1)
            self.assertEqual(service.memory.latest("alice"), rid)
            self.assertIn(NCT, a["report_markdown"])
            self.assertEqual(len(a["source_records"]), 1)
            with self.assertRaises(RunNotFound):
                service.memory.get("bob", rid)
        finally:
            service.close()

    def test_ttl_and_capacity(self):
        clock = [0.]
        m = ResearchMemory(ttl_seconds=10, max_runs=1, clock=lambda: clock[0])
        rid = m.create("a", "q")
        with self.assertRaises(MemoryFull):
            m.create("a", "q2")
        m.finish("a", rid, {"status": "failed",
                 "question": "q", "error": "fixture"})
        clock[0] = 11
        with self.assertRaises(RunNotFound):
            m.get("a", rid)

    def test_token_pagination_and_dedup(self):
        requests = []

        def transport(url, **kw):
            params = parse_qs(urlsplit(url).query)
            requests.append(params)
            if len(requests) == 1:
                return {"studies": [record()], "nextPageToken": "p2", "totalCount": 2}
            return {"studies": [record(), record("NCT00000002")], "totalCount": 2}
        result = ClinicalTrialsRegistry(
            transport=transport, page_size=1).search("breast cancer", 2)
        self.assertEqual(len(result.records), 2)
        self.assertFalse(result.truncated)
        self.assertEqual(requests[1]["pageToken"], ["p2"])
        self.assertNotIn("query.term", requests[0])

    def test_cap_reports_incomplete(self):
        def transport(
            *args, **kw): return {"studies": [record()], "nextPageToken": "next", "totalCount": 200}
        self.assertTrue(ClinicalTrialsRegistry(
            transport=transport).search("breast cancer", 1).truncated)

    def test_parallel_batches(self):
        lock = Lock()
        active = [0, 0]

        def verify(payload):
            with lock:
                active[0] += 1
                active[1] = max(active)
            sleep(.03)
            with lock:
                active[0] -= 1
            return {"trials": [good(t["nct_id"]) for t in payload["trials"]]}
        pipe = EvidencePipeline(Registry([record(f"NCT{i:08}") for i in range(1, 7)]), Planner(
        ), Verifier(verify), PipelineConfig(batch_size=2, verify_workers=3))
        try:
            self.assertEqual(pipe.run(QUESTION)[
                             "counts"]["record_supported"], 6)
            self.assertGreater(active[1], 1)
        finally:
            pipe.close()


class ClarificationPlanner:
    model = "fixture-plan"

    def __init__(self, probes=1):
        self.probes = probes
        self.payloads = []

    def complete(self, system, payload):
        self.payloads.append(deepcopy(payload))
        if len(payload["clarification_history"]) < self.probes:
            return {"condition": "", "constraints": [], "assumptions": [],
                    "clarification": f"Clarify treatment requirement {len(self.payloads)}?"}
        return deepcopy(PLAN)


def await_terminal(service, owner, rid):
    deadline = monotonic()+3
    while monotonic() < deadline:
        state = service.memory.status(owner, rid)
        if state["status"] not in ("queued", "planning", "retrieving", "verifying"):
            return state
        sleep(.005)
    raise AssertionError("Research did not finish")


class ConversationTests(unittest.TestCase):
    def test_probe_then_resume_same_run_without_early_registry_call(self):
        registry = Registry([record()])
        planner = ClarificationPlanner()
        verifier = Verifier()
        service = ResearchService(
            EvidencePipeline(registry, planner, verifier))
        try:
            rid = service.submit("alice", QUESTION)
            self.assertEqual(await_terminal(service, "alice", rid)[
                             "status"], "needs_clarification")
            self.assertEqual(registry.calls, 0)
            self.assertEqual(verifier.calls, 0)
            self.assertNotIn("report_markdown",
                             service.memory.get("alice", rid))
            self.assertEqual(service.handle_message("alice", "final result")[
                             "reply"], "Clarify treatment requirement 1?")
            self.assertEqual(service.handle_message(
                "alice", "Conventional chemotherapy only")["run_id"], rid)
            self.assertEqual(await_terminal(service, "alice", rid)[
                             "status"], "complete")
            audit = service.memory.get("alice", rid)
            self.assertEqual(audit["clarification_history"]
                             [0]["answer"], "Conventional chemotherapy only")
            self.assertEqual(audit["metrics"]["planner_calls"], 2)
            self.assertEqual(len(audit["planning_rounds"]), 2)
            self.assertEqual(planner.payloads[1]["question"], QUESTION)
            self.assertEqual(registry.calls, 1)
            self.assertEqual(service.handle_message("alice", "final result")[
                             "reply"], audit["report_markdown"])
            self.assertEqual(len(planner.payloads), 2)
            self.assertEqual(verifier.calls, 1)
        finally:
            service.close()

    def test_two_probes_maximum_fail_closed(self):
        registry = Registry([record()])
        planner = ClarificationPlanner(probes=99)
        service = ResearchService(
            EvidencePipeline(registry, planner, Verifier()))
        try:
            rid = service.submit("a", QUESTION)
            for answer in ("not sure", "still unsure"):
                self.assertEqual(await_terminal(service, "a", rid)[
                                 "status"], "needs_clarification")
                self.assertEqual(service.handle_message(
                    "a", answer)["run_id"], rid)
            self.assertEqual(await_terminal(
                service, "a", rid)["status"], "failed")
            self.assertEqual([x["clarifications_remaining"]
                             for x in planner.payloads], [2, 1, 0])
            self.assertEqual(registry.calls, 0)
            self.assertIn("clarification limit", service.handle_message(
                "a", "final result")["reply"])
        finally:
            service.close()

    def test_skip_uses_zero_remaining_and_cancel_new(self):
        registry = Registry([])
        planner = ClarificationPlanner()
        service = ResearchService(
            EvidencePipeline(registry, planner, Verifier()))
        try:
            rid = service.submit("a", QUESTION)
            await_terminal(service, "a", rid)
            service.handle_message("a", "skip clarification")
            self.assertEqual(await_terminal(service, "a", rid)
                             ["status"], "complete")
            self.assertEqual(
                planner.payloads[-1]["clarifications_remaining"], 0)
            fresh = service.handle_message(
                "a", "new research: cancer trials")["run_id"]
            self.assertNotEqual(fresh, rid)
            await_terminal(service, "a", fresh)
            self.assertEqual(service.handle_message(
                "a", "cancel clarification")["status"], "done")
            with self.assertRaises(RunNotFound):
                service.memory.get("a", fresh)
        finally:
            service.close()

    def test_persistent_snapshot_and_interrupted_run(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory)/"test.sqlite3")
            memory = ResearchMemory(path=path)
            service = ResearchService(EvidencePipeline(
                Registry([record()]), Planner(), Verifier()), memory)
            rid = service.submit("a", QUESTION)
            self.assertEqual(await_terminal(service, "a", rid)
                             ["status"], "complete")
            report = memory.get("a", rid)["report_markdown"]
            interrupted = memory.create("a", "unfinished")
            service.close()
            reopened = ResearchMemory(path=path)
            try:
                self.assertEqual(reopened.get("a", rid)[
                                 "report_markdown"], report)
                self.assertEqual(reopened.status(
                    "a", interrupted)["status"], "failed")
                with self.assertRaises(RunNotFound):
                    reopened.get("different browser", rid)
            finally:
                reopened.close()

    def test_concurrent_resume_rejected(self):
        from core.evidence.memory import RunConflict
        memory = ResearchMemory()
        rid = memory.create("a", QUESTION)
        memory.finish(
            "a", rid, {"status": "needs_clarification", "clarification": "Which type?"})
        memory.resume("a", rid, "first")
        with self.assertRaises(RunConflict):
            memory.resume("a", rid, "second")
        memory.close()

    def test_priority_plus_broad_retrieval_deduplicates(self):
        seen = []

        def transport(url, **kw):
            params = parse_qs(urlsplit(url).query)
            seen.append(params)
            if "query.term" in params:
                return {"studies": [record()], "totalCount": 1}
            return {"studies": [record(), record("NCT00000002")], "totalCount": 2}
        retrieval = ClinicalTrialsRegistry(transport=transport).search(
            "breast cancer", 6, priority_terms='"chemotherapy-free"')
        self.assertEqual(len(seen), 2)
        self.assertIn("query.term", seen[0])
        self.assertNotIn("query.term", seen[1])
        self.assertEqual(len(retrieval.records), 2)
        self.assertEqual(retrieval.total_count, 2)
        self.assertFalse(retrieval.truncated)

    def test_prior_chemotherapy_wording_not_current_arm_proof(self):
        trial = record()
        trial["protocolSection"]["armsInterventionsModule"]["armGroups"][0][
            "description"] = "Patients had no conventional chemotherapy before enrollment."
        idx, trunc = source_index(trial)
        result = validate_trial(trial, parse_plan(PLAN), idx, trunc, good())
        self.assertEqual(result.classification, "needs_review")


if __name__ == "__main__":
    unittest.main()
