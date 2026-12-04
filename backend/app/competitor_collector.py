"""Collect public, signed-out desktop observations at a verified delivery location."""
import re
import shutil
import unicodedata
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from lxml import etree, html
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from .competitor_evidence import (
    EvidenceCaptureError, capture_public_html, capture_screenshot, coverage, utc_now,
)
from .competitor_regions import MARKETS
from .competitor_tls import system_tls


class CollectionError(Exception):
    """A page cannot supply a comparable observation for this collection slot."""

    def __init__(self, message, code="parse_error", retryable=False, partial_evidence=None, http_status=None, retry_after_at=None):
        super().__init__(message)
        self.public_message = message
        self.code = code
        self.retryable = retryable
        self.partial_evidence = partial_evidence
        self.http_status = http_status
        self.retry_after_at = retry_after_at


LOCALES = {"US": "en-US", "CA": "en-CA", "UK": "en-GB", "DE": "de-DE", "JP": "ja-JP"}
ASIN = re.compile(r"^[A-Z0-9]{10}$")
LOCATION = "#glow-ingress-line2"
AD_LABELS = {"sponsored", "sponsored ad", "gesponsert", "anzeige", "スポンサー", "スポンサー広告", "commandité"}


def _plain(element):
    return " ".join(element.text_content().split())


def _first_text(node, *paths):
    for path in paths:
        for element in node.xpath(path):
            value = _plain(element)
            if value:
                return value
    return None


def _class(name):
    return f"contains(concat(' ', normalize-space(@class), ' '), ' {name} ')"


def _compact(value):
    return re.sub(r"[^A-Z0-9]", "", unicodedata.normalize("NFKC", value).upper())


def _contains_code(label, code):
    # Japan places the postal mark (〒) before the postcode. The UK and Canada
    # insert spaces between the two parts, and Japan uses a hyphen.
    pattern = r"[\s\-]*".join(re.escape(c) for c in _compact(code))
    return re.search(rf"(?<![A-Z0-9]){pattern}(?![A-Z0-9])", unicodedata.normalize("NFKC", label).upper()) is not None


def _location_matches(label, postal, market, accepted):
    if _contains_code(label, postal):
        return True
    # Both a validated full postcode from the address-change response and its
    # outward/sortation code in the delivery header are required for truncated labels.
    if accepted and market in {"CA", "UK"}:
        outward = _compact(postal)[:-3]
        return bool(re.search(rf"(?<![A-Z0-9]){outward}$", label.strip().upper()))
    return False


def _confirmed(response, origin, postal):
    path = urlsplit(response.url)
    if (path.netloc != origin or not path.path.rstrip("/").endswith("/address-change")
            or response.status != 200 or response.request.method != "POST"):
        return False
    try:
        payload = response.request.post_data_json
        submitted = payload["zipCode"]
        accepted = response.json().get("isValidAddress")
        return _compact(submitted) == _compact(postal) and accepted in (True, 1, "1")
    except (BrowserError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _page_gate(page):
    # A challenge can return a valid 200 document on the requested URL.
    # Inspect only the published page. There is no click or form submission.
    return page.evaluate("""() => {
        const visible = node => node.getClientRects().length > 0 && getComputedStyle(node).visibility !== 'hidden';
        const captchas = document.querySelectorAll('#captchacharacters, form[action*="validateCaptcha"], input[name="cvf_captcha_input"]');
        if ([...captchas].some(visible)) return '页面要求人机验证';
        if (document.querySelector('[data-component-type="s-search-result"], #noResultsTitle, #productTitle')) return null;
        const title = document.title.trim().toLowerCase();
        const text = (document.body?.innerText || '').slice(0, 5000).toLowerCase();
        if (/robot check|captcha|verify (that )?you are (a )?human|enter the characters you see/.test(title + ' ' + text))
            return '页面显示机器人验证提示';
        if (/access denied|request blocked|automated (?:access|requests).{0,40}(?:blocked|denied|not permitted)|zugriff verweigert/.test(title + ' ' + text))
            return '页面显示站点拒绝访问提示';
        const buttons = document.querySelectorAll('button, input[type="submit"], a[role="button"], .a-button-text');
        for (const button of buttons) {
            if (!visible(button)) continue;
            const label = (button.value || button.innerText || '').trim().toLowerCase();
            if (/^(continue shopping|weiter einkaufen|ショッピングを続ける|continuer vos achats)$/.test(label))
                return '页面显示 Continue shopping 验证提示';
        }
        return null;
    }""")


def _retry_after(value, now=None):
    """Parse Retry-After (an HTTP-date or non-negative seconds) as a UTC instant."""
    if not isinstance(value, str) or len(value) > 128:
        return None
    value = value.strip()
    now = now or datetime.now(timezone.utc)
    try:
        if re.fullmatch(r"[0-9]+", value):
            return now + timedelta(seconds=int(value))
        # HTTP permits its traditional GMT date and two legacy forms. Check
        # their shape before the more permissive e-mail date parser handles them.
        if not re.fullmatch(r"(?:[A-Za-z]{3}, [0-9]{2} [A-Za-z]{3} [0-9]{4}|[A-Za-z]+, [0-9]{2}-[A-Za-z]{3}-[0-9]{2})"
                            r" [0-9]{2}:[0-9]{2}:[0-9]{2} GMT|[A-Za-z]{3} [A-Za-z]{3} [ 0-9][0-9] "
                            r"[0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}", value):
            return None
        date = parsedate_to_datetime(value)
        return date.astimezone(timezone.utc) if date.tzinfo else date.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, TypeError):
        return None


def _check_http(page, response, message):
    status = response.status
    retry_at = _retry_after(response.headers.get("retry-after")) if status in (429, 503) else None
    # AWS WAF can serve its challenge with HTTP 202. Only its documented
    # action values identify a gate independently of the visible page.
    marker = response.headers.get("x-amzn-waf-action")
    action = marker.strip().lower() if isinstance(marker, str) else None
    if action in {"challenge", "captcha"}:
        raise CollectionError(f"站点要求 AWS WAF 验证（{action}）", "challenge",
                              http_status=status, retry_after_at=retry_at)
    if status < 400:
        return
    if status == 403:
        raise CollectionError("站点拒绝当前访问", "challenge", http_status=status)
    # A boilerplate developer contact in an HTML comment is also present on
    # Amazon's ordinary error page. Use the rendered gate or an explicit denial.
    gate = _page_gate(page)
    if gate:
        raise CollectionError(gate, "challenge", http_status=status, retry_after_at=retry_at)
    code, detail = {
        429: ("rate_limited", "站点限制请求频率"),
        503: ("service_unavailable", "站点服务暂时不可用"),
    }.get(status, ("http_error", message))
    raise CollectionError(detail, code, status == 429 or status >= 500,
                          http_status=status, retry_after_at=retry_at)


