"""Visible local Chrome collection with a dedicated profile for each marketplace."""
from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import shutil
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from .competitor_collector import (
    CollectionError, LOCATION, LOCALES, _apply_postal, _browser_failure, _collect_pages,
    _location_matches, _open, _page_gate, _validated_value,
)
from .competitor_regions import MARKETS


ROOT_MARKER = ".homa-competitor-profiles-v1"
MARKET_MARKER = ".homa-competitor-market-v1"


def _profile_error(message):
    return CollectionError(message, "local_profile")


def _direct_path(path):
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise _profile_error("专用浏览器目录不能使用符号链接或目录联接。")


def _managed_dir(path, marker_name, *, initialize):
    """A marker directory is created atomically and only on first use of an empty directory."""
    _direct_path(path)
    if not path.exists():
        if not initialize:
            raise _profile_error("请先运行 setup 初始化专用浏览器目录。")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir():
        raise _profile_error("指定位置不是专用浏览器目录。")
    if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():
        raise _profile_error("专用浏览器目录必须归当前系统用户所有。")
    marker = path / marker_name
    _direct_path(marker)
    if marker.is_dir():
        return
    if not initialize:
        raise _profile_error("请先运行 setup 初始化专用浏览器目录。")
    if any(path.iterdir()):
        raise _profile_error("请选择新的空目录。已有浏览器资料或其他文件的目录不能用于初始化。")
    marker.mkdir(mode=0o700, exist_ok=True)
    if os.name == "posix":
        path.chmod(0o700)


