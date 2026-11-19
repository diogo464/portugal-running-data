#!/usr/bin/env python3
"""Enrich saved event JSON with Google coordinates, using a persistent local cache."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import unicodedata
from typing import Any, Union
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from http_client import open_url as urlopen, run_network_cli


API_URL = "https://maps.googleapis.com/maps/api/geocode/json"
API_KEY_ENV = "GOOGLE_MAPS_API_KEY"
REQUEST_TIMEOUT_SECONDS = 30
CACHE_VERSION = 1
DEFAULT_CACHE_DIR = Path(__file__).resolve().parent / "location-cache"
LOCATION_FIELDS = ("street_address", "name", "locality", "region", "country")

Coordinates = Union[dict[str, float], str]


class GeocodingError(ValueError):
    """A failed/invalid lookup, never a synonym for an unknown location."""


def reject_json_constant(value: str):
    raise ValueError(f"Invalid JSON constant: {value}")


def load_json(content: str | bytes) -> Any:
    return json.loads(content, parse_constant=reject_json_constant)


def build_location_query(location: Any) -> str | None:
    """Combine known address fields; normalize case/spacing without removing accents."""
    if location is None:
        return None
    if isinstance(location, str):
        values = [location]
    elif isinstance(location, dict):
        unknown = location.keys() - set(LOCATION_FIELDS)
        if unknown:
            raise ValueError(f"Unknown location fields: {sorted(unknown)}")
        values = [location.get(field) for field in LOCATION_FIELDS]
    else:
        raise ValueError(f"Expected a location object or string, got {type(location).__name__}")

    parts = []
    for value in values:
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"Expected location text, got {value!r}")
        for part in value.split(","):
            part = unicodedata.normalize("NFC", " ".join(part.split()).casefold())
            if part and part not in parts:
                parts.append(part)
    return ", ".join(parts) or None


def request_parameters(query: str) -> dict[str, str]:
    # Include any explicit country in the query; do not bias foreign events to Portugal.
    return {"address": query, "language": "pt"}


def cache_key(parameters: dict[str, str]) -> str:
    """Hash the complete non-secret request, including its API and format version."""
    identity = {"version": CACHE_VERSION, "api": API_URL, "request": parameters}
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def coordinate_number(value: Any, name: str, limit: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GeocodingError(f"Invalid {name}: expected a number")
    if not math.isfinite(value) or not -limit <= value <= limit:
        raise GeocodingError(f"Invalid {name}: outside geographic bounds")
    return float(value)


def coordinates_from_response(response: Any) -> Coordinates:
    """Use Google's first ranked match, as the old scraper did; validate all matches."""
    if not isinstance(response, dict):
        raise GeocodingError("Google response must be an object")
    status = response.get("status")
    if status not in ("OK", "ZERO_RESULTS"):
        # Do not include error_message: a provider/proxy could echo the secret request URL.
        known_errors = {"OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT", "REQUEST_DENIED", "INVALID_REQUEST", "UNKNOWN_ERROR"}
        label = status if isinstance(status, str) and status in known_errors else "invalid/missing status"
        raise GeocodingError(f"Google Geocoding returned {label}")
    results = response.get("results")
    if not isinstance(results, list):
        raise GeocodingError("Google response results must be an array")
    if status == "ZERO_RESULTS":
        if results:
            raise GeocodingError("ZERO_RESULTS response unexpectedly contains results")
        return "unknown"
    if not results:
        raise GeocodingError("OK response contains no results")

    coordinates = []
    for result in results:
        geometry = result.get("geometry") if isinstance(result, dict) else None
        location = geometry.get("location") if isinstance(geometry, dict) else None
        if not isinstance(location, dict):
            raise GeocodingError("Google result has no geometry.location object")
        coordinates.append({
            "latitude": coordinate_number(location.get("lat"), "latitude", 90),
            "longitude": coordinate_number(location.get("lng"), "longitude", 180),
        })
    return coordinates[0]


