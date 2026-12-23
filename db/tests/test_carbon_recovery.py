import gzip
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import MetaData, create_engine, text

from apps.api.app.services.source_status import source_statuses
from pipelines.clients.official import OfficialClient
from pipelines.ingestion import runner
from pipelines.orchestration.recovery import finish_recovery, next_recovery, pending_gaps, record_gap
from pipelines.orchestration.refresh import refresh_source
from pipelines.validation.observation_health import coverage, observation_health

pytestmark = pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="Requires isolated PostgreSQL")
FIXTURES = Path(__file__).resolve().parents[2]/"pipelines/tests/fixtures/carbon_recovery"


@pytest.fixture
def writer(isolated_database, monkeypatch):
    engine = create_engine(isolated_database["writer"])
    monkeypatch.setattr(runner, "engine", engine)
    monkeypatch.setattr(runner, "metadata", MetaData())
    # Every test rolls back its own persistent runner operations through cleanup,
    # using the fixture database only, never development/hosted data.
    admin = create_engine(isolated_database["migration"])
    with admin.begin() as conn:
        conn.execute(text("TRUNCATE ops.ingestion_gap,ops.ingestion_watermark,ops.ingestion_run CASCADE"))
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text("TRUNCATE ops.ingestion_gap,ops.ingestion_watermark,ops.ingestion_run CASCADE"))
        admin.dispose()


def install_replay(monkeypatch):
    manifest = json.loads((FIXTURES/"manifest.json").read_text())
    by_url = {}
    for row in manifest:
        body = gzip.decompress((FIXTURES/row["file"]).read_bytes())
        assert hashlib.sha256(body).hexdigest() == row["sha256"]
        by_url[str(httpx.URL(row["url"]))] = (body, row["status_code"])
    calls = []

    def transport(request):
        url = str(request.url)
        assert url in by_url, f"Replay fixture missing for {url}"
        calls.append(url)
        body, code = by_url[url]
        return httpx.Response(code, content=body, headers={"Content-Type": "application/json"})

    def initialise(self):
        self.client = httpx.Client(transport=httpx.MockTransport(transport))
        self.last_request = 0.0

    monkeypatch.setattr(OfficialClient, "__init__", initialise)
    monkeypatch.setattr("pipelines.clients.official.time.sleep", lambda _: None)
    return manifest, calls


@pytest.mark.parametrize("source", ["carbon", "regional", "mix"])
def test_genuine_empty_history_does_not_block_live_and_remains_recoverable(writer, monkeypatch, source):
    manifest, calls = install_replay(monkeypatch)
    recent = next(r for r in manifest if r["file"] == f"recent-{source}.json.gz")
    end = datetime.fromisoformat(recent["window_end"].replace("Z", "+00:00"))
    watermark = datetime(2026, 12, 20, 17, 30, tzinfo=timezone.utc)
    with writer.begin() as conn:
        run = conn.execute(text("""
          INSERT INTO ops.ingestion_run(source_id,window_start,window_end,status,finished_at)
          VALUES(:s,:a,:b,'success',now()) RETURNING id
        """), dict(s=source, a=watermark-timedelta(days=1), b=watermark)).scalar_one()
        conn.execute(text("INSERT INTO ops.ingestion_watermark VALUES(:s,:b,:r)"),
                     dict(s=source, b=watermark, r=run))
    result = refresh_source(source, end)
    assert result["status"] == "degraded"
    assert result["windows"][0]["received"] > 0
    assert len(calls) == len(set(calls)) == 3
    assert result["windows"][-1]["phase"] == "recovery"
    assert result["windows"][-1]["status"] == "partial"
    assert result["windows"][-1]["received"] == 0
    with writer.connect() as conn:
        assert conn.execute(text("SELECT through_at FROM ops.ingestion_watermark WHERE source_id=:s"),
                            dict(s=source)).scalar_one() == end
        gaps = conn.execute(text("SELECT * FROM ops.ingestion_gap WHERE source_id=:s AND status='open'"),
                            dict(s=source)).mappings().all()
        assert gaps
        attempted = next(g for g in gaps if g["last_attempt_at"] is not None)
        assert attempted["window_start"] == watermark-timedelta(hours=1)
        raw = conn.execute(text("SELECT body,body_hash FROM raw.api_response WHERE run_id=:r"),
                           dict(r=attempted["last_run_id"])).one()
        assert raw.body == {"data": []}
        assert raw.body_hash == runner.hash_record(raw.body)
        assert attempted["retry_after"] > attempted["last_attempt_at"]
        assert result["health"]["observed_at"] > watermark
        assert result["health"]["expected"] == (48*14 if source == "regional" else 48)
        # Requests did not manufacture facts for the missing historical day.
        assert coverage(conn, source, attempted["window_start"], attempted["window_end"])["usable"] == 0
        current = next(r for r in source_statuses(conn) if r["id"] == source)
        assert current["last_run_status"] == "success"
        assert conn.execute(text("SELECT collection_phase FROM ops.ingestion_run ORDER BY id DESC LIMIT 1"))\
            .scalar_one() == "recovery"
        assert conn.execute(text("""
          SELECT details->>'outcome' FROM ops.quality_result
          WHERE source_id=:s AND test_name='refresh_outcome' ORDER BY id DESC LIMIT 1
        """), dict(s=source)).scalar_one() == "degraded"
    # Freeze pending recovery attempts to test a normal repeat with unchanged API
    # data: it must still collect live data and upsert duplicates, without revisions.
    with writer.begin() as conn:
        conn.execute(text("UPDATE ops.ingestion_gap SET retry_after=now()+interval '24 hours'"))
    repeated = refresh_source(source, end)
    assert len(repeated["windows"]) == 2
    assert repeated["windows"][0]["duplicates"] > 0
    assert repeated["windows"][0]["inserted"] == 0
    with writer.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM core.carbon_revision")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM core.observation_revision")).scalar_one() == 0


