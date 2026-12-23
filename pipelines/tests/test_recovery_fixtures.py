import gzip
import hashlib
import json
from datetime import datetime
from pathlib import Path

from pipelines.ingestion.runner import normalise
from pipelines.validation.contracts import contract_drift

FIXTURES = Path(__file__).parent/"fixtures/carbon_recovery"


def test_genuine_response_hashes_schema_and_incident_envelopes():
    manifest = json.loads((FIXTURES/"manifest.json").read_text())
    assert len(manifest) == 9
    for row in manifest:
        raw = gzip.decompress((FIXTURES/row["file"]).read_bytes())
        assert hashlib.sha256(raw).hexdigest() == row["sha256"]
        body = json.loads(raw)
        assert row["status_code"] == 200
        assert not contract_drift(row["source"], body)
        start = datetime.fromisoformat(row["window_start"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(row["window_end"].replace("Z", "+00:00"))
        rows = list(normalise(row["source"], body, start, end))
        assert all(name != "quarantine" for name, _, _ in rows)
        if row["file"].startswith("incident-"):
            assert body == {"data": []}
            assert not rows
        if row["file"].startswith("recent-"):
            assert rows
