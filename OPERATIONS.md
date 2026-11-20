# Running and deploying the pipeline

## Credentials

`.envrc` loads values from `pass`, never literal keys:

- `GOOGLE_MAPS_API_KEY`: `google.com/google-maps-key`
- `HCLOUD_TOKEN`: `hetzner.com/portugal-run-calendar/api-key`

Run `direnv allow` after reviewing the file, or `source .envrc` in Bash. Do not use
shell tracing when loading credentials. Hetzner needs a read/write project token;
Google is needed only for uncached locations. No token is sent to the proxy VM,
written into cloud-init, or recorded in event/cache metadata. The child command
receives Google credentials but not `HCLOUD_TOKEN`.

## Existing proxy (no new VM)

```sh
uv run --no-project --with-requirements requirements.txt \
  python with-proxy.py --host root@2.29.208.212 -- \
  python download-pages.py
```

Use `--event SLUG` for a pilot, or `--dry-run` to fetch only the sitemap and print
a plan. An unchanged completed event is skipped. Fresh builds replace the entire
event directory only after all required stages finish (recorded image/regulation HTTP 403/404 responses are
accepted, and regulation contents are saved as-is). Failed fresh HTML is retained in a
reported temporary snapshot; the old event remains untouched.

## Ephemeral Hetzner VM — billable

Select a server type/location available in your project; there is no automatic
fallback to a more expensive server or another region. Example configuration:

```sh
uv run --no-project --with-requirements requirements.txt \
  python with-hetzner.py run --server-type cx23 --location hel1 \
  --max-runtime 21600 -- python download-pages.py
```

This creates **one billable VM plus its automatically allocated IPv4 address**.
It uses the official Hetzner Cloud API over verified HTTPS. API requests have a
30-second timeout and no write retries; an ambiguous create failure is reconciled
by its unique run label, not by creating another VM. The control-plane client
ignores proxy environment settings so cleanup does not depend on the VM.

The default image is Ubuntu 24.04. Cloud-init installs per-run SSH public/client
and private/host keys generated locally; the client private key never leaves the
local temporary directory. The pinned host key is verified before the command
runs: no `ssh-keyscan`/TOFU, disabled host-key checks, or agent forwarding. Pinned
per-run identities do not consult the local SSH agent either. Bootstrap clears
Hetzner's forced initial root-password change so PAM permits key-based commands;
password and keyboard-interactive SSH authentication remain disabled. Bootstrap
creates the root-owned `/run/sshd` directory before testing the daemon config,
even if systemd socket activation has not started sshd yet. The
only SOCKS listener is on local loopback. No public proxy daemon is installed.
An optional `--firewall-id` attaches an existing firewall without creating or
deleting it. Allow inbound SSH from the runner and outbound DNS/HTTP(S).

Startup is bounded by `--startup-timeout` (default 300 seconds). The command is
bounded by `--max-runtime` (default six hours, maximum 24 hours). Child exit status
is preserved; errors, handled interrupts, and timeout paths attempt teardown.
Automatically allocated IPv4 is checked/configured for deletion with the VM.
The VM is deleted only after rechecking the reserved owner/run/name labels, and
its disappearance is confirmed. Cleanup failure is a nonzero result with a
recovery warning. Temporary SSH keys are removed locally.

## Independent orphan cleanup is mandatory before unattended use

`finally` cannot run after SIGKILL, loss of the runner, or a provider outage.
Labels are **not** a Hetzner automatic-expiry feature. Run this from an independent
scheduled job (not from the VM or only from the scraping Pod):

```sh
# Read-only preview:
python with-hetzner.py cleanup
# Delete expired, owned proxies:
python with-hetzner.py cleanup --apply
```

Deletion requires `managed-by=portugal-running-proxy`, a valid unique `run-id`,
the exact generated `pr-proxy-<run-id>` name, and an expired `expires-at` epoch.
Do not reuse these reserved labels/names on unrelated servers. Expiry covers
startup + maximum command runtime + ten minutes of teardown grace. Failed API
cleanup may leave a billable VM: inspect the console immediately rather than
assuming a log message means deletion succeeded. If tokens/API access are broken,
repair them or delete the specifically identified VM manually.

