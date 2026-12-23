import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from pipelines.orchestration import hosted_refresh


@pytest.fixture(autouse=True)
def no_external_quality_database(monkeypatch):
    monkeypatch.setattr(hosted_refresh, "check_quality", lambda: [])


@pytest.mark.parametrize("status", ["success", "degraded", "failed"])
def test_hosted_summary_exit_semantics_and_other_sources(monkeypatch, capsys, tmp_path, status):
    monkeypatch.setenv("DATABASE_URL", "unused-test-url")
    summary = tmp_path/"summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    conn = Mock()
    conn.execute.return_value.scalar_one.return_value = 1
    engine = Mock()
    engine.connect.return_value = nullcontext(conn)
    monkeypatch.setattr(hosted_refresh, "engine", engine)
    monkeypatch.setattr(hosted_refresh, "SOURCES", ("carbon", "elexon"))
    refresh = Mock(side_effect=[dict(source="carbon", status=status), dict(source="elexon", status="success")])
    monkeypatch.setattr(hosted_refresh, "refresh", refresh)
    if status == "failed":
        with pytest.raises(RuntimeError, match="Sources need attention: carbon"):
            hosted_refresh.main()
    else:
        hosted_refresh.main()
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows[0]["status"] == status
    assert rows[1]["status"] == "success"
    assert f"carbon: {status}" in summary.read_text()
    engine.dispose.assert_called_once()


def test_storage_guard_stops_network_work(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "unused-test-url")
    conn = Mock()
    conn.execute.return_value.scalar_one.return_value = 750_000_000
    engine = Mock()
    engine.connect.return_value = nullcontext(conn)
    monkeypatch.setattr(hosted_refresh, "engine", engine)
    refresh = Mock()
    monkeypatch.setattr(hosted_refresh, "refresh", refresh)
    with pytest.raises(RuntimeError, match="750 MB"):
        hosted_refresh.main()
    refresh.assert_not_called()
    engine.dispose.assert_called_once()


def test_missing_migration_is_an_actionable_failure(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "unused-test-url")
    conn = Mock()
    conn.execute.return_value.scalar_one.return_value = None
    engine = Mock()
    engine.connect.return_value = nullcontext(conn)
    monkeypatch.setattr(hosted_refresh, "engine", engine)
    refresh = Mock()
    monkeypatch.setattr(hosted_refresh, "refresh", refresh)
    with pytest.raises(RuntimeError, match="apply Alembic migration 0003"):
        hosted_refresh.main()
    refresh.assert_not_called()
    engine.dispose.assert_called_once()


def test_critical_integrity_checks_still_fail_the_hosted_job(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "unused-test-url")
    conn = Mock()
    conn.execute.return_value.scalar_one.return_value = 1
    engine = Mock()
    engine.connect.return_value = nullcontext(conn)
    monkeypatch.setattr(hosted_refresh, "engine", engine)
    monkeypatch.setattr(hosted_refresh, "SOURCES", ())
    monkeypatch.setattr(hosted_refresh, "check_quality", lambda: [dict(
        source_id="carbon", test_name="revision_integrity", status="fail", severity="critical"
    )])
    with pytest.raises(RuntimeError, match="carbon:revision_integrity"):
        hosted_refresh.main()
