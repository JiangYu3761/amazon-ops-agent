"""Collection proof comes from the same page visit, including failed visits."""
import gzip
import hashlib
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout

from app.competitor_collector import CollectionError, _collect_pages
from app.competitor_evidence import MAX_SCREENSHOT_BYTES
from app.competitor_artifacts import prepare_artifacts


JPEG = b'\xff\xd8controlled-test-jpeg\xff\xd9'


def markup(number, last_page=3, *, asin=None, ad_asin=None, empty=False):
    natural = asin or f'B{number:09d}'
    sponsored = ad_asin or 'B000000099'
    products = ('<div id="noResultsTitle">No results</div>' if empty else
                '<div class="s-main-slot">'
                f'<div data-component-type="s-search-result" data-asin="{sponsored}"><h2>Ad speaker</h2>'
                '<span>Sponsored</span><span class="a-price"><span class="a-offscreen">$29.00</span></span></div>'
                f'<div data-component-type="s-search-result" data-asin="{natural}"><h2>Public speaker</h2>'
                '<script>private-script</script><input value="private-form">'
                '<span onclick="private-handler()">Public detail</span></div></div>')
    pager = (f'<span class="s-pagination-selected">{number}</span>' +
             ('<span class="s-pagination-next s-pagination-disabled">Next</span>' if number == last_page else
              f'<a class="s-pagination-next" href="/s?page={number + 1}">Next</a>'))
    return ('<html><body><nav>private-account-name</nav><span id="glow-ingress-line2">New York 10001</span>'
            '<input id="twotabsearchtextbox" value="speaker"><main id="search">' + products +
            f'<div class="s-pagination-strip">{pager}</div></main></body></html>')


def fake_page(last_page=3):
    page = Mock(url='about:blank')
    page.locator.return_value.inner_text.return_value = 'New York 10001'
    page.screenshot.return_value = JPEG

    def number():
        return int(parse_qs(urlsplit(page.url).query).get('page', ['1'])[0])

    page.content.side_effect = lambda: markup(number(), last_page)
    page.evaluate.side_effect = lambda script: {
        'keyword': 'speaker', 'location_label': 'New York 10001',
        'selected_page': str(number()), 'result_summary': None, 'corrections': [],
    }
    return page


def run(page, depth=3, opener=None):
    def opened(current, url, host):
        current.url = url
        return 200
    with patch('app.competitor_collector._open', side_effect=opener or opened):
        return _collect_pages(page, 'US', 'keyword', 'speaker', '10001', depth)


