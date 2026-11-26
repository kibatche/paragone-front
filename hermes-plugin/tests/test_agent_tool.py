"""Le tool `paragone` (lectures) contre un faux serveur : URL de l'API, enveloppe, fenêtre de code."""

import importlib.util
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "paragone_plugin_reads",
    ROOT / "__init__.py",
    submodule_search_locations=[str(ROOT)],
)
plugin = importlib.util.module_from_spec(spec)
sys.modules["paragone_plugin_reads"] = plugin
spec.loader.exec_module(plugin)
agent_tool = plugin.agent_tool

SOURCE = {"text": "\n".join(f"ligne {i}" for i in range(1, 201)), "targetLine": 100}


class FakeParagone(BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self):  # noqa: N802
        FakeParagone.seen.append(self.path)
        body = SOURCE if self.path.startswith("/api/source") else {"root": "/p"}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


class AgentTool(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeParagone)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def call(self, **args) -> dict:
        return json.loads(agent_tool.paragone({"port": self.port, **args}))

    def test_a_read_goes_to_the_api_of_the_requested_port(self):
        FakeParagone.seen = []
        out = self.call(op="meta")
        self.assertEqual((out["status"], out["body"]), (200, {"root": "/p"}))
        self.assertEqual(out["port"], self.port)
        self.assertEqual(FakeParagone.seen, ["/api/meta"])

    def test_source_is_cut_to_a_window_around_the_sink(self):
        body = self.call(op="source", id=1, around=3)["body"]
        text = json.dumps(body, ensure_ascii=False)
        self.assertIn("ligne 100", text)
        self.assertNotIn('ligne 1"', text)
        self.assertNotIn("ligne 200", text)

    def test_an_unreachable_server_says_how_to_start_one(self):
        out = json.loads(agent_tool.paragone({"op": "meta", "port": 1}))
        self.assertIn("no paragone instance", out["error"])


if __name__ == "__main__":
    unittest.main()
