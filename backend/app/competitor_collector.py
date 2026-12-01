"""Collect public, signed-out desktop observations at a verified delivery location."""
import re
import shutil
import unicodedata
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlencode, urlsplit

from lxml import etree, html
from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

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
                   if re.fullmatch(r"(?:a|s|puis)-[a-z0-9-]+", name, re.I)]
        if classes:
            elem.set("class", " ".join(classes))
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


def _collect_pages(page, marketplace, kind, value, postal_code, max_pages=3):
    host = MARKETS[marketplace]["domain"]
    base = f"https://{host}"
    accepted = False
    pages, results = [], []
    seen_pages = set()
    organic = sponsored = 0
    page_limit = max_pages if kind == "keyword" else 1
    try:
        for number in range(1, page_limit + 1):
            path = "/s?" + urlencode({"k": value, "page": number}) if kind == "keyword" else "/dp/" + value
            page_name = f"搜索第 {number} 页" if kind == "keyword" else "ASIN 商品页"
            stage = page_name + " · 打开目标页"
            status = None
            status = _open(page, base + path, host)
            stage = page_name + " · 读取配送地"
            label = page.locator(LOCATION).inner_text()
            if number == 1 and not _location_matches(label, postal_code, marketplace, False):
                stage = page_name + " · 设置配送邮编"
                accepted = _apply_postal(page, host, marketplace, postal_code)
                stage = page_name + " · 设置配送地后重载目标页"
                status = None
                status = _open(page, base + path, host)
                stage = page_name + " · 确认配送邮编"
                label = page.locator(LOCATION).inner_text()
            if not _location_matches(label, postal_code, marketplace, accepted):
                raise CollectionError("页面配送地与目标邮编不符或无法核实", "location_unverified")
            evidence = {"url": base + path, "delivery_location": label.strip(), "requested_postal_code": postal_code,
                        "http_status": status}
            if kind == "asin":
                stage = page_name + " · 加载商品标题"
                page.locator("#productTitle").wait_for()
                stage = page_name + " · 核实 ASIN 与商品字段"
                data, detail = _product(page.content(), value, marketplace)
                return {"data": data, "evidence": {"pages": [{**evidence, **detail}]}}
            stage = page_name + " · 核对搜索词与页码"
            params = parse_qs(urlsplit(page.url).query)
            if params.get("k") != [value] or params.get("page", ["1"]) != [str(number)]:
                raise CollectionError("搜索词或页码与请求不符", "page_mismatch")
            stage = page_name + " · 加载商品卡"
            page.locator('[data-component-type="s-search-result"], [data-component-type="s-search-no-results"], #noResultsTitle').first.wait_for(state="attached")
            stage = page_name + " · 解析商品卡与分页"
            rows, items, more, search_evidence = _search_page(page.content(), number, organic, sponsored, marketplace)
            page_asins = tuple(row["asin"] for row in rows)
            if page_asins in seen_pages:
                raise CollectionError("不同页码返回了同一组结果", "page_mismatch")
            seen_pages.add(page_asins)
            sponsored += sum(1 for row in rows if row["sponsored_rank"] is not None)
            organic += sum(1 for row in rows if row["organic_rank"] is not None)
            results.extend(rows)
            pages.append({**evidence, **search_evidence, "page": number, "items": items, "has_next": more})
            if more is False:
                break
    except (CollectionError, BrowserError) as exc:
        failure = exc if isinstance(exc, CollectionError) else _browser_failure(exc)
        status = failure.http_status or status
        prefix = f"{stage}（HTTP {status}）" if status else stage
        evidence = {"stage": stage, "http_status": status, "url": base + path, "requested_postal_code": postal_code,
                    "pages": pages, "results": results, "completed_pages": len(pages),
                    "failed_page": number, "requested_pages": page_limit}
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
        if failure.retry_after_at is not None:
            evidence["retry_after_at"] = failure.retry_after_at.isoformat()
        raise CollectionError(f"{prefix}：{failure}", failure.code, failure.retryable, evidence, status,
                              failure.retry_after_at) from exc
    return {"data": {"results": results, "pages": len(pages), "requested_pages": page_limit,
                     "end_reason": "end_of_results" if more is False else "depth_limit"}, "evidence": {"pages": pages}}
