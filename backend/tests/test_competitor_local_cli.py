"""Workstation entry points with a temporary user directory and simulated browser/DB."""
from contextlib import nullcontext, redirect_stdout, redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, patch
import threading

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/competitor_local_browser.py'


@unittest.skipUnless(SCRIPT.is_file(), 'requires the workstation source checkout')
class LocalBrowserCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('workstation_cli', SCRIPT)
        cls.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.cli)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        data_dir = patch.object(self.cli, 'data_dir', return_value=self.directory)
        data_dir.start()
        self.addCleanup(data_dir.stop)

    def call_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = self.cli.main(list(args))
        return status, out.getvalue(), err.getvalue()

    def saved(self, market='US'):
        config = dict(market=market, profile_dir=str(self.directory / 'profiles'), browser_path=None)
        self.cli.write_json(self.cli.settings_path(market), config)
        return config

    def test_setup_and_independent_location_check_without_database(self):
        from app.competitor_collector import CollectionError

        page = Mock()
        context = Mock(pages=[page])
        with patch.dict(os.environ), patch('playwright.sync_api.sync_playwright', return_value=nullcontext(Mock())), \
                patch('app.competitor_local_browser.local_browser_context', side_effect=lambda *a, **kw: nullcontext(context)) as browser, \
                patch('app.competitor_collector._open') as navigate, patch('builtins.input', return_value=''), \
                patch('app.competitor_local_browser.check_local_location', return_value='New York 10001') as verify:
            os.environ.pop('DATABASE_URL', None)
            self.assertEqual(self.call_cli('setup', '--market', 'us')[0], 0)
            self.assertTrue(browser.call_args.kwargs['initialize'])
            self.assertEqual(self.cli.configured_markets(None), ['US'])
            verify.assert_not_called()
            self.assertEqual(self.call_cli('check', '--market', 'US')[0], 0)
            navigate.assert_called_with(page, 'https://www.amazon.com/', 'www.amazon.com')
            verify.assert_called_once_with(page, 'US', '10001')
            self.assertFalse(browser.call_args.kwargs['initialize'])
            verify.side_effect = CollectionError('邮编不符', 'location_unverified')
            self.assertEqual(self.call_cli('check', '--market', 'US')[0], 1)
            self.assertEqual(list(self.directory.rglob('*.json')), [self.cli.settings_path('US')])

    def test_sample_success_and_verified_partial_or_first_page_failure(self):
        from app.competitor_collector import CollectionError

        self.saved()
        data = dict(results=[{'asin': 'B000TEST01'}], pages=1, end_reason='end_of_results')
        partial = dict(completed_pages=1, failed_page=2, results=data['results'], pages=[{'page': 1}])
        for result, expected in [({'data': data, 'evidence': {'pages': [{'page': 1}]}}, 0),
                                 (CollectionError('第 2 页被拒绝', 'challenge', partial_evidence=partial), 1),
                                 (CollectionError('无法核验配送地', 'location_unverified'), 1)]:
            with self.subTest(outcome=expected), patch('app.competitor_local_browser.collect_local') as collector:
                if isinstance(result, Exception):
                    collector.side_effect = result
                else:
                    collector.return_value = result
                old_files = set(self.directory.rglob('samples/*.json'))
                code, out, err = self.call_cli('sample', '--market', 'US', '--keyword', ' Indoor   Camera ')
                self.assertEqual(code, expected, err)
                collector.assert_called_once_with('US', 'keyword', 'Indoor Camera', '10001', 2,
                                                  profile_dir=str(self.directory / 'profiles'), executable_path=None)
                path, = set(self.directory.rglob('samples/*.json')) - old_files
                proof = json.loads(path.read_text('utf-8'))
                self.assertEqual(proof['collection_source'], 'local_browser')
                if expected == 0:
                    self.assertEqual(proof['data'], data)
                    self.assertIn('1/2', out)
                else:
                    self.assertEqual(proof['evidence']['reason_code'], result.code)
                    self.assertIsNone(proof['data'])
                    if result.partial_evidence:
                        self.assertEqual(proof['evidence']['failed_page'], 2)
                        self.assertEqual(proof['evidence']['results'], data['results'])
                    else:
                        self.assertEqual(proof['evidence']['completed_pages'], 0)

    def test_candidate_profile_symlink_is_preserved_for_collector_validation(self):
        target = self.directory / 'external-profile'
        target.mkdir()
        alias = self.directory / 'link'
        try:
            alias.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest('directory symlinks unavailable on this host')
        self.assertEqual(Path(self.cli.checked_profile(alias)), alias)
        with self.assertRaises(self.cli.CommandError):
            self.cli.checked_profile(SCRIPT.parent)

    def test_run_guards_missing_database_and_closes_pool_after_worker_stops(self):
        db = ModuleType('app.db')
        db.pool = Mock()
        conn = Mock()
        db.connection = Mock(return_value=nullcontext(conn))
        self.saved('US')
        self.saved('JP')
        with patch.dict(os.environ), patch.dict(sys.modules, {'app.db': db}), \
                patch('app.competitor_worker.CompetitorWorker') as worker_type:
            os.environ.pop('DATABASE_URL', None)
            self.assertEqual(self.call_cli('run', '--market', 'US')[0], 1)
            worker_type.assert_not_called()
            os.environ['DATABASE_URL'] = 'postgresql://invalid.example.invalid/fixture'
            stopping = threading.Event()
            stopping.set()
            with patch.object(self.cli.threading, 'Event', return_value=stopping):
                self.assertEqual(self.call_cli('run', '--market', 'JP')[0], 0)
            db.pool.wait.assert_called_once()
            self.assertEqual(worker_type.call_args.kwargs['source'], 'local_browser')
            self.assertEqual(worker_type.call_args.kwargs['marketplaces'], ('JP',))
            worker_type.return_value.start.assert_called_once()
            worker_type.return_value.stop.assert_called_once_with(wait=True)
            db.pool.close.assert_called_once()
            db.pool.wait.side_effect = RuntimeError('sample-secret')
            code, _, err = self.call_cli('run')
            self.assertEqual(code, 1)
            self.assertNotIn('sample-secret', err)
            self.assertEqual(db.pool.close.call_count, 2)
