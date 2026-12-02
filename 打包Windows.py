"""Build a Windows x64 portable app, including Python, Node and the pinned browser."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import ssl
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parent
PYTHON_VERSION = '3.12.10'
BROWSER_FILE = 'apostate-155.0.8059.31-windows-x64.zip'
BROWSER_URL = 'https://github.com/heretic-tech/apostate/releases/download/v0.5.1/' + BROWSER_FILE
BROWSER_SHA256 = '8e55e44fb7f58619461e1d42a947446dcc08a2b46493c420c8e62ae27ab9c7e5'
REQUIREMENTS = ('playwright==1.58.0', 'openpyxl==3.1.5', 'greenlet==3.3.2', 'pyee==13.0.1')


def digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def download(url, path, expected=None):
    path = Path(path)
    if not path.is_file():
        temporary = path.with_suffix(path.suffix + '.part')
        print('Downloading', path.name, flush=True)
        if shutil.which('curl'):
            subprocess.run(['curl', '--fail', '--location', '--silent', '--show-error', '--retry', '2', '--proto', '=https', url, '-o', str(temporary)], check=True)
        else:
            import urllib.request
            context = ssl.create_default_context()
            if Path('/etc/ssl/cert.pem').exists():
                context.load_verify_locations('/etc/ssl/cert.pem')
            with urllib.request.urlopen(url, context=context, timeout=90) as source, temporary.open('wb') as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
        os.replace(temporary, path)
    if expected and digest(path) != expected:
        raise RuntimeError('Download checksum mismatch: ' + path.name)
    return path


def extract(archive, target, prefix=''):
    with zipfile.ZipFile(archive) as package:
        for entry in package.infolist():
            if prefix and not entry.filename.startswith(prefix):
                continue
            relative = entry.filename[len(prefix):]
            if not relative:
                continue
            path = PurePosixPath(relative)
            if path.is_absolute() or '..' in path.parts or '\\' in relative or ':' in relative:
                raise RuntimeError('Unsafe archive path')
            out = Path(target).joinpath(*path.parts)
            if entry.is_dir():
                out.mkdir(parents=True, exist_ok=True)
            else:
                out.parent.mkdir(parents=True, exist_ok=True)
                with package.open(entry) as source, out.open('wb') as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)


def complete_browser_assembly(folder):
    # The pinned upstream ZIP omits Chromium's version assembly (Windows error 14001).
    # Layout follows chrome/app/version_assembly/version_assembly_manifest.template.
    version = BROWSER_FILE.split('-')[1]
    manifest = Path(folder) / (version + '.manifest')
    if not manifest.exists():
        manifest.write_text(
            '<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">'
            f'<assemblyIdentity name="{version}" version="{version}" type="win32"/>'
            '<file name="chrome_elf.dll"/></assembly>', encoding='utf-8')


def make_templates(folder):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    folder.mkdir(parents=True)
    book = Workbook()
    sheet = book.active
    sheet.title = '账号资料'
    sheet['A2'] = '账号资料'
    sheet['A2'].font = Font(size=16, bold=True)
    headers = ['编号', '邮箱', '姓氏', '名字', '出生日期', '性别', '注册密码', 'clientId', 'refreshToken']
    for column, name in enumerate(headers, 1):
        cell = sheet.cell(5, column, name)
        cell.font = Font(color='FFFFFF', bold=True)
        cell.fill = PatternFill('solid', fgColor='24476B')
        sheet.column_dimensions[cell.column_letter].width = 22
    sheet.freeze_panes = 'A6'
    book.save(folder / '批量账号模板.xlsx')
    book.close()
    profile = {name: '' for name in ('姓氏', '名字', '出生日期', '性别', '手机号或邮箱', '密码')}
    templates = {
        '单套资料模板.json': profile,
        '批量资料模板.json': {'settings': {'mail_wait_seconds': 60, 'poll_interval_seconds': 4, 'request_timeout_seconds': 30, 'between_accounts_seconds': 2, 'api_headers': {}}, 'accounts': []},
        '输入节奏模板.json': {'每字间隔毫秒': 120, '字段停顿毫秒': 500},
        '自动填表设置模板.json': {'统一密码': ''},
    }
    for name, value in templates.items():
        (folder / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    for name in ('邮箱原始资料模板.txt', '人员资料模板.txt'):
        (folder / name).write_text('', encoding='utf-8')


def build(cache, output, version=None):
    cache, output = Path(cache).resolve(), Path(output).resolve()
    cache.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    config = json.loads((ROOT / 'release.json').read_text(encoding='utf-8'))
    if version:
        config['version'] = version.removeprefix('v')
    python_archive = download(f'https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip', cache / f'python-{PYTHON_VERSION}-embed-amd64.zip')
    browser_archive = download(BROWSER_URL, cache / BROWSER_FILE, BROWSER_SHA256)
    wheels = cache / 'wheels'
    wheels.mkdir(exist_ok=True)
    subprocess.run([sys.executable, '-m', 'pip', 'download', '--only-binary=:all:', '--platform', 'win_amd64', '--python-version', '3.12', '--implementation', 'cp', '--abi', 'cp312', '--dest', str(wheels), *REQUIREMENTS], check=True)
    with tempfile.TemporaryDirectory(prefix='build-', dir=output) as work:
        app = Path(work) / 'FacebookWorkbench'
        program, python_home = app / '程序', app / 'runtime/python'
        program.mkdir(parents=True)
        for source in (ROOT / '程序').iterdir():
            if source.suffix in ('.py', '.html', '.mjs', '.bat') and not source.name.startswith('测试'):
                shutil.copy2(source, program / source.name)
        (app / 'release.json').write_text(json.dumps(config, indent=2), encoding='utf-8')
        make_templates(app / '模板')
        extract(python_archive, python_home)
        (python_home / 'python312._pth').write_text('python312.zip\n.\nLib/site-packages\n../../程序\nimport site\n', encoding='utf-8')
        for wheel in wheels.glob('*.whl'):
            extract(wheel, python_home / 'Lib/site-packages')
        if not (python_home / 'Lib/site-packages/playwright/driver/node.exe').is_file():
            raise RuntimeError('The Windows Playwright Node runtime is missing.')
        with zipfile.ZipFile(browser_archive) as archive:
            matches = [n for n in archive.namelist() if PurePosixPath(n).name == 'chrome.exe']
        if len(matches) != 1:
            raise RuntimeError('Browser archive has no unique chrome.exe')
        prefix = matches[0][:-len('chrome.exe')]
        extract(browser_archive, app / 'runtime/apostate', prefix)
        complete_browser_assembly(app / 'runtime/apostate')
        bridge = app / 'runtime/browser-config'
        (bridge / 'lib').mkdir(parents=True)
        shutil.copy2(ROOT / '打包资源/poster-browser.js', bridge / 'lib/poster-browser.js')
        (bridge / 'package.json').write_text(json.dumps({'private': True, 'type': 'module', 'dependencies': {'playwright': '1.59.1', 'proxy-chain': '3.0.3'}}), encoding='utf-8')
        npm = shutil.which('npm.cmd') if os.name == 'nt' else shutil.which('npm')
        if not npm:
            raise RuntimeError('Node.js/npm is needed on the build machine only.')
        subprocess.run([npm, 'install', '--omit=dev', '--omit=optional', '--ignore-scripts', '--no-audit', '--no-fund'], cwd=bridge, check=True,
                       env={**os.environ, 'PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD': '1'})
        (app / 'licenses').mkdir()
        shutil.copy2(ROOT / '打包资源/THIRD-PARTY-NOTICES.txt', app / 'licenses/meta-scheduler-MIT.txt')
        environment = {**os.environ, 'GOOS': 'windows', 'GOARCH': 'amd64', 'CGO_ENABLED': '0', 'GOTOOLCHAIN': 'local'}
        subprocess.run(['go', 'build', '-trimpath', '-ldflags=-s -w', '-o', str(app / 'FacebookWorkbench.exe'), str(ROOT / '打包资源/启动器_windows.go')], env=environment, check=True)
        launcher = '@echo off\r\nchcp 65001 >nul\r\ncd /d "%~dp0"\r\n"%~dp0FacebookWorkbench.exe"\r\n'
        (app / '启动程序.bat').write_bytes(launcher.encode('utf-8'))
        # All legacy entry points use bundled dependencies, rather than the developer's Python.
        legacy = '''@echo off\r
setlocal\r
chcp 65001 >nul\r
set "PYTHONUTF8=1"\r
set "PYTHONDONTWRITEBYTECODE=1"\r
set "POSTER_PROJECT_DIR=%~dp0..\\runtime\\browser-config"\r
set "POSTER_APOSTATE_PATH=%~dp0..\\runtime\\apostate\\chrome.exe"\r
set "PATH=%~dp0..\\runtime\\python\\Lib\\site-packages\\playwright\\driver;%PATH%"\r
"%~dp0..\\runtime\\python\\python.exe" %*\r
exit /b %ERRORLEVEL%\r
'''
        (program / '运行入口.bat').write_bytes(legacy.encode('utf-8'))
        (app / 'README-Windows.txt').write_text('''Windows 10/11 x64 便携版

1. 完整解压到可写的短路径，例如 D:\\FBWorkbench；不要直接在压缩包内运行。
2. 双击 FacebookWorkbench.exe，会自动打开本地网页控制台，无需安装 Python/Node。
3. 首次在邮箱配置中填写后台登录信息，并设置新建邮箱默认密码；代理需自行填写。
4. 程序不包含原机器上的账号、代理密码、邮件会话、结果或浏览器环境。
5. 点击右上角“检查更新”。正式发布版本会校验下载后退出安装，保留本机配置、账号与记录。
6. 关闭窗口前请先停止注册任务。运行记录和配置保存在解压目录内。
7. 人工验证需要在网站上人工处理，本程序不会代替网站完成身份验证。

GitHub: https://github.com/Bow9Chaoqun/facebook-workbench
''', encoding='utf-8-sig')
        if os.name == 'nt':
            subprocess.run([str(app / 'FacebookWorkbench.exe'), '--self-test'], cwd=app, check=True, timeout=120)
        manifest = {'version': config['version'], 'files': {p.relative_to(app).as_posix(): digest(p) for p in sorted(app.rglob('*')) if p.is_file()}}
        (app / 'package-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        # Inspect only immutable runtime/source: data directories must never enter a release.
        for path in app.rglob('*'):
            if path.parts[len(app.parts)] in {'配置资料', '运行记录', '批次记录', 'mail-otp-hub', '.git', '.updates'}:
                raise RuntimeError('User data entered the release staging directory.')
        archive = output / config['package_asset']
        temporary_zip = output / (config['package_asset'] + '.part')
        with zipfile.ZipFile(temporary_zip, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as package:
            for path in sorted(app.rglob('*')):
                if path.is_file():
                    package.write(path, 'FacebookWorkbench/' + path.relative_to(app).as_posix())
        os.replace(temporary_zip, archive)
        (output / config['checksums_asset']).write_text(digest(archive) + '  ' + archive.name + '\n', encoding='ascii')
        if os.name == 'nt':
            (output / 'WINDOWS_SELF_TEST_OK.txt').write_text('Native Windows launcher/runtime/browser smoke test passed. No registration submitted.\n', encoding='utf-8')
        print('BUILT', archive.name, archive.stat().st_size, flush=True)
        return archive


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--cache', type=Path, default=Path.home() / '.cache/facebook-workbench-build')
    parser.add_argument('--output', type=Path, default=ROOT / 'Windows发布')
    parser.add_argument('--version')
    args = parser.parse_args()
    build(args.cache, args.output, args.version)
