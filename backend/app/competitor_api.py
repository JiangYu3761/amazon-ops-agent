"""Authenticated product subscriptions, observation history and change reviews."""
import re
from hashlib import sha256
from datetime import date
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .competitor_regions import MARKETS
from .competitor_exports import observation_csv, with_artifact_links
from .db import connection
from .workflow_auth import require_user
from .workspace import TaskBody, insert_task

router = APIRouter(prefix='/api/competitors', tags=['Competitor monitoring'])
PAGE_SIZE = 100
ReviewState = Literal['all', 'open', 'following', 'closed', 'due']
ASIN = re.compile(r'[A-Za-z0-9]{10}', re.ASCII)
PRODUCT_PATH = re.compile(r'/(?:dp|gp/product|gp/aw/d)/([a-zA-Z0-9]{10})(?:/|$)')


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Targets(Input):
    marketplace: str = Field(min_length=2, max_length=2)
    keywords: list[str] = Field(default_factory=list, max_length=100)
    asins: list[str] = Field(default_factory=list, max_length=100)
    label: Literal['competitor', 'own', 'watch'] = 'watch'
    max_pages: Literal[3, 17] = 3


class SubscriptionEdit(Input):
    active: bool


class Review(Input):
    status: Literal['open', 'following', 'closed']
    note: str = Field(default='', max_length=2500)
    owner_id: UUID | None = None
    review_on: date | None = None
    create_task: bool = False

    @field_validator('note')
    @classmethod
    def valid_note(cls, note):
        if '\x00' in note:
            raise ValueError('跟进说明含无效字符')
        return note.strip()


def normalize_asin(raw, host):
    raw = raw.strip()
    if ASIN.fullmatch(raw):
        return raw.upper()
    if len(raw) <= 4096:
        try:
            url = urlsplit(raw)
            matches_host = (url.hostname in {host, host.removeprefix('www.')} and
                            url.port in (None, 443) and url.username is None and url.password is None)
        except ValueError:
            matches_host = False
        if matches_host and url.scheme == 'https':
            match = PRODUCT_PATH.search(url.path)
            if match:
                return match[1].upper()
    raise HTTPException(422, '请输入 10 位 ASIN 或所选站点的完整 HTTPS 商品链接')


def normalized_targets(body):
    market = body.marketplace.upper()
    if market not in MARKETS:
        raise HTTPException(422, '不支持该亚马逊站点')
    if not 1 <= len(body.keywords) + len(body.asins) <= 100:
        raise HTTPException(422, '每次请输入 1 至 100 个关键词或商品')
    items = set()
    for raw in body.keywords:
        keyword = ' '.join(raw.split()).lower()
        if not keyword or len(keyword) > 200 or '\x00' in keyword:
            raise HTTPException(422, '关键词须为 1 至 200 个字符')
        items.add(('keyword', keyword))
    for raw in body.asins:
        items.add(('asin', normalize_asin(raw, MARKETS[market]['domain'])))
    # A consistent lock order also handles concurrent batches with overlapping inputs.
    return market, sorted(items)


def product_exists(conn, product_id):
    if not conn.execute('SELECT 1 FROM products WHERE id=%s', (product_id,)).fetchone():
        raise HTTPException(404, '产品不存在')


def audit(conn, actor, entity, item_id, action, after, before=None):
    conn.execute('''INSERT INTO audit_logs(actor_id,entity_type,entity_id,action,before_data,after_data)
                    VALUES(%s,%s,%s,%s,%s,%s)''',
                 (actor['id'], entity, str(item_id), action,
                  Jsonb(jsonable_encoder(before)) if before is not None else None,
                  Jsonb(jsonable_encoder(after))))


@router.get('/markets')
def markets(actor=Depends(require_user)):
    return {'markets': [dict(config, marketplace=key, city=config['region']) for key, config in MARKETS.items()]}


