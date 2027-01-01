"""Live HTTP smoke test for a literal condition lookup."""
import argparse
import http.cookiejar
import json
import time
from urllib.request import Request, build_opener, HTTPCookieProcessor
from uuid import uuid4


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:5050")
    parser.add_argument("--timeout", type=float, default=45)
    args = parser.parse_args()
    base = args.base.rstrip("/")
    opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
    conversation = "smoke-" + uuid4().hex

    def request(path, body=None):
        req = Request(base + path,
                      data=json.dumps(body).encode(
                      ) if body is not None else None,
                      headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=10) as response:
            return response.status, response.read()

    def obj(path, body=None):
        status, data = request(path, body)
        return status, json.loads(data)

    status, page = request("/")
    assert status == 200 and b"chatroom.js" in page, "Frontend did not load"
    status, chat_js = request("/js/components/chatroom.js")
    assert status == 200 and b"state.preview" in chat_js
    print("Frontend and chat script served (HTTP 200).", flush=True)

    started = time.perf_counter()
    status, queued = obj("/research/chat", {
        "message": "Find clinical trials for acanthamoeba keratitis.",
        "conversation_id": conversation,
    })
    assert status == 202 and queued.get("run_id"), queued
    print(
        f"Research accepted in {time.perf_counter() - started:.3f}s.", flush=True)
    run_id = queued["run_id"]
    snapshot = {}
    while time.perf_counter() - started < args.timeout:
        _, snapshot = obj(
            f"/research/{run_id}/status?conversation_id={conversation}")
        if snapshot["status"] in ("complete", "partial", "failed", "needs_clarification"):
            break
        time.sleep(.15)
    elapsed = time.perf_counter() - started
    assert snapshot.get("status") in ("complete", "partial"), snapshot
    assert snapshot["counts"]["record_supported"] > 0, snapshot
    assert "NCT" in snapshot.get(
        "preview", ""), "No immediately visible trial preview"
    print(
        f"Terminal status {snapshot['status']} in {elapsed:.3f}s: {snapshot['counts']}", flush=True)
    print(snapshot["preview"], flush=True)

    _, report = obj(
        "/research/chat", {"message": "final result", "conversation_id": conversation})
    _, link = obj("/research/chat",
                  {"message": "show audit", "conversation_id": conversation})
    status, audit = obj(link["audit_url"])
    assert status == 200 and audit["run_id"] == run_id
    assert report["reply"] == audit["report_markdown"]
    assert audit["planning_method"] == "literal_condition"
    assert audit["metrics"]["provider_requests"] == 0 and not audit["model_calls"]
    assert len(audit["source_records"]) == sum(audit["counts"].values())
    print("Audit:", json.dumps(audit["metrics"], sort_keys=True), flush=True)
    print(
        f"Saved report and {len(audit['source_records'])} full records verified.", flush=True)
    print("LIVE END-TO-END PASS", flush=True)


if __name__ == "__main__":
    main()
