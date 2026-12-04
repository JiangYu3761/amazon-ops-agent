"""Four-hour product-page and keyword observations, shared by active subscriptions."""
import logging
import os
import threading
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

logger = logging.getLogger(__name__)
CADENCE = timedelta(hours=4)
PRODUCT_FIELDS = ('price', 'coupon', 'availability', 'seller', 'delivery', 'rating',
                  'review_count', 'bsr', 'title', 'image', 'bullets')


def _search_positions(rows):
    first = {'organic': set(), 'sponsored': set()}
    ranks = {}
    for row in rows:
        asin = row['asin']
        pair = ranks.setdefault(asin, {'asin': asin, 'organic_rank': None, 'sponsored_rank': None})
        for kind in first:
            key = kind + '_rank'
            rank = row.get(key)
            if rank is not None:
                if pair[key] is None or rank < pair[key]:
                    pair[key] = rank
                if row['page'] == 1:
                    first[kind].add(asin)
    return first, ranks


def compare(kind, previous, current, watched_asins=()):
    """Compare only succeeded observations with identical location and scope."""
    if kind == 'asin':
        changes = []
        for field in PRODUCT_FIELDS:
            before, after = previous.get(field), current.get(field)
            if field == 'coupon' and not before and after:
                changes.append(('coupon_observed', None, after))
                continue
            if before is None or after is None or before == after:
                continue
            if field == 'price':
                if not current.get('currency') or previous.get('currency') != current['currency']:
                    continue
                if Decimal(str(before)) == Decimal(str(after)):
                    continue
            changes.append((field, before, after))
        return changes

    previous_first, previous_ranks = _search_positions(previous['results'])
    current_first, current_ranks = _search_positions(current['results'])
    changes = []
    for placement in previous_first:
        left = sorted(previous_first[placement] - current_first[placement])
        entered = sorted(current_first[placement] - previous_first[placement])
        if left or entered:
            changes.append((placement + '_first_page', left, entered))
    for asin in sorted(set(watched_asins)):
        unseen = {'asin': asin, 'organic_rank': None, 'sponsored_rank': None}
        before = previous_ranks.get(asin, unseen)
        after = current_ranks.get(asin, unseen)
        if before != after:
            changes.append(('watched_rank', before, after))
    return changes


def claim_target(marketplaces=None):
    from .db import connection
    with connection() as conn:
        row = conn.execute("""
            SELECT t.*, now() AS claimed_at,
                   ARRAY(SELECT s.id FROM competitor_subscriptions s WHERE s.target_id=t.id AND s.enabled)
                     AS subscription_ids
            FROM competitor_targets t
            WHERE t.next_due_at <= now() AND (t.retry_at IS NULL OR t.retry_at <= now())
              AND (%(markets)s::text[] IS NULL OR t.marketplace = ANY(%(markets)s::text[]))
              AND (t.lease_token IS NULL OR t.lease_expires_at <= now())
              AND EXISTS (SELECT 1 FROM competitor_subscriptions s WHERE s.target_id=t.id AND s.enabled)
            ORDER BY COALESCE(t.retry_at,t.next_due_at),t.id LIMIT 1 FOR UPDATE OF t SKIP LOCKED
            """, {'markets': list(marketplaces) if marketplaces is not None else None}).fetchone()
        if not row:
            return None
        # After downtime, sample the current slot. Past pages cannot be reconstructed.
        elapsed_slots = (row['claimed_at'] - row['next_due_at']) // CADENCE
        due = row['next_due_at'] + elapsed_slots * CADENCE
        attempt = 0 if elapsed_slots else row['attempt']
        token = uuid4()
        conn.execute("""UPDATE competitor_targets SET next_due_at=%s,retry_at=NULL,attempt=%s,
                        lease_token=%s,lease_expires_at=now()+interval '120 seconds' WHERE id=%s""",
                     (due, attempt, token, row['id']))
        row.update(next_due_at=due, attempt=attempt, lease_token=token)
        return row


def _watched_asins(conn, product_id, market):
    rows = conn.execute("""
        SELECT asin FROM products WHERE id=%s AND marketplace=%s AND asin IS NOT NULL
        UNION SELECT t.value AS asin FROM competitor_targets t
        JOIN competitor_subscriptions s ON s.target_id=t.id
        WHERE s.product_id=%s AND s.enabled AND t.kind='asin' AND t.marketplace=%s
        """, (product_id, market, product_id, market)).fetchall()
    return [row['asin'].upper() for row in rows]