def _open(page, url, host):
    response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
    if response is None:
        raise CollectionError("页面请求无响应", "http_error", True)
    origin = urlsplit(page.url)
    if origin.scheme != "https" or origin.netloc.lower() not in {host, host + ":443"}:
        raise CollectionError("页面跳转至其他站点", "page_mismatch", http_status=response.status)
    _check_http(page, response, "页面请求失败")
    gate = _page_gate(page)
    if gate:
        raise CollectionError(gate, "challenge", http_status=response.status)
    return response.status


def _apply_postal(page, host, market, postal):
    page.locator("#nav-global-location-popover-link").click()
    page.locator("#GLUXZipUpdateInput, #GLUXZipUpdateInput_0").first.wait_for(state="visible")
    first = page.locator("#GLUXZipUpdateInput_0")
    if first.is_visible() and page.locator("#GLUXZipUpdateInput_1").is_visible():
        code = _compact(postal)
        split = 3 if market in {"JP", "CA"} else len(code) - 3
        first.fill(code[:split])
        page.locator("#GLUXZipUpdateInput_1").fill(code[split:])
    else:
        page.locator("#GLUXZipUpdateInput:visible, #GLUXZipUpdateInput_0:visible").first.fill(postal)

    def address_change(response):
        url = urlsplit(response.url)
        return url.netloc == host and url.path.rstrip("/").endswith("/address-change") and response.request.method == "POST"

    # The browser submits the ordinary location form. Some layouts display a
    # shortened postcode after submission, so retain the returned validation result.
    accepted = False
    try:
        with page.expect_response(address_change, timeout=12000) as update:
            page.locator("#GLUXZipUpdate input, #GLUXZipUpdate button, #GLUXZipUpdate:visible").last.click()
        response = update.value
        _check_http(page, response, "配送地表单提交失败")
        accepted = _confirmed(response, host, postal)
    except BrowserTimeout:
        # Layouts can use another form action. The target page must then show
        # the complete requested postcode before it can produce any observation.
        pass
    confirm = page.locator("#GLUXConfirmClose:visible, #GLUXConfirmClose-announce:visible, #GLUXConfirmClose input:visible")
    if confirm.count():
        confirm.first.click()
    return accepted


def _document(markup):
    try:
        return html.fromstring(markup)
    except (etree.ParserError, ValueError) as exc:
        raise CollectionError("页面内容无法解析") from exc


def _ad_card(card):
    if "AdHolder" in card.get("class", "").split():
        return True
    if card.xpath(".//*[@data-component-type='s-sponsored-label-marker' or @data-component-type='sp-sponsored-result'"
                  " or contains(@class, 's-sponsored-label') or contains(@class, 'puis-sponsored-label')]"):
        return True
    labels = card.xpath(".//@aria-label | .//span/text() | .//a/text()")
    if any(label.strip().casefold() in AD_LABELS for label in labels):
        return True
    return any(label.strip().casefold().startswith("sponsored ad -") for label in card.xpath(".//h2/@aria-label"))



def _image_url(value):
    """Only preserve public Amazon image assets, without query or fragment."""
    if not value:
        return None
    try:
        link = urlsplit(value)
    except ValueError:
        return None
    host = link.hostname or ""
    if (link.scheme == "https" and not link.username and not link.password
            and (host == "media-amazon.com" or host.endswith((".media-amazon.com", ".ssl-images-amazon.com"))
                 or host in {"images.amazon.com", "images-na.ssl-images-amazon.com"})
            and link.path.startswith(("/images/I/", "/images/P/", "/images/G/"))):
        return f"https://{host}{link.path}"
    return None


def _public_markup(element, market, asin=None):
    """Serialize a public results fragment with inert markup and canonical asset links."""
    root = deepcopy(element)
    for elem in root.xpath(".//script | .//style | .//noscript | .//iframe | .//form | .//input | .//button | "
                           ".//textarea | .//object | .//template | .//svg | .//*[@hidden or @aria-hidden='true' "
                           "and not(contains(@class,'a-price'))]"):
        elem.drop_tree()
    etree.strip_tags(root, etree.Comment)
    tags = {"div", "span", "p", "ul", "li", "ol", "section", "article", "a", "img", "h2", "h3",
            "h4", "em", "i", "strong", "b", "s", "small", "sup", "sub", "br"}
    for elem in root.iter():
        if elem.tag not in tags:
            elem.tag = "span"
        attrs = dict(elem.attrib)
        elem.attrib.clear()
        for key in ("aria-label", "alt"):
            if attrs.get(key):
                elem.set(key, attrs[key])
        classes = [name for name in attrs.get("class", "").split()
                   if name == "AdHolder" or re.fullmatch(r"(?:a|s|puis)-[a-z0-9-]+", name, re.I)]
        if classes:
            elem.set("class", " ".join(classes))
        if ASIN.fullmatch(attrs.get("data-asin", "")):
            elem.set("data-asin", attrs["data-asin"])
        if attrs.get("data-component-type") in {"s-search-result", "s-sponsored-label-marker", "sp-sponsored-result"}:
            elem.set("data-component-type", attrs["data-component-type"])
        if elem.tag == "img":
            url = _image_url(attrs.get("src")) or _image_url(attrs.get("data-src"))
            if url:
                elem.set("src", url)
        if elem.tag == "a" and attrs.get("href"):
            path = attrs["href"].split("?", 1)[0]
            match = re.search(r"/(dp|product-reviews)/([A-Z0-9]{10})(?:/|$)", path)
            if match and (not asin or match.group(2) == asin):
                elem.set("href", f"https://{MARKETS[market]['domain']}/{match.group(1)}/{match.group(2)}")
    if asin:
        root.set("data-asin", asin)
    return html.tostring(root, encoding="unicode", with_tail=False)


