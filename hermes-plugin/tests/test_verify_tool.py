"""Le tool `paragone_verify` contre un faux serveur paragone : corps envoyé, refus rendus, forme compacte."""

import importlib.util
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "paragone_plugin", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
plugin = importlib.util.module_from_spec(spec)
sys.modules["paragone_plugin"] = plugin
spec.loader.exec_module(plugin)
verify_tool = plugin.verify_tool

JOB = {"id": "job_x", "kind": "verify", "state": "running", "campaign_id": 4}


def run(index: int, status: str, verdict: str | None) -> dict:
    return {
        "id": index,
        "lead_id": index + 100,
        "status": status,
        "verdict": verdict,
        "reason": "x" * 500 if verdict else None,
        "tools": ["set_verdict"] * 5,
    }


CAMPAIGN = {
    "id": 4,
    "origin": "tool",
    "preset": None,
    "created_at": 1,
    "filter": {},
    "runs": [run(i, "done", "DISMISSED") for i in range(40)] + [run(40, "error", None)],
}


class FakeParagone(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, dict | None]] = []
    refusal: str | None = None

    def _reply(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict | None:
        size = int(self.headers.get("content-length", 0))
        return json.loads(self.rfile.read(size)) if size else None

    def do_POST(self):  # noqa: N802
        FakeParagone.seen.append(("POST", self.path, self._body()))
        if FakeParagone.refusal:
            return self._reply(400, {"error": FakeParagone.refusal})
        self._reply(202, JOB)

    def do_GET(self):  # noqa: N802
        FakeParagone.seen.append(("GET", self.path, None))
        if self.path == "/api/jobs":
            return self._reply(200, {"current": JOB, "last": None})
        self._reply(200, CAMPAIGN)

    def log_message(self, *_args):
        pass


class VerifyTool(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeParagone)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeParagone.seen = []
        FakeParagone.refusal = None

    def call(self, **args) -> dict:
        return json.loads(verify_tool.paragone_verify({"port": self.port, **args}))

    def test_start_sends_the_limit_and_the_tool_origin(self):
        out = self.call(op="start", options={"limit": 3, "jobs": 2, "incomplete": True})
        self.assertEqual(out["job"]["campaign_id"], 4)
        self.assertEqual(
            FakeParagone.seen,
            [
                (
                    "POST",
                    "/api/verify",
                    {"limit": 3, "jobs": 2, "incomplete": True, "origin": "tool"},
                )
            ],
        )

    def test_start_without_limit_is_refused_before_any_request(self):
        for options in ({}, {"jobs": 2}, {"limit": 0}, {"limit": True}, {"limit": "3"}):
            self.assertIn(
                "options.limit", self.call(op="start", options=options)["error"]
            )
        self.assertEqual(FakeParagone.seen, [])

    def test_start_refuses_an_unknown_option_and_never_sends_an_origin_of_its_own(self):
        out = self.call(op="start", options={"limit": 1, "origin": "ui"})
        self.assertIn("origin", out["error"])
        self.assertEqual(FakeParagone.seen, [])

    def test_a_paragone_refusal_is_returned_as_it_comes(self):
        FakeParagone.refusal = (
            "agents non configurés : section `agents` de paragone_config.json"
        )
        out = self.call(op="start", options={"limit": 1})
        self.assertIn("400", out["error"])
        self.assertIn("agents non configurés", out["error"])

    def test_status_without_campaign_reads_the_jobs(self):
        self.assertEqual(self.call(op="status")["current"]["id"], "job_x")
        self.assertEqual(FakeParagone.seen, [("GET", "/api/jobs", None)])

    def test_status_of_a_campaign_is_compact_and_capped(self):
        out = self.call(op="status", campaign=4)
        self.assertEqual(out["runs_total"], 41)
        self.assertEqual(out["by_status"], {"done": 40, "error": 1})
        self.assertEqual(out["by_verdict"], {"DISMISSED": 40})
        self.assertEqual(out["runs_shown"], verify_tool.MAX_ROWS)
        self.assertEqual(out["runs"][-1]["id"], 40)
        self.assertTrue(
            all(len(row["reason"]) <= verify_tool.REASON_CHARS for row in out["runs"])
        )
        self.assertNotIn("tools", out["runs"][0])

    def test_stop_interrupts_the_campaign(self):
        self.assertEqual(self.call(op="stop")["job"]["id"], "job_x")
        self.assertEqual(FakeParagone.seen, [("POST", "/api/jobs/stop", None)])

    def test_unknown_op_and_unreachable_server_answer_with_an_error(self):
        self.assertIn("admitted_ops", self.call(op="restart"))
        unreachable = json.loads(
            verify_tool.paragone_verify({"op": "status", "port": 1})
        )
        self.assertIn("injoignable", unreachable["error"])


if __name__ == "__main__":
    unittest.main()