def _publish(conn, job, snapshot, error, retryable, retry_after_at):
    from psycopg.types.json import Jsonb
    from .competitor_artifacts import prepare_artifacts, store_artifacts

    target = conn.execute("""SELECT * FROM competitor_targets WHERE id=%s AND lease_token=%s
                             AND lease_expires_at>now() FOR UPDATE""",
                          (job['id'], job['lease_token'])).fetchone()
    if not target:
        return False
    subscriptions = conn.execute("""
        SELECT id,product_id FROM competitor_subscriptions WHERE target_id=%s
        AND enabled AND id=ANY(%s::uuid[]) ORDER BY id FOR SHARE""",
        (job['id'], job['subscription_ids'])).fetchall()
    attempt = target['attempt'] + 1
    due = target['next_due_at']
    next_due = due + CADENCE
    # The cadence stays anchored to the original slot. A server deadline can also
    # defer a regular slot, including after the final retry or an access denial.
    retry_at = retry_after_at if retry_after_at and retry_after_at > next_due else None
    attempt_for_next = 0
    if subscriptions:
        evidence, artifacts = prepare_artifacts(snapshot.get('evidence'),
                                               expected_pages=job['max_pages'], failed=bool(error))
        run = conn.execute("""
            INSERT INTO competitor_runs(target_id,scheduled_at,attempt,status,error,data,evidence)
            VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id,observed_at""",
            (job['id'], due, attempt, 'failed' if error else 'success', error,
             None if error else Jsonb(snapshot['data']),
             Jsonb(evidence))).fetchone()
        store_artifacts(conn, run['id'], artifacts)
        if retryable and attempt <= 2:
            retry = run['observed_at'] + timedelta(minutes=5 if attempt == 1 else 15)
            if retry_after_at is not None:
                retry = max(retry, retry_after_at)
            if retry < next_due:
                next_due, retry_at, attempt_for_next = due, retry, attempt
        for subscription in subscriptions:
            sid = subscription['id']
            previous = None
            if not error:
                previous = conn.execute("""
                    SELECT r.id,r.data FROM competitor_runs r
                    JOIN competitor_subscription_runs sr ON r.id=sr.run_id
                    WHERE sr.subscription_id=%s AND r.target_id=%s AND r.status='success'
                      AND COALESCE(r.evidence->>'collection_source','server')=%s
                      AND (r.evidence->'verification'->>'status'='passed') IS NOT DISTINCT FROM %s
                    ORDER BY r.observed_at DESC LIMIT 1""",
                    (sid, job['id'], evidence['collection_source'],
                     True if (evidence.get('verification') or {}).get('status') == 'passed' else None)).fetchone()
            conn.execute("INSERT INTO competitor_subscription_runs(subscription_id,run_id) VALUES(%s,%s)",
                         (sid, run['id']))
            if previous:
                watched = (_watched_asins(conn, subscription['product_id'], job['marketplace'])
                           if job['kind'] == 'keyword' else ())
                for field, before, after in compare(job['kind'], previous['data'], snapshot['data'], watched):
                    conn.execute("""
                        INSERT INTO competitor_changes(subscription_id,run_id,previous_run_id,field,before_value,after_value)
                        VALUES(%s,%s,%s,%s,%s,%s)""", (sid, run['id'], previous['id'], field, Jsonb(before), Jsonb(after)))
    conn.execute("""
        UPDATE competitor_targets SET next_due_at=%s,retry_at=%s,attempt=%s,
          lease_token=NULL,lease_expires_at=NULL,
          last_success_at=CASE WHEN %s THEN now() ELSE last_success_at END
        WHERE id=%s""", (next_due, retry_at, attempt_for_next, bool(subscriptions and not error), job['id']))
    return True


