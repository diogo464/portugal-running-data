#!/usr/bin/env python3
"""Sync sitemap events: refresh changed lastmod values and run every extraction stage."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime
import fcntl
from functools import lru_cache
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
from types import SimpleNamespace
from typing import NamedTuple
from urllib.parse import unquote, urlsplit
from urllib.request import Request
import xml.etree.ElementTree as ET

import extract
from http_client import (HttpClient, PROXY_ENV, RetryAfterLimitError, TransportError, check_download_status,
                         retry_transfer, retry_transient_downloads, use_client, validate_url)
from missing_resources import ResourceNotFound, known_missing


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SITEMAP = "https://www.portugalrunning.com/ajde_events-sitemap.xml"
MAX_SITEMAP_BYTES = 20 * 1024 * 1024
MAX_PAGE_BYTES = 10 * 1024 * 1024


class Event(NamedTuple):
    url: str
    slug: str
    lastmod: str


def validate_lastmod(value: str) -> str:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        date.fromisoformat(value)
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})", value):
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError(f"Invalid sitemap lastmod: {value!r}")
    return value


def required_element(element, name):
    matches = element.findall("{*}" + name)
    if len(matches) != 1 or len(matches[0]) or not (matches[0].text or "").strip():
        raise ValueError(f"Sitemap URL requires one nonempty {name} element")
    return matches[0].text.strip()


def parse_sitemap(body: bytes, source_url: str) -> list[Event]:
    """Validate event entries in source order, without discarding duplicate evidence."""
    root = ET.fromstring(body)
    if root.tag.rsplit("}", 1)[-1] != "urlset":
        raise ValueError("Expected a URL sitemap (urlset), not a sitemap index or HTML")
    origin = urlsplit(validate_url(source_url))
    events = []
    for element in root.findall("{*}url"):
        url = required_element(element, "loc")
        validate_url(url)
        parts = urlsplit(url)
        if (parts.scheme, parts.hostname, parts.port) != (origin.scheme, origin.hostname, origin.port):
            raise ValueError(f"Event URL is outside the sitemap origin: {url}")
        if parts.query or parts.fragment:
            raise ValueError(f"Event URL must not contain query parameters or fragments: {url}")
        if parts.path in {"/eventos", "/eventos/"}:
            continue  # Known non-event listing, also ignored by the old scraper.
        match = re.fullmatch(r"/eventos/([^/]+)/?", parts.path)
        slug = unquote(match[1]) if match else ""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", slug):
            raise ValueError(f"Unsafe or unsupported event URL: {url}")
        lastmod = validate_lastmod(required_element(element, "lastmod"))
        events.append(Event(url, slug, lastmod))
    if not events:
        raise ValueError("Sitemap contains no events")
    return events


def resolve_sitemap_entries(entries: list[Event]) -> tuple[list[Event], int]:
    """Collapse only exact repeats; never choose a version for an ambiguous directory."""
    variants: dict[str, list[Event]] = {}
    for event, count in Counter(entries).items():  # First occurrence order.
        variants.setdefault(event.slug, []).append(event)
        if count > 1:
            print(f"Warning: exact sitemap entry repeated {count} times: {event.url} "
                  f"(lastmod {event.lastmod})", file=sys.stderr)
    events = []
    conflicts = 0
    for slug, group in variants.items():
        if len(group) == 1:
            events.append(group[0])
        else:
            conflicts += 1
            details = "; ".join(f"{event.url} (lastmod {event.lastmod})" for event in group)
            print(f"Sitemap conflict: {slug}: {details}; leaving event untouched.", file=sys.stderr)
    return events, conflicts


@retry_transfer
def fetch_document(client, url, limit, content_types):
    with client.open(Request(url), timeout=30) as response:
        check_download_status(response)
        if response.status == 404:
            raise ResourceNotFound()
        if response.status != 200:
            raise ValueError(f"HTTP status {response.status}")
        declared = response.headers.get("Content-Type")
        if declared is not None and declared.split(";", 1)[0].strip().lower() not in content_types:
            raise ValueError(f"Unexpected Content-Type: {declared!r}")
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise ValueError("Expected an uncompressed HTTP response")
        length = response.headers.get("Content-Length")
        if length is not None and (not length.isascii() or not length.isdigit()):
            raise ValueError("Invalid Content-Length")
        expected = int(length) if length is not None else None
        if expected is not None and not 0 < expected <= limit:
            raise ValueError(f"Response length must be 1–{limit} bytes")
        chunks = []
        size = 0
        while chunk := response.read(65536):
            size += len(chunk)
            if size > limit:
                raise ValueError(f"Response exceeds {limit} bytes")
            chunks.append(chunk)
        if not size or expected is not None and size != expected:
            raise ValueError("Empty or truncated HTTP response")
        return b"".join(chunks)


@lru_cache(maxsize=1)
def extractors():
    modules = {}
    for name in ("coordinates", "images", "regulations"):
        module_name = "pipeline_extract_" + name
        spec = importlib.util.spec_from_file_location(module_name, SCRIPT_DIR / f"extract-{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        modules[name] = module
    return SimpleNamespace(**modules)


def validate_target(directory):
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise ValueError(f"Event path must be a real directory, not a file/symlink: {directory}")


def is_current(directory: Path, event: Event) -> bool:
    validate_target(directory)
    marker = directory / "lastmod"
    if marker.is_symlink():
        raise ValueError(f"Symlink lastmod is not allowed: {marker}")
    if not marker.exists() or marker.read_text().strip() != event.lastmod:
        return False
    for name in ("page.html", "data.json"):
        path = directory / name
        if path.is_symlink():
            raise ValueError(f"Symlink event artifact is not allowed: {path}")
        if not path.is_file():
            return False
    stages = extractors()
    data = stages.coordinates.load_json((directory / "data.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("slug") != event.slug:
        raise ValueError(f"Existing data.json does not match event {event.slug}")
    if "coordinates" not in data or not isinstance(data.get("faq"), list):
        return False
    for stem, url in stages.images.image_jobs(data):
        if stages.images.existing_image(directory, stem) is None and not known_missing(directory, stem, url):
            return False
    regulations_url = stages.regulations.extract_regulations_url(data)
    if regulations_url and stages.regulations.existing_regulations(directory) is None:
        if not known_missing(directory, "regulations", regulations_url):
            return False
    return True


class EventRefreshError(ValueError):
    """An isolated source/transfer failure in the new event, not a shared-state failure."""


@contextmanager
def event_stage(name):
    try:
        yield
    except (ResourceNotFound, RetryAfterLimitError):
        raise  # Existing page-404 handling / upstream asked for a long pause.
    except (TransportError, ValueError) as error:
        raise EventRefreshError(f"{name}: {error}") from error


def build_event(event, directory, client, geocoder):
    """Build the fresh event; return the number of optional assets to retry next sync."""
    stages = extractors()
    deferred = 0

    def defer_asset(stem, error):
        nonlocal deferred
        deferred += 1
        print(f"Warning: {event.slug}/{stem}: {error}; omitting asset until next sync.", flush=True)

    with use_client(client):
        page = directory / "page.html"
        with event_stage("page"):
            page.write_bytes(fetch_document(client, event.url, MAX_PAGE_BYTES, {"text/html", "application/xhtml+xml"}))
        try:
            with event_stage("HTML"):
                data = extract.extract_file(page)
                if data.get("slug") != event.slug or not data.get("id") or not data.get("title"):
                    raise ValueError("Downloaded HTML is not the expected event (id/title/slug mismatch)")
            # Shared paid service/cache: do not fan out on a credential, quota or cache error.
            stages.coordinates.enrich_file(directory / "data.json", geocoder)
            with event_stage("images"):
                stages.images.extract_file(directory / "data.json", on_connection_error=defer_asset)
            with event_stage("regulations"):
                stages.regulations.extract_file(directory / "data.json", on_connection_error=defer_asset)
            return deferred
        except (OSError, ValueError):
            # Keep the exact fresh input for debugging without publishing a failed event.
            try:
                with tempfile.NamedTemporaryFile(prefix=f"running-failed-{event.slug[:80]}-", suffix=".html", delete=False) as snapshot:
                    with page.open("rb") as source:
                        shutil.copyfileobj(source, snapshot)
                print(f"Failed-page HTML saved at {snapshot.name}", file=sys.stderr)
            except OSError:
                print("Could not save failed-page HTML snapshot", file=sys.stderr)
            raise


def publish_event(staging: Path, target: Path, backup: Path):
    validate_target(target)
    if target.exists():
        target.rename(backup)
    try:
        staging.rename(target)
    except BaseException:
        if backup.exists():
            backup.rename(target)
        raise
    if backup.exists():
        shutil.rmtree(backup)  # Remove the entire old event, not just a list of known artifacts.


def sync_event(event, root, builder, *, force=False):
    # Recheck at the destructive boundary, even for callers bypassing sitemap parsing.
    if not isinstance(event.slug, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", event.slug):
        raise ValueError("Unsafe event slug")
    target = root / event.slug
    validate_target(target)
    if not force and is_current(target, event):
        return "skipped"
    work = Path(tempfile.mkdtemp(prefix=".refresh-", dir=root))
    staging, backup = work / "new", work / "old"
    staging.mkdir()
    try:
        try:
            deferred_assets = builder(event, staging)
        except ResourceNotFound:
            # The optional asset downloaders handle their own 403/404 responses.
            return "not_found"
        # Release valid data without making a temporary network outage a permanent skip.
        if not deferred_assets:
            (staging / "lastmod").write_text(event.lastmod, encoding="utf-8")
        publish_event(staging, target, backup)
    finally:
        if backup.exists():
            print(f"Previous event backup retained at {backup}", file=sys.stderr)
        else:
            shutil.rmtree(work)
    return "deferred_assets" if deferred_assets else "updated"


@contextmanager
def event_lock(root):
    path = root / ".download-pages.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Another page sync is already using {root}") from None
        yield
    finally:
        os.close(descriptor)


@retry_transient_downloads()
def run(args, client):
    body = fetch_document(client, args.sitemap, MAX_SITEMAP_BYTES, {"application/xml", "text/xml"})
    entries = parse_sitemap(body, args.sitemap)
    events, conflicts = resolve_sitemap_entries(entries)
    if args.event:
        wanted = set(args.event)
        missing = wanted - {entry.slug for entry in entries}
        if missing:
            raise ValueError(f"Events not in sitemap: {sorted(missing)}")
        events = [event for event in events if event.slug in wanted]
    if args.dry_run:
        for event in events:
            action = "refresh" if args.force or not is_current(args.events_dir / event.slug, event) else "skip"
            print(f"Would {action}: {event.slug} ({event.lastmod})")
        if conflicts:
            raise ValueError(f"Cannot release calendar: {conflicts} conflicting sitemap slug(s)")
        return
    temporary = args.events_dir / "sitemap.xml.tmp"
    try:
        temporary.write_bytes(body)
        temporary.replace(args.events_dir / "sitemap.xml")
    finally:
        temporary.unlink(missing_ok=True)
    stages = extractors()
    geocoder = stages.coordinates.GoogleGeocoder(args.cache_dir, os.environ.get("GOOGLE_MAPS_API_KEY"))
    updated = skipped = not_found = failed = deferred = 0
    for event in events:
        try:
            result = sync_event(event, args.events_dir, lambda entry, stage: build_event(entry, stage, client, geocoder), force=args.force)
        except EventRefreshError as error:
            failed += 1
            print(f"Event failed: {event.slug}: {error}", file=sys.stderr, flush=True)
            continue
        except (OSError, ValueError) as error:
            raise ValueError(f"{args.events_dir / event.slug}: {error}") from error
        deferred += result == "deferred_assets"
        updated += result in {"updated", "deferred_assets"}
        skipped += result == "skipped"
        not_found += result == "not_found"
        label = {"not_found": "Missing page (HTTP 404)", "deferred_assets": "Updated (assets deferred)"}.get(result, result.capitalize())
        print(f"{label}: {event.slug}", flush=True)
    print(f"Updated {updated}; skipped {skipped}; missing pages {not_found}; HTTP requests {client.requests}; "
          f"geocoding cache hits {geocoder.cache_hits}; Google API requests {geocoder.api_requests}.")
    if deferred:
        print(f"Published {deferred} event(s) with optional assets deferred until the next sync.")
    if conflicts or failed or (args.require_complete and not_found):
        raise ValueError(f"Cannot release calendar: {conflicts} conflicting sitemap slug(s); "
                         f"{failed} event refresh(es) failed; {not_found} sitemap event page(s) returned 404")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sitemap", default=DEFAULT_SITEMAP)
    parser.add_argument("--events-dir", type=Path, default=Path("events"))
    parser.add_argument("--cache-dir", type=Path, default=SCRIPT_DIR / "location-cache")
    parser.add_argument("--proxy", default=os.environ.get(PROXY_ENV), help=f"HTTP(S)/SOCKS proxy; defaults to {PROXY_ENV}")
    parser.add_argument("--interval", type=float, default=1.0, help="Minimum seconds between all HTTP request starts (>=1)")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--event", action="append", help="Process only this sitemap slug (repeatable)")
    parser.add_argument("--force", action="store_true", help="Refresh even when lastmod is unchanged")
    parser.add_argument("--require-complete", action="store_true", help="Fail after the pass if any sitemap event page was missing")
    parser.add_argument("--dry-run", action="store_true", help="Fetch/validate sitemap and show a plan; do not write files")
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("interval must be finite and >=1; timeout must be finite and >0")

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        validate_url(args.sitemap)
        validate_target(args.events_dir)
        args.events_dir = args.events_dir.resolve()
        args.cache_dir = args.cache_dir.resolve()
        if args.cache_dir.is_relative_to(args.events_dir):
            raise ValueError("Keep the shared location cache outside the events directory")
        with HttpClient(proxy=args.proxy, interval=args.interval, timeout=args.timeout) as client, use_client(client):
            if args.dry_run:
                run(args, client)
            else:
                args.events_dir.mkdir(parents=True, exist_ok=True)
                with event_lock(args.events_dir):
                    run(args, client)
    except (OSError, ValueError, ET.ParseError) as error:
        print(f"Page sync failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Page sync interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
