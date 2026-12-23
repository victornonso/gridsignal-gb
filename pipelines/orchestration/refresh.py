"""Live collection first, bounded reconciliation second, historical recovery last."""

import json
import logging
from datetime import timedelta, timezone

from sqlalchemy import text

from pipelines.ingestion import runner
from pipelines.orchestration.recovery import (
    finish_recovery,
    next_recovery,
    pending_gaps,
    record_gap,
    resolve_covered,
)
from pipelines.orchestration.windows import extraction_windows
from pipelines.validation.observation_health import CARBON_SERIES, coverage, observation_health

log = logging.getLogger(__name__)


def refresh_outcome(windows, health, backlog):
    live = [w for w in windows if w["phase"] != "recovery"]
    if (not live or not any(w["received"] for w in live)
            or any(w["rejected"] or w["status"] == "skipped" for w in windows)
            or any(w["status"] == "failed" for w in live)):
        return "failed"
    if (backlog or health["stale"] or health.get("complete") is False
            or any(w["status"] != "success" for w in windows)):
        return "degraded"
    return "success"


def attempt(source, start, end, phase, connection=None):
    try:
        result = runner.ingest(source, start, end, phase=phase, connection=connection)
    except Exception as error:
        # The runner persists failed attempts and any already retrieved raw bodies.
        result = dict(received=0, rejected=0, status="failed", error_type=type(error).__name__)
    row = dict(result, source=source, start=start, end=end, phase=phase)
    log.info(json.dumps(dict(event="refresh_window", **row), default=str))
    return row


def refresh_source(source, end):
    end = end.astimezone(timezone.utc)
    end = end.replace(minute=end.minute//30*30, second=0, microsecond=0)
    with runner.engine.connect() as conn:
        # Different from the per-window writer lock, which also protects manual
        # backfills. Hold this session lock across planning and queue mutations.
        key = "refresh:"+source
        locked = conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:key))"), dict(key=key)).scalar()
        conn.commit()
        if not locked:
            return dict(source=source, status="failed", reason="refresh_lock_busy", windows=[])
        try:
            watermark = conn.execute(text(
                "SELECT through_at FROM ops.ingestion_watermark WHERE source_id=:s"
            ), dict(s=source)).scalar()
            conn.commit()
            if watermark is not None:
                watermark = watermark.astimezone(timezone.utc)
            windows = extraction_windows(source, end, watermark)
            carbon = source in CARBON_SERIES
            live_start = end-timedelta(days=2)
            if carbon and watermark is not None and watermark < live_start:
                with conn.begin():
                    record_gap(conn, source, watermark-timedelta(hours=1), live_start,
                               "historical_watermark_backlog")
            results = []
            for start, stop in windows:
                phase = "live" if carbon and stop == end else "reconciliation"
                result = attempt(source, start, stop, phase, connection=conn)
                results.append(result)
                if carbon:
                    # Missing actuals inside the publication allowance do not
                    # create false gaps; subsequent rolling runs revisit them.
                    assessed_end = min(stop, end-timedelta(hours=2))
                    with conn.begin():
                        evidence = coverage(conn, source, start, assessed_end)
                        result["coverage"] = evidence
                        if evidence["complete"] and not result["rejected"]:
                            resolve_covered(conn, source, start, assessed_end)
                        else:
                            record_gap(conn, source, start, assessed_end,
                                       "incomplete_collection", result.get("run_id"))
                # Lock contention cannot be repaired by issuing more requests.
                if result["status"] == "skipped":
                    break
                if not carbon and (not result["received"] or result["rejected"]):
                    break
            if carbon and not any(r["status"] == "skipped" for r in results):
                with conn.begin():
                    gap = next_recovery(conn, source, live_start)
                if gap is not None:
                    result = attempt(source, gap["window_start"], gap["window_end"], "recovery", connection=conn)
                    results.append(result)
                    with conn.begin():
                        evidence = coverage(conn, source, gap["window_start"], gap["window_end"])
                        result["coverage"] = evidence
                        finish_recovery(conn, gap, result,
                                        evidence["complete"] and result["status"] == "success")
            with conn.begin():
                health = observation_health(conn, source, end)
                backlog = pending_gaps(conn, source) if carbon else 0
                outcome = refresh_outcome(results, health, backlog)
                checks = [("observation_freshness", not health["stale"], health["age_minutes"],
                           health["stale_minutes"])]
                if carbon:
                    checks.append(("recent_completeness", health["complete"], health["usable"],
                                   health["expected"]))
                for name, passed, observed, threshold in checks:
                    conn.execute(text("""
                        INSERT INTO ops.quality_result(test_name,source_id,status,observed,threshold,severity,details)
                        VALUES(:name,:s,:status,:observed,:threshold,'warning',CAST(:details AS jsonb))
                    """), dict(name=name, s=source, status="pass" if passed else "warn",
                               observed=observed, threshold=threshold, details=json.dumps(health, default=str)))
                conn.execute(text("""
                    INSERT INTO ops.quality_result(test_name,source_id,status,severity,details)
                    VALUES('refresh_outcome',:s,:status,:severity,CAST(:details AS jsonb))
                """), dict(s=source, status={"success": "pass", "degraded": "warn", "failed": "fail"}[outcome],
                           severity="critical" if outcome == "failed" else "info" if outcome == "success" else "warning",
                           details=json.dumps(dict(outcome=outcome, historical_gaps=backlog,
                                                   health=health, windows=results), default=str)))
            summary = dict(source=source, status=outcome,
                           windows=results, health=health, historical_gaps=backlog)
            log.info(json.dumps(dict(event="source_refresh", **summary), default=str))
            return summary
        finally:
            conn.rollback()
            conn.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), dict(key=key))
            conn.commit()
