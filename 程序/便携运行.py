"""Resolve app data, installed official Chrome stable, and verified private pages."""
from pathlib import Path
import os
import re
import shutil
import sys
import tempfile
import time


def app_root():
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def configure_runtime():
    root = app_root()
    # Ignore browser/node paths inherited from the build computer or another app.
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(root / '浏览器')
    os.environ.pop('PLAYWRIGHT_NODEJS_PATH', None)
    os.environ['PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD'] = '1'
    os.environ['PYTHONUTF8'] = '1'
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    return root


def _registry_chrome_paths():
    if os.name != 'nt':
        return []
    import winreg
    paths = []
    key = r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe'
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                    value, kind = winreg.QueryValueEx(handle, None)
                if isinstance(value, str) and kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    value = os.path.expandvars(value).strip()
                    if len(value) >= 2 and value[0] == value[-1] == '"':
                        value = value[1:-1]
                    paths.append(value)
            except OSError:
                continue
    return paths


def _chrome_candidates():
    candidates = _registry_chrome_paths()
    for variable in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
        base = os.environ.get(variable)
        if base:
            candidates.append(str(Path(base) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'))
    return candidates


def _windows_version_string(path, field):
    """Read version metadata with Windows APIs, without running the executable."""
    if os.name != 'nt' or field not in ('ProductName', 'ProductVersion', 'FileVersion'):
        return ''
    import ctypes
    from ctypes import wintypes
    try:
        version = ctypes.WinDLL('version', use_last_error=True)
        version.GetFileVersionInfoSizeW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD))
        version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        version.GetFileVersionInfoW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID)
        version.GetFileVersionInfoW.restype = wintypes.BOOL
        version.VerQueryValueW.argtypes = (wintypes.LPCVOID, wintypes.LPCWSTR,
                                           ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT))
        version.VerQueryValueW.restype = wintypes.BOOL
        unused = wintypes.DWORD()
        size = version.GetFileVersionInfoSizeW(str(path), ctypes.byref(unused))
        if not 0 < size <= 4 * 1024 * 1024:
            return ''
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return ''
        pointer, length = ctypes.c_void_p(), wintypes.UINT()
        translations = []
        if version.VerQueryValueW(buffer, r'\VarFileInfo\Translation', ctypes.byref(pointer), ctypes.byref(length)):
            words = ctypes.cast(pointer, ctypes.POINTER(wintypes.WORD))
            for index in range(min(length.value // 4, 16)):
                translations.append(f'{words[index * 2]:04x}{words[index * 2 + 1]:04x}')
        translations.extend(('040904b0', '040904e4', '000004b0'))
        for translation in dict.fromkeys(translations):
            query = '\\StringFileInfo\\' + translation + '\\' + field
            if version.VerQueryValueW(buffer, query, ctypes.byref(pointer), ctypes.byref(length)):
                if pointer.value and 0 < length.value <= 256:
                    return ctypes.wstring_at(pointer, length.value).rstrip('\x00')
    except (OSError, ValueError, TypeError, AttributeError):
        return ''
    return ''


def _windows_product_name(path):
    return _windows_version_string(path, 'ProductName')


def find_installed_chrome():
    """Accept official stable metadata only in registered or standard install paths."""
    if sys.platform == 'darwin':
        mac_candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            shutil.which("google-chrome"),
            shutil.which("google-chrome-stable"),
            shutil.which("chrome"),
        ]
        for candidate in mac_candidates:
            if candidate and Path(candidate).is_file():
                return Path(candidate).resolve()
    root, seen = app_root().resolve(), set()
    for value in _chrome_candidates():
        try:
            if (not isinstance(value, (str, os.PathLike)) or not str(value)
                    or str(value).startswith(('\\\\', '//')) or '://' in str(value)
                    or any(ord(char) < 32 for char in str(value))):
                continue
            path = Path(value)
            if not path.is_absolute() or path.name.casefold() != 'chrome.exe':
                continue
            path = path.resolve()
            canonical = os.path.normcase(str(path))
            if canonical in seen:
                continue
            seen.add(canonical)
            if path.is_relative_to(root) or str(path).startswith(('\\\\', '//')):
                continue
            parts = {part.casefold() for part in path.parts}
            if parts & {'chrome beta', 'chrome dev', 'chrome sxs', 'chrome for testing', 'chromium'}:
                continue
            if path.is_file() and _windows_product_name(path) == 'Google Chrome':
                return path
        except (OSError, ValueError, TypeError):
            continue
    raise RuntimeError('未找到本机已安装的正式版 Google Chrome（稳定版）。请先安装正式版 Chrome 后重试。')


def browser_launch_options(playwright, *, headless=False, args=None):
    configure_runtime()
    executable = find_installed_chrome()
    if args is not None and not isinstance(args, (list, tuple)):
        raise RuntimeError('浏览器启动参数无效；检查仅使用新的独立无痕会话。')
    arguments = list(args or ())
    forbidden = ('--user-data-dir', '--profile-directory', '--incognito=', '--guest', '--app',
                 '--force-dark-mode', '--remote-debugging-', '--no-startup-window', '--headless')
    if any(not isinstance(argument, str) or not argument.startswith('--')
           or any(ord(character) < 32 for character in argument)
           or argument.casefold().startswith(forbidden)
           for argument in arguments):
        raise RuntimeError('浏览器启动参数无效；检查仅使用新的独立无痕会话。')
    arguments = [argument for argument in arguments if argument != '--incognito'] + ['--incognito']
    return {'executable_path': str(executable), 'headless': headless, 'args': arguments}


class _PrivateContext:
    """Own a fresh Chrome process and its primary Incognito startup page.

    Persistent-context new_page() targets the ordinary profile in Chrome. Never
    call it: only the command-line-created primary Incognito page is delivered.
    All other page/context operations use Playwright's original objects.
    """
    def __init__(self, owner, native, profile, temporary_base):
        self._owner, self._native = owner, native
        self._profile, self._temporary_base = profile, temporary_base
        self._closed, self._page_delivered = False, False
        pages = native.pages
        if len(pages) != 1 or pages[0].is_closed():
            raise RuntimeError('Chrome 未创建唯一的启动无痕页，已停止继续操作。')
        self._startup_page = pages[0]

    def __getattr__(self, name):
        return getattr(self._native, name)

    @property
    def pages(self):
        if self._closed:
            return []
        return [self._startup_page] if not self._startup_page.is_closed() else []

    def new_page(self):
        if self._closed or self._page_delivered or self._startup_page.is_closed():
            raise RuntimeError('每个独立 Chrome 无痕会话仅允许使用其启动页。')
        self._page_delivered = True
        return self._startup_page

    def close(self, **options):
        if self._closed:
            return
        self._closed = True
        failure = False
        interruption = None
        try:
            self._native.close(**options)
        except BaseException as close_failure:
            if isinstance(close_failure, (KeyboardInterrupt, SystemExit)):
                interruption = close_failure
            try:
                self._native.browser.close()
            except BaseException as fallback_failure:
                if isinstance(fallback_failure, (KeyboardInterrupt, SystemExit)):
                    interruption = interruption or fallback_failure
                failure = True
        finally:
            self._owner._remove_context(self)
            if not _remove_temporary_profile(self._profile, self._temporary_base):
                failure = True
        if interruption is not None:
            raise interruption
        if failure:
            raise RuntimeError('Chrome 独立会话未能完全清理，请关闭该程序创建的窗口后重试。') from None


def _remove_temporary_profile(profile, temporary_base):
    """Only delete the exact fresh directory created by this module."""
    profile, temporary_base = Path(profile).resolve(), Path(temporary_base).resolve()
    if profile.parent != temporary_base or not profile.name.startswith('程序独立Chrome-'):
        return False
    for attempt in range(4):
        try:
            shutil.rmtree(profile)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt < 3:
                time.sleep(0.1)
    return False


class _PrivateBrowserManager:
    def __init__(self, playwright, options):
        self._playwright, self._options = playwright, options
        self._contexts, self._closed = [], False

    @property
    def contexts(self):
        return list(self._contexts)

    def is_connected(self):
        if self._closed:
            return False
        if not self._contexts:
            return True
        return any(context.pages and context.browser.is_connected() for context in self._contexts)

    def _remove_context(self, context):
        if context in self._contexts:
            self._contexts.remove(context)

    def new_context(self, **options):
        if self._closed:
            raise RuntimeError('Chrome 无痕会话管理器已关闭。')
        forbidden = {'user_data_dir', 'executable_path', 'channel', 'args', 'headless',
                     'ignore_default_args', 'storage_state', 'downloads_path', 'traces_dir'}
        if forbidden.intersection(options):
            raise RuntimeError('独立无痕会话不能使用已有配置或覆盖浏览器启动设置。')
        temporary_base = Path(tempfile.gettempdir()).resolve()
        profile = Path(tempfile.mkdtemp(prefix='程序独立Chrome-', dir=temporary_base)).resolve()
        native = None
        try:
            native = self._playwright.chromium.launch_persistent_context(str(profile),
                **self._options, **options)
            context = _PrivateContext(self, native, profile, temporary_base)
            self._contexts.append(context)
            return context
        except BaseException as failure:
            if native is not None:
                try:
                    native.close()
                except BaseException:
                    pass
            _remove_temporary_profile(profile, temporary_base)
            if isinstance(failure, (KeyboardInterrupt, SystemExit)):
                raise
            raise RuntimeError('无法启动本机正式版 Chrome 的标准无痕窗口，已停止继续操作。') from None

    def close(self):
        if self._closed:
            return
        self._closed = True
        failed = False
        interruption = None
        for context in list(self._contexts):
            try:
                context.close()
            except BaseException as failure:
                if isinstance(failure, (KeyboardInterrupt, SystemExit)):
                    interruption = interruption or failure
                failed = True
        if interruption is not None:
            raise interruption
        if failed:
            raise RuntimeError('Chrome 独立会话未能完全清理，请关闭该程序创建的窗口后重试。') from None


def launch_private_browser(playwright, *, headless=False, args=None):
    """Create a lazy manager; each new_context starts a new temporary profile."""
    options = browser_launch_options(playwright, headless=headless, args=args)
    arguments = options['args']
    for argument in ('--enable-automation', '--no-first-run', '--disable-background-networking',
                     '--disable-component-update', '--disable-default-apps', '--disable-sync'):
        if argument not in arguments:
            arguments.append(argument)
    return _PrivateBrowserManager(playwright, options)


def safe_browser_product(value):
    return value if (isinstance(value, str) and len(value) <= 64
                     and re.fullmatch(r'Chrome/[0-9]{1,4}(?:\.[0-9]{1,10}){0,3}', value)) else None


def ensure_private_context(browser, context, page):
    """Confirm Chrome's native primary Incognito NTP before external activity.

    DevTools-created OTR contexts deliberately have an ordinary Chrome toolbar.
    Therefore ID isolation alone is insufficient. Check the real internal NTP,
    its Chrome-owned resources, and launch flag, then restore about:blank.
    """
    browser_session, page_session = None, None
    failure_message = '未确认 Chrome 标准无痕窗口，已停止继续操作。'
    try:
        native_browser = context.browser if isinstance(context, _PrivateContext) else browser
        browser_session = native_browser.new_browser_cdp_session()
        contexts = browser_session.send('Target.getBrowserContexts')
        page_session = context.new_cdp_session(page)
        target = page_session.send('Target.getTargetInfo')
        if not isinstance(contexts, dict) or not isinstance(target, dict):
            raise RuntimeError(failure_message)
        ids = contexts.get('browserContextIds')
        info = target.get('targetInfo')
        if (not isinstance(ids, list) or len(ids) > 1024
                or any(not isinstance(item, str) or not 0 < len(item) <= 256 for item in ids)
                or not isinstance(info, dict) or info.get('type') != 'page'):
            raise RuntimeError(failure_message)
        current = info.get('browserContextId')
        if (not isinstance(current, str) or not current or len(current) > 256 or current in ids
                or current == contexts.get('defaultBrowserContextId')):
            raise RuntimeError(failure_message)
        command = browser_session.send('Browser.getBrowserCommandLine')
        arguments = command.get('arguments') if isinstance(command, dict) else None
        if (not isinstance(arguments, list) or len(arguments) > 1024
                or any(not isinstance(argument, str) or len(argument) > 32768 for argument in arguments)
                or '--incognito' not in arguments or '--enable-automation' not in arguments
                or any(argument.startswith(('--guest', '--force-dark-mode')) for argument in arguments)
                or page.url not in ('about:blank', 'chrome://newtab/')):
            raise RuntimeError(failure_message)
        page.goto('chrome://newtab/', wait_until='domcontentloaded', timeout=10000)
        native_ntp = page.evaluate(r"""() => {
            const theme = document.querySelector('link#incognitothemecss');
            return location.href === 'chrome://newtab/' && !!theme &&
                theme.rel === 'stylesheet' &&
                /^chrome:\/\/theme\/css\/incognito_tab_theme\.css(?:\?[0-9]+)?$/.test(theme.href) &&
                !!document.querySelector('body > .content > .icon') &&
                !!document.querySelector('.content > h1') &&
                !!document.querySelector('#cookie-controls') &&
                !document.querySelector('ntp-app');
        }""")
        checked_target = page_session.send('Target.getTargetInfo')
        checked_info = checked_target.get('targetInfo') if isinstance(checked_target, dict) else None
        if (native_ntp is not True or page.url != 'chrome://newtab/' or not isinstance(checked_info, dict)
                or checked_info.get('url') != 'chrome://newtab/'
                or checked_info.get('type') != 'page' or checked_info.get('browserContextId') != current):
            raise RuntimeError(failure_message)
        product = None
        try:
            version = browser_session.send('Browser.getVersion')
            product = safe_browser_product(version.get('product')) if isinstance(version, dict) else None
        except Exception:
            pass
        page.goto('about:blank', wait_until='domcontentloaded', timeout=10000)
        if page.url != 'about:blank':
            raise RuntimeError(failure_message)
        return {'confirmed': True, 'product': product}
    except Exception:
        raise RuntimeError(failure_message) from None
    finally:
        for session in (page_session, browser_session):
            if session is not None:
                try:
                    session.detach()
                except Exception:
                    pass


def page_cookie_names(page):
    """Return names only from the current target, including HttpOnly cookies.

    Persistent-context cookies() addresses the ordinary profile, so use the page
    CDP session. Values, domains, and cookie contents never leave this helper.
    """
    session = None
    try:
        session = page.context.new_cdp_session(page)
        result = session.send('Network.getCookies', {'urls': [page.url]})
        cookies = result.get('cookies') if isinstance(result, dict) else None
        if not isinstance(cookies, list) or len(cookies) > 10000:
            raise ValueError()
        names = set()
        for cookie in cookies:
            name = cookie.get('name') if isinstance(cookie, dict) else None
            if not isinstance(name, str) or len(name) > 4096:
                raise ValueError()
            names.add(name)
        return names
    except Exception:
        raise RuntimeError('无法读取当前无痕页面的登录状态。') from None
    finally:
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass


def _poster_browser_options(profile, identity):
    """Reuse the publishing project's Apostate resolver without its account data."""
    import json
    import platform
    import subprocess

    project = Path(os.environ.get('POSTER_PROJECT_DIR') or
                   Path.home() / 'Documents' / 'ChatGPT' / 'ins和Facebook 批量发文' / 'meta-scheduler')
    module = project / 'lib' / 'poster-browser.js'
    if not module.is_file():
        raise RuntimeError('找不到发布项目的 lib/poster-browser.js，请设置 POSTER_PROJECT_DIR 指向 meta-scheduler。')
    node = shutil.which('node')
    if not node:
        node = next((str(p) for p in (project / 'runtime' / 'node.exe',
                    Path('/opt/homebrew/bin/node'), Path('/usr/local/bin/node')) if p.is_file()), None)
    if not node:
        raise RuntimeError('连接发布项目需要 Node.js，请安装 Node.js 或将其加入 PATH。')
    executable = os.environ.get('POSTER_APOSTATE_PATH')
    if not executable and sys.platform == 'darwin':
        cache = Path(os.environ.get('APOSTATE_CACHE_DIR') or Path.home() / 'Library' / 'Caches' / 'apostate')
        architecture = 'macos-arm64' if platform.machine() == 'arm64' else 'macos-x64'
        candidates = list(cache.glob(f'*/{architecture}/install/Chromium.app/Contents/MacOS/Chromium'))
        candidates = [p for p in candidates if re.fullmatch(r'\d+(?:\.\d+){3}', p.parents[5].name)]
        candidates.sort(key=lambda p: tuple(map(int, p.parents[5].name.split('.'))), reverse=True)
        executable = next((str(p) for p in candidates if p.is_file()), None)
    if not executable or not Path(executable).is_file():
        raise RuntimeError('未找到 Apostate 内核，请设置 POSTER_APOSTATE_PATH；不会回退到本地 Chrome 或无痕模式。')
    bridge = """
import { pathToFileURL } from 'node:url';
const { accountBrowser } = await import(pathToFileURL(process.argv[1]).href);
const result = await accountBrowser(process.argv[2], process.argv[3], { metadata: { browserType: 'apostate' } });
process.stdout.write(JSON.stringify(result));
"""
    environment = dict(os.environ, POSTER_APOSTATE_PATH=str(Path(executable).resolve()))
    try:
        result = subprocess.run([node, '--input-type=module', '-e', bridge, str(module.resolve()),
                                 str(profile), identity], capture_output=True, text=True,
                                encoding='utf-8', timeout=20, env=environment, check=True)
        options = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise RuntimeError('读取发布项目的 Apostate 配置失败，请检查 Node.js、发布项目依赖及该环境的 fingerprint.json。') from None
    if not isinstance(options, dict) or not options.get('launch', {}).get('executablePath'):
        raise RuntimeError('发布项目没有返回 Apostate 内核配置，已停止启动。')
    return options


class _FingerprintBrowserManager:
    """One persistent Apostate environment per identity, owned by this app."""
    def __init__(self, playwright, headless):
        self._playwright, self._headless = playwright, headless
        self._contexts, self._closed = [], False

    @property
    def contexts(self):
        return list(self._contexts)

    def is_connected(self):
        return not self._closed and any(context.browser.is_connected() for context in self._contexts)

    def new_context(self, *, account_key=None, **options):
        import hashlib
        if self._closed:
            raise RuntimeError('Apostate 环境管理器已关闭。')
        if not isinstance(account_key, str) or not account_key.strip():
            raise ValueError('启动 Apostate 需要账号环境标识。')
        forbidden = {'user_data_dir', 'executable_path', 'channel', 'args', 'headless',
                     'ignore_default_args', 'storage_state', 'env'}
        if forbidden.intersection(options):
            raise ValueError('不能覆盖 Apostate 的内核、持久化目录或启动参数。')
        identity = hashlib.sha256(account_key.strip().casefold().encode('utf-8')).hexdigest()
        profile = app_root() / '运行记录' / '浏览器环境' / identity
        profile.mkdir(parents=True, exist_ok=True)
        settings = _poster_browser_options(profile, identity)
        arguments = settings.get('args', [])
        if (not isinstance(arguments, list) or any(not isinstance(arg, str) for arg in arguments)
                or any(arg.startswith(('--incognito', '--guest', '--user-data-dir', '--profile-directory')) for arg in arguments)
                or not any(arg.startswith('--fingerprint=') for arg in arguments)):
            raise RuntimeError('Apostate 启动配置无效，禁止启动无痕或访客模式。')
        config = settings.get('config', {})
        launch = dict(executable_path=settings['launch']['executablePath'], headless=self._headless,
                      args=arguments + ['--disable-notifications'], locale=config.get('locale', 'en-US'),
                      no_viewport=not self._headless)
        launch.update(options)
        if launch.get('viewport') is not None:
            launch['no_viewport'] = False
        context = None
        try:
            context = self._playwright.chromium.launch_persistent_context(
                str(profile / 'browser-apostate'), **launch)
            self._contexts.append(context)
            context.on('close', lambda *_: self._contexts.remove(context) if context in self._contexts else None)
            return context
        except BaseException as failure:
            if context is not None:
                context.close()
            if isinstance(failure, (KeyboardInterrupt, SystemExit)):
                raise
            raise RuntimeError('Apostate 环境启动失败，请检查内核是否可执行，或该账号环境是否已被其他窗口占用；不会改用无痕模式。') from None

    def close(self):
        self._closed = True
        failure = None
        for context in list(self._contexts):
            try:
                context.close()
            except BaseException as error:
                failure = error
        if failure is not None:
            raise failure


def launch_fingerprint_browser(playwright, *, headless=False):
    configure_runtime()
    # Resolve dependencies before the queue starts; missing kernels are not account failures.
    _poster_browser_options(app_root() / '运行记录' / '浏览器环境' / '_preflight', 'preflight')
    return _FingerprintBrowserManager(playwright, headless)


def ensure_fingerprint_context(browser, context, page):
    """Check the selected kernel launched with a persistent, non-incognito profile."""
    if context not in browser.contexts or page.context != context:
        raise RuntimeError('页面不属于本次 Apostate 环境。')
    session = context.browser.new_browser_cdp_session()
    try:
        arguments = session.send('Browser.getBrowserCommandLine').get('arguments', [])
        if (any(arg.startswith(('--incognito', '--guest')) for arg in arguments)
                or not any(arg.startswith('--fingerprint=') for arg in arguments)
                or not any(arg.startswith('--user-data-dir=') for arg in arguments)):
            raise RuntimeError('未确认 Apostate 的非无痕持久化环境，已停止继续操作。')
    finally:
        session.detach()