def _rating_value(text, market):
    if not text:
        return None
    source = unicodedata.normalize("NFKC", text)
    if market == "JP" and "うち" in source:
        source = source.split("うち", 1)[1]
    match = re.search(r"\d+(?:[.,]\d+)?", source)
    if match:
        value = float(match.group().replace(",", "."))
        return value if value <= 5 else None
    return None


def _exact_review_count(text):
    if not text:
        return None
    source = unicodedata.normalize("NFKC", text)
    if re.search(r"\d\s*(?:[kmb]\b|万|千|[+]\s*|tausend|mille)", source, re.I):
        return None
    number = re.search(r"(?<!\d)\d[\d.,\s]*", source)
    if number and re.fullmatch(r"(?:\d+|\d{1,3}(?:[.,\s]\d{3})+)", number.group().strip()):
        return int(re.sub(r"\D", "", number.group()))
    return None


def _card_fields(card, asin, market, language):
    price = _first_text(card, f".//*[{_class('a-price')} and not({_class('a-text-price')}) "
                        f"and not(@data-a-strike='true')]//*[{_class('a-offscreen')}]")
    currency = _currency(price, market)
    rating = _first_text(card, ".//i[contains(@class, 'a-icon-star')]//*[contains(@class, 'a-icon-alt')]")
    if not rating:
        for label in card.xpath(".//@aria-label | .//i[contains(@class,'a-icon-star')]/@title"):
            if re.search(r"out of 5 stars|von 5 Sternen|5つ星のうち|sur 5 étoiles", label, re.I):
                rating = label
                break
    reviews = _first_text(card, ".//*[@data-cy='reviews-block']//a[not(.//i)]//span[@aria-hidden='true']",
                          ".//a[contains(@href,'customerReviews') or contains(@href,'product-reviews')]"
                          "//span[not(descendant::i) and not(contains(@class,'a-icon-alt'))]")
    if not reviews:
        for label in card.xpath(".//a/@aria-label | .//span/@aria-label"):
            if re.search(r"\b(?:ratings?|reviews?|Bewertungen|évaluations)\b|件の評価", label, re.I) and not re.search(r"stars|Sternen|étoiles|星", label, re.I):
                reviews = label
                break
    coupon = _first_text(card, ".//*[contains(@class,'coupon') or contains(@data-component-type,'coupon')]")
    badges = []
    for node in card.xpath(".//*[contains(@class,'badge-text') or @data-component-type='s-status-badge-component']"):
        badge = _plain(node)
        if badge and badge not in badges:
            badges.append(badge)
    image = None
    for url in card.xpath(f".//img[{_class('s-image')}]/@src | .//img[{_class('s-image')}]/@data-src"):
        image = _image_url(url)
        if image:
            break
    delivery = _first_text(card, ".//*[@data-cy='delivery-recipe' or @data-cy='shipping-recipe' or @data-cy='delivery-block']",
                           ".//*[contains(@class,'delivery-recipe') or @data-component-type='s-delivery-message']")
    bought = None
    for label in card.xpath(".//span[not(*)]/text()"):
        if re.search(r"bought in (?:the )?past month|bought last month|letzten Monat gekauft|"
                     r"過去1か月で|過去1か月間に|achetés? (?:au cours du|le) mois", unicodedata.normalize("NFKC", label), re.I):
            bought = label.strip()
            break
    return {"url": f"https://{MARKETS[market]['domain']}/dp/{asin}", "image": image,
            "display_price": price, "currency": currency, "price": _price(price, market, language) if currency else None,
            "list_price_text": _first_text(card, f".//*[{_class('a-price')} and "
                                           f"({_class('a-text-price')} or @data-a-strike='true')]//*[{_class('a-offscreen')}]"),
            "rating": _rating_value(rating, market), "rating_text": rating,
            "review_count": _exact_review_count(reviews), "review_count_text": reviews,
            "coupon": coupon, "badges": badges, "delivery": delivery,
            "prime": True if card.xpath(".//*[contains(@class,'a-icon-prime') or @aria-label='Amazon Prime' or @aria-label='Prime']") else None,
            "bought_past_month": bought}


def _has_next(doc, page_number, distinct_products):
    selected = _first_text(doc, f"//*[{_class('s-pagination-selected')}]")
    if selected and selected != str(page_number):
        raise CollectionError("搜索页码与请求不符", "page_mismatch")
    next_page = doc.xpath(f"//*[{_class('s-pagination-next')}]")
    if next_page:
        link = next_page[0]
        disabled = link.get("aria-disabled", "").lower() == "true" or "s-pagination-disabled" in link.get("class", "").split()
        if disabled and not link.get("href") and (selected or page_number == 1):
            return False
        if link.tag == "a" and link.get("href") and not disabled:
            params = parse_qs(urlsplit(link.get("href")).query)
            if params.get("page") == [str(page_number + 1)] or (selected and not params.get("page")):
                return True
        raise CollectionError("搜索页的下一页状态无法核实", "page_mismatch")
    # No pager is common for an exact one-page result. Reject estimated or
    # truncated totals, which cannot establish that this is the final page.
    summary = _first_text(doc, "//*[@data-component-type='s-result-info-bar']")
    if summary and page_number == 1:
        patterns = (r"(?<![\d.,])\b(\d+) results?\b", r"(?<![\d.,])\b(\d+) Ergebnis(?:se|sen)?\b", r"(?<![\d.,])(\d+)\s*件")
        estimated = re.search(r"over|more than|about|über|mehr als|以上|約", summary, re.I)
        if not estimated:
            for pattern in patterns:
                match = re.search(pattern, summary, re.I)
                if match and int(match.group(1)) == distinct_products:
                    return False
    # The selected page is verified, but its end is unknown. Continue probing
    # up to the configured depth. Only an explicit end may shorten a run.
    if selected:
        return None
    raise CollectionError("无法核实搜索页码或结果末页", "page_mismatch")


