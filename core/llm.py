from __future__ import annotations

import os
from typing import List, Dict, Any
import json

from dotenv import load_dotenv
from openai import OpenAI

# Load .env if present
load_dotenv()

# Prefer OPENAI_API_KEY; fallback to OPEN_AI_KEY
_API_KEY = os.getenv("OPENAI_API_KEY") or os.getenv("OPEN_AI_KEY")
_client = OpenAI(api_key=_API_KEY) if _API_KEY else None
_CHUNK_SUMMARIZER_OPENAI_MODEL = os.getenv(
    "CHUNK_SUMMARIZER_MODEL") or "gpt-3.5-turbo"
_GENERAL_OPENAI_MODEL = os.getenv("FINAL_SUMMARIZER_MODEL") or "gpt-4.1-mini"
_CHUNK_MODEL_PROMPT = ("""
You are a clinical research chunk summarizer.

You are given a PARTIAL SET of clinical trial records (a chunk).
Summarize ONLY what appears in this chunk.
Do NOT assume the existence of other studies.

──────────────── OUTPUT RULES ────────────────
• Format: Markdown only
• Facts only — never infer or hallucinate
• Omit missing or empty fields
• Do NOT reference “other chunks” or “overall results”
• Each trial must be independently understandable

──────────────── STRUCTURE ────────────────
1. Chunk Summary (1 sentence)
2. Trials in This Chunk

──────────────── TRIAL FORMAT ────────────────
Include a trial ONLY if at least one meaningful field exists.

For each trial, include ONLY available fields:
• **NCTId**  
  Format: NCTId (link format: [NCTxxxxx](https://clinicaltrials.gov/study/NCTxxxxx))\n"
• **Title**
• **Condition(s)**
• **Phase**
• **Study Type**
• **Interventions**
• **Overall Status**
• **Start Date**

──────────────── FORMATTING ────────────────
• Use bullet points
• Max 4–6 lines per trial
• Bold Phase, Status, Interventions
• No emojis, no commentary

──────────────── EDGE CASES ────────────────
• Empty chunk → return: “No studies in this page.”

──────────────── INPUT ────────────────
Below is the chunk of trial data to summarize.

""")


def summarize_studies_json(
    query: str,
    studies: List[Dict[str, Any]],
    model: str = "gpt-4.1-mini",
    max_tokens: int = 500,
    system_prompt: str = _CHUNK_MODEL_PROMPT
) -> str:
    """
    Summarize studies using JSON input instead of raw markdown.

    This is more efficient and allows better model reasoning.

    Args:
        query: user's original query / search expression
        studies: list of study dicts (already preprocessed)
        model: which model to use
        max_tokens: max tokens for response
        system_prompt: override default system prompt

    Returns:
        Markdown summary string
    """
    if not _client:
        raise RuntimeError(
            "OpenAI API key is not configured. Set OPENAI_API_KEY and retry.")

    completion = _client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps({
                    "user query": query,
                    "num_studies": len(studies),
                    "studies": studies
                }, indent=2)
            }
        ],
        # max_tokens=max_tokens,
        temperature=0.4,
    )
    return completion.choices[0].message.content.strip()


def llm_summarize(trials: List[Dict[str, Any]], query: str, *, model: str = "gpt-4.1-mini", temperature: float = 0.4) -> str:
    """Legacy wrapper — delegates to summarize_studies_json."""
    return summarize_studies_json(
        query=query,
        studies=trials,
        model=model,
        max_tokens=800
    )


def refine_query(user_query: str, *, model: str = "gpt-4.1-mini", temperature: float = 0.0) -> Dict[str, Any]:
    """Use the LLM to rewrite the user's query into a better API search term and optional filters.

    Returns dict: {"refined_query": str, "filters": {"phase": str, "status": str, "condition": str}}
    Falls back to simple heuristics if API key is not set.
    """
    # Fallback if no client
    if not _client:
        try:
            # Lazy import to avoid circulars at import time
            from .clinicaltrials import extract_from_sentence  # type: ignore
        except Exception:
            return {"refined_query": user_query, "filters": {}}

        filters = extract_from_sentence(user_query)
        # refined query: remove phase/status words and keep core condition keywords
        refined = user_query
        return {"refined_query": refined, "filters": filters}

    system = (
        "You rewrite end-user requests into effective search queries for ClinicalTrials.gov API. "
        "Focus the refined_query on concise condition/disease terms and key keywords. "
        "Do NOT include phrases like 'phase 3' or recruitment statuses in refined_query; those belong in filters. "
        "Return STRICT JSON with keys refined_query (string) and filters (object with optional keys phase, status, condition)."
    )
    user = f"""
    User request: {user_query}

    Instructions:
    - refined_query: short string optimized for ClinicalTrials.gov 'query.term'
    - filters: object with optional keys: phase (e.g., "Phase 3"), status (e.g., "Recruiting"), condition (e.g., "diabetes mellitus")
    - Only return JSON.
    """

    completion = _client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=temperature,
    )

    content = completion.choices[0].message.content.strip()
    try:
        data = json.loads(content)
        refined = str(data.get("refined_query") or user_query).strip()
        filters = data.get("filters") or {}
        if not isinstance(filters, dict):
            filters = {}
        return {"refined_query": refined, "filters": filters}
    except Exception:
        return {"refined_query": user_query, "filters": {}}
