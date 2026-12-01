"""Persistent, product-local daily sales checks, review history and dashboard API."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import logging
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .db import connection
from .sales_monitor_rules import DAY, DEFAULT_MIN_UNITS, DEFAULT_PERCENT, assess
from .workflow_auth import require_admin, require_user

router = APIRouter(prefix='/api/sales-monitor', tags=['销量监控'])
log = logging.getLogger(__name__)
MODULES = {'inventory', 'listing', 'shop', 'ads', 'finance', 'calendar', 'ranking', 'imports', 'review'}


def queue_dates(conn, product_id, first, last):
    # A corrected comparison day can change the following four same-weekday checks.
    first = max(first, date(2, 1, 1))
    last = min(last, date(9998, 12, 31)) + 28 * DAY
    if first > last:
        return
    conn.execute("""INSERT INTO sales_monitor_schedule AS s(product_id,dirty_from,dirty_through)
        VALUES (%s,%s,%s) ON CONFLICT(product_id) DO UPDATE SET
        dirty_from=least(s.dirty_from,EXCLUDED.dirty_from),dirty_through=greatest(s.dirty_through,EXCLUDED.dirty_through),
        next_run_at=now()""", (product_id, first, last))


def discover_products(conn):
    conn.execute("""INSERT INTO sales_monitor_schedule(product_id)
        SELECT p.id FROM products p WHERE p.status='active' AND (
            EXISTS(SELECT 1 FROM sales_daily x WHERE x.product_id=p.id) OR
            EXISTS(SELECT 1 FROM operating_product_mappings m JOIN operating_connections c ON c.id=m.connection_id
                   WHERE m.product_id=p.id AND c.provider='sp_sales') OR
            EXISTS(SELECT 1 FROM operating_api_facts f WHERE f.product_id=p.id AND f.dataset='sales'))
        ON CONFLICT DO NOTHING""")


def number(value, *, integral=False, maximum=None):
    try:
        value = Decimal(str(value))
    except (ValueError, TypeError, InvalidOperation):
        return None
    if not value.is_finite() or value < 0 or integral and value != value.to_integral_value():
        return None
    return None if maximum is not None and value > maximum else value


def read_series(conn, product, start, end):
    product_id = product['id']
    # The canonical API partition supersedes CSV even when the report is partial.
    params = (product_id, start, end)
    api = conn.execute("""SELECT f.dataset,f.fact_date AS day,f.payload,c.complete FROM operating_api_facts f
        JOIN operating_data_coverage c USING(connection_id,product_id,dataset,fact_date)
        WHERE f.product_id=%s AND f.fact_date BETWEEN %s AND %s ORDER BY f.fact_date,f.natural_key""", params)
    series = defaultdict(dict)
    seen = set()
    def accept(dataset, day, row, complete, source):
        sku = row.get('sku')
        if not sku:
            return
        point = series[sku].setdefault(day, {})
        key = (sku, day, dataset)
        if dataset == 'sales':
            units = number(row.get('units_ordered'), integral=True)
            revenue = number(row.get('ordered_revenue'))
            valid = units is not None and revenue is not None and row.get('currency') == product['currency'] and key not in seen
            point.update(complete=bool(complete and valid), units=units if valid else None, revenue=revenue if valid else None,
                         sessions=number(row.get('sessions'), integral=True), buy_box=number(row.get('buy_box_percentage'), maximum=100),
                         asin=row.get('asin'), source=source)
        elif dataset == 'inventory':
            point['available'] = number(row.get('fulfillable'), integral=True) if complete and key not in seen else None
        elif dataset == 'advertising' and row.get('report_grain') == 'advertised_product' and row.get('ad_type') == 'SP':
            clicks = number(row.get('clicks'), integral=True)
            if complete and row.get('currency') == product['currency'] and clicks is not None and point.get('ad_clicks', 0) is not None:
                point['ad_clicks'] = point.get('ad_clicks', 0) + clicks
            else:
                point['ad_clicks'] = None
        seen.add(key)
    for row in api:
        accept(row['dataset'], row['day'], row['payload'], row['complete'], 'Amazon API')
    coverage = conn.execute("""SELECT c.fact_date,m.sku FROM operating_data_coverage c
        JOIN operating_product_mappings m USING(connection_id,product_id) WHERE c.product_id=%s
        AND c.fact_date BETWEEN %s AND %s AND c.dataset='sales'""", params)
    for row in coverage:
        point = series[row['sku']].setdefault(row['fact_date'], {})
        if 'complete' not in point:
            point.update(complete=False, source='Amazon API')
    for dataset, table, field in [('sales', 'sales_daily', 'sale_date'), ('inventory', 'inventory_snapshots', 'snapshot_date')]:
        query = f"""SELECT r.* FROM {table} r WHERE r.product_id=%s AND r.{field} BETWEEN %s AND %s
                    AND NOT EXISTS(SELECT 1 FROM operating_data_coverage c WHERE c.product_id=r.product_id
                                   AND c.fact_date=r.{field} AND c.dataset=%s)"""
        for row in conn.execute(query, (*params, dataset)):
            accept(dataset, row[field], row, row.get('day_complete', True), 'CSV')
    return series


def read_context(conn, product, first, last):
    events = defaultdict(list)
    for row in conn.execute("""SELECT title,status,start_date,coalesce(end_date,start_date) AS finish FROM operating_events
            WHERE product_id=%s AND status!='cancelled' AND event_type='promotion' AND start_date<=%s
            AND coalesce(end_date,start_date)>=%s ORDER BY start_date,id""", (product['id'], last, first - DAY)):
        start = max(first, row['start_date'])
        end = row['finish'] + DAY if row['finish'] < last else last
        for offset in range((end - start).days + 1):
            day = start + offset * DAY
            label = '产品活动排期结束次日' if day > row['finish'] else '产品活动排期重合'
            events[day].append({'label': label + ' · ' + row['title']})
    zone = ZoneInfo(product['business_timezone'])
    observations = conn.execute("""SELECT DISTINCT ON (r.tracking_query_id,r.asin,day)
            (r.observed_at AT TIME ZONE %s)::date AS day,r.tracking_query_id,r.asin,q.keyword,r.rank_value
            FROM rank_observations r JOIN tracking_queries q ON q.id=r.tracking_query_id AND q.product_id=r.product_id
            WHERE r.product_id=%s AND q.marketplace=%s AND r.observation_type='organic'
            AND r.observed_at >= %s AND r.observed_at < %s
            ORDER BY r.tracking_query_id,r.asin,day,r.observed_at DESC,r.id DESC""",
        (product['business_timezone'], product['id'], product['marketplace'], datetime.combine(first-DAY,time.min,zone),
         datetime.combine(last+DAY,time.min,zone)))
    ranks, previous = defaultdict(list), {}
    for r in observations:
        key = (r['tracking_query_id'], r['asin'])
        old = previous.get(key)
        if old and old['day'] + DAY == r['day']:
            ranks[(r['day'],r['asin'])].append(dict(previous=old['rank_value'],current=r['rank_value'],keyword=r['keyword']))
        previous[key] = r
    return events, ranks


def evaluate_range(conn, product, first, last, closed):
    series = read_series(conn, product, first - 28 * DAY, last)
    events, ranks = read_context(conn, product, first, last)
    # A newly mapped SKU with no reports gets a data gap on the latest closed day.
    first_seen = {sku: min(rows) for sku, rows in series.items()}
    mapped = conn.execute("""SELECT DISTINCT m.sku,m.asin FROM operating_product_mappings m JOIN operating_connections c
                 ON c.id=m.connection_id WHERE m.product_id=%s AND c.provider='sp_sales'""", (product['id'],))
    known_asins = defaultdict(set)
    for sku, asin in [(product.get('sku'),product.get('asin')), *((r['sku'],r['asin']) for r in mapped)]:
        if sku:
            first_seen.setdefault(sku, closed)
            if asin:
                known_asins[sku].add(asin)
    for row in conn.execute("""SELECT sku,min(business_day) AS day FROM sales_monitor_days WHERE product_id=%s
                               AND business_day<=%s GROUP BY sku""", (product['id'],last)):
        first_seen[row['sku']] = min(first_seen.get(row['sku'], row['day']), row['day'])
    values = []
    for sku, enrolled in first_seen.items():
        for offset in range((last - max(first, enrolled)).days + 1):
            day = max(first, enrolled) + offset * DAY
            asin = series[sku].get(day, {}).get('asin')
            if not asin and len(known_asins[sku]) == 1:
                asin = next(iter(known_asins[sku]))
            payload = assess(series[sku], day, events[day], ranks[(day,asin)],
                             product['threshold_pct'], product['min_units'])
            values.append((product['id'], day, sku, Jsonb(payload)))
    if values:
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO sales_monitor_days AS d(product_id,business_day,sku,assessment)
                VALUES (%s,%s,%s,%s) ON CONFLICT(product_id,business_day,sku) DO UPDATE
                SET assessment=EXCLUDED.assessment,revision=d.revision+1,checked_at=now()
                WHERE d.assessment IS DISTINCT FROM EXCLUDED.assessment""", values)