@contextmanager
def _market_lock(root, market):
    # The descriptor releases the lock on normal exit and process crashes.
    # Keep the file in place so concurrent starters always lock the same inode.
    lock_path = root / f".{market}.lock"
    _direct_path(lock_path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(lock_path, flags, 0o600), "r+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise _profile_error("该站点的专用浏览器正在使用，请等待当前窗口退出。") from exc
        yield


def _profile_root(profile_dir):
    root = Path(profile_dir).expanduser().absolute()
    if ".." in root.parts or str(root).startswith(("//", "\\\\")):
        raise _profile_error("请选择本机的专用浏览器目录。")
    for parent in (root, *root.parents):
        _direct_path(parent)
        # This also refuses a new empty directory nested inside a daily browser profile.
        if (parent / "Local State").is_file() or (parent / "Preferences").is_file():
            raise _profile_error("请选择日常浏览器资料目录之外的专用目录。")
    return root


def _launch(playwright, directory, marketplace, executable_path):
    chromium = playwright.chromium
    options = dict(user_data_dir=directory, headless=False, chromium_sandbox=True, ignore_https_errors=False,
                   accept_downloads=False, locale=LOCALES[marketplace],
                   viewport={"width": 1440, "height": 960})
    if executable_path is not None:
        binary = Path(executable_path).expanduser()
        if (not binary.is_absolute() or str(binary).startswith(("//", "\\\\"))
                or not binary.is_file() or not os.access(binary, os.X_OK)):
            raise CollectionError("请选择本机 Chrome 或 Chromium 可执行文件的绝对路径。", "local_browser")
        return chromium.launch_persistent_context(**options, executable_path=str(binary))
    try:
        return chromium.launch_persistent_context(**options, channel="chrome")
    except BrowserError as exc:
        # Fall back only when the Chrome binary is absent; a locked profile or
        # any other launch failure must not cause a second launch.
        message = str(exc).lower()
        if "is not found" not in message and "executable doesn't exist" not in message:
            raise
    binary = (shutil.which("google-chrome-stable") or shutil.which("google-chrome")
              or shutil.which("chromium") or shutil.which("chromium-browser"))
    if binary:
        return chromium.launch_persistent_context(**options, executable_path=binary)
    if not Path(chromium.executable_path).is_file():
        raise CollectionError("未找到可用浏览器，请安装本机 Chrome 或执行 playwright install chromium。", "local_browser")
    return chromium.launch_persistent_context(**options)


@contextmanager
def local_browser_context(playwright, profile_dir: Path, executable_path: str | None = None, *,
                          marketplace: str | None = None, initialize=False):
    """Yield a headed context. Only explicit setup may claim an unmarked root."""
    market = marketplace or "US"
    if market not in MARKETS:
        raise CollectionError("不支持的市场。", "invalid_target")
    with ExitStack() as locks:
        try:
            root = _profile_root(profile_dir)
            _managed_dir(root, ROOT_MARKER, initialize=initialize)
            locks.enter_context(_market_lock(root, market))
            directory = root / market
            _managed_dir(directory, MARKET_MARKER, initialize=True)
            # Native Chromium owns its Singleton* locking entries. Do not
            # follow a redirected profile or preference file, or remove locks.
            for filename in ("Default", "Local State", "Default/Preferences"):
                _direct_path(directory / filename)
        except OSError as exc:
            raise _profile_error("无法访问专用浏览器目录，请检查本机路径及文件权限。") from exc
        try:
            context = _launch(playwright, directory, market, executable_path)
        except BrowserError as exc:
            raise CollectionError("无法打开可见专用浏览器，请检查桌面会话、浏览器安装、进程沙箱及该站点目录占用情况。", "local_browser") from exc
        try:
            context.set_default_timeout(10000)
            yield context
        except BaseException:
            # Preserve the collection or setup failure even if the browser
            # was already closed by its operator.
            with suppress(BrowserError):
                context.close()
            raise
        else:
            context.close()


def _local_label(page, marketplace, postal_code):
    if marketplace not in MARKETS or not postal_code:
        raise CollectionError("无效的市场或配送邮编。", "invalid_target")
    host = MARKETS[marketplace]["domain"]
    origin = urlsplit(page.url)
    if origin.scheme != "https" or origin.netloc.lower() not in {host, host + ":443"}:
        raise CollectionError("当前标签页不属于所选 Amazon 站点。", "page_mismatch")
    try:
        gate = _page_gate(page)
        if gate:
            raise CollectionError(gate, "challenge")
        label = page.locator(LOCATION).inner_text()
    except BrowserTimeout as exc:
        raise CollectionError("页面未显示可核验的配送邮编。", "location_unverified") from exc
    except BrowserError as exc:
        raise _browser_failure(exc) from exc
    return label.strip()


def verify_local_location(page, marketplace, postal_code, *, accepted=False):
    """Verify the currently displayed location without navigation or submitting a form."""
    label = _local_label(page, marketplace, postal_code)
    if not _location_matches(label, postal_code, marketplace, accepted):
        raise CollectionError("页面配送地与目标邮编不符或无法核实。", "location_unverified")
    return label


def check_local_location(page, marketplace, postal_code):
    """Reconfirm a matching shortened UK/CA code only; never silently replace a wrong address."""
    label = _local_label(page, marketplace, postal_code)
    if _location_matches(label, postal_code, marketplace, False):
        return label
    if marketplace not in {"UK", "CA"} or not _location_matches(label, postal_code, marketplace, True):
        raise CollectionError("页面配送地与目标邮编不符或无法核实。", "location_unverified")
    host = MARKETS[marketplace]["domain"]
    original_url = page.url
    try:
        accepted = _apply_postal(page, host, marketplace, postal_code)
        _open(page, original_url, host)
    except BrowserError as exc:
        raise _browser_failure(exc) from exc
    return verify_local_location(page, marketplace, postal_code, accepted=accepted)


def collect_local(marketplace, kind, value, postal_code, max_pages=3, *, profile_dir, executable_path=None):
    """Collect one job in the visible local browser and identify its evidence source."""
    try:
        value = _validated_value(marketplace, kind, value, postal_code, max_pages)
        with sync_playwright() as playwright:
            with local_browser_context(playwright, profile_dir, executable_path, marketplace=marketplace) as context:
                page = context.pages[0] if context.pages else context.new_page()
                observation = _collect_pages(page, marketplace, kind, value, postal_code, max_pages)
        observation["evidence"]["collection_source"] = "local_browser"
        return observation
    except (CollectionError, BrowserError) as exc:
        failure = exc if isinstance(exc, CollectionError) else _browser_failure(exc)
        evidence = dict(failure.partial_evidence or {})
        evidence.update(collection_source="local_browser", reason_code=failure.code)
        failure.partial_evidence = evidence
        if failure is exc:
            raise
        raise failure from exc
