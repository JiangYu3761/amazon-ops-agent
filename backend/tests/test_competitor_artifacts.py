"""Evidence publication invariants and spreadsheet exports, using synthetic bytes only."""
import csv
import gzip
import hashlib
import unittest
from copy import deepcopy
from io import StringIO
from uuid import uuid4

from app.competitor_artifacts import ArtifactValidationError, invalid_evidence, prepare_artifacts
from app.competitor_exports import observation_csv, with_artifact_links


def sample_evidence(depth=3, *, fail_at=None, end_at=None):
    stop = fail_at or end_at or depth
    pages, artifacts, results = [], [], []
    for number in range(1, stop + 1):
        passed = number != fail_at
        page = dict(page=number, status='passed' if passed else 'failed',
                    captured_at=f'2026-12-05T00:00:{number:02d}+00:00',
                    actual_url=f'https://www.amazon.com/s?k=fixture&page={number}',
                    has_next=False if number == end_at else True,
                    checks=[dict(code='page_identity', status='passed' if passed else 'failed')])
        if not passed:
            page['error'] = 'Synthetic page failure'
        for kind, mime, content in [('screenshot', 'image/jpeg', b'\xff\xd8fixture\xff\xd9'),
                                     ('html', 'application/gzip', gzip.compress(b'<article>fixture</article>', mtime=0))]:
            digest = hashlib.sha256(content).hexdigest()
            artifacts.append(dict(page=number, kind=kind, mime_type=mime, sha256=digest, content=content))
            page[kind] = dict(mime_type=mime, sha256=digest, size_bytes=len(content))
        pages.append(page)
        if passed:
            results.append(dict(page=number, asin='B012345678', title='Fixture', position=1,
                                organic_rank=number, sponsored_rank=None))
    return dict(pages=pages, _artifacts=artifacts, results=results, completed_pages=len(results),
        verification=dict(status='failed' if fail_at else 'passed', requested_pages=depth,
            captured_pages=list(range(1, stop + 1)), passed_pages=[p['page'] for p in pages if p['status'] == 'passed'],
            failed_pages=[fail_at] if fail_at else [], missing_pages=list(range(stop + 1, depth + 1)) if fail_at else [],
            end_reason='failed' if fail_at else 'end_of_results' if end_at else 'depth_limit'))


class ArtifactPublicationTests(unittest.TestCase):
    def test_passed_pages_require_bytes_matching_their_manifest_without_mutating_source(self):
        source = sample_evidence()
        clean, artifacts = prepare_artifacts(source, expected_pages=3)
        self.assertNotIn('_artifacts', clean)
        self.assertIn('_artifacts', source)
        self.assertEqual(len(artifacts), 6)
        source['_artifacts'][0]['content'] = b'tampered'
        with self.assertRaises(ArtifactValidationError):
            prepare_artifacts(source, expected_pages=3)

    def test_missing_and_duplicate_attachment_never_publish_success(self):
        for mutation in ('missing', 'duplicate', 'metadata'):
            source = sample_evidence()
            if mutation == 'missing':
                source['_artifacts'].pop()
            elif mutation == 'duplicate':
                source['_artifacts'].append(source['_artifacts'][0])
            else:
                source['pages'][0]['screenshot']['size_bytes'] += 1
            with self.subTest(mutation=mutation), self.assertRaises(ArtifactValidationError):
                prepare_artifacts(source, expected_pages=3)

    def test_partial_run_and_proven_early_last_page_have_different_acceptance(self):
        partial = sample_evidence(fail_at=2)
        clean, artifacts = prepare_artifacts(partial, expected_pages=3, failed=True)
        self.assertEqual(clean['verification']['missing_pages'], [3])
        self.assertEqual(len(artifacts), 4)
        with self.assertRaises(ArtifactValidationError):
            prepare_artifacts(partial, expected_pages=3)
        end = sample_evidence(end_at=1)
        prepare_artifacts(end, expected_pages=3)
        end['pages'][0]['has_next'] = None
        with self.assertRaises(ArtifactValidationError):
            prepare_artifacts(end, expected_pages=3)

    def test_bad_types_become_evidence_errors_and_a_publishable_failed_manifest(self):
        sources = []
        for path, value in [('pages', {}), ('kind', []), ('page', []), ('checks', ['bad']), ('requested_pages', 17)]:
            source = sample_evidence()
            if path == 'pages':
                source['pages'] = value
            elif path == 'kind':
                source['_artifacts'][0]['kind'] = value
            elif path == 'requested_pages':
                source['verification'][path] = value
            else:
                source['pages'][0][path] = value
            sources.append(source)
        for source in sources:
            with self.subTest(source=source), self.assertRaises(ArtifactValidationError):
                prepare_artifacts(source, expected_pages=3)
            failed = invalid_evidence(source, '证据无效', expected_pages=3)
            clean, artifacts = prepare_artifacts(failed, expected_pages=3, failed=True)
            self.assertEqual(clean['verification']['passed_pages'], [])
            self.assertEqual(clean['completed_pages'], 0)
            self.assertEqual(artifacts, [])

    def test_legacy_records_remain_readable_without_becoming_verified(self):
        source = {'pages': [{'url': 'https://www.amazon.com/s?k=old'}]}
        clean, artifacts = prepare_artifacts(source, expected_pages=3)
        self.assertNotIn('verification', clean)
        self.assertEqual(artifacts, [])


