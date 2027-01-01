"""Research application service and durable, session-scoped SQLite run store.

SQLite is a single-instance deployment adapter; all mutations are transactional.
The pipeline has no dependency on Flask, SQLite, or the LLM implementation.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import json
import logging
import re
import sqlite3
from threading import RLock
from time import time
from typing import Protocol
from uuid import uuid4

from .models import now
from .reporting import render_report, render_preview

logger = logging.getLogger(__name__)

ACTIVE = {"queued", "planning", "retrieving", "verifying"}
FINAL = {"final result", "show final result", "give me the final result",
         "show the final result", "report", "show report"}
AUDIT = {"show audit", "audit", "audit trail"}
STATUS = {"status", "research status"}


class MemoryFull(RuntimeError):
    pass


class RunNotFound(KeyError):
    pass


class RunConflict(RuntimeError):
    pass


class RunStore(Protocol):
    def create(self, owner, question): ...
    def progress(self, owner, run_id, status, details): ...
    def finish(self, owner, run_id, result): ...
    def status(self, owner, run_id): ...
    def get(self, owner, run_id): ...
    def latest(self, owner): ...
    def resume(self, owner, run_id, answer): ...
    def delete(self, owner, run_id): ...


class ResearchMemory:
    """SQLite adapter; :memory: for tests, file path for persistent research."""

    def __init__(self, ttl_seconds=86400, max_runs=32, clock=time, path=":memory:"):
        if ttl_seconds <= 0 or max_runs < 1:
            raise ValueError("Invalid memory limits")
        self.ttl, self.max_runs, self.clock = ttl_seconds, max_runs, clock
        self._lock = RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("""CREATE TABLE IF NOT EXISTS research_runs (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, touched REAL NOT NULL,
            state TEXT NOT NULL, result TEXT)""")
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS research_owner ON research_runs(owner)")
        self._db.commit()
        # The local background executor cannot resume an interrupted task.
        # A single service process owns this database (see deployment docs).
        with self._transaction():
            for row in self._db.execute("SELECT id,state FROM research_runs").fetchall():
                state = json.loads(row["state"])
                if state["status"] in ACTIVE:
                    state.update(status="failed", completed_at=now(),
                                 error="The service restarted during research. Start a new research question.")
                    result = dict(state)
                    result["report_markdown"] = render_report(result)
                    self._write(row["id"], state, result)

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._prune()
                yield
            except Exception:
                self._db.rollback()
                raise
            else:
                self._db.commit()

    def _prune(self):
        self._db.execute("""DELETE FROM research_runs WHERE touched <= ?
            AND json_extract(state,'$.status') NOT IN ('queued','planning','retrieving','verifying')""",
                         (self.clock() - self.ttl,))

    def _owned(self, owner, run_id, *, result=False):
        columns = "state,result" if result else "state"
        row = self._db.execute(f"SELECT {columns} FROM research_runs WHERE id=? AND owner=?",
                               (run_id, owner)).fetchone()
        if row is None:
            raise RunNotFound(run_id)
        return row

    def _write(self, run_id, state, result=None):
        self._db.execute("UPDATE research_runs SET touched=?,state=?,result=? WHERE id=?",
                         (self.clock(), json.dumps(state), json.dumps(result) if result is not None else None, run_id))

    def create(self, owner, question):
        with self._transaction():
            count = self._db.execute(
                "SELECT count(*) FROM research_runs").fetchone()[0]
            if count >= self.max_runs:
                old = self._db.execute("""SELECT id FROM research_runs
                    WHERE json_extract(state,'$.status') NOT IN ('queued','planning','retrieving','verifying','needs_clarification')
                    ORDER BY touched LIMIT 1""").fetchone()
                if old is None:
                    raise MemoryFull(
                        "Research slots are busy; retry later or cancel an unanswered clarification.")
                self._db.execute(
                    "DELETE FROM research_runs WHERE id=?", (old["id"],))
            run_id = uuid4().hex
            state = {"run_id": run_id, "question": question, "status": "queued",
                     "created_at": now(), "progress": {}, "clarification_history": [],
                     "planner_calls": 0, "planning_rounds": []}
            self._db.execute("INSERT INTO research_runs VALUES(?,?,?,?,NULL)",
                             (run_id, owner, self.clock(), json.dumps(state)))
            logger.info(
                "function=ResearchMemory.create stage=run-persistence "
                "state=created run_id=%s",
                run_id,
            )
            return run_id

    def progress(self, owner, run_id, status, details):
        with self._transaction():
            state = json.loads(self._owned(owner, run_id)["state"])
            if state["status"] in ACTIVE:
                state["status"] = status
                state["progress"].update(deepcopy(details))
                self._write(run_id, state)
                logger.info(
                    "function=ResearchMemory.progress stage=%s run_id=%s "
                    "verified=%s total=%s",
                    status, run_id, details.get(
                        "verified"), details.get("total"),
                )

    def finish(self, owner, run_id, result):
        with self._transaction():
            state = json.loads(self._owned(owner, run_id)["state"])
            result = deepcopy(result)
            result.update(run_id=run_id, created_at=state["created_at"],
                          clarification_history=state["clarification_history"])
            state["planner_calls"] += result.get(
                "metrics", {}).get("planner_calls", 0)
            state["planning_rounds"].append({k: result[k] for k in (
                "plan", "prompt_versions", "models", "planning_method", "model_calls", "completed_at", "status", "error") if k in result})
            result["planning_rounds"] = deepcopy(state["planning_rounds"])
            if "metrics" in result:
                result["metrics"]["planner_calls"] = state["planner_calls"]
            state.update({k: result[k] for k in ("status", "counts", "completed_at",
                         "elapsed_seconds", "error", "clarification") if k in result})
            if result["status"] == "needs_clarification":
                # An awaiting probe is not a final report.
                state.pop("completed_at", None)
                self._write(run_id, state)
            else:
                state.pop("clarification", None)
                result["report_markdown"] = render_report(result)
                if result["status"] in ("complete", "partial"):
                    result["preview"] = state["preview"] = render_preview(
                        result)
                self._write(run_id, state, result)
            logger.info(
                "function=ResearchMemory.finish stage=run-persistence "
                "state=%s run_id=%s report_saved=%s",
                result["status"], run_id, result["status"] != "needs_clarification",
            )

    def resume(self, owner, run_id, answer):
        """Atomically claim the awaiting run; concurrent replies cannot fork it."""
        with self._transaction():
            state = json.loads(self._owned(owner, run_id)["state"])
            if state["status"] != "needs_clarification":
                raise RunConflict(
                    "This run is no longer awaiting clarification.")
            state["clarification_history"].append(
                {"question": state.pop("clarification"), "answer": answer})
            state.update(status="queued", progress={})
            self._write(run_id, state)
            logger.info(
                "function=ResearchMemory.resume stage=clarification "
                "state=resumed run_id=%s clarification_round=%d",
                run_id, len(state["clarification_history"]),
            )
            return state["question"], deepcopy(state["clarification_history"])

    def status(self, owner, run_id):
        with self._transaction():
            return json.loads(self._owned(owner, run_id)["state"])

    def get(self, owner, run_id):
        with self._transaction():
            row = self._owned(owner, run_id, result=True)
            return {**json.loads(row["state"]), **(json.loads(row["result"]) if row["result"] else {})}

    def latest(self, owner):
        with self._transaction():
            row = self._db.execute("SELECT id FROM research_runs WHERE owner=? ORDER BY rowid DESC LIMIT 1",
                                   (owner,)).fetchone()
            if row is None:
                raise RunNotFound("latest")
            return row["id"]

    def delete(self, owner, run_id):
        with self._transaction():
            state = json.loads(self._owned(owner, run_id)["state"])
            if state["status"] in ACTIVE:
                raise RunConflict(
                    "Research still running; delete after completion.")
            self._db.execute("DELETE FROM research_runs WHERE id=?", (run_id,))

    def close(self):
        with self._lock:
            self._db.close()


class ResearchService:
    def __init__(self, pipeline, memory: RunStore | None = None, max_concurrent_runs=2):
        self.pipeline = pipeline
        self.memory = memory if memory is not None else ResearchMemory()
        self._jobs = ThreadPoolExecutor(
            max_workers=max_concurrent_runs, thread_name_prefix="research")

    @staticmethod
    def _message(message):
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000:
            raise ValueError(
                "Enter a public clinical-research question or reply (1–2000 characters).")
        return message.strip()

    def submit(self, owner, question):
        question = self._message(question)
        run_id = self.memory.create(owner, question)
        self._jobs.submit(self._execute, owner, run_id, question, (), False)
        logger.info(
            "function=ResearchService.submit stage=run-queue "
            "state=queued run_id=%s",
            run_id,
        )
        return run_id

    def handle_message(self, owner, message):
        message = self._message(message)
        command = message.lower().rstrip(".!?")
        targeted = re.fullmatch(
            r"(final result|report|audit|show audit|status) ([a-f0-9]{32})", command)
        if targeted:
            command, rid = targeted.groups()
            state = self.memory.status(owner, rid)
        else:
            rid, state = None, {}
        try:
            if rid is None:
                rid = self.memory.latest(owner)
            state = self.memory.status(owner, rid)
        except RunNotFound:
            rid, state = None, {}
        if command in FINAL | AUDIT | STATUS:
            action = "final-result" if command in FINAL else "audit" if command in AUDIT else "status"
            logger.info(
                "function=ResearchService.handle_message stage=report-retrieval "
                "action=%s run_id=%s research_status=%s",
                action, rid, state.get("status", "not_found"),
            )
            if not rid:
                return {"status": "done", "reply": "No saved research in this conversation. Ask a research question first."}
            result = {"run_id": rid, "status": "done",
                      "research_status": state["status"]}
            if command in STATUS:
                result.update(
                    reply=f"Research status: {state['status']}.", progress=state["progress"])
            elif state["status"] == "needs_clarification":
                result["reply"] = state["clarification"]
            elif state["status"] in ACTIVE:
                result["reply"] = "Research is still running. Request the final result again when ready."
            elif command in AUDIT:
                result.update(
                    reply=f"Audit snapshot: [Download JSON](/research/{rid}/audit)", audit_url=f"/research/{rid}/audit")
            else:
                result["reply"] = self.memory.get(
                    owner, rid)["report_markdown"]
            return result
        if command == "cancel clarification":
            if state.get("status") == "needs_clarification":
                self.memory.delete(owner, rid)
                return {"status": "done", "reply": "Clarification cancelled. Start a new research question."}
            return {"status": "done", "reply": "There is no pending clarification."}
        explicit_new = message.lower().startswith("new research:")
        if state.get("status") in ACTIVE and not explicit_new:
            return {"run_id": rid, "status": "queued", "reply": "Research is already running."}
        if state.get("status") == "needs_clarification" and not explicit_new:
            skip = command == "skip clarification"
            question, history = self.memory.resume(owner, rid, message)
            self._jobs.submit(self._execute, owner, rid,
                              question, history, skip)
            return {"run_id": rid, "status": "queued", "reply": "Clarification received. Continuing research."}
        if explicit_new:
            message = self._message(message.split(":", 1)[1])
            if state.get("status") == "needs_clarification":
                self.memory.delete(owner, rid)
        elif command == "skip clarification":
            return {"status": "done", "reply": "There is no pending clarification."}
        rid = self.submit(owner, message)
        return {"run_id": rid, "status": "queued", "reply": "Research started. Ask for the final result when ready."}

    def _execute(self, owner, run_id, question, history, skip):
        logger.info(
            "function=ResearchService._execute stage=background-worker "
            "state=started run_id=%s clarification_round=%d",
            run_id, len(history) + 1,
        )

        def persist_progress(status, details):
            self.memory.progress(owner, run_id, status, details)

        try:
            result = self.pipeline.run(
                question, persist_progress, run_id=run_id,
                clarification_history=history, skip_clarification=skip,
            )
            self.memory.finish(owner, run_id, result)
            logger.info(
                "function=ResearchService._execute stage=background-worker "
                "state=finished run_id=%s result_status=%s",
                run_id, result["status"],
            )
        except Exception as exc:
            logger.error(
                "function=ResearchService._execute stage=background-worker "
                "state=failed run_id=%s error_type=%s",
                run_id, type(exc).__name__,
            )
            self.memory.finish(owner, run_id, {"question": question, "status": "failed", "completed_at": now(),
                                               "error": f"Research run failed ({type(exc).__name__}). No conclusion can be drawn."})

    def close(self):
        self._jobs.shutdown(wait=True)
        self.pipeline.close()
        if hasattr(self.memory, "close"):
            self.memory.close()
