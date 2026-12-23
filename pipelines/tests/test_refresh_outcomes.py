from datetime import datetime, timedelta, timezone

import pytest

from pipelines.orchestration.refresh import attempt, refresh_outcome
from pipelines.orchestration.windows import extraction_windows


@pytest.mark.parametrize("source", ["carbon", "regional", "mix"])
@pytest.mark.parametrize("days", [0, 3, 90, 1000])
def test_stale_watermarks_never_displace_live_windows(source, days):
    end = datetime(2026, 12, 23, 21, 37, 59, tzinfo=timezone.utc)
    windows = extraction_windows(source, end, end-timedelta(days=days))
    assert len(windows) == len(set(windows)) == 2
    assert windows[0][1] == end.replace(minute=30, second=0, microsecond=0)
    assert windows[1][1] == windows[0][0]
    assert all(stop-start == timedelta(days=1) for start, stop in windows)


def result(phase="live", status="success", received=48, rejected=0):
    return dict(phase=phase, status=status, received=received, rejected=rejected)


@pytest.mark.parametrize("windows,health,backlog,expected", [
    ([result()], dict(stale=False, complete=True), 0, "success"),
    ([result()], dict(stale=True, complete=True), 0, "degraded"),
    ([result()], dict(stale=False, complete=False), 0, "degraded"),
    ([result()], dict(stale=False, complete=True), 1, "degraded"),
    ([result(), result("recovery", "partial", 0)], dict(stale=False, complete=True), 1, "degraded"),
    ([result(), result("recovery", "failed", 0)], dict(stale=False, complete=True), 1, "degraded"),
    ([result(status="partial", received=0)], dict(stale=False, complete=True), 0, "failed"),
    ([result(status="failed", received=0), result("reconciliation")],
     dict(stale=False, complete=True), 0, "failed"),
    ([result(), result("recovery", "partial", 0, 1)], dict(stale=False, complete=True), 1, "failed"),
    ([result(status="skipped", received=0)], dict(stale=False, complete=True), 0, "failed"),
    ([], dict(stale=False, complete=True), 0, "failed"),
])
def test_status_is_not_derived_from_last_received_count(windows, health, backlog, expected):
    assert refresh_outcome(windows, health, backlog) == expected


def test_transport_error_is_structured_and_not_an_empty_success(monkeypatch, caplog):
    from pipelines.ingestion import runner

    def fail(*_, **kwargs):
        raise TimeoutError("test transport interruption")

    monkeypatch.setattr(runner, "ingest", fail)
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    with caplog.at_level("INFO"):
        row = attempt("carbon", now-timedelta(days=1), now, "live")
    assert row["status"] == "failed"
    assert row["error_type"] == "TimeoutError"
    assert '"event": "refresh_window"' in caplog.text


def test_non_carbon_source_window_policy_is_unchanged():
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    assert len(extraction_windows("elexon", now, now-timedelta(days=90))) == 7
    assert extraction_windows("factors", now, now-timedelta(days=90)) == [(now-timedelta(days=2), now)]
    assert extraction_windows("demand", now, None) == [(now-timedelta(days=32), now)]