@router.post('/products/{product_id}/targets', status_code=201)
def add_targets(product_id: UUID, body: Targets, actor=Depends(require_user)):
    market, items = normalized_targets(body)
    postal = MARKETS[market]['postal_code']
    added = 0
    with connection() as conn:
        product_exists(conn, product_id)
        for kind, value in items:
            max_pages = body.max_pages if kind == 'keyword' else 1
            key = (market, kind, value, postal, max_pages)
            target = conn.execute('''INSERT INTO competitor_targets(marketplace,kind,value,postal_code,max_pages)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT(marketplace,kind,value,postal_code,max_pages) DO NOTHING RETURNING id''', key).fetchone()
            if not target:
                target = conn.execute('''SELECT id FROM competitor_targets
                    WHERE marketplace=%s AND kind=%s AND value=%s AND postal_code=%s AND max_pages=%s''', key).fetchone()
            label = body.label if kind == 'asin' else 'watch'
            sub = conn.execute('''INSERT INTO competitor_subscriptions(product_id,target_id,label)
                VALUES(%s,%s,%s) ON CONFLICT(product_id,target_id) DO NOTHING RETURNING id''',
                (product_id, target['id'], label)).fetchone()
            if sub:
                added += 1
                audit(conn, actor, 'competitor_subscription', sub['id'], 'subscribed',
                      dict(kind=kind, marketplace=market, value=value, label=label, postal_code=postal, max_pages=max_pages))
    return {'added': added, 'existing': len(items) - added}


@router.patch('/products/{product_id}/targets/{target_id}')
def set_enabled(product_id: UUID, target_id: UUID, body: SubscriptionEdit, actor=Depends(require_user)):
    with connection() as conn:
        current = conn.execute('''SELECT enabled FROM competitor_subscriptions
            WHERE id=%s AND product_id=%s FOR UPDATE''', (target_id, product_id)).fetchone()
        if not current:
            raise HTTPException(404, '监控项不存在')
        if current['enabled'] != body.active:
            conn.execute('UPDATE competitor_subscriptions SET enabled=%s WHERE id=%s', (body.active, target_id))
            audit(conn, actor, 'competitor_subscription', target_id, 'resumed' if body.active else 'paused',
                  {'active': body.active})
    return {'id': target_id, 'active': body.active}


