"""API boundary cases against the project's isolated database."""
import os
import unittest
from urllib.parse import urlsplit
from uuid import uuid4


@unittest.skipUnless(os.getenv('WORKFLOW_INTEGRATION') == '1', 'requires disposable PostgreSQL')
class CompetitorApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not urlsplit(os.environ['DATABASE_URL']).path.startswith('/homa_workflow_test_'):
            raise RuntimeError('Competitor tests require the dedicated test database')

    def test_input_normalization_and_localized_product_links(self):
        from fastapi import HTTPException
        from app.competitor_api import Targets, normalized_targets
        body = Targets(marketplace='uk', keywords=['Indoor   Camera', 'indoor camera'],
                       asins=['https://amazon.co.uk/Camera/dp/b012345678/ref=abc', 'B012345678'])
        self.assertEqual(normalized_targets(body), ('UK', [('asin', 'B012345678'), ('keyword', 'indoor camera')]))
        invalid = [
            Targets(marketplace='US', keywords=['   ']),
            Targets(marketplace='UK', asins=['https://www.amazon.com/dp/B012345678']),
            Targets(marketplace='UK', asins=['https://www.amazon.co.uk.example.test/dp/B012345678']),
            Targets(marketplace='UK', asins=['https://www.amazon.co.uk/dp/B0123456789']),
            Targets(marketplace='UK', asins=['https://www.amazon.co.uk:wrong/dp/B012345678']),
            Targets(marketplace='FR', asins=['B012345678']),
            Targets(marketplace='JP'),
            Targets(marketplace='CA', keywords=['x'] * 100, asins=['B012345678']),
        ]
        for body in invalid:
            with self.subTest(body=body), self.assertRaises(HTTPException) as err:
                normalized_targets(body)
            self.assertEqual(err.exception.status_code, 422)

    def test_dashboard_pages_and_scoped_totals(self):
        from app.competitor_api import dashboard_data
        from app.db import connection
        with connection() as conn:
            try:
                product = conn.execute("""INSERT INTO products(model,name,marketplace) VALUES(%s,'样本','US')
                    RETURNING id""", (uuid4().hex,)).fetchone()['id']
                subs = []
                for n in (102, 1):
                    target = conn.execute("""INSERT INTO competitor_targets(marketplace,kind,value,postal_code)
                        VALUES('US','keyword',%s,'10001') RETURNING id""", (uuid4().hex,)).fetchone()['id']
                    sid = conn.execute("""INSERT INTO competitor_subscriptions(product_id,target_id)
                        VALUES(%s,%s) RETURNING id""", (product, target)).fetchone()['id']
                    subs.append(sid)
                    conn.execute("""WITH snapshots AS (
                        INSERT INTO competitor_runs(target_id,scheduled_at,status,observed_at,evidence)
                        SELECT %s,now()-n*interval '1 hour','success',now()-n*interval '1 hour',
                           CASE n WHEN 1 THEN '{"collection_source":"local_browser"}'::jsonb
                                  WHEN 2 THEN '{"collection_source":"server"}'::jsonb
                                  WHEN 3 THEN '{"collection_source":"private-hostname"}'::jsonb END
                        FROM generate_series(1,%s) n RETURNING id
                        ) INSERT INTO competitor_subscription_runs(subscription_id,run_id)
                        SELECT %s,id FROM snapshots""", (target, n, sid))
                first = dashboard_data(conn, product)
                second = dashboard_data(conn, product, offset=100)
                self.assertEqual(first['total_runs'], 103)
                self.assertEqual(len(first['runs']), 100)
                self.assertEqual([row['collection_source'] for row in first['runs'][:5]],
                                 ['local_browser', 'local_browser', 'server', None, None])
                self.assertEqual(len(second['runs']), 3)
                self.assertTrue({r['id'] for r in first['runs']}.isdisjoint(r['id'] for r in second['runs']))
                selected = dashboard_data(conn, product, target_id=subs[1])
                self.assertEqual(selected['total_runs'], 1)
                self.assertEqual(selected['runs'][0]['target_id'], subs[1])
                self.assertLess(dashboard_data(conn, product, days=1)['total_runs'], 103)
            finally:
                conn.rollback()

    def test_trend_retains_observed_currency_missing_prices_and_search_gaps(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from fastapi import HTTPException
        from psycopg.types.json import Jsonb
        from app.competitor_api import trend
        from app.db import connection

        asin = 'B0TEST1234'
        keyword_samples = [
            {'results': [{'asin': asin, 'organic_rank': 4}, {'asin': asin, 'sponsored_rank': 3},
                         {'asin': asin, 'organic_rank': 22}]},
            {'results': [{'asin': '1234567890', 'organic_rank': 1}]}, None,
        ]
        asin_samples = [{'price': '101.99', 'currency': 'USD'}, {'price': '88.40', 'currency': 'CAD'},
                        {'price': '29.00', 'currency': None}, {'price': None, 'currency': 'USD'}, None]
        with connection() as conn, patch('app.competitor_api.connection', return_value=nullcontext(conn)):
            try:
                product = conn.execute("""INSERT INTO products(model,name,marketplace) VALUES(%s,'走势','US')
                    RETURNING id""", (uuid4().hex,)).fetchone()['id']
                for kind, samples in (('keyword', keyword_samples), ('asin', asin_samples)):
                    target = conn.execute("""INSERT INTO competitor_targets(marketplace,kind,value,postal_code)
                        VALUES('US',%s,%s,'10001') RETURNING id""",
                        (kind, asin if kind == 'asin' else uuid4().hex)).fetchone()['id']
                    sid = conn.execute("""INSERT INTO competitor_subscriptions(product_id,target_id)
                        VALUES(%s,%s) RETURNING id""", (product, target)).fetchone()['id']
                    for i, data in enumerate(samples):
                        age = (len(samples) - i) * 4
                        row = conn.execute("""INSERT INTO competitor_runs(target_id,scheduled_at,status,observed_at,data)
                            VALUES(%s,now()-%s*interval '1 hour',%s,now()-%s*interval '1 hour',%s) RETURNING id""",
                            (target, age, 'success' if data else 'failed', age, Jsonb(data) if data else None)).fetchone()
                        conn.execute("INSERT INTO competitor_subscription_runs VALUES(%s,%s)", (sid, row['id']))
                    series = trend(product, sid, 7, asin.lower())
                    self.assertEqual(series['asin'], asin)
                    points = series['points']
                    self.assertEqual(len(points), len(samples))
                    self.assertEqual(points[-1]['status'], 'failed')
                    if kind == 'keyword':
                        self.assertEqual([(p['organic_rank'], p['sponsored_rank'], p['found']) for p in points],
                                         [(4, 3, True), (None, None, False), (None, None, None)])
                        with self.assertRaises(HTTPException) as err:
                            trend(product, sid)
                        self.assertEqual(err.exception.status_code, 422)
                    else:
                        self.assertEqual([(float(p['price']) if p['price'] is not None else None, p['currency'])
                                          for p in points], [(101.99, 'USD'), (88.4, 'CAD'), (None, None),
                                                             (None, 'USD'), (None, None)])
                    with self.assertRaises(HTTPException) as err:
                        trend(uuid4(), sid, 7, asin)
                    self.assertEqual(err.exception.status_code, 404)
            finally:
                conn.rollback()

    def test_review_filters_respect_product_calendar_and_keep_run_history(self):
        from app.competitor_api import dashboard_data
        from app.db import connection
        with connection() as conn:
            try:
                product = conn.execute("""INSERT INTO products(model,name,marketplace,business_timezone)
                    VALUES(%s,'复盘','US','Pacific/Kiritimati') RETURNING id""", (uuid4().hex,)).fetchone()['id']
                target = conn.execute("""INSERT INTO competitor_targets(marketplace,kind,value,postal_code)
                    VALUES('US','asin',%s,'10001') RETURNING id""", (uuid4().hex[:10],)).fetchone()['id']
                sid = conn.execute("""INSERT INTO competitor_subscriptions(product_id,target_id)
                    VALUES(%s,%s) RETURNING id""", (product, target)).fetchone()['id']
                snapshots = conn.execute("""INSERT INTO competitor_runs(target_id,scheduled_at,status,data)
                    SELECT %s,now()-n*interval '4 hours','success','{"price":"11.00","currency":"USD"}'::jsonb
                    FROM generate_series(1,2) n RETURNING id""", (target,)).fetchall()
                for row in snapshots:
                    conn.execute('INSERT INTO competitor_subscription_runs VALUES(%s,%s)', (sid, row['id']))
                for state, delta in [('open', 0), ('following', -5), ('open', 1), ('closed', -2), ('open', None)]:
                    conn.execute("""INSERT INTO competitor_changes(subscription_id,run_id,previous_run_id,field,
                        before_value,after_value,status,review_at)
                        VALUES(%s,%s,%s,'price','12'::jsonb,'11'::jsonb,%s,
                               (now() AT TIME ZONE 'Pacific/Kiritimati')::date + %s::integer)""",
                        (sid, snapshots[0]['id'], snapshots[1]['id'], state, delta))
                for state, expected in [('all', 5), ('open', 3), ('following', 1), ('closed', 1), ('due', 2)]:
                    dashboard = dashboard_data(conn, product, review_state=state)
                    self.assertEqual(len(dashboard['changes']), expected, state)
                    self.assertEqual(dashboard['total_changes'], expected, state)
                    self.assertEqual(dashboard['total_runs'], 2, state)
                    self.assertEqual(dashboard['changes'][0]['currency'], 'USD')
                conn.execute("UPDATE products SET business_timezone='Pacific/Honolulu' WHERE id=%s", (product,))
                self.assertEqual(dashboard_data(conn, product, review_state='due')['total_changes'], 1)
            finally:
                conn.rollback()

    def test_depth_is_part_of_keyword_identity_and_evidence(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from pydantic import ValidationError
        from app.competitor_api import Targets, add_targets, dashboard_data, evidence, trend_data
        from app.db import connection
        asin = 'B0' + uuid4().hex[:8].upper()
        body = dict(marketplace='US', keywords=['depth-' + uuid4().hex], asins=[asin])
        with self.assertRaises(ValidationError):
            Targets(**body, max_pages=18)
        with connection() as conn, patch('app.competitor_api.connection', return_value=nullcontext(conn)):
            try:
                user = conn.execute("INSERT INTO app_users(email,display_name) VALUES(%s,'成员') RETURNING id",
                                    (uuid4().hex + '@example.test',)).fetchone()
                pid = conn.execute("INSERT INTO products(model,name,marketplace) VALUES(%s,'深度','US') RETURNING id",
                                   (uuid4().hex,)).fetchone()['id']
                self.assertEqual(add_targets(pid, Targets(**body), user)['added'], 2)
                self.assertEqual(add_targets(pid, Targets(**body, max_pages=17), user), {'added': 1, 'existing': 1})
                self.assertEqual(add_targets(pid, Targets(**body, max_pages=17), user)['existing'], 2)
                targets = dashboard_data(conn, pid)['targets']
                self.assertEqual(sorted(row['max_pages'] for row in targets), [1, 3, 17])
                sid = next(row['id'] for row in targets if row['max_pages'] == 17)
                rid = conn.execute("""INSERT INTO competitor_runs(target_id,scheduled_at,status,data)
                    SELECT target_id,now(),'success','{"pages":8,"results":[]}'::jsonb
                    FROM competitor_subscriptions WHERE id=%s RETURNING id""", (sid,)).fetchone()['id']
                conn.execute('INSERT INTO competitor_subscription_runs VALUES(%s,%s)', (sid, rid))
                loaded = dashboard_data(conn, pid)
                self.assertEqual((loaded['runs'][0]['max_pages'], loaded['runs'][0]['pages']), (17, 8))
                self.assertEqual(next(t['last_success_pages'] for t in loaded['targets'] if t['id'] == sid), 8)
                self.assertEqual(evidence(pid, rid, user)['data']['pages'], 8)
                series = trend_data(conn, pid, sid, 7, asin)
                self.assertEqual((series['max_pages'], series['points'][0]['pages']), (17, 8))
            finally:
                conn.rollback()

    def test_online_worker_sources_are_fresh_distinct_and_anonymous(self):
        from app.competitor_api import dashboard_data
        from app.db import connection
        with connection() as conn:
            try:
                conn.execute("CREATE TEMP TABLE competitor_worker_heartbeat(worker_id text, updated_at timestamptz)")
                pid = uuid4()

                def worker():
                    return dashboard_data(conn, pid)['worker']

                self.assertEqual(worker(), {'last_seen_at': None, 'online': False, 'sources': []})
                conn.execute("""INSERT INTO competitor_worker_heartbeat VALUES
                    ('competitor-local-stale',now()-interval '5 minutes'),('competitor-first',now()),
                    ('competitor-second',now())""")
                self.assertEqual(worker()['sources'], ['server'])
                conn.execute("INSERT INTO competitor_worker_heartbeat VALUES ('competitor-local-private-name',now())")
                mixed = worker()
                self.assertEqual(set(mixed['sources']), {'local_browser', 'server'})
                self.assertTrue(mixed['online'])
                conn.execute("UPDATE competitor_worker_heartbeat SET updated_at=now()-interval '2 minutes'")
                offline = worker()
                self.assertFalse(offline['online'])
                self.assertIsNotNone(offline['last_seen_at'])
                self.assertEqual(offline['sources'], [])
            finally:
                conn.rollback()
