"""Validate captured bytes before publishing an observation; never serialize bytes as JSON."""
from copy import deepcopy
from hashlib import sha256


ARTIFACT_TYPES = {'screenshot': ('image/jpeg', 5 * 1024 * 1024),
                  'html': ('application/gzip', 2 * 1024 * 1024)}


class ArtifactValidationError(ValueError):
    pass


def prepare_artifacts(evidence, *, expected_pages, failed=False):
    """Return detached JSON metadata and validated bytes, including failed-page evidence.

    Old observations without verification remain readable. New verified observations
    must have complete, internally consistent proof before they can be successful.
    """
    if evidence is not None and not isinstance(evidence, dict):
        raise ArtifactValidationError('页面证据清单格式无效')
    raw = dict(evidence or {})
    attachments = raw.pop('_artifacts', [])
    clean = deepcopy(raw)
    if not isinstance(attachments, list) or len(attachments) > 34:
        raise ArtifactValidationError('页面证据附件数量无效')
    artifacts, keys = [], set()
    pages = clean.get('pages') or []
    if not isinstance(pages, list) or any(not isinstance(p, dict) for p in pages):
        raise ArtifactValidationError('页面证据清单格式无效')
    verified = clean.get('verification') is not None
    if verified and any(type(p.get('page')) is not int or not 1 <= p['page'] <= expected_pages for p in pages):
        raise ArtifactValidationError('页面证据页码无效')
    page_map = {p.get('page'): p for p in pages if type(p.get('page')) is int}
    for item in attachments:
        if not isinstance(item, dict):
            raise ArtifactValidationError('页面证据附件格式无效')
        number, kind = item.get('page'), item.get('kind')
        if (type(number) is not int or not 1 <= number <= expected_pages
                or not isinstance(kind, str) or kind not in ARTIFACT_TYPES):
            raise ArtifactValidationError('页面证据页码或类型无效')
        key = (number, kind)
        if key in keys:
            raise ArtifactValidationError('同页证据重复，无法唯一核验')
        keys.add(key)
        mime, limit = ARTIFACT_TYPES[kind]
        content = item.get('content')
        if (not isinstance(content, bytes) or not content or len(content) > limit
                or item.get('mime_type') != mime):
            raise ArtifactValidationError('页面证据内容、大小或类型无效')
        digest = sha256(content).hexdigest()
        if item.get('sha256') != digest:
            raise ArtifactValidationError('页面证据校验值不符')
        metadata = page_map.get(number, {}).get(kind)
        if (not isinstance(metadata, dict) or metadata.get('sha256') != digest
                or metadata.get('size_bytes') != len(content) or metadata.get('mime_type') != mime):
            raise ArtifactValidationError('页面证据与采集清单不一致')
        artifacts.append(dict(page=number, kind=kind, mime_type=mime, sha256=digest,
                              size_bytes=len(content), content=content))
    verification = clean.get('verification')
    if verification is not None:
        if not isinstance(verification, dict) or verification.get('requested_pages') != expected_pages:
            raise ArtifactValidationError('自动检查的目标页数与监控配置不一致')
        sets = {}
        for field in ('captured_pages', 'passed_pages', 'failed_pages', 'missing_pages'):
            numbers = verification.get(field)
            if (not isinstance(numbers, list) or any(type(n) is not int or not 1 <= n <= expected_pages for n in numbers)
                    or len(set(numbers)) != len(numbers)):
                raise ArtifactValidationError('自动检查的页清单无效')
            sets[field] = set(numbers)
        captured = {number for number, kind in keys if kind == 'screenshot'}
        if sets['captured_pages'] != captured:
            raise ArtifactValidationError('自动检查的截图数量与附件不一致')
        passed = sets['passed_pages']
        if (passed & sets['failed_pages'] or passed & sets['missing_pages']
                or sets['failed_pages'] & sets['missing_pages']):
            raise ArtifactValidationError('同一页出现相互矛盾的检查状态')
        if len(page_map) != len(pages) or set(page_map) != passed | sets['failed_pages']:
            raise ArtifactValidationError('逐页检查与轮次汇总不一致')
        for number in passed:
            page = page_map[number]
            checks = page.get('checks')
            if (page.get('status') != 'passed' or not page.get('captured_at')
                    or not all((number, kind) in keys for kind in ARTIFACT_TYPES)
                    or not isinstance(checks, list) or not checks
                    or any(not isinstance(c, dict) or c.get('status') != 'passed' for c in checks)):
                raise ArtifactValidationError('通过页缺少当次截图、页面摘录或检查记录')
        if not failed:
            end = verification.get('end_reason')
            if (verification.get('status') != 'passed' or sets['failed_pages'] or sets['missing_pages']
                    or not passed or passed != set(range(1, max(passed) + 1))
                    or end not in {'depth_limit', 'end_of_results'}
                    or (end == 'depth_limit' and len(passed) != expected_pages)
                    or (end == 'end_of_results' and page_map[max(passed)].get('has_next') is not False)):
                raise ArtifactValidationError('采集未通过完整轮次检查，不能发布成功结果')
    elif artifacts:
        raise ArtifactValidationError('新增截图缺少逐页自动检查清单')
    return clean, artifacts


def store_artifacts(conn, run_id, artifacts):
    for artifact in artifacts:
        conn.execute('''INSERT INTO competitor_artifacts
            (run_id,page,kind,mime_type,sha256,size_bytes,content)
            VALUES (%s,%s,%s,%s,%s,%s,%s)''',
            (run_id, artifact['page'], artifact['kind'], artifact['mime_type'],
             artifact['sha256'], artifact['size_bytes'], artifact['content']))


def invalid_evidence(evidence, message, *, expected_pages):
    """Keep diagnostics, but never retain invalid bytes or claim they were verified."""
    source = evidence if isinstance(evidence, dict) else {}
    clean = {key: value for key, value in source.items() if key != '_artifacts'}
    clean = deepcopy(clean)
    clean['reason_code'] = 'evidence_invalid'
    clean['evidence_error'] = message
    clean['completed_pages'] = 0
    raw_pages = clean.get('pages')
    pages = {}
    for page in raw_pages if isinstance(raw_pages, list) else []:
        if isinstance(page, dict) and type(page.get('page')) is int and 1 <= page['page'] <= expected_pages:
            pages[page['page']] = page
    clean['pages'] = list(pages.values())
    clean['verification'] = dict(status='failed', requested_pages=expected_pages,
        captured_pages=[], passed_pages=[], failed_pages=sorted(pages), end_reason='failed',
        missing_pages=[n for n in range(1, expected_pages + 1) if n not in pages])
    for page in clean.get('pages', []):
        page.pop('screenshot', None)
        page.pop('html', None)
        page.pop('screenshot_url', None)
        page.pop('html_url', None)
        page['status'] = 'failed'
        page['error'] = message
        if not isinstance(page.get('checks'), list):
            page['checks'] = []
        page['checks'].append(dict(code='evidence_integrity', label='证据完整性',
                                                status='failed', detail=message))
    return clean
