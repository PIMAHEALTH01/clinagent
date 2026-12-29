"""HTTP integration fixtures; no model credentials or registry network."""
import unittest
from unittest.mock import Mock
try:
    from flask import Flask
except ImportError:
    Flask = None

@unittest.skipIf(Flask is None, "Install Flask to run HTTP integration tests")
class HTTPTests(unittest.TestCase):
    def setUp(self):
        from core.evidence.http import research_blueprint
        from core.evidence.memory import ResearchService
        from core.evidence.pipeline import EvidencePipeline
        from test_evidence_pipeline import Registry, Planner, Verifier, record
        self.registry = Registry([record()])
        self.service = ResearchService(EvidencePipeline(self.registry,Planner(),Verifier()))
        self.app = Flask(__name__)
        self.app.secret_key = "test-only"
        self.app.register_blueprint(research_blueprint(self.service))
        self.client = self.app.test_client()

    def tearDown(self):
        self.service.close()

    def test_session_and_conversation_isolation_and_report(self):
        from time import monotonic, sleep
        response = self.client.post("/research/chat",json={"message":"breast cancer trials","conversation_id":"a"})
        self.assertEqual(response.status_code,202)
        rid=response.json["run_id"]
        endpoint=f"/research/{rid}"
        deadline=monotonic()+3
        while monotonic()<deadline:
            result=self.client.get(endpoint+"/status?conversation_id=a").json
            if result["status"]=="complete":
                break
            sleep(.005)
        self.assertEqual(result["status"],"complete")
        report=self.client.post("/research/chat",json={"message":"final result","conversation_id":"a"})
        self.assertIn("NCT00000001",report.json["reply"])
        audit=self.client.get(endpoint+"/audit?conversation_id=a")
        self.assertEqual(audit.status_code,200)
        self.assertIn("NCT00000001",audit.json["source_records"])
        self.assertEqual(self.client.get(endpoint+"/audit?conversation_id=b").status_code,404)
        self.assertEqual(self.app.test_client().get(endpoint+"/audit?conversation_id=a").status_code,404)
        self.assertEqual(self.registry.calls,1)
        self.assertEqual(audit.headers["Cache-Control"],"no-store")

    def test_planner_error_detail_is_returned_by_status_endpoint(self):
        from core.evidence.adapters import ModelCallError
        from core.evidence.http import research_blueprint
        from core.evidence.memory import ResearchService
        from core.evidence.pipeline import EvidencePipeline
        from test_evidence_pipeline import Registry, Verifier
        from time import monotonic, sleep

        class FailingPlanner:
            model = "fixture-plan"

            def complete(self, *_):
                raise ModelCallError("openrouter request failed (HTTP 401).")

        service = ResearchService(
            EvidencePipeline(Registry([]), FailingPlanner(), Verifier()))
        app = Flask(__name__)
        app.secret_key = "test-only"
        app.register_blueprint(research_blueprint(service))
        client = app.test_client()
        try:
            response = client.post(
                "/research/chat",
                json={"message": "test question", "conversation_id": "test"},
            )
            run_id = response.json["run_id"]
            deadline = monotonic() + 3
            status = None
            while monotonic() < deadline:
                status = client.get(
                    f"/research/{run_id}/status?conversation_id=test").json
                if status["status"] == "failed":
                    break
                sleep(.005)
            self.assertEqual(status["status"], "failed")
            self.assertIn("HTTP 401", status["error"])
        finally:
            service.close()