def test_queue_preserves_unattempted_history_and_bounds_cooldown(writer):
    end = datetime(2026, 12, 23, tzinfo=timezone.utc)
    start = end-timedelta(days=100)
    with writer.begin() as conn:
        record_gap(conn, "carbon", start, end, "long_outage")
        record_gap(conn, "carbon", start, end, "repeat")
        record_gap(conn, "carbon", start+timedelta(days=1), end, "overlap")
        assert pending_gaps(conn, "carbon") == 1
        gap = next_recovery(conn, "carbon", end)
        assert gap["window_end"]-gap["window_start"] == timedelta(days=1)
        finish_recovery(conn, gap, {}, False)
        other = next_recovery(conn, "carbon", end)
        assert other["window_start"] == start+timedelta(days=1)
        finish_recovery(conn, other, {}, True)
        ranges = conn.execute(text("SELECT window_start,window_end FROM ops.ingestion_gap ORDER BY window_start"))
        assert sum((b.astimezone(timezone.utc)-a.astimezone(timezone.utc) for a, b in ranges),
                   timedelta()) == timedelta(days=100)
        assert pending_gaps(conn, "carbon") == 2


def test_all_empty_is_failed_and_does_not_advance_watermark(writer, monkeypatch):
    def empty(self, source, start, end):
        yield "https://api.carbonintensity.org.uk/intensity/empty-test", {"data": []}, 200
    monkeypatch.setattr(OfficialClient, "requests", empty)
    end = datetime(2026, 12, 23, tzinfo=timezone.utc)
    result = refresh_source("carbon", end)
    assert result["status"] == "failed"
    assert len(result["windows"]) == 2
    assert result["health"]["stale"]
    with writer.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM ops.ingestion_watermark")).scalar_one() == 0
        assert conn.execute(text("SELECT count(*) FROM raw.api_response")).scalar_one() == 2
        assert coverage(conn, "carbon", end-timedelta(days=1), end)["missing"] == 48


def test_schema_rejections_are_quarantined_and_do_not_unlock_watermark(writer, monkeypatch):
    def malformed(self, source, start, end):
        yield "https://test.invalid/schema-drift", {"wrong": []}, 200
    monkeypatch.setattr(OfficialClient, "requests", malformed)
    result = refresh_source("carbon", datetime(2026, 12, 23, tzinfo=timezone.utc))
    assert result["status"] == "failed"
    assert all(r["rejected"] for r in result["windows"])
    with writer.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM raw.quarantine")).scalar_one() == 2
        assert conn.execute(text("SELECT count(*) FROM ops.ingestion_watermark")).scalar_one() == 0


def test_whole_refresh_lock_prevents_competing_queue_mutation(writer):
    with writer.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(hashtext('refresh:carbon'))"))
        conn.commit()
        try:
            result = refresh_source("carbon", datetime(2026, 12, 23, tzinfo=timezone.utc))
            assert result["reason"] == "refresh_lock_busy"
            assert not result["windows"]
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(hashtext('refresh:carbon'))"))
            conn.commit()


def test_future_forecasts_cannot_satisfy_actual_freshness(writer, monkeypatch):
    # A real response outside its requested range must not advance progress.
    manifest, _ = install_replay(monkeypatch)
    recent = next(r for r in manifest if r["file"] == "recent-carbon.json.gz")
    payload = json.loads(gzip.decompress((FIXTURES/recent["file"]).read_bytes()))
    def outside(self, source, start, end):
        yield recent["url"], payload, 200
    monkeypatch.setattr(OfficialClient, "requests", outside)
    end = datetime(2026, 1, 1, tzinfo=timezone.utc)
    result = runner.ingest("carbon", end-timedelta(days=1), end)
    assert result["status"] == "partial"
    with writer.connect() as conn:
        assert observation_health(conn, "carbon", end)["stale"]
        assert conn.execute(text("SELECT count(*) FROM ops.ingestion_watermark")).scalar_one() == 0