def _search_page(markup, page_number, organic, sponsored, market="US"):
    doc = _document(markup)
    language = doc.xpath('string(/html/@lang)')
    cards = doc.xpath("//*[@data-component-type='s-search-result']")
    page_evidence = {
        "result_summary": _first_text(doc, "//*[@data-component-type='s-result-info-bar']"),
        "pagination_text": _first_text(doc, f"//*[{_class('s-pagination-strip')}]"),
        "other_result_blocks": [],
    }
    # Carousels, brand placements and other visible search modules have a
    # different unit of display from ordinary ranked product cards.
    extras = doc.xpath(f"//*[{_class('s-main-slot')}]/*[not(@data-component-type='s-search-result') "
                       "and not(.//*[@data-component-type='s-search-result'])]")
    for block in extras:
        if block.tag in {"div", "section", "article"} and _first_text(block, "."):
            block_html = _public_markup(block, market)
            if _plain(_document(block_html)):
                page_evidence["other_result_blocks"].append(block_html)
    results = []
    items = []
    for index, card in enumerate(cards, 1):
        asin = card.get("data-asin", "").strip().upper()
        title = _first_text(card, ".//h2")
        if not title:
            labels = card.xpath(".//h2/@aria-label")
            title = labels[0].strip() if labels else None
        if not ASIN.fullmatch(asin) or not title:
            raise CollectionError(f"搜索第 {page_number} 页存在无法识别的商品卡片")
        is_ad = _ad_card(card)
        if is_ad:
            sponsored += 1
        else:
            organic += 1
        results.append({"asin": asin, "title": title, "page": page_number, "position": index,
                        "organic_rank": None if is_ad else organic,
                        "sponsored_rank": sponsored if is_ad else None, **_card_fields(card, asin, market, language)})
        items.append({"position": index, "asin": asin, "title": title, "sponsored": is_ad,
                      "card_html": _public_markup(card, market, asin)})

    if not cards:
        empty = doc.xpath("//*[@data-component-type='s-search-no-results' or @id='noResultsTitle']")
        if page_number == 1 and empty:
            return results, items, False, page_evidence
        raise CollectionError(f"搜索第 {page_number} 页没有可验证的结果")

    more = _has_next(doc, page_number, len({row["asin"] for row in results}))
    return results, items, more, page_evidence


def _currency(value, market):
    if not value:
        return None
    label = unicodedata.normalize("NFKC", value).upper()
    for marker, code in (("USD", "USD"), ("US$", "USD"), ("CAD", "CAD"), ("CA$", "CAD"),
                         ("CDN$", "CAD"), ("GBP", "GBP"), ("£", "GBP"), ("EUR", "EUR"),
                         ("€", "EUR"), ("JPY", "JPY"), ("￥", "JPY"), ("¥", "JPY"), ("円", "JPY")):
        if marker in label:
            return code
    if "$" in label and market in {"US", "CA"}:
        return MARKETS[market]["currency"]
    return None


def _price(value, market, language=""):
    if not value:
        return None
    # Reject ranges, unrecognised grouping and mixed decimal conventions.
    numbers = re.findall(r"\d[\d.,]*", unicodedata.normalize("NFKC", value))
    if len(numbers) != 1:
        return None
    number = numbers[0]
    if market == "DE":
        # Amazon.de can render en-GB prices. Accept that locale's explicit
        # two-decimal amounts only when the captured document declares English.
        if (language.lower().split("-")[0] == "en"
                and re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)\.\d{2}", number)):
            return number.replace(",", "")
        pattern = r"(?:\d+|\d{1,3}(?:\.\d{3})+)(?:,\d{2})?"
        return number.replace(".", "").replace(",", ".") if re.fullmatch(pattern, number) else None
    pattern = r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{2})?"
    return number.replace(",", "") if re.fullmatch(pattern, number) else None


def _product(markup, requested, market):
    doc = _document(markup)
    title = _first_text(doc, "//*[@id='productTitle']")
    ids = doc.xpath("//input[@id='ASIN']/@value") or doc.xpath("//meta[@name='ASIN']/@content")
    if not ids:
        urls = doc.xpath("//link[@rel='canonical']/@href")
        if urls:
            ids = re.findall(r"/(?:dp|product)/([A-Z0-9]{10})(?:/|$)", urlsplit(urls[0]).path)
    if not title or requested not in {value.upper() for value in ids if value}:
        raise CollectionError("商品标题或选中的 ASIN 与监控对象无法核对", "page_mismatch")

    price_text = _first_text(doc, f"//*[@id='corePriceDisplay_desktop_feature_div' or @id='corePrice_feature_div']"
                             f"//*[{_class('a-price')} and not({_class('a-text-price')}) "
                             f"and not(@data-a-strike='true')]//*[{_class('a-offscreen')}]",
                             "//*[@id='priceblock_ourprice' or @id='priceblock_dealprice']")
    source_rating = _first_text(doc, "//*[@id='acrPopover']//*[contains(@class,'a-icon-alt')]")
    if not source_rating:
        ratings = doc.xpath("//*[@id='acrPopover']/@title")
        source_rating = ratings[0] if ratings else ""
    rating = re.search(r"(\d(?:[.,]\d+)?)", source_rating)
    if market == "JP" and "うち" in source_rating:
        rating = re.search(r"うち\s*(\d(?:[.,]\d+)?)", source_rating)
    reviews = _first_text(doc, "//*[@id='acrCustomerReviewText']") or ""
    count = re.search(r"\d[\d\s.,]*", reviews)
    bullets = [_plain(n) for n in doc.xpath("//*[@id='feature-bullets']//li") if _plain(n)]
    images = doc.xpath("//*[@id='landingImage' or @id='imgBlkFront']/@src")
    bsr = _first_text(doc, "//*[@id='SalesRank']", "//*[@id='detailBullets_feature_div' or @id='detailBulletsWrapper_feature_div']//li"
                      "[.//span[contains(@class,'a-text-bold')][contains(.,'Best Sellers Rank') or contains(.,'Bestseller-Rang') or contains(.,'売れ筋ランキング')]]",
                      "//tr[th[contains(.,'Best Sellers Rank') or contains(.,'Bestseller-Rang') or contains(.,'売れ筋ランキング')]]/td")
    currency = _currency(price_text, market)
    data = {"asin": requested, "title": title, "price": _price(price_text, market, doc.xpath('string(/html/@lang)')) if currency else None,
            "currency": currency,
            "coupon": _first_text(doc, "//*[starts-with(@id,'couponText')]",
                                  "//*[starts-with(@id,'couponBadge')]/parent::*"),
            "availability": _first_text(doc, "//*[@id='availability']"),
            "delivery": _first_text(doc, "//*[@id='mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_LARGE']",
                                    "//*[@id='deliveryBlockMessage']"),
            "seller": _first_text(doc, "//*[@id='sellerProfileTriggerId']", "//*[@tabular-attribute-name='Sold by']//*[contains(@class,'tabular-buybox-text')]"),
            "rating": float(rating.group(1).replace(",", ".")) if rating else None,
            "review_count": int(re.sub(r"\D", "", count.group())) if count else None,
            "bsr": bsr, "image": images[0] if images and images[0].startswith("https://") else None,
            "bullets": bullets or None}
    return data, {"fields": {k: v for k, v in data.items() if v is not None},
                  "display_price": price_text, "rating_text": source_rating}


