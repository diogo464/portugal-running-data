import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit


SCRIPT = Path(__file__).resolve().parents[1] / "extract-coordinates.py"
spec = importlib.util.spec_from_file_location("extract_coordinates", SCRIPT)
geo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(geo)


def success(latitude=38.697, longitude=-9.206):
    return {"status": "OK", "results": [{"geometry": {"location": {"lat": latitude, "lng": longitude}}}]}


class CoordinateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.cache = self.root / "location-cache"
        self.client = geo.GoogleGeocoder(self.cache, "TEST-SECRET")

    def event(self, slug="race", **data):
        path = self.root / "events" / slug / "data.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_query_is_normalized_deduplicated_and_order_independent(self):
        location = {"name": " Belém, Lisboa ", "street_address": "Praça do Império", "locality": "Lisboa", "country": "PT"}
        expected = "praça do império, belém, lisboa, pt"
        self.assertEqual(geo.build_location_query(location), expected)
        self.assertEqual(geo.build_location_query(dict(reversed(list(location.items())))), expected)
        self.assertEqual(geo.build_location_query("  LISBOA, lisboa,  PT "), "lisboa, pt")
        self.assertEqual(geo.build_location_query("Bele\u0301m"), geo.build_location_query("Belém"))
        self.assertEqual(geo.build_location_query({"name": "Madrid", "country": "ES"}), "madrid, es")

    def test_invalid_locations_raise(self):
        for location in ([], 42, False, {"name": 42}, {"new_address": "Lisboa"}):
            with self.subTest(location=location), self.assertRaises(ValueError):
                geo.build_location_query(location)

    def test_cache_key_is_stable_and_covers_request_options(self):
        first = {"address": "lisboa, pt", "language": "pt"}
        self.assertEqual(geo.cache_key(first), geo.cache_key(dict(reversed(list(first.items())))))
        self.assertRegex(geo.cache_key(first), r"^[0-9a-f]{64}$")
        self.assertNotEqual(geo.cache_key(first), geo.cache_key({**first, "language": "en"}))
        self.assertNotEqual(geo.cache_key(first), geo.cache_key({**first, "address": "porto, pt"}))

    def test_enriches_json_without_changing_other_fields(self):
        original = {"title": "Prova de Belém", "location": {"name": "Belém", "country": "PT"}, "extra": [1, 2]}
        path = self.event(**original)
        with patch.object(geo, "fetch_google_response", return_value=success()) as fetch:
            self.assertTrue(geo.enrich_file(path, self.client))
        data = json.loads(path.read_text())
        self.assertEqual(data.pop("coordinates"), {"latitude": 38.697, "longitude": -9.206})
        self.assertEqual(data, original)
        fetch.assert_called_once_with({"address": "belém, pt", "language": "pt"}, "TEST-SECRET")
        self.assertFalse(path.with_name("data.json.tmp").exists())

    def test_every_existing_coordinates_key_is_skipped_without_modification(self):
        for coordinates in ("unknown", {"latitude": 0, "longitude": 0}, None):
            with self.subTest(coordinates=coordinates):
                path = self.event(coordinates=coordinates, location=["must not be read"])
                before = path.read_bytes()
                with patch.object(self.client, "geocode", side_effect=AssertionError("must skip")):
                    self.assertFalse(geo.enrich_file(path, self.client))
                self.assertEqual(path.read_bytes(), before)

    def test_missing_locations_become_unknown_without_a_request(self):
        for location in (None, "", "  ", {}, {"name": None}):
            with self.subTest(location=location):
                path = self.event(location=location)
                with patch.object(self.client, "geocode", side_effect=AssertionError("must not request")):
                    geo.enrich_file(path, self.client)
                self.assertEqual(json.loads(path.read_text())["coordinates"], "unknown")
        self.assertFalse(self.cache.exists())

    def test_shared_location_is_requested_once_and_reused_without_an_api_key(self):
        first = self.event("one", location={"name": " LISBOA ", "country": "PT"})
        second = self.event("two", location={"country": "pt", "name": "lisboa"})
        with patch.object(geo, "fetch_google_response", return_value=success()) as fetch:
            geo.enrich_file(first, self.client)
            other_client = geo.GoogleGeocoder(self.cache)
            geo.enrich_file(second, other_client)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(other_client.api_requests, 0)
        self.assertEqual(other_client.cache_hits, 1)
        self.assertEqual(json.loads(first.read_text())["coordinates"], json.loads(second.read_text())["coordinates"])
        files = list(self.cache.glob("*.json"))
        self.assertEqual(len(files), 1)
        entry = json.loads(files[0].read_text())
        self.assertEqual(entry["response"], success())
        self.assertNotIn("TEST-SECRET", files[0].read_text())
        self.assertNotIn("key", entry["request"])

    def test_zero_results_are_cached_and_reused_as_unknown(self):
        response = {"status": "ZERO_RESULTS", "results": []}
        with patch.object(geo, "fetch_google_response", return_value=response) as fetch:
            self.assertEqual(self.client.geocode("Nowhere"), "unknown")
            self.assertEqual(geo.GoogleGeocoder(self.cache).geocode(" nowhere "), "unknown")
        self.assertEqual(fetch.call_count, 1)

    def test_missing_key_only_fails_on_a_cache_miss(self):
        client = geo.GoogleGeocoder(self.cache)
        with patch.object(geo, "fetch_google_response") as fetch:
            with self.assertRaisesRegex(geo.GeocodingError, "GOOGLE_MAPS_API_KEY"):
                client.geocode("Lisboa")
            fetch.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_first_ranked_result_is_used_and_zero_coordinates_are_valid(self):
        response = success(0, 0)
        response["results"] += success(1, 2)["results"]
        self.assertEqual(geo.coordinates_from_response(response), {"latitude": 0.0, "longitude": 0.0})

    def test_coordinates_are_numeric_finite_and_in_range(self):
        for lat, lon in ((91, 0), (0, -181), (float("nan"), 0), (0, float("inf")), (True, 1), ("38.0", 1)):
            with self.subTest(lat=lat, lon=lon), self.assertRaises(geo.GeocodingError):
                geo.coordinates_from_response(success(lat, lon))
        self.assertEqual(geo.coordinates_from_response(success(-90, 180)), {"latitude": -90.0, "longitude": 180.0})

    def test_invalid_and_error_responses_are_not_cached_or_written_as_unknown(self):
        responses = [
            [], {}, {"status": "OK", "results": []}, {"status": "OK", "results": [{}]},
            {"status": "OK", "results": None}, {"status": "ZERO_RESULTS", "results": [{}]},
            {"status": "REQUEST_DENIED", "results": [], "error_message": "TEST-SECRET"},
            {"status": "OVER_QUERY_LIMIT", "results": []},
            {"status": "OVER_DAILY_LIMIT", "results": []},
            {"status": "NEW_UNKNOWN_STATUS", "results": []},
            success(100, 0),
        ]
        for response in responses:
            with self.subTest(response=response):
                path = self.event(location={"name": "Lisboa"})
                before = path.read_bytes()
                with patch.object(geo, "fetch_google_response", return_value=response):
                    with self.assertRaises(geo.GeocodingError) as raised:
                        geo.enrich_file(path, self.client)
                self.assertNotIn("TEST-SECRET", str(raised.exception))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(self.cache.glob("*.json")), [])

    def test_corrupt_mismatched_or_invalid_cache_fails_without_a_new_request(self):
        query = "lisboa"
        parameters = geo.request_parameters(query)
        path = self.cache / f"{geo.cache_key(parameters)}.json"
        path.parent.mkdir()
        entry = {"version": geo.CACHE_VERSION, "request": parameters, "response": success()}
        cases = ["broken json", json.dumps({}),
                 json.dumps({**entry, "version": 99}),
                 json.dumps({**entry, "request": {"address": "porto", "language": "pt"}}),
                 json.dumps({**entry, "response": {"status": "OVER_QUERY_LIMIT", "results": []}})]
        for content in cases:
            with self.subTest(content=content):
                path.write_text(content)
                with patch.object(geo, "fetch_google_response") as fetch:
                    with self.assertRaisesRegex(geo.GeocodingError, "Invalid cache"):
                        self.client.geocode(query)
                    fetch.assert_not_called()
                self.assertEqual(path.read_text(), content)

    def test_cache_survives_event_write_failure_and_avoids_another_api_call(self):
        path = self.event(location={"name": "Lisboa"})
        write = geo.write_json_atomic
        def fail_event(destination, data):
            if destination == path:
                raise OSError("event write failed")
            write(destination, data)
        with patch.object(geo, "fetch_google_response", return_value=success()) as fetch:
            with patch.object(geo, "write_json_atomic", side_effect=fail_event):
                with self.assertRaises(OSError):
                    geo.enrich_file(path, self.client)
            self.assertNotIn("coordinates", json.loads(path.read_text()))
            geo.enrich_file(path, geo.GoogleGeocoder(self.cache))
            self.assertEqual(fetch.call_count, 1)

    def test_https_request_has_expected_parameters_and_timeout(self):
        response = MagicMock(status=200)
        response.read.return_value = json.dumps(success()).encode()
        with patch.object(geo, "urlopen") as open_url:
            open_url.return_value.__enter__.return_value = response
            actual = geo.fetch_google_response({"address": "Belém, PT", "language": "pt"}, "TEST-SECRET")
            request = open_url.call_args.args[0]
            query = parse_qs(urlsplit(request.full_url).query)
            self.assertEqual(query, {"address": ["Belém, PT"], "language": ["pt"], "key": ["TEST-SECRET"]})
            self.assertTrue(request.full_url.startswith("https://maps.googleapis.com/maps/api/geocode/json?"))
            self.assertEqual(open_url.call_args.kwargs["timeout"], 30)
            open_url.assert_called_once()
        self.assertEqual(actual, success())

    def test_geocoding_http_404_remains_an_error_not_unknown_coordinates(self):
        response = MagicMock(status=404)
        with patch.object(geo, "urlopen") as open_url:
            open_url.return_value.__enter__.return_value = response
            with self.assertRaisesRegex(geo.GeocodingError, "404"):
                geo.fetch_google_response({"address": "lisboa"}, "TEST-SECRET")
        response.read.assert_not_called()

    def test_http_network_and_bad_json_fail_without_exposing_the_key(self):
        errors = [HTTPError("https://example.com/?key=TEST-SECRET", 403, "Denied", {}, None),
                  HTTPError("https://example.com/?key=TEST-SECRET", 404, "Not found", {}, None),
                  URLError("failed URL includes TEST-SECRET"), TimeoutError("TEST-SECRET")]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with patch.object(geo, "urlopen", side_effect=error) as open_url:
                    with self.assertRaises(geo.GeocodingError) as raised:
                        geo.fetch_google_response({"address": "lisboa"}, "TEST-SECRET")
                    self.assertNotIn("TEST-SECRET", str(raised.exception))
                    open_url.assert_called_once()
        for body in (b"not JSON TEST-SECRET", b"null", b"NaN"):
            response = MagicMock(status=200)
            response.read.return_value = body
            with patch.object(geo, "urlopen") as open_url:
                open_url.return_value.__enter__.return_value = response
                with self.assertRaises(geo.GeocodingError):
                    geo.fetch_google_response({"address": "lisboa"}, "TEST-SECRET")

    def test_cli_stops_at_first_failure_and_preserves_event_files(self):
        first = self.event("a-first", location={"name": "Lisboa"})
        second = self.event("b-second", location=None)
        before = [p.read_bytes() for p in (first, second)]
        env = os.environ.copy()
        env.pop(geo.API_KEY_ENV, None)
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), str(self.root / "events"),
                                 "--cache-dir", str(self.cache)], text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("a-first/data.json", result.stderr)
        self.assertEqual([p.read_bytes() for p in (first, second)], before)

    def test_cli_completes_offline_with_existing_values_and_cached_requests(self):
        with patch.object(geo, "fetch_google_response", return_value=success()):
            self.client.geocode("Lisboa")
        self.event("cached", location={"name": "Lisboa"})
        self.event("missing", location=None)
        self.event("skipped", coordinates="unknown")
        env = os.environ.copy()
        env.pop(geo.API_KEY_ENV, None)
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), str(self.root / "events"),
                                 "--cache-dir", str(self.cache)], text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Updated 2; skipped 1; cache hits 1; API requests 0.", result.stdout)

    def test_non_object_events_and_nonstandard_json_raise(self):
        path = self.event()
        for content in ("[]", "null", '{"location": NaN}'):
            path.write_text(content)
            with self.subTest(content=content), self.assertRaises(ValueError):
                geo.enrich_file(path, self.client)
            self.assertEqual(path.read_text(), content)


if __name__ == "__main__":
    unittest.main()
