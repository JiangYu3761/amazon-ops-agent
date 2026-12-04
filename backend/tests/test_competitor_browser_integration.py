"""Real Chromium proof against local fixtures; all browser traffic is intercepted.

Opt in with COMPETITOR_BROWSER_INTEGRATION=1 after installing Playwright Chromium.
This suite never contacts Amazon or uses an account, cookie, proxy or credential.
"""
import gzip
import hashlib
import os
import unittest
from html import escape
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from app.competitor_artifacts import prepare_artifacts
from app.competitor_collector import CollectionError, _collect_pages


def search_fixture(number, *, keyword='speaker'):
    next_page = ('<a class="s-pagination-next" href="/s?k=speaker&amp;page=2">Next</a>' if number == 1 else
                 '<span class="s-pagination-next s-pagination-disabled">Next</span>')
    return f'''<!doctype html><html lang="en-US"><head><title>Offline search fixture</title>
        <style>body {{ margin: 12px; font-family: sans-serif; }} .card {{ min-height: 620px; }}</style>
        </head><body><nav>fixture-private-navigation</nav>
        <span id="glow-ingress-line2">New York 10001</span>
        <input id="twotabsearchtextbox" value="{escape(keyword, quote=True)}">
        <main id="search"><div data-component-type="s-result-info-bar">2 results for "{escape(keyword)}"</div>
        <div class="s-main-slot">
          <div class="card" data-component-type="s-search-result" data-asin="B000000099">
            <h2>Sponsored fixture speaker</h2><span>Sponsored</span></div>
          <div class="card" data-component-type="s-search-result" data-asin="B{number:09d}">
            <h2>Public fixture speaker {number}</h2>
            <span class="a-price"><span class="a-offscreen">$29.99</span></span>
            <script>window.fixtureMarker = 'fixture-private-script';</script>
          </div>
        </div><div class="s-pagination-strip"><span class="s-pagination-selected">{number}</span>{next_page}</div>
        </main></body></html>'''


def jpeg_dimensions(content):
    """Read JPEG SOF dimensions without adding an image-library dependency."""
    if not content.startswith(b'\xff\xd8') or not content.endswith(b'\xff\xd9'):
        raise AssertionError('not a complete JPEG')
    offset = 2
    while offset + 8 < len(content):
        if content[offset] != 255:
            raise AssertionError('invalid JPEG marker')
        while content[offset] == 255:
            offset += 1
        marker = content[offset]
        offset += 1
        length = int.from_bytes(content[offset:offset + 2], 'big')
        if marker in {0xC0, 0xC1, 0xC2}:
            return (int.from_bytes(content[offset + 5:offset + 7], 'big'),
                    int.from_bytes(content[offset + 3:offset + 5], 'big'))
        if length < 2:
            break
        offset += length
    raise AssertionError('JPEG dimensions not found')


