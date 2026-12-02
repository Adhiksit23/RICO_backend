-- One-time cleanup of existing flags. Does not change inspection status or defect details.
BEGIN;
LOCK TABLE rico.part, rico.part_quality IN SHARE ROW EXCLUSIVE MODE;

CREATE TEMP VIEW quality_flag_changes AS
SELECT * FROM (
    SELECT q.id_part, p.status, q.defect_type, q.enabled,
           CASE
               WHEN upper(btrim(p.status)) = 'OK'
                 OR upper(btrim(coalesce(q.defect_type, ''))) IN ('', 'NA', 'N/A', 'OK')
                 OR btrim(q.defect_type) ~* '^PLC[-_ ]*COMM' THEN FALSE
               WHEN upper(btrim(p.status)) IN ('NG', 'IN_PROGRESS') THEN TRUE
               ELSE q.enabled  -- unknown inspection status: leave for reconciliation
           END AS wanted
    FROM rico.part_quality q LEFT JOIN rico.part p ON p.id_part = q.id_part
) flags WHERE enabled IS DISTINCT FROM wanted;

-- Preview: counts of rows whose flags will change, including old IN_PROGRESS parts.
SELECT status, defect_type, wanted AS new_enabled, count(*) AS affected
FROM quality_flag_changes GROUP BY status, defect_type, wanted ORDER BY status, defect_type;

UPDATE rico.part_quality q SET enabled = changes.wanted, updated_at = NOW()
FROM quality_flag_changes changes WHERE q.id_part = changes.id_part;

DROP VIEW quality_flag_changes;
COMMIT;
