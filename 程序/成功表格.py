"""Local-only success reports with atomic migration and mailbox enrichment.

No browser, mailbox API, subprocess or network calls are made by this module.
Source credentials are only matched by the case-insensitive mailbox address.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile


LEGACY_HEADERS = ('记录编号', '邮箱', '注册密码', '确认时间(北京时间)')
HEADERS = ('记录编号', '邮箱', '注册密码', '邮箱密码', 'client_id',
           'refresh_token', '确认时间(北京时间)', '邮箱资料状态')
INPUT_HEADERS = ('编号', '邮箱', '姓氏', '名字', '出生日期', '性别',
                 '注册密码', 'clientId', 'refreshToken')
MAIL_FIELDS = ('邮箱密码', 'client_id', 'refresh_token')
BEIJING = timezone(timedelta(hours=8))
EMAIL = re.compile(r'[^\s@]+@[^\s@]+\.[^\s@]+')
LEGACY_LABELS = {'记录编号：': 'id', '邮箱：': 'email', '密码：': 'password', '确认时间：': 'time'}
LEGACY_TITLES = {
    '成功注册账号', '成功账号', '本批成功账号',
    '仅收录网页已确认验证成功的记录。', '仅收录网站明确确认成功的账号。',
}
SOURCE_NAMES = ('邮箱原始资料.txt', '批量账号.xlsx', '批量资料.json', '邮箱配发资料.json')
_UNREADABLE = object()


class SuccessWorkbookError(RuntimeError):
    """Only fixed diagnostic text may be exposed to a caller."""


def _text(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 32767
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise SuccessWorkbookError('成功账号资料包含空值、控制字符或超长文本，未保存。')
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise SuccessWorkbookError('成功账号资料含不支持的字符，未保存。') from None
    return value


def _optional_text(value):
    return '' if value is None or value == '' else _text(value)


def _account(identifier, email, password, when):
    identifier, email, password = _text(identifier), _text(email), _text(password)
    if not EMAIL.fullmatch(email):
        raise SuccessWorkbookError('成功账号邮箱格式不正确，未保存。')
    if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
        raise SuccessWorkbookError('成功确认时间缺少有效时区，未保存。')
    local = when.astimezone(BEIJING).replace(tzinfo=None)
    if local.year < 1900:
        raise SuccessWorkbookError('成功确认时间超出支持范围，未保存。')
    return identifier, email, password, local


def _expanded(values):
    identifier, email, password, when = values
    return identifier, email, password, '', '', '', when, ''


def _root_for(path, root=None):
    target = Path(path).resolve()
    if root is None:
        base = target.parents[2] if target.parent.parent.name == '批次记录' else target.parent
    else:
        base = Path(root).resolve()
    if not target.is_relative_to(base):
        raise SuccessWorkbookError('成功表格路径超出脚本目录，未保存。')
    return base


def _probe_unlocked(path):
    if os.name != 'nt' or not path.exists():
        return
    import ctypes
    from ctypes import wintypes
    create = ctypes.windll.kernel32.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0xC0000000, 0, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        raise SuccessWorkbookError('成功表格被占用或不可写，请关闭 Excel/WPS 后重试；原文件未覆盖。')
    ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))


@contextmanager
def _guard(path):
    path = Path(path).resolve()
    if path.suffix.casefold() != '.xlsx':
        raise SuccessWorkbookError('成功表格必须使用 .xlsx 文件。')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name('.' + path.name + '.lock').open('a+b') as handle:
        handle.seek(0, os.SEEK_END)
        if not handle.tell():
            handle.write(b'\0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SuccessWorkbookError('另一个任务正在写成功表格，请稍后重试；原文件未覆盖。') from None
        try:
            _probe_unlocked(path)
            yield path
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _new_workbook():
    from openpyxl import Workbook
    book = Workbook()
    book.active.title = '成功账号'
    return book


def _read_workbook(path):
    from openpyxl import load_workbook
    from openpyxl.utils.cell import range_boundaries
    if not path.exists():
        return _new_workbook(), {}, None, False
    before = path.read_bytes()
    try:
        book = load_workbook(BytesIO(before), data_only=False, keep_links=False)
    except Exception:
        raise SuccessWorkbookError('已有成功表格损坏或无法读取，原文件未覆盖。') from None
    try:
        if book.sheetnames != ['成功账号']:
            raise ValueError()
        sheet = book['成功账号']
        header = tuple(sheet.cell(1, column).value for column in range(1, 9))
        old = header[:4] == LEGACY_HEADERS and all(value is None for value in header[4:])
        width = 4 if old else 8
        if not old and header != HEADERS:
            raise ValueError()
        if sheet.merged_cells.ranges or len(sheet.tables) > 1:
            raise ValueError()
        if sheet.max_row > 100005 or sheet.max_column > 64:
            raise ValueError()
        for table in sheet.tables.values():
            left, top, right, bottom = range_boundaries(table.ref)
            if (left, top, right) != (1, 1, width) or bottom > sheet.max_row:
                raise ValueError()
        emails = {}
        for row in sheet.iter_rows():
            if any(cell.value is not None for cell in row[width:]):
                raise ValueError()
        for row in sheet.iter_rows(min_row=2, max_col=width):
            values = tuple(cell.value for cell in row)
            if all(value is None for value in values):
                continue
            if any(cell.data_type in ('f', 'e') for cell in row):
                raise ValueError()
            when = values[3 if old else 6]
            if not isinstance(when, datetime) or when.tzinfo is not None:
                raise ValueError()
            _account(*values[:3], when.replace(tzinfo=BEIJING))
            if old:
                values = _expanded(values)
            else:
                values = (*values[:3], *(_optional_text(value) for value in values[3:6]),
                          when, _optional_text(values[7]))
            key = values[1].casefold()
            if key in emails:
                raise ValueError()
            emails[key] = values
        return book, emails, hashlib.sha256(before).digest(), old
    except Exception:
        book.close()
        raise SuccessWorkbookError('已有成功表格格式不兼容或包含重复/不完整记录，原文件未覆盖。') from None


def _read_legacy(path):
    legacy = path.with_name('成功账号.txt')
    if not legacy.exists():
        return [], None
    raw = legacy.read_bytes()
    try:
        text = raw.decode('utf-8-sig')
        records, block, known = [], {}, {}

        def complete():
            nonlocal block
            if not block:
                return
            if set(block) != {'id', 'email', 'password', 'time'}:
                raise ValueError()
            when = datetime.fromisoformat(block['time'].replace('Z', '+00:00'))
            record = _account(block['id'], block['email'], block['password'], when)
            key = record[1].casefold()
            if key in known and known[key][2] != record[2]:
                raise ValueError()
            if key not in known:
                records.append(record)
                known[key] = record
            block = {}

        for line in text.splitlines():
            if not line.strip():
                continue
            if re.fullmatch(r'-{3,}', line.strip()):
                complete()
                continue
            if line in LEGACY_TITLES and not block and not records:
                continue
            if any(line.startswith(extra) for extra in ('使用IP：', '所属国家：', '姓名：', '性别：', '地区：')):
                continue
            prefix = next((label for label in LEGACY_LABELS if line.startswith(label)), None)
            if prefix is None:
                raise ValueError()
            field = LEGACY_LABELS[prefix]
            if field == 'id' and block:
                complete()
            if field in block:
                raise ValueError()
            block[field] = line[len(prefix):]
        complete()
        return records, hashlib.sha256(raw).digest()
    except Exception:
        raise SuccessWorkbookError('旧成功账号.txt含不完整、冲突或无法识别的记录，未迁移；请先核对旧文档，原文件保留。') from None


def _source_row(email, password='', client='', token=''):
    email = _text(email)
    if not EMAIL.fullmatch(email):
        raise ValueError()
    return email.casefold(), tuple(_optional_text(value) for value in (password, client, token))


def _raw_source(raw):
    rows = []
    for line in raw.decode('utf-8-sig').splitlines():
        if not line.strip() or line.startswith('# ') or line == '#':
            continue
        parts = line.split('----', 3)
        if len(parts) != 4:
            raise ValueError()
        rows.append(_source_row(*parts))
    return rows


def _excel_source(raw):
    from openpyxl import load_workbook
    book = load_workbook(BytesIO(raw), read_only=True, data_only=False, keep_links=False)
    try:
        sheet = book['账号资料']
        if tuple(sheet.cell(5, column).value for column in range(1, 10)) != INPUT_HEADERS:
            raise ValueError()
        if sheet.max_row is not None and sheet.max_row > 100005:
            raise ValueError()
        rows = []
        for row in sheet.iter_rows(min_row=6, max_col=9):
            # Website password/profile columns are intentionally never candidates.
            email, client, token = (row[index] for index in (1, 7, 8))
            if all(cell.value is None or cell.value == '' for cell in (email, client, token)):
                continue
            if any(cell.data_type in ('f', 'e') for cell in (email, client, token)):
                raise ValueError()
            rows.append(_source_row(email.value, '', client.value, token.value))
        return rows
    finally:
        book.close()


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError()
        value[key] = item
    return value


def _json_source(raw):
    source = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_unique_object)
    if not isinstance(source, dict) or not isinstance(source.get('accounts'), list):
        raise ValueError()
    rows = []
    for record in source['accounts']:
        if not isinstance(record, dict) or not isinstance(record.get('mailbox'), dict):
            raise ValueError()
        mailbox = record['mailbox']
        if all(mailbox.get(field) is None or mailbox.get(field) == ''
               for field in ('email', 'clientId', 'refreshToken')):
            continue
        rows.append(_source_row(mailbox.get('email'), '', mailbox.get('clientId'), mailbox.get('refreshToken')))
    return rows


def _deployed_source(raw):
    source=json.loads(raw.decode('utf-8-sig'),object_pairs_hook=_unique_object)
    if (not isinstance(source,dict) or set(source)!={'version','accounts'}
            or type(source['version']) is not int or source['version']!=1
            or not isinstance(source['accounts'],list) or len(source['accounts'])>100000):
        raise ValueError()
    rows=[]
    for account in source['accounts']:
        if not isinstance(account,dict) or set(account)!={'email','password','clientId','refreshToken'}:
            raise ValueError()
        rows.append(_source_row(account['email'],account['password'],account['clientId'],account['refreshToken']))
    return rows


def _history_files(path):
    """First-level supported entries plus a digest detecting add/remove races."""
    if not path.exists():
        return (), None
    if not path.is_dir():
        raise OSError()
    entries = tuple(sorted((entry for entry in path.iterdir()
                            if entry.suffix.casefold() in ('.txt', '.xlsx', '.json')),
                           key=lambda entry: entry.name))
    names = json.dumps([entry.name for entry in entries], ensure_ascii=True).encode('utf-8')
    return entries, hashlib.sha256(names).digest()


def _collect_sources(root):
    """Snapshot local sources; a malformed source is excluded in full and flagged."""
    locations = (root / '配置资料' / SOURCE_NAMES[0], root / SOURCE_NAMES[1],
                 root / '配置资料' / SOURCE_NAMES[2],root/'配置资料'/SOURCE_NAMES[3])
    candidates, warnings, snapshots = {}, [], []
    inputs = [(name, path, parser, False) for name, path, parser in
              zip(SOURCE_NAMES, locations, (_raw_source, _excel_source, _json_source, _deployed_source))]
    history = root / '配置资料' / '历史邮箱资料'
    if not history.resolve().is_relative_to(root):
        warnings.append('历史邮箱资料目录')
    else:
        try:
            entries, manifest = _history_files(history)
            snapshots.append((history, ('directory', manifest, root)))
            parsers = {'.txt': _raw_source, '.xlsx': _excel_source, '.json': _json_source}
            for index, path in enumerate(entries, 1):
                inputs.append((f'历史邮箱资料（第{index}份）', path, parsers[path.suffix.casefold()], True))
        except OSError:
            warnings.append('历史邮箱资料目录')
    for name, path, parser, historical in inputs:
        if not path.resolve().is_relative_to(root):
            warnings.append(name)
            continue
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            snapshots.append((path, None))
            if historical:
                warnings.append(name)
            continue
        except OSError:
            snapshots.append((path, _UNREADABLE))
            warnings.append(name)
            continue
        snapshots.append((path, hashlib.sha256(raw).digest()))
        try:
            rows = parser(raw)
        except Exception:
            warnings.append(name)
            continue
        for key, credentials in rows:
            candidates.setdefault(key, []).append(credentials)
    return candidates, tuple(warnings), snapshots


def _enrich(values, sources, online_mailbox=None):
    candidates, warnings, _ = sources
    credentials = list(values[3:6])
    conflicts = set()
    if online_mailbox is not None:
        # A confirmed record's OAuth pair has priority over current input files.
        # Existing success data is never replaced by a later duplicate save.
        online = ('', _optional_text(online_mailbox.get('clientId')),
                  _optional_text(online_mailbox.get('refreshToken')))
        differing = {index for index, (old, new) in enumerate(zip(credentials, online)) if old and new and old != new}
        if differing:
            conflicts.update(differing)
        else:
            credentials = [old or new for old, new in zip(credentials, online)]
    local = candidates.get(values[1].casefold(), ())
    options = [{item[index] for item in local if item[index]} for index in range(3)]
    for index, value in enumerate(credentials):
        if value:
            options[index].add(value)
    conflicts.update(index for index, choices in enumerate(options) if len(choices) > 1)
    # On conflict keep the stored/confirmed values and leave other fields blank.
    # Never combine a password or partial OAuth pair from conflicting bundles.
    if not conflicts:
        credentials = [value or (next(iter(choices)) if choices else '')
                       for value, choices in zip(credentials, options)]
    messages = []
    missing = [MAIL_FIELDS[index] for index, value in enumerate(credentials) if not value]
    if missing:
        messages.append('缺少：' + '、'.join(missing))
    if conflicts:
        messages.append('待核对：' + '、'.join(MAIL_FIELDS[index] + '冲突' for index in sorted(conflicts)))
    if warnings:
        messages.append('资料源待核对：' + '、'.join(warnings))
    return (*values[:3], *credentials, values[6], '；'.join(messages) or '完整')


def _write_rows(sheet, emails):
    from openpyxl.styles import Alignment, Font, PatternFill
    sheet.delete_rows(1, sheet.max_row)
    sheet.sheet_view.showGridLines = False
    for column, value in enumerate(HEADERS, 1):
        cell = sheet.cell(1, column, value)
        cell.data_type = 's'
        cell.font = Font(name='Arial', size=11, bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='24476B')
        cell.alignment = Alignment(horizontal='center', vertical='center')
    for column, width in zip('ABCDEFGH', (26, 42, 32, 32, 40, 64, 29, 62)):
        sheet.column_dimensions[column].width = width
    sheet.row_dimensions[1].height = 30
    for number, values in enumerate(emails.values(), 2):
        for column, value in enumerate(values, 1):
            cell = sheet.cell(number, column)
            cell.value = value
            if column != 7:
                cell.data_type = 's'
                cell.number_format = '@'
            else:
                cell.number_format = 'yyyy-mm-dd hh:mm:ss'
            cell.font = Font(name='Arial', size=11, color='202B36')
            cell.alignment = Alignment(vertical='center', horizontal='center' if column == 7 else 'left', wrap_text=column != 7)
        # Let Excel/WPS fit wrapped long credentials; no fixed height truncates them.
        sheet.row_dimensions[number].height = None


def _save_atomic(path, book, digest, legacy_digest=None, source_snapshots=()):
    from openpyxl.worksheet.table import TableColumn
    temporary = None
    try:
        sheet = book['成功账号']
        sheet.freeze_panes = 'A2'
        sheet.auto_filter.ref = f'A1:H{sheet.max_row}'
        for table in sheet.tables.values():
            table.ref = sheet.auto_filter.ref
            table.tableColumns = [TableColumn(id=index, name=value) for index, value in enumerate(HEADERS, 1)]
            if table.autoFilter is not None:
                table.autoFilter.ref = table.ref
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.成功表格-', suffix='.xlsx', delete=False) as handle:
            temporary = Path(handle.name)
        book.save(temporary)
        with temporary.open('r+b') as handle:
            os.fsync(handle.fileno())
        _probe_unlocked(path)
        current = hashlib.sha256(path.read_bytes()).digest() if path.exists() else None
        if current != digest:
            raise SuccessWorkbookError('成功表格在保存期间发生变化，未覆盖，请重新运行。')
        if legacy_digest is not None:
            legacy = path.with_name('成功账号.txt')
            if not legacy.exists() or hashlib.sha256(legacy.read_bytes()).digest() != legacy_digest:
                raise SuccessWorkbookError('旧成功文档在迁移期间发生变化，未保存，请重新运行。')
        for source, before in source_snapshots:
            if before is _UNREADABLE:
                continue
            expected = before
            if isinstance(before, tuple) and before[0] == 'directory':
                if not source.resolve().is_relative_to(before[2]):
                    raise SuccessWorkbookError('邮箱资料路径在整理期间发生变化，未保存，请重新运行。')
                _, current = _history_files(source)
                expected = before[1]
            else:
                current = hashlib.sha256(source.read_bytes()).digest() if source.exists() else None
            if current != expected:
                raise SuccessWorkbookError('邮箱资料在整理期间发生变化，未保存，请重新运行。')
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _operate(path, *, record=None, verified_at=None, migrate=False, root=None, sources=None):
    try:
        base = _root_for(path, root)
        with _guard(path) as target:
            book, emails, digest, upgrade = _read_workbook(target)
            try:
                original = dict(emails)
                added, legacy_digest = 0, None
                if migrate:
                    legacy_rows, legacy_digest = _read_legacy(target)
                    for legacy_values in legacy_rows:
                        values = _expanded(legacy_values)
                        key = values[1].casefold()
                        if key in emails and emails[key][2] != values[2]:
                            raise SuccessWorkbookError('旧成功文档与已有成功表格的同一邮箱密码不一致，未迁移；请核对两个原文件，均未覆盖。')
                        if key not in emails:
                            emails[key] = values
                            added += 1
                new_account, online_key = False, None
                if record is not None:
                    values = _expanded(_account(record['id'], record['mailbox']['email'], record['profile']['密码'], verified_at))
                    online_key = values[1].casefold()
                    if online_key not in emails:
                        emails[online_key] = values
                        new_account = True
                if sources is None:
                    sources = _collect_sources(base) if emails else ({}, (), ())
                for key, values in list(emails.items()):
                    online_mailbox = record['mailbox'] if key == online_key else None
                    emails[key] = _enrich(values, sources, online_mailbox)
                created = digest is None
                changed = created or upgrade or emails != original
                if changed:
                    _write_rows(book['成功账号'], emails)
                    _save_atomic(target, book, digest, legacy_digest, sources[2])
                complete = sum(values[7] == '完整' for values in emails.values())
                return {'created': created, 'imported': added, 'new_account': new_account,
                        'changed': changed, 'accounts': len(emails), 'complete': complete,
                        'needs_review': len(emails) - complete}
            finally:
                book.close()
    except SuccessWorkbookError:
        raise
    except ImportError:
        raise SuccessWorkbookError('缺少 openpyxl 表格依赖，请先安装运行环境。') from None
    except Exception:
        raise SuccessWorkbookError('成功表格保存或迁移失败，请检查目录权限及文件占用；原文件未覆盖。') from None


def ensure_success_workbook(path, *, root=None):
    """Create if absent, upgrade/enrich if present; return only whether created."""
    return _operate(path, root=root)['created']


def save_success_workbook(path, record, verified_at, *, root=None):
    """Merge legacy, enrich, append email once; keep an existing website password."""
    return _operate(path, record=record, verified_at=verified_at, migrate=True, root=root)['new_account']


def migrate_legacy_success(path, *, root=None):
    """Read-only legacy import plus upgrade/enrichment; return newly imported emails."""
    return _operate(path, migrate=True, root=root)['imported']


def read_legacy_success(path):
    """Return (id, email, website password, naive Beijing datetime) tuples; no writes."""
    try:
        return _read_legacy(Path(path).resolve())[0]
    except SuccessWorkbookError:
        raise
    except Exception:
        raise SuccessWorkbookError('无法读取旧成功文档；请检查文件权限和格式，原文件保留。') from None


def enrich_all_success(root):
    """Locally process existing root/batch reports; return only safe aggregate data.

    accounts/complete/needs_review count rows across reports, not globally unique
    emails. A root record repeated in a batch is counted in each report. errors
    counts failed workbooks; error_messages contains fixed text, never credentials.
    Nothing is created if no success XLSX/TXT exists. Each workbook is atomic;
    already-completed workbooks remain saved if a different workbook fails.
    """
    try:
        root = Path(root).resolve()
        if not root.is_dir():
            raise SuccessWorkbookError('找不到脚本目录，未整理成功表格。')
        paths = []
        if (root / '成功账号.txt').is_file() or (root / '成功账号.xlsx').is_file():
            paths.append(root / '成功账号.xlsx')
        batches = root / '批次记录'
        if batches.is_dir():
            if not batches.resolve().is_relative_to(root):
                raise SuccessWorkbookError('成功表格路径超出脚本目录，已停止。')
            for folder in sorted(batches.iterdir()):
                if folder.is_dir() and ((folder / '成功账号.txt').is_file() or (folder / '成功账号.xlsx').is_file()):
                    paths.append(folder / '成功账号.xlsx')
        for path in paths:
            if not path.resolve().is_relative_to(root):
                raise SuccessWorkbookError('成功表格路径超出脚本目录，已停止。')
        result = {'workbooks': len(paths), 'accounts': 0, 'changed': 0, 'imported': 0,
                  'complete': 0, 'needs_review': 0, 'errors': 0, 'error_messages': []}
        sources = _collect_sources(root) if paths else ({}, (), ())
        for path in paths:
            try:
                report = _operate(path, migrate=True, root=root, sources=sources)
            except SuccessWorkbookError as error:
                result['errors'] += 1
                if str(error) not in result['error_messages']:
                    result['error_messages'].append(str(error))
                continue
            for field in ('accounts', 'changed', 'imported', 'complete', 'needs_review'):
                result[field] += report[field]
        return result
    except SuccessWorkbookError:
        raise
    except Exception:
        raise SuccessWorkbookError('无法遍历本地成功记录，请检查目录权限，原文件保留。') from None
