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
