"""User-owned mailbox settings, stored outside published source and update payloads."""
import json
import os
from pathlib import Path
import tempfile

SETTINGS_PATH = Path(__file__).resolve().parent.parent / '配置资料' / '邮箱服务.json'


def default_mailbox_password():
    value = os.environ.get('MAILBOX_PASSWORD', '')
    if value:
        return value
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding='utf-8-sig'))
        value = data.get('default_mailbox_password', '')
        return value if isinstance(value, str) else ''
    except (OSError, ValueError, AttributeError):
        return ''


def save_mailbox_password(password):
    if not isinstance(password, str) or not 1 <= len(password) <= 128 or any(ord(c) < 32 for c in password):
        raise ValueError('请输入 1–128 个字符的邮箱密码，不能包含换行或控制字符。')
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=SETTINGS_PATH.parent, delete=False) as f:
            temporary = Path(f.name)
            json.dump({'default_mailbox_password': password}, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, SETTINGS_PATH)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