def dashboard_data(conn, product_id, days=7, target_id=None, offset=0, review_state: ReviewState = 'all'):
    """Only return observations a product actually subscribed to during collection."""
    filters = {'product': product_id, 'target': target_id, 'days': days, 'limit': PAGE_SIZE, 'offset': offset}
    scope = 's.product_id=%(product)s AND (%(target)s::uuid IS NULL OR s.id=%(target)s)'
    targets = conn.execute(f'''SELECT s.id,t.kind,t.value,t.marketplace,t.postal_code,t.max_pages,s.label,s.enabled AS active,
        latest.status AS last_status, latest.observed_at AS last_run_at, success.observed_at AS last_success_at,
        success.pages AS last_success_pages,
        CASE WHEN s.enabled THEN COALESCE(t.retry_at,t.next_due_at) END AS next_run_at
        FROM competitor_subscriptions s JOIN competitor_targets t ON t.id=s.target_id
        LEFT JOIN LATERAL (SELECT r.status,r.observed_at FROM competitor_subscription_runs sr
            JOIN competitor_runs r ON r.id=sr.run_id WHERE sr.subscription_id=s.id AND r.target_id=t.id
            ORDER BY r.observed_at DESC,r.id DESC LIMIT 1) latest ON true
        LEFT JOIN LATERAL (SELECT r.observed_at,r.data->'pages' AS pages FROM competitor_subscription_runs sr
            JOIN competitor_runs r ON r.id=sr.run_id WHERE sr.subscription_id=s.id AND r.target_id=t.id AND r.status='success'
            ORDER BY r.observed_at DESC LIMIT 1) success ON true
        WHERE s.product_id=%(product)s ORDER BY s.enabled DESC,t.marketplace,t.kind,t.value,t.max_pages''', filters).fetchall()
    run_from = f''' FROM competitor_subscription_runs sr
        JOIN competitor_subscriptions s ON s.id=sr.subscription_id JOIN competitor_targets t ON t.id=s.target_id
        JOIN competitor_runs r ON r.id=sr.run_id
        WHERE {scope} AND r.observed_at >= now() - %(days)s * interval '1 day' '''
    change_from = f''' FROM competitor_changes c JOIN competitor_subscriptions s ON s.id=c.subscription_id
        JOIN competitor_targets t ON t.id=s.target_id JOIN competitor_runs r ON r.id=c.run_id
        LEFT JOIN tasks task ON task.id=c.task_id
        WHERE {scope} AND r.observed_at >= now() - %(days)s * interval '1 day' '''
    if review_state == 'due':
        change_from += ''' AND c.status <> 'closed' AND c.review_at <=
            (SELECT (now() AT TIME ZONE p.business_timezone)::date FROM products p WHERE p.id=%(product)s) '''
    elif review_state != 'all':
        change_from += ' AND c.status=%(review_state)s '
        filters['review_state'] = review_state
    paging = ' LIMIT %(limit)s OFFSET %(offset)s'
    changes = conn.execute('''SELECT c.id,s.id AS target_id,t.kind,t.value,t.marketplace,t.postal_code,t.max_pages,s.label,
        c.field,c.before_value AS before,c.after_value AS after,CASE WHEN c.field='price' THEN r.data->>'currency' END AS currency,
        r.observed_at,r.data->'pages' AS pages,c.previous_run_id,c.run_id,
        jsonb_build_object('status',c.status,'note',c.notes,'owner_id',c.owner_id,'review_on',c.review_at,
          'task_id',c.task_id,'task_status',task.status) AS review''' + change_from +
        'ORDER BY r.observed_at DESC,c.id' + paging, filters).fetchall()
    runs = conn.execute('''SELECT r.id,s.id AS target_id,t.kind,t.value,t.marketplace,t.postal_code,t.max_pages,s.label,
        r.status,r.error,r.observed_at,r.scheduled_at,r.data->'pages' AS pages,r.evidence->'verification' AS verification,
        CASE WHEN r.evidence->>'collection_source' IN ('server','local_browser')
             THEN r.evidence->>'collection_source' END AS collection_source''' + run_from + 'ORDER BY r.observed_at DESC,r.id' + paging, filters).fetchall()
    worker = conn.execute("""WITH heartbeats AS (
            SELECT updated_at, updated_at > now() - interval '1 minute' AS fresh,
                CASE WHEN worker_id LIKE 'competitor-local-%' THEN 'local_browser'
                     WHEN worker_id LIKE 'competitor-%' THEN 'server' END AS source
            FROM competitor_worker_heartbeat
        )
        SELECT max(updated_at) AS last_seen_at, COALESCE(bool_or(fresh), false) AS online,
            COALESCE(array_agg(DISTINCT source ORDER BY source) FILTER (WHERE fresh AND source IS NOT NULL),
                     ARRAY[]::text[]) AS sources
        FROM heartbeats""").fetchone()
    return dict(targets=targets, changes=changes, runs=runs, worker=worker,
                total_changes=conn.execute('SELECT count(*) AS n' + change_from, filters).fetchone()['n'],
                total_runs=conn.execute('SELECT count(*) AS n' + run_from, filters).fetchone()['n'],
                page_size=PAGE_SIZE, offset=offset)


@router.get('/products/{product_id}/dashboard')
def dashboard(product_id: UUID, days: int = Query(7, ge=1, le=3650), target_id: UUID | None = None,
              offset: int = Query(0, ge=0), review_state: ReviewState = 'all', actor=Depends(require_user)):
    with connection() as conn:
        product_exists(conn, product_id)
        result = dashboard_data(conn, product_id, days, target_id, offset, review_state)
    result['permissions'] = {'admin': actor['is_admin'], 'person_id': actor['id']}
    return result


