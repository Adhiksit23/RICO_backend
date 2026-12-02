"""Write one traceability snapshot using the caller's transaction and resolved part ID."""

import re


def store_inspection(cur, data, part_id, id_client, id_machine, manufactured_on,
                     shot_number, production_date):
    part = data['part']
    status = (part.get('status') or '').strip() or None
    cur.execute("""
        INSERT INTO part (id_part, id_die, id_client, id_machine, manufactored_on,
                          created_at, updated_at, enabled, customer_qr, shot_number, production_date, status)
        VALUES (%s, %s, %s, %s, %s, NOW(), NOW(), TRUE, %s, %s, %s, COALESCE(%s, 'in_progress'))
        ON CONFLICT (id_part) DO UPDATE SET
            id_die = EXCLUDED.id_die, id_client = EXCLUDED.id_client,
            id_machine = EXCLUDED.id_machine, manufactored_on = EXCLUDED.manufactored_on,
            updated_at = NOW(), enabled = TRUE,
            customer_qr = COALESCE(NULLIF(EXCLUDED.customer_qr, ''), part.customer_qr),
            shot_number = EXCLUDED.shot_number, production_date = EXCLUDED.production_date,
            status = COALESCE(%s, part.status)
        RETURNING status
    """, (part_id, part['die'], id_client, id_machine, manufactured_on, part.get('customerQr'),
          shot_number, production_date, status, status))
    # The part upsert locks this part until commit, serializing both traceability writers.
    active_status = (cur.fetchone()[0] or '').strip().upper() in ('NG', 'IN_PROGRESS')

    rejection = data.get('rejection') or {}
    reason = rejection.get('reason')
    normalized = (reason or '').strip().upper()
    plc = bool(re.match(r'^PLC[-_ ]*COMM', normalized))
    has_reason = normalized not in ('', 'NA', 'N/A', 'OK')
    # Keep this classifier consistent with the historical cleanup in migration 009.
    existing_genuine = """UPPER(BTRIM(COALESCE(part_quality.defect_type, ''))) NOT IN ('', 'NA', 'N/A', 'OK')
                          AND BTRIM(part_quality.defect_type) !~* '^PLC[-_ ]*COMM'"""

    if has_reason:
        cur.execute(f"""
            INSERT INTO part_quality (id_part, id_die, id_client, id_machine, manufactored_on,
                                      created_at, updated_at, enabled, defect_type, category, zone, sub_zone, view)
            VALUES (%s, %s, %s, %s, %s, NOW(), NOW(), %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id_part) DO UPDATE SET
                id_die = EXCLUDED.id_die, id_client = EXCLUDED.id_client,
                id_machine = EXCLUDED.id_machine, manufactored_on = EXCLUDED.manufactored_on,
                updated_at = NOW(), enabled = EXCLUDED.enabled, defect_type = EXCLUDED.defect_type,
                category = EXCLUDED.category, zone = EXCLUDED.zone,
                sub_zone = EXCLUDED.sub_zone, view = EXCLUDED.view
            WHERE NOT (%s AND ({existing_genuine}))
        """, (part_id, part['die'], id_client, id_machine, manufactured_on, active_status and not plc,
              reason, rejection.get('category'), rejection.get('zone'), rejection.get('subZone'),
              rejection.get('view'), plc))
        if not plc or status is None:
            return

    # An explicit null rejection or placeholder reason is a clearance; an omitted
    # rejection (or a partial object without reason) supplies no new defect information.
    cleared = not has_reason and ('reason' in rejection or ('rejection' in data and data['rejection'] is None))
    if cleared or status is not None:
        cur.execute(f"""
            UPDATE part_quality SET enabled = (%s AND ({existing_genuine})), updated_at = NOW()
            WHERE id_part = %s AND enabled IS DISTINCT FROM (%s AND ({existing_genuine}))
        """, (active_status and not cleared, part_id, active_status and not cleared))
