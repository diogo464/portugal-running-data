# Generator development checkpoint (2026-11-19)

Point-in-time dataset for developing the calendar reader. The separate live sitemap refresh was still running when this snapshot was taken. This is **not a completed acquisition or a website release**.

- All 2,600 local `events/<slug>/page.html` files were re-extracted. The snapshot includes the original 2,599 pages plus one newly acquired page.
- Every `data.json` includes `faq`: an array of plain-text `{question, answer}` objects, or `[]`. 818 records contain 4,054 pairs in total. See `EVENT_FIELDS.md` for race, pricing and schedule-note examples.
- The offline coordinate pass preserved all 429 existing coordinate values and populated another 231 from validated local cache hits. The other 1,940 records have no coordinate key yet (not a geocoding failure and not a fabricated `"unknown"`). No external API requests were made by this checkpoint run.
- 495 image files and 175 regulation documents are present. A further 2,102 image targets and 463 linked regulations were not available locally. Recorded 404s are separate outcomes. No files or completion stamps were synthesized: the 151 existing stamps all passed the updater's completeness check.
- The calendar's existing `processHtmlEvent` adapter accepted 2,599 records. The remaining record, `trilhos-do-burel-2025`, has a malformed source `event_url` (the event name encoded as a hostname); the adapter rejects it. It is retained rather than silently rewritten. Use the event's `url` for its distinct source-page URL. No production build/deployment was run.

For a consumer using `PORTUGAL_RUNNING_DATA_DIR`, point it at the **repository root**, not the `events/` directory. The main live sync's outputs will continue changing independently of this checkpoint.
