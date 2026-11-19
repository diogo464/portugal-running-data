#!/usr/bin/env python3
"""Download linked event regulations (PDF or HTML), skipping existing files."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import Request

from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from http_client import open_url as urlopen, run_network_cli
from missing_resources import (
    ResourceNotFound, clear_invalid_pdf, clear_missing, invalid_pdf_reason,
    known_missing, record_invalid_pdf, record_missing,
)


REQUEST_TIMEOUT_SECONDS = 30
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
PDF_TYPES = {"application/pdf", "application/x-pdf"}
HTML_TYPES = {"text/html", "application/xhtml+xml"}
GENERIC_TYPES = {None, "application/octet-stream", "binary/octet-stream"}
DOCUMENT_EXTENSIONS = {".pdf", ".html"}
ERROR_HEADING = re.compile(
    r"^(?:(?:401|403|404|429|500|502|503|504)\b|access denied\b|forbidden\b|"
    r"not found\b|page not found\b|service unavailable\b|just a moment\b|"
    r"attention required\b|sign in\b|login\b|iniciar sess[aã]o\b)|virus scan warning",
    re.IGNORECASE,
)


class RegulationsDownloadError(ValueError):
    """Invalid metadata or downloads; only HTTP 404/PDF validation may be skipped."""


class InvalidPdf(RegulationsDownloadError):
    """A downloaded PDF cannot be validated; distinct from network/filesystem errors."""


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


def download_to_file(url: str, destination: Path) -> tuple[str | None, str]:
    """Download once, with verified TLS, bounded size, and HTTP(S)-only redirects."""
    request = Request(url, headers={
        "User-Agent": "portugal-running-data/1.0",
        "Accept": "application/pdf,text/html,application/xhtml+xml,application/octet-stream",
        "Accept-Encoding": "identity",
    })
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            if response.status == 404:
                raise ResourceNotFound()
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
            if expected_size is not None and not 0 < expected_size <= MAX_DOCUMENT_BYTES:
                raise RegulationsDownloadError(f"Document length must be 1–{MAX_DOCUMENT_BYTES} bytes, got {expected_size}")
            total = 0
            with destination.open("wb") as output:
                while chunk := response.read(CHUNK_SIZE):
                    total += len(chunk)
                    if total > MAX_DOCUMENT_BYTES:
                        raise RegulationsDownloadError(f"Document exceeds {MAX_DOCUMENT_BYTES} bytes")
                    output.write(chunk)
            if not total:
                raise RegulationsDownloadError("Empty regulations response")
            if expected_size is not None and total != expected_size:
                raise RegulationsDownloadError(f"Truncated document: expected {expected_size} bytes, received {total}")
            return response.headers.get("Content-Type"), final_url
    except HTTPError as error:
        error.close()
        if error.code == 404:
            raise ResourceNotFound() from None
        raise RegulationsDownloadError(f"HTTP status {error.code}") from None
    except (URLError, TimeoutError, HTTPException) as error:
        raise RegulationsDownloadError(f"Regulations request failed ({type(error).__name__})") from None


class RejectPdfWarnings(logging.Handler):
    def emit(self, record):
        # pypdf can repair some malformed PDFs even in strict mode. Do not hide that.
        raise InvalidPdf(f"PDF parser warning: {record.getMessage()}")


@contextmanager
def pdf_warnings_are_errors():
    logger = logging.getLogger("pypdf")
    previous_level = logger.level
    handler = RejectPdfWarnings(logging.WARNING)
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        handler.close()


def validate_pdf(path: Path) -> None:
    with path.open("rb") as document, pdf_warnings_are_errors():
        size = document.seek(0, os.SEEK_END)
        document.seek(max(0, size - 1024))
        if not document.read().rstrip().endswith(b"%%EOF"):
            raise InvalidPdf("PDF has no final %%EOF marker; possibly truncated")
        document.seek(0)
        try:
            reader = PdfReader(document, strict=True)
            if reader.is_encrypted and not reader.decrypt(""):
                raise InvalidPdf("PDF requires a password")
            if not len(reader.pages):
                raise InvalidPdf("PDF contains no pages")
        except InvalidPdf:
            raise
        except (PyPdfError, ValueError, KeyError, TypeError, IndexError, OverflowError, RecursionError) as error:
            raise InvalidPdf(f"Invalid or unreadable PDF: {error}") from error


def validate_html(path: Path) -> None:
    """Validate a linked page snapshot, not the legal content or its embedded links."""
    soup = BeautifulSoup(path.read_bytes(), "html.parser")
    if soup.html is None or soup.body is None:
        raise RegulationsDownloadError("Expected a complete HTML page with html and body elements")
    for heading in (soup.title, soup.h1):
        if heading is not None and ERROR_HEADING.search(heading.get_text(" ", strip=True)):
            raise RegulationsDownloadError("Regulations link returned an error, login, or challenge page")
    if not soup.body.get_text(" ", strip=True):
        raise RegulationsDownloadError("HTML page has no readable text; it may require JavaScript")


def document_extension(path: Path, content_type: str | None, urls: tuple[str, str]) -> str:
    """Check body and MIME type; a .pdf link returning HTML must never be cached."""
    declared_type = None if content_type is None else content_type.split(";", 1)[0].strip().lower()
    with path.open("rb") as document:
        prefix = document.read(1024)
    if prefix.startswith(b"%PDF-"):
        if declared_type not in PDF_TYPES | GENERIC_TYPES:
            raise RegulationsDownloadError(f"Content-Type {declared_type!r} contradicts the PDF body")
        validate_pdf(path)
        return ".pdf"
    expects_pdf = any(unquote(urlsplit(url).path).lower().endswith(".pdf") for url in urls)
    if expects_pdf or declared_type in PDF_TYPES:
        raise RegulationsDownloadError("Expected a PDF but received a non-PDF response")
    looks_like_html = re.match(br"(?:\xef\xbb\xbf)?\s*(?:<!doctype\s+html\b|<html\b|<\?xml\b)", prefix, re.IGNORECASE)
    if declared_type in HTML_TYPES or (declared_type in GENERIC_TYPES and looks_like_html):
        validate_html(path)
        return ".html"
    raise RegulationsDownloadError(f"Unsupported regulations response (Content-Type {declared_type!r}); expected PDF or HTML")


def download_regulations(directory: Path, url: str) -> tuple[Path | None, bool]:
    """Return (path, created); recorded HTTP 404s/invalid PDFs return (None, False)."""
    existing = existing_regulations(directory)
    if existing is not None:
        return existing, False
    if known_missing(directory, "regulations", url) or invalid_pdf_reason(directory, url) is not None:
        return None, False
    with tempfile.TemporaryDirectory(prefix=".regulations-", dir=directory) as staging:
        temporary = Path(staging) / "download"
        try:
            content_type, final_url = download_to_file(url, temporary)
        except ResourceNotFound:
            record_missing(directory, "regulations", url)
            clear_invalid_pdf(directory)
            return None, False
        try:
            extension = document_extension(temporary, content_type, (url, final_url))
        except InvalidPdf as error:
            record_invalid_pdf(directory, url, str(error))
            clear_missing(directory, "regulations")
            return None, False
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


def extract_file(path: Path) -> str:
    data = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
    url = extract_regulations_url(data)
    if url is None:
        print(f"No regulations URL: {path}")
        return "missing"
    output, created = download_regulations(path.parent, url)
    if output is None:
        reason = invalid_pdf_reason(path.parent, url)
        if reason is not None:
            print(f"Skipped invalid PDF: {path.parent / 'regulations'}: {reason}")
            return "invalid_pdf"
        print(f"Missing (HTTP 404): {path.parent / 'regulations'}")
        return "not_found"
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
          f"HTTP 404 {counts['not_found']}; invalid PDFs {counts['invalid_pdf']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_network_cli(main))
