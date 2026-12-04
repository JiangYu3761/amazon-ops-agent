"""Check operator health reports against real attempts, including partial and recovered slots."""
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'competitor_status.py'
if not SCRIPT.is_file():
    SCRIPT = Path('/app/competitor_status.py')


class _FixtureResult:
    def __init__(self, data):
        self.data = data

    def fetchone(self):
        return deepcopy(self.data)

    def fetchall(self):
        return deepcopy(self.data)


class _FixtureConnection:
    """Read-only SQL result fixtures; no database connection is opened."""
    def __init__(self, targets, attempts, online=True):
        self.targets = targets
        self.attempts = attempts
        self.online = online

    def execute(self, query, params=None):
        if 'FROM competitor_worker_heartbeat' in query:
            return _FixtureResult({'checked_at': '2026-12-05T08:03:00Z',
                                   'last_heartbeat': '2026-12-05T08:02:59Z', 'online': self.online})
        if 'WITH recent AS' in query:
            return _FixtureResult(self.attempts.get(params['target'], []))
        if 'FROM competitor_subscriptions s JOIN competitor_targets' in query:
            return _FixtureResult(self.targets)
        raise AssertionError('Unexpected SQL in status fixture')


class CompetitorStatusFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('status_report_fixture', SCRIPT)
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def setUp(self):
        self.product = uuid4()
        self.keyword = 'indoor camera'
        self.target = {'id': 'target-1', 'value': self.keyword, 'subscription_id': 'subscription-1',
                       'enabled': True, 'collecting': False, 'missed_cadence': False,
                       'next_due_at': '2026-12-05T12:00:00Z', 'retry_at': None,
                       'last_success_at': '2026-12-05T04:02:00Z'}

    def verification(self, pages=17, end_reason='depth_limit'):
        return {'status': 'passed', 'requested_pages': 17, 'captured_pages': list(range(1, pages + 1)),
                'passed_pages': list(range(1, pages + 1)), 'failed_pages': [], 'missing_pages': [],
                'not_applicable_pages': list(range(pages + 1, 18)) if end_reason == 'end_of_results' else [],
                'end_reason': end_reason}

    def attempt(self, verification=None, *, status='success', pages=17, attempt=1, run_id='run-1',
                scheduled='2026-12-05T08:00:00Z'):
        return {'id': run_id, 'scheduled_at': scheduled, 'observed_at': '2026-12-05T08:02:00Z',
                'attempt': attempt, 'status': status, 'error': None if status == 'success' else 'site unavailable',
                'pages': str(pages) if pages else None, 'cards': pages * 20,
                'end_reason': verification.get('end_reason') if verification else 'depth_limit',
                'failed_page': str(pages + 1) if status == 'failed' else None, 'verification': verification}

    def report(self, attempts, *, online=True, keywords=None):
        conn = _FixtureConnection([self.target], {'target-1': attempts}, online)
        return self.module.read_report(conn, self.product, 'US', '10001', 17,
                                       keywords or [self.keyword], 2)

    def test_legacy_success_stays_healthy_but_is_explicitly_unverified(self):
        report = self.report([self.attempt()])
        self.assertEqual(report['overall'], 'healthy')
        self.assertEqual(report['targets'][0]['state'], 'success')
        self.assertFalse(report['evidence_verified'])
        self.assertIsNone(report['targets'][0]['latest_verification'])
        self.assertIsNone(report['targets'][0]['slots'][0]['attempts'][0]['verification'])

    def test_recovered_slot_preserves_each_attempts_coverage(self):
        failed = {'status': 'failed', 'requested_pages': 17, 'captured_pages': [1, 2, 3],
                  'passed_pages': [1, 2], 'failed_pages': [3], 'missing_pages': list(range(4, 18)),
                  'not_applicable_pages': [], 'end_reason': 'failed'}
        passed = self.verification()
        report = self.report([self.attempt(failed, status='failed', pages=2),
                              self.attempt(passed, attempt=2, run_id='retry-2')])
        target = report['targets'][0]
        self.assertTrue(report['evidence_verified'])
        self.assertEqual(report['overall'], 'healthy')
        self.assertEqual(target['latest_verification'], passed)
        slot, = target['slots']
        self.assertTrue(slot['recovered'])
        self.assertEqual([a['status'] for a in slot['attempts']], ['partial', 'success'])
        self.assertEqual(slot['attempts'][0]['verification'], failed)
        self.assertEqual(slot['attempts'][1]['verification'], passed)

    def test_latest_failure_never_falls_back_to_older_verified_success(self):
        report = self.report([self.attempt(status='failed', pages=0),
                              self.attempt(self.verification(), run_id='old-success',
                                           scheduled='2026-12-05T04:00:00Z')])
        target = report['targets'][0]
        self.assertEqual(target['latest_status'], 'failed')
        self.assertEqual(report['overall'], 'degraded')
        self.assertFalse(report['evidence_verified'])
        self.assertIsNone(target['latest_verification'])
        self.assertEqual(target['slots'][1]['attempts'][0]['verification']['status'], 'passed')
        self.assertIsNotNone(target['last_success_at'])
        contradictory = self.report([self.attempt(self.verification(), status='failed')])
        self.assertEqual(contradictory['targets'][0]['latest_verification']['status'], 'passed')
        self.assertFalse(contradictory['evidence_verified'])

    def test_quality_changes_update_state_key_without_new_observation(self):
        legacy = self.report([self.attempt()])
        passed = self.report([self.attempt(self.verification())])
        incomplete = self.verification()
        incomplete['captured_pages'] = list(range(1, 17))
        incomplete['passed_pages'] = list(range(1, 17))
        incomplete['missing_pages'] = [17]
        missing = self.report([self.attempt(incomplete)])
        self.assertNotEqual(legacy['state_key'], passed['state_key'])
        self.assertNotEqual(passed['state_key'], missing['state_key'])
        self.assertEqual(legacy['observations_key'], passed['observations_key'])
        self.assertEqual(passed['observations_key'], missing['observations_key'])
        self.assertEqual(missing['overall'], 'healthy')
        self.assertFalse(missing['evidence_verified'])
        reordered = dict(reversed(list(self.verification().items())))
        self.assertEqual(passed['state_key'], self.report([self.attempt(reordered)])['state_key'])

    def test_confirmed_early_end_passes_and_incomplete_claims_fail_closed(self):
        early = self.verification(3, 'end_of_results')
        self.assertTrue(self.report([self.attempt(early, pages=3)])['evidence_verified'])
        without_explicit_tail = deepcopy(early)
        without_explicit_tail.pop('not_applicable_pages')
        self.assertTrue(self.report([self.attempt(without_explicit_tail, pages=3)])['evidence_verified'])
        invalid = [None, {}, {'status': 'passed'}, {**early, 'requested_pages': 3},
                   {**early, 'captured_pages': [1, 2]}, {**early, 'missing_pages': [4]},
                   {**early, 'failed_pages': [3]}, {**early, 'not_applicable_pages': [4]},
                   {**early, 'passed_pages': [True, 2, 3]}, {**early, 'captured_pages': '1,2,3'},
                   {**early, 'passed_pages': [1, 3], 'captured_pages': [1, 3]},
                   {**early, 'passed_pages': [1, 2, 3, 3]}, self.verification(3)]
        for verification in invalid:
            with self.subTest(verification=verification):
                self.assertFalse(self.report([self.attempt(verification, pages=3)])['evidence_verified'])

    def test_evidence_quality_is_independent_of_worker_health_and_requires_every_target(self):
        attempts = [self.attempt(self.verification())]
        offline = self.report(attempts, online=False)
        self.assertEqual(offline['overall'], 'degraded')
        self.assertTrue(offline['evidence_verified'])
        missing = self.report(attempts, keywords=[self.keyword, 'doorbell camera'])
        self.assertEqual(missing['targets'][1]['state'], 'missing')
        self.assertIsNone(missing['targets'][1]['latest_verification'])
        self.assertFalse(missing['evidence_verified'])


