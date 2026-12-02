"""Exercise the live poller without a PLC, persisted plant state or external DB."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from services import iot_scheduler, shot_update as plc
from services.history_scan import IncompleteScan, scan_windows


def response(field, rows, more=False):
    return Mock(**{'json.return_value': {field: rows, 'pagination': {'hasNextPage': more}}})


def shot(n):
    return dict(shot_number=n, shot_month=12, shot_day=31, shot_hour=23,
                shot_minute=59, recorded_at='2026-12-31T23:59:00',
                machine_name='UBE-2', die_name='S14', cycle_time=10)


class TestShotPoll(unittest.TestCase):
    def setUp(self):
        plc._committed_snapshots.clear()
        self.addCleanup(plc._committed_snapshots.clear)
        self.end = datetime(2027, 1, 1, 0, 1, tzinfo=plc.IST)
        self.before = self.end - timedelta(minutes=2)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / 'shot.json'
        state_patch = patch.object(plc, 'STATE_FILE', self.state)
        state_patch.start()
        self.addCleanup(state_patch.stop)
        plc._save_position('completed_through', self.before)

        # Run the actual part/parameter/job upserts, including rollback and rowcount.
        # Only the driver placeholders differ for this disposable SQL database.
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''
            ATTACH DATABASE ':memory:' AS rico;
            CREATE TABLE client(id_client, name); INSERT INTO client VALUES ('1','Suzuki');
            CREATE TABLE machine(id_client, id_machine); INSERT INTO machine VALUES ('1','2');
            CREATE TABLE part(id_part PRIMARY KEY, id_die, id_client, id_machine, manufactored_on,
                created_at, enabled, shot_number, production_date, status);
            CREATE TABLE operating_parameter(id_part, id_die, id_client, id_machine, parameter_name,
                UOM, enabled, value, recomended_lower_tolerance, recomended_upper_tolerance,
                created_at, updated_at, UNIQUE(id_part, parameter_name));
            CREATE TABLE rico.predict_monitor_job(id_part, id_die, trigger);
        ''')
        class Cursor(sqlite3.Cursor):
            def execute(self, sql, args):
                return super().execute(sql.replace('%s', '?'),
                                       tuple(v.isoformat() if hasattr(v, 'isoformat') else v for v in args))
        connection = Mock(cursor=lambda: self.db.cursor(Cursor), commit=self.db.commit, rollback=self.db.rollback)
        driver = patch.object(plc.psycopg2, 'connect', return_value=connection)
        driver.start()
        self.addCleanup(driver.stop)

    def poll(self, *pages):
        with patch.object(plc.requests, 'get', side_effect=pages) as fetch:
            saved = plc.get_iot_data_shot('test', now=self.end)
            return saved, parse_qs(urlsplit(fetch.call_args_list[0].args[0]).query)

    def test_timeout_then_retry_across_new_year_and_late_arrival(self):
        page1 = response('data', [shot(104), shot(103)], True)
        with self.assertRaises(IncompleteScan) as err:
            self.poll(page1, TimeoutError())
        self.assertEqual(err.exception.page, 2)
        self.assertEqual(json.loads(self.state.read_text())['completed_through'], self.before.isoformat())
        saved, query = self.poll(page1, response('data', [shot(102), shot(101)]))
        self.assertEqual(len(saved), 4)
        self.assertTrue(query['from'][0].startswith('2026-12-31'))
        self.assertEqual(query['to'], ['2027-01-01T00:01:00'])
        self.assertEqual(json.loads(self.state.read_text())['completed_through'], self.end.isoformat())
        plc._committed_snapshots.clear()  # simulate a process restart before replay
        # Replay, with a late row behind an already-processed row on page 2.
        saved, _ = self.poll(page1, response('data', [shot(102), shot(100), shot(101)]))
        self.assertEqual(saved, [('S14', plc.build_part_id(shot(100)))])
        self.assertEqual(self.db.execute('select shot_number from part order by 1').fetchall(),
                         [(n,) for n in range(100, 105)])
        jobs = self.db.execute('select id_part, count(*) from rico.predict_monitor_job group by 1').fetchall()
        self.assertCountEqual(jobs, [(plc.build_part_id(shot(n)), 1) for n in range(100, 105)])

    def test_outbox_failure_rolls_back_part_and_parameters(self):
        self.db.execute('DROP TABLE rico.predict_monitor_job')
        with self.assertRaises(IncompleteScan):
            self.poll(response('data', [shot(101)]))
        for table in ('part', 'operating_parameter'):
            self.assertEqual(self.db.execute('SELECT count(*) FROM ' + table).fetchone(), (0,))
        self.assertEqual(json.loads(self.state.read_text())['completed_through'], self.before.isoformat())

    def test_incomplete_status_visible_after_scheduler_run(self):
        with patch.object(plc, 'get_auth_token_shot', return_value='test'), \
                patch.object(iot_scheduler, 'IOT_SYNC_INCLUDE_LEGACY', False), \
                patch.object(plc, '_scan_position', return_value=(datetime.now(plc.IST) - timedelta(minutes=1), True)), \
                patch.object(plc.requests, 'get', return_value=Mock(**{'json.return_value': {'error': 'unavailable'}})):
            result = iot_scheduler.run_iot_sync('test')
        self.assertEqual(result['status'], 'incomplete')
        last = iot_scheduler.get_iot_status()['last_result']
        self.assertEqual(last['failed_page'], 1)
        self.assertIsNotNone(last['completed_through'])

    def test_page_cap_splits_before_checkpointing(self):
        def fetch(lo, hi, page):
            more = (hi-lo) > timedelta(minutes=1)
            return {'data': [{'lo': lo}], 'pagination': {'hasNextPage': more}}
        windows = list(scan_windows(self.before, self.end, fetch, 'data', max_pages=1))
        self.assertEqual([(rows[0][1]['lo'], hi) for hi, rows in windows],
                         [(self.before, self.before + timedelta(minutes=1)),
                          (self.before + timedelta(minutes=1), self.end)])


class TestInspectionPoll(unittest.TestCase):
    def test_failed_full_scan_retries_past_unchanged_page(self):
        from services import predictor as p
        path = '/historical?dateFrom=2025-01-01T06:00:00&dateTo=2025-01-02T06:00:00&page=1'
        rows = [{'part': {'id': str(n)}, 'shot': {'number': n}} for n in (1, 2, 3)]
        def pages():
            return [response('records', [rows[2]], True), response('records', rows[1::-1])]
        with patch.object(p, '_snapshot_cache', {}), patch.object(p, '_last_full_scan', None):
            with patch.object(p.requests, 'get', side_effect=pages()), patch.object(p, 'process_data'):
                p.get_iot_data('test', path)
            rows[0]['part']['status'] = 'NG'  # changed inspection on the older page
            p._last_full_scan -= 901
            with patch.object(p.requests, 'get', side_effect=pages()), \
                    patch.object(p, 'process_data', side_effect=RuntimeError('DB unavailable')), \
                    self.assertRaises(IncompleteScan):
                p.get_iot_data('test', path)
            self.assertIsNone(p._last_full_scan)
            with patch.object(p.requests, 'get', side_effect=pages()), patch.object(p, 'process_data') as store:
                p.get_iot_data('test', path)
                store.assert_called_once_with(rows[0])
            self.assertIsNotNone(p._last_full_scan)