## Production integration

In the infrastructure repository:

- `kubernetes/jobs/portugal-running.sh` installs Python dependencies into a venv,
  runs the pipeline, and pushes completed events plus the paid geocoding cache
  before checking the scraper exit status. An event-local failure is logged as
  `Event failed: <slug>: <stage>: ...`; the rest of the sitemap is still processed.
  Failed events keep their previous version (or stay unpublished); retry them on
  the next pass. Any failed refresh makes the Job fail and blocks the website build
  and deployment, even if the data checkpoint was pushed successfully.
  The daily CronJob explicitly opts into the redesigned website with
  `PORTUGAL_RUNNING_BUILD_CALENDAR=1` and `PORTUGAL_RUNNING_CALENDAR_BRANCH=main`.
  A release requires valid event data, not every optional file. Image/regulation HTTP
  403/404 responses are recorded. An exhausted asset connection error or timeout
  logs the slug and asset, omits the failed file, and publishes without a completion
  stamp so the next sync retries. Neither outcome blocks a release. Event-page,
  sitemap, geocoding, TLS, validation and filesystem failures still block deployment.
  It builds the exact data commit pushed by that run, then verifies the served
  `events.json` checksum on `prod`. Unset the opt-in or set it to `0` for scraper-only mode.
- The default VM configuration is `cx23` / `hel1`, configurable through
  `HCLOUD_SERVER_TYPE` / `HCLOUD_LOCATION`. Set `PORTUGAL_RUNNING_SSH_HOST` to use an
  existing verified SSH host instead. Dependency installation and Git require
  ordinary runner connectivity; only the acquisition command uses the proxy.
- `kubernetes/jobs/portugal-running-proxy-cleanup.sh` runs independent cleanup at
  minute 17 hourly. A shallow sparse clone checks out only root-level code, not
  the HTML dataset/history. The workspace image already provides Python and requests.
- The job generator supports `#@failfast` and `#@deadline` so these safety settings
  survive regeneration. Shell tracing is disabled (the bootstrap handles SSH
  secrets), and sensitive kubectl arguments are omitted from failure exceptions.
  The generated `kubernetes/jobs.yaml` and both CronJobs were updated in namespace
  `jobs` on `citadel` on 2026-11-19. The scraper runs daily at 06:00 UTC; independent
  cleanup runs hourly. Other Kubernetes resources were not applied.

In the calendar repository:

- `scripts/html-event.ts` adapts the new `data.json` and actual saved image files.
  `scripts/build-data.ts` retains legacy snapshot support for migration.
- Plain descriptions are escaped and converted to paragraphs before the existing
  HTML renderer sees them. Missing/404 images are not emitted as broken remote URLs.
- Calendar dates are not timezone-shifted. Unknown coordinates and unavailable
  district codes stay null; no districts are guessed. Freshness uses a sitemap
  marker when available, then HTML modification metadata, otherwise an empty
  unknown value. Bare `page.html`-only archive directories are skipped with an
  explicit count, not published as fake events. Missing `data.json` beside a
  completion stamp/other artifacts, and malformed metadata, still fail the build.
  This accommodates retained historical inputs and approved page-404 skips;
  the production job still refuses deployment after any fatal sync failure.
- Set `PORTUGAL_RUNNING_DATA_DIR` to use a different dataset directory. The default
  remains the calendar repository's data submodule.

A bounded live `cx23` / `hel1` pilot passed: proxy egress matched the allocated VM,
a full event refresh downloaded HTML/image/regulations using cached coordinates,
and a second run skipped the unchanged event with only a sitemap request. The
wrapper exited zero; separate API checks confirmed deletion of both the VM and
its primary IPv4, and the local SOCKS listener and temporary keys were removed.
The initial failed bootstrap test also cleaned up its VM/IP, before the root
password-expiry fix was applied. Pilot artifacts are separate from `events/`.

