import base64
import os
import ssl
import unittest
from unittest.mock import Mock, patch

import httpx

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

    def test_unavailable_response_forwards_retry_after_and_original_body(self):
        body = b"<title>Sorry! Something went wrong!</title>"
        transport = httpx.MockTransport(
            lambda request: httpx.Response(503, headers={"Retry-After": "1200"}, content=body)
        )
        request = {"url": "https://www.amazon.com/s?k=test", "method": "GET", "headers": {}}
        with httpx.Client(transport=transport) as client:
            reply = _forward(client, request)
        self.assertEqual(reply["responseCode"], 503)
        self.assertIn({"name": "retry-after", "value": "1200"}, reply["responseHeaders"])
        self.assertEqual(base64.b64decode(reply["body"]), body)


if __name__ == "__main__":
    unittest.main()
