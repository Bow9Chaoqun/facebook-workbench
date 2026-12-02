"""Local per-batch result routing. The index contains account hashes, never credentials."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from 成功表格 import migrate_legacy_success, SuccessWorkbookError

KEY = re.compile(r'[0-9a-f]{24}')
BATCH = re.compile(r'\d{8}_\d{6}_[0-9a-f]{8}')


class BatchRecordError(RuntimeError):
    pass


@dataclass(frozen=True)
class BatchPaths:
    batch_id: str
    directory: Path
    success: Path
    failure: Path


class BatchRecordStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.base = self.root / '批次记录'
        self.index = self.root / '运行记录' / '批次归属.json'

    def checked(self, path):
        if not path.resolve().is_relative_to(self.root):
            raise BatchRecordError('批次记录路径不在脚本目录内，已停止写入。')
        return path

    def load(self):
        self.checked(self.index)
        self.checked(self.base)
        if not self.index.exists():
            if self.base.exists() and any(self.base.iterdir()):
                raise BatchRecordError('批次归属记录缺失，但已有批次结果；已停止，避免混淆原批次。')
            return {'version': 1, 'accounts': {}, 'batches': {}}
        try:
            data = json.loads(self.index.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or set(data) != {'version', 'accounts', 'batches'}
                    or type(data['version']) is not int or data['version'] != 1
                    or not isinstance(data['accounts'], dict) or not isinstance(data['batches'], dict)):
                raise ValueError()
            reverse = {}
            for batch_id, meta in data['batches'].items():
                if (not isinstance(batch_id, str) or not BATCH.fullmatch(batch_id)
                        or not isinstance(meta, dict) or set(meta) != {'created_at', 'source', 'kind', 'keys'}
                        or not isinstance(meta['created_at'], str) or not isinstance(meta['source'], str)
                        or meta['kind'] not in ('new', 'legacy') or not isinstance(meta['keys'], list)
                        or not meta['keys']):
                    raise ValueError()
                for key in meta['keys']:
                    if not isinstance(key, str) or not KEY.fullmatch(key) or key in reverse:
                        raise ValueError()
                    reverse[key] = batch_id
            if data['accounts'] != reverse:
                raise ValueError()
            return data
        except (OSError, ValueError, TypeError, KeyError):
            raise BatchRecordError('批次归属记录无法读取或不一致，已停止；原批次结果没有覆盖。') from None

    def save(self, data):
        self.checked(self.index.parent).mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.index.parent,
                                             prefix='.批次归属-', suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.checked(self.index))
            temporary = None
        except OSError:
            raise BatchRecordError('无法保存批次归属记录，已停止，尚未开始本次网站操作。') from None
        finally:
            if temporary is not None and temporary.parent.resolve() == self.index.parent.resolve():
                temporary.unlink(missing_ok=True)

    def prepare(self, keys, source, *, historical_keys=None):
        keys = list(keys)
        if len(keys) != len(set(keys)) or any(not isinstance(key, str) or not KEY.fullmatch(key) for key in keys):
            raise BatchRecordError('批次账号标识无效或重复，已停止。')
        if not keys:
            return {}
        data = self.load()
        historical_keys = set(historical_keys or ())
        unknown = [key for key in keys if key not in data['accounts']]
        changed = False
        created_batches = set()
        for kind in ('new', 'legacy'):
            members = [key for key in unknown if (key in historical_keys) == (kind == 'legacy')]
            if not members:
                continue
            now = datetime.now(timezone.utc)
            while True:
                batch_id = now.astimezone(timezone(timedelta(hours=8))).strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:8]
                if batch_id not in data['batches'] and not (self.base / batch_id).exists():
                    break
            data['batches'][batch_id] = {'created_at': now.isoformat(), 'source': str(source), 'kind': kind, 'keys': members}
            created_batches.add(batch_id)
            for key in members:
                data['accounts'][key] = batch_id
            changed = True
        # Persist ownership before any result directory or external action is created.
        if changed:
            self.save(data)
        result = {}
        prepared_success = set()
        try:
            for key in keys:
                batch_id = data['accounts'][key]
                folder = self.checked(self.base / batch_id)
                success = self.checked(folder / '成功账号.xlsx')
                legacy_success = self.checked(folder / '成功账号.txt')
                failure = self.checked(folder / '失败账号.txt')
                meta = data['batches'][batch_id]
                if (batch_id not in created_batches and any(member in historical_keys for member in meta['keys'])
                        and ((not success.is_file() and not legacy_success.is_file()) or not failure.is_file())):
                    raise BatchRecordError('已有处理记录的批次缺少成功或失败文档，请先恢复原文件；不会重建空文档覆盖结果。')
                folder.mkdir(parents=True, exist_ok=True)
                if success not in prepared_success:
                    migrate_legacy_success(success)
                    prepared_success.add(success)
                local_time = datetime.fromisoformat(meta['created_at']).astimezone(timezone(timedelta(hours=8)))
                descriptions = {
                    failure: '本批失败尝试\n保留各轮失败历史；重试成功的账号以成功账号.xlsx和最后处理状态为准。\n\n',
                    self.checked(folder / '批次信息.txt'): (
                        f'批次：{batch_id}\n创建时间：{local_time:%Y-%m-%d %H:%M:%S}（北京时间）\n'
                        f"类别：{'新账号批次' if meta['kind']=='new' else '更新前历史任务补跑，原批次未分组'}\n"
                        f"资料文件：{meta['source']}\n本批账号数量：{len(meta['keys'])}\n"
                        '同批后续重试继续写入此目录。\n'),
                }
                for path, text in descriptions.items():
                    if path.exists() and not path.is_file():
                        raise BatchRecordError('本批次结果文件被同名目录占用，已停止。')
                    if not path.exists():
                        with path.open('x', encoding='utf-8') as handle:
                            handle.write(text)
                result[key] = BatchPaths(batch_id, folder, success, failure)
            return result
        except SuccessWorkbookError as failure:
            raise BatchRecordError(str(failure)) from None
        except (OSError, ValueError):
            raise BatchRecordError('无法准备本批次结果文件，已停止，尚未开始本次网站操作。') from None
