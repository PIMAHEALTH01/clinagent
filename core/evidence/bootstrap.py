"""Composition root: configure the evidence pipeline with production adapters."""
import os
from pathlib import Path

from core.llm_provider import configured_model
from .adapters import ClinicalTrialsRegistry, ProviderJSONModel
from .memory import ResearchMemory, ResearchService
from .pipeline import EvidencePipeline, PipelineConfig


def create_research_service(provider, instance_path):
    planner_model = configured_model("EVIDENCE_PLAN_MODEL")
    verifier_model = configured_model("EVIDENCE_VERIFY_MODEL")
    planner_fallback = configured_model("EVIDENCE_PLAN_FALLBACK_MODEL") if os.getenv(
        "EVIDENCE_PLAN_FALLBACK_MODEL", "").strip() else None
    verifier_fallback = configured_model("EVIDENCE_VERIFY_FALLBACK_MODEL") if os.getenv(
        "EVIDENCE_VERIFY_FALLBACK_MODEL", "").strip() else None
    free_verifier = verifier_model == "openrouter/free" or verifier_model.endswith(
        ":free")
    config = PipelineConfig(
        max_candidates=int(os.getenv("EVIDENCE_MAX_CANDIDATES", "60")),
        batch_size=int(os.getenv("EVIDENCE_BATCH_SIZE", "3")),
        verify_workers=int(
            os.getenv("EVIDENCE_VERIFY_WORKERS", "2" if free_verifier else "6")),
        max_clarifications=int(os.getenv("EVIDENCE_MAX_CLARIFICATIONS", "2")),
    )
    path = Path(os.getenv("EVIDENCE_DB_PATH", str(
        Path(instance_path)/"research.sqlite3")))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Store user questions only in the local, ignored instance directory by default.
    path.touch(mode=0o600, exist_ok=True)
    memory = ResearchMemory(path=str(path),
                            ttl_seconds=int(
                                os.getenv("EVIDENCE_TTL_SECONDS", "86400")),
                            max_runs=int(os.getenv("EVIDENCE_MAX_RUNS", "32")))
    planner = ProviderJSONModel(
        provider,
        planner_model,
        int(os.getenv("EVIDENCE_PLAN_MAX_TOKENS", "8000")),
        fallback_model=planner_fallback,
    )
    verifier = ProviderJSONModel(
        provider, verifier_model, 5500, fallback_model=verifier_fallback)
    pipeline = EvidencePipeline(
        ClinicalTrialsRegistry(), planner, verifier, config)
    return ResearchService(pipeline, memory)