The coordinated data/calendar/infrastructure changes were committed and pushed
before deploying the two CronJobs. Existing unrelated working-tree changes were
kept. A manual cleanup Job completed successfully. The first manual scraper Job
updated six events and pushed its checkpoint, then stopped on the explicit
`Partidas: 10:00 e 10:15` schedule at Corrida Fim da Europa. That format and its
entry-limit annotation now have parser support and regression tests. Independent
API checks confirmed that run's VM and primary IPv4 were both deleted. A second
manual run passed that event, skipped the 30 completed records, updated 20 more,
and pushed another checkpoint. It stopped on Corrida Sporting's pricing label
`30 de setembro — kit 1 (sócios / não sócios)`. Qualified cutoff/range labels now
have parser support: the saved Sporting page passes with all three subevents and
nine price phases preserved, alongside regression checks for invalid/conflicting
dates and times. This fix was verified offline; the live job has not been rerun.
Its VM was deleted; no managed proxy VMs or newly allocated primary IPs remained.
All 50 completion stamps pass the updater's completeness checks. The hourly
cleanup also ran successfully at 11:17 UTC, independently of the manual check.

A subsequent standalone extractor run explicitly regenerated Sporting and then
ran all four CLIs against the saved dataset. HTML extraction wrote 105 pages before
stopping at AXtrail's `09:00 (08:30 Final ITRA NL)` start time; Sporting was processed
separately. Coordinates completed for all 427 JSON records (106 enriched, 321
already populated), using 38 cache hits and 68 paid API requests; those responses
were saved in `location-cache/`. Images completed with 378 downloads. Regulations
saved 23 documents before stopping at `corrida-sempre-mulher-outubro`, whose linked
HTML has no readable text; a targeted Sporting run saved its regulations as well.
Neither failure was bypassed, and no completion stamps were advanced.

During that run, the standalone CLIs were found to create an unpaced client per
request. They now share a one-second rate-limited client for each whole command,
with regression tests covering redirects, proxy use, and cleanup on errors.
The coordinator was paused before regulations while this was corrected; the image
command had already completed. Rechecks skipped all 427 coordinate records and
all 499 image outcomes without network access. The existing SSH proxy was used;
no VM was allocated. The full run was not a successful complete extraction.

The subsequent policy update preserves start times as free text (including
AXtrail's qualified start), leaving interpretation to consumers. Regulations are
now archived byte-for-byte, including unreadable HTML and bad PDFs, rather than
rejected for content. Legacy PDF-rejection markers no longer satisfy completeness
or suppress a new download. Transport failures, size limits, and image/metadata
validation remain enforced. AXtrail, Corrida Fim da Europa, and Vortex were
regenerated with free-text starts. The next regulation pass saved 28 raw documents,
including the previously unreadable HTML, then stopped on a real connection error
at `last-man-standing`. Targeted migration saved the remaining three previously
rejected PDFs. All seven legacy rejection markers are now gone, all 50 existing
completion stamps remain valid, and no VM was allocated.

The next offline refresh regenerated all 2,599 saved pages after the date,
pricing, results-only, regulation-link and description fixes. All metadata
matched an independent re-extraction. Of those pages, 818 had FAQs (4,054
question/answer pairs); all 428 existing coordinate values were preserved.
The offline pass did not write `lastmod` or imply successful enrichment. The
New York Marathon qualifier page subsequently downloaded through the existing
proxy using cookies scoped to same-origin redirects within that single download.

In the release rollout, a separate build-only Kubernetes Job exported the redesigned
calendar and checked that the built nginx image contained the exact `events.json`
for all 2,600 checkpoint records. It did not push an image or touch production.
When calendar `main` advanced to the redesign, the first manual scrape was
stopped gracefully; it pushed 31 completed updates (151 skipped), checkpoint
`353e13242`, and deleted its proxy. The final release Job uses calendar `main`.
That main-branch Job checkpointed 86 more events (`3effea729`) and exited 1
when the Torres Novas regulations download timed out. The updater now finishes
other independent events on such failures. A successful complete main-dataset
sync has not yet been verified; a checkpoint commit is not a website release.

Offline tests:

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --with-requirements requirements.txt \
  python -B -m unittest discover -s tests -q
# In the calendar repository, after installing its dependencies:
node_modules/.bin/tsx --test scripts/html-event.test.ts
node_modules/.bin/tsc --noEmit --incremental false
```
