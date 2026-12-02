"""GitHub Release updates. Payloads contain code only; user directories are never replaced."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent.parent
LOCK = threading.Lock()
STATE = {'busy': False, 'phase': 'idle'}
DIRECTORIES = {'程序', 'runtime', '模板', 'licenses'}
FILES = {'FacebookWorkbench.exe', 'release.json', 'README-Windows.txt', '启动程序.bat', 'package-manifest.json'}
LIMIT = 3 * 1024 ** 3


class UpdateError(RuntimeError):
    pass


def version_tuple(value):
    value = str(value).removeprefix('v')
    if not re.fullmatch(r'\d+(?:\.\d+){1,3}', value):
        raise UpdateError('版本号格式无效。')
    numbers = tuple(map(int, value.split('.')))
    return numbers + (0,) * (4 - len(numbers))


def settings(root=ROOT):
    data = json.loads((Path(root) / 'release.json').read_text(encoding='utf-8-sig'))
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', data.get('repository', '')):
        raise UpdateError('更新仓库配置无效。')
    version_tuple(data['version'])
    return data


def context():
    result = ssl.create_default_context()
    if Path('/etc/ssl/cert.pem').is_file():
        result.load_verify_locations('/etc/ssl/cert.pem')
    return result


def open_url(url, timeout=30):
    request = urllib.request.Request(url, headers={'User-Agent': 'FacebookWorkbench-Updater', 'Accept': 'application/vnd.github+json'})
    return urllib.request.urlopen(request, timeout=timeout, context=context())


def asset_url(release, name, repo):
    assets = [a for a in release.get('assets', []) if a.get('name') == name]
    if len(assets) != 1:
        raise UpdateError(f'发布版本缺少唯一文件：{name}')
    url = assets[0].get('browser_download_url', '')
    if not url.startswith(f'https://github.com/{repo}/releases/download/'):
        raise UpdateError('更新下载地址不属于配置的 GitHub 仓库。')
    return url


def latest(root=ROOT):
    current = settings(root)
    try:
        with open_url(f'https://api.github.com/repos/{current["repository"]}/releases/latest') as response:
            release = json.loads(response.read(1024 * 1024))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return {'available': False, 'current': current['version'], 'message': '仓库尚未发布正式版本。'}
        raise UpdateError(f'GitHub 返回 HTTP {error.code}，请稍后重试。') from None
    tag = release.get('tag_name', '')
    available = version_tuple(tag) > version_tuple(current['version'])
    if release.get('draft') or release.get('prerelease'):
        raise UpdateError('此版本不是正式发布版本。')
    return {'available': available, 'current': current['version'], 'latest': tag.removeprefix('v'),
            'notes': str(release.get('body') or '')[:4000],
            'release_url': f'https://github.com/{current["repository"]}/releases/tag/{tag}',
            'install_supported': os.name == 'nt' and (Path(root) / 'runtime/python/python.exe').is_file(),
            '_release': release}


def public_info(info):
    return {k: v for k, v in info.items() if not k.startswith('_')}


def allowed_path(value):
    path = PurePosixPath(value)
    reserved = {'con', 'prn', 'aux', 'nul'} | {f'{p}{i}' for p in ('com', 'lpt') for i in range(1, 10)}
    if (not value or '\\' in value or ':' in value or path.is_absolute()
            or any(part in ('', '.', '..') or part.endswith(('.', ' ')) or part.split('.')[0].casefold() in reserved for part in value.split('/'))):
        raise UpdateError('更新包包含不安全路径。')
    if path.parts[0] not in DIRECTORIES and value not in FILES:
        raise UpdateError('更新包试图修改程序范围以外的文件。')
    return path


def unpack_checked(archive, destination, current):
    destination = Path(destination)
    with zipfile.ZipFile(archive) as package:
        seen = set()
        total = 0
        for entry in package.infolist():
            value = entry.filename.rstrip('/')
            if value == 'FacebookWorkbench':
                continue
            if not value.startswith('FacebookWorkbench/'):
                raise UpdateError('更新包目录结构无效。')
            relative = value[len('FacebookWorkbench/'):]
            allowed_path(relative)
            folded = relative.casefold()
            if folded in seen or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise UpdateError('更新包包含重复路径或符号链接。')
            seen.add(folded)
            total += entry.file_size
            if total > LIMIT or len(seen) > 30000:
                raise UpdateError('更新包大小超出允许范围。')
            target = destination.joinpath(*PurePosixPath(relative).parts)
            if entry.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.open(entry) as source, target.open('wb') as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
    manifest = json.loads((destination / 'package-manifest.json').read_text(encoding='utf-8'))
    files = manifest.get('files', {})
    actual = {p.relative_to(destination).as_posix() for p in destination.rglob('*') if p.is_file() and p.relative_to(destination).as_posix() != 'package-manifest.json'}
    if actual != set(files):
        raise UpdateError('更新包文件清单不完整。')
    for relative, digest in files.items():
        allowed_path(relative)
        with (destination / relative).open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != digest:
                raise UpdateError('更新包内文件校验失败。')
    incoming = settings(destination)
    if incoming['repository'] != current['repository'] or version_tuple(incoming['version']) <= version_tuple(current['version']):
        raise UpdateError('更新包的仓库或版本不匹配。')
    for required in ('FacebookWorkbench.exe', 'runtime/python/python.exe', '程序/网页控制台.py'):
        if not (destination / required).is_file():
            raise UpdateError('更新包缺少运行文件。')
    return incoming


def stage_update(root=ROOT):
    root = Path(root)
    info = latest(root)
    if not info['available'] or not info.get('install_supported'):
        raise UpdateError('当前没有可安装的 Windows 更新。')
    current = settings(root)
    release = info['_release']
    package_name = current['package_asset']
    with open_url(asset_url(release, current['checksums_asset'], current['repository'])) as response:
        sums = response.read(65536).decode('utf-8')
    matches = re.findall(r'^([a-fA-F0-9]{64})\s+\*?' + re.escape(package_name) + r'\s*$', sums, re.M)
    if len(matches) != 1:
        raise UpdateError('无法取得更新包校验值。')
    updates = root / '.updates'
    updates.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix='stage-', dir=updates))
    archive = work / 'package.zip'
    STATE.update(phase='downloading', downloaded=0)
    digest = hashlib.sha256()
    try:
        with open_url(asset_url(release, package_name, current['repository']), timeout=90) as response, archive.open('wb') as output:
            while block := response.read(1024 * 1024):
                STATE['downloaded'] += len(block)
                if STATE['downloaded'] > 1024 ** 3:
                    raise UpdateError('更新下载超过大小限制。')
                output.write(block)
                digest.update(block)
        if digest.hexdigest() != matches[0].lower():
            raise UpdateError('下载文件校验失败，请重新下载。')
        STATE['phase'] = 'verifying'
        unpack_checked(archive, work / 'app', current)
        return work / 'app'
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


def schedule_apply(stage, root=ROOT):
    root = Path(root).resolve()
    if os.name != 'nt':
        raise UpdateError('自动安装仅支持 Windows 发布包。')
    helper = root / '.updates/helper'
    helper.mkdir(parents=True, exist_ok=True)
    runtime = helper / 'python'
    runtime.mkdir(exist_ok=True)
    for source in (root / 'runtime/python').iterdir():
        if source.is_file():
            shutil.copy2(source, runtime / source.name)
    script = helper / 'apply_update.py'
    shutil.copy2(Path(__file__), script)
    log = (helper / 'update.log').open('ab')
    try:
        subprocess.Popen([str(runtime / 'python.exe'), str(script), '--apply', str(root), str(stage),
                          str(os.getpid()), os.environ.get('WORKBENCH_LAUNCHER_PID', '0')],
                         cwd=helper, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    finally:
        log.close()


def wait_process(pid):
    if not pid:
        return
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if handle:
        try:
            if kernel.WaitForSingleObject(handle, 120000) != 0:
                raise UpdateError('程序尚未退出，更新已取消。')
        finally:
            kernel.CloseHandle(handle)


def apply_staged(root, stage):
    root, stage = Path(root).resolve(), Path(stage).resolve()
    if not stage.is_relative_to(root / '.updates'):
        raise UpdateError('更新暂存目录无效。')
    current, incoming = settings(root), settings(stage)
    if current['repository'] != incoming['repository'] or version_tuple(incoming['version']) <= version_tuple(current['version']):
        raise UpdateError('更新版本无效。')
    manifest = json.loads((stage / 'package-manifest.json').read_text(encoding='utf-8'))
    for relative, digest in manifest['files'].items():
        allowed_path(relative)
        with (stage / relative).open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != digest:
                raise UpdateError('安装前校验失败。')
    children = sorted(stage.iterdir())
    for child in children:
        allowed_path(child.name)
    backup = root / '.updates' / ('backup-' + str(time.time_ns()))
    backup.mkdir()
    moved_old, moved_new = [], []
    try:
        for child in children:
            target = root / child.name
            if target.exists():
                os.replace(target, backup / child.name)
                moved_old.append(child.name)
            os.replace(child, target)
            moved_new.append(child.name)
    except Exception:
        for name in reversed(moved_new):
            os.replace(root / name, stage / name)
        for name in reversed(moved_old):
            os.replace(backup / name, root / name)
        raise
    return backup


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', nargs=4, metavar=('ROOT', 'STAGE', 'SERVER_PID', 'LAUNCHER_PID'), required=True)
    args = parser.parse_args()
    root, stage, server_pid, launcher_pid = args.apply
    wait_process(int(server_pid))
    wait_process(int(launcher_pid))
    try:
        apply_staged(root, stage)
    except Exception as error:
        print(f'更新失败，已尝试恢复旧版：{type(error).__name__}', flush=True)
    subprocess.Popen([str(Path(root) / 'FacebookWorkbench.exe'), '--no-browser'], cwd=root,
                     creationflags=getattr(subprocess, 'CREATE_NEW_CONSOLE', 0))
