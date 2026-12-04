"""Use a dedicated visible Chrome/Chromium profile on a monitoring workstation."""
import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
from uuid import uuid4

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'backend'))
from app.competitor_regions import MARKETS


class CommandError(Exception):
    pass


def data_dir():
    if sys.platform == 'win32':
        base = Path(os.getenv('LOCALAPPDATA') or Path.home() / 'AppData/Local')
    elif sys.platform == 'darwin':
        base = Path.home() / 'Library/Application Support'
    else:
        base = Path(os.getenv('XDG_DATA_HOME') or Path.home() / '.local/share')
    directory = (base / 'HOMA/CompetitorMonitor').resolve()
    if directory.is_relative_to(PROJECT):
        raise CommandError('用户数据目录位于项目内，请使用独立的本机用户数据目录。')
    return directory


def write_json(path, data):
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    # The original settings remain readable if the workstation loses power during setup.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
    try:
        with temporary.open('w', encoding='utf-8') as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_sample(path, proof):
    """Publish an immutable manifest and its own bounded, checksummed attachments."""
    manifest = deepcopy(proof)
    evidence = manifest.setdefault('evidence', {})
    artifacts = evidence.pop('_artifacts', [])
    if not isinstance(artifacts, list):
        raise CommandError('试采附件格式无效，证据未保存。')
    expected_pages = manifest.get('requested_pages', 17)
    if type(expected_pages) is not int or not 1 <= expected_pages <= 17:
        raise CommandError('试采计划页数无效，证据未保存。')
    directory = path.with_suffix('.assets')
    prepared, seen = [], set()
    specifications = {'screenshot': ('image/jpeg', '.jpg', 5 * 1024 * 1024),
                      'html': ('application/gzip', '.html.gz', 2 * 1024 * 1024)}
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise CommandError('试采附件格式无效，证据未保存。')
        page, kind, content = artifact.get('page'), artifact.get('kind'), artifact.get('content')
        if type(page) is not int or not 1 <= page <= expected_pages or not isinstance(kind, str) or kind not in specifications:
            raise CommandError('试采附件页码或类型无效，证据未保存。')
        mime_type, extension, limit = specifications[kind]
        if ((page, kind) in seen or artifact.get('mime_type') != mime_type
                or not isinstance(content, bytes) or not 0 < len(content) <= limit):
            raise CommandError('试采附件重复、类型不符或超出大小限制，证据未保存。')
        digest = hashlib.sha256(content).hexdigest()
        if artifact.get('sha256') != digest:
            raise CommandError('试采附件的 SHA-256 校验失败，证据未保存。')
        seen.add((page, kind))
        filename = f'page-{page:02d}{extension}'
        metadata = dict(page=page, kind=kind, mime_type=mime_type, sha256=digest,
                        size_bytes=len(content), file=f'{directory.name}/{filename}')
        prepared.append((filename, content, metadata))
    if prepared:
        evidence['local_artifacts'] = [item[2] for item in prepared]
    # Validate JSON before writing files; the manifest never includes binary contents.
    encoded = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    if path.parent.is_symlink() or path.exists() or path.is_symlink() or directory.exists() or directory.is_symlink():
        raise CommandError('该试采证据路径已存在或指向其他目录，未覆盖已有证据。请重新试采。')
    created, temporary, owned_directory = [], None, False
    try:
        if prepared:
            directory.mkdir(mode=0o700)
            owned_directory = True
            for filename, content, _ in prepared:
                target = directory / filename
                with target.open('xb') as out:
                    created.append(target)
                    out.write(content)
                    out.flush()
                    os.fsync(out.fileno())
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            out.write(encoded)
            out.flush()
            os.fsync(out.fileno())
        # Unlike replace(), link() publishes atomically and refuses an existing name.
        os.link(temporary, path)
    except Exception:
        for target in created:
            target.unlink(missing_ok=True)
        if owned_directory:
            directory.rmdir()
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def settings_path(market):
    return data_dir() / 'settings' / (market + '.json')


def settings(market):
    path = settings_path(market)
    try:
        config = json.loads(path.read_text(encoding='utf-8'))
        if config['market'] != market or not isinstance(config['profile_dir'], str) or not config['profile_dir']:
            raise ValueError()
        path_value = config['browser_path']
        if path_value is not None and (not isinstance(path_value, str) or not path_value):
            raise ValueError()
        return config
    except FileNotFoundError:
        raise CommandError(f'尚未设置 {market} 站点，请先运行 setup --market {market}。') from None
    except (ValueError, KeyError, TypeError):
        raise CommandError(f'{path} 配置无效，请重新运行 setup --market {market}。') from None


