#!/usr/bin/env python3
"""Download event cover/additional images from data.json without overwriting files."""

from __future__ import annotations

import argparse
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request
import warnings

from PIL import Image, ImageSequence

from http_client import AssetDeferrableConnectionError, RetryAfterLimitError, TransportError, check_download_status, open_url as urlopen, retry_transfer, run_network_cli
from missing_resources import AssetUnavailable, clear_missing, known_missing, log_unavailable, record_missing


REQUEST_TIMEOUT_SECONDS = 30
MAX_IMAGE_BYTES = 25 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
IMAGE_FORMATS = {
    "JPEG": (".jpg", "image/jpeg"),
    "PNG": (".png", "image/png"),
    "WEBP": (".webp", "image/webp"),
    "GIF": (".gif", "image/gif"),
}
IMAGE_EXTENSIONS = {extension for extension, _ in IMAGE_FORMATS.values()} | {".jpeg"}


class ImageDownloadError(ValueError):
    """Invalid image metadata, a failed request, or an unsupported image payload."""


def image_url(value: Any) -> str:
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise ImageDownloadError("Image URL must be nonempty text without whitespace")
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("expected an absolute HTTP(S) URL")
        if parts.username is not None or parts.password is not None:
            raise ValueError("embedded credentials are not supported")
        _ = parts.port  # Validate an explicitly supplied port too.
    except ValueError as error:
        raise ImageDownloadError(f"Invalid image URL: {error}") from error
    return urlunsplit(parts._replace(fragment=""))


def image_jobs(data: Any) -> list[tuple[str, str]]:
    """Return stable (filename stem, URL) pairs, prioritizing the primary image."""
    if not isinstance(data, dict):
        raise ImageDownloadError("Event data.json must contain an object")
    images = data.get("images", [])
    if not isinstance(images, list):
        raise ImageDownloadError("images must be an array")
    urls = []
    if data.get("image") is not None:
        urls.append(image_url(data["image"]))
    for value in images:
        url = image_url(value)
        if url not in urls:
            urls.append(url)
    if not urls:
        return []
    return [("cover", urls[0])] + [(f"image-{index:03d}", url) for index, url in enumerate(urls[1:], 1)]


def existing_image(directory: Path, stem: str) -> Path | None:
    matches = sorted(path for path in directory.glob(f"{stem}.*") if path.suffix.lower() in IMAGE_EXTENSIONS)
    if len(matches) > 1:
        raise ImageDownloadError(f"Multiple existing files for {stem}: {[path.name for path in matches]}")
    if matches:
        if not matches[0].is_file():
            raise ImageDownloadError(f"Image path is not a regular file: {matches[0]}")
        return matches[0]
    return None


@retry_transfer
def download_to_file(url: str, destination: Path) -> str | None:
    """Stream one bounded download; return its declared MIME type for validation."""
    request = Request(url, headers={
        "User-Agent": "portugal-running-data/1.0",
        "Accept": "image/webp,image/png,image/jpeg,image/gif",
        "Accept-Encoding": "identity",
    })
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            check_download_status(response)
            AssetUnavailable.check(response.status)
            if response.status != 200:
                raise ImageDownloadError(f"Unexpected HTTP status {response.status}")
            encoding = response.headers.get("Content-Encoding", "identity").lower()
            if encoding != "identity":
                raise ImageDownloadError(f"Unsupported Content-Encoding: {encoding!r}")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.isascii() or not length.isdigit()):
                raise ImageDownloadError(f"Invalid Content-Length: {length!r}")
            expected_size = int(length) if length is not None else None
            if expected_size is not None and not 0 < expected_size <= MAX_IMAGE_BYTES:
                raise ImageDownloadError(f"Image length must be 1–{MAX_IMAGE_BYTES} bytes, got {expected_size}")
            content_type = response.headers.get("Content-Type")
            total = 0
            with destination.open("wb") as output:
                while chunk := response.read(CHUNK_SIZE):
                    total += len(chunk)
                    if total > MAX_IMAGE_BYTES:
                        raise ImageDownloadError(f"Image exceeds {MAX_IMAGE_BYTES} bytes")
                    output.write(chunk)
            if not total:
                raise ImageDownloadError("Empty image response")
            if expected_size is not None and total != expected_size:
                raise ImageDownloadError(f"Truncated image: expected {expected_size} bytes, received {total}")
            return content_type
    except HTTPError as error:
        error.close()
        AssetUnavailable.check(error.code)
        raise ImageDownloadError(f"HTTP status {error.code}") from None
    except (URLError, TimeoutError, HTTPException) as error:
        raise ImageDownloadError(f"Image request failed ({type(error).__name__})") from None


