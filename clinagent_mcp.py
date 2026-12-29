from flask import Flask, g, request, jsonify, render_template
from dotenv import load_dotenv
from datetime import datetime, timezone
from flask_cors import CORS
from werkzeug.exceptions import HTTPException
import logging
import os
import json
import time
import uuid
from core.clinicaltrials import run_full_studies, run_study_fields
from core.preprocessor import resolve_field_set, shrink_trials, normalize_field_names, load_studies_from_csv
from core.tasks import orchestrate_task, CELERY_AVAILABLE
from core.cache import (_make_key, get_cached_summary, get_cached_raw, set_cached_raw,
                        set_cached_summary, clear_all_caches, get_job_status, get_final_summary, set_job_status, get_chunk_summary)
from core.llm import summarize_studies_json
from core.llm_provider import (
    configured_model,
    configured_provider,
    configured_provider_name,
    configured_key_variable,
)
from core.utils import calculate_chunk_progress_percentage
from core.evidence.bootstrap import create_research_service
from core.evidence.http import research_blueprint, session_secret

# clear_all_caches()

load_dotenv()
_CHUNK_SUMMARIZER_MODEL = configured_model("CHUNK_SUMMARIZER_MODEL")
_GENERAL_MODEL = configured_model("FINAL_SUMMARIZER_MODEL")
_LLM_PROVIDER_NAME = configured_provider_name()
_LLM_PROVIDER = configured_provider()
_CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "5")) or 5
_NO_CHUNK_AI_PROMPT = _CHUNK_MODEL_PROMPT = ("""
You are a clinical research  summarizer.

You are given a clinical trial records.

──────────────── OUTPUT RULES ────────────────
• Format: Markdown only
• Facts only — never infer or hallucinate
• Omit missing or empty fields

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
• Empty content → return: “No studies in this page.”

──────────────── INPUT ────────────────
Below is the content of trial data to summarize.

""")


_LOG_LEVEL_NAME = os.getenv("LOG_LEVEL", "INFO").upper()
_LOG_LEVEL = getattr(logging, _LOG_LEVEL_NAME, logging.INFO)

if not isinstance(_LOG_LEVEL, int):
    _LOG_LEVEL = logging.INFO
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

app = Flask(__name__, static_url_path="", static_folder="static")
app.logger.setLevel(_LOG_LEVEL)
app.config['CORS_HEADERS'] = 'Content-Type'
app.secret_key = session_secret(app.instance_path)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.getenv("CLINAGENT_COOKIE_SECURE", "false").lower() == "true")
app.register_blueprint(research_blueprint(
    create_research_service(_LLM_PROVIDER, app.instance_path)))

CORS(app, origins=["http://127.0.0.1:5050"])


@app.before_request
def assign_request_id():
    g.request_id = uuid.uuid4().hex[:12]
    g.request_started_at = time.perf_counter()


@app.after_request
def log_request(response):
    duration_ms = (time.perf_counter() - g.request_started_at) * 1000
    app.logger.log(
        logging.ERROR if response.status_code >= 500 else
        logging.WARNING if response.status_code >= 400 else logging.INFO,
        "request_id=%s method=%s path=%s status=%d duration_ms=%.1f",
        g.request_id,
        request.method,
        request.path,
        response.status_code,
        duration_ms,
    )
    response.headers["X-Request-ID"] = g.request_id
    return response


@app.errorhandler(Exception)
def handle_unexpected_error(error):
    if isinstance(error, HTTPException):
        return error

    app.logger.exception("Unhandled exception request_id=%s", g.request_id)
    return jsonify({
        "error": "Internal server error.",
        "request_id": g.request_id,
    }), 500


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_full_studies",
            "description": "Retrieve complete detailed studies.",
            "parameters": {
                "type": "object",
                "properties": {
                    "search_expr": {"type": "string"},
                    "max_studies": {"type": "number", "default": 10, "maximum": 50},
                },
                "required": ["search_expr"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_study_fields",
            "description": "Retrieve specific fields for studies.",
            "parameters": {
                "type": "object",
                "properties": {
                    "search_expr": {"type": "string"},
                    "fields": {
                        "type": "array",
                        "items": {"type": "string"}
                    },
                    "max_studies": {"type": "number", "default": 50, "maximum": 200},
                    "fmt": {"type": "string"}
                },
                "required": ["search_expr", "fields"]
            }
        }
    }
]


@app.get("/")
def index():
    return render_template("demo.html")


@app.get("/app_status")
def app_status():
    """Check application health."""
    return jsonify({"status": "active", "celery_available": CELERY_AVAILABLE})