def run_one_due(now=None):
    now = now or datetime.now(timezone.utc)
    with connection() as conn:
        product = conn.execute("""SELECT p.*,s.checked_through,s.dirty_from,s.dirty_through,s.threshold_pct,s.min_units
            FROM sales_monitor_schedule s JOIN products p ON p.id=s.product_id
            WHERE p.status='active' AND s.next_run_at<=%s ORDER BY s.next_run_at,p.id
            FOR UPDATE OF s SKIP LOCKED LIMIT 1""", (now,)).fetchone()
        if not product:
            return False
        try:
            with conn.transaction():
                zone = ZoneInfo(product['business_timezone'])
                today = now.astimezone(zone).date()
                closed = today - DAY
                through = product['checked_through']
                first_due = through + DAY if through else closed - 27 * DAY
                dirty, dirty_end = product['dirty_from'], product['dirty_through']
                if dirty and dirty <= closed and dirty <= first_due:
                    first, stop = dirty, min(dirty_end, closed)
                elif first_due <= closed:
                    first, stop = first_due, closed
                    # Calendars and recorded rankings may be corrected independently of sales imports.
                    if through and first == closed:
                        first = closed - 27 * DAY
                else:
                    first, stop = today, closed
                if first <= stop:
                    last = min(stop, first + 27 * DAY)
                    evaluate_range(conn, product, first, last, closed)
                    if first <= first_due <= last:
                        through = last
                    if dirty and first <= dirty <= last:
                        dirty = last + DAY if last < min(dirty_end, closed) else None
                # Future dates will be evaluated when they close.
                if dirty and dirty > closed:
                    dirty = None
                pending = dirty is not None or through is None or through < closed
                next_run = now if pending else datetime.combine(today + DAY, time.min, zone)
                conn.execute("""UPDATE sales_monitor_schedule SET checked_through=%s,dirty_from=%s,dirty_through=%s,
                    next_run_at=%s,last_checked_at=%s,last_error=NULL WHERE product_id=%s""",
                    (through, dirty, dirty_end if dirty else None, next_run, now, product['id']))
        except Exception as error:
            log.warning('Sales monitor deferred product %s (%s)', product['id'], type(error).__name__)
            conn.execute("""UPDATE sales_monitor_schedule SET last_error='本次巡检失败，五分钟后重试',
                next_run_at=%s WHERE product_id=%s""", (now + timedelta(minutes=5), product['id']))
        return True


class ReviewBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    revision: int = Field(ge=1)
    expected_version: int = Field(ge=0)
    status: Literal['investigating','observing','closed']
    module: str | None = None
    action: str = Field(min_length=1, max_length=2000)
    verify_on: date | None = None
    outcome: str | None = Field(default=None, max_length=2000)

    @model_validator(mode='after')
    def check(self):
        if self.module and self.module not in MODULES:
            raise ValueError('请选择有效板块')
        if self.status == 'observing' and not self.verify_on:
            raise ValueError('待验证的事项需要复查日期')
        if self.status == 'closed' and not self.outcome:
            raise ValueError('关闭复盘需要填写验证结果')
        return self


class Policy(BaseModel):
    expected_version: int = Field(ge=0)
    threshold_pct: int = Field(ge=1, le=300)
    min_units: int = Field(ge=1, le=10000)


def review_history(conn, product_id, sku, day):
    return conn.execute("""SELECT r.version,r.assessment_revision,r.status,r.module,r.action,r.verify_on,r.outcome,
             r.created_at,u.display_name AS reviewer,r.assessment->'signals' AS original_signals
             FROM sales_monitor_reviews r JOIN app_users u ON u.id=r.actor_id WHERE r.product_id=%s
             AND r.sku=%s AND r.business_day=%s ORDER BY version DESC""", (product_id,sku,day)).fetchall()


