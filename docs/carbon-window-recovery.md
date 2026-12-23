# Carbon Intensity empty-window recovery

## Root cause

The national intensity, regional intensity and generation mix endpoints return HTTP 200 with `{"data": []}` for 20 December 2026 16:30 UTC to 21 December 2026 16:30 UTC. Genuine responses recaptured for this change confirm the empty envelopes. The upstream reason for their absence is unknown; an HTTP success does not establish observation availability.

The previous scheduler derived its first request from `ops.ingestion_watermark`, rewound by one hour. When that cursor was older than the normal two-day reconciliation range, it capped catch-up at seven days. `pipelines.cli.refresh` then stopped at the first empty response. The runner correctly recorded that attempt as partial and did not advance the watermark. Consequently, the next scheduled run generated exactly the same unavailable first window, never requesting newer observations. Hosted refresh treated any empty attempt as a source failure. Transport retries would not solve this: the request was already returning a successful HTTP response.

The supplied patch was reviewed as a reference, not applied blindly. Its fallback to recent windows addresses starvation, but classifying recovery using the last response's row count cannot establish freshness or completeness, and dropping the remaining historical queue does not record unattempted ranges for scheduled recovery.

## Collection and recovery design

Carbon API time series now have independent live and historical plans. Each refresh requests the newest completed 24-hour UTC range first and the preceding 24-hour range second, irrespective of watermark age. It continues past an empty range, so absence in one window cannot suppress another. No identical window is requested twice in the same invocation. Elexon, demand and factors retain their existing bounded extraction policies.

Before live ingestion can move a stale watermark forward, the unattempted span from one hour before that watermark to the start of the live reconciliation range is recorded in `ops.ingestion_gap`. The queue stores ranges rather than inventing half-hour observations. PostgreSQL multirange subtraction avoids overlapping copies when the same backlog is discovered repeatedly. Empty or incomplete live ranges are also recorded. Previously resolved evidence can be reopened when a revision makes its assessed range incomplete.

After live reconciliation, at most one historical range per Carbon API source is attempted. A recovery request spans no more than 24 hours and ends before the current two-day reconciliation range. Larger gaps are partitioned without losing their unattempted remainder. Unresolved attempts wait 24 hours before retry; unattempted ranges are prioritised so one unavailable historical day cannot monopolise the queue. Range arithmetic uses UTC, including across British daylight-saving transitions.

The watermark remains a monotonic successful-request high-water mark. It is not a contiguous-coverage certificate and is never reset to manufacture progress. Coverage and the durable gap ledger determine whether history remains incomplete. Recovery phases are recorded on ingestion runs; historical recovery attempts are excluded from the API's latest live collection attempt and successful collection timestamp.

## Independent evidence checks

Stored observations are assessed separately from response status and watermark advancement. National freshness requires a non-null estimated actual, not merely a forecast. Regional freshness uses the published regional forecast measure; it is not described as a measured regional actual. Future intervals cannot satisfy current freshness. National generation mix is assessed from stored fuel shares.

Recent completeness uses a 24-hour half-hourly clock grid ending two hours before the collection boundary, allowing for upstream publication. It expects 48 national or generation intervals, and 48 times 14 regional observations. Expected regions come from IDs 1–14, never just from whichever regions arrived. Missing intervals remain missing. National completeness requires estimated actuals; regional completeness requires forecasts; generation completeness requires a fuel-share total within the existing 100 ± 0.6 percentage-point tolerance. The same checks validate historical ranges before queue resolution.

Both checks and the aggregate refresh outcome are persisted to `ops.quality_result`. The API freshness view now uses the appropriate non-null measure and excludes future intervals. Existing source freshness thresholds are unchanged. Collection cadence and observation freshness remain separate concepts: a successful six-hourly collection can still have stale observations by a two-hour observation threshold before its next scheduled run.

## Outcome and diagnostic contract

| Outcome | Meaning | Hosted job behaviour |
| --- | --- | --- |
| Success | Live responses are valid, assessed observations are fresh and complete, and no historical backlog remains. | Continues normally. |
| Degraded | Live collection obtained valid observations, but history remains unresolved, an assessed range is incomplete, observations are stale, or a historical request failed. | Continues with an explicit warning, structured summary and persisted evidence. |
| Failed | No live range obtained observations, a live request failed, a schema or row rejection occurred, or collection was skipped by a competing lock. | Continues independent sources, then exits nonzero. |

