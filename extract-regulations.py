#!/usr/bin/env python3
"""Archive linked event regulations byte-for-byte, skipping existing files."""

from __future__ import annotations

import argparse
from collections import Counter
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import Request

from http_client import AssetDeferrableConnectionError, check_download_status, open_url as urlopen, retry_transfer, run_network_cli
from missing_resources import (
    AssetUnavailable, clear_invalid_pdf, clear_missing, known_missing, log_unavailable, record_missing,
)


REQUEST_TIMEOUT_SECONDS = 30
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
PDF_TYPES = {"application/pdf", "application/x-pdf"}
HTML_TYPES = {"text/html", "application/xhtml+xml"}
DOCUMENT_EXTENSIONS = {".pdf", ".html", ".bin"}


class RegulationsDownloadError(ValueError):
    """Invalid metadata, failed transfers, or filesystem failures."""


def http_url(value: Any) -> str:
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        raise RegulationsDownloadError("regulations_url must be nonempty text without whitespace/control characters")
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("expected an absolute HTTP(S) URL")
        if parts.username is not None or parts.password is not None:
            raise ValueError("embedded credentials are not supported")
        _ = parts.port
    except ValueError as error:
        raise RegulationsDownloadError(f"Invalid regulations URL: {error}") from error
    return urlunsplit(parts._replace(fragment=""))


def extract_regulations_url(data: Any) -> str | None:
    if not isinstance(data, dict):
        raise RegulationsDownloadError("Event data.json must contain an object")
    value = data.get("regulations_url")
    return None if value is None else http_url(value)


def existing_regulations(directory: Path) -> Path | None:
    matches = sorted(
        path for path in directory.glob("regulations.*")
        if path.suffix.lower() in DOCUMENT_EXTENSIONS
    )
    if len(matches) > 1:
        raise RegulationsDownloadError(f"Multiple existing regulations files: {[path.name for path in matches]}")
    if matches:
        if not matches[0].is_file():
            raise RegulationsDownloadError(f"Regulations path is not a regular file: {matches[0]}")
        return matches[0]
    return None


@retry_transfer
def download_to_file(url: str, destination: Path) -> tuple[str | None, str]:
    """Download once, with verified TLS, bounded size, and HTTP(S)-only redirects."""
    request = Request(url, headers={
        "User-Agent": "portugal-running-data/1.0",
        "Accept": "application/pdf,text/html,application/xhtml+xml,application/octet-stream",
        "Accept-Encoding": "identity",
    })
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS, redirect_cookies=True) as response:
            check_download_status(response)
            AssetUnavailable.check(response.status)
            if response.status != 200:
                raise RegulationsDownloadError(f"Unexpected HTTP status {response.status}")
            final_url = http_url(response.geturl())
            encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            if encoding != "identity":
                raise RegulationsDownloadError(f"Unsupported Content-Encoding: {encoding!r}")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.isascii() or not length.isdigit()):
                raise RegulationsDownloadError(f"Invalid Content-Length: {length!r}")
            expected_size = int(length) if length is not None else None
            if expected_size is not None and expected_size > MAX_DOCUMENT_BYTES:
                raise RegulationsDownloadError(f"Document exceeds {MAX_DOCUMENT_BYTES} bytes, got {expected_size}")
            total = 0
            with destination.open("wb") as output:
                while chunk := response.read(CHUNK_SIZE):
                    total += len(chunk)
                    if total > MAX_DOCUMENT_BYTES:
                        raise RegulationsDownloadError(f"Document exceeds {MAX_DOCUMENT_BYTES} bytes")
                    output.write(chunk)
            if expected_size is not None and total != expected_size:
                raise RegulationsDownloadError(f"Truncated document: expected {expected_size} bytes, received {total}")
            return response.headers.get("Content-Type"), final_url
    except HTTPError as error:
        error.close()
        AssetUnavailable.check(error.code)
        raise RegulationsDownloadError(f"HTTP status {error.code}") from None
    except (URLError, TimeoutError, HTTPException) as error:
        raise RegulationsDownloadError(f"Regulations request failed ({type(error).__name__})") from None


def document_extension(path: Path, content_type: str | None, urls: tuple[str, str]) -> str:
    """Choose a filename hint, never validate or repair the downloaded content."""
    declared_type = None if content_type is None else content_type.split(";", 1)[0].strip().lower()
    with path.open("rb") as document:
        prefix = document.read(1024)
    if prefix.startswith(b"%PDF-"):
        return ".pdf"
    looks_like_html = re.match(br"(?:\xef\xbb\xbf)?\s*(?:<!doctype\s+html\b|<html\b|<\?xml\b)", prefix, re.IGNORECASE)
    if declared_type in HTML_TYPES or looks_like_html:
        return ".html"
    if declared_type in PDF_TYPES or any(unquote(urlsplit(url).path).lower().endswith(".pdf") for url in urls):
        return ".pdf"
    return ".bin"


def download_regulations(directory: Path, url: str) -> tuple[Path | None, bool]:
    """Archive the response bytes as-is; recorded HTTP 403/404 outcomes skip a download."""
    existing = existing_regulations(directory)
    if existing is not None:
        return existing, False
    if known_missing(directory, "regulations", url):
        return None, False
    with tempfile.TemporaryDirectory(prefix=".regulations-", dir=directory) as staging:
        temporary = Path(staging) / "download"
        try:
            content_type, final_url = download_to_file(url, temporary)
        except AssetUnavailable as error:
            record_missing(directory, "regulations", url, error.status)
            clear_invalid_pdf(directory)
            return None, False
        extension = document_extension(temporary, content_type, (url, final_url))
        destination = directory / f"regulations{extension}"
        existing = existing_regulations(directory)
        if existing is not None:
            return existing, False
        try:
            os.link(temporary, destination)  # Atomic publication, without overwriting another file.
        except FileExistsError:
            if not destination.is_file():
                raise RegulationsDownloadError(f"Regulations path is not a regular file: {destination}")
            return destination, False
        clear_missing(directory, "regulations")
        clear_invalid_pdf(directory)
        return destination, True


def reject_json_constant(value: str):
    raise RegulationsDownloadError(f"Invalid JSON constant: {value}")


def extract_file(path: Path, *, on_connection_error=None) -> str:
    data = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
    url = extract_regulations_url(data)
    if url is None:
        print(f"No regulations URL: {path}")
        return "missing"
    try:
        output, created = download_regulations(path.parent, url)
    except AssetDeferrableConnectionError as error:
        if on_connection_error is None:
            raise
        on_connection_error("regulations", error)
        return "deferred"
    if output is None:
        status = log_unavailable(path.parent, "regulations", url, data.get("slug"))
        return "forbidden" if status == 403 else "not_found"
    print(f"{'Downloaded' if created else 'Skipped'} {output}")
    return "downloaded" if created else "skipped"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("events"))
    args = parser.parse_args()
    files = sorted(args.directory.rglob("data.json"))
    if not files:
        parser.error(f"No data.json files found in {args.directory}")
    counts = Counter()
    for path in files:
        try:
            counts[extract_file(path)] += 1
        except (OSError, ValueError) as error:
            print(f"{path}: {error}", file=sys.stderr)
            return 1
    print(f"Processed {len(files)} events; downloaded {counts['downloaded']}; "
          f"skipped {counts['skipped']}; no regulations URL {counts['missing']}; "
          f"HTTP 403 {counts['forbidden']}; HTTP 404 {counts['not_found']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_network_cli(main))
