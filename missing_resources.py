"""Remember unavailable assets without creating fake image/document files."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile

from http_client import validate_url


class ResourceNotFound(ValueError):
    """An actual HTTP 404, not a transport failure or a malformed HTTP 200 body."""

    def __init__(self):
        super().__init__("HTTP status 404")


def marker_path(directory: Path, stem: str, kind: str = "not-found") -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", stem) or kind not in {"not-found", "invalid-pdf"}:
        raise ValueError("Unsafe missing-resource marker name")
    path = directory / f"{stem}.{kind}.json"
    if path.is_symlink():
        raise ValueError(f"Missing-resource marker must not be a symlink: {path}")
    return path


def known_missing(directory: Path, stem: str, url: str) -> bool:
    path = marker_path(directory, stem)
    if not path.exists():
        return False
    entry = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entry, dict) or set(entry) != {"url", "status"}:
        raise ValueError(f"Invalid missing-resource marker: {path}")
    if type(entry["status"]) is not int or entry["status"] != 404:
        raise ValueError(f"Invalid missing-resource status: {path}")
    validate_url(entry["url"])
    return entry["url"] == url


def record_missing(directory: Path, stem: str, url: str) -> None:
    validate_url(url)
    write_marker(marker_path(directory, stem), {"url": url, "status": 404})


def write_marker(path: Path, entry: dict) -> None:
    content = json.dumps(entry, ensure_ascii=False, indent=2) + "\n"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.stem}-", suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def clear_missing(directory: Path, stem: str) -> None:
    marker_path(directory, stem).unlink(missing_ok=True)


def invalid_pdf_reason(directory: Path, url: str) -> str | None:
    path = marker_path(directory, "regulations", "invalid-pdf")
    if not path.exists():
        return None
    entry = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entry, dict) or set(entry) != {"url", "reason"}:
        raise ValueError(f"Invalid PDF-rejection marker: {path}")
    validate_url(entry["url"])
    if not isinstance(entry["reason"], str) or not entry["reason"].strip():
        raise ValueError(f"Invalid PDF-rejection reason: {path}")
    return entry["reason"] if entry["url"] == url else None


def record_invalid_pdf(directory: Path, url: str, reason: str) -> None:
    validate_url(url)
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("PDF-rejection reason must be nonempty text")
    write_marker(marker_path(directory, "regulations", "invalid-pdf"), {"url": url, "reason": reason})


def clear_invalid_pdf(directory: Path) -> None:
    marker_path(directory, "regulations", "invalid-pdf").unlink(missing_ok=True)