def configured_markets(market):
    if market:
        return [market]
    result = [key for key in MARKETS if settings_path(key).is_file()]
    if not result:
        raise CommandError('此电脑尚未配置监控站点，请先运行 setup --market US。')
    return result


def checked_profile(value):
    path = Path(value).expanduser().absolute()
    if path.resolve().is_relative_to(PROJECT):
        raise CommandError('请选择项目目录之外的专用浏览器配置目录。')
    return str(path)


def checked_browser(value):
    if not value:
        return None
    path = Path(value).expanduser().resolve()
    if path.is_dir() and path.suffix == '.app':
        path = path / 'Contents/MacOS' / path.stem
    if not path.is_file() or not os.access(path, os.X_OK):
        raise CommandError(f'找不到可执行的浏览器文件 {path}。请用 --browser-path 指定已安装的 Chrome 或 Chromium。')
    return str(path)


def browser_session(config, setup=False):
    from playwright.sync_api import sync_playwright
    from app.competitor_collector import _open
    from app.competitor_local_browser import local_browser_context, check_local_location

    market = config['market']
    region = MARKETS[market]
    host = region['domain']
    with sync_playwright() as playwright, local_browser_context(
        playwright, checked_profile(config['profile_dir']), checked_browser(config['browser_path']),
        marketplace=market, initialize=setup,
    ) as context:
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(10000)
        _open(page, f'https://{host}/', host)
        if setup:
            print(f"{market} · {region['region']} · 目标邮编 {region['postal_code']}", flush=True)
            print('请在专用窗口的配送地点中手动设置以上邮编。', flush=True)
            print('设置完成后返回此终端按回车，程序将关闭窗口并保存配置。', flush=True)
            input()
        else:
            return check_local_location(page, market, region['postal_code'])


def setup(args):
    market = args.market
    try:
        previous = settings(market)
    except CommandError:
        previous = {}
    profile = checked_profile(args.profile_dir or previous.get('profile_dir') or data_dir() / 'profiles')
    browser = checked_browser(args.browser_path or previous.get('browser_path'))
    config = dict(market=market, profile_dir=profile, browser_path=browser)
    browser_session(config, setup=True)
    path = settings_path(market)
    write_json(path, config)
    print(f'已保存本机设置 {path}\n专用配置根目录 {profile}\n请运行 check --market {market} 核验实际配送地。')


def check(args):
    for market in configured_markets(args.market):
        label = browser_session(settings(market))
        print(f"{market} 配送地核验通过 · {label} · 邮编 {MARKETS[market]['postal_code']}")


def collect_with(config, market, kind, value, postal, depth):
    from app.competitor_local_browser import collect_local

    return collect_local(market, kind, value, postal, depth,
                         profile_dir=config['profile_dir'], executable_path=config['browser_path'])


def sample(args):
    from app.competitor_collector import CollectionError

    keyword = ' '.join(args.keyword.split())
    if not keyword or len(keyword) > 200 or '\x00' in keyword:
        raise CommandError('请输入 1 至 200 个字符的搜索词。')
    config = settings(args.market)
    postal = MARKETS[args.market]['postal_code']
    proof = dict(marketplace=args.market, postal_code=postal, keyword=keyword, requested_pages=args.pages,
                 collection_source='local_browser', started_at=datetime.now(timezone.utc).isoformat())
    try:
        result = collect_with(config, args.market, 'keyword', keyword, postal, args.pages)
    except CollectionError as exc:
        evidence = dict(exc.partial_evidence or {})
        evidence.setdefault('completed_pages', 0)
        evidence.setdefault('collection_source', 'local_browser')
        evidence['reason_code'] = exc.code
        proof.update(status='failed', error=str(exc), data=None, evidence=evidence)
    else:
        proof.update(status='success', data=result['data'], evidence=result['evidence'])
    now = datetime.now(timezone.utc)
    proof['finished_at'] = now.isoformat()
    path = data_dir() / 'samples' / f"{args.market}-{now:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}.json"
    write_sample(path, proof)
    if proof['status'] == 'failed':
        raise CommandError(f"试采中断，已核验 {proof['evidence']['completed_pages']} 页。{proof['error']}。诊断证据 {path}")
    ending = '已到结果末页' if proof['data'].get('end_reason') == 'end_of_results' else '已达采集深度'
    print(f"试采完成 · {args.market} {postal} · {keyword} · 实采 {proof['data']['pages']}/{args.pages} 页 · "
          f"{len(proof['data']['results'])} 条商品卡片 · {ending}\n证据 {path}")