def _validated_value(marketplace, kind, value, postal_code, max_pages):
    if marketplace not in MARKETS or kind not in {"keyword", "asin"}:
        raise CollectionError("不支持的市场或采集类型", "invalid_target")
    if type(max_pages) is not int or not 1 <= max_pages <= 17:
        raise CollectionError("搜索深度须为 1 至 17 页", "invalid_target")
    value = (value or "").strip()
    if not value or not postal_code or (kind == "asin" and not ASIN.fullmatch(value)):
        raise CollectionError("无效的监控对象或邮编", "invalid_target")
    return value


def collect(marketplace, kind, value, postal_code, max_pages=3):
    """Return one complete observation or raise CollectionError without partial rankings."""
    value = _validated_value(marketplace, kind, value, postal_code, max_pages)
    try:
        with sync_playwright() as playwright:
            with playwright.chromium.launch(executable_path=shutil.which("chromium"), headless=True) as browser:
                context = browser.new_context(locale=LOCALES[marketplace], viewport={"width": 1440, "height": 960})
                page = context.new_page()
                page.set_default_timeout(10000)
                with system_tls(page, MARKETS[marketplace]["domain"]) as failures:
                    try:
                        return _collect_pages(page, marketplace, kind, value, postal_code, max_pages)
                    except (CollectionError, BrowserError) as exc:
                        if failures and (isinstance(exc, BrowserError) or exc.code == "browser_error"):
                            message, retryable = next(reversed(failures.values()))
                            evidence = getattr(exc, "partial_evidence", None)
                            stage = (evidence or {}).get("stage")
                            raise CollectionError(f"{stage}：{message}" if stage else message, "browser_error",
                                                  retryable, evidence, getattr(exc, "http_status", None),
                                                  getattr(exc, "retry_after_at", None)) from exc
                        raise
    except BrowserError as exc:
        raise _browser_failure(exc) from exc


def _browser_failure(exc):
    if isinstance(exc, BrowserTimeout):
        return CollectionError("页面加载或交互超时", "browser_error", True)
    diagnostic = str(exc)
    if "ERR_CERT_" in diagnostic:
        return CollectionError("浏览器无法验证页面的 HTTPS 证书", "browser_error")
    if any(code in diagnostic for code in ("ERR_CONNECTION", "ERR_TIMED_OUT", "ERR_NAME_NOT_RESOLVED", "ERR_NETWORK_CHANGED")):
        return CollectionError("站点网络连接失败", "browser_error", True)
    return CollectionError("浏览器未能打开或核实完整页面，请检查浏览器、网络与站点页面状态", "browser_error")


def _record_check(record, code, label, status, detail):
    entry = {"code": code, "label": label, "status": status, "detail": detail}
    for index, existing in enumerate(record["checks"]):
        if existing["code"] == code:
            record["checks"][index] = entry
            return
    record["checks"].append(entry)


def _page_record(number, url, postal, kind):
    checks = [("http_response", "页面响应"), ("page_origin", "目标站点"),
              ("delivery_location", "配送邮编")]
    checks += ([("query_url", "搜索链接"), ("query_visible", "页面显示的搜索词"),
                ("query_correction", "搜索词纠正"), ("result_cards", "商品卡片"),
                ("page_number", "页码与分页"), ("unique_results", "重复页面")]
               if kind == "keyword" else [("product_identity", "商品 ASIN")])
    checks += [("screenshot", "完整页面截图"), ("public_html", "清理后的公开页面 HTML"),
               ("capture_stability", "同次页面取证一致性")]
    return {"page": number, "url": url, "requested_url": url, "actual_url": None,
            "actual_keyword": None, "actual_page": None, "location_label": None,
            "delivery_location": None, "requested_postal_code": postal,
            "http_status": None, "status": "failed", "captured_at": utc_now(),
            "item_count": None, "organic_count": None, "sponsored_count": None,
            "checks": [{"code": code, "label": label, "status": "unknown", "detail": "尚未完成此项核验"}
                       for code, label in checks]}


def _observed_url(page):
    """Keep observed page identity, never authentication query strings or fragments."""
    value = page.url
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        # Search identity and filters are useful evidence. Tracking/session
        # parameters on redirects are not part of the public observation.
        params = parse_qs(parsed.query)
        public = {key: values for key, values in params.items()
                  if key in {"k", "page", "language", "s", "rh", "i", "node", "field-keywords"}}
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path,
                           urlencode(public, doseq=True), ""))
    except ValueError:
        return None