def validate_image(path: Path, content_type: str | None) -> str:
    """Decode the image, returning its real extension instead of trusting the URL."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if image.format not in IMAGE_FORMATS:
                    raise ImageDownloadError(f"Unsupported image format: {image.format!r}")
                extension, expected_type = IMAGE_FORMATS[image.format]
                image.verify()
            # verify() checks file structure; decoding catches incomplete pixel data.
            with Image.open(path) as image:
                for frame in ImageSequence.Iterator(image):
                    frame.load()
    except ImageDownloadError:
        raise
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        if isinstance(error, OSError) and error.errno is not None:
            raise  # Disk/permission error, not bad image bytes.
        raise ImageDownloadError(f"Invalid image data ({type(error).__name__})") from error

    if content_type is not None:
        declared_type = content_type.split(";", 1)[0].strip().lower()
        if declared_type == "image/jpg":
            declared_type = "image/jpeg"
        if declared_type not in {expected_type, "application/octet-stream"}:
            raise ImageDownloadError(f"Content-Type {declared_type!r} does not match {expected_type}")
    return extension


def download_image(directory: Path, stem: str, url: str) -> tuple[Path | None, bool]:
    """Return (path, created); a recorded HTTP 403/404 returns (None, False)."""
    existing = existing_image(directory, stem)
    if existing is not None:
        return existing, False
    if known_missing(directory, stem, url):
        return None, False
    with tempfile.TemporaryDirectory(prefix=f".{stem}-", dir=directory) as staging:
        temporary = Path(staging) / "download"
        try:
            content_type = download_to_file(url, temporary)
        except AssetUnavailable as error:
            record_missing(directory, stem, url, error.status)
            return None, False
        extension = validate_image(temporary, content_type)
        destination = directory / f"{stem}{extension}"
        # Recheck in case another process created an image while downloading.
        existing = existing_image(directory, stem)
        if existing is not None:
            return existing, False
        try:
            os.link(temporary, destination)  # Atomic publication; unlike replace(), refuses to overwrite.
        except FileExistsError:
            if not destination.is_file():
                raise ImageDownloadError(f"Image path is not a regular file: {destination}")
            return destination, False
        clear_missing(directory, stem)
        return destination, True


def extract_file(path: Path, *, on_connection_error=None) -> tuple[int, int]:
    data = json.loads(path.read_text(encoding="utf-8"))
    downloaded = skipped = 0
    for stem, url in image_jobs(data):
        try:
            image_path, created = download_image(path.parent, stem, url)
        except AssetDeferrableConnectionError as error:
            if on_connection_error is None:
                raise ImageDownloadError(f"{stem}: {error}") from error
            on_connection_error(stem, error)
            skipped += 1
            continue  # Other images in this event are independent.
        except RetryAfterLimitError:
            raise
        except (TransportError, ValueError) as error:
            raise ImageDownloadError(f"{stem}: {error}") from error
        if image_path is None:
            skipped += 1
            log_unavailable(path.parent, stem, url, data.get("slug"))
        elif created:
            downloaded += 1
            print(f"Downloaded {image_path}")
        else:
            skipped += 1
            print(f"Skipped {image_path}")
    return downloaded, skipped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("events"))
    args = parser.parse_args()
    files = sorted(args.directory.rglob("data.json"))
    if not files:
        parser.error(f"No data.json files found in {args.directory}")
    downloaded = skipped = 0
    for path in files:
        try:
            new_images, existing_images = extract_file(path)
        except (OSError, ValueError) as error:
            print(f"{path}: {error}", file=sys.stderr)
            return 1
        downloaded += new_images
        skipped += existing_images
    print(f"Processed {len(files)} events; downloaded {downloaded}; skipped {skipped} images (existing or HTTP 403/404).")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_network_cli(main))