@router.get('/products/{product_id}/reviews')
def get_history(product_id: UUID, sku: str, day: date, actor=Depends(require_user)):
    with connection() as conn:
        return review_history(conn, product_id, sku, day)


@router.post('/products/{product_id}/reviews')
def save_review(product_id: UUID, sku: str, day: date, body: ReviewBody, actor=Depends(require_user)):
    with connection() as conn:
        item = conn.execute("""SELECT revision,assessment FROM sales_monitor_days WHERE product_id=%s
            AND sku=%s AND business_day=%s FOR UPDATE""", (product_id,sku,day)).fetchone()
        if not item:
            raise HTTPException(404, '没有对应的巡检记录')
        history = review_history(conn, product_id, sku, day)
        version = history[0]['version'] if history else 0
        if body.expected_version != version or body.revision != item['revision']:
            raise HTTPException(409, '复盘或来源证据已更新，请重新打开核对')
        if not history and item['assessment']['status'] not in ('alert','data_gap'):
            raise HTTPException(422, '这条巡检没有待处理异常')
        if body.verify_on and body.verify_on <= day:
            raise HTTPException(422, '复查日期应晚于异常业务日')
        conn.execute("""INSERT INTO sales_monitor_reviews(product_id,business_day,sku,version,assessment_revision,
            assessment,status,module,action,verify_on,outcome,actor_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (product_id,day,sku,version+1,item['revision'],Jsonb(item['assessment']),body.status,body.module,
             body.action,body.verify_on,body.outcome,actor['id']))
        return {'version':version+1}


@router.put('/products/{product_id}/policy')
def update_policy(product_id: UUID, body: Policy, actor=Depends(require_admin)):
    from .data_automation import _product, _audit
    with connection() as conn:
        product = _product(conn, product_id, lock=True)
        closed = datetime.now(ZoneInfo(product['business_timezone'])).date() - DAY
        queue_dates(conn, product_id, closed - 27 * DAY, closed)
        old = conn.execute('SELECT threshold_pct,min_units,policy_version FROM sales_monitor_schedule WHERE product_id=%s',
                           (product_id,)).fetchone()
        if body.expected_version != old['policy_version']:
            raise HTTPException(409, '监控阈值已变更，请刷新')
        conn.execute("""UPDATE sales_monitor_schedule SET threshold_pct=%s,min_units=%s,policy_version=policy_version+1
                        WHERE product_id=%s""", (body.threshold_pct,body.min_units,product_id))
        _audit(conn, actor, 'sales_monitor_policy', product_id, 'updated', before=old, after=body.model_dump())
        return {'version':body.expected_version+1}


def board_data(conn, product_id=None, sku=None, end_date=None, days=7, now=None):
    if end_date and not date(2,1,1) <= end_date <= date(9998,12,31):
        raise HTTPException(422, '请选择有效的巡检日期')
    if sku is not None and (not isinstance(sku,str) or len(sku) > 200):
        raise HTTPException(422, 'SKU 最长 200 个字符')
    now = now or datetime.now(timezone.utc)
    products = conn.execute("""SELECT p.id,p.model,p.marketplace,p.business_timezone,p.currency,p.data_source,
        p.data_account_key,p.sku,s.next_run_at,s.last_checked_at,s.last_error,s.checked_through,s.threshold_pct,
        s.min_units,s.policy_version FROM products p LEFT JOIN sales_monitor_schedule s ON s.product_id=p.id
        WHERE p.status='active' AND (%s::uuid IS NULL OR p.id=%s) ORDER BY p.marketplace,p.model""",
        (product_id,product_id)).fetchall()
    latest, incidents, scopes = [], [], []
    trend = [dict(offset=i, units=0, complete=0, incomplete=0, alerts=0, dates=set()) for i in range(days)]
    for p in products:
        closed = now.astimezone(ZoneInfo(p['business_timezone'])).date() - DAY
        end = end_date or closed
        start = end - (days-1) * DAY
        scope = dict(id=p['id'], model=p['model'], site=p['marketplace'], currency=p['currency'],
                     account=p['data_account_key'], timezone=p['business_timezone'], sample=p['data_source']=='sample',
                     end=end, checked_through=p['checked_through'], last_checked=p['last_checked_at'], error=p['last_error'],
                     scheduled=p['next_run_at'] is not None, next_check=p['next_run_at'], day_closed=end<=closed,
                     threshold_pct=p['threshold_pct'] or DEFAULT_PERCENT, min_units=p['min_units'] or DEFAULT_MIN_UNITS,
                     policy_version=p['policy_version'] or 0)
        scopes.append(scope)
        observed = set()
        last = min(end, closed)
        rows = conn.execute("""WITH wanted AS (
            SELECT product_id,business_day,sku FROM sales_monitor_days WHERE product_id=%s
                AND business_day BETWEEN %s AND %s AND (%s::text IS NULL OR sku=%s)
            UNION
            SELECT product_id,business_day,sku FROM sales_monitor_reviews WHERE product_id=%s
                AND business_day<%s AND business_day<=%s AND (%s::text IS NULL OR sku=%s))
            SELECT d.business_day,d.sku,d.assessment,d.revision,r.version,r.status,
            r.assessment_revision,r.module,r.action,r.outcome,r.verify_on,u.display_name AS reviewer,
            follow.assessment->>'status' AS verify_status, follow.assessment->'units' AS verify_units
            FROM wanted JOIN sales_monitor_days d USING(product_id,business_day,sku)
            LEFT JOIN LATERAL (SELECT v.* FROM sales_monitor_reviews v WHERE v.product_id=d.product_id
                AND v.business_day=d.business_day AND v.sku=d.sku ORDER BY version DESC LIMIT 1) r ON true
            LEFT JOIN app_users u ON u.id=r.actor_id
            LEFT JOIN sales_monitor_days follow ON follow.product_id=d.product_id AND follow.sku=d.sku
                AND follow.business_day=r.verify_on AND follow.business_day<=%s
            WHERE d.business_day>=%s OR r.status='investigating' OR (r.status='observing' AND r.verify_on<=%s)
                OR r.assessment_revision<>d.revision
            ORDER BY d.business_day DESC,d.sku""", (p['id'],start,last,sku,sku,p['id'],start,last,sku,sku,end,start,end))
        for row in rows:
            day = row['business_day']
            a = row['assessment']
            review = None
            if row['version']:
                review = {k:row[k] for k in ('version','status','module','action','outcome','verify_on','reviewer',
                                             'verify_status','verify_units')}
                review['revised'] = row['assessment_revision'] != row['revision']
            item = dict(product_id=p['id'], sku=row['sku'], day=day, in_period=day>=start,
                        revision=row['revision'], review=review, **a)
            if day >= start:
                observed.add(day)
                bucket = trend[(day-start).days]
                if a['status'] == 'data_gap':
                    bucket['incomplete'] += 1
                else:
                    bucket['complete'] += 1
                    bucket['units'] += int(a['units'])
                bucket['alerts'] += a['status']=='alert'
            if day == end:
                latest.append(item)
            if a['status'] in ('alert','data_gap') or review:
                incidents.append(item)
        for i, bucket in enumerate(trend):
            d = start + i * DAY
            bucket['dates'].add(d.isoformat())
            if d <= closed and d not in observed and scope['scheduled'] and not sku:
                bucket['incomplete'] += 1
    for point in trend:
        point['dates'] = sorted(point['dates'])
        if not point['complete']:
            point['units'] = None
    incidents.sort(key=lambda item: (item['day'], item['status']=='alert',
                                     abs((item.get('signals') or [{}])[0].get('delta',0))), reverse=True)
    heartbeat = conn.execute('SELECT max(updated_at) AS stamp FROM operating_worker_heartbeat').fetchone()['stamp']
    return dict(products=scopes, trend=trend, latest=latest, incidents=incidents,
                worker_active=bool(heartbeat and heartbeat >= now - timedelta(seconds=60)))


@router.get('')
def board(product_id: UUID | None = None, sku: str | None = Query(None,max_length=200),
          end_date: date | None = None, days: int = Query(7,ge=7,le=28), actor=Depends(require_user)):
    if days not in (7,28):
        raise HTTPException(422, '请选择 7 天或 28 天')
    with connection() as conn:
        return board_data(conn,product_id,sku,end_date,days)