def trend_data(conn, product_id, target_id, days, asin=None):
    if days not in {7, 30, 90}:
        raise HTTPException(422, '走势支持近 7、30 或 90 天')
    target = conn.execute('''SELECT s.id AS target_id,t.kind,t.value,t.marketplace,t.postal_code,t.max_pages
        FROM competitor_subscriptions s JOIN competitor_targets t ON t.id=s.target_id
        WHERE s.id=%s AND s.product_id=%s''', (target_id, product_id)).fetchone()
    if not target:
        raise HTTPException(404, '监控项不存在')
    common = ''' FROM competitor_subscription_runs sr JOIN competitor_runs r ON r.id=sr.run_id '''
    fields = "SELECT r.id,r.scheduled_at,r.observed_at,r.status,r.data->'pages' AS pages,"
    scope = ''' WHERE sr.subscription_id=%(target)s AND r.observed_at >= now() - %(days)s * interval '1 day'
                ORDER BY r.observed_at,r.id'''
    if target['kind'] == 'asin':
        asin = target['value']
        query = fields + '''CASE WHEN r.status='success' AND r.data->>'currency' ~ '^[A-Z]{3}$'
                    AND r.data->>'price' ~ '^[0-9]{1,20}([.][0-9]{1,8})?$'
                    THEN (r.data->>'price')::double precision END AS price,
            CASE WHEN r.status='success' THEN r.data->>'currency' END AS currency,
            NULL AS organic_rank,NULL AS sponsored_rank,NULL AS found''' + common + scope
    else:
        if not isinstance(asin, str) or not ASIN.fullmatch(asin.strip().upper()):
            raise HTTPException(422, '请输入所查询的 10 位 ASIN')
        asin = asin.strip().upper()
        query = fields + '''NULL AS price,NULL AS currency,ranks.organic_rank,ranks.sponsored_rank,
            CASE WHEN r.status='success' AND jsonb_typeof(r.data->'results')='array'
                 THEN ranks.appearances>0 END AS found''' + common + '''
            LEFT JOIN LATERAL (
                SELECT count(*) AS appearances,min(card.organic_rank) AS organic_rank,
                       min(card.sponsored_rank) AS sponsored_rank
                FROM jsonb_to_recordset(CASE WHEN r.status='success' AND jsonb_typeof(r.data->'results')='array'
                    THEN r.data->'results' ELSE '[]'::jsonb END)
                    AS card(asin text,organic_rank integer,sponsored_rank integer)
                WHERE card.asin=%(asin)s
            ) ranks ON true''' + scope
    points = conn.execute(query, {'target': target_id, 'days': days, 'asin': asin}).fetchall()
    return {**target, 'days': days, 'asin': asin, 'currency': MARKETS[target['marketplace']]['currency'],
            'points': points}


@router.get('/products/{product_id}/targets/{target_id}/trend')
def trend(product_id: UUID, target_id: UUID, days: int = 7, asin: str | None = None,
          actor=Depends(require_user)):
    with connection() as conn:
        return trend_data(conn, product_id, target_id, days, asin)


@router.get('/products/{product_id}/runs/{run_id}')
def evidence(product_id: UUID, run_id: UUID, actor=Depends(require_user)):
    with connection() as conn:
        result = conn.execute('''SELECT r.id,r.scheduled_at,r.observed_at,r.status,r.data,r.evidence,r.error,
            t.marketplace,t.postal_code,t.kind,t.value,t.max_pages,s.id AS target_id
            FROM competitor_runs r JOIN competitor_subscription_runs sr ON sr.run_id=r.id
            JOIN competitor_subscriptions s ON s.id=sr.subscription_id JOIN competitor_targets t ON t.id=r.target_id
            WHERE r.id=%s AND s.product_id=%s''', (run_id, product_id)).fetchone()
    if not result:
        raise HTTPException(404, '当前产品没有这次采集记录')
    return with_artifact_links(result, product_id)


@router.get('/products/{product_id}/runs/{run_id}/pages/{page_number}/{kind}')
def page_artifact(product_id: UUID, run_id: UUID, kind: Literal['screenshot', 'html'],
                  page_number: int = Path(ge=1, le=17), actor=Depends(require_user)):
    with connection() as conn:
        artifact = conn.execute('''SELECT a.content,a.mime_type,a.sha256,a.size_bytes
            FROM competitor_artifacts a
            JOIN competitor_subscription_runs sr ON sr.run_id=a.run_id
            JOIN competitor_subscriptions s ON s.id=sr.subscription_id
            WHERE a.run_id=%s AND a.page=%s AND a.kind=%s AND s.product_id=%s''',
            (run_id, page_number, kind, product_id)).fetchone()
    if not artifact:
        raise HTTPException(404, '当前产品没有这份当次页面证据')
    content = bytes(artifact['content'])
    if len(content) != artifact['size_bytes'] or sha256(content).hexdigest() != artifact['sha256']:
        raise HTTPException(409, '页面证据完整性检查失败，请联系管理员')
    extension = 'jpg' if kind == 'screenshot' else 'html.gz'
    disposition = 'inline' if kind == 'screenshot' else 'attachment'
    return Response(content, media_type=artifact['mime_type'], headers={
        'Content-Disposition': f'{disposition}; filename="{run_id}-page-{page_number}.{extension}"',
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "sandbox; default-src 'none'; img-src 'self'",
        'X-Frame-Options': 'SAMEORIGIN', 'ETag': '"' + artifact['sha256'] + '"',
    })


