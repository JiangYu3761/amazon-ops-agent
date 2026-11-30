import base64
import os
import ssl
import unittest
from unittest.mock import Mock, patch

import httpx

from app.competitor_collector import CollectionError, _open
from app.competitor_tls import _forward, system_tls


class SystemTlsTests(unittest.TestCase):
    def test_proxy_uses_browser_cookies_and_leaves_redirect_to_browser(self):
        def handler(request):
            self.assertEqual(request.headers["cookie"], "zip=10001")
            self.assertNotIn("proxy-authorization", request.headers)
            self.assertNotIn("authorization", request.headers)
            self.assertEqual(request.content, b"zip=10001")
            return httpx.Response(303, headers=[
                ("location", "/done"),
                ("set-cookie", "zip=10001; Secure; HttpOnly"),
                ("set-cookie", "market=US; Secure"),
            ])

        request = {"url": "https://www.amazon.com/address-change", "method": "POST",
                   "headers": {"Cookie": "zip=10001", "Proxy-Authorization": "never-forward",
                               "Authorization": "never-forward"},
                   "postDataEntries": [{"bytes": base64.b64encode(b"zip=10001").decode()}]}
        with httpx.Client(transport=httpx.MockTransport(handler), cookies={"unrelated": "not-forwarded"}) as client:
            reply = _forward(client, request)
        self.assertEqual(reply["responseCode"], 303)
        self.assertEqual([h["value"] for h in reply["responseHeaders"] if h["name"] == "set-cookie"],
                         ["zip=10001; Secure; HttpOnly", "market=US; Secure"])

    def test_default_uses_ordinary_chromium(self):
        page = Mock()
        with patch.dict(os.environ, COMPETITOR_SYSTEM_TLS="false"), system_tls(page, "www.amazon.com") as failures:
            self.assertEqual(failures, {})
        page.context.new_cdp_session.assert_not_called()

    def test_only_selected_hosts_use_verified_system_tls(self):
        page = Mock()
        session = page.context.new_cdp_session.return_value
        session.send.side_effect = [{"frameTree": {"frame": {"id": "one"}}}, None]
        with (patch.dict(os.environ, COMPETITOR_SYSTEM_TLS="true"), patch("app.competitor_tls.httpx.Client") as client,
              system_tls(page, "www.amazon.com")):
            options = client.call_args.kwargs
            self.assertTrue(options["trust_env"])
            self.assertTrue(options["verify"].check_hostname)
            self.assertEqual(options["verify"].verify_mode, ssl.CERT_REQUIRED)
            patterns = session.send.call_args.args[1]["patterns"]
            self.assertTrue(any(x["urlPattern"] == "https://www.amazon.com/*" for x in patterns))
            self.assertFalse(any(x["urlPattern"].startswith(("https://*", "http:")) for x in patterns))
        session.detach.assert_called_once()

    def test_denial_in_http_body_is_not_retried(self):
        page = Mock()
        response = page.goto.return_value
        response.status = 503
        response.body.return_value = b"<!-- To discuss automated access to Amazon data please contact support. --><html>Sorry</html>"
        with self.assertRaises(CollectionError) as caught:
            _open(page, "https://www.amazon.com/s?k=test", "www.amazon.com")
        self.assertEqual(caught.exception.code, "challenge")
        self.assertFalse(caught.exception.retryable)
        page.goto.assert_called_once()


if __name__ == "__main__":
    unittest.main()
