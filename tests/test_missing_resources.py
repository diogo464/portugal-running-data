import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from missing_resources import (
    clear_invalid_pdf, clear_missing, invalid_pdf_reason, known_missing,
    marker_path, record_invalid_pdf, record_missing,
)


class MissingResourceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.url = "https://example.com/missing.png"

    def test_marker_is_url_specific_and_can_be_cleared(self):
        self.assertFalse(known_missing(self.root, "cover", self.url))
        record_missing(self.root, "cover", self.url)
        self.assertTrue(known_missing(self.root, "cover", self.url))
        self.assertFalse(known_missing(self.root, "cover", self.url + "?version=2"))
        record_missing(self.root, "cover", self.url + "?version=2")
        self.assertFalse(known_missing(self.root, "cover", self.url))
        self.assertTrue(known_missing(self.root, "cover", self.url + "?version=2"))
        clear_missing(self.root, "cover")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_pdf_rejection_is_url_specific_and_can_be_cleared(self):
        self.assertIsNone(invalid_pdf_reason(self.root, self.url))
        record_invalid_pdf(self.root, self.url, "PDF parser warning: repaired object")
        self.assertEqual(invalid_pdf_reason(self.root, self.url), "PDF parser warning: repaired object")
        self.assertIsNone(invalid_pdf_reason(self.root, self.url + "?version=2"))
        clear_invalid_pdf(self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_invalid_pdf_markers_are_not_silently_accepted(self):
        path = marker_path(self.root, "regulations", "invalid-pdf")
        for entry in ([], {}, {"url": self.url, "reason": ""}, {"url": self.url, "reason": None},
                      {"url": self.url, "reason": "bad", "status": 404}, {"url": None, "reason": "bad"}):
            path.write_text(json.dumps(entry))
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                invalid_pdf_reason(self.root, self.url)
        path.unlink()
        target = self.root / "keep"
        target.write_text("unchanged")
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            record_invalid_pdf(self.root, self.url, "bad")
        self.assertEqual(target.read_text(), "unchanged")

    def test_failed_pdf_marker_write_preserves_old_marker(self):
        record_invalid_pdf(self.root, self.url, "original reason")
        marker = marker_path(self.root, "regulations", "invalid-pdf")
        original = marker.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                record_invalid_pdf(self.root, self.url + "?version=2", "new reason")
        self.assertEqual(marker.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [marker])

    def test_invalid_markers_fail_instead_of_suppressing_requests(self):
        path = marker_path(self.root, "cover")
        for data in ([], {}, {"url": self.url, "status": 403}, {"url": None, "status": 404},
                     {"url": self.url, "status": True}, {"url": self.url, "status": 404, "extra": 1}):
            path.write_text(json.dumps(data))
            with self.subTest(data=data), self.assertRaises(ValueError):
                known_missing(self.root, "cover", self.url)
        path.write_text("{broken")
        with self.assertRaises(ValueError):
            known_missing(self.root, "cover", self.url)

    def test_symlinks_and_unsafe_names_are_rejected(self):
        for stem in ("../cover", "/cover", ".", ".."):
            with self.subTest(stem=stem), self.assertRaises(ValueError):
                record_missing(self.root, stem, self.url)
        target = self.root / "unrelated"
        target.write_text("keep")
        (self.root / "cover.not-found.json").symlink_to(target)
        with self.assertRaises(ValueError):
            record_missing(self.root, "cover", self.url)
        self.assertEqual(target.read_text(), "keep")

    def test_failed_marker_write_preserves_previous_state_and_cleans_temporary_file(self):
        record_missing(self.root, "cover", self.url)
        marker = marker_path(self.root, "cover")
        previous = marker.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                record_missing(self.root, "cover", self.url + "?version=2")
        self.assertEqual(marker.read_bytes(), previous)
        self.assertEqual(list(self.root.iterdir()), [marker])


if __name__ == "__main__":
    unittest.main()