@router.get('/products/{product_id}/runs/{run_id}/export.csv')
def export_observation(product_id: UUID, run_id: UUID, request: Request, actor=Depends(require_user)):
    run = evidence(product_id, run_id, actor=actor)
    return Response(observation_csv(run, base_url=str(request.base_url)), media_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': f'attachment; filename="amazon-observation-{run_id}.csv"',
                             'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@router.get('/products/{product_id}/changes/{change_id}/history')
def review_history(product_id: UUID, change_id: UUID, actor=Depends(require_user)):
    with connection() as conn:
        if not conn.execute('''SELECT 1 FROM competitor_changes c
            JOIN competitor_subscriptions s ON s.id=c.subscription_id WHERE c.id=%s AND s.product_id=%s''',
            (change_id, product_id)).fetchone():
            raise HTTPException(404, '变化记录不存在')
        rows = conn.execute('''SELECT a.created_at,u.display_name AS actor_name,
            a.before_data AS before,a.after_data AS after FROM audit_logs a
            LEFT JOIN app_users u ON u.id=a.actor_id
            WHERE a.entity_type='competitor_change' AND a.entity_id=%s
            ORDER BY a.created_at DESC, a.id DESC''', (str(change_id),)).fetchall()
    return {'history': rows}


@router.put('/products/{product_id}/changes/{change_id}/review')
def save_review(product_id: UUID, change_id: UUID, body: Review, actor=Depends(require_user)):
    with connection() as conn:
        change = conn.execute('''SELECT c.*,t.value,t.marketplace FROM competitor_changes c
            JOIN competitor_subscriptions s ON s.id=c.subscription_id JOIN competitor_targets t ON t.id=s.target_id
            WHERE c.id=%s AND s.product_id=%s FOR UPDATE OF c''', (change_id, product_id)).fetchone()
        if not change:
            raise HTTPException(404, '变化记录不存在')
        if not actor['is_admin'] and (body.create_task or change['owner_id'] not in (None, actor['id'])
                                     or body.owner_id not in (None, actor['id'])):
            raise HTTPException(403, '成员只能跟进未分配或自己负责的变化，指派他人和创建工作台任务需要管理员')
        if body.owner_id and not conn.execute('SELECT id FROM app_users WHERE id=%s AND is_active', (body.owner_id,)).fetchone():
            raise HTTPException(422, '负责人不存在或已停用')
        owner = body.owner_id
        if not actor['is_admin'] and body.status != 'open':
            owner = actor['id']
        task_id = change['task_id']
        if body.create_task and not task_id:
            task = insert_task(conn, TaskBody(product_id=product_id, phase='上线后', owner_id=owner,
                due_date=body.review_on, title=f"竞品复核 · {change['marketplace']} · {change['value']} · {change['field']}"[:300],
                description=body.note or '复核前后两次页面采集，记录采取的运营动作。',
                acceptance_criteria='附上复核结果、实际动作与后续观察结论。'))
            task_id = task['id']
            for run_id, title in ((change['previous_run_id'], '变化前'), (change['run_id'], '变化后')):
                if run_id:
                    conn.execute('''INSERT INTO task_evidence(task_id,evidence_type,uri,note,uploaded_by)
                        VALUES(%s,'link',%s,%s,%s)''', (task_id, f'/api/competitors/products/{product_id}/runs/{run_id}',
                                                       '竞品页面采集证据 · ' + title, actor['id']))
        before = {key: change[key] for key in ('status', 'notes', 'owner_id', 'review_at', 'task_id')}
        after = dict(status=body.status, notes=body.note.strip(), owner_id=owner, review_at=body.review_on, task_id=task_id)
        conn.execute('''UPDATE competitor_changes SET status=%(status)s,notes=%(notes)s,owner_id=%(owner_id)s,
            review_at=%(review_at)s,task_id=%(task_id)s WHERE id=%(id)s''', {**after, 'id': change_id})
        if before != after:
            audit(conn, actor, 'competitor_change', change_id, 'reviewed', after, before)
    return {'status': body.status, 'note': after['notes'], 'owner_id': owner, 'review_on': body.review_on, 'task_id': task_id}
