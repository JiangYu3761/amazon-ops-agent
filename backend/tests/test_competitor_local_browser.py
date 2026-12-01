from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from app.competitor_collector import CollectionError
from app.competitor_local_browser import (
    ROOT_MARKER, check_local_location, collect_local, local_browser_context, verify_local_location,
)


class LocalBrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "dedicated"
        self.pw = Mock()
        self.launch = self.pw.chromium.launch_persistent_context
        self.launch.side_effect = lambda **opts: Mock()

    def open(self, market="US", initialize=False):
        return local_browser_context(self.pw, self.root, marketplace=market, initialize=initialize)

    def test_requires_setup_then_uses_distinct_persistent_market_directories(self):
        with self.assertRaises(CollectionError), self.open():
            pass
        self.assertFalse(self.root.exists())
        for market, init in (("US", True), ("CA", False), ("US", False)):
            with self.open(market, initialize=init) as context:
                opts = self.launch.call_args.kwargs
                self.assertEqual(opts["user_data_dir"], self.root / market)
                self.assertEqual(opts["locale"], {"US": "en-US", "CA": "en-CA"}[market])
                self.assertFalse(opts["headless"])
                self.assertTrue(opts["chromium_sandbox"])
                self.assertFalse(opts["ignore_https_errors"])
                self.assertEqual(opts["channel"], "chrome")
                self.assertNotIn("proxy", opts)
            context.close.assert_called_once()

    def test_nonempty_unmarked_root_and_foreign_subdirectories_are_not_adopted(self):
        self.root.mkdir()
        foreign = self.root / "personal-file"
        foreign.write_text("keep")
        with self.assertRaises(CollectionError), self.open(initialize=True):
            pass
        self.assertEqual(list(self.root.iterdir()), [foreign])
        foreign.unlink()
        with self.open(initialize=True):
            pass
        other = self.root / "UK"
        other.mkdir()
        (other / "Preferences").write_text("keep")
        with self.assertRaises(CollectionError), self.open("UK", True):
            pass
        self.assertEqual((other / "Preferences").read_text(), "keep")

    @unittest.skipIf(os.name == "nt", "creating symlinks needs Windows privilege")
    def test_symlinked_root_and_market_and_markers_are_rejected(self):
        target = Path(self.temp.name) / "outside"
        target.mkdir()
        self.root.symlink_to(target, target_is_directory=True)
        with self.assertRaises(CollectionError), self.open(initialize=True):
            pass
        self.assertEqual(list(target.iterdir()), [])
        self.root.unlink()
        self.root.mkdir()
        marker = self.root / ROOT_MARKER
        marker.symlink_to(target, target_is_directory=True)
        with self.assertRaises(CollectionError), self.open(initialize=True):
            pass
        marker.unlink()
        with self.open(initialize=True):
            pass
        (self.root / "CA").symlink_to(target, target_is_directory=True)
        with self.assertRaises(CollectionError), self.open("CA"):
            pass
        self.assertEqual(list(target.iterdir()), [])

    def test_one_process_per_market_without_conflicting_with_other_markets(self):
        with self.open(initialize=True) as first:
            with self.assertRaisesRegex(CollectionError, "使用"), self.open():
                pass
            first.close.assert_not_called()
            with self.open("DE"):
                pass
        with self.open():
            pass

    def test_detect_chromium_only_when_chrome_is_missing(self):
        self.launch.side_effect = [BrowserError("Chromium distribution 'chrome' is not found"), Mock()]
        with patch("app.competitor_local_browser.shutil.which", side_effect=lambda name: "/local/chromium" if name == "chromium" else None):
            with self.open(initialize=True):
                pass
            self.assertEqual(self.launch.call_args.kwargs["executable_path"], "/local/chromium")
        self.launch.reset_mock()
        self.launch.side_effect = BrowserError("profile appears to be in use")
        with self.assertRaises(CollectionError), self.open():
            pass
        self.launch.assert_called_once()

    def test_location_verification_is_read_only(self):
        page = Mock(url="https://www.amazon.ca/s?k=test")
        page.evaluate.return_value = None
        page.locator.return_value.inner_text.return_value = "Toronto M5X"
        with self.assertRaises(CollectionError):
            verify_local_location(page, "CA", "M5X 1A9")
        self.assertEqual(verify_local_location(page, "CA", "M5X 1A9", accepted=True), "Toronto M5X")
        page.goto.assert_not_called()
        page.evaluate.return_value = "页面要求人机验证"
        with self.assertRaises(CollectionError) as err:
            verify_local_location(page, "CA", "M5X 1A9", accepted=True)
        self.assertEqual(err.exception.code, "challenge")

    def test_check_confirms_only_matching_shortened_postcodes(self):
        for market, postal, label, after, accepted, submitted, expected in (
            ("UK", "EC2V 7HH", "London EC2V", "London EC2V", True, True, True),
            ("CA", "M5X 1A9", "Toronto M5X", "Toronto M5X", False, True, False),
            ("CA", "M5X 1A9", "Toronto M5X", "Toronto M5X 9Z9", True, True, False),
            ("CA", "M5X 1A9", "Toronto M5X 9Z9", "", True, False, False),
            ("CA", "M5X 1A9", "Toronto M5X 1A9", "", False, False, True),
        ):
            with self.subTest(label=label, accepted=accepted, after=after):
                domain = {"UK": "www.amazon.co.uk", "CA": "www.amazon.ca"}[market]
                url = f"https://{domain}/"
                page = Mock(url=url)
                page.evaluate.return_value = None
                page.locator.return_value.inner_text.side_effect = [label, after]
                with (patch("app.competitor_local_browser._apply_postal", return_value=accepted) as apply,
                      patch("app.competitor_local_browser._open") as opened):
                    if expected:
                        self.assertEqual(check_local_location(page, market, postal), after if submitted else label)
                    else:
                        with self.assertRaises(CollectionError) as failure:
                            check_local_location(page, market, postal)
                        self.assertEqual(failure.exception.code, "location_unverified")
                    if submitted:
                        apply.assert_called_once_with(page, domain, market, postal)
                        opened.assert_called_once_with(page, url, domain)
                    else:
                        apply.assert_not_called()
                        opened.assert_not_called()

    def test_missing_delivery_label_is_unverified(self):
        page = Mock(url="https://www.amazon.com/")
        page.evaluate.return_value = None
        page.locator.return_value.inner_text.side_effect = BrowserTimeout("location did not render")
        with self.assertRaises(CollectionError) as err:
            verify_local_location(page, "US", "10001")
        self.assertEqual(err.exception.code, "location_unverified")

    def test_local_collection_preserves_evidence_and_marks_failures(self):
        page = Mock()

        @contextmanager
        def managed(*args, **kwargs):
            yield Mock(pages=[page])

        with (patch("app.competitor_local_browser.sync_playwright"),
              patch("app.competitor_local_browser.local_browser_context", managed),
              patch("app.competitor_local_browser._collect_pages") as sample):
            sample.return_value = {"data": {"pages": 1}, "evidence": {"pages": []}}
            result = collect_local("US", "keyword", " bowls ", "10001", 1, profile_dir=self.root)
            sample.assert_called_once_with(page, "US", "keyword", "bowls", "10001", 1)
            self.assertEqual(result["evidence"]["collection_source"], "local_browser")

            sample.side_effect = CollectionError("站点要求验证", "challenge", partial_evidence={"failed_page": 2}, http_status=202)
            with self.assertRaises(CollectionError) as failed:
                collect_local("US", "keyword", "bowls", "10001", 17, profile_dir=self.root)
            err = failed.exception
            self.assertEqual((err.code, err.http_status, err.retryable), ("challenge", 202, False))
            self.assertEqual(err.partial_evidence, {"failed_page": 2, "reason_code": "challenge",
                                                    "collection_source": "local_browser"})

        with self.assertRaises(CollectionError) as invalid:
            collect_local("XX", "keyword", "x", "10001", 17, profile_dir=self.root)
        self.assertEqual(invalid.exception.partial_evidence["collection_source"], "local_browser")


if __name__ == "__main__":
    unittest.main()