def fetch_google_response(parameters: dict[str, str], api_key: str) -> dict[str, Any]:
    """One verified HTTPS request; no retries and no secret URLs in error messages."""
    url = f"{API_URL}?{urlencode({**parameters, 'key': api_key})}"
    request = Request(url, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise GeocodingError(f"Google Geocoding HTTP status {response.status}")
            body = response.read()
    except HTTPError as error:
        error.close()
        raise GeocodingError(f"Google Geocoding HTTP status {error.code}") from None
    except (URLError, TimeoutError, OSError):
        raise GeocodingError("Network error contacting Google Geocoding") from None
    try:
        data = load_json(body)
    except (ValueError, UnicodeError):
        raise GeocodingError("Invalid JSON from Google Geocoding") from None
    if not isinstance(data, dict):
        raise GeocodingError("Google response must be an object")
    return data


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Replace only after the whole JSON document has been serialized successfully."""
    content = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


class GoogleGeocoder:
    def __init__(self, cache_dir: Path, api_key: str | None = None):
        self.cache_dir = cache_dir
        self.api_key = api_key
        self.cache_hits = 0
        self.api_requests = 0

    def geocode(self, query: str) -> Coordinates:
        if not isinstance(query, str):
            raise GeocodingError("Location query must be text")
        query = build_location_query(query)
        if not query:
            raise GeocodingError("Location query must not be empty")
        parameters = request_parameters(query)
        path = self.cache_dir / f"{cache_key(parameters)}.json"
        if path.exists():
            return self.read_cache(path, parameters)
        if not self.api_key or not self.api_key.strip():
            raise GeocodingError(f"{API_KEY_ENV} is required for uncached locations")

        self.api_requests += 1
        response = fetch_google_response(parameters, self.api_key)
        coordinates = coordinates_from_response(response)
        # Cache before updating the event: a later file-write failure must not cost another API call.
        write_json_atomic(path, {
            "version": CACHE_VERSION,
            "request": parameters,
            "response": response,
        })
        return coordinates

    def read_cache(self, path: Path, parameters: dict[str, str]) -> Coordinates:
        try:
            entry = load_json(path.read_text(encoding="utf-8"))
            if not isinstance(entry, dict) or set(entry) != {"version", "request", "response"}:
                raise GeocodingError("Unknown cache entry format")
            if type(entry["version"]) is not int or entry["version"] != CACHE_VERSION:
                raise GeocodingError("Unsupported cache version")
            if entry["request"] != parameters:
                raise GeocodingError("Cache request does not match the location query")
            coordinates = coordinates_from_response(entry["response"])
        except (ValueError, UnicodeError) as error:
            raise GeocodingError(f"Invalid cache {path}: {error}") from error
        self.cache_hits += 1
        return coordinates


def enrich_file(path: Path, geocoder: GoogleGeocoder) -> bool:
    """Add coordinates without changing any other field; existing keys are untouched."""
    data = load_json(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Event data.json must contain an object")
    if "coordinates" in data:
        return False
    query = build_location_query(data.get("location"))
    data["coordinates"] = geocoder.geocode(query) if query else "unknown"
    write_json_atomic(path, data)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("events"))
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    args = parser.parse_args()
    files = sorted(args.directory.rglob("data.json"))
    if not files:
        parser.error(f"No data.json files found in {args.directory}")
    geocoder = GoogleGeocoder(args.cache_dir, os.environ.get(API_KEY_ENV))
    updated = skipped = 0
    for path in files:
        try:
            if enrich_file(path, geocoder):
                updated += 1
                print(f"Updated {path}")
            else:
                skipped += 1
                print(f"Skipped {path}")
        except (OSError, ValueError) as error:
            print(f"{path}: {error}", file=sys.stderr)
            return 1
    print(f"Updated {updated}; skipped {skipped}; cache hits {geocoder.cache_hits}; API requests {geocoder.api_requests}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_network_cli(main))
