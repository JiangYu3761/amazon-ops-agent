"""Read-only data automation against a disposable database, never Amazon.

Run via scripts/test_process.sh. Every collector is supplied locally and all
credential values are deliberately invalid fixtures. Tests create their own
accounts without consuming the first-administrator setup flow.
"""
import copy
import os
import secrets
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo


@unittest.skipUnless(os.getenv('WORKFLOW_INTEGRATION') == '1',
                     'requires a disposable PostgreSQL test database')
class DataAutomationIntegrationTests(unittest.TestCase):
    PREFIX = 'HOMA_TEST_AUTOMATION'

    @classmethod
    def setUpClass(cls):
        from urllib.parse import urlsplit
        if not urlsplit(os.environ['DATABASE_URL']).path.startswith('/homa_workflow_test_'):
            raise RuntimeError('Never run automation integration tests against business data')
        from fastapi.testclient import TestClient
        from app.main import app
        from app.db import connection
        from app.workflow_auth import password_hash
        cls.connection = staticmethod(connection)
        cls.Client = TestClient
        cls.app = app
        cls.ids = {}
        cls.clients = {}
        cls.environment = patch.dict(os.environ, {
            'SYNC_WORKER_ENABLED': 'false',
            **{f'{cls.PREFIX}_{family}_{suffix}': 'invalid-fixture-no-live-amazon'
               for family in ('SP_API', 'ADS')
               for suffix in ('CLIENT_ID', 'CLIENT_SECRET', 'REFRESH_TOKEN')},
        })
        cls.environment.start()
        cls.addClassCleanup(cls.environment.stop)
        # An accidental real collector invocation must fail before HTTP I/O.
        cls.network_guard = patch('app.amazon_connectors._Collector.__init__',
                                  side_effect=AssertionError('live Amazon is forbidden in integration tests'))
        cls.network_guard.start()
        cls.addClassCleanup(cls.network_guard.stop)
        password = secrets.token_urlsafe(24)
        hashed = password_hash(password)
        cls.emails = {}
        with connection() as conn:
            for role in ('admin', 'member'):
                email = f'automation-{role}-{uuid4().hex}@test.example'
                cls.emails[role] = email
                row = conn.execute('INSERT INTO app_users(email,display_name) VALUES(%s,%s) RETURNING id',
                                   (email, '数据自动化测试-' + role)).fetchone()
                cls.ids[role] = row['id']
                conn.execute('INSERT INTO workflow_accounts(user_id,password_hash,is_admin) VALUES(%s,%s,%s)',
                             (row['id'], hashed, role == 'admin'))
            conn.commit()
        cls.addClassCleanup(cls.remove_accounts)
        for role in cls.ids:
            client = cls.Client(app, headers={'X-Workflow-Request': '1'})
            result = client.post('/api/workflow-auth/login', json={'email': cls.emails[role], 'password': password})
            assert result.status_code == 200, result.text
            cls.clients[role] = client
        cls.clients['anonymous'] = cls.Client(app, headers={'X-Workflow-Request': '1'})

    @classmethod
    def remove_accounts(cls):
        # In particular leave no administrator account before the existing
        # ProcessIntegrationTests exercise first-admin initialization.
        for client in cls.clients.values():
            client.close()
        with cls.connection() as conn:
            conn.execute('DELETE FROM audit_logs WHERE actor_id=ANY(%s)', (list(cls.ids.values()),))
            conn.execute('DELETE FROM workflow_accounts WHERE user_id=ANY(%s)', (list(cls.ids.values()),))
            # Business rows are removed by each test before actor identities.
            conn.execute('DELETE FROM app_users WHERE id=ANY(%s)', (list(cls.ids.values()),))
            conn.commit()

    def setUp(self):
        self.products = []
        self.connections = []
        self.addCleanup(self.remove_records)
        self.product = self.new_product()
        self.other = self.new_product()
        self.day = datetime.now(timezone.utc).astimezone(ZoneInfo('America/Los_Angeles')).date() - timedelta(days=20)

    def remove_records(self):
        with self.connection() as conn:
            if self.connections:
                for table in ('operating_api_facts', 'operating_data_coverage', 'operating_sync_artifacts',
                              'operating_sync_jobs', 'operating_product_mappings'):
                    conn.execute('DELETE FROM ' + table + ' WHERE connection_id=ANY(%s)', (self.connections,))
                conn.execute('DELETE FROM operating_connections WHERE id=ANY(%s)', (self.connections,))
            for table in ('operating_policy_history', 'operating_policies'):
                conn.execute('DELETE FROM ' + table + ' WHERE product_id=ANY(%s)', (self.products,))
            # Immutable CSV snapshots deliberately use restrictive foreign keys.
            # Only these fixtures are removed, in dependency order, in this
            # already-guarded disposable database.
            conn.execute('DELETE FROM operating_csv_artifacts WHERE product_id=ANY(%s)', (self.products,))
            conn.execute('DELETE FROM inventory_snapshots WHERE product_id=ANY(%s)', (self.products,))
            conn.execute('DELETE FROM data_imports WHERE product_id=ANY(%s)', (self.products,))
            conn.execute('DELETE FROM products WHERE id=ANY(%s)', (self.products,))
            conn.commit()

    def new_product(self, currency='USD', marketplace='US', time_zone='America/Los_Angeles'):
        with self.connection() as conn:
            row = conn.execute('''INSERT INTO products(model,name,marketplace,currency,business_timezone,sku)
                VALUES(%s,'数据自动化隔离测试',%s,%s,%s,%s) RETURNING id,sku''',
                ('automation-' + uuid4().hex, marketplace, currency, time_zone, 'SKU-' + uuid4().hex[:12])).fetchone()
            conn.commit()
        self.products.append(row['id'])
        return row

    def connection_body(self, product=None, **changes):
        product = product or self.product
        body = dict(name='无真实凭据测试连接', provider='sp_sales', account_key='test-' + uuid4().hex,
                    region='NA', marketplace='US', marketplace_id='ATVPDKIKX0DER', currency='USD',
                    time_zone='America/Los_Angeles', env_prefix=self.PREFIX, enabled=True,
                    sync_interval_minutes=60, lookback_days=7,
                    mappings=[{'product_id': str(product['id']), 'sku': product['sku'], 'asin': None}])
        body.update(changes)
        if body['provider'] == 'ads_sp':
            body.setdefault('ads_profile_id', '123456789')
        return body

    def create(self, body=None):
        from uuid import UUID
        body = body or self.connection_body()
        result = self.clients['admin'].post('/api/integrations/connections', json=body)
        self.assertEqual(result.status_code, 201, result.text)
        row = result.json()
        self.connections.append(UUID(row['id']))
        return row, body

    def enqueue(self, source, day=None):
        day = day or self.day
        response = self.clients['admin'].post('/api/integrations/connections/' + source['id'] + '/sync',
                                            json={'start_date': day.isoformat(), 'end_date': day.isoformat()})
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def claim(self, expected=None):
        from app.sync_worker import claim_job
        job = claim_job()
        self.assertIsNotNone(job)
        if expected:
            self.assertEqual(str(job['id']), expected['id'])
        return job

    def batch(self, product=None, day=None, revenue='120.00', units=6, dataset='sales', **options):
        from app.amazon_connectors import SyncBatch
        product = product or self.product
        day = day or self.day
        payload = dict(sale_date=day.isoformat(), sku=product['sku'], asin=None,
                       units_ordered=units, ordered_revenue=revenue, currency='USD', orders=4, sessions=40)
        if dataset == 'advertising':
            payload = dict(report_date=day.isoformat(), sku=product['sku'], currency='USD',
                           campaign_id='campaign-id-1', campaign_name='同一广告名称',
                           entity_id='ad-id-1', entity_name='同一广告名称',
                           impressions=100, clicks=10, spend='12.00', attributed_sales='60.00',
                           attributed_orders=3, ad_type='SP', report_grain='advertised_product',
                           attribution_days=7, mature=True)
        return SyncBatch(rows=[dict(product_id=str(product['id']), dataset=dataset, day=day.isoformat(),
                                    natural_key=product['sku'] if dataset == 'sales' else 'campaign-id-1|ad-id-1', payload=payload)],
                         coverage=[dict(product_id=str(product['id']), dataset=dataset, day=day.isoformat(), complete=True)],
                         checkpoint={}, **options)

    def run_batch(self, source, batch):
        from app.sync_worker import execute_job
        queued = self.enqueue(source)
        job = self.claim(queued)
        collector = Mock(return_value=batch)
        execute_job(job, collector=collector)
        collector.assert_called_once()
        with self.connection() as conn:
            result = conn.execute('SELECT * FROM operating_sync_jobs WHERE id=%s', (job['id'],)).fetchone()
        return job, result

    def facts(self, source):
        with self.connection() as conn:
            return conn.execute('SELECT * FROM operating_api_facts WHERE connection_id=%s ORDER BY fact_date,natural_key',
                                (source['id'],)).fetchall()

    def analytics(self, product=None, day=None):
        product = product or self.product
        day = day or self.day
        response = self.clients['member'].get('/api/products/' + str(product['id']) + '/analytics',
                                             params={'start_date': day.isoformat(), 'end_date': day.isoformat()})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def metric(data, module, key):
        return next(row for row in data['modules'][module]['metrics'] if row['key'] == key)

    def test_administrator_configures_connections_policies_and_versioned_history(self):
        source, body = self.create()
        self.assertTrue(source['credentials']['configured'])
        changed = self.clients['admin'].put('/api/integrations/connections/' + source['id'],
                                           json={**body, 'name': '修改后的连接', 'expected_version': 1})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()['version'], 2)
        stale = self.clients['admin'].put('/api/integrations/connections/' + source['id'],
                                         json={**body, 'expected_version': 1})
        self.assertEqual(stale.status_code, 409)
        path = '/api/products/' + str(self.product['id']) + '/analytics/policy'
        policy = {'lead_time_days': 30, 'safety_days': 7, 'moq': 100, 'pack_size': 10, 'target_acos': '25'}
        for version in (0, 1):
            response = self.clients['admin'].put(path, json={'expected_version': version, 'policy': {**policy, 'lead_time_days': 30 + version}})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['version'], version + 1)
        self.assertEqual(self.clients['admin'].put(path, json={'expected_version': 1, 'policy': policy}).status_code, 409)
        with self.connection() as conn:
            history = conn.execute('SELECT * FROM operating_policy_history WHERE product_id=%s ORDER BY version', (self.product['id'],)).fetchall()
            audit = conn.execute("SELECT * FROM audit_logs WHERE entity_type='operating_connection' AND entity_id=%s ORDER BY id", (source['id'],)).fetchall()
        self.assertEqual([r['policy']['lead_time_days'] for r in history], [30, 31])
        self.assertTrue(all(r['actor_id'] == self.ids['admin'] for r in history))
        self.assertEqual([r['action'] for r in audit], ['created', 'updated'])
        self.assertEqual(self.enqueue(source)['status'], 'queued')

    def test_batch_plan_persistence_scope_concurrency_and_live_projection(self):
        from urllib.parse import urlencode
        sku = self.product['sku']
        today = datetime.now(timezone.utc).astimezone(ZoneInfo('America/Los_Angeles')).date()
        root = '/api/products/' + str(self.product['id'])
        path = root + '/analytics/batch-plan?' + urlencode({'sku': sku})
        member, admin = self.clients['member'], self.clients['admin']
        body = {'expected_version': 0, 'inputs': {'first_dispatch': today.isoformat(), 'baseline_daily_units': 10}}
        self.assertEqual(member.get(path).json()['version'], 0)
        self.assertEqual(self.clients['anonymous'].get(path).status_code, 401)
        self.assertEqual(member.put(path, json=body).status_code, 403)
        wrong_sku = root + '/analytics/batch-plan?' + urlencode({'sku': self.other['sku']})
        self.assertEqual(admin.put(wrong_sku, json=body).status_code, 422)
        saved = admin.put(path, json=body)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()['version'], 1)
        self.assertEqual(admin.put(path, json=body).json(), saved.json())
        self.assertEqual(member.get(path).json(), saved.json())
        stale = {**body, 'inputs': {'baseline_daily_units': 99}}
        self.assertEqual(admin.put(path, json=stale).status_code, 409)

        csv = f'date,sku,asin,fulfillable,reserved,inbound,unsellable\n{today},{sku},,520,0,999,0\n'
        response = admin.post(root + '/imports', data={'import_type': 'inventory'}, files={'file': ('inventory.csv', csv)})
        self.assertEqual(response.status_code, 201, response.text)
        config = {'expected_version': 0, 'policy': {'safety_days': 0}}
        self.assertEqual(admin.put(root + '/analytics/policy', json=config).status_code, 200)
        data = member.get(root + '/analytics').json()['modules']['inventory']['batch_plans']
        self.assertEqual([p['sku'] for p in data], [sku])
        self.assertEqual(data[0]['batches'][0]['suggested_units'], 140)
        self.assertEqual(data[0]['batches'][0]['next_delay_gap']['units'], 70)
        history = member.get(root + '/analytics', params={'end_date': (today - timedelta(days=1)).isoformat()})
        self.assertNotIn('batch_plans', history.json()['modules']['inventory'])

    def test_batch_plan_competing_edits_and_legacy_policy_updates(self):
        root = '/api/products/' + str(self.product['id']) + '/analytics'
        path = root + '/batch-plan'
        admin = self.clients['admin']

        def submit(rate):
            with self.Client(self.app, headers={'X-Workflow-Request': '1'}, cookies=admin.cookies) as client:
                return client.put(path, params={'sku': self.product['sku']},
                                  json={'expected_version': 0, 'inputs': {'baseline_daily_units': rate}})
        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(submit, [4, 7]))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        winner = next(r.json() for r in responses if r.status_code == 200)
        self.assertEqual(admin.get(path, params={'sku': self.product['sku']}).json(), winner)

        policy = root + '/policy'
        custom = {'normal_listing_days': 9, 'slow_listing_days': 16, 'dispatch_interval_days': 15}
        self.assertEqual(admin.put(policy, json={'expected_version': 0, 'policy': custom}).status_code, 200)
        legacy = admin.put(policy, json={'expected_version': 1, 'policy': {'safety_days': 0}})
        self.assertEqual({k: legacy.json()['policy'][k] for k in custom}, custom)
        invalid = admin.put(policy, json={'expected_version': 2, 'policy': {'slow_listing_days': 7}})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(admin.get(policy).json()['version'], 2)

    def test_anonymous_and_member_cannot_mutate_connections_policy_or_import_csv(self):
        source, body = self.create()
        queued = self.enqueue(source)
        for role, expected in (('anonymous', 401), ('member', 403)):
            client = self.clients[role]
            with self.subTest(role=role):
                requests = [
                    client.post('/api/integrations/connections', json=body),
                    client.put('/api/integrations/connections/' + source['id'], json={**body, 'expected_version': 1}),
                    client.post('/api/integrations/connections/' + source['id'] + '/sync', json={}),
                    client.post('/api/integrations/jobs/' + queued['id'] + '/cancel'),
                    client.post('/api/integrations/jobs/' + queued['id'] + '/retry'),
                    client.put('/api/products/' + str(self.product['id']) + '/analytics/policy', json={'expected_version': 0, 'policy': {}}),
                    client.post('/api/products/' + str(self.product['id']) + '/imports', data={'import_type': 'sales'},
                                files={'file': ('sales.csv', self.sales_csv(self.product, '999.00'))}),
                ]
                self.assertEqual([r.status_code for r in requests], [expected] * len(requests), [r.text for r in requests])
        self.assertEqual(self.clients['anonymous'].get('/api/integrations/connections').status_code, 401)
        self.assertEqual(self.clients['anonymous'].get('/api/products/' + str(self.product['id']) + '/analytics').status_code, 401)
        with self.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) n FROM data_imports WHERE product_id=%s', (self.product['id'],)).fetchone()['n'], 0)
            self.assertEqual(conn.execute('SELECT status FROM operating_sync_jobs WHERE id=%s', (queued['id'],)).fetchone()['status'], 'queued')

    def test_missing_credentials_neither_enqueue_nor_attempt_network(self):
        from app.amazon_connectors import ConnectorError, collect_connection
        from app.sync_worker import schedule_due
        missing = {f'{self.PREFIX}_SP_API_{suffix}': '' for suffix in ('CLIENT_ID', 'CLIENT_SECRET', 'REFRESH_TOKEN')}
        with patch.dict(os.environ, missing), patch('app.amazon_connectors.httpx.Client') as http:
            source, body = self.create()
            self.assertFalse(source['credentials']['configured'])
            response = self.clients['admin'].post('/api/integrations/connections/' + source['id'] + '/sync', json={})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()['detail']['code'], 'credentials_missing')
            self.assertEqual(schedule_due(), 0)
            with self.assertRaises(ConnectorError) as error:
                collect_connection(body, body['mappings'], self.day, self.day, {})
            self.assertEqual(error.exception.code, 'credentials_missing')
            http.assert_not_called()
        with self.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) n FROM operating_sync_jobs WHERE connection_id=%s', (source['id'],)).fetchone()['n'], 0)

    def test_duplicate_concurrent_requests_have_one_active_job(self):
        source, _ = self.create()
        def enqueue(_):
            return self.clients['admin'].post('/api/integrations/connections/' + source['id'] + '/sync',
                                               json={'start_date': self.day.isoformat(), 'end_date': self.day.isoformat()})
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(enqueue, range(2)))
        self.assertEqual([r.status_code for r in results], [202, 202], [r.text for r in results])
        self.assertEqual(results[0].json()['id'], results[1].json()['id'])
        with self.connection() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) n FROM operating_sync_jobs WHERE connection_id=%s', (source['id'],)).fetchone()['n'], 1)

    def test_mapping_rejects_currency_marketplace_timezone_account_and_duplicate_source(self):
        for mismatch in ({'currency': 'EUR'}, {'marketplace': 'CA'}, {'time_zone': 'UTC'}):
            with self.subTest(mismatch=mismatch):
                response = self.clients['admin'].post('/api/integrations/connections', json=self.connection_body(**mismatch))
                self.assertEqual(response.status_code, 422, response.text)
        source, body = self.create()
        # Different provider still cannot relabel one product as another store.
        response = self.clients['admin'].post('/api/integrations/connections', json=self.connection_body(provider='sp_inventory'))
        self.assertEqual(response.status_code, 409, response.text)
        duplicate = self.connection_body(account_key=body['account_key'])
        response = self.clients['admin'].post('/api/integrations/connections', json=duplicate)
        self.assertEqual(response.status_code, 409)
        # A genuinely separate product/store/currency/time zone is independent.
        canadian = self.new_product(currency='CAD', marketplace='CA', time_zone='America/Toronto')
        other, _ = self.create(self.connection_body(canadian, currency='CAD', marketplace='CA',
                                                  marketplace_id='A2EUQ1WTGCTBG2', time_zone='America/Toronto'))
        self.assertNotEqual(source['account_key'], other['account_key'])
        with self.connection() as conn:
            self.assertEqual(conn.execute('SELECT data_account_key FROM products WHERE id=%s', (canadian['id'],)).fetchone()['data_account_key'], other['account_key'])

    def test_aliasing_one_asin_across_products_is_rejected(self):
        body = self.connection_body()
        body['mappings'] = [{'product_id': str(p['id']), 'sku': p['sku'], 'asin': 'B012345678'} for p in (self.product, self.other)]
        response = self.clients['admin'].post('/api/integrations/connections', json=body)
        self.assertEqual(response.status_code, 422, response.text)
        with self.connection() as conn:
            self.assertIsNone(conn.execute('SELECT data_account_key FROM products WHERE id=%s', (self.product['id'],)).fetchone()['data_account_key'])

    def test_collector_publish_is_fenced_idempotent_and_corrected_artifacts_survive(self):
        from app.sync_worker import publish_batch
        source, _ = self.create()
        first, result = self.run_batch(source, self.batch())
        self.assertEqual(result['status'], 'succeeded')
        self.assertFalse(publish_batch(first, self.batch()))
        second, result = self.run_batch(source, self.batch(revenue='80.00', units=4))
        self.assertEqual(result['status'], 'succeeded')
        facts = self.facts(source)
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]['payload']['ordered_revenue'], '80.00')
        self.assertEqual(facts[0]['source_job_id'], second['id'])
        with self.connection() as conn:
            artifacts = conn.execute('SELECT * FROM operating_sync_artifacts WHERE connection_id=%s ORDER BY created_at', (source['id'],)).fetchall()
        self.assertEqual(len(artifacts), 2)
        self.assertEqual([a['normalized_rows'][0]['payload']['ordered_revenue'] for a in artifacts], ['120.00', '80.00'])
        self.assertEqual(self.analytics()['record_counts']['sales'], 1)

    def sales_csv(self, product, revenue, currency=None):
        suffix = ',currency' if currency is not None else ''
        value = ',' + currency if currency is not None else ''
        return (f'date,sku,units_ordered,ordered_revenue{suffix}\n{self.day.isoformat()},{product["sku"]},50,{revenue}{value}\n').encode()

    def test_api_replaces_same_date_csv_partition_without_destroying_original_import(self):
        response = self.clients['admin'].post('/api/products/' + str(self.product['id']) + '/imports',
                                             data={'import_type': 'sales'}, files={'file': ('sales.csv', self.sales_csv(self.product, '999.00'))})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(self.metric(self.analytics(), 'shop', 'ordered_revenue')['value'], 999.0)
        source, _ = self.create()
        _, result = self.run_batch(source, self.batch())
        self.assertEqual(result['status'], 'succeeded')
        data = self.analytics()
        self.assertEqual(data['record_counts']['sales'], 1)
        self.assertEqual(self.metric(data, 'shop', 'ordered_revenue')['value'], 120.0)
        self.assertEqual(self.metric(data, 'shop', 'units_ordered')['value'], 6.0)
        self.assertTrue(data['data_quality']['coverage']['sales']['is_complete'])
        with self.connection() as conn:
            original = conn.execute('SELECT s.*,i.imported_by FROM sales_daily s JOIN data_imports i ON i.id=s.import_id WHERE s.product_id=%s', (self.product['id'],)).fetchone()
            snapshot = conn.execute('SELECT * FROM operating_csv_artifacts WHERE product_id=%s', (self.product['id'],)).fetchone()
        self.assertEqual(str(original['ordered_revenue']), '999.00')
        self.assertEqual(original['imported_by'], self.ids['admin'])
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot['import_id'], original['import_id'])
        self.assertEqual(snapshot['actor_id'], self.ids['admin'])
        self.assertEqual(snapshot['normalized_rows'][0]['ordered_revenue'], '999.00')
        self.assertEqual(snapshot['normalized_rows'][0]['sku'], self.product['sku'])
        self.assertEqual(snapshot['previous_rows'], [])
        import hashlib
        self.assertEqual(snapshot['content_sha256'], hashlib.sha256(self.sales_csv(self.product, '999.00')).hexdigest())

    def test_csv_currency_defaults_to_product_currency(self):
        product = self.new_product(currency='CAD', marketplace='CA', time_zone='America/Toronto')
        response = self.clients['admin'].post('/api/products/' + str(product['id']) + '/imports',
                                             data={'import_type': 'sales'}, files={'file': ('ca.csv', self.sales_csv(product, '55.00'))})
        self.assertEqual(response.status_code, 201, response.text)
        with self.connection() as conn:
            row = conn.execute('SELECT currency,ordered_revenue FROM sales_daily WHERE product_id=%s', (product['id'],)).fetchone()
        self.assertEqual(row['currency'], 'CAD')
        self.assertEqual(str(row['ordered_revenue']), '55.00')

    def test_one_bad_row_rejects_entire_batch_with_no_artifact_or_coverage(self):
        from app.sync_worker import execute_job
        for defect in ('currency', 'product', 'future_day', 'wrong_dataset'):
            with self.subTest(defect=defect):
                source, _ = self.create(self.connection_body(self.new_product()))
                product = {'id': self.products[-1], 'sku': None}
                with self.connection() as conn:
                    product['sku'] = conn.execute('SELECT sku FROM products WHERE id=%s', (product['id'],)).fetchone()['sku']
                batch = self.batch(product)
                bad = copy.deepcopy(batch.rows[0])
                bad['natural_key'] = 'bad-row'
                if defect == 'currency':
                    bad['payload']['currency'] = 'EUR'
                elif defect == 'product':
                    bad['product_id'] = str(self.other['id'])
                elif defect == 'future_day':
                    bad['day'] = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
                else:
                    bad['dataset'] = 'advertising'
                batch.rows.append(bad)
                queued = self.enqueue(source)
                job = self.claim(queued)
                execute_job(job, collector=Mock(return_value=batch))
                with self.connection() as conn:
                    result = conn.execute('SELECT status,error_code FROM operating_sync_jobs WHERE id=%s', (job['id'],)).fetchone()
                    for table in ('operating_api_facts', 'operating_data_coverage', 'operating_sync_artifacts'):
                        self.assertEqual(conn.execute('SELECT COUNT(*) n FROM ' + table + ' WHERE connection_id=%s', (source['id'],)).fetchone()['n'], 0)
                self.assertEqual(result, {'status': 'failed', 'error_code': 'invalid_report'})

    def test_expired_lease_recovers_and_old_worker_cannot_publish(self):
        from app.sync_worker import publish_batch, schedule_due
        source, _ = self.create()
        old = self.claim(self.enqueue(source))
        with self.connection() as conn:
            conn.execute("UPDATE operating_sync_jobs SET lease_expires_at=now()-interval '1 minute' WHERE id=%s", (old['id'],))
            conn.execute("UPDATE operating_connections SET next_sync_at=now()+interval '1 day' WHERE id=%s", (source['id'],))
            conn.commit()
        schedule_due()
        replacement = self.claim()
        self.assertEqual(replacement['id'], old['id'])
        self.assertNotEqual(replacement['lease_token'], old['lease_token'])
        self.assertFalse(publish_batch(old, self.batch()))
        self.assertEqual(self.facts(source), [])
        self.assertTrue(publish_batch(replacement, self.batch()))
        self.assertEqual(len(self.facts(source)), 1)

    def test_expired_lease_cannot_publish_before_scheduler_reclaims_it(self):
        from app.sync_worker import publish_batch
        source, _ = self.create()
        old = self.claim(self.enqueue(source))
        with self.connection() as conn:
            conn.execute("UPDATE operating_sync_jobs SET lease_expires_at=now()-interval '1 second' WHERE id=%s", (old['id'],))
            conn.commit()
        self.assertFalse(publish_batch(old, self.batch()))
        self.assertEqual(self.facts(source), [])
        with self.connection() as conn:
            row = conn.execute('SELECT status,lease_token,error_code FROM operating_sync_jobs WHERE id=%s', (old['id'],)).fetchone()
            artifacts = conn.execute('SELECT COUNT(*) n FROM operating_sync_artifacts WHERE job_id=%s', (old['id'],)).fetchone()['n']
        self.assertEqual(row['status'], 'retry_wait')
        self.assertIsNone(row['lease_token'])
        self.assertEqual(row['error_code'], 'worker_interrupted')
        self.assertEqual(artifacts, 0)
        new = self.claim()
        self.assertNotEqual(new['lease_token'], old['lease_token'])
        self.assertTrue(publish_batch(new, self.batch()))

    def test_pending_same_job_replayed_batch_is_idempotent_in_facts_artifacts_and_count(self):
        from app.amazon_connectors import SyncBatch
        from app.sync_worker import publish_batch
        source, _ = self.create()
        job = self.claim(self.enqueue(source))
        batch = self.batch(pending=True, retry_after=5)
        self.assertTrue(publish_batch(job, batch))
        with self.connection() as conn:
            conn.execute('UPDATE operating_sync_jobs SET next_attempt_at=now() WHERE id=%s', (job['id'],))
            conn.commit()
        resumed = self.claim()
        self.assertEqual(resumed['id'], job['id'])
        self.assertNotEqual(resumed['lease_token'], job['lease_token'])
        self.assertTrue(publish_batch(resumed, batch))
        with self.connection() as conn:
            row = conn.execute('SELECT status,row_count FROM operating_sync_jobs WHERE id=%s', (job['id'],)).fetchone()
            artifacts = conn.execute('SELECT COUNT(*) n FROM operating_sync_artifacts WHERE job_id=%s', (job['id'],)).fetchone()['n']
            conn.execute('UPDATE operating_sync_jobs SET next_attempt_at=now() WHERE id=%s', (job['id'],))
            conn.commit()
        self.assertEqual(row, {'status': 'waiting', 'row_count': 1})
        self.assertEqual(artifacts, 1)
        self.assertEqual(len(self.facts(source)), 1)
        finished = self.claim()
        self.assertTrue(publish_batch(finished, SyncBatch([], [], {})))
        with self.connection() as conn:
            row = conn.execute('SELECT status,row_count FROM operating_sync_jobs WHERE id=%s', (job['id'],)).fetchone()
        self.assertEqual(row, {'status': 'succeeded', 'row_count': 1})
        self.assertEqual(len(self.facts(source)), 1)

    def test_configuration_change_fences_inflight_collector_result(self):
        from app.sync_worker import publish_batch
        source, body = self.create()
        job = self.claim(self.enqueue(source))
        response = self.clients['admin'].put('/api/integrations/connections/' + source['id'],
                                           json={**body, 'name': '新版本配置', 'expected_version': 1})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(publish_batch(job, self.batch()))
        self.assertEqual(self.facts(source), [])
        with self.connection() as conn:
            row = conn.execute('SELECT status,error_code FROM operating_sync_jobs WHERE id=%s', (job['id'],)).fetchone()
        self.assertEqual(row, {'status': 'cancelled', 'error_code': 'configuration_changed'})
        self.assertEqual(self.enqueue(source)['connection_version'], 2)

    def test_cancelled_job_cannot_publish_or_change_prior_facts(self):
        from app.sync_worker import publish_batch
        source, _ = self.create()
        self.run_batch(source, self.batch())
        before = self.facts(source)
        job = self.claim(self.enqueue(source))
        response = self.clients['admin'].post('/api/integrations/jobs/' + str(job['id']) + '/cancel')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'cancelled')
        self.assertFalse(publish_batch(job, self.batch(revenue='1.00')))
        self.assertEqual(self.facts(source), before)

    def test_sales_and_sp_ads_remain_distinct_and_other_product_is_excluded(self):
        sales, body = self.create()
        ads, _ = self.create(self.connection_body(provider='ads_sp', account_key=body['account_key']))
        other, _ = self.create(self.connection_body(self.other))
        self.assertEqual(self.run_batch(sales, self.batch())[1]['status'], 'succeeded')
        self.assertEqual(self.run_batch(ads, self.batch(dataset='advertising'))[1]['status'], 'succeeded')
        self.assertEqual(self.run_batch(other, self.batch(self.other, revenue='5000.00', units=100))[1]['status'], 'succeeded')
        data = self.analytics()
        self.assertEqual(self.metric(data, 'shop', 'ordered_revenue')['value'], 120.0)
        self.assertEqual(self.metric(data, 'ads', 'attributed_sales')['value'], 60.0)
        self.assertEqual(self.metric(data, 'ads', 'spend')['value'], 12.0)
        self.assertEqual(self.metric(data, 'ads', 'acos')['value'], 20.0)
        self.assertEqual(self.metric(data, 'ads', 'tacos')['value'], 10.0)
        self.assertEqual(self.metric(data, 'ads', 'attributed_sales')['inputs']['groups'][0]['ad_type'], 'SP')
        self.assertEqual(data['record_counts']['sales'], 1)
        self.assertEqual(data['record_counts']['advertising'], 1)
        self.assertEqual({s['id'] for s in data['sources']}, {sales['id'], ads['id']})
        self.assertEqual(self.metric(self.analytics(self.other), 'shop', 'ordered_revenue')['value'], 5000.0)

    def import_monitor_csv(self, product, data, kind='sales'):
        response = self.clients['admin'].post('/api/products/' + str(product['id']) + '/imports',
            data={'import_type':kind},files={'file':(kind + '.csv',data.encode())})
        self.assertEqual(response.status_code,201,response.text)
        return response.json()

    def monitor_board(self, product, day, **filters):
        response = self.clients['member'].get('/api/sales-monitor',params={
            'product_id':str(product['id']),'end_date':str(day),**filters})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def run_monitor(self, instant=None):
        from app.sales_monitor import run_one_due
        instant = instant or datetime.now(timezone.utc) + timedelta(seconds=2)
        for _ in range(20):
            if not run_one_due(instant):
                break
        with self.connection() as conn:
            failures = conn.execute('SELECT last_error FROM sales_monitor_schedule WHERE last_error IS NOT NULL').fetchall()
        self.assertEqual(failures,[])

    def test_sales_monitor_review_round_trip_correction_and_business_day(self):
        d = self.day
        sku = self.product['sku']
        header = 'date,sku,units_ordered,ordered_revenue,day_complete,sessions,buy_box_percentage\n'
        base = ''.join(f'{d-timedelta(days=i)},{sku},20,200,true,100,95\n' for i in range(1,32))
        current = f'{d},{sku},5,50,true,25,55\n'
        next_day = d+timedelta(days=1)
        self.import_monitor_csv(self.product,header+base+current+f'{next_day},{sku},20,200,true,100,95\n')
        self.import_monitor_csv(self.product,f'date,sku,fulfillable,reserved,inbound,unsellable\n{d},{sku},0,0,5,0\n','inventory')
        self.import_monitor_csv(self.other,header+f'{d},{self.other["sku"]},678,6780,true,800,95\n')
        self.run_monitor()
        board = self.monitor_board(self.product,d,sku=sku)
        item = board['latest'][0]
        self.assertEqual([i['sku'] for i in board['latest']],[sku])
        self.assertEqual((item['status'],item['baseline']['units'],item['units']),('alert',20,5))
        self.assertEqual([e['module'] for e in item['evidence']],['inventory','shop','listing'])
        self.assertEqual(item['evidence'][-1]['impact_units'],-15)
        self.assertEqual(board['trend'][-1]['units'],5)
        self.assertEqual(self.monitor_board(self.other,d)['trend'][-1]['units'],678)
        self.assertEqual(self.clients['anonymous'].get('/api/sales-monitor').status_code,401)
        policy_path = f'/api/sales-monitor/products/{self.product["id"]}/policy'
        policy = {'threshold_pct':35,'min_units':3,'expected_version':0}
        self.assertEqual(self.clients['member'].put(policy_path,json=policy).status_code,403)
        path = f'/api/sales-monitor/products/{self.product["id"]}/reviews'
        params = {'sku':sku,'day':str(d)}
        review = dict(status='observing',module='inventory',action='核对当天可售记录，跟进上架',verify_on=str(next_day),
                      revision=item['revision'],expected_version=0)
        response = self.clients['member'].post(path,params=params,json=review)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.clients['member'].post(path,params=params,json=review).status_code,409)
        case = next(x for x in self.monitor_board(self.product,next_day)['incidents'] if x['day']==str(d))
        self.assertEqual((case['review']['status'],case['review']['verify_status'],case['review']['verify_units']),('observing','normal',20))
        older = self.monitor_board(self.product,d+timedelta(days=12))
        self.assertTrue(any(x['day']==str(d) and not x['in_period'] for x in older['incidents']))
        self.assertIsNone(self.monitor_board(self.product,d)['latest'][0]['review']['verify_units'])
        # Replaying the same observations preserves both the day revision and the review.
        self.import_monitor_csv(self.product,header+current)
        self.run_monitor()
        self.assertEqual(self.monitor_board(self.product,d)['latest'][0]['revision'],item['revision'])
        self.import_monitor_csv(self.product,header+f'{d},{sku},20,200,true,100,95\n')
        self.run_monitor()
        revised = self.monitor_board(self.product,d)['latest'][0]
        self.assertEqual((revised['status'],revised['revision'],revised['review']['revised']),('normal',item['revision']+1,True))
        stale = {**review,'expected_version':1,'status':'closed','outcome':'与完整报表核对'}
        self.assertEqual(self.clients['member'].post(path,params=params,json=stale).status_code,409)
        self.assertEqual(self.clients['member'].post(path,params=params,json={**stale,'revision':revised['revision']}).status_code,200)
        old = self.clients['member'].get(path,params=params).json()
        self.assertEqual([(r['status'],r['version']) for r in old],[('closed',2),('observing',1)])
        self.assertEqual(old[1]['original_signals'][0]['delta'],-15)
        self.assertEqual(self.clients['admin'].put(policy_path,json=policy).status_code,200)
        self.assertEqual(self.clients['admin'].put(policy_path,json=policy).status_code,409)
        self.run_monitor()
        with self.connection() as conn:
            schedule = conn.execute('SELECT * FROM sales_monitor_schedule WHERE product_id=%s',(self.product['id'],)).fetchone()
        local = datetime.now(ZoneInfo('America/Los_Angeles')).date()
        self.assertEqual(schedule['checked_through'],local-timedelta(days=1))
        tomorrow = schedule['next_run_at'].astimezone(ZoneInfo('America/Los_Angeles'))
        self.assertEqual((tomorrow.date(),tomorrow.hour),(local+timedelta(days=1),0))
        self.assertIsNone(self.monitor_board(self.product,local)['trend'][-1]['units'])
        open_day = self.clients['admin'].post('/api/products/'+str(self.product['id'])+'/imports',data={'import_type':'sales'},
            files={'file':('sales.csv',(header+f'{local},{sku},0,0,true,10,95\n').encode())})
        self.assertEqual(open_day.status_code,422)

    def test_sales_monitor_source_precedence_missing_report_and_unscoped_ads(self):
        d = self.day
        sku = self.product['sku']
        header = 'date,sku,units_ordered,ordered_revenue,day_complete\n'
        days = (d-timedelta(days=i) for i in range(0,11))
        self.import_monitor_csv(self.product,header+''.join(f'{day},{sku},20,200,true\n' for day in days))
        source,_ = self.create()
        partial = self.batch(units=1,revenue='10')
        partial.coverage[0]['complete'] = False
        _,job = self.run_batch(source,partial)
        self.assertEqual(job['status'],'succeeded')
        self.run_monitor()
        board = self.monitor_board(self.product,d)
        item = board['latest'][0]
        self.assertEqual((item['source'],item['units'],item['status'],item['signals']),('Amazon API',1,'data_gap',[]))
        self.assertIsNone(board['trend'][-1]['units'])
        self.assertEqual(self.monitor_board(self.product,d+timedelta(days=1))['latest'][0]['status'],'data_gap')
        ads_csv = f'date,campaign_name,impressions,clicks,spend,sales,orders\n{d},shared,800,200,18,50,2\n'
        self.import_monitor_csv(self.product,ads_csv,'advertising')
        self.run_batch(source,self.batch(units=0,revenue='0'))
        self.run_monitor()
        item = self.monitor_board(self.product,d)['latest'][0]
        self.assertEqual((item['status'],item['units'],item['signals'][0]['actual']),('alert',0,0))
        self.assertNotIn('ads',[e['module'] for e in item['evidence']])
        self.assertIn('完整的 SKU 级 SP 点击报告',item['missing'])
        self.assertEqual(self.monitor_board(self.product,d)['trend'][-1]['units'],0)
        empty = self.batch()
        empty.rows.clear()
        empty.coverage[0]['complete'] = False
        self.run_batch(source,empty)
        self.run_monitor()
        item = self.monitor_board(self.product,d)['latest'][0]
        self.assertEqual((item['source'],item['status'],item['units']),('Amazon API','data_gap',None))

    def test_sales_monitor_context_scope_catch_up_and_calendar_revision(self):
        d = self.day
        sku = self.product['sku']
        header = 'date,sku,units_ordered,ordered_revenue,day_complete\n'
        self.import_monitor_csv(self.product,header+''.join(f'{d-timedelta(days=i)},{sku},10,100,true\n' for i in range(1,9))+
                                f'{d},{sku},25,250,true\n')
        self.run_monitor()
        item = self.monitor_board(self.product,d)['latest'][0]
        self.assertEqual([e['module'] for e in item['evidence']],['review'])
        for product in (self.other,self.product):
            response = self.clients['member'].post('/api/events',json={'product_id':str(product['id']),'title':product['sku'],
                                                   'event_type':'promotion','start_date':str(d),'end_date':str(d)})
            self.assertEqual(response.status_code,201,response.text)
        self.run_monitor()
        item = self.monitor_board(self.product,d)['latest'][0]
        self.assertEqual([e['module'] for e in item['evidence']],['calendar'])
        self.assertIn(sku,item['evidence'][0]['label'])
        # Advancing the worker clock simulates downtime without reading or refreshing the dashboard.
        later = datetime.now(timezone.utc) + timedelta(days=40)
        self.run_monitor(later)
        local_closed = later.astimezone(ZoneInfo('America/Los_Angeles')).date()-timedelta(days=1)
        with self.connection() as conn:
            row = conn.execute('SELECT checked_through FROM sales_monitor_schedule WHERE product_id=%s',(self.product['id'],)).fetchone()
            count = conn.execute('SELECT count(*) AS n FROM sales_monitor_days WHERE product_id=%s AND business_day BETWEEN %s AND %s',
                                 (self.product['id'],local_closed-timedelta(days=39),local_closed)).fetchone()['n']
        self.assertEqual(row['checked_through'],local_closed)
        self.assertEqual(count,40)

    def test_sales_monitor_uses_each_marketplaces_closed_day(self):
        from app.sales_monitor import board_data
        jp = self.new_product(currency='JPY',marketplace='JP',time_zone='Asia/Tokyo')
        for p in (self.product,jp):
            self.import_monitor_csv(p,f'date,sku,units_ordered,ordered_revenue,day_complete\n{self.day},{p["sku"]},2,20,true\n')
        instant = (datetime.now(timezone.utc)+timedelta(days=4)).replace(hour=3,minute=0,second=0,microsecond=0)
        self.run_monitor(instant)
        with self.connection() as conn:
            us = board_data(conn,self.product['id'],now=instant)['products'][0]
            japan = board_data(conn,jp['id'],now=instant)['products'][0]
        self.assertEqual(us['checked_through'],us['end'])
        self.assertEqual(japan['checked_through'],japan['end'])
        self.assertEqual(japan['end']-us['end'],timedelta(days=1))

    def test_explicit_sku_coverage_drives_stock_rate_only_for_the_whole_roster(self):
        d, sku = self.day, self.product['sku']
        other_sku = sku+'-2'
        body = self.connection_body()
        body['mappings'].append({'product_id':str(self.product['id']),'sku':other_sku,'asin':None})
        self.create(body)
        header = 'date,sku,units_ordered,ordered_revenue,day_complete\n'
        self.import_monitor_csv(self.product,header+f'{d},{sku},5,50,true\n')
        self.assertIsNone(self.metric(self.analytics(),'inventory','daily_sales_rate')['value'])
        self.import_monitor_csv(self.product,header+f'{d},{other_sku},0,0,true\n')
        self.assertEqual(self.metric(self.analytics(),'inventory','daily_sales_rate')['value'],5)
        self.run_monitor()
        self.assertEqual(self.monitor_board(self.product,d)['trend'][-1]['units'],5)
        self.import_monitor_csv(self.product,header+f'{d},{other_sku},0,0,false\n')
        self.assertIsNone(self.metric(self.analytics(),'inventory','daily_sales_rate')['value'])

    def test_sales_monitor_links_matching_rank_and_sp_clicks_and_scopes_agent(self):
        from app.sync_worker import execute_job
        from unittest.mock import AsyncMock
        d, sku = self.day, self.product['sku']
        asin = 'B000000001'
        with self.connection() as conn:
            conn.execute('UPDATE products SET asin=%s WHERE id=%s',(asin,self.product['id']))
            q = conn.execute("""INSERT INTO tracking_queries(product_id,keyword,marketplace,postal_code)
                VALUES(%s,'ops-test','US','10001') RETURNING id""",(self.product['id'],)).fetchone()['id']
            for offset,rank in ((1,5),(0,16)):
                stamp = datetime.combine(d-timedelta(days=offset),datetime.min.time(),ZoneInfo('America/Los_Angeles'))+timedelta(hours=11)
                for a,kind,position in ((asin,'organic',rank),(asin,'sponsored',80-rank),('B000000002','organic',90-rank)):
                    conn.execute("""INSERT INTO rank_observations(product_id,tracking_query_id,asin,observation_type,observed_at,rank_value)
                        VALUES (%s,%s,%s,%s,%s,%s)""",(self.product['id'],q,a,kind,stamp,position))
        header = 'date,sku,units_ordered,ordered_revenue,day_complete\n'
        self.import_monitor_csv(self.product,header+''.join(f'{d-timedelta(days=i)},{sku},10,100,true\n' for i in range(1,8))+
                                f'{d},{sku},4,40,true\n')
        source,_ = self.create(self.connection_body(provider='ads_sp'))
        for i in range(8):
            day = d-timedelta(days=i)
            ads = self.batch(day=day,dataset='advertising')
            ads.rows[0]['payload']['clicks'] = 4 if i==0 else 10
            job = self.claim(self.enqueue(source, day))
            execute_job(job,collector=Mock(return_value=ads))
        self.run_monitor()
        report = self.monitor_board(self.product,d,sku=sku)
        links = report['latest'][0]['evidence']
        self.assertEqual([e['module'] for e in links],['ads','ranking'])
        self.assertEqual((links[0]['observed'],links[0]['reference']),(4,10))
        self.assertEqual((links[1]['keyword'],links[1]['observed'],links[1]['reference']),('ops-test',16,5))
        llm = AsyncMock(return_value=('test','offline'))
        with patch('app.main.ask_external_llm',llm):
            response = self.clients['member'].post('/api/agent/chat',json={'product_id':str(self.product['id']),
                'page_id':'dashboard','message':'@销量 查这个 SKU','filters':{'monitor_day':str(d),'monitor_sku':sku}})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['scope'],'salesmonitor')
        context = llm.await_args.args[1]
        self.assertEqual(context['as_of'],str(d))
        self.assertEqual(context['sales_monitor']['latest'],report['latest'])
        self.assertNotIn('tasks',context)

    def test_lifespan_scheduler_automatically_collects_due_connection_and_publishes(self):
        from app.amazon_connectors import SyncBatch
        source, _ = self.create(self.connection_body(lookback_days=1))
        started = datetime.now(timezone.utc)

        def fake_collect(configuration, mappings, start_date, end_date, checkpoint):
            self.assertEqual(str(configuration['id']), source['id'])
            self.assertEqual(configuration['provider'], 'sp_sales')
            self.assertEqual([str(m['product_id']) for m in mappings], [str(self.product['id'])])
            self.assertEqual(start_date, end_date)
            # Derive report dates from the scheduler request, not the fixed
            # historical dates used by the manually driven worker regressions.
            report = self.batch(day=start_date)
            return SyncBatch(report.rows, report.coverage, {})

        record = None
        heartbeats = []
        with patch.dict(os.environ, {'SYNC_WORKER_ENABLED': 'true'}), \
                patch('app.amazon_connectors.collect_connection', side_effect=fake_collect) as collector:
            # Entering the real FastAPI lifespan starts both production worker
            # threads. This test never calls claim_job/execute_job/publish_batch.
            with self.Client(self.app):
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    with self.connection() as conn:
                        record = conn.execute('SELECT * FROM operating_sync_jobs WHERE connection_id=%s ORDER BY created_at DESC LIMIT 1',
                                              (source['id'],)).fetchone()
                        heartbeats = conn.execute('SELECT * FROM operating_worker_heartbeat WHERE updated_at>=%s', (started,)).fetchall()
                    if record and record['status'] in {'succeeded', 'failed', 'cancelled'} and heartbeats:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(record, 'lifespan scheduler never enqueued its due connection')
                self.assertEqual(record['status'], 'succeeded', dict(record))
                self.assertEqual(record['row_count'], 1)
                collector.assert_called_once()
                self.assertTrue(heartbeats, 'running scheduler must publish a fresh worker heartbeat')
                self.assertTrue(all(row['state'] in {'ready', 'running'} for row in heartbeats))
                analytics = self.analytics(day=record['start_date'])
                self.assertEqual(self.metric(analytics, 'shop', 'ordered_revenue')['value'], 120.0)
                self.assertEqual(analytics['record_counts']['sales'], 1)
            with self.connection() as conn:
                remaining = conn.execute('SELECT COUNT(*) n FROM operating_worker_heartbeat WHERE worker_id=ANY(%s)',
                                         ([r['worker_id'] for r in heartbeats],)).fetchone()['n']
            self.assertEqual(remaining, 0, 'lifespan shutdown must stop threads and remove their heartbeats')


if __name__ == '__main__':
    unittest.main()
