"""Operator exports retain missing pages and distinguish capture time from publication."""
import csv
from copy import deepcopy
from datetime import date, datetime
from io import StringIO


def with_artifact_links(run, product_id):
    result = deepcopy(run)
    evidence = result.get('evidence') or {}
    evidence.pop('_artifacts', None)
    base = f"/api/competitors/products/{product_id}/runs/{result['id']}"
    for page in evidence.get('pages', []):
        number = page.get('page')
        if type(number) is int and 1 <= number <= 17:
            for kind in ('screenshot', 'html'):
                if isinstance(page.get(kind), dict):
                    page[kind + '_url'] = f'{base}/pages/{number}/{kind}'
    if result.get('evidence') is not None:
        result['evidence'] = evidence
    result['export_url'] = base + '/export.csv'
    return result


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    value = str(value)
    # CSV quoting alone does not prevent Excel/Sheets formulas in source text.
    if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r', '\n')):
        return "'" + value
    return value


def observation_csv(run, *, base_url=''):
    evidence = run.get('evidence') or {}
    verification = evidence.get('verification') or {}
    data = run.get('data') or {}
    requested = verification.get('requested_pages') or data.get('requested_pages') or run.get('max_pages') or 1
    requested = requested if type(requested) is int and 1 <= requested <= 17 else 1
    results = data.get('results') if run.get('status') == 'success' else evidence.get('results')
    results = results if isinstance(results, list) else []
    if run.get('kind') == 'asin' and data:
        results = [{**data, 'page': 1}]
    page_map = {p.get('page'): p for p in evidence.get('pages', []) if isinstance(p, dict)}
    passed = verification.get('passed_pages', [])
    missing = set(verification.get('missing_pages', []))
    not_applicable = set(verification.get('not_applicable_pages', []))
    if verification.get('end_reason') == 'end_of_results' and passed:
        not_applicable.update(range(max(passed) + 1, requested + 1))
    headings = ('记录类型', '采集记录ID', '计划时间', '入库时间', '页面采集时间', '站点', '配送邮编',
                '搜索词或ASIN', '轮次状态', '自动检查状态', '结束原因', '目标页数', '通过页数', '页码',
                '页面状态', '页面状态说明', 'ASIN', '标题', '页内位置', '自然位', '广告位', '显示价格', '数值价格',
                '币种', '优惠', '评分', '评论数', '实际页面URL', '当次截图URL', '截图SHA256', '失败说明')
    stream = StringIO(newline='')
    stream.write('\ufeff')
    writer = csv.writer(stream, lineterminator='\r\n')
    writer.writerow(headings)
    for number in range(1, requested + 1):
        page = page_map.get(number, {})
        state = ('not_applicable' if number in not_applicable else 'missing' if number in missing
                 else page.get('status') or 'unverified')
        rows = [row for row in results if row.get('page') == number]
        state_label = {'passed': '自动检查通过', 'failed': '检查失败', 'missing': '未采集',
                       'not_applicable': '不适用：已确认结果末页', 'unverified': '尚无逐页验证'}.get(state, state)
        error = page.get('error') or run.get('error')
        if isinstance(error, dict):
            error = ' · '.join(str(error.get(key)) for key in ('stage', 'message', 'code') if error.get(key))
        for row in rows or [{}]:
            screenshot_url = page.get('screenshot_url', '')
            if screenshot_url and base_url:
                screenshot_url = base_url.rstrip('/') + screenshot_url
            values = ('product' if row else 'page_status', run['id'], run.get('scheduled_at'), run.get('observed_at'),
                      page.get('captured_at'), run.get('marketplace'), run.get('postal_code'), run.get('value'),
                      run.get('status'), verification.get('status', 'unverified'), verification.get('end_reason'),
                      requested, len(passed) if verification else '', number, state, state_label,
                      row.get('asin'), row.get('title'), row.get('position'), row.get('organic_rank'),
                      row.get('sponsored_rank'), row.get('display_price'), row.get('price'), row.get('currency'),
                      row.get('coupon'), row.get('rating'), row.get('review_count'),
                      page.get('actual_url', page.get('url')), screenshot_url,
                      (page.get('screenshot') or {}).get('sha256'), error)
            writer.writerow([_cell(value) for value in values])
    return stream.getvalue().encode('utf-8')
