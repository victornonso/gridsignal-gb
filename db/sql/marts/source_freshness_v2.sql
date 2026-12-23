CREATE OR REPLACE VIEW mart.v_source_freshness AS
WITH latest AS (
 SELECT 'carbon' AS source_id,max(period_start) AS observed_at FROM core.carbon_observation
   WHERE source_id='carbon' AND region_id=0 AND actual IS NOT NULL AND period_start<now()
 UNION ALL SELECT 'regional',max(period_start) FROM core.carbon_observation
   WHERE source_id='regional' AND region_id BETWEEN 1 AND 14 AND forecast IS NOT NULL AND period_start<now()
 UNION ALL SELECT 'mix',max(period_start) FROM core.generation_share
   WHERE source_id='mix' AND region_id=0 AND period_start<now()
 UNION ALL SELECT 'elexon',max(period_start) FROM core.generation_outturn WHERE period_start<now()
 UNION ALL SELECT 'demand',max(period_start) FROM core.demand_observation
   WHERE observation_kind='A' AND period_start<now()
 UNION ALL SELECT 'factors',max(updated_at) FROM core.carbon_factor
)
SELECT s.*,l.observed_at,r.finished_at AS last_success_at,
 extract(epoch FROM now()-l.observed_at)/60 AS age_minutes,
 l.observed_at IS NULL OR l.observed_at<now()-s.stale_minutes*interval '1 minute' AS stale
FROM ops.data_source s LEFT JOIN latest l ON s.id=l.source_id
LEFT JOIN LATERAL(SELECT finished_at FROM ops.ingestion_run
 WHERE source_id=s.id AND status='success' AND collection_phase<>'recovery'
 ORDER BY finished_at DESC LIMIT 1) r ON true;
