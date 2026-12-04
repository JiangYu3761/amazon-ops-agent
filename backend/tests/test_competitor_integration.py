"""HTTP and lease lifecycle on a disposable PostgreSQL database; never calls Amazon."""
import hashlib
import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4


def fixture_search_snapshot(marketplace, kind, keyword, postal_code, max_pages, fail_at=None):
    """Exercise the production HTML parser with a controlled page for each requested URL."""
    from urllib.parse import parse_qs
    from app.competitor_collector import _collect_pages

    page = Mock()
    page.locator.return_value.inner_text.return_value = 'New York 10001'
    page.screenshot.return_value = b'\xff\xd8controlled-fixture-jpeg\xff\xd9'
    page.evaluate.side_effect = lambda script: {
        'keyword': keyword, 'location_label': 'New York 10001',
        'selected_page': parse_qs(urlsplit(page.url).query)['page'][0],
        'result_summary': None, 'corrections': [],
    }

    def open_page(_, url, host):
        page.url = url
        return 200

    def markup():
        number = int(parse_qs(urlsplit(page.url).query)['page'][0])
        if number == fail_at:
            return '<html></html>'
        cards = []
        for position in range(1, 9):
            asin = f'B0{number:05d}{min(position, 7):03d}'
            ad = '<span>Sponsored</span>' if position == 8 else ''
            cards.append(f'<div data-component-type="s-search-result" data-asin="{asin}">'
                         f'<h2>Test card {number}-{position}</h2>{ad}'
                         '<span class="a-price"><span class="a-offscreen">$11.99</span></span></div>')
        return ''.join(cards) + f'<span class="s-pagination-selected">{number}</span>'

    page.content.side_effect = markup
    with patch('app.competitor_collector._open', side_effect=open_page), patch('app.competitor_collector._apply_postal', return_value=True):
        return _collect_pages(page, marketplace, kind, keyword, postal_code, max_pages)


