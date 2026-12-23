"""A small durable range queue; no fabricated observations or watermark resets."""

from datetime import timedelta, timezone

from sqlalchemy import text


def record_gap(conn, source, start, end, reason, run_id=None):
    if start >= end:
        return
    if reason == "incomplete_collection":
        # A revised upstream record can make a formerly usable range incomplete.
        # Reopen its evidence rather than treating a resolved ledger entry as proof.
        conn.execute(text("""
            UPDATE ops.ingestion_gap SET status='open',resolved_at=NULL,retry_after=now(),reason=:reason
            WHERE source_id=:s AND status='resolved' AND window_start<:b AND window_end>:a
        """), dict(s=source, a=start, b=end, reason=reason))
    # Subtract already-known ranges, including resolved history. A stale watermark
    # can otherwise create overlapping copies of the same backlog on every run.
    conn.execute(text("""
        INSERT INTO ops.ingestion_gap(source_id,window_start,window_end,reason,last_run_id)
        SELECT :s,lower(piece),upper(piece),:reason,:run
        FROM unnest(tstzmultirange(tstzrange(:a,:b,'[)')) - coalesce(
          (SELECT range_agg(tstzrange(window_start,window_end,'[)'))
           FROM ops.ingestion_gap WHERE source_id=:s), '{}'::tstzmultirange)) AS piece
        ON CONFLICT(source_id,window_start,window_end) DO NOTHING
    """), dict(s=source, a=start, b=end, reason=reason, run=run_id))


def next_recovery(conn, source, before):
    row = conn.execute(text("""
        SELECT * FROM ops.ingestion_gap
        WHERE source_id=:s AND status='open' AND retry_after<=now() AND window_start<:b
        ORDER BY last_attempt_at NULLS FIRST,last_attempt_at,window_start,id
        LIMIT 1 FOR UPDATE
    """), dict(s=source, b=before)).mappings().first()
    if row is None:
        return None
    row = dict(row)
    row["window_start"] = row["window_start"].astimezone(timezone.utc)
    row["window_end"] = row["window_end"].astimezone(timezone.utc)
    stop = min(row["window_end"], row["window_start"] + timedelta(days=1), before)
    if stop < row["window_end"]:
        conn.execute(text("""
            INSERT INTO ops.ingestion_gap(source_id,window_start,window_end,reason,discovered_at)
            VALUES(:s,:a,:b,:reason,:discovered)
        """), dict(s=source, a=stop, b=row["window_end"], reason=row["reason"],
                  discovered=row["discovered_at"]))
        conn.execute(text("UPDATE ops.ingestion_gap SET window_end=:b WHERE id=:id"),
                     dict(b=stop, id=row["id"]))
    row["window_end"] = stop
    return row


def finish_recovery(conn, gap, result, complete):
    conn.execute(text("""
        UPDATE ops.ingestion_gap SET attempts=attempts+1,last_attempt_at=now(),
          last_run_id=:run,status=:status,resolved_at=CASE WHEN :complete THEN now() ELSE NULL END,
          retry_after=now()+interval '24 hours'
        WHERE id=:id
    """), dict(id=gap["id"], run=result.get("run_id"), complete=complete,
              status="resolved" if complete else "open"))


def resolve_covered(conn, source, start, end):
    # Only whole ranges verified by this window can be resolved. Larger ranges
    # remain in the queue and are split/verified by bounded historical recovery.
    conn.execute(text("""
        UPDATE ops.ingestion_gap SET status='resolved',resolved_at=now()
        WHERE source_id=:s AND status='open' AND window_start>=:a AND window_end<=:b
    """), dict(s=source, a=start, b=end))


def pending_gaps(conn, source):
    return conn.execute(text("""
        SELECT count(*) FROM ops.ingestion_gap WHERE source_id=:s AND status='open'
    """), dict(s=source)).scalar_one()
