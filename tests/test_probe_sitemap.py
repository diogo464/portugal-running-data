import contextlib
import io
import json
import runpy
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
Probe = runpy.run_path(str(REPO_ROOT / "probe_sitemap.py"))["Probe"]


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.output = Path(self.temporary.name) / "run"
        self.seen = []
        self.routes = {}
        routes = self.routes
        seen = self.seen

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, time.monotonic(), dict(self.headers)))
                status, headers, body = routes.get(self.path, (404, [], b"not found"))
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                if not any(key.lower() == "content-length" for key, _ in headers):
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temporary.cleanup()

    def sitemap(self, paths):
        body = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        body += "".join(f"<url><loc>{self.base}{path}</loc></url>" for path in paths)
        body += "</urlset>"
        self.routes["/sitemap.xml"] = (200, [("Content-Type", "text/xml")], body.encode())

    def run_probe(self, interval=0):
        probe = Probe(self.output, self.base + "/sitemap.xml", interval=interval, timeout=2)
        with contextlib.redirect_stdout(io.StringIO()):
            result = probe.run()
        summary = json.loads((self.output / "summary.json").read_text())
        records = [json.loads(line) for line in (self.output / "requests.jsonl").read_text().splitlines()]
        return result, summary, records

    def test_downloads_every_url_and_preserves_headers_status_and_body(self):
        self.sitemap(["/a", "/b"])
        self.routes["/a"] = (200, [("X-Test", "one"), ("X-Test", "two")], b"<html>A</html>\x00")
        self.routes["/b"] = (200, [], b"B")
        result, summary, records = self.run_probe()
        self.assertEqual(result, 0)
        self.assertEqual(summary["state"], "completed")
        self.assertEqual(summary["requests_attempted"], 3)
        self.assertEqual(summary["successful_responses"], 3)
        self.assertEqual(summary["pages_completed"], 2)
        self.assertEqual([item[0] for item in self.seen], ["/sitemap.xml", "/a", "/b"])
        self.assertIn("Chrome/", self.seen[0][2]["User-Agent"])
        self.assertEqual(self.seen[0][2]["Accept-Encoding"], "identity")
        record = records[1]
        response = (self.output / record["response_file"]).read_bytes()
        self.assertTrue(response.startswith(b"HTTP/1.0 200 OK\r\n"))
        self.assertIn(b"X-Test: one\r\nX-Test: two\r\n", response)
        self.assertEqual(response[record["body_offset"]:], b"<html>A</html>\x00")

    def test_stops_at_first_failed_page_and_records_its_body(self):
        self.sitemap(["/a", "/blocked", "/never"])
        self.routes["/a"] = (200, [], b"ok")
        self.routes["/blocked"] = (403, [("Content-Type", "application/json")], b'{"error":"bot_access_denied"}')
        result, summary, records = self.run_probe()
        self.assertEqual(result, 1)
        self.assertEqual(summary["state"], "failed")
        self.assertEqual(summary["pages_completed"], 1)
        self.assertEqual(summary["successful_responses"], 2)
        self.assertEqual([item[0] for item in self.seen], ["/sitemap.xml", "/a", "/blocked"])
        self.assertEqual(records[-1]["status"], 403)
        response = (self.output / records[-1]["response_file"]).read_bytes()
        self.assertIn(b"403 Forbidden", response)
        self.assertTrue(response.endswith(b'{"error":"bot_access_denied"}'))

    def test_sitemap_failure_stops_without_retry(self):
        self.routes["/sitemap.xml"] = (429, [("Retry-After", "1")], b"rate limited")
        result, summary, records = self.run_probe()
        self.assertEqual(result, 1)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(records[0]["status"], 429)
        self.assertEqual(summary["pages_completed"], 0)

    def test_redirects_are_recorded_and_rate_limited(self):
        self.sitemap(["/redirect"])
        self.routes["/redirect"] = (302, [("Location", "/target")], b"redirect body")
        self.routes["/target"] = (200, [], b"target")
        result, summary, records = self.run_probe(interval=0.1)
        self.assertEqual(result, 0)
        self.assertEqual([record["status"] for record in records], [200, 302, 200])
        self.assertEqual(summary["pages_completed"], 1)
        for earlier, later in zip(self.seen, self.seen[1:]):
            self.assertGreaterEqual(later[1] - earlier[1], 0.08)

    def test_network_error_is_recorded_without_retry(self):
        probe = Probe(self.output, self.base + "/sitemap.xml", interval=0, timeout=2)
        with patch.object(probe.opener, "open", side_effect=TimeoutError("timed out")) as request:
            with contextlib.redirect_stdout(io.StringIO()):
                result = probe.run()
        self.assertEqual(result, 1)
        request.assert_called_once()
        summary = json.loads((self.output / "summary.json").read_text())
        record = json.loads((self.output / "requests.jsonl").read_text())
        self.assertIsNone(record["status"])
        self.assertIn("timed out", record["error"])
        self.assertEqual(summary["state"], "failed")

    def test_truncated_response_stops_and_preserves_partial_body(self):
        self.sitemap(["/truncated", "/never"])
        self.routes["/truncated"] = (200, [("Content-Length", "100")], b"partial")
        result, summary, records = self.run_probe()
        self.assertEqual(result, 1)
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(summary["pages_completed"], 0)
        self.assertIsNotNone(records[-1]["error"])
        response = (self.output / records[-1]["response_file"]).read_bytes()
        self.assertTrue(response.endswith(b"partial"))

    def test_invalid_sitemap_stops(self):
        self.routes["/sitemap.xml"] = (200, [], b"<html>not a sitemap</html>")
        result, summary, records = self.run_probe()
        self.assertEqual(result, 1)
        self.assertEqual(len(self.seen), 1)
        self.assertIn("Expected a URL sitemap", summary["failure"])

    def test_refuses_to_overwrite_existing_output(self):
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            Probe(self.output)


if __name__ == "__main__":
    unittest.main()
