"""Evaluate persisted evidence, independently of HTTP status and request progress."""

from datetime import timedelta

from sqlalchemy import text

CARBON_SERIES = frozenset({"carbon", "regional", "mix"})


def coverage(conn, source, start, end):
    if source == "carbon":
        query = """SELECT period_start,0 AS region_id FROM core.carbon_observation
          WHERE source_id='carbon' AND region_id=0 AND actual IS NOT NULL
          AND period_start>=:a AND period_start<:b"""
        regions = "SELECT 0 AS region_id"
    elif source == "regional":
        query = """SELECT period_start,region_id FROM core.carbon_observation
          WHERE source_id='regional' AND region_id BETWEEN 1 AND 14 AND forecast IS NOT NULL
          AND period_start>=:a AND period_start<:b"""
        # Do not derive expected regions from received rows: a missing region is a gap.
        regions = "SELECT generate_series(1,14) AS region_id"
    elif source == "mix":
        query = """SELECT period_start,0 AS region_id FROM core.generation_share
          WHERE source_id='mix' AND region_id=0 AND period_start>=:a AND period_start<:b GROUP BY period_start
          HAVING abs(sum(share)-100)<=0.6"""
        regions = "SELECT 0 AS region_id"
    else:
        raise ValueError("Coverage is defined only for Carbon Intensity time series")
    row = conn.execute(text(f"""
        WITH expected AS (
          SELECT t AS period_start,r.region_id
          FROM generate_series(CAST(:a AS timestamptz),CAST(:b AS timestamptz)-interval '30 minutes',
                               interval '30 minutes') t
          CROSS JOIN ({regions}) r
        ), available AS ({query})
        SELECT count(*) AS expected,count(o.period_start) AS usable
        FROM expected e LEFT JOIN available o USING(period_start,region_id)
    """), dict(a=start, b=end)).mappings().one()
    expected, usable = int(row["expected"]), int(row["usable"])
    return dict(expected=expected, usable=usable, missing=expected-usable,
                complete=expected > 0 and usable == expected)


def observation_health(conn, source, end):
    if source in CARBON_SERIES:
        # Leave two hours for upstream publication/estimated actuals. Expected
        # slots come from a clock grid, never from the available response rows.
        stop = end - timedelta(hours=2)
        result = coverage(conn, source, stop-timedelta(days=1), stop)
        if source == "carbon":
            relation = "core.carbon_observation"
            predicate = "source_id='carbon' AND region_id=0 AND actual IS NOT NULL"
        elif source == "regional":
            relation = "core.carbon_observation"
            predicate = "source_id='regional' AND region_id BETWEEN 1 AND 14 AND forecast IS NOT NULL"
        else:
            relation = "core.generation_share"
            predicate = "source_id='mix' AND region_id=0"
        latest = conn.execute(text(f"""
            SELECT max(period_start) FROM {relation} WHERE {predicate} AND period_start<:b
        """), dict(b=end)).scalar()
        threshold = conn.execute(text("SELECT stale_minutes FROM ops.data_source WHERE id=:s"),
                                 dict(s=source)).scalar_one()
        age = (end-latest).total_seconds()/60 if latest else None
        return dict(result, observed_at=latest, age_minutes=age, stale_minutes=threshold,
                    stale=age is None or age > threshold, start=stop-timedelta(days=1), end=stop)
    row = conn.execute(text("SELECT * FROM mart.v_source_freshness WHERE id=:s"),
                       dict(s=source)).mappings().one()
    return dict(observed_at=row["observed_at"], age_minutes=row["age_minutes"],
                stale_minutes=row["stale_minutes"], stale=row["stale"], complete=None)