def test_regional_completeness_detects_an_entire_missing_region(writer, monkeypatch, isolated_database):
    manifest, _ = install_replay(monkeypatch)
    recent = next(r for r in manifest if r["file"] == "recent-regional.json.gz")
    start = datetime.fromisoformat(recent["window_start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(recent["window_end"].replace("Z", "+00:00"))
    runner.ingest("regional", start, end)
    admin = create_engine(isolated_database["migration"])
    with admin.begin() as conn:
        assert coverage(conn, "regional", start, end)["complete"]
        conn.execute(text("DELETE FROM core.carbon_observation WHERE region_id=14"))
        result = coverage(conn, "regional", start, end)
        assert result == dict(expected=672, usable=624, missing=48, complete=False)
        assert observation_health(conn, "regional", end)["complete"] is False
    admin.dispose()


def test_forecast_only_carbon_is_not_actual_observation_freshness(writer, monkeypatch):
    manifest, _ = install_replay(monkeypatch)
    recent = next(r for r in manifest if r["file"] == "recent-carbon.json.gz")
    start = datetime.fromisoformat(recent["window_start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(recent["window_end"].replace("Z", "+00:00"))
    runner.ingest("carbon", start, end)
    with writer.begin() as conn:
        conn.execute(text("UPDATE core.carbon_observation SET actual=NULL"))
        assert observation_health(conn, "carbon", end)["stale"]
        row = conn.execute(text("SELECT stale,observed_at FROM mart.v_source_freshness WHERE id='carbon'")).one()
        assert row.stale and row.observed_at is None


def test_failed_transport_keeps_raw_provenance_and_releases_refresh_lock(writer, monkeypatch):
    def interrupted(self, source, start, end):
        yield "https://test.invalid/interrupted-response", {"data": []}, 200
        raise TimeoutError("test interruption")
    monkeypatch.setattr(OfficialClient, "requests", interrupted)
    result = refresh_source("carbon", datetime(2026, 12, 23, tzinfo=timezone.utc))
    assert result["status"] == "failed"
    assert len(result["windows"]) == 2
    with writer.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM raw.api_response")).scalar_one() == 2
        assert conn.execute(text("SELECT count(*) FROM ops.ingestion_run WHERE status='failed'")).scalar_one() == 2
        assert conn.execute(text("SELECT pg_try_advisory_lock(hashtext('refresh:carbon'))")).scalar_one()
        conn.execute(text("SELECT pg_advisory_unlock(hashtext('refresh:carbon'))"))
        conn.commit()


def test_new_empty_gap_reopens_previously_resolved_evidence(writer):
    a = datetime(2026, 12, 20, tzinfo=timezone.utc)
    with writer.begin() as conn:
        record_gap(conn, "carbon", a, a+timedelta(days=1), "initial")
        gap = next_recovery(conn, "carbon", a+timedelta(days=1))
        finish_recovery(conn, gap, {}, True)
        assert pending_gaps(conn, "carbon") == 0
        record_gap(conn, "carbon", a, a+timedelta(days=1), "incomplete_collection")
        assert pending_gaps(conn, "carbon") == 1


def test_storage_guard_is_checked_by_each_window(writer, monkeypatch):
    monkeypatch.setattr(runner, "STORAGE_LIMIT_BYTES", 1)
    request = __import__("unittest.mock", fromlist=["Mock"]).Mock()
    monkeypatch.setattr(OfficialClient, "requests", request)
    with pytest.raises(RuntimeError, match="750 MB"):
        runner.ingest("carbon", datetime(2026, 12, 22, tzinfo=timezone.utc),
                      datetime(2026, 12, 23, tzinfo=timezone.utc))
    request.assert_not_called()


def test_recovery_schema_migration_round_trip(isolated_database):
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ, MIGRATION_DATABASE_URL=isolated_database["migration"])
    try:
        subprocess.run([sys.executable, "-m", "alembic", "downgrade", "0002"],
                       cwd=root, env=env, check=True, capture_output=True)
    finally:
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                       cwd=root, env=env, check=True, capture_output=True)


def test_refresh_reuses_lock_connection_without_pool_starvation(writer, monkeypatch):
    manifest, _ = install_replay(monkeypatch)
    recent = next(r for r in manifest if r["file"] == "recent-carbon.json.gz")
    end = datetime.fromisoformat(recent["window_end"].replace("Z", "+00:00"))
    limited = create_engine(writer.url, pool_size=1, max_overflow=0, pool_timeout=0.2)
    monkeypatch.setattr(runner, "engine", limited)
    try:
        result = refresh_source("carbon", end)
        assert all(w["status"] == "success" for w in result["windows"])
        assert result["windows"][0]["received"] > 0
    finally:
        limited.dispose()
