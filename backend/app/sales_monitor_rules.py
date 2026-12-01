"""SKU/day anomaly screening. Inputs are scoped to one product and its business calendar."""
from datetime import timedelta
from decimal import Decimal
from statistics import median

DAY = timedelta(days=1)
DEFAULT_PERCENT = 30
DEFAULT_MIN_UNITS = 3


def num(value):
    return round(float(value), 4) if value is not None else None


def average(values):
    return sum(values, Decimal(0)) / len(values)


def sample_for(series, day):
    peers = [day - weeks * 7 * DAY for weeks in range(1, 5)]
    peers = [d for d in peers if series.get(d, {}).get('complete')]
    if len(peers) >= 3:
        return sorted(peers), '近四周同星期'
    recent = [day - i * DAY for i in range(7, 0, -1) if series.get(day - i * DAY, {}).get('complete')]
    return (recent, '前七天完整日报') if len(recent) >= 5 else ([], '可比历史不足')


def typical_days(series, days):
    """Keep a consensus baseline when one exceptional sale day would skew the mean."""
    if len(days) < 3:
        return days
    keep = set(days)
    for field in ('units', 'revenue'):
        values = [series[d][field] for d in days]
        middle = median(values)
        spread = median([abs(v - middle) for v in values])
        limit = max(middle / 2, 3 * spread)
        keep.intersection_update(d for d in days if abs(series[d][field] - middle) <= limit)
    return [d for d in days if d in keep] if 3 * len(keep) >= 2 * len(days) else days


def change(actual, history, percent, minimum):
    expected = average(history)
    delta = actual - expected
    center = median(history)
    mad = median([abs(v - center) for v in history])
    if not delta or abs(delta) < max(minimum, expected * percent / 100, 3 * mad):
        return None
    return {'actual': num(actual), 'expected': num(expected), 'delta': num(delta),
            'change_pct': num(100 * delta / expected) if expected else None,
            'direction': 'up' if delta > 0 else 'down'}


def diagnostics(day, row, samples, series, calendar, ranks, direction):
    links, missing = [], []
    def add(module, label, observed, reference, unit, check, impact=None):
        links.append(dict(module=module, label=label, observed=num(observed), reference=num(reference),
                          unit=unit, check=check, impact_units=num(impact)))
    sign = 1 if direction == 'up' else -1
    stock = row.get('available')
    if stock is None:
        missing.append('当日 FBA 可售快照')
    elif stock == 0 and sign < 0:
        add('inventory', '当日 FBA 可售为零', 0, None, '件', '核对售罄时刻、在途批次及上架时间。')
    elif sign > 0 and stock > 0 and series.get(day - DAY, {}).get('available') == 0:
        add('inventory', 'FBA 可售恢复', stock, 0, '件', '核对补货上架时点与销量回升时间。')

    box = row.get('buy_box')
    prior_box = [s['buy_box'] for s in samples if s.get('buy_box') is not None]
    if box is not None and len(prior_box) == len(samples) and samples:
        avg_box = average(prior_box)
        if (box - avg_box) * sign >= 10:
            add('shop', '购物车占比变化', box, avg_box, '%', '核对 Featured Offer、价格及配送承诺。')
    else:
        missing.append('可比的购物车占比')

    sessions = row.get('sessions')
    visits = [s.get('sessions') for s in samples]
    if sessions is not None and visits and all(v is not None for v in visits) and sum(visits) > 0:
        base_visits = average(visits)
        base_rate = sum(s['units'] for s in samples) / sum(visits)
        traffic_impact = (sessions - base_visits) * base_rate
        components = []
        if traffic_impact * sign >= 1:
            components.append(('会话流量变化', sessions, base_visits, '次', '核对流量来源、关键词曝光和访客变化。', traffic_impact))
        if sessions:
            rate = row['units'] / sessions
            conversion_impact = sessions * (rate - base_rate)
            if conversion_impact * sign >= 1:
                components.append(('每次会话购买件数变化', rate * 100, base_rate * 100, '%', '核对页面内容、评价、价格和配送变化。', conversion_impact))
        for component in sorted(components, key=lambda x: -abs(x[-1])):
            add('listing', *component)
    else:
        missing.append('可比的会话与转化数据')

    clicks = row.get('ad_clicks')
    past_clicks = [s.get('ad_clicks') for s in samples]
    if clicks is not None and samples and all(v is not None for v in past_clicks):
        previous = average(past_clicks)
        if (clicks - previous) * sign >= max(2, previous / 4):
            add('ads', 'SP 商品广告点击变化', clicks, previous, '次', '检查该 SKU 的广告曝光、预算与投放状态。')
    else:
        missing.append('完整的 SKU 级 SP 点击报告')

    sold = sum(s['units'] for s in samples)
    if row['units'] and sold:
        price = row['revenue'] / row['units']
        previous = sum(s['revenue'] for s in samples) / sold
        if previous and abs(price - previous) >= previous / 10:
            add('finance', '实际成交单价变化', price, previous, '原币/件', '核对该日折扣、活动价和订单结构。')

    for rank in ranks:
        movement = rank['previous'] - rank['current']
        if movement * sign >= 5:
            add('ranking', '自然排名变化 · ' + rank['keyword'], rank['current'], rank['previous'], '名',
                '对照同 ASIN、关键词、站点及查询条件前一日的观测。')
            links[-1]['keyword'] = rank['keyword']
    for event in calendar:
        add('calendar', event['label'], None, None, '', '核实活动执行记录、实际起止时间及优惠力度。')
    if not links:
        add('review', '待人工定位', None, None, '', '核对当日商品可售性、价格变更与来源报表，在复盘中记录已证实的原因。')
    return links, missing