def _visible_context(page):
    """Read only visible public query, pager and delivery labels from this visit."""
    context = page.evaluate("""() => {
        const visible = node => node && node.getClientRects().length > 0 &&
            getComputedStyle(node).visibility !== 'hidden' && getComputedStyle(node).display !== 'none';
        const compact = value => (value || '').replace(/\\s+/g, ' ').trim();
        const input = [...document.querySelectorAll('#twotabsearchtextbox, input[name="field-keywords"], input[name="k"]')]
            .find(node => node.type !== 'hidden' && visible(node));
        const label = document.querySelector('#glow-ingress-line2');
        const selected = [...document.querySelectorAll('.s-pagination-selected')].find(visible);
        const summary = [...document.querySelectorAll('[data-component-type="s-result-info-bar"]')].find(visible);
        const search = document.querySelector('#search');
        const correction = [];
        const markers = document.querySelectorAll('[data-component-type*="spell"], .s-spell-correction, #s-spell-correction, #s-suggestion');
        for (const node of markers) if (visible(node)) {
            const text = compact(node.innerText);
            if (text) correction.push(text.slice(0, 500));
        }
        if (search) for (const node of search.querySelectorAll('span, a')) {
            if (node.children.length || !visible(node) || node.closest('[data-component-type="s-search-result"]')) continue;
            const text = compact(node.innerText);
            if (/^(showing results for|search instead for|did you mean|ergebnisse f[üu]r|stattdessen suchen nach|もしかして|次の検索結果を表示|r[ée]sultats pour|rechercher plut[ôo]t)/i.test(text))
                correction.push(text.slice(0, 500));
        }
        return {keyword: input ? compact(input.value) : null,
                location_label: visible(label) ? compact(label.innerText) : null,
                selected_page: selected ? compact(selected.innerText) : null,
                result_summary: summary ? compact(summary.innerText) : null,
                corrections: [...new Set(correction)],
                locale: document.documentElement.lang || navigator.language,
                viewport_width: window.innerWidth, viewport_height: window.innerHeight};
    }""")
    if not isinstance(context, dict):
        return {"keyword": None, "location_label": None, "selected_page": None,
                "result_summary": None, "corrections": None, "locale": None,
                "viewport_width": None, "viewport_height": None}
    return {key: context.get(key) if isinstance(context.get(key), str) else None
            for key in ("keyword", "location_label", "selected_page", "result_summary", "locale")} | {
                "corrections": context.get("corrections") if isinstance(context.get("corrections"), list) else None,
                **{key: context.get(key) if type(context.get(key)) is int and context[key] > 0 else None
                   for key in ("viewport_width", "viewport_height")}}


