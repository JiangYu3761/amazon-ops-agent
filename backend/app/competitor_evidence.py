"""Bounded, in-memory evidence for one public browser observation.

The HTML artifact is deliberately a cleaned public-results document. It is not
the unfiltered source of the page and never includes browser storage or headers.
"""
import gzip
import hashlib
import json
from datetime import datetime, timezone
from html import escape


MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
MAX_HTML_BYTES = 2 * 1024 * 1024


class EvidenceCaptureError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _artifact(number, kind, content, mime_type, limit):
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise EvidenceCaptureError("取证未返回有效文件内容", f"{kind}_invalid")
    content = bytes(content)
    if len(content) > limit:
        label = "完整页面截图" if kind == "screenshot" else "清理后的页面 HTML"
        raise EvidenceCaptureError(f"{label}超过 {limit // (1024 * 1024)} MiB 限制，未截断或保存", f"{kind}_oversized")
    digest = hashlib.sha256(content).hexdigest()
    metadata = {"sha256": digest, "size_bytes": len(content), "mime_type": mime_type}
    payload = {"page": number, "kind": kind, "mime_type": mime_type,
               "sha256": digest, "content": content}
    return metadata, payload


def capture_screenshot(page, number):
    """Capture the entire current page once, without navigating or cropping."""
    captured_at = utc_now()
    content = page.screenshot(type="jpeg", full_page=True, quality=70, scale="css",
                              animations="disabled", caret="hide", timeout=15000)
    if not isinstance(content, (bytes, bytearray)) or not content.startswith(b"\xff\xd8") or not content.endswith(b"\xff\xd9"):
        raise EvidenceCaptureError("完整页面截图未返回 JPEG 文件", "screenshot_invalid")
    metadata, payload = _artifact(number, "screenshot", content, "image/jpeg", MAX_SCREENSHOT_BYTES)
    metadata["captured_at"] = captured_at
    return metadata, payload


def capture_public_html(number, metadata, public_fragments):
    """Package only caller-sanitized public fragments and escaped check metadata."""
    visible_metadata = escape(json.dumps(metadata, ensure_ascii=False, indent=2))
    markup = ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
              "<title>HOMA 公开页面采集证据</title></head><body>"
              "<h1>公开页面采集证据</h1><p>这是经清理的公开搜索结果或商品信息片段，"
              "附带本次采集核验信息；不是未清理的整页源码。</p>"
              f"<pre>{visible_metadata}</pre><main>{''.join(public_fragments)}</main>"
              "</body></html>").encode("utf-8")
    compressed = gzip.compress(markup, mtime=0)
    return _artifact(number, "html", compressed, "application/gzip", MAX_HTML_BYTES)


def coverage(pages, requested_pages, end_reason):
    """Keep observed failures separate from unvisited and confirmed-out-of-range pages."""
    attempted = {item["page"] for item in pages}
    remaining = [number for number in range(1, requested_pages + 1) if number not in attempted]
    passed = [item["page"] for item in pages if item["status"] == "passed"]
    failed = [item["page"] for item in pages if item["status"] == "failed"]
    return {
        "status": "passed" if not failed and end_reason != "failed" else "failed",
        "requested_pages": requested_pages,
        "captured_pages": [item["page"] for item in pages if item.get("screenshot")],
        "passed_pages": passed,
        "failed_pages": failed,
        "missing_pages": remaining if end_reason != "end_of_results" else [],
        "not_applicable_pages": remaining if end_reason == "end_of_results" else [],
        "end_reason": end_reason,
    }
