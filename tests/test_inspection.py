"""Integration checks. Set INSPECTION_TEST_DSN to a disposable PostgreSQL database."""

import os
from pathlib import Path
import unittest

import psycopg2

from services.inspection import store_inspection


@unittest.skipUnless(os.getenv('INSPECTION_TEST_DSN'), 'requires INSPECTION_TEST_DSN')
class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.conn = psycopg2.connect(os.environ['INSPECTION_TEST_DSN'])
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()
        self.cur.execute('''
            CREATE TEMP TABLE part (id_part text PRIMARY KEY, id_client text, id_die text, id_machine text,
                manufactored_on timestamp, created_at timestamp, updated_at timestamp, enabled boolean,
                customer_qr text, shot_number integer, production_date date, status text NOT NULL);
            CREATE TEMP TABLE part_quality (LIKE part INCLUDING ALL, defect_type text, category text,
                zone text, sub_zone text, view text);
            ALTER TABLE part_quality DROP COLUMN status;
        ''')

    def send(self, status=None, **fields):
        data = {'part': {'die': 'S14'}, **fields}
        if status is not None:
            data['part']['status'] = status
        store_inspection(self.cur, data, '1', 'C', 'M', None, 7, None)
        self.cur.execute('SELECT status, defect_type, q.zone, q.enabled FROM part p '
                         'LEFT JOIN part_quality q USING (id_part)')
        rows = self.cur.fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_plc_genuine_conflicts_and_omissions(self):
        plc = {'reason': ' plc_communication timeout ', 'zone': 'A'}
        self.assertEqual(self.send(rejection=plc), ('in_progress', plc['reason'], 'A', False))
        self.assertEqual(self.send('NG', rejection={'reason': 'Crack', 'zone': 'B'}), ('NG', 'Crack', 'B', True))
        self.assertEqual(self.send(' ', rejection=plc), ('NG', 'Crack', 'B', True))
        self.assertEqual(self.send('OK'), ('OK', 'Crack', 'B', False))
        self.assertEqual(self.send(rejection=plc), ('OK', 'Crack', 'B', False))
        self.assertEqual(self.send('IN_PROGRESS', rejection={}), ('IN_PROGRESS', 'Crack', 'B', True))
        self.assertEqual(self.send(), ('IN_PROGRESS', 'Crack', 'B', True))
        self.assertEqual(self.send(rejection={'reason': None}), ('IN_PROGRESS', 'Crack', 'B', False))

    def test_no_defect_created_by_status_or_placeholder(self):
        for fields in ({}, {'rejection': None}, {'rejection': {'reason': ' NA '}}):
            self.assertEqual(self.send('NG', **fields), ('NG', None, None, None))
        self.send('OK', rejection={'reason': 'Porosity'})
        self.assertEqual(self.send(), ('OK', 'Porosity', None, False))

    def test_migration_repairs_old_flags_without_changing_details(self):
        cases = [('OK', 'Crack', True, False), ('in_progress', 'Crack', False, True),
                 ('NG', ' plc_COMM_fault ', True, False), ('NG', 'NA', True, False),
                 ('NG', 'Porosity', True, True)]
        for n, (status, defect, before, _) in enumerate(cases):
            self.cur.execute('INSERT INTO part (id_part, status) VALUES (%s, %s)', (str(n), status))
            self.cur.execute('INSERT INTO part_quality (id_part, defect_type, enabled) VALUES (%s, %s, %s)',
                             (str(n), defect, before))
        migration = Path(__file__).resolve().parents[1] / 'migrations/009_reconcile_part_quality_enabled.sql'
        self.cur.execute(migration.read_text().replace('rico.', 'pg_temp.'))
        self.cur.execute('SELECT p.status, q.defect_type, q.enabled FROM part p JOIN part_quality q '
                         'USING (id_part) ORDER BY id_part')
        self.assertEqual(self.cur.fetchall(), [(s, d, after) for s, d, _, after in cases])