@app.post("/ask")
def ask():
    """
    are there any trials on breast cancer that doesn't involve chemotherapy

    sample of input:
    ser input: {'id': '1764632899771', 'role': 'user',
    'content': "2 trials on breast cancer that doesn't involve chemotherapy", 'is_streaming': False, 'conversation_id': 2}
    """

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        app.logger.warning("Rejected invalid /ask JSON request request_id=%s",
                           g.request_id)
        return jsonify({
            "error": "Request body must be a JSON object.",
            "request_id": g.request_id,
        }), 400

    query = payload.get("message", "")
    user_message = query.get("content", "") if isinstance(
        query, dict) else str(query)
    if not isinstance(user_message, str) or not user_message.strip():
        app.logger.warning("Rejected empty /ask message request_id=%s",
                           g.request_id)
        return jsonify({
            "error": "Message content is required.",
            "request_id": g.request_id,
        }), 400

    app.logger.info("Step=request-validated request_id=%s", g.request_id)
    if _LLM_PROVIDER is None:
        app.logger.error("%s API key is not configured request_id=%s",
                         _LLM_PROVIDER_NAME,
                         g.request_id)
        return jsonify({
            "error": f"{_LLM_PROVIDER_NAME} API key is not configured. "
                     f"Set {configured_key_variable()}.",
            "request_id": g.request_id,
        }), 503

    # ===== STAGE 1: GENERATE SEARCH EXPRESSION =====
    app.logger.info(
        "Provider=%s stage=search-expression request_id=%s",
        _LLM_PROVIDER_NAME,
        g.request_id,
    )
    try:
        response = _LLM_PROVIDER.complete_with_tools(
            messages=[
                {
                    "role": "system",
                    "content":
                    ("""
                   You are a clinical trial assistant. You convert natural-language questions
                    into valid ClinicalTrials.gov API v2 Boolean search expressions.

                    STRICT RULES:
                    1. NEVER generate AREA[...] syntax. It is NOT supported.
                    2. NEVER generate field-prefixed filters like Status:Recruiting, Condition:Breast Cancer, Phase:2, etc.
                    3. The ONLY allowed field-prefixed syntax is date ranges:
                    - StartDate:YYYY
                    - StartDate:[YYYY TO YYYY]
                    4. ALL OTHER TERMS must be plain text combined with Boolean logic:
                    - AND
                    - OR
                    - NOT
                    - Parentheses when needed
                    5. VALID QUERY EXAMPLES:
                    - "Breast Cancer AND NOT Chemotherapy"
                    - "Melanoma AND Stage 3 AND Recruiting"
                    - "(Lung Cancer) AND (Phase 2)"
                    - "Diabetes AND Metformin AND NOT Insulin"
                    - "Breast Cancer AND Recruiting AND StartDate:[2023 TO 2025]"
                    6. Select the function:
                    - If user wants summary/basic details → call run_study_fields
                    - If user wants full details/full listing → call run_full_studies
                    7. Output ONLY the compact Boolean search expression. No explanations.

                    MAPPING:
                    - Diseases → plain (e.g., “Breast Cancer")
                    - Interventions → plain (e.g., “Chemotherapy", “Metformin")
                    - Status → plain (e.g., “Recruiting”, “Completed”)
                    - Phases → plain (e.g., “Phase 1”, “Phase 2”)

                    EXAMPLES:
                    User: "recruiting breast cancer trials"
                    → "Breast Cancer AND Recruiting"
                    """
                     )
                },
                {"role": "user", "content": user_message}
            ],
            model=_GENERAL_MODEL,
            tools=TOOLS,
            tool_choice="required"
        )
        msg = response
    except Exception:
        app.logger.exception(
            "Provider=%s stage=search-expression failed request_id=%s",
            _LLM_PROVIDER_NAME,
            g.request_id)
        return jsonify({
            "error": f"{_LLM_PROVIDER_NAME} failed while generating the search expression.",
            "request_id": g.request_id,
        }), 502

    app.logger.info(
        "Provider=%s stage=search-expression completed request_id=%s",
        _LLM_PROVIDER_NAME,
        g.request_id)

    # No tool call → Just reply normally
    if not msg.tool_calls:
        app.logger.info(
            "Step=search-expression-no-tool-call request_id=%s", g.request_id)
        return jsonify({"response": msg.content})

    tool_call = msg.tool_calls[0]
    func_name = tool_call.name
    try:
        args = json.loads(tool_call.arguments)
    except (TypeError, json.JSONDecodeError):
        app.logger.exception(
            "Invalid tool arguments from assistant request_id=%s", g.request_id)
        return jsonify({
            "error": "Assistant returned invalid search instructions.",
            "request_id": g.request_id,
        }), 502

    search_expr = args.get("search_expr", "")
    max_studies = args.get("max_studies", 10)

    app.logger.info(
        "Step=tool-call-decoded tool=%s request_id=%s",
        func_name,
        g.request_id,
    )

    # ===== STAGE 2: RESOLVE FIELD SET =====
    field_names = resolve_field_set(args.get("fields", "essential"))
    app.logger.info(
        "Step=fields-resolved field_count=%d request_id=%s",
        len(field_names),
        g.request_id,
    )

    # ===== STAGE 3: CHECK CACHE FOR SUMMARY =====
    job_id = _make_key("query", search_expr, json.dumps(
        sorted(field_names)) or [], _LLM_PROVIDER_NAME, _GENERAL_MODEL)
    app.logger.info("Step=summary-cache-check request_id=%s", g.request_id)
    cached_summary = get_cached_summary(job_id=job_id)

    if cached_summary:
        app.logger.info("Step=summary-cache-hit request_id=%s", g.request_id)
        return jsonify({
            "job_id": job_id,
            "status": "done",
            "summary": cached_summary,
            "from_cache": True,
            "cache_type": "summary",
            "message": "Summarization completed.",
            "updated_at": str(datetime.now(timezone.utc))
        })
    app.logger.info("Step=summary-cache-miss request_id=%s", g.request_id)

    # ===== STAGE 4: CHECK CACHE FOR RAW RESULTS =====
    app.logger.info("Step=raw-results-cache-check request_id=%s", g.request_id)
    cached_raw = get_cached_raw(job_id, max_studies)

    if cached_raw:
        app.logger.info(
            "Step=raw-results-cache-hit count=%d request_id=%s",
            len(cached_raw),
            g.request_id,
        )
        result = cached_raw
    else:
        app.logger.info("Step=raw-results-cache-miss request_id=%s",
                        g.request_id)
        # ===== STAGE 5: FETCH FROM CLINICALTRIALS.GOV =====
        app.logger.info(
            "Provider=ClinicalTrials.gov stage=trial-retrieval request_id=%s",
            g.request_id)
        try:
            if func_name == "run_full_studies":
                result = run_full_studies(search_expr, max_studies=max_studies)
            elif func_name == "run_study_fields":
                # Pass resolved field names
                result = run_study_fields(
                    search_expr=search_expr,
                    fields=field_names or [],
                    max_studies=max_studies
                )
            else:
                return jsonify({"error": f"Unknown function: {func_name}"}), 400

            # Cache the raw results and return the hashed key
            set_cached_raw(job_id, max_studies, result)
            app.logger.info(
                "Step=clinicaltrials-results-cached count=%d request_id=%s",
                len(result),
                g.request_id,
            )
        except Exception:
            app.logger.exception(
                "Provider=ClinicalTrials.gov stage=trial-retrieval failed "
                "request_id=%s", g.request_id)
            return jsonify({
                "error": "ClinicalTrials.gov failed while retrieving trial records.",
                "request_id": g.request_id,
            }), 502

    app.logger.info(
        "Provider=ClinicalTrials.gov stage=trial-retrieval completed "
        "count=%d request_id=%s", len(result), g.request_id)

    if not result:
        app.logger.info("Step=no-trials-matched request_id=%s", g.request_id)
        return jsonify({
            "response": "No studies matched the criteria.",
            "raw_data": [],
            "status": "done"
        })

    # ===== STAGE 6: PREPROCESS WITH FIELD NORMALIZATION =====
    app.logger.info("Step=trial-preprocessing-started count=%d request_id=%s",
                    len(result), g.request_id)
    # Normalize field names from CSV (snake_case) to API format (PascalCase)
    result_normalized = [normalize_field_names(trial) for trial in result]
    result_shrunken = shrink_trials(
        result_normalized, field_names, normalize=False)
    pages = (len(result_shrunken) + _CHUNK_SIZE - 1) // _CHUNK_SIZE
    app.logger.info(
        "Step=trial-preprocessing-completed count=%d prepared=%d pages=%d "
        "request_id=%s",
        len(result),
        len(result_shrunken),
        pages,
        g.request_id,
    )

    # ===== STAGE 7: DECIDE INLINE VS BACKGROUND =====
    if len(result) > 5 and CELERY_AVAILABLE:

        # Enqueue background job and return job_id
        app.logger.info("Step=summary-mode mode=background request_id=%s",
                        g.request_id)
        app.logger.info("Step=background-job-enqueue-started request_id=%s",
                        g.request_id)
        try:
            job = orchestrate_task(
                job_id=job_id,
                query=search_expr,
                studies=result_shrunken,
                chunk_size=_CHUNK_SIZE,
                model_chunk=_CHUNK_SUMMARIZER_MODEL,
                model_aggregate=_GENERAL_MODEL
            )

            set_job_status(
                job_id=job_id,
                status="created",
                total_chunks=pages
            )

            app.logger.info(
                "Step=background-job-enqueued job_id=%s request_id=%s",
                job_id,
                g.request_id,
            )
            return jsonify({
                "job_id": job_id,
                "status": "created",
                "chunk_index": 1,  # 1-based index for frontend
                "total_chunks": pages,
                "message": f"Summarizing {len(result)} studies in background ..."
            })
        except Exception:
            app.logger.exception(
                "Step=background-job-enqueue-failed; falling back to inline "
                "summary request_id=%s",
                g.request_id,
            )

    # ===== STAGE 8: INLINE SUMMARIZATION =====
    if len(result) <= 5 or not CELERY_AVAILABLE:
        app.logger.info("Step=summary-mode mode=inline request_id=%s",
                        g.request_id)
    app.logger.info(
        "Provider=%s stage=trial-summarization request_id=%s",
        _LLM_PROVIDER_NAME,
        g.request_id)
    try:
        summary = summarize_studies_json(
            query=search_expr,
            studies=result_shrunken,
            model=_GENERAL_MODEL,
            system_prompt=_NO_CHUNK_AI_PROMPT
        )

        set_cached_summary(job_id, summary)
        set_job_status(
            job_id=job_id,
            status="done",
            chunk_index=pages,
            total_chunks=pages,
        )

        app.logger.info(
            "Provider=%s stage=trial-summarization completed request_id=%s",
            _LLM_PROVIDER_NAME,
            g.request_id)

        return jsonify({
            "job_id": job_id,
            "status": "done",
            "summary": summary,
            "chunk_index": pages,
            "total_chunks": pages,
            "message": "Summarization completed.",
            "updated_at": str(datetime.now(timezone.utc))
        })

    except Exception:
        app.logger.exception(
            "Provider=%s stage=trial-summarization failed request_id=%s",
            _LLM_PROVIDER_NAME,
            g.request_id)
        return jsonify({
            "error": f"{_LLM_PROVIDER_NAME} failed while summarizing the trial records.",
            "request_id": g.request_id,
        }), 502