@unittest.skipUnless(os.getenv('WORKFLOW_INTEGRATION') == '1', 'requires disposable PostgreSQL')
class CompetitorStatusTests(unittest.TestCase):
    def setUp(self):
        if not urlsplit(os.environ['DATABASE_URL']).path.startswith('/homa_workflow_test_'):
            raise RuntimeError('Status fixtures require a disposable database')
        import psycopg
        from psycopg.rows import dict_row
        spec = importlib.util.spec_from_file_location('status_report', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.read_report = module.read_report
        self.conn = psycopg.connect(os.environ['DATABASE_URL'], row_factory=dict_row)
        # No committed fixtures. CLI test below sees the preexisting, isolated workspace.
        self.addCleanup(self.conn.close)
        self.product = self.conn.execute("""INSERT INTO products(model,name,marketplace)
            VALUES(%s,'status fixture','US') RETURNING id""", (uuid4().hex,)).fetchone()['id']
        self.keyword = 'fixture-' + uuid4().hex
        self.target = self.conn.execute("""INSERT INTO competitor_targets(marketplace,postal_code,kind,value,max_pages)
            VALUES('US','10001','keyword',%s,17) RETURNING id""", (self.keyword,)).fetchone()['id']
        self.sub = self.conn.execute("""INSERT INTO competitor_subscriptions(target_id,product_id)
            VALUES(%s,%s) RETURNING id""", (self.target,self.product)).fetchone()['id']
        self.time = self.conn.execute("SELECT now() AS t").fetchone()['t']
        self.conn.execute("DELETE FROM competitor_worker_heartbeat")
        self.conn.execute("INSERT INTO competitor_worker_heartbeat(worker_id) VALUES('status-isolated')")

    def report(self, limit=1):
        return self.read_report(self.conn, self.product, 'US', '10001', 17, [self.keyword], limit)

    def observe(self, attempt, status, pages=0, age=0):
        from psycopg.types.json import Jsonb
        data = Jsonb({'results': [{'asin':'B0SAMPLE00'}], 'pages': pages, 'end_reason':'depth_limit'})
        partial = Jsonb({'results': [{'asin':'B0SAMPLE00'}], 'completed_pages': pages, 'failed_page': pages+1})
        success = status == 'success'
        run = self.conn.execute("""INSERT INTO competitor_runs(target_id,scheduled_at,attempt,status,error,data,evidence)
            VALUES(%s,%s::timestamptz-%s*interval '1 hour',%s,%s,%s,%s,%s) RETURNING id""",
            (self.target, self.time, age, attempt, status, None if success else 'site unavailable',
             data if success else None, partial if not success and pages else None)).fetchone()['id']
        self.conn.execute("INSERT INTO competitor_subscription_runs VALUES(%s,%s)", (self.sub,run))

    def test_grouped_retries_preserve_partial_and_report_recovery(self):
        self.assertEqual(self.report()['overall'], 'pending')
        self.observe(1, 'success', 17, age=4)
        self.observe(1, 'failed')
        failed = self.report()
        self.assertEqual(failed['overall'], 'degraded')
        self.assertEqual(failed['targets'][0]['latest_pages'], 0)
        self.observe(2, 'failed', 3)
        partial = self.report()
        self.assertEqual(partial['targets'][0]['latest_status'], 'partial')
        self.assertNotEqual(failed['state_key'],partial['state_key'])
        self.observe(3, 'success', 17)
        recovered = self.report()
        self.assertEqual(recovered['overall'], 'healthy')
        slot, = recovered['targets'][0]['slots']
        self.assertTrue(slot['recovered'])
        self.assertEqual([(a['status'],a['pages']) for a in slot['attempts']],
                         [('failed',0),('partial',3),('success',17)])
        self.assertNotEqual(recovered['observations_key'], partial['observations_key'])
        self.assertEqual(self.report(2)['observations_key'], recovered['observations_key'])
        self.assertEqual(len(self.report(2)['targets'][0]['slots']), 2)
        self.conn.execute("UPDATE competitor_worker_heartbeat SET updated_at=now()-interval '71 seconds'")
        offline = self.report()
        self.assertFalse(offline['worker']['online'])
        self.assertEqual(offline['overall'], 'degraded')
        self.assertNotEqual(offline['state_key'], recovered['state_key'])
        self.assertEqual(offline['observations_key'], recovered['observations_key'])
        self.conn.execute("UPDATE competitor_worker_heartbeat SET updated_at=now()")
        self.assertEqual(self.report()['state_key'], recovered['state_key'])

    def test_paused_missing_new_subscription_and_overdue(self):
        self.conn.execute("UPDATE competitor_targets SET next_due_at=now()-interval '5 hours' WHERE id=%s", (self.target,))
        self.assertEqual(self.report()['targets'][0]['state'], 'overdue')
        self.conn.execute("UPDATE competitor_subscriptions SET enabled=false WHERE id=%s", (self.sub,))
        self.assertEqual(self.report()['targets'][0]['state'], 'paused')
        self.assertIsNone(self.report()['targets'][0]['next_attempt_at'])
        inaccessible = self.read_report(self.conn, uuid4(), 'US', '10001', 17, [self.keyword], 1)
        self.assertEqual(inaccessible['targets'][0]['state'], 'missing')
        self.assertEqual(inaccessible['targets'][0]['slots'], [])

    def test_server_wait_spanning_a_slot_is_not_overdue(self):
        self.observe(1, 'failed', age=9)
        deadline = self.conn.execute("""
            UPDATE competitor_targets SET next_due_at=now()-interval '5 hours',
                retry_at=now()+interval '1 hour' WHERE id=%s RETURNING retry_at""", (self.target,)).fetchone()['retry_at']
        target = self.report()['targets'][0]
        self.assertEqual(target['state'], 'failed')
        self.assertEqual(target['next_attempt_at'], deadline)

    def test_command_returns_parseable_json_without_dsn_on_connection_failure(self):
        args = [sys.executable, str(SCRIPT), '--product-id',str(self.product),'--marketplace','US',
                '--postal-code','10001','--keyword',self.keyword]
        result = subprocess.run(args, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)['targets'][0]['state'], 'missing')
        env = dict(os.environ, DATABASE_URL='postgresql:///fixture?host=/tmp/nonexistent-status-postgres')
        result = subprocess.run(args, env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)['overall'], 'unavailable')
        self.assertNotIn('postgresql:', result.stdout + result.stderr)