@unittest.skipUnless(os.getenv('WORKFLOW_INTEGRATION') == '1', 'requires disposable PostgreSQL')
class CompetitorIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not urlsplit(os.environ['DATABASE_URL']).path.startswith('/homa_workflow_test_'):
            raise RuntimeError('Competitor integration requires the dedicated test database')
        from fastapi.testclient import TestClient
        from app.db import connection
        from app.main import app
        from app.workflow_auth import COOKIE

        cls.db = staticmethod(connection)
        cls.users, cls.clients = {}, {}
        with connection() as conn:
            for role in ('admin', 'member'):
                token = secrets.token_urlsafe(32)
                uid = conn.execute("""INSERT INTO app_users(email,display_name)
                    VALUES(%s,'竞品验收') RETURNING id""", (uuid4().hex+'@example.test',)).fetchone()['id']
                conn.execute("INSERT INTO workflow_accounts(user_id,password_hash,is_admin) VALUES(%s,'test',%s)",
                             (uid, role == 'admin'))
                conn.execute("INSERT INTO workflow_sessions VALUES(%s,%s,now()+interval '1 hour')",
                             (hashlib.sha256(token.encode()).hexdigest(), uid))
                cls.users[role] = uid
                cls.clients[role] = TestClient(app, headers={'X-Workflow-Request': '1'}, cookies={COOKIE: token})
        cls.clients['anonymous'] = TestClient(app)
        cls.addClassCleanup(cls.remove_accounts)
        guard = patch('app.competitor_collector.collect', side_effect=AssertionError('no live requests in tests'))
        guard.start()
        cls.addClassCleanup(guard.stop)

    @classmethod
    def remove_accounts(cls):
        for client in cls.clients.values():
            client.close()
        ids = list(cls.users.values())
        with cls.db() as conn:
            conn.execute('DELETE FROM audit_logs WHERE actor_id=ANY(%s)', (ids,))
            conn.execute('DELETE FROM workflow_sessions WHERE user_id=ANY(%s)', (ids,))
            conn.execute('DELETE FROM workflow_accounts WHERE user_id=ANY(%s)', (ids,))
            conn.execute('DELETE FROM app_users WHERE id=ANY(%s)', (ids,))

    def setUp(self):
        self.asin = 'B0' + uuid4().hex[:8].upper()
        self.keyword = 'fixture ' + uuid4().hex
        self.products = []
        self.addCleanup(self.remove_targets)
        with self.db() as conn:
            for i in range(3):
                row = conn.execute("""INSERT INTO products(model,name,marketplace)
                    VALUES(%s,'竞品测试','US') RETURNING id""", (uuid4().hex,)).fetchone()
                self.products.append(row['id'])

    def remove_targets(self):
        with self.db() as conn:
            conn.execute("DELETE FROM competitor_targets WHERE value IN (%s,%s)", (self.asin, self.keyword))
            conn.execute("DELETE FROM products WHERE id=ANY(%s)", (self.products,))

    def path(self, index, resource):
        return '/api/competitors/products/' + str(self.products[index]) + '/' + resource

    def subscribe(self, index):
        response = self.clients['member'].post(self.path(index, 'targets'), json={
            'marketplace': 'US', 'asins': [self.asin.lower(), 'https://www.amazon.com/dp/' + self.asin],
            'label': 'competitor',
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def dashboard(self, index):
        response = self.clients['member'].get(self.path(index, 'dashboard'))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def collect(self, job, price):
        from app.competitor_worker import execute_target
        snapshot = dict(data={'price': price, 'currency': 'USD', 'title': 'Fixture'},
                        evidence={'title': 'Fixture', 'location': '10001', 'price': str(price)})
        collector = Mock(return_value=snapshot)
        self.assertTrue(execute_target(job, collector=collector))
        collector.assert_called_once_with('US', 'asin', self.asin, '10001', 1)

    def test_local_browser_claims_configured_markets_and_keeps_its_own_baseline(self):
        from app.competitor_worker import claim_target, execute_target

        self.subscribe(0)
        self.assertIsNone(claim_target(('JP',)))
        server_job = claim_target()
        self.collect(server_job, 39.99)
        target_id = server_job['id']
        with self.db() as conn:
            # Pre-existing server observations do not have a source tag.
            conn.execute("UPDATE competitor_runs SET evidence=evidence-'collection_source' WHERE target_id=%s",
                         (target_id,))
        for source, price, changes in [('local_browser', 50, 0), ('local_browser', 49, 1), ('server', 39.99, 1)]:
            with self.db() as conn:
                conn.execute("UPDATE competitor_targets SET next_due_at=now() WHERE id=%s", (target_id,))
            job = claim_target(('US',))
            self.assertIsNotNone(job)
            snapshot = {'data': {'price': price, 'currency': 'USD', 'title': 'Fixture'},
                        'evidence': {'location': '10001'}}
            self.assertTrue(execute_target(job, collector=Mock(return_value=snapshot), source=source))
            dashboard = self.dashboard(0)
            self.assertEqual(dashboard['runs'][0]['collection_source'], source)
            self.assertEqual(dashboard['total_changes'], changes)

    def test_product_subscriptions_history_and_idempotent_review_task(self):
        from app.competitor_worker import claim_target

        self.assertEqual(self.clients['anonymous'].get(self.path(0, 'dashboard')).status_code, 401)
        for idx in (0, 1):
            self.assertEqual(self.subscribe(idx)['added'], 1)
        self.assertEqual(self.subscribe(0)['existing'], 1)

        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [job for job in pool.map(lambda _: claim_target(), range(3)) if job]
        self.assertEqual(len(jobs), 1)
        first = jobs[0]
        self.collect(first, 39.99)
        self.assertIsNone(claim_target())
        with self.db() as conn:
            schedule = conn.execute("SELECT next_due_at FROM competitor_targets WHERE id=%s",
                                    (first['id'],)).fetchone()
            self.assertEqual(schedule['next_due_at'] - first['next_due_at'], timedelta(hours=4))
        p1, p2 = self.dashboard(0), self.dashboard(1)
        self.assertEqual(p1['total_runs'], 1)
        self.assertEqual(p1['runs'][0]['id'], p2['runs'][0]['id'])
        self.assertEqual(p1['total_changes'], 0)
        self.assertEqual(self.subscribe(2)['added'], 1)
        self.assertEqual(self.dashboard(2)['total_runs'], 0)
        first_evidence = 'runs/' + p1['runs'][0]['id']
        self.assertEqual(self.clients['member'].get(self.path(2, first_evidence)).status_code, 404)
        response = self.clients['member'].patch(self.path(1, 'targets/' + p2['targets'][0]['id']),
                                                json={'active': False})
        self.assertEqual(response.status_code, 200)
        with self.db() as conn:
            conn.execute("UPDATE competitor_targets SET next_due_at=now() WHERE id=%s", (first['id'],))
        self.collect(claim_target(), 29.99)
        p1 = self.dashboard(0)
        self.assertEqual(p1['total_runs'], 2)
        self.assertEqual(self.dashboard(1)['total_runs'], 1)
        self.assertEqual(self.dashboard(2)['total_changes'], 0)
        change, = p1['changes']
        self.assertEqual((change['field'], change['before'], change['after']), ('price', 39.99, 29.99))
        evidence = self.clients['admin'].get(self.path(0, 'runs/' + change['run_id'])).json()
        self.assertEqual(evidence['data']['price'], 29.99)
        self.assertEqual(evidence['evidence']['location'], '10001')
        review_path = 'changes/' + change['id'] + '/review'
        body = {'status': 'following', 'owner_id': str(self.users['member']), 'note': '已复核价格',
                'review_on': '2030-01-02', 'create_task': True}
        self.assertEqual(self.clients['member'].put(self.path(0, review_path), json=body).status_code, 403)
        self.assertEqual(self.clients['admin'].put(self.path(1, review_path), json=body).status_code, 404)
        with ThreadPoolExecutor(max_workers=2) as pool:
            reviews = list(pool.map(lambda _: self.clients['admin'].put(self.path(0, review_path), json=body), range(2)))
        self.assertEqual([r.status_code for r in reviews], [200, 200], [r.text for r in reviews])
        task_id = reviews[0].json()['task_id']
        self.assertTrue(task_id)
        self.assertEqual(task_id, reviews[1].json()['task_id'])
        self.assertEqual(self.dashboard(0)['changes'][0]['review']['task_id'], task_id)
        history = self.clients['admin'].get(self.path(0, 'changes/' + change['id'] + '/history')).json()['history']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['after']['notes'], '已复核价格')
        with self.db() as conn:
            evidence_count = conn.execute("SELECT count(*) n FROM task_evidence WHERE task_id=%s", (task_id,)).fetchone()
            self.assertEqual(evidence_count['n'], 2)

    def test_agent_reads_only_selected_target_view_and_uses_local_records(self):
        from app.competitor_worker import claim_target
        self.subscribe(0)
        self.collect(claim_target(), 39.99)
        first = self.dashboard(0)['targets'][0]

        def chat(filters):
            with patch.dict(os.environ, {'LLM_API_KEY': '', 'LLM_MODEL': ''}):
                response = self.clients['member'].post('/api/agent/chat', json={
                    'product_id': str(self.products[0]), 'page_id': 'ranking', 'message': '@竞品 最近怎么样？',
                    'filters': filters,
                })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['model'], 'local_summary')
            with self.db() as conn:
                record = conn.execute("""SELECT context_snapshot FROM agent_messages
                    WHERE conversation_id=%s AND role='user'""", (response.json()['conversation_id'],)).fetchone()
            return record['context_snapshot']['competitors']

        runs = chat({'monitor_tab': 'runs', 'monitor_target': first['id'], 'monitor_asin': self.asin})
        self.assertEqual(runs['trend']['points'][0]['price'], 39.99)
        self.assertNotIn('changes', runs)
        self.assertEqual(chat({'monitor_tab': 'review', 'monitor_review_state': 'due'})['changes'], [])
        self.assertEqual(chat({'monitor_tab': 'targets', 'search': '重点竞品'})['targets'][0]['value'], self.asin)

    def test_keyword_tracks_the_current_products_asin_and_skips_missed_slots(self):
        from app.competitor_worker import CADENCE, claim_target, execute_target

        for idx in (0, 1):
            result = self.clients['member'].post(self.path(idx, 'targets'), json={
                'marketplace': 'US', 'keywords': [self.keyword],
            })
            self.assertEqual(result.status_code, 201, result.text)
        with self.db() as conn:
            conn.execute("UPDATE products SET asin=%s WHERE id=%s", (self.asin, self.products[0]))
            conn.execute("UPDATE competitor_targets SET next_due_at=now()-interval '13 hours' WHERE value=%s",
                         (self.keyword,))

        def snapshot(asin):
            # Legacy observations still use page objects, without new verification metadata.
            return {'data': {'pages': 1, 'requested_pages': 3, 'end_reason': 'end_of_results',
                             'results': [{'asin': asin, 'page': 1, 'position': 1,
                                          'organic_rank': 1, 'sponsored_rank': None}]},
                    'evidence': {'pages': [{'page': 1, 'has_next': False}]}}

        first = claim_target()
        self.assertLess(first['claimed_at'] - first['next_due_at'], CADENCE)
        self.assertTrue(execute_target(first, collector=Mock(return_value=snapshot(self.asin))))
        self.assertIsNone(claim_target())
        self.assertEqual(self.dashboard(0)['total_runs'], 1)
        self.assertEqual(self.dashboard(0)['runs'][0]['status'], 'success')
        with self.db() as conn:
            conn.execute("UPDATE competitor_targets SET next_due_at=now() WHERE id=%s", (first['id'],))
        self.assertTrue(execute_target(claim_target(), collector=Mock(return_value=snapshot('B0TEST0001'))))
        self.assertEqual(self.dashboard(0)['runs'][0]['status'], 'success')
        mine = self.dashboard(0)['changes']
        other = self.dashboard(1)['changes']
        self.assertEqual({c['field'] for c in mine}, {'organic_first_page', 'watched_rank'})
        self.assertEqual({c['field'] for c in other}, {'organic_first_page'})
        movement = next(c for c in mine if c['field'] == 'watched_rank')
        self.assertEqual(movement['before']['organic_rank'], 1)
        self.assertIsNone(movement['after']['organic_rank'])

    def test_three_deep_keywords_keep_every_page_and_separate_shallow_history(self):
        from app.competitor_worker import claim_target, execute_target
        keywords = [self.keyword + ' ' + word for word in ('indoor', 'outdoor', 'night')]
        self.addCleanup(self.remove_keyword_samples, keywords)
        client = self.clients['member']
        for depth, terms in [(17, keywords), (3, keywords[:1])]:
            response = client.post(self.path(0, 'targets'), json={
                'marketplace': 'US', 'max_pages': depth, 'keywords': terms,
            })
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(response.json()['added'], len(terms))
        for _ in range(4):
            self.assertTrue(execute_target(claim_target(), collector=fixture_search_snapshot))
        self.assertIsNone(claim_target())
        dashboard = self.dashboard(0)
        self.assertEqual(dashboard['total_runs'], 4)
        self.assertEqual(dashboard['total_changes'], 0)
        observed = {}
        for run in dashboard['runs']:
            evidence = client.get(self.path(0, 'runs/' + run['id'])).json()
            depth = evidence['max_pages']
            rows, pages = evidence['data']['results'], evidence['evidence']['pages']
            observed[evidence['value'], depth] = len(rows)
            self.assertEqual(len(rows), depth * 8)
            self.assertEqual([p['page'] for p in pages], list(range(1, depth + 1)))
            self.assertEqual(len(pages[-1]['items']), 8)
            # Both placements of the same ASIN must survive storage and retrieval.
            self.assertEqual(rows[-1]['asin'], rows[-2]['asin'])
            self.assertIsNone(rows[-1]['organic_rank'])
            self.assertEqual(rows[-2]['organic_rank'], depth * 7)
            self.assertEqual((rows[-1]['sponsored_rank'], rows[-1]['price'], rows[-1]['currency']),
                             (depth, '11.99', 'USD'))
            self.assertIn('Test card', pages[-1]['items'][-1]['card_html'])
        self.assertEqual(observed, {(k, 17): 136 for k in keywords} | {(keywords[0], 3): 24})

        failing = next(t for t in dashboard['targets'] if t['max_pages'] == 17)
        with self.db() as conn:
            conn.execute("""UPDATE competitor_targets SET next_due_at=now()
                WHERE id=(SELECT target_id FROM competitor_subscriptions WHERE id=%s)""", (failing['id'],))
        self.assertTrue(execute_target(claim_target(), collector=lambda *args: fixture_search_snapshot(*args, fail_at=4)))
        rerun = self.dashboard(0)
        self.assertEqual(rerun['total_changes'], 0)
        partial = client.get(self.path(0, 'runs/' + rerun['runs'][0]['id'])).json()
        self.assertEqual(partial['status'], 'failed')
        self.assertIsNone(partial['data'])
        self.assertEqual(partial['evidence']['completed_pages'], 3)
        self.assertEqual(partial['evidence']['failed_page'], 4)
        self.assertEqual(len(partial['evidence']['results']), 24)

    def remove_keyword_samples(self, keywords):
        with self.db() as conn:
            conn.execute("DELETE FROM competitor_targets WHERE value=ANY(%s)", (keywords,))

    def test_expired_lease_and_delayed_retry(self):
        from app.competitor_collector import CollectionError
        from app.competitor_worker import claim_target, execute_target

        self.subscribe(0)
        stale = claim_target()
        with self.db() as conn:
            conn.execute("UPDATE competitor_targets SET lease_expires_at=now()-interval '1 second' WHERE id=%s",
                         (stale['id'],))
        replacement = claim_target()
        self.assertNotEqual(stale['lease_token'], replacement['lease_token'])
        self.assertFalse(execute_target(stale, collector=Mock(return_value={'data': {}, 'evidence': {}})))
        self.assertTrue(execute_target(replacement, collector=Mock(side_effect=CollectionError('temporary', retryable=True))))
        failed = self.dashboard(0)
        self.assertEqual(failed['total_runs'], 1)
        self.assertEqual(failed['runs'][0]['status'], 'failed')
        self.assertIsNone(failed['targets'][0]['last_success_at'])
        delay = datetime.fromisoformat(failed['targets'][0]['next_run_at']) - datetime.fromisoformat(failed['runs'][0]['observed_at'])
        self.assertEqual(delay, timedelta(minutes=5))
        self.assertIsNone(claim_target())
        with self.db() as conn:
            conn.execute("UPDATE competitor_targets SET retry_at=now() WHERE id=%s", (stale['id'],))
        retry = claim_target()
        self.assertEqual(retry['next_due_at'], stale['next_due_at'])
        self.assertEqual(retry['attempt'], 1)
        self.collect(retry, 39.99)
        recovered = self.dashboard(0)
        self.assertEqual(recovered['total_runs'], 2)
        self.assertEqual(recovered['runs'][0]['status'], 'success')
        self.assertEqual(recovered['total_changes'], 0)

    def test_retry_after_controls_same_slot_retries_and_future_cadence(self):
        from app.competitor_collector import CollectionError
        from app.competitor_worker import claim_target, execute_target

        self.subscribe(0)
        # Start from the specified retry count in the slot; all HTTP errors are fixtures.
        cases = [
            (0, True, 37, 1),    # A longer server delay wins over the first 5 minutes.
            (1, True, 2, 2),     # A short header cannot shorten the second 15-minute delay.
            (0, True, 305, 0),   # Deferred past the next slot.
            (2, True, 420, 0),   # Exhausted retry budget.
            (0, False, 20, 0),   # Denial must not trigger a same-slot retry.
            (0, False, 610, 0),  # Denial also defers future slots.
        ]
        for previous_attempt, retryable, minutes, next_attempt in cases:
            with self.subTest(previous_attempt=previous_attempt, retryable=retryable, minutes=minutes):
                with self.db() as conn:
                    conn.execute("""UPDATE competitor_targets SET next_due_at=now(),retry_at=NULL,attempt=%s
                                    WHERE value=%s""", (previous_attempt, self.asin))
                job = claim_target()
                due = job['next_due_at']
                deadline = job['claimed_at'] + timedelta(minutes=minutes)
                error = CollectionError('fixture', retryable=retryable, retry_after_at=deadline)
                self.assertTrue(execute_target(job, collector=Mock(side_effect=error)))
                with self.db() as conn:
                    target = conn.execute('SELECT * FROM competitor_targets WHERE id=%s', (job['id'],)).fetchone()
                    run = conn.execute("""SELECT * FROM competitor_runs WHERE target_id=%s AND scheduled_at=%s""",
                                       (job['id'], due)).fetchone()
                self.assertEqual(target['attempt'], next_attempt)
                if next_attempt:
                    fallback = run['observed_at'] + timedelta(minutes=5 if next_attempt == 1 else 15)
                    self.assertEqual(target['retry_at'], max(deadline, fallback))
                    self.assertEqual(target['next_due_at'], due)
                else:
                    regular = due + timedelta(hours=4)
                    self.assertEqual(target['next_due_at'], regular)
                    self.assertEqual(target['retry_at'], deadline if deadline > regular else None)
                self.assertIsNone(claim_target())

    def test_pausing_in_flight_cannot_reset_a_long_server_deadline(self):
        from app.competitor_collector import CollectionError
        from app.competitor_worker import claim_target, execute_target

        self.subscribe(0)
        target, = self.dashboard(0)['targets']
        path = self.path(0, 'targets/' + target['id'])
        job = claim_target()
        client = self.clients['member']
        self.assertEqual(client.patch(path, json={'active': False}).status_code, 200)
        deadline = job['claimed_at'] + timedelta(hours=9)
        denial = CollectionError('fixture denial', retryable=False, retry_after_at=deadline)
        self.assertTrue(execute_target(job, collector=Mock(side_effect=denial)))
        self.assertEqual(client.patch(path, json={'active': True}).status_code, 200)
        self.assertEqual(datetime.fromisoformat(self.dashboard(0)['targets'][0]['next_run_at']), deadline)
        # Even when the normal four-hour slot is due, the persisted server gate blocks claiming.
        with self.db() as conn:
            conn.execute('UPDATE competitor_targets SET next_due_at=now() WHERE id=%s', (job['id'],))
        self.assertIsNone(claim_target())
