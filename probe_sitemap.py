#!/usr/bin/env python3
"""Fetch a sitemap and its pages sequentially, recording every HTTP response.

No retries or cache-busting. Redirects are recorded and rate-limited too.
A failure stops the entire run; results are written only to the output directory.
"""

import argparse
import http.client
import json
import signal
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_SITEMAP = "https://www.portugalrunning.com/ajde_events-sitemap.xml"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class ProbeFailure(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Probe:
    def __init__(self, output, sitemap=DEFAULT_SITEMAP, interval=1.0,
                 timeout=30.0, user_agent=DEFAULT_USER_AGENT):
        self.output = Path(output)
        # Never overwrite or mix results from an earlier run.
        self.output.mkdir(parents=True, exist_ok=False)
        self.interval = interval
        self.timeout = timeout
        self.headers = {"User-Agent": user_agent, "Accept-Encoding": "identity"}
        # Direct requests only; do not silently inherit shell proxy settings.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        self.next_request_at = 0.0
        self.summary = {
            "state": "running", "started_at": timestamp(),
            "sitemap": sitemap, "interval_seconds": interval,
            "timeout_seconds": timeout, "request_headers": self.headers,
            "requests_attempted": 0, "successful_responses": 0,
            "pages_completed": 0, "total_pages": None,
        }
        self.save_summary()

    def save_summary(self):
        temporary = self.output / "summary.json.tmp"
        temporary.write_text(json.dumps(self.summary, indent=2) + "\n")
        temporary.replace(self.output / "summary.json")

    def request(self, url, kind):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ProbeFailure(f"Invalid HTTP URL: {url!r}")
        if parts.username is not None or parts.password is not None:
            raise ProbeFailure("URLs containing credentials are not supported")

        delay = self.next_request_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        started = time.monotonic()
        self.next_request_at = started + self.interval
        self.summary["requests_attempted"] += 1
        number = self.summary["requests_attempted"]
        filename = f"{number:06d}.http"
        record = {
            "number": number, "kind": kind, "url": url,
            "started_at": timestamp(), "request_headers": self.headers,
            "status": None, "headers": [], "response_file": filename,
            "body_offset": None, "body_bytes": 0, "error": None,
        }
        try:
            with (self.output / filename).open("wb") as destination:
                request = urllib.request.Request(url, headers=self.headers)
                try:
                    response = self.opener.open(request, timeout=self.timeout)
                except urllib.error.HTTPError as error:
                    # HTTP errors still have response headers and a body to save.
                    response = error
                with response:
                    record["status"] = response.status
                    record["headers"] = list(response.headers.raw_items())
                    version = getattr(response, "version", None)
                    if version is None:
                        version = getattr(getattr(response, "fp", None), "version", 11)
                    protocol = {10: "HTTP/1.0", 11: "HTTP/1.1"}.get(version, "HTTP")
                    head = f"{protocol} {response.status} {response.reason}\r\n"
                    head += "".join(f"{key}: {value}\r\n" for key, value in record["headers"])
                    destination.write((head + "\r\n").encode("iso-8859-1", errors="replace"))
                    record["body_offset"] = destination.tell()
                    try:
                        while chunk := response.read(65536):
                            destination.write(chunk)
                            record["body_bytes"] += len(chunk)
                    except http.client.IncompleteRead as error:
                        destination.write(error.partial)
                        record["body_bytes"] += len(error.partial)
                        raise
                    expected = response.headers.get("Content-Length")
                    if expected is not None and record["body_bytes"] != int(expected):
                        raise ProbeFailure("Truncated response body (Content-Length mismatch)")
        except (OSError, ValueError, http.client.HTTPException, ProbeFailure) as error:
            record["error"] = f"{type(error).__name__}: {error}"
        except KeyboardInterrupt:
            record["error"] = "Interrupted during request"
            raise
        finally:
            record["duration_seconds"] = round(time.monotonic() - started, 3)
            with (self.output / "requests.jsonl").open("a") as log:
                log.write(json.dumps(record) + "\n")
            if record["error"] is None and record["status"] is not None and 200 <= record["status"] < 300:
                self.summary["successful_responses"] += 1
            self.summary["last_request"] = record
            self.save_summary()
            print(f"{number:06d} {kind} HTTP {record['status']} {url}"
                  f"{': ' + record['error'] if record['error'] else ''}", flush=True)

        if record["error"]:
            raise ProbeFailure(f"Request {number} failed: {record['error']}")
        if not (200 <= record["status"] < 300 or record["status"] in REDIRECT_STATUSES):
            raise ProbeFailure(f"Request {number}: HTTP {record['status']} for {url}")
        return record

    def fetch(self, url, kind):
        for hop in range(11):
            record = self.request(url, kind)
            if record["status"] not in REDIRECT_STATUSES:
                return record
            location = next((v for k, v in record["headers"] if k.lower() == "location"), None)
            if not location:
                raise ProbeFailure(f"Redirect without Location: {url}")
            if hop == 10:
                raise ProbeFailure(f"Too many redirects: {url}")
            url = urllib.parse.urljoin(url, location)

    def run(self):
        exit_code = 0
        try:
            sitemap = self.fetch(self.summary["sitemap"], "sitemap")
            with (self.output / sitemap["response_file"]).open("rb") as source:
                source.seek(sitemap["body_offset"])
                root = ET.fromstring(source.read())
            if root.tag.rsplit("}", 1)[-1] != "urlset":
                raise ProbeFailure("Expected a URL sitemap (urlset), not a sitemap index or HTML")
            urls = []
            for entry in root.findall("{*}url"):
                location = entry.find("{*}loc")
                if location is None or not (location.text or "").strip():
                    raise ProbeFailure("Sitemap entry has no URL")
                urls.append(location.text.strip())
            if not urls:
                raise ProbeFailure("Sitemap contains no URLs")
            self.summary["total_pages"] = len(urls)
            (self.output / "urls.json").write_text(json.dumps(urls, indent=2) + "\n")
            self.save_summary()
            print(f"Sitemap contains {len(urls)} URLs; downloading in sitemap order.", flush=True)
            for url in urls:
                self.fetch(url, "page")
                self.summary["pages_completed"] += 1
                self.save_summary()
            self.summary["state"] = "completed"
        except KeyboardInterrupt:
            self.summary.update(state="interrupted", failure="Stopped by signal/keyboard interrupt")
            exit_code = 130
        except Exception as error:
            self.summary.update(state="failed", failure=f"{type(error).__name__}: {error}")
            exit_code = 1
        finally:
            self.summary["finished_at"] = timestamp()
            self.save_summary()
            print(json.dumps(self.summary, indent=2), flush=True)
        return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sitemap", default=DEFAULT_SITEMAP)
    parser.add_argument("--output", type=Path, required=True, help="New directory for this run")
    parser.add_argument("--interval", type=float, default=1.0, help="Minimum seconds between request starts (>= 1)")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    args = parser.parse_args()
    if not 1 <= args.interval < float("inf") or not 0 < args.timeout < float("inf"):
        parser.error("interval must be finite and >= 1; timeout must be finite and > 0")

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        probe = Probe(args.output, args.sitemap, args.interval, args.timeout, args.user_agent)
    except FileExistsError:
        parser.error(f"Output directory already exists: {args.output}")
    return probe.run()


if __name__ == "__main__":
    raise SystemExit(main())