def serve(configs, stopping):
    if not os.getenv('DATABASE_URL', '').strip():
        raise CommandError('请先设置 DATABASE_URL，连接同一套 HOMA PostgreSQL；可用本机数据库或受信任的 SSH 隧道。')
    from app.db import connection, pool
    from app.competitor_worker import CompetitorWorker

    def collect(market, kind, value, postal, depth):
        return collect_with(configs[market], market, kind, value, postal, depth)

    worker = None
    try:
        try:
            pool.wait(timeout=10)
            with connection() as conn:
                conn.execute('SELECT max_pages FROM competitor_targets LIMIT 0')
                conn.execute('SELECT id FROM competitor_runs LIMIT 0')
                conn.execute('SELECT run_id,page,kind,mime_type,sha256,size_bytes,content FROM competitor_artifacts LIMIT 0')
                conn.execute('SELECT updated_at FROM competitor_worker_heartbeat LIMIT 0')
        except Exception:
            raise CommandError('无法读取 HOMA 竞品监控数据库。请核对 DATABASE_URL、隧道、账号权限及数据库迁移。') from None
        worker = CompetitorWorker(collector=collect, source='local_browser', marketplaces=tuple(configs))
        worker.start()
        print(f"本机四小时采集已启动 · {', '.join(configs)} · 按 Ctrl+C 停止。", flush=True)
        while not stopping.wait(1):
            pass
    finally:
        try:
            if worker is not None:
                print('正在停止领取新任务，并等待当前采集结束。', flush=True)
                worker.stop(wait=True)
        finally:
            pool.close()


def run(args):
    configs = {market: settings(market) for market in configured_markets(args.market)}
    for config in configs.values():
        checked_browser(config['browser_path'])
        checked_profile(config['profile_dir'])
    stopping = threading.Event()
    originals = {}

    def request_stop(signum, frame):
        stopping.set()

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            originals[signum] = signal.signal(signum, request_stop)
        serve(configs, stopping)
    finally:
        for signum, handler in originals.items():
            signal.signal(signum, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description='在本机 Chrome 或 Chromium 中核验配送地并采集竞品页面。')
    commands = parser.add_subparsers(dest='command', required=True)
    for name, handler, summary in [('setup', setup, '设置本机站点专用浏览器'),
                                    ('check', check, '核验已保存配送地'),
                                    ('sample', sample, '试采关键词并保存本地证据'),
                                    ('run', run, '启动四小时调度')]:
        command = commands.add_parser(name, help=summary)
        command.set_defaults(handler=handler)
        command.add_argument('--market', choices=MARKETS, type=str.upper,
                             required=name in {'setup', 'sample'}, help='亚马逊站点')
        if name == 'setup':
            command.add_argument('--browser-path', help='本机 Chrome/Chromium 可执行文件（macOS 也可指定 .app）')
            command.add_argument('--profile-dir', help='专用配置根目录，每站使用独立子目录')
        elif name == 'sample':
            command.add_argument('--keyword', required=True, help='单个搜索词')
            command.add_argument('--pages', type=int, default=2, choices=range(1,18), help='搜索页数，默认 2')
    args = parser.parse_args(argv)
    try:
        args.handler(args)
    except KeyboardInterrupt:
        return 130
    except EOFError:
        print('请在可交互终端中运行 setup，完成浏览器设置后按回车。', file=sys.stderr)
        return 1
    except ImportError:
        print('缺少运行组件。请在项目根目录执行 python -m pip install -r backend/requirements.txt。', file=sys.stderr)
        return 1
    except (CommandError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        from app.competitor_collector import CollectionError
        if isinstance(exc, CollectionError):
            print(str(exc), file=sys.stderr)
        else:
            print(f'操作未完成（{type(exc).__name__}）。请检查浏览器、专用目录和本机运行环境。', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
