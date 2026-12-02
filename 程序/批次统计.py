"""Statistics for complete input email lists; no credentials enter the reports."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent / '运行依赖'))


KEY = re.compile(r'[0-9a-f]{24}')
LOCAL_ZONE = timezone(timedelta(hours=8))
CONFIRMED_SUBMISSIONS = {
    'registration_submitted', 'registration_retry_submitted', 'waiting_mail',
    'waiting_mail_retry', 'code_resend_pending', 'code_resent',
    'verification_submit_pending', 'verification_submitted', 'verified',
    'submitted_unverified',
}
FAILED_FINAL_STATES = {'failed_attempt_recorded', 'registration_form_failed', 'submitted_unverified', 'needs_manual'}
METRICS = ('total', 'used', 'submitted', 'success', 'failed', 'pending', 'unused')


class StatisticsError(RuntimeError):
    pass


def normalized_keys(keys):
    keys = list(keys)
    if not keys or any(not isinstance(key, str) or not KEY.fullmatch(key) for key in keys):
        raise StatisticsError('统计邮箱清单为空或标识无效。')
    return sorted(set(keys))


def list_identifier(keys):
    return hashlib.sha256(('whole-email-list-v1\0' + '\0'.join(normalized_keys(keys))).encode()).hexdigest()[:24]


def count_list(keys, events):
    members = set(normalized_keys(keys))
    latest = {}
    successful = set()
    submitted = set()
    for event in events:
        key, state = event.get('key'), event.get('state')
        if key not in members:
            continue
        latest[key] = state
        if state == 'verified':
            successful.add(key)
        if state in CONFIRMED_SUBMISSIONS:
            submitted.add(key)
    failed = {key for key, state in latest.items() if state in FAILED_FINAL_STATES} - successful
    used = set(latest)
    pending = used - successful - failed
    return {
        'total': len(members), 'used': len(used), 'submitted': len(submitted),
        'success': len(successful), 'failed': len(failed), 'pending': len(pending),
        'unused': len(members - used),
    }


def read_events(path):
    if not path.exists():
        return []
    for attempt in range(3):
        try:
            rows = []
            for line in path.read_text(encoding='utf-8-sig').splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                if (not isinstance(item, dict) or not isinstance(item.get('key'), str) or not KEY.fullmatch(item['key'])
                        or not isinstance(item.get('state'), str) or not item['state']):
                    raise ValueError()
                # Only retain the two fields used by statistics.
                rows.append({'key': item['key'], 'state': item['state']})
            return rows
        except (OSError, ValueError, TypeError):
            if attempt < 2:
                time.sleep(.2)
    raise StatisticsError('处理记录暂不可读或格式损坏，保留原统计表，请稍后重试。')


def checked(root, path):
    path = Path(path)
    if not path.resolve().is_relative_to(root.resolve()):
        raise StatisticsError('统计路径超出脚本目录，未写入。')
    return path


def read_registry(path):
    if not path.exists():
        return {'version': 1, 'batches': {}}
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(document, dict) or set(document) != {'version', 'batches'}
                or type(document['version']) is not int or document['version'] != 1
                or not isinstance(document['batches'], dict)):
            raise ValueError()
        for identifier, entry in document['batches'].items():
            if (not isinstance(entry, dict)
                    or set(entry) != {'batch_id', 'source', 'created_at', 'updated_at', 'keys', 'metrics'}
                    or identifier != list_identifier(entry['keys'])
                    or entry['keys'] != normalized_keys(entry['keys'])
                    or not isinstance(entry['batch_id'], str) or not isinstance(entry['source'], str)
                    or not isinstance(entry['metrics'], dict) or set(entry['metrics']) != set(METRICS)
                    or any(type(entry['metrics'][name]) is not int or entry['metrics'][name] < 0 for name in METRICS)):
                raise ValueError()
            for name in ('created_at', 'updated_at'):
                if datetime.fromisoformat(entry[name]).tzinfo is None:
                    raise ValueError()
        return document
    except (OSError, ValueError, TypeError, KeyError, StatisticsError):
        raise StatisticsError('批次统计登记损坏，保留原表格，不覆盖已有批次。') from None


def atomic_json(root, path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.统计登记-', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, checked(root, path))
        temporary = None
    finally:
        if temporary is not None:
            checked(root, temporary).unlink(missing_ok=True)


@contextmanager
def statistics_guard(root):
    directory = checked(root, root / '运行记录')
    directory.mkdir(parents=True, exist_ok=True)
    lock = checked(root, directory / '.批次统计.lock')
    with lock.open('a+b') as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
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
            raise StatisticsError('另一个统计任务正在写入，请稍后再更新。') from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _render_statistics_openpyxl(output, rows):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = '批次统计'
    ws.views.sheetView[0].showGridLines = False
    ws.sheet_properties.tabColor = '24476B'

    ws['A2'] = '整批邮箱任务统计'
    ws['A2'].font = Font(name='Arial', size=15, bold=True, color='24476B')
    ws.row_dimensions[1].height = 11
    ws.row_dimensions[2].height = 32
    ws.row_dimensions[3].height = 22
    ws.row_dimensions[4].height = 10
    ws['A3'] = '每份完整邮箱清单为一批，重试不重复计数。成功率＝确认成功数÷总邮箱数。'
    ws['A3'].font = Font(name='Arial', size=10, color='657384')

    headers = [
        '批次编号', '总邮箱数', '已使用邮箱', '已提交注册', '确认成功', '失败/未验证',
        '待确认/待重试', '未使用', '成功率', '状态', '统计时间(北京时间)', '来源文件',
    ]
    ws.row_dimensions[5].height = 32
    header_fill = PatternFill(fill_type='solid', fgColor='24476B')
    header_font = Font(name='Arial', size=11, bold=True, color='FFFFFF')
    thin_white = Side(style='thin', color='FFFFFF')
    for col_idx, text in enumerate(headers, 1):
        cell = ws.cell(5, col_idx, text)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = Border(left=thin_white, right=thin_white)

    widths = [29, 11, 13, 13, 12, 15, 18, 11, 12, 20, 28, 27]
    for col_idx, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    body_font = Font(name='Arial', size=11, color='202B36')
    zebra_fill = PatternFill(fill_type='solid', fgColor='EFF4F8')
    warn_fill = PatternFill(fill_type='solid', fgColor='FFF1CE')
    warn_font = Font(name='Arial', size=11, color='775215')

    for idx, batch in enumerate(rows):
        r = idx + 6
        ws.row_dimensions[r].height = 26
        status_text = '全部处理完' if batch['complete'] else ('已使用完，待确认' if batch['unused'] == 0 else '未全部处理完')
        values = [
            batch['batch_id'], batch['total'], batch['used'], batch['submitted'],
            batch['success'], batch['failed'], batch['pending'], batch['unused'],
            f"=IF(B{r}=0,0,E{r}/B{r})", status_text, batch['updated_beijing'], batch['source'],
        ]
        for col_idx, val in enumerate(values, 1):
            c = ws.cell(r, col_idx, val)
            c.font = body_font
            c.alignment = Alignment(
                horizontal='right' if 2 <= col_idx <= 9 else ('center' if col_idx == 11 else 'left'),
                vertical='center',
            )
            if idx % 2 == 0:
                c.fill = zebra_fill
            if 2 <= col_idx <= 8:
                c.number_format = '#,##0'
            elif col_idx == 9:
                c.number_format = '0.0%'
            elif col_idx == 10 and ('未全部处理完' in status_text or '待确认' in status_text):
                c.fill = warn_fill
                c.font = warn_font
    if len(rows) > 12:
        ws.freeze_panes = 'A6'
    wb.save(output)
    wb.close()


def render_statistics(root, rows):
    node = Path.home() / '.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe'
    engine = Path(__file__).with_name('统计表写入.mjs')
    destination = checked(root, root / '批次统计.xlsx')
    logs = checked(root, root / '运行记录')
    try:
        with tempfile.TemporaryDirectory(prefix='.批次统计-', dir=logs) as directory:
            folder = checked(root, Path(directory))
            output = folder / '统计表.xlsx'
            if node.is_file() and engine.is_file():
                payload = folder / '统计计划.json'
                result = folder / '执行结果.json'
                payload.write_text(json.dumps({'output': str(output), 'batches': rows}, ensure_ascii=False), encoding='utf-8')
                process = subprocess.run([str(node), str(engine), str(payload), str(result)],
                                         capture_output=True, timeout=120,
                                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                try:
                    status = json.loads(result.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    status = {}
                if process.returncode or status.get('ok') is not True or not output.is_file():
                    _render_statistics_openpyxl(output, rows)
            else:
                _render_statistics_openpyxl(output, rows)
            os.replace(output, destination)
        return destination
    except (OSError, subprocess.SubprocessError):
        raise StatisticsError('统计数量已保存，表格可能被占用或组件未完成；关闭表格后可用06入口更新，原表格保留。') from None


def update_statistics(root, keys, source):
    root = Path(root).resolve()
    keys = normalized_keys(keys)
    identifier = list_identifier(keys)
    try:
        with statistics_guard(root):
            registry = checked(root, root / '运行记录/批次统计.json')
            document = read_registry(registry)
            events = read_events(checked(root, root / '运行记录/处理记录.jsonl'))
            now = datetime.now(timezone.utc)
            if identifier not in document['batches']:
                document['batches'][identifier] = {
                    'batch_id': now.astimezone(LOCAL_ZONE).strftime('%Y%m%d_%H%M%S_') + identifier[:8],
                    'source': Path(source).name, 'created_at': now.isoformat(),
                    'updated_at': now.isoformat(), 'keys': keys,
                    'metrics': {name: 0 for name in METRICS},
                }
            rows = []
            for entry in document['batches'].values():
                counts = count_list(entry['keys'], events)
                entry['metrics'] = counts
                entry['updated_at'] = now.isoformat()
                rows.append({
                    'batch_id': entry['batch_id'], 'source': entry['source'],
                    'updated_beijing': now.astimezone(LOCAL_ZONE).strftime('%Y-%m-%d %H:%M:%S'),
                    **counts, 'complete': counts['success'] + counts['failed'] == counts['total'],
                })
            rows.sort(key=lambda row: row['batch_id'], reverse=True)
            atomic_json(root, registry, document)
            destination = render_statistics(root, rows)
            return destination, document['batches'][identifier]['metrics']
    except OSError:
        raise StatisticsError('统计文件暂不可写，原有账号处理记录和统计表没有清空。') from None


def main():
    parser = argparse.ArgumentParser(description='只读取完整邮箱清单和本地处理记录，更新每批统计，不访问网站或收码接口。')
    root = Path(__file__).resolve().parent.parent
    parser.add_argument('--data', type=Path, default=root / '批量账号.xlsx')
    args = parser.parse_args()
    from 批量注册 import load_batch, record_key
    records, _ = load_batch(args.data)
    destination, counts = update_statistics(root, [record_key(record['mailbox']['email']) for record in records], args.data.name)
    state = ('全部处理完' if counts['success'] + counts['failed'] == counts['total'] else
             '已使用完，待确认' if counts['unused'] == 0 else '尚未全部处理完')
    print(f"本批总邮箱：{counts['total']}；已使用：{counts['used']}；已提交注册：{counts['submitted']}；确认成功：{counts['success']}；{state}。")
    print(f'统计表：{destination}')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except StatisticsError as failure:
        print(str(failure))
        raise SystemExit(1)
    except Exception as failure:
        print(f'统计未完成（{type(failure).__name__}），没有执行网站任务。')
        raise SystemExit(1)
