import os
import unittest

from app.competitor_worker import compare


def row(asin, page, *, organic=None, ad=None):
    return {'asin': asin, 'page': page, 'organic_rank': organic, 'sponsored_rank': ad}


class CompetitorChangeTests(unittest.TestCase):
    def test_missing_fields_and_currency_are_not_price_or_availability_changes(self):
        old = {'price': '10.99', 'currency': 'USD', 'coupon': None, 'availability': 'In stock'}
        new = {'price': '9.99', 'currency': 'CAD', 'coupon': '10%', 'title': 'New listing'}
        self.assertEqual(compare('asin', old, new), [('coupon_observed', None, '10%')])
        self.assertEqual(compare('asin', old, {**new, 'currency': 'USD'}), [('price', '10.99', '9.99'),
                                                                          ('coupon_observed', None, '10%')])

    def test_currency_display_precision_is_not_a_change(self):
        before = {'price': '25.00', 'currency': 'USD'}
        after = {'price': '25', 'currency': 'USD'}
        self.assertEqual(compare('asin', before, after), [])

    def test_organic_and_sponsored_rank_are_separate_and_duplicates_use_best_rank(self):
        old = {'results': [row('OWN', 1, organic=1), row('OTHER', 1, ad=1)]}
        new = {'results': [row('NEW', 1, organic=1), row('OWN', 1, ad=1),
                           row('OWN', 2, organic=13), row('OWN', 2, organic=18)]}
        self.assertEqual(compare('keyword', old, new, ['OWN']), [
            ('organic_first_page', ['OWN'], ['NEW']),
            ('sponsored_first_page', ['OTHER'], ['OWN']),
            ('watched_rank', {'asin': 'OWN', 'organic_rank': 1, 'sponsored_rank': None},
                             {'asin': 'OWN', 'organic_rank': 13, 'sponsored_rank': 1})])

    def test_unseen_on_completed_page_scan_stays_distinct_from_zero(self):
        old = {'results': [row('OWN', 2, organic=15)]}
        self.assertEqual(compare('keyword', old, {'results': []}, ['OWN']), [
            ('watched_rank', {'asin': 'OWN', 'organic_rank': 15, 'sponsored_rank': None},
                             {'asin': 'OWN', 'organic_rank': None, 'sponsored_rank': None})])


@unittest.skipUnless(os.getenv('WORKFLOW_INTEGRATION') == '1', 'requires disposable PostgreSQL')
class TargetDepthConstraintTests(unittest.TestCase):
    def test_legacy_defaults_and_depth_identity(self):
        from urllib.parse import urlsplit
        from uuid import uuid4

        from psycopg.errors import CheckViolation, RaiseException, UniqueViolation
        from app.db import connection

        if not urlsplit(os.environ['DATABASE_URL']).path.startswith('/homa_workflow_test_'):
            self.fail('Target scope tests require a disposable database')

        value = uuid4().hex[:10]
        insert = """INSERT INTO competitor_targets(marketplace,kind,value,postal_code,max_pages)
                    VALUES('US',%s,%s,'10001',%s) RETURNING id,max_pages"""
        with connection() as conn:
            try:
                legacy = conn.execute("""INSERT INTO competitor_targets(marketplace,kind,value,postal_code)
                    VALUES('US','keyword',%s,'10001'),('US','asin',%s,'10001')
                    RETURNING id,kind,max_pages""", (value, value)).fetchall()
                self.assertEqual({row['kind']: row['max_pages'] for row in legacy}, {'keyword': 3, 'asin': 1})
                deep = conn.execute(insert, ('keyword', value, 17)).fetchone()
                self.assertNotIn(deep['id'], {row['id'] for row in legacy})
                for kind, depth, error in [('keyword', 0, CheckViolation), ('keyword', 18, CheckViolation),
                                            ('asin', 17, CheckViolation), ('keyword', 3, UniqueViolation)]:
                    with self.subTest(kind=kind, depth=depth), self.assertRaises(error), conn.transaction():
                        conn.execute(insert, (kind, value, depth))
                with self.assertRaises(RaiseException), conn.transaction():
                    conn.execute('UPDATE competitor_targets SET max_pages=16 WHERE id=%s', (deep['id'],))
            finally:
                conn.rollback()
