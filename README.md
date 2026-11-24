# Portugal Running data

HTML-based event extraction from locally saved pages. The legacy API scraper and
its dataset have been removed; their history remains in Git.

- [`download-pages.py`](download-pages.py): sitemap/lastmod-aware download and complete event refresh.
- [`with-proxy.py`](with-proxy.py): run a command through a temporary private SSH SOCKS proxy.
- [`with-hetzner.py`](with-hetzner.py): allocate a tagged VM, pin SSH keys, run the proxy, delete the VM; also clean up expired owned VMs.
- [`OPERATIONS.md`](OPERATIONS.md): credentials, VM lifecycle, cleanup, and production rollout.
- [`http_client.py`](http_client.py): shared proxy-aware HTTP transport and request rate limiter.
- [`extract.py`](extract.py): extract each `events/<slug>/page.html` into a sibling `data.json`.
- [`subevents.py`](subevents.py): race-card/pricing parsers, validated dates, and free-text start times.
- [`extract-coordinates.py`](extract-coordinates.py): cached Google geocoding enrichment.
- [`extract-images.py`](extract-images.py): download cover/poster images, skipping existing files.
- [`extract-regulations.py`](extract-regulations.py): archive linked regulations as-is, skipping existing files.
- [`location-cache/`](location-cache/): Git-friendly geocoding response cache.
- [`EVENT_FIELDS.md`](EVENT_FIELDS.md): extracted fields, sources, and remaining work.
- [`probe_sitemap.py`](probe_sitemap.py): sequential HTTP probe.
- [`tests/test_probe_sitemap.py`](tests/test_probe_sitemap.py): probe regression tests.

## Sync pages and all event artifacts

Run the complete pipeline through the existing remote machine (load
`GOOGLE_MAPS_API_KEY` via `.envrc`/`pass` for uncached locations):

```sh
uv run --no-project --with-requirements requirements.txt \
  python with-proxy.py --host root@2.29.208.212 -- \
  python download-pages.py
```

Or, after installing `requirements.txt`, use the Python commands directly.
The updater fetches and validates the entire sitemap, then processes events in
sitemap order: page → HTML extraction → coordinates → images → regulations.
It saves the original validated XML bytes at `events/sitemap.xml`, including repeated rows.
Exact repeats (same URL and same `lastmod` text) produce a warning and one event refresh at most.
If one slug maps to distinct URLs or timestamps, the updater logs each variant and leaves
that event untouched. The rest of the pass can checkpoint, but the conflict blocks release.
Malformed entries still stop the pass before the sitemap or event directories are changed.

- `events/<slug>/lastmod` contains the sitemap’s exact lastmod text. A matching
  marker with complete required artifacts skips that event, without fetching its
  page or running extraction again.
- A changed/missing marker or missing required output triggers a **fresh rebuild**.
  Nothing from the old event directory is reused. The shared `location-cache/`
  remains outside `events/` and can satisfy geocoding without another API call.
- Rebuilding happens in a temporary directory. After all required stages succeed,
  the fresh directory is published. A completion stamp is written only if no optional
  asset remains deferred. The entire old directory
  is then deleted, including obsolete/unknown artifacts. A failed refresh leaves
  the previous event and marker untouched; failed new events are not published.
  A downloaded page that fails extraction/enrichment is copied to a reported
  temporary HTML snapshot for debugging before the failed staging directory is removed.
  If directory publication/rollback cannot finish, any old backup is retained
  and its path reported rather than silently deleted.
- Event-page HTTP 404s are reported and skipped; any old event and marker remain
  untouched, and the page can be attempted again on a later run. Asset HTTP 403 and 404 responses
  are logged and recorded as described below; neither blocks a website release. Regulations are archived byte-for-byte,
  including unreadable HTML and malformed PDFs; content readability does not block completion.
- A failed event page, HTML extraction, image or regulations file is reported by
  slug and stage. The updater continues with the next event but exits nonzero
  after the pass if any such refresh failed. The job pushes completed event
  directories and paid cache entries before exiting; it never builds or deploys
  the calendar on partial success. The next pass retries unfinished events.
  Sitemap, shared geocoding/cache, filesystem and publication errors still stop
  the pass immediately. Events absent from the sitemap are not deleted.
