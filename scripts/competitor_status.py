#!/usr/bin/env python3
"""Read a keyword monitor's recent four-hour slots and retries as JSON from DATABASE_URL."""
import argparse
import hashlib
import json
import os
import sys
from uuid import UUID

import psycopg
from psycopg.rows import dict_row


def fingerprint(items):
    return hashlib.sha256(json.dumps(items, ensure_ascii=False, default=str, sort_keys=True).encode()).hexdigest()


def verification_passed(verification, depth):
    """Describe saved evidence quality without changing collection or worker health states."""
    if not isinstance(verification, dict) or verification.get('status') != 'passed':
        return False
    requested = verification.get('requested_pages')
    if type(requested) is not int or requested != depth or requested < 1:
        return False

    def pages(name):
        values = verification.get(name)
        if (not isinstance(values, list) or any(type(n) is not int or not 1 <= n <= requested for n in values)
                or len(values) != len(set(values))):
            return None
        return set(values)

    passed, captured = pages('passed_pages'), pages('captured_pages')
    if not passed or captured != passed or pages('failed_pages') != set() or pages('missing_pages') != set():
        return False
    remaining = set(range(1, requested + 1)) - passed
    end_reason = verification.get('end_reason')
    if end_reason == 'depth_limit':
        return not remaining and ('not_applicable_pages' not in verification or pages('not_applicable_pages') == set())
    if end_reason != 'end_of_results' or passed != set(range(1, max(passed) + 1)):
        return False
    # Earlier summaries did not include the explicit, confirmed-out-of-range list.
    return 'not_applicable_pages' not in verification or pages('not_applicable_pages') == remaining


def recent_slots(conn, subscription_id, target_id, limit):
    # Bound by slots, not rows. A retry at the edge of the window must retain its earlier attempts.
    attempts = conn.execute("""
        WITH recent AS (
            SELECT DISTINCT r.scheduled_at
            FROM competitor_runs r JOIN competitor_subscription_runs sr ON sr.run_id=r.id
            WHERE sr.subscription_id=%(subscription)s AND r.target_id=%(target)s
            ORDER BY r.scheduled_at DESC LIMIT %(limit)s
        )
        SELECT r.id,r.scheduled_at,r.observed_at,r.attempt,r.status,r.error,
               CASE WHEN r.status='success' THEN r.data->>'pages' ELSE r.evidence->>'completed_pages' END AS pages,
               COALESCE(jsonb_array_length(CASE WHEN r.status='success' THEN r.data->'results'
                                                ELSE r.evidence->'results' END),0) AS cards,
               r.data->>'end_reason' AS end_reason,r.evidence->>'failed_page' AS failed_page,
               r.evidence->'verification' AS verification
        FROM competitor_runs r JOIN recent USING(scheduled_at)
        JOIN competitor_subscription_runs sr ON sr.run_id=r.id
        WHERE r.target_id=%(target)s AND sr.subscription_id=%(subscription)s
        ORDER BY r.scheduled_at DESC,r.attempt ASC
    """, {'subscription': subscription_id, 'target': target_id, 'limit': limit}).fetchall()
    slots = []
    for attempt in attempts:
        if not isinstance(attempt.get('verification'), dict):
            attempt['verification'] = None
        scheduled = attempt.pop('scheduled_at')
        if not slots or slots[-1]['scheduled_at'] != scheduled:
            slots.append({'scheduled_at': scheduled, 'attempts': []})
        pages = int(attempt['pages']) if attempt['pages'] is not None else None
        if pages is None and attempt['status'] == 'failed':
            pages = 0
        attempt['pages'] = pages
        if attempt['status'] == 'failed' and pages:
            attempt['status'] = 'partial'
        if attempt['failed_page']:
            attempt['failed_page'] = int(attempt['failed_page'])
        slot = slots[-1]
        slot['attempts'].append(attempt)
        slot.update(status=attempt['status'], pages=pages, cards=attempt['cards'],
                    last_attempt_id=attempt['id'], recovered=len(slot['attempts']) > 1 and attempt['status'] == 'success')
    return slots