@app.get("/job_status")
def job_status():
    '''{"completed_chunks":[2,3,4],"job_id":"query:9d1024c333276f46","progress_pct":75,"status":"processing","total_chunks":4,"updated_at":"2025-12-29 14:04:40.612075+00:00"}
    '''
    job_id = (request.args.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "Missing Job_id parameter"}), 400

    job_info = get_job_status(job_id)
    app.logger.debug("Read job status job_id=%s", job_id)

    if not job_info:
        return jsonify({"status": "not_found", "job_id": job_id}), 404

    progress_pct = calculate_chunk_progress_percentage(job_info)

    response = {
        "job_id": job_id,
        "status": job_info.get("status"),
        "completed_chunks": job_info.get("completed_chunks", []),
        "total_chunks": job_info.get("total_chunks", 0),
        "progress_pct": round(progress_pct, 1),
        "updated_at": job_info.get("updated_at")
    }

    return jsonify(response)


@app.get("/chunk_page/<job_id>")
def chunk_page(job_id: str):
    """
    Retrieve a specific chunk summary.
    job_id: str - The job identifier.
    page: int - The chunk page number ( 1-based).
    """
    page = request.args.get("page", 1, type=int)
    chunk = get_chunk_summary(job_id, page=page)

    if chunk is None:
        return jsonify({"job_id": job_id, "status": "error", "message": "Job not found"}), 404

    return jsonify({"job_id": job_id, "status": "done", "chunk_summary": chunk, "page": page})


@app.get("/final_summary")
def final_summary():

    job_id = request.args.get("job_id")
    if not job_id:
        return jsonify({"error": "Missing job_id"}), 400

    summary = get_final_summary(job_id)

    if not summary:
        return jsonify({"error": "Summary not found"}), 404

    return jsonify(summary)


@app.get("/cache_inspect")
def cache_inspect():
    from core.cache import cache_stats
    stats = cache_stats()
    return jsonify(stats)


if __name__ == "__main__":
    app.run(debug=False, port=5050)