def _normalized_query(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").split()).casefold()


def _displayed_keyword(context):
    summary = context.get("result_summary") or ""
    # Amazon's result-count bar normally quotes the effective search term.
    # A different value is evidence of an automatic correction even if the
    # original input value has not changed.
    quoted = re.findall(r'["“「]([^"”」]+)["”」]', summary)
    return quoted[-1].strip() if quoted else None


def _apply_context(record, context, page, kind):
    record["actual_url"] = _observed_url(page)
    record["location_label"] = context.get("location_label")
    record["delivery_location"] = record["location_label"]
    record["locale"] = context.get("locale")
    width, height = context.get("viewport_width"), context.get("viewport_height")
    record["viewport"] = {"width": width, "height": height} if width and height else None
    if kind == "keyword":
        record["visible_keyword"] = context.get("keyword")
        record["displayed_keyword"] = _displayed_keyword(context)
        record["actual_keyword"] = record["displayed_keyword"] or record["visible_keyword"]
        selected = context.get("selected_page")
        if selected and selected.isdecimal():
            record["actual_page"] = int(selected)
        else:
            params = parse_qs(urlsplit(record["actual_url"] or "").query)
            number = params.get("page", ["1"])[0]
            record["actual_page"] = int(number) if number.isdecimal() and params.get("k") else None
    elif record["actual_url"]:
        record["actual_page"] = 1


def _verify_query(record, context, value, number, host):
    parsed = urlsplit(record["actual_url"] or "")
    params = parse_qs(parsed.query)
    url_matches = (parsed.scheme == "https" and parsed.netloc.lower() in {host, host + ":443"}
                   and parsed.path.rstrip("/") == "/s" and params.get("k") == [value]
                   and params.get("page", ["1"]) == [str(number)])
    _record_check(record, "query_url", "搜索链接", "passed" if url_matches else "failed",
                  "链接中的搜索词与页码匹配" if url_matches else "实际链接中的搜索词、页码或路径与请求不符")
    if not url_matches:
        raise CollectionError("搜索词或页码与请求不符", "page_mismatch")
    keyword = context.get("keyword")
    matches = bool(keyword) and _normalized_query(keyword) == _normalized_query(value)
    _record_check(record, "query_visible", "页面显示的搜索词",
                  "passed" if matches else ("failed" if keyword else "unknown"),
                  f"页面搜索框显示：{keyword}" if keyword else "没有读取到可见搜索框的搜索词，不能仅凭链接确认")
    if not matches:
        raise CollectionError("页面可见搜索词与请求不符或无法核实", "query_unverified")
    displayed = record.get("displayed_keyword")
    corrections = context.get("corrections")
    corrected = bool(corrections) or bool(displayed and _normalized_query(displayed) != _normalized_query(value))
    _record_check(record, "query_correction", "搜索词纠正",
                  "failed" if corrected else ("unknown" if corrections is None else "passed"),
                  ("页面出现搜索词纠正或建议，需人工核对有效搜索词" if corrected else
                   "无法核实页面搜索词纠正状态" if corrections is None else "未发现搜索词被改写的提示"))
    if corrected or corrections is None:
        raise CollectionError("页面搜索词被纠正或无法核实有效搜索词", "query_unverified")


def _public_page_fragments(markup, marketplace, kind):
    """Exclude navigation, account details, forms, scripts and browser state."""
    doc = _document(markup)
    if kind == "keyword":
        nodes = doc.xpath(f"//*[{_class('s-main-slot')}] | //*[@data-component-type='s-search-result' "
                          "or @data-component-type='s-result-info-bar' or @data-component-type='s-search-no-results' "
                          f"or @id='noResultsTitle'] | //*[{_class('s-pagination-strip')}]")
    else:
        public_ids = {"productTitle", "corePriceDisplay_desktop_feature_div", "corePrice_feature_div",
                      "priceblock_ourprice", "priceblock_dealprice", "feature-bullets", "availability",
                      "acrPopover", "acrCustomerReviewText", "SalesRank", "detailBullets_feature_div",
                      "detailBulletsWrapper_feature_div", "landingImage", "imgBlkFront", "sellerProfileTriggerId",
                      "mir-layout-DELIVERY_BLOCK-slot-PRIMARY_DELIVERY_MESSAGE_LARGE", "deliveryBlockMessage"}
        nodes = doc.xpath("//*[@id]")
        nodes = [node for node in nodes if node.get("id") in public_ids or node.get("id", "").startswith(("couponText", "couponBadge"))]
    selected = set(nodes)
    return [_public_markup(node, marketplace) for node in nodes
            if not any(parent in selected for parent in node.iterancestors())]


def _capture_page(record, page, marketplace, kind, artifacts, markup=None, fragments=None, context=None):
    """Capture exactly this visit; a failed capture never triggers navigation or retry."""
    errors = []
    record["captured_at"] = utc_now()
    try:
        metadata, artifact = capture_screenshot(page, record["page"])
        record["screenshot"] = metadata
        record["captured_at"] = metadata["captured_at"]
        artifacts.append(artifact)
        _record_check(record, "screenshot", "完整页面截图", "passed", "已保存本次页面的完整 JPEG 截图")
    except (BrowserError, EvidenceCaptureError) as exc:
        detail = str(exc) if isinstance(exc, EvidenceCaptureError) else "浏览器未能生成完整页面截图"
        errors.append(detail)
        _record_check(record, "screenshot", "完整页面截图", "failed", detail)
    html_read = True
    if fragments is None:
        try:
            markup = markup if isinstance(markup, str) else page.content()
            if not isinstance(markup, str):
                raise CollectionError("没有读取到当前页面 HTML")
            fragments = _public_page_fragments(markup, marketplace, kind)
        except (BrowserError, CollectionError):
            fragments = []
            html_read = False
    if context is not None and record.get("screenshot"):
        try:
            after_markup = page.content()
            after_context = _visible_context(page)
            stable = (isinstance(after_markup, str) and _observed_url(page) == record.get("actual_url")
                      and after_context == context
                      and _public_page_fragments(after_markup, marketplace, kind) == fragments)
            _record_check(record, "capture_stability", "同次页面取证一致性", "passed" if stable else "failed",
                          "截图前后的公开商品、搜索词、配送地和页面链接一致" if stable else
                          "截图过程中页面内容或身份发生变化，不能作为已验证结果")
            if not stable:
                errors.append("截图过程中页面内容或身份发生变化")
        except (BrowserError, CollectionError):
            errors.append("无法核对截图前后的页面内容是否一致")
            _record_check(record, "capture_stability", "同次页面取证一致性", "failed", errors[-1])
    try:
        public_metadata = {key: record.get(key) for key in (
            "page", "requested_url", "actual_url", "actual_keyword", "actual_page", "location_label",
            "requested_postal_code", "http_status", "captured_at", "item_count", "organic_count",
            "sponsored_count", "viewport", "locale", "screenshot", "error")}
        public_metadata["checks"] = [dict(check) for check in record["checks"] if check["code"] != "public_html"]
        public_metadata["html_verification_note"] = "HTML 文件自身的保存结果和哈希由该次采集记录核验，本文件不包含自身校验项。"
        public_metadata["html_scope"] = "cleaned_public_results_not_original_source"
        metadata, artifact = capture_public_html(record["page"], public_metadata, fragments)
        record["html"] = metadata
        record["html_scope"] = public_metadata["html_scope"]
        artifacts.append(artifact)
        if html_read:
            _record_check(record, "public_html", "清理后的公开页面 HTML", "passed", "已保存清理后的公开页面片段及核验信息")
        else:
            errors.append("页面 HTML 无法读取，HTML 附件仅包含失败核验信息")
            _record_check(record, "public_html", "清理后的公开页面 HTML", "failed", errors[-1])
    except EvidenceCaptureError as exc:
        errors.append(str(exc))
        _record_check(record, "public_html", "清理后的公开页面 HTML", "failed", str(exc))
    return errors


def _collect_pages(page, marketplace, kind, value, postal_code, max_pages=3):
    host = MARKETS[marketplace]["domain"]
    base = f"https://{host}"
    accepted = False
    pages, results, artifacts = [], [], []
    seen_pages = set()
    organic = sponsored = 0
    page_limit = max_pages if kind == "keyword" else 1
    try:
        for number in range(1, page_limit + 1):
            path = "/s?" + urlencode({"k": value, "page": number}) if kind == "keyword" else "/dp/" + value
            page_name = f"搜索第 {number} 页" if kind == "keyword" else "ASIN 商品页"
            stage = page_name + " · 打开目标页"
            record = _page_record(number, base + path, postal_code, kind)
            markup = context = fragments = None
            capture_attempted = False
            status = None
            status = _open(page, base + path, host)
            record["http_status"] = status
            record["actual_url"] = _observed_url(page)
            if type(status) is not int or not 200 <= status < 400:
                _record_check(record, "http_response", "页面响应", "unknown", "无法核实本次页面响应状态")
                raise CollectionError("无法核实本次页面响应状态", "http_error")
            _record_check(record, "http_response", "页面响应", "passed", f"页面已响应（HTTP {status}）")
            _record_check(record, "page_origin", "目标站点", "passed", f"页面来自 {host}")
            stage = page_name + " · 读取配送地"
            label = page.locator(LOCATION).inner_text()
            record["location_label"] = record["delivery_location"] = label.strip()
            if number == 1 and not _location_matches(label, postal_code, marketplace, False):
                stage = page_name + " · 设置配送邮编"
                accepted = _apply_postal(page, host, marketplace, postal_code)
                stage = page_name + " · 设置配送地后重载目标页"
                status = None
                status = _open(page, base + path, host)
                record["http_status"] = status
                record["actual_url"] = _observed_url(page)
                if type(status) is not int or not 200 <= status < 400:
                    _record_check(record, "http_response", "页面响应", "unknown", "无法核实重载页面的响应状态")
                    raise CollectionError("无法核实重载页面的响应状态", "http_error")
                _record_check(record, "http_response", "页面响应", "passed", f"页面已响应（HTTP {status}）")
                stage = page_name + " · 确认配送邮编"
                label = page.locator(LOCATION).inner_text()
                record["location_label"] = record["delivery_location"] = label.strip()
            if not _location_matches(label, postal_code, marketplace, accepted):
                _record_check(record, "delivery_location", "配送邮编", "failed", f"页面配送地：{label.strip()}")
                raise CollectionError("页面配送地与目标邮编不符或无法核实", "location_unverified")
            if kind == "asin":
                stage = page_name + " · 加载商品标题"
                page.locator("#productTitle").wait_for()
                stage = page_name + " · 核实 ASIN 与商品字段"
            else:
                stage = page_name + " · 加载商品卡"
                page.locator('[data-component-type="s-search-result"], [data-component-type="s-search-no-results"], #noResultsTitle').first.wait_for(state="attached")
            context = _visible_context(page)
            _apply_context(record, context, page, kind)
            actual_origin = urlsplit(record["actual_url"] or "")
            if actual_origin.scheme != "https" or actual_origin.netloc.lower() not in {host, host + ":443"}:
                _record_check(record, "page_origin", "目标站点", "failed", "页面加载后跳转至其他站点")
                raise CollectionError("页面跳转至其他站点", "page_mismatch")
            visible_label = context.get("location_label")
            if not visible_label or not _location_matches(visible_label, postal_code, marketplace, accepted):
                _record_check(record, "delivery_location", "配送邮编", "failed" if visible_label else "unknown",
                              "可见配送地与目标邮编不符" if visible_label else "无法读取可见配送地")
                raise CollectionError("页面可见配送地与目标邮编不符或无法核实", "location_unverified")
            _record_check(record, "delivery_location", "配送邮编", "passed", f"已核实可见配送地：{visible_label}")
            markup = page.content()
            if kind == "asin":
                data, detail = _product(markup, value, marketplace)
                record.update(detail, item_count=1, organic_count=0, sponsored_count=0)
                _record_check(record, "product_identity", "商品 ASIN", "passed", f"页面选中的 ASIN 为 {value}")
            else:
                stage = page_name + " · 核对搜索词与页码"
                _verify_query(record, context, value, number, host)
                stage = page_name + " · 解析商品卡与分页"
                rows, items, more, search_evidence = _search_page(markup, number, organic, sponsored, marketplace)
                record.update(search_evidence, items=items, has_next=more, item_count=len(rows),
                              organic_count=sum(row["organic_rank"] is not None for row in rows),
                              sponsored_count=sum(row["sponsored_rank"] is not None for row in rows))
                _record_check(record, "result_cards", "商品卡片", "passed", f"已识别 {len(rows)} 张商品卡片；广告和自然位分别计数")
                _record_check(record, "page_number", "页码与分页", "passed",
                              f"已核实第 {number} 页" + ("，页面明确显示结果末页" if more is False else
                                                   "，存在下一页" if more else "，末页状态未知，继续至请求深度"))
                # Sponsored cards may change on every visit. Reject duplicate
                # natural sequences even when a different ad masks the repeat.
                page_asins = tuple(row["asin"] for row in rows if row["organic_rank"] is not None)
                page_asins = page_asins or tuple(row["asin"] for row in rows)
                if page_asins in seen_pages:
                    _record_check(record, "unique_results", "重复页面", "failed", "不同页码返回了相同的自然商品序列")
                    raise CollectionError("不同页码返回了同一组结果", "page_mismatch")
                seen_pages.add(page_asins)
                _record_check(record, "unique_results", "重复页面", "passed", "本页商品序列未与已访问页重复")
            fragments = _public_page_fragments(markup, marketplace, kind)
            stage = page_name + " · 保存并核验同次页面证据"
            capture_attempted = True
            errors = _capture_page(record, page, marketplace, kind, artifacts, markup, fragments, context)
            if errors:
                raise CollectionError("；".join(errors), "evidence_failed")
            if any(check["status"] != "passed" for check in record["checks"]):
                raise CollectionError("页面存在未通过的核验项目", "verification_failed")
            record["status"] = "passed"
            pages.append(record)
            if kind == "asin":
                return {"data": data, "evidence": {"pages": pages,
                        "verification": coverage(pages, 1, "depth_limit"), "_artifacts": artifacts}}
            sponsored += record["sponsored_count"]
            organic += record["organic_count"]
            results.extend(rows)
            if more is False:
                break
    except (CollectionError, BrowserError) as exc:
        failure = exc if isinstance(exc, CollectionError) else _browser_failure(exc)
        status = failure.http_status or status
        prefix = f"{stage}（HTTP {status}）" if status else stage
        record["status"] = "failed"
        record["http_status"] = status
        record["actual_url"] = _observed_url(page)
        if context is None:
            try:
                context = _visible_context(page)
                _apply_context(record, context, page, kind)
            except BrowserError:
                pass
        evidence = {"stage": stage, "http_status": status, "url": base + path, "requested_postal_code": postal_code,
                    "pages": pages, "results": results, "completed_pages": sum(item["status"] == "passed" for item in pages),
                    "failed_page": number, "requested_pages": page_limit, "_artifacts": artifacts}
        if status == 200:
            # Only presence/counts are stored. Late rendering can reveal an
            # interstitial after the response's initial DOM was inspected.
            try:
                evidence["elements"] = page.evaluate("""() => ({
                    search_cards: document.querySelectorAll('[data-component-type="s-search-result"]').length,
                    product_title_present: !!document.querySelector('#productTitle'),
                    delivery_label_present: !!document.querySelector('#glow-ingress-line2'),
                    delivery_control_present: !!document.querySelector('#nav-global-location-popover-link')
                })""")
                if isinstance(exc, BrowserTimeout):
                    gate = _page_gate(page)
                    if gate:
                        failure = CollectionError(gate, "challenge")
            except BrowserError:
                pass
        evidence["reason_code"] = failure.code
        record["error"] = {"code": failure.code, "message": failure.public_message, "stage": stage}
        _record_check(record, "collection", "采集结果", "failed", failure.public_message)
        if not capture_attempted:
            _capture_page(record, page, marketplace, kind, artifacts, markup, fragments)
        pages.append(record)
        evidence["verification"] = coverage(pages, page_limit, "failed")
        if failure.retry_after_at is not None:
            evidence["retry_after_at"] = failure.retry_after_at.isoformat()
        raise CollectionError(f"{prefix}：{failure}", failure.code, failure.retryable, evidence, status,
                              failure.retry_after_at) from exc
    end_reason = "end_of_results" if more is False else "depth_limit"
    return {"data": {"results": results, "pages": len(pages), "requested_pages": page_limit,
                     "end_reason": end_reason}, "evidence": {"pages": pages,
                     "verification": coverage(pages, page_limit, end_reason), "_artifacts": artifacts}}
