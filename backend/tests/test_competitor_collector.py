import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout

from app.competitor_collector import (
    CollectionError, _collect_pages, _confirmed, _currency, _location_matches, _open, _price, _product, _retry_after, _search_page, collect,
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
        rows, evidence, more, _ = _search_page(markup, 2, 5, 2)
        self.assertEqual([(r['organic_rank'], r['sponsored_rank']) for r in rows], [(None, 3), (6, None), (7, None)])
        self.assertEqual(rows[2]['position'], 3)
        self.assertTrue(evidence[0]['sponsored'])
        self.assertFalse(more)

    def test_reject_incomplete_and_wrong_search_pages(self):
        for markup in ('<main></main>', '<div data-component-type="s-search-result"></div>',
                       card(FIRST, "Bowl") + '<span class="s-pagination-selected">2</span>'):
            with self.subTest(markup=markup), self.assertRaises(CollectionError):
                _search_page(markup, 1, 0, 0)
        self.assertEqual(_search_page('<div id="noResultsTitle">No results</div>', 1, 0, 0)[:3], ([], [], False))

    def test_rich_public_card_fields_and_clean_evidence(self):
        content = """
        <a href="/dp/B000000001/ref=sample?secret=clickid"><img class="s-image" src="https://m.media-amazon.com/images/I/cover.jpg?secret=clickid"></a>
        <span class="a-price"><span class="a-offscreen">$23.99</span></span>
        <span class="a-price a-text-price"><span class="a-offscreen">$30.00</span></span>
        <i class="a-icon-star"><span class="a-icon-alt">4.6 out of 5 stars</span></i>
        <a href="/product-reviews/B000000001"><span>2,129</span></a>
        <div class="s-coupon-highlight-color">Save 10%</div><span class="a-badge-text">Best Seller</span>
        <i aria-label="Amazon Prime"></i><div data-cy="delivery-recipe">Tomorrow</div><span>300+ bought in past month</span>
        <script>secretJS</script><form><input name="secret-token"></form><!--secret comment-->
        <span onclick="secretHandler()" data-uid="secret-id">XL</span>"""
        markup = card(FIRST, "Bowl", content) + '<span class="s-pagination-next s-pagination-disabled">Next</span>'
        rows, evidence, more, _ = _search_page(markup, 1, 0, 0)
        row = rows[0]
        self.assertFalse(more)
        self.assertEqual((row['price'], row['currency'], row['list_price_text']), ("23.99", "USD", "$30.00"))
        self.assertEqual((row['review_count'], row['rating']), (2129, 4.6))
        self.assertEqual((row['coupon'], row['badges'], row['delivery']), ("Save 10%", ["Best Seller"], "Tomorrow"))
        self.assertEqual(row['bought_past_month'], '300+ bought in past month')
        self.assertTrue(row['prime'])
        self.assertEqual(row['url'], 'https://www.amazon.com/dp/' + FIRST)
        self.assertEqual(row['image'], 'https://m.media-amazon.com/images/I/cover.jpg')
        self.assertNotIn('secret', evidence[0]['card_html'])
        self.assertIn('XL', evidence[0]['card_html'])

    def test_other_search_modules_preserve_public_content_outside_ranks(self):
        body = (f'<div class="s-main-slot">{card(FIRST, "Bowl")}'
                '<section><a href="/dp/B000000002?session=secret">Brand placement</a><script>secret</script></section>'
                '</div><span class="s-pagination-next s-pagination-disabled">Next</span>')
        rows, _, _, evidence = _search_page(body, 1, 0, 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(evidence['other_result_blocks']), 1)
        block = evidence['other_result_blocks'][0]
        self.assertIn("Brand placement", block)
        self.assertIn("https://www.amazon.com/dp/B000000002", block)
        self.assertNotIn("secret", block)

    def test_unverified_pagination_is_not_an_early_end(self):
        for pager in ('<a class="s-pagination-next" href="/s?page=2">next</a>',
                      '<span class="s-pagination-next">Next</span>', ''):
            with self.subTest(pager=pager), self.assertRaises(CollectionError):
                _search_page(card(FIRST, "Bowl") + pager, 3, 2, 0)

    def test_configured_depth_and_partial_evidence(self):
        def opened(page, url, host):
            page.url = url
            return 200
        for depth, fail_at in ((3, None), (17, None), (17, 17)):
            with self.subTest(depth=depth, fail_at=fail_at):
                page = Mock()
                page.locator.return_value.inner_text.return_value = "New York 10001"
                page.screenshot.return_value = b'\xff\xd8test-jpeg\xff\xd9'
                page.evaluate.side_effect = lambda script: {
                    "keyword": "bowl", "location_label": "New York 10001",
                    "selected_page": parse_qs(urlsplit(page.url).query)['page'][0],
                    "result_summary": None, "corrections": [],
                }
                def content():
                    n = int(parse_qs(urlsplit(page.url).query)['page'][0])
                    if n == fail_at:
                        raise BrowserTimeout("interrupted")
                    # Retain the same advertised ASIN in every page, including duplicates.
                    return (card(FIRST, "Ad", "<span>Sponsored</span>") + card(f"B{n:09}", "Organic") +
                            f'<a class="s-pagination-next" href="/s?page={n+1}">Next</a>')
                page.content.side_effect = content
                with patch("app.competitor_collector._open", side_effect=opened), patch("app.competitor_collector._apply_postal", return_value=False):
                    if fail_at:
                        with self.assertRaises(CollectionError) as raised:
                            _collect_pages(page, "US", "keyword", "bowl", "10001", depth)
                        ev = raised.exception.partial_evidence
                        self.assertEqual((ev['completed_pages'], ev['failed_page'], ev['requested_pages']), (16, 17, 17))
                        self.assertEqual(len(ev['results']), 32)
                        self.assertIn('card_html', ev['pages'][15]['items'][0])
                        self.assertEqual(ev['pages'][16]['status'], 'failed')
                        self.assertEqual(ev['verification']['failed_pages'], [17])
                    else:
                        run = _collect_pages(page, "US", "keyword", "bowl", "10001", depth)
                        self.assertEqual((run['data']['pages'], run['data']['end_reason']), (depth, 'depth_limit'))
                        self.assertEqual(len(run['data']['results']), 2 * depth)
                        self.assertEqual(run['data']['results'][-1]['organic_rank'], depth)
                        self.assertEqual(run['data']['results'][-2]['sponsored_rank'], depth)

    def test_direct_query_records_http_status_reason_and_retry_after(self):
        target = "https://www.amazon.com/s?k=mixing+bowl&page=1"
        gate = "页面要求人机验证"
        retry_date = "Sun, 01 Dec 2030 16:00:00 GMT"
        expected = datetime(2030, 12, 1, 16, tzinfo=timezone.utc)
        for status, visible_gate, code, retryable in (
            (503, None, "service_unavailable", True), (429, None, "rate_limited", True),
            (503, gate, "challenge", False), (429, gate, "challenge", False),
        ):
            with self.subTest(status=status, gate=visible_gate):
                page = Mock(url=target)
                response = page.goto.return_value
                response.status = status
                response.headers = {"retry-after": retry_date}
                page.evaluate.return_value = visible_gate
                with patch("app.competitor_collector._apply_postal") as postal, self.assertRaises(CollectionError) as failure:
                    _collect_pages(page, "US", "keyword", "mixing bowl", "10001", 17)
                error = failure.exception
                page.goto.assert_called_once_with(target, wait_until="domcontentloaded", timeout=35000)
                postal.assert_not_called()
                self.assertEqual((error.retryable, error.code, error.http_status), (retryable, code, status))
                self.assertEqual(error.retry_after_at, expected)
                self.assertEqual(error.partial_evidence["reason_code"], code)
                self.assertEqual(error.partial_evidence["retry_after_at"], expected.isoformat())
                self.assertEqual(error.partial_evidence["completed_pages"], 0)
                detail = visible_gate or ("站点限制请求频率" if status == 429 else "站点服务暂时不可用")
                self.assertEqual(str(error), f"搜索第 1 页 · 打开目标页（HTTP {status}）：{detail}")

    def test_retry_after_seconds_http_dates_and_invalid_headers(self):
        now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        self.assertEqual(_retry_after(" 3600 ", now), now + timedelta(hours=1))
        self.assertEqual(_retry_after("0", now), now)
        expected = datetime(1994, 11, 6, 8, 49, 37, tzinfo=timezone.utc)
        for header in ("Sun, 06 Nov 1994 08:49:37 GMT", "Sunday, 06-Nov-94 08:49:37 GMT", "Sun Nov  6 08:49:37 1994"):
            self.assertEqual(_retry_after(header, now), expected)
        for value in (None, "", "NaN", "-1", "1.5", "+5", "１２", "1,10", "tomorrow", "9" * 128, "9" * 10000,
                      "Sun, 77 Nov 1994 08:49:37 GMT", "Sun, 06 Nov 1994 08:49:37 GMT ignored"):
            self.assertIsNone(_retry_after(value, now))

    def test_explicit_waf_challenge_ends_slot_even_on_http_202(self):
        target = "https://www.amazon.com/s?k=speaker&page=1"
        for status, action in ((202, "challenge"), (405, "captcha"), (429, "captcha"), (503, "challenge")):
            with self.subTest(status=status, action=action):
                page = Mock(url=target)
                page.goto.return_value.status = status
                page.goto.return_value.headers = {"x-amzn-waf-action": action, "retry-after": "60"}
                with self.assertRaises(CollectionError) as caught:
                    _collect_pages(page, "US", "keyword", "speaker", "10001")
                error = caught.exception
                self.assertEqual((error.code, error.http_status, error.retryable), ("challenge", status, False))
                self.assertEqual(error.partial_evidence["reason_code"], "challenge")
                self.assertIn(f"AWS WAF 验证（{action}）", str(error))
                self.assertEqual(error.retry_after_at is not None, status in (429, 503))
                page.goto.assert_called_once()
                page.locator.assert_not_called()

    def test_unmarked_202_and_503_keep_existing_http_semantics(self):
        target = "https://www.amazon.com/s?k=speaker&page=1"
        for headers in ({}, {"x-amzn-waf-action": "unknown"}, Mock()):
            page = Mock(url=target)
            response = page.goto.return_value
            response.headers = headers
            response.status = 202
            page.evaluate.return_value = None
            self.assertEqual(_open(page, target, "www.amazon.com"), 202)
            response.status = 503
            with self.assertRaises(CollectionError) as error:
                _open(page, target, "www.amazon.com")
            self.assertEqual((error.exception.code, error.exception.retryable), ("service_unavailable", True))

    def test_response_on_other_host_cannot_set_retry_policy(self):
        for origin in ("https://example.org/", "http://www.amazon.com/", "https://www.amazon.com:444/"):
            page = Mock(url=origin)
            response = page.goto.return_value
            response.status = 503
            response.headers = {"retry-after": "7200"}
            with self.assertRaises(CollectionError) as error:
                _open(page, "https://www.amazon.com/s?k=bowls", "www.amazon.com")
            self.assertEqual(error.exception.code, "page_mismatch")
            self.assertIsNone(error.exception.retry_after_at)

    def test_direct_target_only_reloaded_when_postal_needs_setting(self):
        url = "https://www.amazon.com/dp/" + FIRST
        for labels, expected_calls in ((["New York 10001"], 1), (["New York 11001", "New York 10001"], 2)):
            page = Mock()
            page.locator.return_value.inner_text.side_effect = labels
            page.content.return_value = f'<span id="productTitle">Bowl</span><input id="ASIN" value="{FIRST}">'
            page.screenshot.return_value = b'\xff\xd8test-jpeg\xff\xd9'
            page.evaluate.return_value = {"keyword": None, "location_label": "New York 10001",
                                          "selected_page": None, "result_summary": None, "corrections": []}
            def open_target(_, target, host):
                page.url = target
                return 200
            with patch("app.competitor_collector._open", side_effect=open_target) as opened, patch("app.competitor_collector._apply_postal") as postal:
                observed = _collect_pages(page, "US", "asin", FIRST, "10001")
            self.assertEqual(observed["evidence"]["pages"][0]["http_status"], 200)
            self.assertEqual([call.args[1] for call in opened.call_args_list], [url] * expected_calls)
            self.assertEqual(postal.call_count, expected_calls - 1)

    def test_invalid_depth_is_rejected_before_browser(self):
        for value in (0, 18, True, "17"):
            with self.subTest(value=value), self.assertRaises(CollectionError):
                collect("US", "keyword", "bowl", "10001", value)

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

    def test_english_locale_prices_on_amazon_de_cards_and_detail_page(self):
        price = '<span class="a-price"><span class="a-offscreen">€1,234.56</span></span>'
        display = card(FIRST, "Desk laptop", price) + '<span class="s-pagination-disabled s-pagination-next"></span>'
        product = f'<div id="productTitle">Desk laptop</div><input id="ASIN" value="{FIRST}"><div id="corePrice_feature_div">{price}</div>'
        for lang, expected in [('en-GB', '1234.56'), ('de-DE', None), ('', None)]:
            with self.subTest(lang=lang):
                rows = _search_page(f'<html lang="{lang}"><body>{display}</body></html>', 1, 0, 0, 'DE')[0]
                data, _ = _product(f'<html lang="{lang}"><body>{product}</body></html>', FIRST, 'DE')
                self.assertEqual((rows[0]['price'], rows[0]['currency']), (expected, 'EUR'))
                self.assertEqual(data['price'], expected)
        self.assertIsNone(_price('€12.99–€19.99', 'DE', 'en'))
        self.assertIsNone(_price('€12,34.56', 'DE', 'en'))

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
