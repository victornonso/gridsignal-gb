"""Bounded, one-shot refresh for a free-tier scheduler; no persistent worker required."""

import json
import logging
import os

from sqlalchemy import text

from pipelines.cli import refresh
from pipelines.ingestion.runner import SOURCES, engine
from pipelines.validation.quality import check_quality


def main():
    if not os.environ.get("DATABASE_URL"):
        raise RuntimeError("Hosted writer database secret is required")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    failures = []
    try:
        with engine.connect() as conn:
            ready = conn.execute(text("SELECT to_regclass('ops.ingestion_gap')")).scalar_one()
        if ready is None:
            raise RuntimeError("Recovery schema missing; apply Alembic migration 0003 with the migration role")
        for source in SOURCES:
            # Stop growth before exhausting a 1 GB free database. No automatic deletion of evidence.
            with engine.connect() as conn:
                size = conn.execute(text("SELECT pg_database_size(current_database())")).scalar_one()
            if size >= 750_000_000:
                raise RuntimeError("Database reached the 750 MB ingestion guard; review storage before resuming")
            try:
                results = refresh(source)
                print(json.dumps(results, default=str))
                if results["status"] == "failed":
                    failures.append(source)
                elif results["status"] == "degraded":
                    logging.warning(json.dumps(dict(event="degraded_refresh", source=source,
                                                    historical_gaps=results.get("historical_gaps"),
                                                    health=results.get("health")), default=str))
                summary = os.environ.get("GITHUB_STEP_SUMMARY")
                if summary:
                    with open(summary, "a", encoding="utf-8") as output:
                        output.write(f"### {source}: {results['status']}\n\n")
                        output.write("```json\n"+json.dumps(results, default=str, indent=2)+"\n```\n\n")
            except Exception:
                logging.exception("Hosted refresh failed for %s", source)
                failures.append(source)
        # Retain the existing cross-source/relational integrity checks, once per
        # hosted invocation rather than repeating the whole scan for every source.
        for check in check_quality():
            logging.info(json.dumps(dict(event="quality_check", **check), default=str))
            if check["status"] == "fail" and check["severity"] == "critical":
                failures.append(check["source_id"]+":"+check["test_name"])
        if failures:
            raise RuntimeError("Sources need attention: " + ", ".join(failures))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