@unittest.skipUnless(os.getenv('COMPETITOR_BROWSER_INTEGRATION') == '1', 'requires opt-in Playwright Chromium')
class BrowserEvidenceIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        # Intentionally use the installed Playwright binary, never a host wrapper.
        cls.browser = cls.playwright.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def page_with_fixtures(self, builder):
        context = self.browser.new_context(locale='en-US', viewport={'width': 1440, 'height': 960},
                                           service_workers='block')
        self.addCleanup(context.close)
        self.visits, self.blocked = [], []

        def serve(route):
            request = route.request
            parsed = urlsplit(request.url)
            if (parsed.scheme == 'https' and parsed.hostname == 'www.amazon.com' and parsed.path == '/s'
                    and request.resource_type == 'document'):
                number = int(parse_qs(parsed.query).get('page', ['1'])[0])
                self.visits.append(number)
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=builder(number))
            else:
                self.blocked.append(request.url)
                route.abort('blockedbyclient')

        # No fall-through or continue(): every request is either fulfilled from
        # the deterministic string above or blocked before reaching the network.
        context.route('**/*', serve)
        return context.new_page()

    def test_real_full_page_screenshots_and_confirmed_two_page_end(self):
        page = self.page_with_fixtures(search_fixture)
        observation = _collect_pages(page, 'US', 'keyword', 'speaker', '10001', 17)
        evidence, artifacts = prepare_artifacts(observation['evidence'], expected_pages=17)
        self.assertEqual(self.visits, [1, 2])
        self.assertEqual(evidence['verification']['passed_pages'], [1, 2])
        self.assertEqual(evidence['verification']['captured_pages'], [1, 2])
        self.assertEqual(evidence['verification']['missing_pages'], [])
        self.assertEqual(evidence['verification']['not_applicable_pages'], list(range(3, 18)))
        self.assertEqual(evidence['verification']['end_reason'], 'end_of_results')
        self.assertEqual(len(artifacts), 4)
        for record in evidence['pages']:
            self.assertEqual(record['actual_keyword'], 'speaker')
            self.assertEqual(record['actual_page'], record['page'])
            self.assertEqual(record['viewport'], {'width': 1440, 'height': 960})
            self.assertEqual(record['locale'], 'en-US')
            self.assertTrue(all(check['status'] == 'passed' for check in record['checks']))
        for artifact in artifacts:
            record = evidence['pages'][artifact['page'] - 1]
            self.assertEqual(hashlib.sha256(artifact['content']).hexdigest(), record[artifact['kind']]['sha256'])
            if artifact['kind'] == 'screenshot':
                width, height = jpeg_dimensions(artifact['content'])
                self.assertEqual(width, 1440)
                self.assertGreater(height, 960, 'full-page capture must include content below the viewport')
            else:
                rendered = gzip.decompress(artifact['content']).decode('utf-8')
                self.assertIn('Public fixture speaker', rendered)
                self.assertNotIn('fixture-private-', rendered)
                self.assertNotIn('<script', rendered)
                self.assertNotIn('<input', rendered)

    def test_visible_query_mismatch_keeps_same_visit_failure_evidence(self):
        page = self.page_with_fixtures(lambda number: search_fixture(number, keyword='camera'))
        with self.assertRaises(CollectionError) as caught:
            _collect_pages(page, 'US', 'keyword', 'speaker', '10001', 17)
        self.assertEqual(caught.exception.code, 'query_unverified')
        evidence, artifacts = prepare_artifacts(caught.exception.partial_evidence, expected_pages=17, failed=True)
        self.assertEqual(self.visits, [1])
        self.assertEqual(evidence['verification']['failed_pages'], [1])
        self.assertEqual(evidence['verification']['missing_pages'], list(range(2, 18)))
        self.assertEqual(evidence['pages'][0]['actual_keyword'], 'camera')
        self.assertEqual(evidence['pages'][0]['item_count'], None)
        self.assertEqual({item['kind'] for item in artifacts}, {'html', 'screenshot'})

    def test_captcha_is_recorded_without_clicking_or_submitting(self):
        challenge = ('<!doctype html><html><head><title>Robot Check</title></head><body>'
                     '<h1>Enter the characters you see</h1><form action="/errors/validateCaptcha">'
                     '<input id="captchacharacters"><button>Continue</button></form></body></html>')
        page = self.page_with_fixtures(lambda number: challenge)
        with self.assertRaises(CollectionError) as caught:
            _collect_pages(page, 'US', 'keyword', 'speaker', '10001', 17)
        self.assertEqual(caught.exception.code, 'challenge')
        evidence, artifacts = prepare_artifacts(caught.exception.partial_evidence, expected_pages=17, failed=True)
        self.assertEqual(self.visits, [1])
        self.assertFalse(any('validateCaptcha' in url for url in self.blocked),
                         'the fixture must not submit its validation form')
        self.assertEqual(evidence['verification']['captured_pages'], [1])
        self.assertEqual(evidence['verification']['passed_pages'], [])
        self.assertEqual(evidence['verification']['failed_pages'], [1])
        self.assertEqual({item['kind'] for item in artifacts}, {'html', 'screenshot'})


if __name__ == '__main__':
    unittest.main()