class ObservationExportTests(unittest.TestCase):
    def run_record(self, source):
        return dict(id=uuid4(), status='failed', marketplace='US', postal_code='10001',
                    kind='keyword', value='=IMPORTXML("test")', max_pages=3,
                    scheduled_at='2026-12-05T00:00:00+00:00', observed_at='2026-12-05T00:03:00+00:00',
                    data=None, evidence={k: deepcopy(v) for k, v in source.items() if k != '_artifacts'})

    def test_export_keeps_failed_missing_pages_duplicate_placements_and_capture_timestamps(self):
        source = sample_evidence(fail_at=2)
        source['results'].append({**source['results'][0], 'organic_rank': None, 'sponsored_rank': 1,
                                  'title': '\t=HYPERLINK("x")'})
        run = with_artifact_links(self.run_record(source), uuid4())
        output = observation_csv(run, base_url='https://workbench.example')
        rows = list(csv.DictReader(StringIO(output.decode('utf-8-sig'))))
        self.assertEqual([r['页面状态'] for r in rows], ['passed', 'passed', 'failed', 'missing'])
        self.assertEqual(rows[0]['轮次状态'], 'failed')
        self.assertEqual(rows[0]['页面采集时间'], '2026-12-05T00:00:01+00:00')
        self.assertNotEqual(rows[0]['页面采集时间'], rows[0]['入库时间'])
        self.assertTrue(rows[0]['搜索词或ASIN'].startswith("'="))
        self.assertTrue(rows[1]['标题'].startswith("'\t="))
        self.assertEqual((rows[0]['自然位'], rows[1]['广告位']), ('1', '1'))
        self.assertTrue(rows[0]['当次截图URL'].startswith('https://workbench.example/api/competitors/'))
        self.assertEqual(rows[-1]['ASIN'], '')

    def test_early_end_and_legacy_exports_do_not_invent_verified_or_missing_pages(self):
        run = self.run_record(sample_evidence(end_at=1))
        run['status'] = 'success'
        run['data'] = {'results': run['evidence']['results']}
        rows = list(csv.DictReader(StringIO(observation_csv(run).decode('utf-8-sig'))))
        self.assertEqual([r['页面状态'] for r in rows], ['passed', 'not_applicable', 'not_applicable'])
        run['evidence'] = {}
        rows = list(csv.DictReader(StringIO(observation_csv(run).decode('utf-8-sig'))))
        self.assertTrue(all(r['自动检查状态'] == 'unverified' for r in rows))

    def test_links_bind_to_the_product_run_and_page_without_exposing_capture_bytes(self):
        product = uuid4()
        raw = self.run_record(sample_evidence())
        raw['evidence']['_artifacts'] = [b'private bytes']
        linked = with_artifact_links(raw, product)
        self.assertNotIn('_artifacts', linked['evidence'])
        self.assertEqual(linked['evidence']['pages'][1]['screenshot_url'],
                         f"/api/competitors/products/{product}/runs/{raw['id']}/pages/2/screenshot")
        self.assertIn('_artifacts', raw['evidence'])