def read_report(conn, product_id, marketplace, postal_code, depth, keywords, slot_limit):
    meta = conn.execute("""
        SELECT now() AS checked_at, max(updated_at) AS last_heartbeat,
               COALESCE(max(updated_at)>now()-interval '70 seconds',false) AS online
        FROM competitor_worker_heartbeat
    """).fetchone()
    rows = conn.execute("""
        SELECT t.id,t.value,s.id AS subscription_id,s.enabled,t.next_due_at,t.retry_at,
               COALESCE(t.lease_expires_at>now(),false) AS collecting,
               s.enabled AND COALESCE(t.retry_at,t.next_due_at)<now()-interval '4 hours' AS missed_cadence,
               (SELECT max(r.observed_at) FROM competitor_runs r
                JOIN competitor_subscription_runs sr ON sr.run_id=r.id
                WHERE sr.subscription_id=s.id AND r.target_id=t.id AND r.status='success') AS last_success_at
        FROM competitor_subscriptions s JOIN competitor_targets t ON t.id=s.target_id
        WHERE s.product_id=%s AND t.kind='keyword' AND t.marketplace=%s AND t.postal_code=%s
          AND t.max_pages=%s AND t.value=ANY(%s)
    """, (product_id, marketplace, postal_code, depth, keywords)).fetchall()
    by_keyword = {r['value']: r for r in rows}
    targets = []
    for keyword in keywords:
        row = by_keyword.get(keyword)
        slots = recent_slots(conn, row['subscription_id'], row['id'], slot_limit) if row else []
        latest = slots[0] if slots else {}
        last_attempt = latest['attempts'][-1] if slots else {}
        state = latest.get('status', 'pending')
        if row is None:
            state = 'missing'
        elif not row['enabled']:
            state = 'paused'
        elif row['missed_cadence']:
            state = 'overdue'
        targets.append({
            'keyword': keyword, 'state': state, 'latest_status': latest.get('status'),
            'latest_pages': latest.get('pages'), 'latest_cards': latest.get('cards'),
            'latest_error': last_attempt.get('error'), 'end_reason': last_attempt.get('end_reason'),
            'latest_verification': last_attempt.get('verification'),
            'last_success_at': row['last_success_at'] if row else None,
            'next_attempt_at': (row['retry_at'] or row['next_due_at']) if row and row['enabled'] else None,
            'retry_pending': bool(row and row['enabled'] and row['retry_at']),
            'collecting': bool(row and row['enabled'] and row['collecting']),
            'slots': slots,
        })
    states = {t['state'] for t in targets}
    if not meta['online'] or states - {'success', 'pending'}:
        overall = 'degraded'
    elif 'pending' in states:
        overall = 'pending'
    else:
        overall = 'healthy'
    scope = [str(product_id), marketplace, postal_code, depth]
    # Changes in heartbeat timestamps, wall clock, or CLI keyword order do not create alerts.
    ordered = sorted(targets, key=lambda t: t['keyword'])
    return {
        'version': 1, 'overall': overall, 'checked_at': meta['checked_at'], 'product_id': product_id,
        'evidence_verified': bool(targets) and all(
            t['latest_status'] == 'success' and verification_passed(t['latest_verification'], depth)
            for t in targets),
        'marketplace': marketplace, 'postal_code': postal_code, 'max_pages': depth, 'slot_limit': slot_limit,
        'worker': {'online': meta['online'], 'last_heartbeat': meta['last_heartbeat']}, 'targets': targets,
        'state_key': fingerprint([scope, meta['online'], [
            (t['keyword'], t['state'], t['latest_error'], t['end_reason'], t['latest_pages'], t['latest_verification'])
            for t in ordered]]),
        'observations_key': fingerprint([scope, [(t['keyword'], t['slots'][0]['last_attempt_id'] if t['slots'] else None)
                                               for t in ordered]]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--product-id', type=UUID, required=True)
    parser.add_argument('--marketplace', required=True)
    parser.add_argument('--postal-code', required=True)
    parser.add_argument('--max-pages', type=int, default=17, choices=range(1, 18))
    parser.add_argument('--keyword', action='append', required=True)
    parser.add_argument('--slots', type=int, default=12, help='Recent recorded scheduling slots per keyword (1–180)')
    options = parser.parse_args()
    keywords = list(dict.fromkeys(' '.join(s.split()).lower() for s in options.keyword))
    if not all(keywords) or not 1 <= options.slots <= 180:
        parser.error('provide nonempty keywords and a slot count between 1 and 180')
    try:
        with psycopg.connect(os.environ['DATABASE_URL'], row_factory=dict_row, connect_timeout=5,
                             options='-c default_transaction_read_only=on -c statement_timeout=10000') as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            conn.execute("SET LOCAL TIME ZONE 'UTC'")
            report = read_report(conn, options.product_id, options.marketplace.upper(), options.postal_code,
                                 options.max_pages, keywords, options.slots)
    except (psycopg.Error, KeyError, ValueError) as exc:
        # Do not print DSNs or client credential details to persistent reports.
        print(json.dumps({'version': 1, 'overall': 'unavailable', 'evidence_verified': False,
                          'error': type(exc).__name__}))
        return 2
    print(json.dumps(report, ensure_ascii=False, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
