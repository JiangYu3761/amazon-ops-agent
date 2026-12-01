"""Use this machine's verified system TLS for selected Chromium marketplace requests."""
import base64
from contextlib import contextmanager
import os
import ssl

import httpx
from playwright.sync_api import Error as BrowserError


ASSET_HOSTS = ("m.media-amazon.com", "images-na.ssl-images-amazon.com",
               "images-eu.ssl-images-amazon.com", "images-fe.ssl-images-amazon.com", "images.amazon.com")


def _forward(client, request):
    # Preserve the browser's own cookies and body. Using Request directly keeps
    # HTTPX's separate cookie jar from adding cookies to future browser requests.
    headers = {k: v for k, v in request["headers"].items()
               if k.lower() not in {"authorization", "proxy-authorization", "host", "connection",
                                    "content-length", "accept-encoding"}}
    headers["accept-encoding"] = "gzip, deflate"
    entries = request.get("postDataEntries", [])
    if entries and all("bytes" in item for item in entries):
        body = b"".join(base64.b64decode(item["bytes"]) for item in entries)
    elif "postData" in request:
        body = request["postData"].encode()
    elif request.get("hasPostData"):
        raise ValueError("Request body unavailable")
    else:
        body = None
    outgoing = httpx.Request(request["method"], request["url"], headers=headers, content=body)
    response = client.send(outgoing, follow_redirects=False)
    # Preserve all Set-Cookie lines separately. The browser applies normal
    # cookie scope, redirect methods and cross-origin rules to every response.
    fields = [{"name": k, "value": v} for k, v in response.headers.multi_items()
              if k not in {"content-encoding", "content-length", "transfer-encoding", "connection"}]
    return {"responseCode": response.status_code, "responseHeaders": fields,
            "body": base64.b64encode(response.content).decode("ascii")}


@contextmanager
def system_tls(page, host):
    """Ordinary installations keep Chromium networking. Enable per worker only."""
    failures = {}
    if os.getenv("COMPETITOR_SYSTEM_TLS", "").lower() != "true":
        yield failures
        return
    # This uses the operating system's CA store and the same machine's proxy
    # environment. Chromium handles all other domains via its normal network.
    with httpx.Client(verify=ssl.create_default_context(), trust_env=True, timeout=25) as client:
        session = page.context.new_cdp_session(page)
        frame_id = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]

        def forward(event):
            req_id = event["requestId"]
            request = event["request"]
            main_document = event.get("resourceType") == "Document" and event.get("frameId") == frame_id
            try:
                try:
                    reply = _forward(client, request)
                except (httpx.RequestError, ValueError) as exc:
                    if main_document:
                        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                            failures[request["url"]] = ("系统无法验证页面的 HTTPS 证书", False)
                        else:
                            failures[request["url"]] = ("系统网络连接失败或超时", True)
                    session.send("Fetch.failRequest", {"requestId": req_id, "errorReason": "Failed"})
                    return
                session.send("Fetch.fulfillRequest", {"requestId": req_id, **reply})
            except BrowserError:
                # A redirected navigation can cancel an image/script in flight.
                if main_document:
                    raise

        session.on("Fetch.requestPaused", forward)
        session.send("Fetch.enable", {"patterns": [{"urlPattern": f"https://{name}/*", "requestStage": "Request"}
                                                  for name in (host, *ASSET_HOSTS)]})
        try:
            yield failures
        finally:
            session.detach()
