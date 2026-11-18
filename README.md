# portugal-running-data
repo with scraper for the portugal running calendar data

| Filename                                                      | Source Script                                                 | Optional                                                      | Description                                                   |
| ------------------------------------------------------------- | ------------------------------------------------------------- | ------------------------------------------------------------- | ------------------------------------------------------------- |
| `lastmod`                                                     | `setup-directories`                                           | no                                                            | last modification time extracted from the sitemap file        |
| `page.html`                                                   | `fetch-page`                                                  | no                                                            | event page from portugalrunning.com                           |
| `id`                                                          | `extract-id`                                                  | no                                                            | event numeric id from wordpress                               |
| `data.json`                                                   | `fetch-data`                                                  | no                                                            | json file with some event data                                |
| `ics`                                                         | `fetch-ics`                                                   | no                                                            | calendar file with location, date and other event information |
| `location`                                                    | `fetch-location`                                              | yes                                                           | location data for the event                                   |
| `location-input`                                              | `fetch-location`                                              | yes                                                           | hash of the normalized ICS location used by the location cache |
| `image`                                                       | `fetch-image`                                                 | yes                                                           | cover image for the event                                     |
| `date`                                                        | `extract-date`                                                | no                                                            | event date extracted from the ics file                        |
| `oneline-description`                                         | `fetch-oneline-description`                                   | yes                                                           | ai generated one line description                             |
| `oneline-description-input`                                  | `fetch-oneline-description`                                   | yes                                                           | hash of visible description text used by the summary cache    |
| `categories`                                                  | `extract-categories`                                          | no                                                            | event categories                                              |
| `circuits`                                                    | `extract-circuits`                                            | no                                                            | event circuits                                                |

## `fetch-sitemap`
this script fetches the sitemap that contains a list of event page urls and the last modification date

## `fetch-pages`
this script will fetch any missing pages or outdated pages by looking at the lastmod file.

## `extract-ids`
this script will extract the event ids from the page.html file. this id can be used to later fetch other data related to this event.

## `fetch-ics`
this script uses the event id and fetches its ics file.

## `fetch-data`
this script uses the event id to fetch some event data in json format.

## `fetch-images`
some events have a main image in the json data file, this script will fetch that image.

## `extract-organizer`
this script extracts the organizer from the class list in the json data file, if one exists.

## `extract-categories`
this script extracts a list of categories from the class list in the json data file.

## expensive artifact caching

when a sitemap `lastmod` changes, `setup-directories` invalidates source files and locally derived artifacts but preserves `location`, `oneline-description`, and their input hashes.

`fetch-location` only calls Google Geocoding when the normalized ICS location changes. `fetch-oneline-description` ignores HTML, style, script, and whitespace-only changes and only calls OpenRouter when the visible description text changes. Existing cached outputs without an input hash are adopted on their first run.

## sequential HTTP probe

`probe_sitemap.py` is a standalone Python 3.9+ script (standard library only). It
fetches the event sitemap, then downloads every listed URL in sitemap order:

```sh
python3 -u probe_sitemap.py --output /tmp/portugal-running-probe-$(date -u +%Y%m%dT%H%M%SZ)
```

- Uses the Chrome User-Agent shown in the earlier HTTP tests; no cookies, proxy,
  retries, or cache-busting parameters. TLS certificates are verified.
- Starts requests at least one second apart, with no parallelism. Redirects count
  as requests and follow the same rate limit (maximum ten redirects per fetch).
- Stops on the first HTTP error, unexpected status, network error, truncated body,
  or invalid sitemap. The failing response is saved too. Exit status is 0 for
  completion, 1 for failure, and 130 for an interrupted run.
- Does not modify `events/`, commit data, or deploy the website.
- Requires a new output directory for each run. Options: `--sitemap`, `--interval`
  (minimum 1 second), `--timeout` (socket timeout, default 30 seconds), and
  `--user-agent`. Sitemap indexes are not supported; provide a `urlset` sitemap.

Output files:

- `000001.http`, etc.: response status line, headers (including duplicates), then
  a blank line and the response body bytes. Responses are streamed to disk; partial
  bodies are retained on failure. No HTTP response means the file is empty.
- `requests.jsonl`: one record per request with URL, status, headers, timestamps,
  duration, body offset/size, response filename, and any transport error.
- `urls.json`: the ordered URLs extracted from the sitemap.
- `summary.json`: live state, request counts, completed page count, and last request;
  includes the failure reason and finish timestamp when the probe stops.

Request counts include the sitemap and redirects, not only event pages. A failure
is not necessarily an IP block: inspect the saved status and body. Cache-hit
responses may also affect the result, so the response headers are retained.

To run detached on a systemd host, copy the script there, then:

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

The process survives SSH disconnects but does not automatically restart on failure
or reboot. Use `systemctl status portugal-running-probe-<run>` to check it,
`tail -f /root/portugal-running-probe/logs/<run>.log` to follow progress, and
`systemctl stop portugal-running-probe-<run>` to stop it. SIGTERM records an
interrupted run in `summary.json`.

Tests (local mock HTTP server; no requests to Portugal Running):

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```
