"""Persist unresolved ranges independently of the live request watermark."""

from pathlib import Path

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""
    ALTER TABLE ops.ingestion_run ADD COLUMN collection_phase text NOT NULL DEFAULT 'manual'
      CHECK(collection_phase IN ('manual','live','reconciliation','recovery'));
    CREATE TABLE ops.ingestion_gap (
      id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
      source_id text NOT NULL REFERENCES ops.data_source,
      window_start timestamptz NOT NULL, window_end timestamptz NOT NULL,
      status text NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved')),
      reason text NOT NULL, discovered_at timestamptz NOT NULL DEFAULT now(),
      last_attempt_at timestamptz, retry_after timestamptz NOT NULL DEFAULT now(),
      attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0),
      last_run_id bigint REFERENCES ops.ingestion_run, resolved_at timestamptz,
      CHECK(window_end>window_start),
      CHECK(source_id IN ('carbon','regional','mix')),
      UNIQUE(source_id,window_start,window_end)
    );
    CREATE INDEX gap_recovery_due ON ops.ingestion_gap(source_id,retry_after,window_start)
      WHERE status='open';
    GRANT SELECT,INSERT,UPDATE ON ops.ingestion_gap TO gridsignal_writer;
    GRANT USAGE,SELECT ON SEQUENCE ops.ingestion_gap_id_seq TO gridsignal_writer;
    GRANT SELECT ON ops.ingestion_gap TO gridsignal_reader;
    """)
    sql = Path(__file__).resolve().parents[2]/"sql/marts/source_freshness_v2.sql"
    op.execute(sql.read_text())


def downgrade():
    sql = (Path(__file__).resolve().parents[2]/"sql/marts/views.sql").read_text()
    old = sql.split("CREATE VIEW mart.v_source_freshness AS")[1].split("CREATE MATERIALIZED VIEW")[0]
    op.execute("CREATE OR REPLACE VIEW mart.v_source_freshness AS"+old)
    op.drop_column("ingestion_run", "collection_phase", schema="ops")
    op.drop_table("ingestion_gap", schema="ops")