- Requests are sequential, at least one second apart (including retries and
  redirects), with verified TLS. The updater retries failed sitemap, page, image
  and regulation GETs up to **three times**, after **2, 4, and 8 seconds**, on
  connection loss, timeouts, interrupted reads, or HTTP 408/429/500/502/503/504.
  A longer valid `Retry-After` takes precedence; over 120 seconds the run stops
  rather than retrying too soon. Each retry starts the transfer from byte zero.
  Paid geocoding, standalone commands, 404s, TLS/validation and filesystem
  failures are not retried. For optional images and regulation documents only, an
  exhausted network connection error or timeout is a warning: the event publishes
  with the other assets, without a partial file, fake HTTP status, or completion
  stamp. The next pass retries the event, even with unchanged sitemap lastmod.
  This does not excuse TLS, unexpected HTTP statuses, corrupt bodies or disk errors.
  A per-events-directory lock prevents simultaneous updater runs. Do not run the
  standalone extractors concurrently with an updater.

Useful options:

```sh
python download-pages.py --dry-run                 # fetch sitemap, print plan, write nothing
python download-pages.py --event 10km-coronado       # repeat --event to select several slugs
python download-pages.py --force --event 10km-coronado # rebuild after parser/schema changes
python download-pages.py --events-dir /path/to/events --cache-dir /path/to/location-cache
```

Use those options after `python download-pages.py` in the SSH-proxy command too.
`--sitemap`, `--interval` (minimum 1), and `--timeout` are configurable.
Existing imported snapshots do **not** have completion markers: the first full
sync will rebuild them, not assume they were fully extracted. Unsupported source
formats, other HTTP errors, and invalid images still fail hard; a proxy does not
remove those validation errors. Regulation contents, unlike event metadata and images,
are saved as-is without parsing, repairing, or rejecting them.

### Proxy configuration and lifecycle

`download-pages.py --proxy URL` overrides `PORTUGAL_RUNNING_PROXY`. Without either,
project HTTP clients connect directly; ambient `HTTP_PROXY`/`NO_PROXY` settings
are deliberately not used. HTTP, HTTPS, SOCKS5 and SOCKS5h proxies are supported
with an explicit host/port. Prefer **SOCKS5h** so DNS is resolved remotely.

```sh
PORTUGAL_RUNNING_PROXY=socks5h://127.0.0.1:1080 python download-pages.py
# The same variable applies to the standalone network enrichment scripts:
PORTUGAL_RUNNING_PROXY=socks5h://127.0.0.1:1080 python extract-images.py events/cdm-beer-mile
```

`with-proxy.py` starts `ssh -D` bound only to `127.0.0.1`, verifies a SOCKS handshake,
then sets proxy variables for its child. It needs SSH key access and an already
verified host key; it does not disable host-key checks, forward the SSH agent,
install a proxy daemon, or expose a public listener on the remote machine.
The tunnel is closed on normal exit, command failure, and handled interruptions.
If SSH dies, the child is stopped; project clients never silently retry directly.
Use foreground commands. Other tools must honor the supplied proxy variables;
this is not a system-wide VPN or firewall. No cleanup code can run after SIGKILL.

All project HTTP calls, including Google geocoding, use the selected proxy and
keep end-to-end TLS validation. Proxy/API credentials are not printed in transport
errors. The standalone coordinate, image, and regulation CLIs share one HTTP
client for the entire command, with at least one second between request starts
(including redirects). Existing coordinates/assets and matching negative-cache
markers still require no requests. The diagnostic `probe_sitemap.py` remains a
separate, direct-only tool.

