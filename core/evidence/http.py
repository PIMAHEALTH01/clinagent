"""Flask delivery adapter. The browser receives status, probes and saved reports."""
import hashlib
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlencode

from flask import Blueprint, jsonify, request, session, Response

from .memory import MemoryFull, RunConflict, RunNotFound, ACTIVE


def session_secret(instance_path):
    """Stable local secret so saved research remains accessible after restart."""
    configured = os.getenv("CLINAGENT_SESSION_SECRET")
    if configured:
        return configured
    directory = Path(instance_path)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "research-session.key"
    try:
        with path.open("x") as f:
            os.chmod(path, 0o600)
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    return path.read_text().strip()


def research_blueprint(service):
    bp = Blueprint("evidence_research", __name__)

    def scope(value):
        if not isinstance(value, (str, int)) or not 1 <= len(str(value)) <= 128:
            raise ValueError("Invalid conversation ID.")
        return str(value)

    def owner(conversation_id):
        if "research_session" not in session:
            session["research_session"] = secrets.token_hex(32)
            session.permanent = True
        return hashlib.sha256((session["research_session"]+":"+conversation_id).encode()).hexdigest()

    @bp.errorhandler(ValueError)
    def bad_request(error):
        return jsonify(error=str(error)), 400

    @bp.errorhandler(RunNotFound)
    def not_found(_):
        return jsonify(error="Research not found or expired."), 404

    @bp.errorhandler(MemoryFull)
    @bp.errorhandler(RunConflict)
    def conflict(error):
        return jsonify(error=str(error)), 409

    @bp.after_request
    def no_cache(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @bp.post("/research/chat")
    def chat():
        if service is None:
            return jsonify(error="Configure an LLM API key to start research."), 503
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        message = payload.get("message")
        conversation = scope(payload.get("conversation_id", "default"))
        if isinstance(message, dict):
            message = message.get("content")
        response = service.handle_message(owner(conversation), message)
        if response.get("audit_url"):
            response["audit_url"] += "?" + \
                urlencode({"conversation_id": conversation})
            response["reply"] = f"Audit snapshot: [Download JSON]({response['audit_url']})"
        return jsonify(response), 202 if response["status"] == "queued" else 200

    @bp.get("/research/<run_id>/status")
    def status(run_id):
        if service is None:
            return jsonify(error="Research unavailable."), 503
        conversation = scope(request.args.get("conversation_id", "default"))
        state = service.memory.status(owner(conversation), run_id)
        # Avoid re-sending user question/history/plan during every poll.
        result = {k: state[k] for k in (
            "run_id", "status", "counts", "clarification", "error", "preview") if k in state}
        result["progress"] = {
            k: v for k, v in state["progress"].items() if k in ("verified", "total")}
        return jsonify(result)

    @bp.get("/research/<run_id>/audit")
    def audit(run_id):
        if service is None:
            return jsonify(error="Research unavailable."), 503
        conversation = scope(request.args.get("conversation_id", "default"))
        identity = owner(conversation)
        state = service.memory.status(identity, run_id)
        if state["status"] in ACTIVE or state["status"] == "needs_clarification":
            return jsonify(error="Research has not reached a terminal state."), 409
        result = service.memory.get(identity, run_id)
        return Response(json.dumps(result, ensure_ascii=False, indent=2), mimetype="application/json",
                        headers={"Content-Disposition": f'attachment; filename="clinagent-{run_id}.json"'})

    @bp.delete("/research/<run_id>")
    def delete(run_id):
        if service is None:
            return jsonify(error="Research unavailable."), 503
        conversation = scope(request.args.get("conversation_id", "default"))
        service.memory.delete(owner(conversation), run_id)
        return jsonify(status="deleted")

    return bp
