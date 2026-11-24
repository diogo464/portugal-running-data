import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
import requests

from http_client import HttpClient, RetryAfterLimitError
from missing_resources import ResourceNotFound, record_invalid_pdf, record_missing


SCRIPT = Path(__file__).resolve().parents[1] / "download-pages.py"
spec = importlib.util.spec_from_file_location("download_pages", SCRIPT)
download = importlib.util.module_from_spec(spec)
spec.loader.exec_module(download)
ORIGIN = "https://www.portugalrunning.com"
SITEMAP = ORIGIN + "/ajde_events-sitemap.xml"
OLD = "2026-11-18T10:00:00+00:00"
NEW = "2026-11-19T10:00:00+00:00"


def sitemap(entries):
    return ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + ''.join(
        f'<url><loc>{url}</loc><lastmod>{lastmod}</lastmod></url>' for url, lastmod in entries
    ) + '</urlset>').encode()


def event_data(slug):
    return {"id": 123, "title": "Race", "slug": slug, "faq": [], "coordinates": "unknown", "image": None, "images": [], "regulations_url": None}


class DownloadPagesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / "events"
        self.root.mkdir()
        self.event = download.Event(ORIGIN + "/eventos/race/", "race", NEW)

    def seed(self, lastmod=OLD):
        target = self.root / "race"
        target.mkdir()
        (target / "page.html").write_text("old page")
        (target / "data.json").write_text(json.dumps(event_data("race")))
        (target / "lastmod").write_text(lastmod)
        return target

    def builder(self, event, directory):
        self.assertFalse((directory / "lastmod").exists())
        (directory / "page.html").write_text("fresh page")
        (directory / "data.json").write_text(json.dumps(event_data(event.slug)))

    def snapshot(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def args(self, **overrides):
        values = {"sitemap": SITEMAP, "events_dir": self.root, "cache_dir": self.base / "cache", "event": None, "dry_run": False, "force": False, "require_complete": False}
        return SimpleNamespace(**(values | overrides))

    def test_sitemap_dates_and_safe_slugs_are_preserved(self):
        entries = [(ORIGIN + "/eventos/race/", NEW), (ORIGIN + "/eventos/other", "2026-11-18")]
        events = download.parse_sitemap(sitemap(entries), SITEMAP)
        self.assertEqual(events, [self.event, download.Event(entries[1][0], "other", entries[1][1])])
        self.assertEqual(download.validate_lastmod("2026-11-18T10:00Z"), "2026-11-18T10:00Z")

    def test_listing_is_ignored_but_missing_lastmod_and_invalid_xml_are_errors(self):
        body = sitemap([(ORIGIN + "/eventos/", OLD), (self.event.url, NEW)])
        self.assertEqual(download.parse_sitemap(body, SITEMAP), [self.event])
        for body in (b"<sitemapindex/>", b"<urlset/>", b"<urlset><url><loc>https://www.portugalrunning.com/eventos/race/</loc></url></urlset>", b"<html/>"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                download.parse_sitemap(body, SITEMAP)

    def test_unsafe_foreign_event_urls_and_bad_dates_are_rejected(self):
        for url in (ORIGIN + "/eventos/../", ORIGIN + "/eventos/%2e%2e/", ORIGIN + "/eventos/a%2fb/", ORIGIN + "/eventos/a/?x=1", ORIGIN + "/eventos/a/#x", "https://other.invalid/eventos/race/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                download.parse_sitemap(sitemap([(url, NEW)]), SITEMAP)
        for value in ("", "yesterday", "2026-02-31", "2026-11-18T25:00:00Z", "2026-11-18T10:00:00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                download.parse_sitemap(sitemap([(self.event.url, value)]), SITEMAP)

    def test_exact_duplicates_process_once_in_source_order_and_preserve_raw_xml(self):
        other = ORIGIN + "/eventos/other/"
        body = sitemap([(self.event.url, NEW), (other, OLD), (self.event.url, NEW)]) + b"\r\n"
        with patch.object(download, "fetch_document", return_value=body), \
                patch.object(download, "build_event", side_effect=lambda event, path, *_: self.builder(event, path)) as build, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
            download.run(self.args(require_complete=True), MagicMock())
        self.assertEqual([call.args[0].slug for call in build.call_args_list], ["race", "other"])
        self.assertIn("exact sitemap entry repeated 2 times", errors.getvalue())
        self.assertEqual((self.root / "race" / "lastmod").read_text(), NEW)
        self.assertEqual((self.root / "sitemap.xml").read_bytes(), body)

    def test_conflicting_variants_preserve_event_and_fail_after_other_updates(self):
        target = self.seed()
        previous = {p.name: p.read_bytes() for p in target.iterdir()}
        for variant in ((self.event.url.rstrip("/"), NEW), (self.event.url, OLD)):
            with self.subTest(variant=variant):
                other = ORIGIN + "/eventos/other/"
                body = sitemap([(self.event.url, NEW), (other, NEW), variant, (self.event.url, NEW)])
                with patch.object(download, "fetch_document", return_value=body), \
                        patch.object(download, "build_event", side_effect=lambda event, path, *_: self.builder(event, path)) as build, \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
                    with self.assertRaisesRegex(ValueError, "1 conflicting sitemap slug"):
                        download.run(self.args(force=True), MagicMock())
                self.assertEqual([call.args[0].slug for call in build.call_args_list], ["other"])
                self.assertEqual((self.root / "other" / "lastmod").read_text(), NEW)
                self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, previous)
                self.assertEqual((self.root / "sitemap.xml").read_bytes(), body)
                self.assertIn(f"{self.event.url} (lastmod {NEW}); {variant[0]} (lastmod {variant[1]})", errors.getvalue())

    def test_conflict_only_slug_in_targeted_dry_run_is_not_unknown_and_writes_nothing(self):
        body = sitemap([(self.event.url, OLD), (self.event.url, NEW)])
        with patch.object(download, "fetch_document", return_value=body), \
                patch.object(download, "is_current") as current, contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaisesRegex(ValueError, "1 conflicting sitemap slug"):
            download.run(self.args(event=["race"], dry_run=True), MagicMock())
        current.assert_not_called()
        self.assertEqual(self.snapshot(), {})

    def test_invalid_lastmod_on_repeated_slug_aborts_before_any_write(self):
        self.seed()
        before = self.snapshot()
        body = sitemap([(self.event.url, OLD), (self.event.url, NEW), (self.event.url, "invalid")])
        with patch.object(download, "fetch_document", return_value=body), self.assertRaisesRegex(ValueError, "lastmod"):
            download.run(self.args(), MagicMock())
        self.assertEqual(self.snapshot(), before)

    def test_unchanged_complete_event_is_skipped_without_rebuilding(self):
        self.seed(NEW)
        before = self.snapshot()
        builder = MagicMock()
        self.assertEqual(download.sync_event(self.event, self.root, builder), "skipped")
        builder.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_changed_lastmod_replaces_the_entire_directory_and_preserves_shared_cache(self):
        target = self.seed()
        (target / "obsolete.file").write_text("stale")
        record_missing(target, "cover", ORIGIN + "/missing.png")
        record_invalid_pdf(target, ORIGIN + "/bad.pdf", "Unreadable PDF")
        (target / "legacy").mkdir()
        (target / "legacy" / "nested").write_text("stale")
        cache = self.base / "cache"
        cache.mkdir(); (cache / "entry.json").write_text("cached")
        orphan = self.root / "not-in-sitemap"
        orphan.mkdir(); (orphan / "keep").write_text("keep")
        self.assertEqual(download.sync_event(self.event, self.root, self.builder), "updated")
        self.assertEqual((target / "lastmod").read_text(), NEW)
        self.assertEqual((target / "page.html").read_text(), "fresh page")
        self.assertEqual({p.name for p in target.iterdir()}, {"page.html", "data.json", "lastmod"})
        self.assertEqual((cache / "entry.json").read_text(), "cached")
        self.assertEqual((orphan / "keep").read_text(), "keep")
        self.assertEqual(list(self.root.glob(".refresh-*")), [])

    def test_missing_stamp_incomplete_outputs_and_force_trigger_refresh(self):
        target = self.seed(NEW)
        for missing in ("lastmod", "data.json", "page.html"):
            (target / missing).unlink()
            self.assertEqual(download.sync_event(self.event, self.root, self.builder), "updated")
        self.assertEqual(download.sync_event(self.event, self.root, self.builder, force=True), "updated")
        data = event_data("race"); del data["faq"]
        (target / "data.json").write_text(json.dumps(data))
        self.assertFalse(download.is_current(target, self.event))
        data = event_data("race"); del data["coordinates"]
        (target / "data.json").write_text(json.dumps(data))
        self.assertFalse(download.is_current(target, self.event))
        data = event_data("race"); data["image"] = ORIGIN + "/cover.webp"
        (target / "data.json").write_text(json.dumps(data))
        self.assertFalse(download.is_current(target, self.event))
        data = event_data("race"); data["regulations_url"] = ORIGIN + "/rules.pdf"
        (target / "data.json").write_text(json.dumps(data))
        self.assertFalse(download.is_current(target, self.event))

    def test_every_stage_failure_preserves_old_directory_and_stamp(self):
        self.seed()
        before = self.snapshot()
        for stage in ("page", "HTML", "coordinates", "images", "regulations"):
            def fail(event, directory):
                (directory / "page.html").write_text("partial new version")
                raise ValueError(stage + " failed")
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                download.sync_event(self.event, self.root, fail)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(list(self.root.glob(".refresh-*")), [])

    def test_failed_new_event_does_not_leave_a_complete_marker_or_directory(self):
        with self.assertRaises(ValueError):
            download.sync_event(self.event, self.root, MagicMock(side_effect=ValueError("failed")))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_publication_failure_rolls_back_old_directory(self):
        self.seed()
        before = self.snapshot()
        rename = Path.rename
        def fail_new(path, target):
            if path.name == "new":
                raise OSError("publish failed")
            return rename(path, target)
        with patch.object(Path, "rename", fail_new), self.assertRaises(OSError):
            download.sync_event(self.event, self.root, self.builder)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.root.glob(".refresh-*")), [])

    def test_rollback_failure_retains_old_backup_for_recovery(self):
        self.seed()
        original = (self.root / "race" / "data.json").read_bytes()
        rename = Path.rename
        def fail_publish_and_restore(path, target):
            if path.name in {"new", "old"}:
                raise OSError("rename failed")
            return rename(path, target)
        with patch.object(Path, "rename", fail_publish_and_restore), contextlib.redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(OSError):
                download.sync_event(self.event, self.root, self.builder)
        backups = list(self.root.glob(".refresh-*/old/data.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertIn("backup retained", errors.getvalue())

    def test_direct_call_with_unsafe_slug_cannot_delete_outside_root(self):
        outside = self.base / "outside"; outside.mkdir()
        important = outside / "keep"; important.write_text("keep")
        for slug in ("../outside", str(outside), ".", ".."):
            event = download.Event(self.event.url, slug, NEW)
            with self.subTest(slug=slug), self.assertRaisesRegex(ValueError, "Unsafe event slug"):
                download.sync_event(event, self.root, self.builder, force=True)
        self.assertEqual(important.read_text(), "keep")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_interruption_before_publication_preserves_old_event(self):
        self.seed()
        before = self.snapshot()
        with self.assertRaises(KeyboardInterrupt):
            download.sync_event(self.event, self.root, MagicMock(side_effect=KeyboardInterrupt))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.root.glob(".refresh-*")), [])

    def test_symlink_event_or_marker_is_never_followed_or_deleted(self):
        outside = self.base / "outside"; outside.mkdir()
        (outside / "important").write_text("keep")
        target = self.root / "race"
        target.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            download.sync_event(self.event, self.root, self.builder)
        self.assertEqual((outside / "important").read_text(), "keep")
        target.unlink(); target.mkdir()
        (target / "lastmod").symlink_to(outside / "important")
        with self.assertRaisesRegex(ValueError, "Symlink lastmod"):
            download.sync_event(self.event, self.root, self.builder)

    def test_concurrent_sync_lock_is_rejected(self):
        with download.event_lock(self.root):
            with self.assertRaisesRegex(ValueError, "already using"):
                with download.event_lock(self.root):
                    pass

    def test_dry_run_writes_nothing_and_unknown_selection_fails(self):
        before = self.snapshot()
        body = sitemap([(self.event.url, NEW)])
        with patch.object(download, "fetch_document", return_value=body), contextlib.redirect_stdout(io.StringIO()):
            download.run(self.args(dry_run=True), MagicMock())
            with self.assertRaisesRegex(ValueError, "not in sitemap"):
                download.run(self.args(event=["not-there"]), MagicMock())
        self.assertEqual(self.snapshot(), before)

    def test_later_invalid_sitemap_entry_is_rejected_before_any_event_is_updated(self):
        self.seed()
        before = self.snapshot()
        body = sitemap([(self.event.url, NEW), (ORIGIN + "/eventos/%2e%2e/", NEW)])
        with patch.object(download, "fetch_document", return_value=body):
            with self.assertRaises(ValueError):
                download.run(self.args(), MagicMock())
        self.assertEqual(self.snapshot(), before)

    def test_shared_geocoder_failure_still_stops_before_later_events(self):
        body = sitemap([(ORIGIN + f"/eventos/{slug}/", NEW) for slug in ("one", "two", "three")])
        seen = []
        def build(event, folder, client, geocoder):
            seen.append(event.slug)
            if event.slug == "two":
                raise download.extractors().coordinates.GeocodingError("quota exhausted")
            self.builder(event, folder)
        with patch.object(download, "fetch_document", return_value=body), patch.object(download, "build_event", side_effect=build), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "two.*quota exhausted"):
                download.run(self.args(), MagicMock())
        self.assertEqual(seen, ["one", "two"])
        self.assertEqual((self.root / "one" / "lastmod").read_text(), NEW)
        self.assertFalse((self.root / "two").exists())
        self.assertFalse((self.root / "three").exists())

    def test_partial_pass_preserves_failed_refreshes_and_next_pass_resumes_only_them(self):
        old = self.seed()
        old_files = {p.name: p.read_bytes() for p in old.iterdir()}
        pages = {slug: f"{ORIGIN}/eventos/{slug}/" for slug in ('before', 'race', 'bad-page', 'after')}
        rules = ORIGIN + '/regulations.pdf'
        listing = sitemap([(url, NEW) for url in pages.values()])
        failing = True

        def respond(url, **kwargs):
            if url == SITEMAP:
                body, mime = listing, 'application/xml'
            elif url == rules:
                if failing:
                    return MagicMock(status_code=503, url=url, headers={})
                body, mime = b'complete rules', 'text/plain'
            else:
                slug = next(slug for slug, page in pages.items() if page == url)
                schema = json.dumps({'@type': 'SportsEvent', 'name': slug, 'startDate': '2026-11-29'})
                link = f'<a href="{rules}">Ver Regulamento</a>' if slug == 'race' else ''
                body = (f'<link rel="canonical" href="{url}"><script type="application/ld+json">{schema}</script>'
                        f'<div class="evo_event_content" id="post-123">{link}</div>').encode()
                if failing and slug == 'bad-page':
                    body = b'not an event'
                mime = 'text/html'
            res = MagicMock(status_code=200, url=url, headers={'Content-Type': mime})
            stream = io.BytesIO(body)
            res.raw.read.side_effect = lambda size, decode_content: stream.read(size)
            return res

        with HttpClient() as client, patch.object(client.session, 'get', side_effect=respond) as get, \
                patch('http_client.time.sleep'), patch.object(tempfile, 'tempdir', str(self.base)), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaisesRegex(ValueError, '2 event refresh\\(es\\) failed'):
                download.run(self.args(), client)  # Fail even without the optional page-404 release gate.
            self.assertIn('Event failed: race: regulations:', err.getvalue())
            self.assertIn('Event failed: bad-page: HTML:', err.getvalue())
            self.assertNotIn('sensitive URL', err.getvalue())
            self.assertIn('Updated 2; skipped 0', out.getvalue())
            self.assertEqual(sum(c.args == (rules,) for c in get.call_args_list), 4)
            self.assertEqual({p.name: p.read_bytes() for p in old.iterdir()}, old_files)
            self.assertFalse((self.root / 'bad-page').exists())
            for slug in ('before', 'after'):
                self.assertEqual((self.root / slug / 'lastmod').read_text(), NEW)
            self.assertEqual(list(self.root.glob('.refresh-*')), [])

            get.reset_mock(); failing = False
            download.run(self.args(require_complete=True), client)
            self.assertEqual([c.args[0] for c in get.call_args_list], [SITEMAP, pages['race'], rules, pages['bad-page']])
            self.assertEqual((old / 'regulations.pdf').read_bytes(), b'complete rules')
            self.assertEqual((old / 'lastmod').read_text(), NEW)

    def test_release_with_asset_connection_failures_retries_unstamped_event_on_next_pass(self):
        target = self.seed()
        cover, extra, rules = [ORIGIN + '/' + s for s in ('cover.png', 'extra.png', 'rules.pdf')]
        schema = json.dumps({'@type': 'SportsEvent', 'name': 'Race', 'startDate': '2026-11-29', 'image': [cover, extra]})
        html = (f'<link rel="canonical" href="{self.event.url}"><script type="application/ld+json">{schema}</script>'
                f'<div class="evo_event_content" id="post-123"><a href="{rules}">Ver Regulamento</a></div>').encode()
        png = io.BytesIO(); Image.new("RGB", (2, 2)).save(png, format="PNG")
        responses = {SITEMAP: (sitemap([(self.event.url, NEW)]), 'application/xml'),
                     self.event.url: (html, 'text/html'), cover: (png.getvalue(), 'image/png'),
                     extra: (png.getvalue(), 'image/png'), rules: (b'complete rules', 'application/pdf')}
        failing = True

        def respond(url, **kwargs):
            if failing and url == cover:
                raise requests.ConnectionError('private detail')
            body, mime = responses[url]
            res = MagicMock(status_code=200, url=url, headers={'Content-Type': mime})
            stream = io.BytesIO(body)
            res.raw.read.side_effect = (iter([b'partial', requests.ReadTimeout('private detail')])
                                        if failing and url == rules else lambda size, decode_content: stream.read(size))
            return res

        with HttpClient() as client, patch.object(client.session, 'get', side_effect=respond) as get, \
                patch('http_client.time.sleep'), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            args = self.args(require_complete=True)
            download.run(args, client)
            self.assertEqual([c.args[0] for c in get.call_args_list], [SITEMAP, self.event.url, *[cover]*4, extra, *[rules]*4])
            self.assertEqual({p.name for p in target.iterdir()}, {'page.html', 'data.json', 'image-001.png'})
            self.assertEqual((target / 'image-001.png').read_bytes(), png.getvalue())
            self.assertEqual((target / 'page.html').read_bytes(), html)
            self.assertFalse(download.is_current(target, self.event))
            for stem in ('cover', 'regulations'):
                self.assertIn(f'Warning: race/{stem}', out.getvalue())
            self.assertIn('1 event(s) with optional assets deferred', out.getvalue())
            self.assertNotIn('private detail', out.getvalue() + err.getvalue())

            failing = False
            download.run(args, client)
            self.assertTrue(download.is_current(target, self.event))
            self.assertEqual((target / 'regulations.pdf').read_bytes(), b'complete rules')
            get.reset_mock()
            download.run(args, client)
            self.assertEqual([c.args[0] for c in get.call_args_list], [SITEMAP])

    def test_event_stages_do_not_downgrade_disk_errors_or_long_retry_after(self):
        for err in (PermissionError('disk unavailable'), RetryAfterLimitError('back off')):
            with self.subTest(err=err), self.assertRaises(type(err)), download.event_stage('regulations'):
                raise err

    def test_full_pipeline_runs_all_stages_through_one_client_then_skips(self):
        self.check_full_pipeline(200)

    def test_full_pipeline_completes_and_stays_current_with_asset_403s(self):
        self.check_full_pipeline(403)

    def test_full_pipeline_completes_and_stays_current_with_asset_404s(self):
        self.check_full_pipeline(404)
        target = self.root / self.event.slug
        path = target / "data.json"
        data = json.loads(path.read_text())
        data["regulations_url"] = ORIGIN + "/new-rules"
        path.write_text(json.dumps(data))
        self.assertFalse(download.is_current(target, self.event))
        data["regulations_url"] = ORIGIN + "/rules"
        data["image"] = ORIGIN + "/new-image.png"
        path.write_text(json.dumps(data))
        self.assertFalse(download.is_current(target, self.event))

    def test_full_pipeline_completes_and_stays_current_with_invalid_pdf(self):
        self.check_full_pipeline(200, invalid_pdf=True)
        target = self.root / self.event.slug
        path = target / "data.json"
        data = json.loads(path.read_text())
        raw = target / "regulations.pdf"
        self.assertEqual(raw.read_bytes(), b"%PDF-1.7\n%%EOF\n")
        raw.unlink()
        record_invalid_pdf(target, data["regulations_url"], "Legacy rejection is not a downloaded file")
        self.assertFalse(download.is_current(target, self.event))
        self.assertEqual(download.sync_event(self.event, self.root, self.builder), "updated")
        self.assertFalse((target / "regulations.invalid-pdf.json").exists())

    def test_unrecognized_or_empty_raw_regulations_count_as_downloaded(self):
        target = self.seed(NEW)
        data = json.loads((target / "data.json").read_text())
        data["regulations_url"] = ORIGIN + "/rules"
        (target / "data.json").write_text(json.dumps(data))
        self.assertFalse(download.is_current(target, self.event))
        (target / "regulations.bin").write_bytes(b"")
        self.assertTrue(download.is_current(target, self.event))

    def check_full_pipeline(self, asset_status, *, invalid_pdf=False):
        image_url, rules_url = ORIGIN + "/image.png", ORIGIN + "/rules"
        schema = {"@type": "SportsEvent", "name": "Race", "startDate": "2026-11-29", "image": image_url}
        html = (f'<link rel="canonical" href="{self.event.url}">'
                f'<script type="application/ld+json">{json.dumps(schema)}</script>'
                f'<div class="evo_event_content" id="post-123"><a href="{rules_url}">Ver Regulamento</a></div>').encode()
        image = io.BytesIO(); Image.new("RGB", (3, 3), "red").save(image, format="PNG")
        bodies = {
            self.event.url: ("text/html", html),
            image_url: ("image/png", image.getvalue()),
            rules_url: ("text/html", b"<html><body><h1>Regulamento</h1><p>Rules</p></body></html>"),
        }
        if invalid_pdf:
            bodies[rules_url] = ("application/pdf", b"%PDF-1.7\n%%EOF\n")
        def response(url, **kwargs):
            mime, body = bodies[url]
            status = 200 if url == self.event.url else asset_status
            if status in (403, 404):
                mime, body = "text/html", b"<html><body>Not found</body></html>"
            result = MagicMock(status_code=status, url=url)
            result.headers = {"Content-Type": mime, "Content-Length": str(len(body))}
            stream = io.BytesIO(body)
            result.raw.read.side_effect = lambda size=None, decode_content=False: stream.read(size)
            return result
        stages = download.extractors()
        geocoder = stages.coordinates.GoogleGeocoder(self.base / "cache")
        with HttpClient() as client, patch.object(client.session, "get", side_effect=response) as get, contextlib.redirect_stdout(io.StringIO()) as output:
            build = lambda entry, folder: download.build_event(entry, folder, client, geocoder)
            self.assertEqual(download.sync_event(self.event, self.root, build), "updated")
            self.assertEqual(download.sync_event(self.event, self.root, build), "skipped")
            self.assertEqual([call.args[0] for call in get.call_args_list], [self.event.url, image_url, rules_url])
        target = self.root / "race"
        self.assertEqual((target / "cover.png").is_file(), asset_status == 200)
        self.assertEqual((target / "regulations.html").is_file(), asset_status == 200 and not invalid_pdf)
        self.assertEqual((target / "regulations.pdf").is_file(), invalid_pdf)
        self.assertFalse((target / "regulations.invalid-pdf.json").exists())
        for stem, url in (("cover", image_url), ("regulations", rules_url)):
            marker = target / f"{stem}.not-found.json"
            self.assertEqual(marker.is_file(), asset_status in (403, 404))
            if marker.is_file():
                self.assertEqual(json.loads(marker.read_text()), {"url": url, "status": asset_status})
                self.assertIn(f"race/{stem} unavailable (HTTP {asset_status})", output.getvalue())
        self.assertEqual(json.loads((target / "data.json").read_text())["coordinates"], "unknown")
        self.assertEqual((target / "lastmod").read_text(), NEW)
        self.assertEqual(geocoder.api_requests, 0)

    def test_failed_fresh_html_is_retained_outside_events_for_debugging(self):
        folder = self.base / "staging"
        folder.mkdir()
        payload = b"<html><body>Fresh source with unsupported content</body></html>"
        factory = download.tempfile.NamedTemporaryFile
        with patch.object(download, "fetch_document", return_value=payload), patch.object(download.extract, "extract_file", side_effect=ValueError("unsupported content")), patch.object(download.tempfile, "NamedTemporaryFile", side_effect=lambda **kwargs: factory(dir=self.base, **kwargs)), contextlib.redirect_stderr(io.StringIO()) as errors:
            with self.assertRaisesRegex(ValueError, "unsupported content"):
                download.build_event(self.event, folder, MagicMock(), MagicMock())
        snapshots = list(self.base.glob("running-failed-*.html"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0].read_bytes(), payload)
        self.assertIn(str(snapshots[0]), errors.getvalue())
        self.assertFalse((self.root / self.event.slug).exists())

    def test_event_page_404_preserves_previous_event_and_does_not_advance_stamp(self):
        self.seed()
        before = self.snapshot()
        self.assertEqual(download.sync_event(self.event, self.root, MagicMock(side_effect=ResourceNotFound())), "not_found")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.root.glob(".refresh-*")), [])

    def test_page_404_does_not_prevent_following_events_from_being_processed(self):
        body = sitemap([(ORIGIN + f"/eventos/{slug}/", NEW) for slug in ("missing", "present")])
        def build(event, folder, client, geocoder):
            if event.slug == "missing":
                raise ResourceNotFound()
            self.builder(event, folder)
        with patch.object(download, "fetch_document", return_value=body), patch.object(download, "build_event", side_effect=build), contextlib.redirect_stdout(io.StringIO()) as output:
            download.run(self.args(), MagicMock())
        self.assertFalse((self.root / "missing").exists())
        self.assertEqual((self.root / "present" / "lastmod").read_text(), NEW)
        self.assertIn("missing pages 1", output.getvalue())
        with patch.object(download, "fetch_document", return_value=body), patch.object(download, "build_event", side_effect=build), contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "Cannot release calendar"):
            download.run(self.args(require_complete=True), MagicMock())
        self.assertEqual((self.root / "present" / "lastmod").read_text(), NEW)

    def test_sitemap_404_is_fatal_and_its_body_is_not_read_or_saved(self):
        response = MagicMock(status=404)
        client = MagicMock()
        client.open.return_value.__enter__.return_value = response
        with self.assertRaises(ResourceNotFound):
            download.run(self.args(), client)
        response.read.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_fetch_rejects_partial_oversized_and_wrong_type_responses(self):
        for status, headers, body in (
            (403, {}, b"denied"), (200, {"Content-Length": "50"}, b"short"),
            (200, {"Content-Type": "application/json"}, b"{}"),
            (200, {"Content-Encoding": "gzip"}, b"gzip"),
            (200, {}, b"too long"), (200, {}, b""),
        ):
            response = MagicMock(status=status, headers=headers)
            response.read.side_effect = io.BytesIO(body).read
            client = MagicMock()
            client.open.return_value.__enter__.return_value = response
            with self.subTest(status=status, headers=headers), self.assertRaises(ValueError):
                download.fetch_document(client, self.event.url, 4, {"text/html"})


if __name__ == "__main__":
    unittest.main()
