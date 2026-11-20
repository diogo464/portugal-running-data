import contextlib
from http.client import IncompleteRead
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from pypdf import PdfWriter

from missing_resources import record_invalid_pdf


SCRIPT = Path(__file__).resolve().parents[1] / "extract-regulations.py"
spec = importlib.util.spec_from_file_location("extract_regulations", SCRIPT)
regulations = importlib.util.module_from_spec(spec)
spec.loader.exec_module(regulations)
URL = "https://example.com/rules"
HTML = b"<!doctype html><html><head><title>Regulamento</title></head><body><h1>Regulamento</h1><p>Race rules.</p></body></html>"


def pdf_bytes(password=None, pages=1):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    if password is not None:
        writer.encrypt(password)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def response_for(body, content_type="application/pdf", status=200, headers=None, url=URL):
    response = MagicMock(status=status)
    response.headers = {"Content-Length": str(len(body))}
    if content_type is not None:
        response.headers["Content-Type"] = content_type
    if headers:
        response.headers.update(headers)
    response.geturl.return_value = url
    response.read.side_effect = io.BytesIO(body).read
    return response


class RegulationsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def event(self, **data):
        path = self.root / "data.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def download(self, response, url=URL):
        with patch.object(regulations, "urlopen") as open_url:
            open_url.return_value.__enter__.return_value = response
            result = regulations.download_regulations(self.root, url)
            open_url.assert_called_once()
            request = open_url.call_args.args[0]
            self.assertEqual(request.full_url, url)
            self.assertEqual(request.headers["Accept-encoding"], "identity")
            self.assertEqual(open_url.call_args.kwargs["timeout"], 30)
            return result

    def test_missing_links_skip_without_requests_or_changes(self):
        for data in ({}, {"regulations_url": None}):
            path = self.event(**data)
            original = path.read_bytes()
            with patch.object(regulations, "urlopen") as open_url, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(regulations.extract_file(path), "missing")
                open_url.assert_not_called()
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(self.root.iterdir()), [path])

    def test_invalid_metadata_is_not_treated_as_absence(self):
        for data in ([], {"regulations_url": ""}, {"regulations_url": 0}, {"regulations_url": []},
                     {"regulations_url": "https://example.com/a b"}, {"regulations_url": "https://example.com/\x00"},
                     {"regulations_url": "/rules.pdf"}, {"regulations_url": "ftp://example.com/rules.pdf"},
                     {"regulations_url": "https://user:password@example.com/rules.pdf"},
                     {"regulations_url": "https://example.com:invalid/rules.pdf"},
                     {"regulations_url": "https://["}):
            with self.subTest(data=data), self.assertRaises(regulations.RegulationsDownloadError):
                regulations.extract_regulations_url(data)
        self.assertEqual(regulations.extract_regulations_url({"regulations_url": URL + "#rules"}), URL)

    def test_pdf_download_from_extensionless_endpoint(self):
        body = pdf_bytes()
        path, created = self.download(response_for(body))
        self.assertTrue(created)
        self.assertEqual(path.name, "regulations.pdf")
        self.assertEqual(path.read_bytes(), body)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_html_snapshot_preserves_bytes_and_does_not_follow_embedded_links(self):
        body = HTML.replace(b"Race rules.", b"<a href=\"/real-rules.pdf\">Regulamento PDF</a>")
        path, created = self.download(response_for(body, "text/html; charset=utf-8"))
        self.assertTrue(created)
        self.assertEqual(path.name, "regulations.html")
        self.assertEqual(path.read_bytes(), body)

    def test_existing_file_of_any_format_skips_network(self):
        for extension in (".pdf", ".html", ".bin"):
            path = self.root / ("regulations" + extension)
            path.write_bytes(b"Existing bytes are not revalidated or replaced")
            with patch.object(regulations, "urlopen") as open_url:
                actual, created = regulations.download_regulations(self.root, URL)
                open_url.assert_not_called()
            self.assertEqual(actual, path)
            self.assertFalse(created)
            self.assertEqual(path.read_bytes(), b"Existing bytes are not revalidated or replaced")
            path.unlink()

    def test_conflicting_files_or_directory_raise_without_network(self):
        for extension in (".pdf", ".html"):
            (self.root / ("regulations" + extension)).touch()
        with patch.object(regulations, "urlopen") as open_url:
            with self.assertRaisesRegex(regulations.RegulationsDownloadError, "Multiple existing"):
                regulations.download_regulations(self.root, URL)
            open_url.assert_not_called()
        for path in self.root.iterdir():
            path.unlink()
        (self.root / "regulations.pdf").mkdir()
        with self.assertRaisesRegex(regulations.RegulationsDownloadError, "not a regular file"):
            regulations.download_regulations(self.root, URL)

    def test_repeated_processing_preserves_event_json_and_skips_download(self):
        path = self.event(regulations_url=URL, coordinates={"latitude": 38.7, "longitude": -9.1}, title="São Silvestre")
        original = path.read_bytes()
        with patch.object(regulations, "urlopen") as open_url, contextlib.redirect_stdout(io.StringIO()):
            open_url.return_value.__enter__.return_value = response_for(pdf_bytes())
            self.assertEqual(regulations.extract_file(path), "downloaded")
            self.assertEqual(regulations.extract_file(path), "skipped")
            open_url.assert_called_once()
        self.assertEqual(path.read_bytes(), original)

    def test_pdf_links_returning_html_are_archived_as_html(self):
        for url, final_url in ((URL + ".pdf", URL), (URL, URL + ".pdf")):
            with self.subTest(url=url, final_url=final_url):
                path, created = self.download(response_for(HTML, "text/html", url=final_url), url=url)
                self.assertTrue(created)
                self.assertEqual(path.suffix, ".html")
                self.assertEqual(path.read_bytes(), HTML)
                path.unlink()

    def test_empty_complete_responses_are_preserved(self):
        for length_present in (True, False):
            response = response_for(b"")
            if not length_present:
                del response.headers["Content-Length"]
            path, created = self.download(response)
            self.assertTrue(created)
            self.assertEqual(path.read_bytes(), b"")
            path.unlink()

    def test_incomplete_http_transfers_still_fail_without_markers(self):
        body = pdf_bytes()
        with self.assertRaises(regulations.RegulationsDownloadError):
            self.download(response_for(body, headers={"Content-Length": str(len(body) + 100)}))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_bad_pageless_or_encrypted_pdfs_are_preserved_without_repair(self):
        body = pdf_bytes()
        for payload in (
            body[:-10], b"%PDF-1.7\n%%EOF\n", pdf_bytes(pages=0),
            body.replace(b"/Root", b"/R00t"), pdf_bytes(password="secret"),
            pdf_bytes(password=""), b"broken PDF without a header",
        ):
            with self.subTest(payload=payload[:20]):
                path, created = self.download(response_for(payload))
                self.assertTrue(created)
                self.assertEqual(path.name, "regulations.pdf")
                self.assertEqual(path.read_bytes(), payload)
                self.assertEqual(list(self.root.iterdir()), [path])
                path.unlink()

    def test_repeated_bad_pdf_processing_preserves_json_and_skips_requests(self):
        path = self.event(regulations_url=URL, coordinates="unknown", title="Keep")
        original = path.read_bytes()
        payload = b"%PDF-1.7\n%%EOF\n"
        with patch.object(regulations, "urlopen") as open_url, contextlib.redirect_stdout(io.StringIO()):
            open_url.return_value.__enter__.return_value = response_for(payload)
            self.assertEqual(regulations.extract_file(path), "downloaded")
            self.assertEqual(regulations.extract_file(path), "skipped")
            open_url.assert_called_once()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual((self.root / "regulations.pdf").read_bytes(), payload)
        self.assertFalse((self.root / "regulations.invalid-pdf.json").exists())

    def test_old_pdf_rejection_does_not_skip_download_and_is_cleared(self):
        for marker_url in (URL, URL + "-old"):
            with self.subTest(marker_url=marker_url):
                record_invalid_pdf(self.root, marker_url, "Previously rejected")
                payload = b"%PDF-1.7\nstill broken\n"
                path, created = self.download(response_for(payload))
                self.assertTrue(created)
                self.assertEqual(path.read_bytes(), payload)
                self.assertFalse((self.root / "regulations.invalid-pdf.json").exists())
                path.unlink()

    def test_old_pdf_rejection_is_replaced_by_a_real_404(self):
        record_invalid_pdf(self.root, URL, "Previously rejected")
        self.assertEqual(self.download(response_for(b"missing", "text/html", status=404)), (None, False))
        self.assertFalse((self.root / "regulations.invalid-pdf.json").exists())
        self.assertTrue((self.root / "regulations.not-found.json").exists())

    def test_file_read_io_errors_remain_fatal(self):
        original_open = Path.open
        def open_file(path, mode="r", *args, **kwargs):
            if path.name == "download" and mode == "rb":
                raise OSError("disk read failed")
            return original_open(path, mode, *args, **kwargs)
        with patch.object(Path, "open", open_file):
            with self.assertRaisesRegex(OSError, "disk read failed"):
                self.download(response_for(pdf_bytes()))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_mismatched_mime_and_unknown_payloads_are_preserved(self):
        for payload, mime, extension in (
            (pdf_bytes(), "text/html", ".pdf"), (HTML, "application/pdf", ".html"),
            (b'{"error":"denied"}', "application/json", ".bin"),
            (b"unknown bytes", None, ".bin"),
        ):
            with self.subTest(mime=mime, extension=extension):
                path, created = self.download(response_for(payload, mime))
                self.assertTrue(created)
                self.assertEqual(path.suffix, extension)
                self.assertEqual(path.read_bytes(), payload)
                path.unlink()

    def test_bad_status_encoding_or_length_fails(self):
        body = pdf_bytes()
        for response in (
            response_for(body, status=206), response_for(body, headers={"Content-Length": "invalid"}),
            response_for(body, headers={"Content-Encoding": "gzip"}),
        ):
            with self.subTest(response=response), self.assertRaises(regulations.RegulationsDownloadError):
                self.download(response)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_or_generic_type_is_detected_from_valid_content(self):
        for body, extension in ((pdf_bytes(), ".pdf"), (HTML, ".html")):
            for content_type in (None, "application/octet-stream"):
                with self.subTest(extension=extension, content_type=content_type):
                    path, created = self.download(response_for(body, content_type))
                    self.assertTrue(created)
                    self.assertEqual(path.suffix, extension)
                    path.unlink()

    def test_unreadable_error_login_and_partial_html_are_preserved_as_is(self):
        bodies = [
            b"<html><body><h1>403 Forbidden</h1></body></html>",
            b"<html><head><title>Just a moment...</title></head><body>Checking browser</body></html>",
            b"<html><head><title>Sign in - Google</title></head><body>Login required</body></html>",
            b"<html><body><script>renderRules()</script></body></html>",
            b"<p>Not a complete document</p>",
        ]
        for body in bodies:
            with self.subTest(body=body):
                path, created = self.download(response_for(body, "text/html"))
                self.assertTrue(created)
                self.assertEqual(path.name, "regulations.html")
                self.assertEqual(path.read_bytes(), body)
                path.unlink()

    def test_size_cap_also_applies_without_content_length(self):
        for length_present in (True, False):
            response = response_for(pdf_bytes())
            if not length_present:
                del response.headers["Content-Length"]
            with patch.object(regulations, "MAX_DOCUMENT_BYTES", 20):
                with self.assertRaises(regulations.RegulationsDownloadError):
                    self.download(response)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_http_failures_and_timeouts_are_not_retried(self):
        for error in (HTTPError(URL, 401, "Unauthorized", {}, None), URLError("unreachable"), TimeoutError()):
            with self.subTest(error=type(error).__name__), patch.object(regulations, "urlopen") as open_url:
                open_url.side_effect = error
                with self.assertRaises(regulations.RegulationsDownloadError):
                    regulations.download_regulations(self.root, URL)
                open_url.assert_called_once()
            self.assertEqual(list(self.root.iterdir()), [])

    def test_404_is_recorded_and_skipped_without_saving_an_error_page(self):
        path, created = self.download(response_for(b"<html>Not found</html>", "text/html", status=404))
        self.assertIsNone(path)
        self.assertFalse(created)
        marker = self.root / "regulations.not-found.json"
        self.assertEqual(json.loads(marker.read_text()), {"url": URL, "status": 404})
        self.assertEqual(list(self.root.iterdir()), [marker])
        with patch.object(regulations, "urlopen") as open_url:
            self.assertEqual(regulations.download_regulations(self.root, URL), (None, False))
            open_url.assert_not_called()
        data_path = self.event(regulations_url=URL)
        before = data_path.read_bytes()
        with patch.object(regulations, "urlopen") as open_url, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(regulations.extract_file(data_path), "not_found")
            open_url.assert_not_called()
        self.assertEqual(data_path.read_bytes(), before)

    def test_changed_url_retries_and_success_removes_old_404_marker(self):
        self.download(response_for(b"missing", "text/html", status=404))
        new_url = URL + "-new"
        path, created = self.download(response_for(pdf_bytes(), url=new_url), url=new_url)
        self.assertTrue(created)
        self.assertEqual(path.name, "regulations.pdf")
        self.assertFalse((self.root / "regulations.not-found.json").exists())

    def test_urllib_403_is_nonfatal_and_logged_as_forbidden_not_not_found(self):
        data = self.event(regulations_url=URL)
        with patch.object(regulations, "urlopen", side_effect=HTTPError(URL, 403, "Forbidden", {}, None)), contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(regulations.extract_file(data), "forbidden")
        self.assertIn("HTTP 403", log.getvalue())
        self.assertEqual(json.loads((self.root / "regulations.not-found.json").read_text()), {"url": URL, "status": 403})

    def test_urllib_404_is_also_nonfatal(self):
        error = HTTPError(URL, 404, "Not found", {}, None)
        with patch.object(regulations, "urlopen", side_effect=error) as open_url:
            self.assertEqual(regulations.download_regulations(self.root, URL), (None, False))
            open_url.assert_called_once()
        self.assertTrue((self.root / "regulations.not-found.json").is_file())

    def test_connection_failure_after_partial_read_leaves_no_files(self):
        response = response_for(pdf_bytes())
        response.read.side_effect = [b"%PDF-1.7\n", IncompleteRead(b"partial", 100)]
        with self.assertRaises(regulations.RegulationsDownloadError):
            self.download(response)
        self.assertEqual(list(self.root.iterdir()), [])


    def test_file_created_during_download_is_not_replaced(self):
        existing = self.root / "regulations.html"
        def download(url, path):
            path.write_bytes(pdf_bytes())
            existing.write_bytes(b"Created by another process")
            return "application/pdf", URL
        with patch.object(regulations, "download_to_file", side_effect=download):
            path, created = regulations.download_regulations(self.root, URL)
        self.assertFalse(created)
        self.assertEqual(path, existing)
        self.assertEqual(existing.read_bytes(), b"Created by another process")
        self.assertEqual(list(self.root.iterdir()), [existing])

    def test_publication_failure_leaves_no_temporary_or_partial_files(self):
        with patch.object(regulations.os, "link", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.download(response_for(pdf_bytes()))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_invalid_json_constants_raise(self):
        path = self.root / "data.json"
        path.write_text('{"regulations_url": null, "other": NaN}')
        with self.assertRaisesRegex(regulations.RegulationsDownloadError, "Invalid JSON constant"):
            regulations.extract_file(path)

    def test_cli_preserves_completed_work_and_stops_on_first_error(self):
        for name, data in (("a-valid", {}), ("b-invalid", {"regulations_url": "invalid"}), ("c-not-processed", {})):
            folder = self.root / name
            folder.mkdir()
            (folder / "data.json").write_text(json.dumps(data))
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("a-valid/data.json", result.stdout)
        self.assertIn("b-invalid/data.json", result.stderr)
        self.assertNotIn("c-not-processed", result.stdout)

    def test_cli_continues_after_an_invalid_pdf(self):
        for name in ("a-bad", "b-good"):
            folder = self.root / name
            folder.mkdir()
            (folder / "data.json").write_text(json.dumps({"regulations_url": URL + "/" + name}))
        with patch.object(sys, "argv", [str(SCRIPT), str(self.root)]), patch.object(regulations, "urlopen") as open_url, contextlib.redirect_stdout(io.StringIO()) as output:
            managers = []
            for response in (response_for(pdf_bytes(pages=0)), response_for(pdf_bytes())):
                manager = MagicMock()
                manager.__enter__.return_value = response
                managers.append(manager)
            open_url.side_effect = managers
            self.assertEqual(regulations.main(), 0)
            self.assertEqual(open_url.call_count, 2)
        self.assertTrue((self.root / "a-bad" / "regulations.pdf").exists())
        self.assertFalse((self.root / "a-bad" / "regulations.invalid-pdf.json").exists())
        self.assertTrue((self.root / "b-good" / "regulations.pdf").exists())
        self.assertIn("downloaded 2", output.getvalue())

    def test_cli_skips_existing_file_offline(self):
        path = self.event(regulations_url="https://example.invalid/rules.pdf")
        (self.root / "regulations.pdf").write_bytes(b"Existing file")
        original = path.read_bytes()
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("downloaded 0; skipped 1; no regulations URL 0", result.stdout)
        self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