class EvidenceTests(unittest.TestCase):
    def test_complete_observation_has_matching_files_checks_and_coverage(self):
        page = fake_page()
        observation = run(page)
        evidence = observation['evidence']
        self.assertEqual(evidence['verification'], {
            'status': 'passed', 'requested_pages': 3, 'captured_pages': [1, 2, 3],
            'passed_pages': [1, 2, 3], 'failed_pages': [], 'missing_pages': [],
            'not_applicable_pages': [], 'end_reason': 'end_of_results',
        })
        for record in evidence['pages']:
            self.assertTrue(all(check['status'] == 'passed' for check in record['checks']))
            self.assertEqual((record['actual_keyword'], record['actual_page'], record['location_label']),
                             ('speaker', record['page'], 'New York 10001'))
            self.assertEqual((record['item_count'], record['organic_count'], record['sponsored_count']), (2, 1, 1))
            self.assertTrue(record['captured_at'].endswith('+00:00'))
        for artifact in evidence['_artifacts']:
            record = evidence['pages'][artifact['page'] - 1]
            meta = record[artifact['kind']]
            self.assertEqual(meta['sha256'], hashlib.sha256(artifact['content']).hexdigest())
            self.assertEqual(meta['size_bytes'], len(artifact['content']))
            if artifact['kind'] == 'html':
                text = gzip.decompress(artifact['content']).decode()
                self.assertIn('cleaned_public_results_not_original_source', text)
                self.assertIn('Public speaker', text)
                self.assertIn('data-asin=', text)
                self.assertNotIn('private-', text)
                self.assertNotIn('<script', text)
                self.assertNotIn('<input', text)
                self.assertNotIn('onclick=', text)
        page.screenshot.assert_called_with(type='jpeg', full_page=True, quality=70, scale='css',
                                           animations='disabled', caret='hide', timeout=15000)
        self.assertEqual(page.screenshot.call_count, 3)
        clean, stored = prepare_artifacts(evidence, expected_pages=3)
        self.assertEqual(len(stored), 6)
        self.assertNotIn('_artifacts', clean)
        # Only the temporary private channel contains bytes; database JSON does not.
        artifacts = evidence.pop('_artifacts')
        self.assertEqual(len(artifacts), 6)
        json.dumps(evidence)

    def test_confirmed_last_page_does_not_report_unvisited_tail_as_missing(self):
        evidence = run(fake_page(last_page=2), depth=17)['evidence']
        self.assertEqual(evidence['verification']['passed_pages'], [1, 2])
        self.assertEqual(evidence['verification']['missing_pages'], [])
        self.assertEqual(evidence['verification']['not_applicable_pages'], list(range(3, 18)))
        self.assertEqual(evidence['verification']['end_reason'], 'end_of_results')
        prepare_artifacts(evidence, expected_pages=17)

    def test_verified_empty_search_is_a_real_first_page_end(self):
        page = fake_page()
        page.content.side_effect = lambda: markup(1, empty=True)
        result = run(page, depth=17)
        self.assertEqual(result['data']['results'], [])
        self.assertEqual(result['evidence']['verification']['passed_pages'], [1])
        self.assertEqual(result['evidence']['verification']['not_applicable_pages'], list(range(2, 18)))

    def test_correct_url_without_visible_keyword_is_not_verified(self):
        page = fake_page()
        page.evaluate.side_effect = None
        page.evaluate.return_value = {'keyword': None, 'location_label': 'New York 10001',
                                      'selected_page': '1', 'result_summary': None, 'corrections': []}
        with self.assertRaises(CollectionError) as caught:
            run(page)
        evidence = caught.exception.partial_evidence
        self.assertEqual(caught.exception.code, 'query_unverified')
        self.assertEqual(evidence['verification']['captured_pages'], [1])
        self.assertEqual(evidence['verification']['failed_pages'], [1])
        self.assertEqual(evidence['verification']['missing_pages'], [2, 3])
        self.assertEqual(evidence['verification']['passed_pages'], [])
        checks = {item['code']: item['status'] for item in evidence['pages'][0]['checks']}
        self.assertEqual(checks['query_visible'], 'unknown')
        self.assertIsNone(evidence['pages'][0]['item_count'])
        prepare_artifacts(evidence, expected_pages=3, failed=True)

    def test_visible_keyword_and_automatic_correction_are_checked(self):
        for keyword, summary, corrections in (
            ('camera', None, []),
            ('speaker', '1-16 of 100 results for "speakers"', []),
            ('speaker', None, ['Showing results for speakers']),
        ):
            with self.subTest(keyword=keyword, summary=summary, corrections=corrections):
                page = fake_page()
                page.evaluate.side_effect = None
                page.evaluate.return_value = {'keyword': keyword, 'location_label': 'New York 10001',
                                              'selected_page': '1', 'result_summary': summary,
                                              'corrections': corrections}
                with self.assertRaises(CollectionError) as caught:
                    run(page)
                self.assertEqual(caught.exception.code, 'query_unverified')
                self.assertEqual(caught.exception.partial_evidence['pages'][0]['status'], 'failed')

    def test_natural_results_duplicate_even_when_ads_change(self):
        page = fake_page()
        page.content.side_effect = lambda: markup(int(parse_qs(urlsplit(page.url).query)['page'][0]),
                                                 asin='B000000001', ad_asin=f"B{int(parse_qs(urlsplit(page.url).query)['page'][0]) + 100:09d}")
        with self.assertRaises(CollectionError) as caught:
            run(page)
        evidence = caught.exception.partial_evidence
        self.assertEqual(evidence['verification']['passed_pages'], [1])
        self.assertEqual(evidence['verification']['failed_pages'], [2])
        self.assertEqual(evidence['verification']['captured_pages'], [1, 2])
        self.assertEqual(evidence['verification']['missing_pages'], [3])
        self.assertEqual(evidence['completed_pages'], 1)

    def test_failed_response_preserves_this_visit_and_does_not_reload(self):
        page = fake_page()
        visits = []

        def opened(current, url, host):
            current.url = url
            visits.append(url)
            if len(visits) == 2:
                raise CollectionError('站点服务暂时不可用', 'service_unavailable', True, http_status=503)
            return 200

        with self.assertRaises(CollectionError) as caught:
            run(page, opener=opened)
        evidence = caught.exception.partial_evidence
        self.assertEqual(len(visits), 2)
        self.assertEqual(page.screenshot.call_count, 2)
        self.assertEqual(evidence['pages'][1]['actual_page'], 2)
        self.assertEqual(evidence['pages'][1]['http_status'], 503)
        self.assertEqual(evidence['verification']['passed_pages'], [1])
        self.assertEqual(evidence['verification']['failed_pages'], [2])
        self.assertEqual(evidence['verification']['missing_pages'], [3])

    def test_screenshot_failure_never_becomes_a_passed_page(self):
        page = fake_page()
        page.screenshot.side_effect = [JPEG, BrowserTimeout('screenshot timed out')]
        with self.assertRaises(CollectionError) as caught:
            run(page)
        evidence = caught.exception.partial_evidence
        self.assertEqual(page.screenshot.call_count, 2)
        self.assertEqual(evidence['verification']['captured_pages'], [1])
        self.assertEqual(evidence['verification']['failed_pages'], [2])
        self.assertNotIn('screenshot', evidence['pages'][1])
        self.assertEqual(len(evidence['_artifacts']), 3)

    def test_unconfigured_mock_screenshot_is_rejected(self):
        page = fake_page()
        page.screenshot.return_value = Mock()
        with self.assertRaises(CollectionError) as caught:
            run(page)
        self.assertEqual(caught.exception.partial_evidence['verification']['captured_pages'], [])
        self.assertEqual(caught.exception.code, 'evidence_failed')

    def test_oversized_screenshot_is_not_cropped_or_archived(self):
        page = fake_page()
        page.screenshot.return_value = b'\xff\xd8' + b'x' * MAX_SCREENSHOT_BYTES + b'\xff\xd9'
        with self.assertRaises(CollectionError) as caught:
            run(page)
        evidence = caught.exception.partial_evidence
        self.assertEqual(page.screenshot.call_count, 1)
        self.assertEqual(evidence['verification']['captured_pages'], [])
        self.assertTrue(all(item['kind'] != 'screenshot' for item in evidence['_artifacts']))
        self.assertIn('超过 5 MiB', str(caught.exception))

    def test_html_limit_is_a_visible_failure_even_with_valid_screenshot(self):
        page = fake_page()
        with patch('app.competitor_evidence.MAX_HTML_BYTES', 10), self.assertRaises(CollectionError) as caught:
            run(page)
        evidence = caught.exception.partial_evidence
        self.assertEqual(evidence['verification']['captured_pages'], [1])
        self.assertEqual(evidence['verification']['passed_pages'], [])
        self.assertNotIn('html', evidence['pages'][0])
        self.assertEqual([item['kind'] for item in evidence['_artifacts']], ['screenshot'])

    def test_page_changing_during_screenshot_fails_consistency(self):
        page = fake_page()
        state = {'changed': False}
        page.content.side_effect = lambda: markup(1, asin='B000000002' if state['changed'] else 'B000000001')

        def screenshot(**kwargs):
            state['changed'] = True
            return JPEG

        page.screenshot.side_effect = screenshot
        with self.assertRaises(CollectionError) as caught:
            run(page)
        evidence = caught.exception.partial_evidence
        self.assertEqual(evidence['verification']['passed_pages'], [])
        self.assertEqual(evidence['verification']['captured_pages'], [1])
        check = next(item for item in evidence['pages'][0]['checks'] if item['code'] == 'capture_stability')
        self.assertEqual(check['status'], 'failed')
        self.assertEqual(len(evidence['_artifacts']), 2)

    def test_wrong_page_screenshot_keeps_actual_and_requested_identity_distinct(self):
        page = fake_page()

        def opened(current, url, host):
            current.url = url.replace('page=2', 'page=1')
            return 200

        with self.assertRaises(CollectionError) as caught:
            run(page, opener=opened)
        evidence = caught.exception.partial_evidence
        failed = evidence['pages'][1]
        self.assertEqual(failed['page'], 2)
        self.assertEqual(failed['actual_page'], 1)
        self.assertIn('page=2', failed['requested_url'])
        self.assertIn('page=1', failed['actual_url'])
        self.assertEqual(evidence['verification']['captured_pages'], [1, 2])
        self.assertEqual(evidence['verification']['failed_pages'], [2])
        prepare_artifacts(evidence, expected_pages=3, failed=True)

    def test_asin_has_one_page_contract_and_both_artifacts(self):
        page = fake_page()
        page.content.side_effect = None
        page.content.return_value = ('<span id="productTitle">Public speaker</span>'
                                     '<input id="ASIN" value="B000000001">')

        def opened(current, url, host):
            current.url = url
            return 200

        with patch('app.competitor_collector._open', side_effect=opened):
            result = _collect_pages(page, 'US', 'asin', 'B000000001', '10001', 17)
        evidence = result['evidence']
        self.assertEqual(evidence['verification']['requested_pages'], 1)
        self.assertEqual(evidence['verification']['end_reason'], 'depth_limit')
        self.assertEqual(evidence['pages'][0]['item_count'], 1)
        self.assertEqual(evidence['pages'][0]['organic_count'], 0)
        clean, artifacts = prepare_artifacts(evidence, expected_pages=1)
        self.assertEqual(len(artifacts), 2)
        self.assertEqual(clean['verification']['passed_pages'], [1])


if __name__ == '__main__':
    unittest.main()
