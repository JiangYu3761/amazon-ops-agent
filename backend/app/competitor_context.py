"""Bound the Agent's competitor evidence to the current product and page."""
import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

FIELDS = {
    'price': '售价', 'coupon': '优惠券', 'coupon_observed': '本轮首次观察到优惠券', 'delivery': '配送承诺',
    'availability': '可售状态', 'seller': '购物车卖家', 'rating': '评分', 'review_count': '评价数',
    'bsr': '分类 BSR', 'image': '主图', 'title': '标题', 'bullets': '五点描述',
    'organic_first_page': '首页自然位', 'sponsored_first_page': '首页广告位', 'watched_rank': '已关注商品排名',
}
REVIEW_STATES = {'open': '待处理', 'following': '跟进中', 'closed': '已复核'}
MARKET_NAMES = {'US': '美国', 'CA': '加拿大', 'UK': '英国', 'DE': '德国', 'JP': '日本'}
LABELS = {'watch': '关注', 'own': '自家商品', 'competitor': '重点竞品'}


def _matches(row, target_id, search):
    if target_id and str(row.get('target_id', row.get('id'))) != str(target_id):
        return False
    if not search:
        return True
    values = [row.get(key) for key in ('value', 'marketplace', 'postal_code', 'label', 'field')]
    values.extend((MARKET_NAMES.get(row.get('marketplace')), FIELDS.get(row.get('field')),
                   LABELS.get(row.get('label')), row.get('review', {}).get('note')))
    values.extend(json.dumps(row[key], ensure_ascii=False, separators=(',', ':'))
                  for key in ('before', 'after') if key in row)
    return any(search in str(value).casefold() for value in values if value is not None)


def _decreased(change):
    try:
        return Decimal(str(change['after'])) < Decimal(str(change['before']))
    except (InvalidOperation, ValueError):
        return False


def first_page_matches(changes):
    """Join dated observations only within a marketplace and postal code."""
    offers = {}
    for row in changes:
        if row['kind'] != 'asin':
            continue
        if row['field'] == 'coupon_observed' or (row['field'] == 'price' and _decreased(row)):
            key = (row['marketplace'], row['postal_code'], row['value'])
            offers.setdefault(key, []).append(row)

    matches = []
    for rank in changes:
        if rank['field'] != 'organic_first_page':
            continue
        for asin in rank['after']:
            candidates = offers.get((rank['marketplace'], rank['postal_code'], asin), ())
            offer = max((row for row in candidates if row['observed_at'] <= rank['observed_at']),
                        key=lambda row: row['observed_at'], default=None)
            if offer:
                matches.append(dict(asin=asin, keyword=rank['value'], marketplace=rank['marketplace'],
                                    postal_code=rank['postal_code'], offer_change_id=offer['id'],
                                    rank_change_id=rank['id']))
    return matches


def monitor_context(conn, product_id, filters):
    from .competitor_api import dashboard_data, trend_data
    tab = filters.get('monitor_tab', 'review')
    if tab not in ('review', 'targets', 'runs'):
        raise ValueError('无效的竞品监控视图')
    days = int(filters.get('monitor_days') or 7)
    offset = int(filters.get('monitor_offset') or 0)
    if not 1 <= days <= 3650 or not 0 <= offset <= 2147483647:
        raise ValueError('无效的竞品监控时段或页码')
    target = UUID(str(filters['monitor_target'])) if filters.get('monitor_target') else None
    review_state = filters.get('monitor_review_state', 'all') if tab == 'review' else 'all'
    if review_state not in ('all', 'open', 'following', 'closed', 'due'):
        raise ValueError('无效的跟进状态')
    dashboard = dashboard_data(conn, product_id, days, target, offset, review_state=review_state)
    search = str(filters.get('search') or '').strip().casefold()
    key = {'review': 'changes', 'targets': 'targets', 'runs': 'runs'}[tab]
    rows = [r for r in dashboard[key] if _matches(r, None if key == 'targets' else target, search)]
    result = dict(tab=tab, days=days, offset=offset, page_size=dashboard['page_size'],
                  search=search, review_state=review_state, worker=dashboard['worker'])
    if key in ('changes', 'runs'):
        result['total_before_text_search'] = dashboard['total_' + key]
    # Page rows include observation IDs for opening evidence inside the workbench.
    result[key] = rows[:100]
    if tab == 'runs' and target and days in (7, 30, 90):
        selected = next((t for t in dashboard['targets'] if t['id'] == target), None)
        asin = filters.get('monitor_asin')
        if selected and (selected['kind'] == 'asin' or asin):
            trend = trend_data(conn, product_id, target, days, asin)
            result['trend'] = {**trend, 'points': trend['points'][-30:], 'total_points': len(trend['points'])}
    if tab == 'review':
        result['offer_then_organic_entry_on_this_page'] = first_page_matches(result['changes'])
    return result


def local_monitor_summary(monitor):
    labels = {'targets': '监控项', 'changes': '变化', 'runs': '采集记录'}
    key = {'review': 'changes', 'targets': 'targets', 'runs': 'runs'}[monitor['tab']]
    rows = monitor[key]
    prefix = f"近 {monitor['days']} 天" if key != 'targets' else '当前监控清单'
    lines = [f"{prefix}，本页筛选范围内有 {len(rows)} 条{labels[key]}。"]
    if key == 'changes' and rows:
        for row in rows[:3]:
            stamp = row['observed_at']
            stamp = stamp.isoformat() if isinstance(stamp, (datetime, date)) else str(stamp)
            field = FIELDS.get(row['field'], row['field'])
            review = REVIEW_STATES.get(row['review']['status'], row['review']['status'])
            detail = f"由 {row['before']} 变为 {row['after']}" if row['field'] in ('price', 'rating', 'review_count') else '有变化'
            if row['field'] == 'price' and row.get('currency'):
                detail += f" {row['currency']}"
            lines.append(f"• {stamp[:10]} {row['marketplace']} {row['postal_code']} · {row['value']} · {field}{detail}（{review}）")
        for row in monitor['offer_then_organic_entry_on_this_page'][:3]:
            lines.append(f"• {row['marketplace']} {row['postal_code']} 的 {row['asin']} 出现降价或优惠券首次可见记录，"
                         f"随后观测到它进入「{row['keyword']}」自然首页。可在变化记录中核对两次观测。")
    elif key == 'runs':
        lines.append(f"成功 {sum(row['status'] == 'success' for row in rows)} 次，"
                     f"失败 {sum(row['status'] == 'failed' for row in rows)} 次。")
    if monitor.get('total_before_text_search', 0) > monitor['page_size']:
        lines.append(f"本时段共有 {monitor['total_before_text_search']} 条{labels[key]}，摘要仅覆盖当前页。")
    lines.append('以上为本地记录摘要。')
    return '\n'.join(lines)
