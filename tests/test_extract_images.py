import contextlib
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

from PIL import Image


SCRIPT = Path(__file__).resolve().parents[1] / "extract-images.py"
spec = importlib.util.spec_from_file_location("extract_images", SCRIPT)
images = importlib.util.module_from_spec(spec)
spec.loader.exec_module(images)


def image_bytes(format="PNG"):
    output = io.BytesIO()
    Image.new("RGB", (5, 7), "red").save(output, format=format)
    return output.getvalue()


def response_for(body, content_type="image/png", headers=None, status=200):
    response = MagicMock(status=status)
    response.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
    if headers is not None:
        response.headers.update(headers)
    response.read.side_effect = io.BytesIO(body).read
    return response


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def event(self, **data):
        path = self.root / "data.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def download(self, response, stem="cover", url="https://example.com/image.png"):
        with patch.object(images, "urlopen") as open_url:
            open_url.return_value.__enter__.return_value = response
            result = images.download_image(self.root, stem, url)
            open_url.assert_called_once()
            self.assertEqual(open_url.call_args.kwargs["timeout"], 30)
            self.assertEqual(open_url.call_args.args[0].headers["Accept-encoding"], "identity")
        return result

    def test_primary_image_is_cover_and_additional_urls_are_deduplicated(self):
        primary = "https://example.com/cover.webp"
        second = "https://example.com/poster.jpg"
        self.assertEqual(images.image_jobs({"image": primary, "images": [second, primary, second + "#duplicate"]}), [
            ("cover", primary), ("image-001", second),
        ])
        self.assertEqual(images.image_jobs({"images": [second]}), [("cover", second)])
        self.assertEqual(images.image_jobs({"image": primary}), [("cover", primary)])
        self.assertEqual(images.image_jobs({"image": None, "images": []}), [])
        self.assertEqual(images.image_jobs({}), [])

    def test_invalid_metadata_and_urls_raise(self):
        for data in ([], {"images": None}, {"images": "url"}, {"image": ""}, {"image": 42},
                     {"images": [None]}, {"images": ["file:///etc/passwd"]},
                     {"image": "https://name:secret@example.com/x.png"},
                     {"image": "https://example.com:invalid/x.png"},
                     {"image": "https://example.com/a b.png"}, {"image": "https://["}):
            with self.subTest(data=data), self.assertRaises(images.ImageDownloadError):
                images.image_jobs(data)

    def test_uses_real_image_format_instead_of_url_suffix(self):
        for format, extension, content_type in (
            ("PNG", ".png", "image/png"), ("JPEG", ".jpg", "image/jpeg"),
            ("WEBP", ".webp", "image/webp"), ("GIF", ".gif", "image/gif"),
        ):
            with self.subTest(format=format):
                body = image_bytes(format)
                path, created = self.download(response_for(body, content_type), stem="image-001", url="https://example.com/misleading.png")
                self.assertEqual(path.name, "image-001" + extension)
                self.assertTrue(created)
                self.assertEqual(path.read_bytes(), body)
                self.assertEqual(list(self.root.glob(".image-001-*")), [])
                path.unlink()

    def test_existing_file_is_skipped_without_network_or_validation(self):
        existing = self.root / "cover.webp"
        existing.write_bytes(b"Existing file must be left untouched")
        with patch.object(images, "urlopen", side_effect=AssertionError("No network")):
            path, created = images.download_image(self.root, "cover", "https://example.com/new.png")
        self.assertEqual(path, existing)
        self.assertFalse(created)
        self.assertEqual(existing.read_bytes(), b"Existing file must be left untouched")

    def test_conflicting_existing_files_or_directories_raise(self):
        (self.root / "cover.png").write_bytes(b"first")
        (self.root / "cover.jpg").write_bytes(b"second")
        with patch.object(images, "urlopen") as open_url:
            with self.assertRaisesRegex(images.ImageDownloadError, "Multiple existing"):
                images.download_image(self.root, "cover", "https://example.com/image.png")
            open_url.assert_not_called()
        (self.root / "cover.jpg").unlink()
        (self.root / "cover.png").unlink()
        (self.root / "cover.png").mkdir()
        with self.assertRaisesRegex(images.ImageDownloadError, "not a regular file"):
            images.download_image(self.root, "cover", "https://example.com/image.png")

    def test_rerunning_preserves_json_and_downloads_nothing(self):
        primary = "https://example.com/one.png"
        secondary = "https://example.com/two.jpg"
        path = self.event(image=primary, images=[primary, secondary], coordinates={"latitude": 0, "longitude": 0})
        before = path.read_bytes()
        responses = [response_for(image_bytes()), response_for(image_bytes("JPEG"), "image/jpeg")]
        managers = []
        for response in responses:
            manager = MagicMock()
            manager.__enter__.return_value = response
            managers.append(manager)
        with patch.object(images, "urlopen", side_effect=managers) as open_url, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(images.extract_file(path), (2, 0))
            self.assertEqual(images.extract_file(path), (0, 2))
            self.assertEqual(open_url.call_count, 2)
        self.assertTrue((self.root / "cover.png").is_file())
        self.assertTrue((self.root / "image-001.jpg").is_file())
        self.assertEqual(path.read_bytes(), before)

    def test_non_image_payload_empty_and_truncated_responses_leave_no_files(self):
        body = image_bytes()
        responses = [
            response_for(b"<html>Access denied</html>", "text/html"),
            response_for(b""), response_for(body, headers={"Content-Length": str(len(body) + 1)}),
            response_for(body[:20]), response_for(image_bytes("JPEG")[:-12], "image/jpeg"),
        ]
        for response in responses:
            with self.subTest(response=response), self.assertRaises(images.ImageDownloadError):
                self.download(response)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_invalid_status_encoding_length_mime_and_format_are_rejected(self):
        body = image_bytes()
        responses = [
            response_for(body, status=206),
            response_for(body, headers={"Content-Encoding": "gzip"}),
            response_for(body, headers={"Content-Length": "invalid"}),
            response_for(body, content_type="image/jpeg"),
            response_for(image_bytes("BMP"), content_type="image/bmp"),
        ]
        for response in responses:
            with self.subTest(response=response), self.assertRaises(images.ImageDownloadError):
                self.download(response)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_size_limit_applies_even_without_content_length(self):
        for with_length in (True, False):
            response = response_for(image_bytes())
            if not with_length:
                del response.headers["Content-Length"]
            with self.subTest(with_length=with_length), patch.object(images, "MAX_IMAGE_BYTES", 10):
                with self.assertRaises(images.ImageDownloadError):
                    self.download(response)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_or_generic_mime_is_validated_using_image_contents(self):
        for content_type in (None, "application/octet-stream", "image/png; charset=binary"):
            response = response_for(image_bytes(), content_type)
            path, created = self.download(response)
            self.assertTrue(created)
            self.assertEqual(path.name, "cover.png")
            path.unlink()

    def test_http_and_network_errors_are_not_retried_and_leave_no_files(self):
        for error in (HTTPError("https://example.com/image.png", 401, "Unauthorized", {}, None), URLError("unreachable")):
            with self.subTest(error=type(error).__name__):
                with patch.object(images, "urlopen", side_effect=error) as open_url:
                    with self.assertRaises(images.ImageDownloadError):
                        images.download_image(self.root, "cover", "https://example.com/image.png")
                    open_url.assert_called_once()
                self.assertEqual(list(self.root.iterdir()), [])

    def test_404_is_cached_without_creating_a_fake_cover(self):
        response = response_for(b"<html>Not found</html>", "text/html", status=404)
        path, created = self.download(response)
        self.assertIsNone(path)
        self.assertFalse(created)
        marker = self.root / "cover.not-found.json"
        self.assertEqual(json.loads(marker.read_text()), {"url": "https://example.com/image.png", "status": 404})
        self.assertEqual(list(self.root.iterdir()), [marker])
        response.read.assert_not_called()
        with patch.object(images, "urlopen") as open_url:
            self.assertEqual(images.download_image(self.root, "cover", "https://example.com/image.png"), (None, False))
            open_url.assert_not_called()

    def test_changed_url_retries_and_success_clears_404_marker(self):
        self.download(response_for(b"missing", "text/html", status=404))
        path, created = self.download(response_for(image_bytes()), url="https://example.com/replacement.png")
        self.assertTrue(created)
        self.assertEqual(path.name, "cover.png")
        self.assertFalse((self.root / "cover.not-found.json").exists())

    def test_missing_cover_does_not_prevent_additional_image_downloads(self):
        path = self.event(image="https://example.com/missing.png", images=["https://example.com/missing.png", "https://example.com/extra.png"])
        before = path.read_bytes()
        error = HTTPError("https://example.com/missing.png", 403, "Forbidden", {}, None)
        manager = MagicMock()
        manager.__enter__.return_value = response_for(image_bytes())
        with patch.object(images, "urlopen", side_effect=[error, manager]) as open_url, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(images.extract_file(path), (1, 1))
            self.assertEqual(open_url.call_count, 2)
        self.assertTrue((self.root / "cover.not-found.json").is_file())
        self.assertTrue((self.root / "image-001.png").is_file())
        self.assertFalse((self.root / "cover.png").exists())
        self.assertEqual(path.read_bytes(), before)

    def test_a_file_created_during_download_is_not_overwritten(self):
        existing = self.root / "cover.png"
        body = image_bytes()
        def download(url, path):
            path.write_bytes(body)
            existing.write_bytes(b"Created by another process")
            return "image/png"
        with patch.object(images, "download_to_file", side_effect=download):
            path, created = images.download_image(self.root, "cover", "https://example.com/image.png")
        self.assertEqual(path, existing)
        self.assertFalse(created)
        self.assertEqual(existing.read_bytes(), b"Created by another process")
        self.assertEqual(list(self.root.glob(".cover-*")), [])

    def test_publishing_failure_leaves_no_partial_image(self):
        with patch.object(images.os, "link", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.download(response_for(image_bytes()))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cli_stops_on_first_error(self):
        first = self.root / "a-first"
        second = self.root / "b-second"
        first.mkdir(); second.mkdir()
        (first / "data.json").write_text(json.dumps({"image": "invalid"}))
        (second / "data.json").write_text(json.dumps({"image": "https://example.com/image.png"}))
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("a-first/data.json", result.stderr)
        self.assertNotIn("b-second", result.stdout)
        self.assertEqual(list(second.iterdir()), [second / "data.json"])

    def test_cli_skips_existing_images_offline(self):
        self.event(image="https://example.invalid/cover.png")
        (self.root / "cover.webp").write_bytes(b"already exists")
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("downloaded 0; skipped 1 images", result.stdout)


if __name__ == "__main__":
    unittest.main()