def assess(series, day, calendar=(), ranks=(), percent=DEFAULT_PERCENT, min_units=DEFAULT_MIN_UNITS):
    current = series.get(day, {})
    result = dict(status='data_gap', units=num(current.get('units')), revenue=num(current.get('revenue')),
                  source=current.get('source'), signals=[], evidence=[], missing=[])
    if not current.get('complete'):
        result['evidence'] = [dict(module='imports', label='日报待核对', observed=None, reference=None,
                                  unit='', impact_units=None, check='检查销售同步、币种与完整日标记，然后补回当日 SKU 报表。')]
        return result
    candidates, method = sample_for(series, day)
    days = typical_days(series, candidates)
    samples = [series[d] for d in days]
    result['baseline'] = dict(method=method, days=[d.isoformat() for d in days],
                              excluded_days=[d.isoformat() for d in candidates if d not in days])
    if not samples:
        result['status'] = 'learning'
        return result
    regular = [s['units'] for s in samples]
    revenues = [s['revenue'] for s in samples]
    base_units, base_revenue = average(regular), average(revenues)
    result['baseline'].update(units=num(base_units), revenue=num(base_revenue))
    def record(metric, signal):
        if signal:
            result['signals'].append({'metric': metric, **signal})
    record('units', change(current['units'], regular, percent, min_units))
    if base_units > 0:
        # An equivalent volume floor in the product's own currency.
        money_floor = max(Decimal('.01'), base_revenue / base_units * min_units)
        record('revenue', change(current['revenue'], revenues, percent, money_floor))

    # A three-day drift can be material even when each day is below the alert threshold.
    last = [series.get(day - i * DAY, {}) for i in (2, 1, 0)]
    prior_dates = [day - i * DAY for i in range(9, 2, -1)]
    prior = []
    if all(s.get('complete') for s in last) and all(series.get(d, {}).get('complete') for d in prior_dates):
        reference = typical_days(series, prior_dates)
        prior = [series[d] for d in reference]
        expected = average([r['units'] for r in prior]) * 3
        actual = sum(r['units'] for r in last)
        drift = change(actual, [expected], max(1, Decimal(percent) * 2 / 3), 2 * min_units)
        if drift and all((s['units'] - expected / 3) * (1 if drift['direction'] == 'up' else -1) > 0 for s in last):
            drift['reference_days'] = [d.isoformat() for d in reference]
            record('three_day_units', drift)
    if not result['signals']:
        result['status'] = 'normal'
        return result
    result['status'] = 'alert'
    # For a drift-only alert, use the same preceding seven days for diagnostic evidence.
    drift_only = result['signals'][0]['metric'] == 'three_day_units'
    result['evidence'], result['missing'] = diagnostics(day, current, prior if drift_only else samples, series,
                                                        calendar, ranks, result['signals'][0]['direction'])
    if result['signals'][0]['metric'] == 'revenue':
        result['evidence'].sort(key=lambda e: e['module'] != 'finance')
    return result
