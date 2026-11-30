import unittest
from types import SimpleNamespace

from app.competitor_collector import (
    CollectionError, _confirmed, _currency, _location_matches, _price, _product, _search_page,
)


FIRST = 'B000000001'
SECOND = 'B000000002'


def card(asin, title, ad=''):
    return f'<div data-component-type="s-search-result" data-asin="{asin}"><h2><span>{title}</span></h2>{ad}</div>'


class CollectorTests(unittest.TestCase):
    def test_location_exact_or_validated_short_form(self):
        self.assertTrue(_location_matches("東京都 〒１００－０００５", "100-0005", "JP", False))
        self.assertTrue(_location_matches("New York 10001", "10001", "US", False))
        self.assertFalse(_location_matches("New York 110001", "10001", "US", True))
        self.assertFalse(_location_matches("Toronto", "M5X 1A9", "CA", True))
        self.assertFalse(_location_matches("Toronto M5X", "M5X 1A9", "CA", False))
        self.assertTrue(_location_matches("Toronto M5X", "M5X 1A9", "CA", True))
        self.assertFalse(_location_matches("Toronto M5X 9Z9", "M5X 1A9", "CA", True))
        self.assertFalse(_location_matches("London EC2", "EC2V 7HH", "UK", True))

    def test_server_validation_must_match_submitted_postcode(self):
        response = SimpleNamespace(url="https://www.amazon.ca/portal-migration/hz/glow/address-change",
                                   status=200, request=SimpleNamespace(method="POST", post_data_json={"zipCode": "M5X1A9"}),
                                   json=lambda: {"isValidAddress": 1})
        self.assertTrue(_confirmed(response, "www.amazon.ca", "M5X 1A9"))
        self.assertFalse(_confirmed(response, "www.amazon.ca", "M5X 1B1"))
        response.json = lambda: {"isValidAddress": 0}
        self.assertFalse(_confirmed(response, "www.amazon.ca", "M5X 1A9"))

    def test_search_ranks_and_last_page(self):
        markup = card(FIRST, "Bowl", "<span>Gesponsert</span>") + card(FIRST, "Bowl") + card(SECOND, "Cups")
        markup += '<span class="s-pagination-selected">2</span><span class="s-pagination-next s-pagination-disabled">Weiter</span>'
        rows, evidence, more = _search_page(markup, 2, 5, 2)
        self.assertEqual([(r['organic_rank'], r['sponsored_rank']) for r in rows], [(None, 3), (6, None), (7, None)])
        self.assertEqual(rows[2]['position'], 3)
        self.assertTrue(evidence[0]['sponsored'])
        self.assertFalse(more)

    def test_reject_incomplete_and_wrong_search_pages(self):
        for markup in ('<main></main>', '<div data-component-type="s-search-result"></div>',
                       card(FIRST, "Bowl") + '<span class="s-pagination-selected">2</span>'):
            with self.subTest(markup=markup), self.assertRaises(CollectionError):
                _search_page(markup, 1, 0, 0)
        self.assertEqual(_search_page('<div id="noResultsTitle">No results</div>', 1, 0, 0), ([], [], False))

    def test_price_and_rating_from_localized_product(self):
        product = (f'<span id="productTitle">Bowl</span><input id="ASIN" value="{FIRST}">'
                   '<div id="corePrice_feature_div"><span class="a-price a-text-price"><span class="a-offscreen">2.499,00 €</span></span>'
                   '<span class="a-price"><span class="a-offscreen">1.234,50 €</span></span></div>'
                   '<span id="acrPopover" title="4,5 von 5 Sternen"></span><span id="acrCustomerReviewText">1.200 Bewertungen</span>')
        data, evidence = _product(product, FIRST, "DE")
        self.assertEqual((data['price'], data['currency'], data['rating'], data['review_count']), ("1234.50", "EUR", 4.5, 1200))
        self.assertEqual(evidence['display_price'], "1.234,50 €")
        self.assertIsNone(data['coupon'])
        with self.assertRaisesRegex(CollectionError, "ASIN"):
            _product(product, SECOND, "DE")

    def test_price_requires_clear_denomination_and_single_local_amount(self):
        self.assertEqual(_currency("99,99 US$", "DE"), "USD")
        self.assertIsNone(_currency("99,99", "DE"))
        self.assertEqual(_price("99,99 US$", "DE"), "99.99")
        self.assertIsNone(_price("US$1,234.00", "DE"))
        self.assertIsNone(_price("$20.00 – $40.00", "US"))
        self.assertEqual(_price("￥1,234", "JP"), "1234")

    def test_selected_variant_and_missing_price(self):
        markup = (f'<link rel="canonical" href="https://www.amazon.co.jp/dp/{FIRST}">'
                  f'<div id="productTitle">Bowl</div><input id="ASIN" value="{SECOND}">'
                  '<div id="acrPopover" title="5つ星のうち4.1"></div>')
        with self.assertRaises(CollectionError):
            _product(markup, FIRST, "JP")
        data, _ = _product(markup, SECOND, "JP")
        self.assertIsNone(data['price'])
        self.assertIsNone(data['currency'])
        self.assertEqual(data['rating'], 4.1)


if __name__ == '__main__':
    unittest.main()
