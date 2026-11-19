# Google geocoding cache

Keep this directory and its generated `*.json` entries in Git. The coordinate
script does not automatically stage or commit files.

Each filename is a SHA-256 hash of the normalized, non-secret request, API
endpoint, and cache version. Each entry contains:

- `version`: cache schema version.
- `request`: normalized address and response language (never the API key).
- `response`: Google's successful `OK` or `ZERO_RESULTS` JSON response.

Both successful coordinates and no-match results are reused across events and
runs. Cache hits require neither a network connection nor an API key. Entries do
not expire automatically; delete a specific entry to request a fresh lookup.
Errors and malformed responses are never cached. A corrupt or mismatched cache
entry stops the script rather than silently issuing another paid request.

Run one coordinate-enrichment process at a time. Writes are atomic, but concurrent
processes are not coordinated and could both request an uncached address.
