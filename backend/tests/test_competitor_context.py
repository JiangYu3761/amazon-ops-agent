import unittest

from app.competitor_context import first_page_matches, local_monitor_summary
from app.context import resolve_scope


class CompetitorContextTests(unittest.TestCase):
    def test_competitor_prefix(self):
        self.assertEqual(resolve_scope('@竞品 价格变化', 'ads'), ('ranking', '价格变化'))

    def test_match_requires_same_postcode_time_order_and_organic_entry(self):
        asin = 'B000000001'
        offer = dict(id='price-id', kind='asin', field='price', value=asin, marketplace='US',
                     postal_code='10001', before='20.99', after='16.99', observed_at='2026-11-28T00:00Z')
        entry = dict(id='rank-id', kind='keyword', field='organic_first_page', value='camera',
                     marketplace='US', postal_code='10001', after=[asin], observed_at='2026-11-28T04:00Z')
        for override in ({'postal_code': '10002'}, {'marketplace': 'CA'}, {'after': '29.99'},
                         {'observed_at': '2026-11-28T08:00Z'}):
            self.assertFalse(first_page_matches([entry, {**offer, **override}]))
        self.assertFalse(first_page_matches([dict(entry, field='sponsored_first_page'), offer]))
        self.assertEqual(first_page_matches([entry, offer])[0]['offer_change_id'], 'price-id')

    def test_partial_page_summary_does_not_claim_complete_period(self):
        data = dict(tab='runs', runs=[{'status': 'failed'}], total_before_text_search=125, page_size=100, days=7)
        summary = local_monitor_summary(data)
        self.assertIn('失败 1 次', summary)
        self.assertIn('仅覆盖当前页', summary)
