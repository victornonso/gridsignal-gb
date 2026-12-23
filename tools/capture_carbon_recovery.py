"""Capture genuine HTTP bodies for offline recovery regression tests. No database writes."""

import gzip
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx


def main():
    folder = Path(__file__).resolve().parents[1] / "pipelines/tests/fixtures/carbon_recovery"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = []
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        latest = client.get("https://api.carbonintensity.org.uk/intensity")
        latest.raise_for_status()
        end = datetime.fromisoformat(latest.json()["data"][0]["to"].replace("Z", "+00:00"))
        windows = [("incident", "2026-12-20T16:30Z", "2026-12-21T16:30Z"),
                   ("reconciliation", (end-timedelta(days=2)).strftime("%Y-%m-%dT%H:%MZ"),
                    (end-timedelta(days=1)).strftime("%Y-%m-%dT%H:%MZ")),
                   ("recent", (end-timedelta(days=1)).strftime("%Y-%m-%dT%H:%MZ"),
                    end.strftime("%Y-%m-%dT%H:%MZ"))]
        for label, start, stop in windows:
            for source, route in [("carbon", "intensity"), ("regional", "regional/intensity"),
                                  ("mix", "generation")]:
                response = client.get(f"https://api.carbonintensity.org.uk/{route}/{start}/{stop}")
                response.raise_for_status()
                body = response.content
                filename = f"{label}-{source}.json.gz"
                (folder/filename).write_bytes(gzip.compress(body, mtime=0))
                manifest.append(dict(file=filename, source=source, window_start=start, window_end=stop,
                                     url=str(response.url), status_code=response.status_code,
                                     retrieved_at=datetime.now(timezone.utc).isoformat(),
                                     sha256=hashlib.sha256(body).hexdigest(),
                                     intervals=len(response.json().get("data", [])), licence="CC BY 4.0"))
        (folder/"manifest.json").write_text(json.dumps(manifest, indent=2)+"\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