Raw responses retain URL, HTTP status, retrieval timestamp, content hash and run linkage. Partial and failed attempts remain queryable. JSON diagnostics identify source, phase, request bounds, run and response IDs, response hash, payload interval count, counters, observation health and backlog. GitHub Actions receives a per-source step summary. An unsuccessful historical range never becomes silently equivalent to complete data.

## Safeguards retained

Schema envelope checks, Pydantic validation, quarantine, PostgreSQL constraints, hash-sensitive idempotent upserts, revision trails and original source attribution remain in place. Carbon facts are restricted to their half-open requested range; inclusive API boundary records remain in raw evidence. Existing per-source writer locks protect manual backfills too. A separate source-refresh advisory lock serialises planning and queue mutation across schedulers. Existing GitHub workflow concurrency is unchanged.

The orchestrator and runner reuse one database connection while keeping raw and core commits separate. A dedicated single-connection-pool regression test guards against pool starvation when worker jobs hold refresh locks. The 750 MB storage guard is retained at hosted source entry and checked again before registering each ingestion and before persisting each response. There is no automatic deletion or retention purge. The reader role receives SELECT on the gap queue, but receives no new write access or access to raw responses. No production dependency or synthetic observation is introduced.

## Verification

The offline fixtures in `pipelines/tests/fixtures/carbon_recovery/` contain nine genuine HTTP responses: the incident, reconciliation and recent ranges for all three affected sources. The manifest records exact URLs, status codes, retrieval times, SHA-256 checksums and CC BY 4.0 attribution. Gzip is only a lossless repository container; replay verifies the decompressed bytes before passing them through the existing client, validation and runner into isolated PostgreSQL.

Regression coverage includes stale watermarks, bounded newest-first plans, all-empty responses, malformed schema quarantine, transport interruption with raw retention, repeat-run idempotency, unresolved historical provenance, queue deduplication and splitting, cooldown, reopening resolved gaps, missing regional coverage, forecast-only freshness, whole-refresh and existing per-window locks, storage refusal, source outcome persistence, GitHub summary/exit semantics, migration preflight, and migration downgrade/upgrade. The complete Python suite includes the original database and API tests. The dashboard formatting and independent refresh-watchdog unit suites are also run. Exact executed results are recorded in the PR and accompanying engineering report.

Reproduce locally with `uv sync --frozen --extra dev`, provision isolated PostgreSQL 18 and separated roles as in CI, then run `RUN_DB_TESTS=1 uv run pytest -q` and `uv run ruff check .`. On PowerShell set `$env:RUN_DB_TESTS='1'` first. The test fixture creates and drops a uniquely named database; it must not be pointed at a hosted role lacking database-creation privileges. `tools/capture_carbon_recovery.py` explicitly recaptures fixtures from the live APIs; ordinary tests use saved responses and do not need external API availability.

## Rollout and operational risks

1. Review and merge the pull request only after checks pass. This change does not deploy or alter the hosted database while the PR is open.
2. Before executing the new collector or API code, apply `alembic upgrade head` using the migration role against the intended hosted database. Revision `0003` adds the gap queue and phase column and replaces the freshness view. The writer does not receive migration privileges. Hosted refresh fails with an explicit migration message if the queue is absent.
3. Deploy the API and collector from the reviewed commit. Run one forced refresh and inspect the Actions summary, `refresh_outcome` quality records, raw evidence and pending queue. Verify that recent observations advance while unavailable historical ranges remain open.
4. Monitor storage and recovery throughput. At one historical day per source per refresh, a large outage takes multiple runs to reconcile. Recovery is intentionally bounded for the existing free-tier runtime and can require a separate operator-selected bounded backfill when the backlog is large.

The upstream historical outage remains outside this application's control. Degraded job completion prevents the blocked historical day from causing repeated job failures, but does not claim that the historical gap has been repaired. Degraded results remain operationally actionable through Actions summaries and database quality records; a green workflow alone is not evidence of complete data. Upstream delays, quota exhaustion, exhausted transport retries and the existing ten-minute Actions timeout can still produce legitimate failures. The 750 MB threshold is a conservative ingestion guard rather than a hard storage quota; concurrent writers or one response can consume some remaining headroom. Raw evidence and queue audit rows continue to grow, so retention or additional capacity must be an explicit operational decision.

The migration downgrade drops the recovery queue and its audit history. Prefer rolling application code back while retaining the additive schema; do not downgrade a production database without exporting the queue and approving that loss. Browser E2E and Docker topology checks are separate CI jobs and need their own runtime dependencies and genuine historical data; their outcomes must not be inferred from Python unit success.