def execute_target(job, collector=None, *, source='server'):
    from .db import connection
    snapshot, error, retryable, retry_after_at = None, None, False, None
    try:
        from .competitor_collector import CollectionError, collect
    except ImportError:
        error = '采集组件未安装，请检查后端运行环境。'
    else:
        try:
            snapshot = (collector or collect)(job['marketplace'], job['kind'], job['value'],
                                               job['postal_code'], job['max_pages'])
        except CollectionError as exc:
            error, retryable, retry_after_at = str(exc), exc.retryable, exc.retry_after_at
            if exc.partial_evidence is not None:
                snapshot = {'evidence': exc.partial_evidence}
        except Exception as exc:
            # Browser and HTTP errors can contain arbitrary response bodies or local paths.
            error = '采集失败，请查看采集服务状态。'
            logger.warning('Competitor collection failed (%s)', type(exc).__name__)
    snapshot = dict(snapshot or {})
    snapshot['evidence'] = {**(snapshot.get('evidence') or {}), 'collection_source': source}
    from .competitor_artifacts import ArtifactValidationError, invalid_evidence, prepare_artifacts
    try:
        prepare_artifacts(snapshot['evidence'], expected_pages=job['max_pages'], failed=bool(error))
    except ArtifactValidationError as exc:
        error, retryable, retry_after_at = str(exc), False, None
        snapshot['evidence'] = invalid_evidence(snapshot['evidence'], error, expected_pages=job['max_pages'])
    with connection() as conn:
        return _publish(conn, job, snapshot, error, retryable, retry_after_at)


class CompetitorWorker:
    def __init__(self, *, collector=None, source='server', marketplaces=None):
        if source not in {'server', 'local_browser'}:
            raise ValueError('Unknown competitor collection source')
        if source == 'local_browser' and (collector is None or not marketplaces):
            raise ValueError('Local browser collection requires a collector and configured marketplaces')
        self.collector = collector
        self.source = source
        self.marketplaces = tuple(marketplaces) if marketplaces is not None else None
        prefix = 'competitor-local-' if source == 'local_browser' else 'competitor-'
        self.worker_id = prefix + uuid4().hex
        self.stopping = threading.Event()
        self._heartbeat_stop = threading.Event()
        self.active = None
        self.runner = None
        self.heartbeat_thread = None

    def heartbeat(self):
        from .db import connection
        while not self._heartbeat_stop.is_set():
            try:
                with connection() as conn:
                    conn.execute("""INSERT INTO competitor_worker_heartbeat(worker_id) VALUES(%s)
                                    ON CONFLICT(worker_id) DO UPDATE SET updated_at=now()""", (self.worker_id,))
                    conn.execute("DELETE FROM competitor_worker_heartbeat WHERE updated_at<now()-interval '1 day'")
                    active = self.active
                    if active:
                        conn.execute("""UPDATE competitor_targets SET lease_expires_at=now()+interval '120 seconds'
                                        WHERE id=%s AND lease_token=%s AND lease_expires_at>now()""", active)
            except Exception:
                logger.exception('Competitor worker heartbeat unavailable')
            self._heartbeat_stop.wait(15)

    def run(self):
        while not self.stopping.is_set():
            try:
                job = claim_target(self.marketplaces)
                if job:
                    self.active = (job['id'], job['lease_token'])
                    try:
                        execute_target(job, collector=self.collector, source=self.source)
                    finally:
                        self.active = None
                    continue
            except Exception:
                logger.exception('Competitor scheduler unavailable')
            self.stopping.wait(5)

    def start(self):
        if self.source == 'server' and os.getenv('COMPETITOR_WORKER_ENABLED', 'true').lower() != 'true':
            return
        self.heartbeat_thread = threading.Thread(target=self.heartbeat, name='competitor-heartbeat', daemon=True)
        self.runner = threading.Thread(target=self.run, name='competitor-run', daemon=True)
        self.heartbeat_thread.start()
        self.runner.start()

    def stop(self, *, wait=False):
        self.stopping.set()
        if not self.runner:
            return
        # An operator closing a local runner can finish the current page sequence
        # while its database lease continues to be renewed.
        self.runner.join(timeout=None if wait else 3)
        self._heartbeat_stop.set()
        self.heartbeat_thread.join(timeout=None if wait else 3)
        from .db import connection
        try:
            with connection() as conn:
                conn.execute('DELETE FROM competitor_worker_heartbeat WHERE worker_id=%s', (self.worker_id,))
        except Exception:
            logger.warning('Could not clear competitor worker heartbeat')
