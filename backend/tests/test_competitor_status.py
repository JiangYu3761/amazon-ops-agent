"""Check operator health reports against real attempts, including partial and recovered slots."""
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'competitor_status.py'
if not SCRIPT.is_file():
    SCRIPT = Path('/app/competitor_status.py')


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