`with-hetzner.py run` implements that lifecycle using `HCLOUD_TOKEN`, loaded from
`pass` by `.envrc`. Server type and location must be supplied explicitly. It creates
per-run SSH keys, pins the VM host key through cloud-init, waits for readiness,
runs the existing proxy wrapper, and deletes only its owned VM in `finally`.
The existing `2.29.208.212` machine is never created or deleted by this tool.
See [operations](OPERATIONS.md) before creating a billable VM, especially the
independent expired-VM cleanup needed after SIGKILL or machine loss.

## Extract saved pages

```sh
python3 -m pip install -r requirements.txt
python3 extract.py                 # recursively process events/**/page.html
python3 extract.py /path/to/events # use a different input directory
```

Extraction is offline. Each input is parsed once, then small `extract_*` functions
read individual fields from the parsed `HtmlPage`. Missing scalar fields are
`null`; missing lists are `[]`. Output uses UTF-8, readable indentation, and
stable ordering. Re-running replaces `data.json` atomically without changing HTML.
The command **stops on the first error**, reporting the input path, field, and
problem. A failed page leaves its previous output untouched; previously completed
pages are not rolled back.

### Extraction philosophy

Missing optional data is different from invalid data. Missing fields may be
`null`/`[]`; malformed present values, ambiguous metadata, unknown taxonomy slugs,
and unsupported layouts/conditions must raise errors. Do not catch errors to
silently omit a field or substitute another source. Add an explicit parser and a
regression test when a new format is encountered.

Recognized pricing cutoffs have **until** or **after**, or **both** for an inclusive
`start a end` range. Undated, relative, capacity, and eligibility conditions retain
the complete price/note with `until: null` and `after: null`. Ranges preserve the source start date and
set `after_inclusive: true`; literal “após” cutoffs remain exclusive. A cutoff may
also be explicit in the phase label, e.g. `Até 18 de Outubro: ... (18/10/2026)`;
conflicting labels/dates still raise.

`price` is the source text, not a normalized numeric amount: for example,
`"10.00 € + 1 bem alimentar"`, `"Gratuito"`, or `"10,00 USD"`. There is no separate
`currency` field. Currency symbols, punctuation, and additional requirements are
retained; only HTML whitespace is normalized. Date conditions remain structured.
Nested parentheses and pipes inside notes remain text. Missing phase labels,
including the source's `: 16 €` formatting, become `name: null`; empty prices and
invalid/conflicting explicit dates still raise. Shared-month ranges such as
`06 a 08/11/2026` and `de 21/09 a 18/10` are supported.

Additional date qualifiers/clock precision retain the full price text and null
boundaries, after validating the explicit calendar dates/times. For example,
`10 € (até 01/12 (s/ t-shirt))` is kept intact. This never hides an impossible date
or an explicitly conflicting cutoff. Each event also has an ordered `faq` list of
plain-text question/answer pairs (empty if absent), separate from the introduction.
All 2,599 pages in the audited archive passed offline extraction; fresh pages and
transport failures can still stop a live update.
To inspect a supported example independently:

```sh
python3 extract.py events/meia-maratona-descobrimentos
```

To debug a single field:

```python
from pathlib import Path
from extract import parse_html, extract_date

page = parse_html(Path("events/corta-mato-escolar-tomar/page.html").read_text(encoding="utf-8"))
print(extract_date(page))
```

