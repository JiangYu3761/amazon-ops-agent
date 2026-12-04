"""Run and evidence transaction boundaries on the disposable workflow database."""
import hashlib
import os
import secrets
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from test_competitor_artifacts import sample_evidence


@unittest.skipUnless(os.getenv('WORKFLOW_INTEGRATION') == '1', 'requires disposable PostgreSQL')
class CompetitorArtifactIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not urlsplit(os.environ['DATABASE_URL']).path.startswith('/homa_workflow_test_'):
            raise RuntimeError('Evidence integration must not run on a business database')
        from fastapi.testclient import TestClient
        from app.db import connection
        from app.main import app
        from app.workflow_auth import COOKIE
        cls.db = staticmethod(connection)
        token = secrets.token_urlsafe(32)
        with cls.db() as conn:
            cls.user = conn.execute("INSERT INTO app_users(email,display_name) VALUES(%s,'取证测试') RETURNING id",
                                    (uuid4().hex + '@example.test',)).fetchone()['id']
            conn.execute("INSERT INTO workflow_accounts(user_id,password_hash,is_admin) VALUES(%s,'test',false)", (cls.user,))
            conn.execute("INSERT INTO workflow_sessions VALUES(%s,%s,now()+interval '1 hour')",
                         (hashlib.sha256(token.encode()).hexdigest(), cls.user))
        cls.client = TestClient(app, cookies={COOKIE: token})
        cls.anonymous = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.anonymous.close()
        with cls.db() as conn:
            conn.execute('DELETE FROM workflow_sessions WHERE user_id=%s', (cls.user,))
            conn.execute('DELETE FROM workflow_accounts WHERE user_id=%s', (cls.user,))
            conn.execute('DELETE FROM app_users WHERE id=%s', (cls.user,))

    def setUp(self):
        self.products = []
        with self.db() as conn:
            for _ in range(2):
                self.products.append(conn.execute("INSERT INTO products(model,name,marketplace) VALUES(%s,'取证','US') RETURNING id",
                                                  (uuid4().hex,)).fetchone()['id'])
            self.target = conn.execute("""INSERT INTO competitor_targets(marketplace,kind,value,postal_code,max_pages)
                VALUES('US','keyword',%s,'10001',3) RETURNING id""", ('fixture-' + uuid4().hex,)).fetchone()['id']
            self.subscription = conn.execute('INSERT INTO competitor_subscriptions(product_id,target_id) VALUES(%s,%s) RETURNING id',
                                             (self.products[0], self.target)).fetchone()['id']
        self.addCleanup(self.remove_fixtures)

    def remove_fixtures(self):
        with self.db() as conn:
            conn.execute('DELETE FROM competitor_targets WHERE id=%s', (self.target,))
            conn.execute('DELETE FROM products WHERE id=ANY(%s)', (self.products,))

    def claim(self):
        from app.competitor_worker import claim_target
        with self.db() as conn:
            conn.execute('UPDATE competitor_targets SET next_due_at=now(),retry_at=NULL WHERE id=%s', (self.target,))
        job = claim_target(('US',))
        self.assertEqual(job['id'], self.target)
        return job

    def observe(self, source=None):
        from app.competitor_worker import execute_target
        source = source or sample_evidence()
        data = dict(results=source['results'], pages=len(source['pages']), requested_pages=3, end_reason='depth_limit')
        self.assertTrue(execute_target(self.claim(), collector=Mock(return_value=dict(data=data, evidence=source))))
        with self.db() as conn:
            return conn.execute('SELECT * FROM competitor_runs WHERE target_id=%s ORDER BY observed_at DESC LIMIT 1',
                                (self.target,)).fetchone()

    def url(self, run, product=0):
        return f"/api/competitors/products/{self.products[product]}/runs/{run['id']}"

    def test_bytes_are_atomic_immutable_scoped_and_never_embedded_in_json(self):
        from psycopg.errors import CheckViolation, RaiseException
        run = self.observe()
        url = self.url(run)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        manifest = response.json()['evidence']
        self.assertNotIn('_artifacts', manifest)
        self.assertEqual(manifest['verification']['passed_pages'], [1, 2, 3])
        screenshot = manifest['pages'][0]['screenshot_url']
        downloaded = self.client.get(screenshot)
        self.assertEqual(downloaded.content, b'\xff\xd8fixture\xff\xd9')
        self.assertIn('no-store', downloaded.headers['cache-control'])
        self.assertEqual(downloaded.headers['content-type'], 'image/jpeg')
        self.assertEqual(self.anonymous.get(screenshot).status_code, 401)
        self.assertEqual(self.client.get(self.url(run, 1) + '/pages/1/screenshot').status_code, 404)
        self.assertEqual(self.client.get(url + '/pages/17/screenshot').status_code, 404)
        self.assertEqual(self.client.get(url + '/pages/0/screenshot').status_code, 422)
        html = self.client.get(manifest['pages'][0]['html_url'])
        self.assertIn('attachment', html.headers['content-disposition'])
        exported = self.client.get(url + '/export.csv')
        self.assertEqual(exported.status_code, 200)
        self.assertIn('页面采集时间', exported.text)
        self.assertEqual(self.anonymous.get(url + '/export.csv').status_code, 401)
        self.assertEqual(self.client.get(self.url(run, 1) + '/export.csv').status_code, 404)
        with self.db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) n FROM competitor_artifacts WHERE run_id=%s', (run['id'],)).fetchone()['n'], 6)
            with self.assertRaises(RaiseException), conn.transaction():
                conn.execute("UPDATE competitor_artifacts SET content=content WHERE run_id=%s", (run['id'],))
            with self.assertRaises(CheckViolation), conn.transaction():
                conn.execute("""INSERT INTO competitor_artifacts(run_id,page,kind,mime_type,sha256,size_bytes,content)
                    VALUES(%s,4,'screenshot','image/jpeg',%s,3,%s)""", (run['id'], '0' * 64, b'bad'))

    def test_failed_page_keeps_its_evidence_and_does_not_generate_changes(self):
        from app.competitor_collector import CollectionError
        from app.competitor_worker import execute_target
        baseline = self.observe()
        source = sample_evidence(fail_at=2)
        failure = CollectionError('Fixture wrong page', partial_evidence=source)
        self.assertTrue(execute_target(self.claim(), collector=Mock(side_effect=failure)))
        with self.db() as conn:
            run = conn.execute('SELECT * FROM competitor_runs WHERE target_id=%s ORDER BY observed_at DESC LIMIT 1',
                               (self.target,)).fetchone()
            self.assertEqual(run['status'], 'failed')
            self.assertIsNone(run['data'])
            self.assertEqual(run['evidence']['verification']['missing_pages'], [3])
            self.assertEqual(conn.execute('SELECT count(*) n FROM competitor_artifacts WHERE run_id=%s', (run['id'],)).fetchone()['n'], 4)
            self.assertEqual(conn.execute('SELECT count(*) n FROM competitor_changes WHERE subscription_id=%s',
                                         (self.subscription,)).fetchone()['n'], 0)
            self.assertEqual(conn.execute('SELECT status FROM competitor_runs WHERE id=%s', (baseline['id'],)).fetchone()['status'], 'success')

    def test_lost_lease_and_transaction_failure_leave_no_orphan_artifacts(self):
        from app.competitor_worker import _publish, execute_target
        job = self.claim()
        source = sample_evidence()
        snapshot = dict(data={'results': source['results'], 'pages': 3}, evidence={**source, 'collection_source': 'server'})
        with self.db() as conn:
            self.assertFalse(_publish(conn, {**job, 'lease_token': uuid4()}, snapshot, None, False, None))
        from app.competitor_artifacts import store_artifacts

        def fail_after_one(conn, run_id, attachments):
            store_artifacts(conn, run_id, attachments[:1])
            raise RuntimeError('Synthetic write failure')

        with patch('app.competitor_artifacts.store_artifacts', side_effect=fail_after_one), self.assertRaises(RuntimeError):
            execute_target(job, collector=Mock(return_value=snapshot))
        with self.db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) n FROM competitor_runs WHERE target_id=%s', (self.target,)).fetchone()['n'], 0)
            self.assertEqual(conn.execute('SELECT count(*) n FROM competitor_artifacts a JOIN competitor_runs r ON r.id=a.run_id WHERE r.target_id=%s',
                                         (self.target,)).fetchone()['n'], 0)

    def test_bad_manifest_records_failure_without_publishing_false_success(self):
        source = sample_evidence()
        source['_artifacts'][0]['sha256'] = '0' * 64
        run = self.observe(source)
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(run['evidence']['reason_code'], 'evidence_invalid')
        self.assertEqual(run['evidence']['verification']['captured_pages'], [])
        with self.db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) n FROM competitor_artifacts WHERE run_id=%s', (run['id'],)).fetchone()['n'], 0)

    def test_verified_runs_start_a_new_baseline_and_then_compare_with_each_other(self):
        from app.competitor_worker import execute_target
        legacy = dict(data={'results': [{'page': 1, 'asin': 'B000000001', 'organic_rank': 1}]}, evidence={})
        execute_target(self.claim(), collector=Mock(return_value=legacy))
        self.observe()
        with self.db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) n FROM competitor_changes WHERE subscription_id=%s', (self.subscription,)).fetchone()['n'], 0)
        source = sample_evidence()
        source['results'][0]['asin'] = 'B000000002'
        self.observe(source)
        with self.db() as conn:
            changes = conn.execute('SELECT field FROM competitor_changes WHERE subscription_id=%s', (self.subscription,)).fetchall()
            self.assertEqual([change['field'] for change in changes], ['organic_first_page'])