See [event fields](EVENT_FIELDS.md#current-datajson) for the current output schema.
It is a new schema, not a drop-in replacement for the old WordPress API response.

## Enrich coordinates

Install `requirements.txt` for the shared HTTP/proxy transport. Provide the same
`GOOGLE_MAPS_API_KEY` environment variable as the old scraper; with the previous
password-store setup:

```sh
export GOOGLE_MAPS_API_KEY="$(pass show google.com/google-maps-key)"
python3 extract-coordinates.py
# Or restrict the input directory:
python3 extract-coordinates.py events/meia-maratona-descobrimentos
```

It recursively updates `data.json` files, preserving every other field:

- An existing `coordinates` key is skipped **without modification**, including
  `"unknown"` (or a manually set value). Remove the key to enrich that file again.
- New values are `{"latitude": ..., "longitude": ...}` or `"unknown"` when the
  input location is missing/empty or Google returns `ZERO_RESULTS`.
- The query combines street address, venue/name, locality, region, and country,
  normalizing case, Unicode, whitespace, and duplicate comma-separated parts.
  It uses Google’s first ranked match, like the old scraper. Precision depends on
  the input address and Google’s result; it is not necessarily the starting line.
- `location-cache/<sha256>.json` stores successful and zero-result responses.
  The hash covers the normalized non-secret request, API endpoint, and cache
  version. API keys are never included in the cache request metadata.
- Cache hits need **no API key or network access**. Only a cache miss uses the key.
  `--cache-dir PATH` changes the default cache directory next to the script.
- API/quota/billing errors, invalid coordinates, and corrupt caches stop processing
  rather than becoming `"unknown"`. Requests have a 30-second timeout and no retries.
  Failed pages retain their existing JSON; earlier successful updates remain.

Commit the cache entries alongside the event data; the scripts do not run Git
commands. Entries have no automatic expiry; see [`location-cache/README.md`](location-cache/README.md).
Run only one enrichment process at a time. Run enrichment **after** `extract.py`:
HTML extraction regenerates `data.json`, removing any previous coordinates, but
the persistent cache avoids repeat API calls for unchanged location queries.

## Download images

```sh
python3 -m pip install -r requirements.txt
python3 extract-images.py
# Or process one event:
python3 extract-images.py events/meia-maratona-descobrimentos
```

The script reads the `image` and `images` URLs from each `data.json`; it does not
change JSON, coordinates, or HTML. The primary `image` is the cover, falling back
to the first `images` URL when no primary is supplied. Duplicate URLs are removed.
Files are saved beside `data.json`:

- `cover.webp` (or `.jpg`, `.png`, `.gif`): main/cover image.
- `image-001.<extension>`, `image-002.<extension>`, etc.: additional images in order.

Extensions come from the downloaded image format, not the URL. Images are not
converted or recompressed. Pillow validates the file structure and decodes the
image before it is published atomically. Existing files with a supported extension
are skipped **without a request or overwrite**, even if the source URL changes;
delete the old file to refresh it. Multiple files for the same stem are an error.

Downloads are sequential, with a 30-second request timeout, a 25 MiB per-image
limit, and no retries. HTTP 403/404 responses are skipped and recorded in
`cover.not-found.json` / `image-001.not-found.json`, etc., containing the source
URL and status (no error-page body or fake image). Matching markers skip requests
on subsequent runs. Other HTTP errors, invalid metadata, MIME/type mismatches,
unsupported formats, and truncated/corrupt images stop the script. Failed
transfers leave no final image or temporary files; earlier successful downloads
remain. PNG, JPEG, WebP, and GIF are supported; unknown formats fail hard.

## Download regulations

```sh
python3 -m pip install -r requirements.txt
python3 extract-regulations.py
# Or process one event:
python3 extract-regulations.py events/6-cascatas-trail-running
```

The script reads `regulations_url` from each `data.json` and saves the complete
HTTP 200 response **byte-for-byte**, without parsing, repairing, or validating its
contents. Broken/encrypted PDFs, empty responses, JavaScript-only HTML, fragments,
and HTTP 200 login/error pages are retained as received. Nothing is executed and
embedded links are not followed. Regulations alone may accept a server-issued
cookie during same-origin redirects within one download. Cookies are discarded
on every origin change and before the next download.

Filename hints are `regulations.pdf` or `regulations.html`, based on the response
prefix, MIME type, or URL; unrecognized bodies use `regulations.bin`. These names
do not guarantee a valid document or actual race rules. Mislabeled MIME types or
HTML returned by a PDF link are not rejected. Treat saved files as untrusted
downloads, not safe HTML to embed.

Absent/null URLs are skipped. One existing `.pdf`, `.html`, or `.bin` is skipped
without requests, revalidation, or overwrite; multiple saved regulation files are
an error. `data.json`, coordinates, event HTML, and images remain unchanged.

Downloads still use verified TLS, HTTP(S)-only redirects, one-second request
spacing, a 30-second timeout, a 50 MiB cap, and no automatic retries. HTTP errors
other than 403/404, unsupported transfer encoding, length mismatches, interrupted
transfers, invalid URLs, and filesystem failures stop processing. Complete
responses are published atomically without overwriting existing files.

Old `regulations.invalid-pdf.json` rejection markers no longer suppress downloads
or satisfy updater completeness. A successful download (or real 403/404) removes the
obsolete marker; PDF rejection markers are no longer created.

### Unavailable assets (HTTP 403/404)

For images and regulation documents only, an actual HTTP 403 or 404 logs a
warning and is not a release failure. The filename `*.not-found.json` is retained
for compatibility; its `status` field distinguishes forbidden (403) from not
found (404). It records the exact asset URL, never the error body. Matching markers skip
subsequent requests and satisfy updater completeness. Changed URLs are requested
again, and successful downloads remove old markers. Malformed markers fail.

A changed sitemap `lastmod` or `--force` rebuilds in a fresh directory and retries
missing assets. For standalone downloaders, remove its availability marker to retry. Existing
real files take precedence and are never overwritten. These markers do not mean
an asset was downloaded. Image validation and event metadata parsing remain strict;
the content-validation relaxation applies only to regulations.

## Run the probe

Requires Python 3.9+; no third-party dependencies.

```sh
python3 -u probe_sitemap.py --output /tmp/portugal-running-probe-$(date -u +%Y%m%dT%H%M%SZ)
```

The probe fetches the sitemap and downloads every listed URL in order. It starts
requests at least one second apart, without parallelism or retries. Redirects
are recorded and rate-limited too (maximum ten redirects per fetch).

It stops on the first HTTP error, unexpected status, network error, truncated
body, or invalid sitemap, retaining the failing response. Exit codes: 0 for
completion, 1 for failure, and 130 for interruption.

Requests use a Chrome User-Agent, verified TLS, and no cookies, proxies, or
cache-busting. A failure is not necessarily an IP block: inspect the response.
Cache hits can affect the results; counts include the sitemap and redirects.

Options: `--sitemap`, `--output` (required; new directory), `--interval` (minimum
1 second), `--timeout` (socket timeout; default 30 seconds), and `--user-agent`.
Provide a URL sitemap (`urlset`), not a sitemap index.

### Output

- `000001.http`, etc.: status line, response headers, blank line, and body bytes.
  Partial bodies are retained; the file is empty if no HTTP response arrived.
- `requests.jsonl`: request URLs, headers, status codes, timestamps, durations,
  response filenames, body offsets/sizes, and transport errors.
- `urls.json`: ordered sitemap URLs.
- `summary.json`: live progress, counters, last request, and final outcome.

No Git commits, data publication, or website deployment are performed by the probe.

## Run in the background

Copy `probe_sitemap.py` to `/root/portugal-running-probe/` on a systemd host:

```sh
base=/root/portugal-running-probe
run=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$base/logs" "$base/runs"
systemd-run --unit="portugal-running-probe-$run" \
  --property=Restart=no \
  --property="StandardOutput=append:$base/logs/$run.log" \
  --property=StandardError=inherit \
  /usr/bin/python3 -u "$base/probe_sitemap.py" --output "$base/runs/$run"
```

It survives SSH disconnects but does not restart automatically after failure or
reboot. Monitor with `systemctl status portugal-running-probe-<run>` and
`tail -f /root/portugal-running-probe/logs/<run>.log`. Stop with
`systemctl stop portugal-running-probe-<run>`; SIGTERM records an interrupted run.

## Tests

Extractor tests use small HTML fixtures; probe tests use a local mock HTTP server;
coordinate/image/regulations tests mock HTTP responses. No tests contact external sites:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

The Kubernetes scraper now uses `download-pages.py` through an ephemeral proxy,
with independent hourly orphan cleanup. Website build/deployment is disabled by
default until the calendar is ready (`PORTUGAL_RUNNING_BUILD_CALENDAR=1` opts in).
See [OPERATIONS.md](OPERATIONS.md) for rollout status and remaining validation.
