"""Local Web Console for Facebook batch registration and mailbox verification."""

import argparse
from copy import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse
import webbrowser

PROGRAM_DIR = Path(__file__).resolve().parent
ROOT = PROGRAM_DIR.parent
sys.path.insert(0, str(PROGRAM_DIR))
sys.path.insert(0, str(PROGRAM_DIR / "运行依赖"))

from 表格读取 import HEADERS
import 资料导入
import 批次统计
import 英文资料生成
import 本地姓名库
import 代理转发
from 批量注册 import EXTERNAL_STATES, VERSION, record_key
from 表单填写 import load_input_pacing
from 本地配置 import default_mailbox_password, save_mailbox_password
import 版本更新

LOCAL_ZONE = timezone(timedelta(hours=8))

STATE_LABELS = {
    "not_started": ("未开始", "neutral"),
    "mailbox_probe": ("检查邮箱", "info"),
    "open_form": ("打开表单", "info"),
    "filling": ("填写资料中", "info"),
    "filling_retry": ("重填资料中", "info"),
    "registration_form_refresh": ("报错刷新中", "warn"),
    "registration_form_refreshed": ("表单已恢复", "info"),
    "registration_submit_pending": ("准备提交注册", "info"),
    "registration_submitted": ("已提交注册", "info"),
    "registration_error_refresh_pending": ("提交报错刷新", "warn"),
    "registration_error_refreshed": ("刷新恢复表单", "info"),
    "registration_retry_submit_pending": ("准备重试提交", "warn"),
    "registration_retry_submitted": ("已重试提交", "info"),
    "waiting_mail": ("等待验证码邮件", "info"),
    "code_resend_pending": ("准备重发验证码", "warn"),
    "code_resent": ("已重发验证码", "info"),
    "waiting_mail_retry": ("重发后等待邮件", "info"),
    "verification_submit_pending": ("准备提交验证码", "info"),
    "verification_submitted": ("已提交验证码", "info"),
    "verified": ("已确认成功", "success"),
    "submitted_unverified": ("已提交未收码", "danger"),
    "registration_form_failed": ("注册表单报错失败", "danger"),
    "failed_attempt_recorded": ("提交前失败", "warn"),
    "network_failure_detected": ("网络异常待恢复", "warn"),
    "retry_queued": ("待集中重试", "warn"),
    "retry_round_started": ("集中重试中", "info"),
    "needs_manual": ("触发验证失败", "danger"),
    "not_submitted_confirmed": ("未点击已恢复", "neutral"),
    "interrupted": ("手动中断", "warn"),
}

TASK_DEFINITIONS = {
    "register": {
        "title": "自动批量注册（主流程）",
        "command": lambda: [sys.executable, str(PROGRAM_DIR / "批量注册.py"), "--data", str(ROOT / "批量账号.xlsx")],
    },
    "retry_unsubmitted": {
        "title": "重试提交前失败项",
        "command": lambda: [sys.executable, str(PROGRAM_DIR / "批量注册.py"), "--data", str(ROOT / "批量账号.xlsx"), "--retry-unsubmitted"],
    },
}


def ensure_workspace_initialized():
    """Prepare default config/template files just like 准备资料.bat, without overwriting existing data."""
    (ROOT / "配置资料").mkdir(parents=True, exist_ok=True)
    (ROOT / "运行记录").mkdir(parents=True, exist_ok=True)
    template_mappings = [
        (ROOT / "模板" / "批量账号模板.xlsx", ROOT / "批量账号.xlsx"),
        (ROOT / "模板" / "批量资料模板.json", ROOT / "配置资料" / "批量资料.json"),
        (ROOT / "模板" / "单套资料模板.json", ROOT / "配置资料" / "单套资料.json"),
        (ROOT / "模板" / "输入节奏模板.json", ROOT / "配置资料" / "输入节奏.json"),
        (ROOT / "模板" / "邮箱原始资料模板.txt", ROOT / "配置资料" / "邮箱原始资料.txt"),
        (ROOT / "模板" / "人员资料模板.txt", ROOT / "配置资料" / "人员资料.txt"),
        (ROOT / "模板" / "自动填表设置模板.json", ROOT / "配置资料" / "自动填表设置.json"),
    ]
    for src, dst in template_mappings:
        if src.is_file() and not dst.exists():
            shutil.copy2(src, dst)


class TaskManager:
    """Manages one active background script process and streams stdout/stderr logs."""

    def __init__(self):
        self._lock = threading.Lock()
        self.process = None
        self.task_key = None
        self.task_title = None
        self.started_at = None
        self.finished_at = None
        self.exit_code = None
        self.logs = []
        self._next_seq = 0
        self.manual_alert = False
        self._subscribers = []
        self.registration_progress = None
        self.progress_seq = 0

    def receive_registration_progress(self, line, proc):
        prefix = "[REGISTRATION_PROGRESS]"
        if not line.startswith(prefix):
            return False
        try:
            event = json.loads(line[len(prefix):])
            if (not isinstance(event, dict)
                    or event.get("state") not in {"running", "success", "failed"}
                    or not all(isinstance(event.get(k), str) and
                               re.fullmatch(r"[a-zA-Z0-9_]{1,64}", event[k])
                               for k in ("attempt", "stage"))):
                return True
        except (ValueError, TypeError):
            return True
        with self._lock:
            if self.process is not proc:
                return True
            self.progress_seq += 1
            self.registration_progress = {k: event[k] for k in ("attempt", "stage", "state")}
            self.registration_progress.update(seq=self.progress_seq, time_ms=int(time.time() * 1000))
            subscribers = list(self._subscribers)
            payload = {"type": "progress", "progress": self.registration_progress}
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(payload)
            except Exception:
                pass
        return True

    def append_log(self, text, level="info"):
        now_str = datetime.now(LOCAL_ZONE).strftime("%H:%M:%S")
        with self._lock:
            self._next_seq += 1
            entry = {
                "seq": self._next_seq,
                "time": now_str,
                "text": text,
                "level": level,
            }
            self.logs.append(entry)
            if len(self.logs) > 3000:
                self.logs = self.logs[-2500:]
            if any(phrase in text for phrase in ("保持打开", "已暂停剩余任务")):
                self.manual_alert = True
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(entry)
            except Exception:
                pass

    def subscribe(self):
        q = []
        import queue
        subscriber_queue = queue.Queue(maxsize=500)
        with self._lock:
            self._subscribers.append(subscriber_queue)
        return subscriber_queue

    def unsubscribe(self, subscriber_queue):
        with self._lock:
            if subscriber_queue in self._subscribers:
                self._subscribers.remove(subscriber_queue)

    def clear_logs(self):
        with self._lock:
            self.logs.clear()
            self.manual_alert = False

    def status(self):
        with self._lock:
            running = self.process is not None and self.process.poll() is None
            if not running and self.process is not None and self.exit_code is None:
                self.exit_code = self.process.poll()
                self.finished_at = datetime.now(LOCAL_ZONE).strftime("%Y-%m-%d %H:%M:%S")
            return {
                "running": running,
                "task_key": self.task_key,
                "task_title": self.task_title,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "exit_code": self.exit_code,
                "manual_alert": self.manual_alert if running else False,
                "log_count": len(self.logs),
                "registration_progress": self.registration_progress,
                "progress_seq": self.progress_seq,
            }

    def start(self, task_key, extra_args=None):
        if 版本更新.STATE['busy']:
            raise RuntimeError('正在更新程序，请等待更新完成后再启动任务。')
        if task_key not in TASK_DEFINITIONS:
            raise ValueError(f"未知的任务类型：{task_key}")
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                raise RuntimeError(f"当前已有任务正在运行（{self.task_title}），请等待完成或先点击停止。")
            spec = TASK_DEFINITIONS[task_key]
            cmd = list(spec["command"]())
            if extra_args:
                cmd.extend(extra_args)
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
            self.process = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=creationflags,
            )
            self.task_key = task_key
            self.task_title = spec["title"]
            self.started_at = datetime.now(LOCAL_ZONE).strftime("%Y-%m-%d %H:%M:%S")
            self.finished_at = None
            self.exit_code = None
            self.manual_alert = False
            self.registration_progress = None
            self.progress_seq += 1

        self.append_log(f"▶ 已启动任务：{spec['title']}", level="system")
        threading.Thread(target=self._reader_thread, args=(self.process, spec["title"]), daemon=True).start()
        return self.status()

    def _reader_thread(self, proc, title):
        try:
            if proc.stdout:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        continue
                    if self.receive_registration_progress(line, proc):
                        continue
                    # 彻底拦截并静默底层性能诊断串 NET-DIAG，写入后台文件，绝不渲染至前端
                    if "[NET-DIAG]" in line:
                        try:
                            diag_path = ROOT / "运行记录" / "网络诊断.log"
                            diag_path.parent.mkdir(parents=True, exist_ok=True)
                            with open(diag_path, "a", encoding="utf-8") as df:
                                df.write(line + "\n")
                        except Exception:
                            pass
                        continue

                    level = "info"
                    if "[INIT]" in line:
                        level = "init"
                    elif "[STEP]" in line:
                        level = "step"
                    elif "[WARN]" in line:
                        level = "warn"
                    elif "[FAIL]" in line or "[ERR]" in line:
                        level = "error"
                    elif "[NET]" in line:
                        level = "net"
                    elif line.startswith("---") or line.startswith("==="):
                        level = "divider"
                    elif any(w in line for w in ("[OK]", "已收到验证码", "已确认成功", "校验通过", "测试通过", "已完成", "final_state=READY")):
                        level = "success"
                    elif any(w in line for w in ("准备重新发送", "打开重发", "需人工", "暂停", "跳过", "重试", "检测到网络/代理层异常", "state_change:")):
                        level = "warn"
                    elif any(w in line for w in ("失败", "错误", "无法开始", "未完成", "仍未收到", "本条验证码未收到", "🛑", "final_state=FAILED")):
                        level = "error"
                    self.append_log(line, level=level)
        except Exception as err:
            self.append_log(f"读取日志异常：{type(err).__name__}", level="error")
        finally:
            code = proc.wait()
            with self._lock:
                if self.process is proc:
                    self.exit_code = code
                    self.finished_at = datetime.now(LOCAL_ZONE).strftime("%Y-%m-%d %H:%M:%S")
                    self.manual_alert = False
                    if self.registration_progress and self.registration_progress["state"] == "running":
                        self.progress_seq += 1
                        self.registration_progress = {
                            **self.registration_progress, "seq": self.progress_seq,
                            "state": "failed", "stage": "interrupted" if code == 130 else "task_ended",
                            "time_ms": int(time.time() * 1000),
                        }
            if code == 0:
                self.append_log(f"✔ 任务结束：{title}（退出码 0）", level="success")
            else:
                self.append_log(f"■ 任务结束：{title}（退出码 {code}）", level="warn")

    def stop(self):
        with self._lock:
            proc = self.process
            title = self.task_title
        if proc is None or proc.poll() is not None:
            return {"stopped": False, "message": "当前没有正在运行的任务。"}
        self.append_log(f"⏹ 正在请求停止任务：{title}……", level="warn")
        try:
            if os.name == "nt":
                proc.send_signal( getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM) )
            else:
                proc.send_signal(signal.SIGINT)
        except Exception:
            pass
        for _ in range(100):
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return {"stopped": True, "message": "已发送停止信号。"}


TASK_MANAGER = TaskManager()


def read_ledger_summary():
    """Read 运行记录/处理记录.jsonl and summarize latest state per account key."""
    ledger_path = ROOT / "运行记录" / "处理记录.jsonl"
    by_key = {}
    raw_events = []
    if not ledger_path.exists():
        return by_key, raw_events
    try:
        for line in ledger_path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            key = item.get("key")
            if not isinstance(key, str):
                continue
            raw_events.append(item)
            prev = by_key.get(key, {})
            state = item.get("state", "not_started")
            label, badge = STATE_LABELS.get(state, (state, "neutral"))
            by_key[key] = {
                "key": key,
                "id": item.get("id") or prev.get("id", ""),
                "state": state,
                "state_label": label,
                "badge": badge,
                "stage": item.get("stage") or prev.get("stage", ""),
                "round": item.get("round") or prev.get("round", 1),
                "next_round": item.get("next_round"),
                "message": item.get("message") or prev.get("message", ""),
                "time": item.get("time") or prev.get("time", ""),
                "ip": item.get("ip") or prev.get("ip", ""),
                "country": item.get("country") or prev.get("country", ""),
                "batch_id": item.get("batch_id") or prev.get("batch_id", ""),
                "external_action_started": bool(
                    item.get("external_action_started")
                    or prev.get("external_action_started")
                    or state in EXTERNAL_STATES
                ),
            }
    except Exception:
        pass
    return by_key, raw_events


def reset_ledger_for_emails(emails):
    """Remove processing history for the specified emails from 运行记录/处理记录.jsonl so they return to 'not_started'."""
    ledger_path = ROOT / "运行记录" / "处理记录.jsonl"
    if not ledger_path.exists():
        return 0
    target_keys = {record_key(str(e).strip()) for e in (emails or []) if str(e).strip() and "@" in str(e)}
    if not target_keys:
        return 0
    kept_lines = []
    removed_keys = set()
    for line in ledger_path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            k = item.get("key")
            if isinstance(k, str) and k in target_keys:
                removed_keys.add(k)
                continue
        except Exception:
            pass
        kept_lines.append(line)
    ledger_path.write_text("\n".join(kept_lines) + ("\n" if kept_lines else ""), encoding="utf-8")
    return len(removed_keys)


def read_excel_rows():
    """Read all non-empty rows from 批量账号.xlsx and enrich with ledger status."""
    ensure_workspace_initialized()
    xlsx_path = ROOT / "批量账号.xlsx"
    from openpyxl import load_workbook

    by_key, raw_events = read_ledger_summary()
    workbook = load_workbook(xlsx_path, read_only=True, data_only=False, keep_links=False)
    rows = []
    valid_keys = []
    try:
        if "账号资料" not in workbook.sheetnames:
            raise RuntimeError("批量账号.xlsx 缺少“账号资料”工作表。")
        sheet = workbook["账号资料"]
        for row_idx, row in enumerate(sheet.iter_rows(min_row=6, max_col=9), 6):
            if row_idx > 100005:
                break
            values = [资料导入.cell_value(cell.value) for cell in row]
            if all(v is None or str(v) == "" for v in values):
                continue
            cleaned = ["" if v is None else str(v) for v in values]
            identifier, email, last, first, birthday, gender, password, client_id, token = cleaned
            email_clean = email.strip()
            key = record_key(email_clean) if email_clean and "@" in email_clean else ""
            if key:
                valid_keys.append(key)
            ledger_info = by_key.get(key) if key else None
            missing_fields = [
                HEADERS[i]
                for i, val in enumerate([email, last, first, birthday, gender, password, client_id, token], 1)
                if not str(val).strip()
            ]
            rows.append({
                "row_index": row_idx,
                "id": identifier,
                "email": email,
                "last_name": last,
                "first_name": first,
                "birthday": birthday,
                "gender": gender,
                "password": password,
                "clientId": client_id,
                "refreshToken": token,
                "key": key,
                "complete": len(missing_fields) == 0,
                "missing_fields": missing_fields,
                "status": ledger_info or {
                    "state": "not_started",
                    "state_label": "未开始" if not missing_fields else f"待补齐({len(missing_fields)}项)",
                    "badge": "neutral" if not missing_fields else "warn",
                    "round": "-",
                    "message": "" if not missing_fields else "缺少：" + "、".join(missing_fields),
                    "time": "",
                },
            })
    finally:
        workbook.close()

    unique_keys = sorted(set(valid_keys))
    if unique_keys:
        counts = 批次统计.count_list(unique_keys, raw_events)
    else:
        counts = {name: 0 for name in 批次统计.METRICS}
    total = counts["total"]
    rate = round((counts["success"] / total) * 100, 1) if total > 0 else 0.0
    status_label = (
        "暂无邮箱" if total == 0 else
        "全部处理完" if counts["success"] + counts["failed"] == total else
        "已使用完，待确认" if counts["unused"] == 0 else "未全部处理完"
    )
    return rows, {**counts, "rate": rate, "status_label": status_label}


def save_excel_rows(rows_payload):
    """Write operator-edited account table rows back to 批量账号.xlsx with backup and validation."""
    ensure_workspace_initialized()
    xlsx_path = ROOT / "批量账号.xlsx"
    资料导入.ensure_closed(xlsx_path)

    if not isinstance(rows_payload, list):
        raise ValueError("提交的账号列表格式不正确。")

    seen_emails = set()
    seen_ids = set()
    cleaned_rows = []
    next_auto_id = 1

    for idx, item in enumerate(rows_payload, 1):
        if not isinstance(item, dict):
            continue
        fields = [
            str(item.get("id", "")).strip(),
            str(item.get("email", "")).strip(),
            str(item.get("last_name", "")),
            str(item.get("first_name", "")),
            str(item.get("birthday", "")).strip(),
            str(item.get("gender", "")).strip(),
            str(item.get("password", "")),
            str(item.get("clientId", "")).strip(),
            str(item.get("refreshToken", "")).strip(),
        ]
        if all(not f.strip() for f in fields):
            continue
        email = fields[1]
        if not email or not 资料导入.EMAIL_PATTERN.fullmatch(email):
            raise ValueError(f"第 {idx} 行邮箱格式不正确（{email or '空'}）。")
        email_key = email.casefold()
        if email_key in seen_emails:
            raise ValueError(f"第 {idx} 行邮箱重复（{email}），同一表格中每个邮箱只能出现一次。")
        seen_emails.add(email_key)

        if fields[4]:
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields[4]) or date.fromisoformat(fields[4]) > date.today():
                    raise ValueError()
            except ValueError:
                raise ValueError(f"第 {idx} 行出生日期必须是真实有效的 YYYY-MM-DD 且不晚于今天。") from None

        if any(ord(ch) < 32 or ord(ch) == 127 for f in fields for ch in f):
            raise ValueError(f"第 {idx} 行包含换行或控制字符，请检查输入。")

        row_id = fields[0]
        if not row_id:
            while str(next_auto_id) in seen_ids:
                next_auto_id += 1
            row_id = str(next_auto_id)
            next_auto_id += 1
        elif row_id in seen_ids:
            raise ValueError(f"第 {idx} 行编号重复（{row_id}）。")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", row_id):
            raise ValueError(f"第 {idx} 行编号只能包含字母、数字、短横线和下划线。")
        seen_ids.add(row_id)
        fields[0] = row_id
        cleaned_rows.append(fields)

    book = 资料导入.load_book(xlsx_path)
    try:
        if "账号资料" not in book.sheetnames:
            raise ValueError("表格缺少“账号资料”工作表。")
        sheet = book["账号资料"]
        if [sheet.cell(5, col).value for col in range(1, 10)] != HEADERS:
            raise ValueError("第5行表头与模板不一致。")

        style_row = 6
        max_existing = max(sheet.max_row, 6)
        target_max = max(max_existing, 6 + len(cleaned_rows) - 1)

        for r in range(6, target_max + 1):
            idx = r - 6
            if r > max_existing:
                sheet.row_dimensions[r].height = sheet.row_dimensions[style_row].height
                for c in range(1, 10):
                    src_c = sheet.cell(style_row, c)
                    dst_c = sheet.cell(r, c)
                    if src_c.has_style:
                        dst_c.font = copy(src_c.font)
                        dst_c.fill = copy(src_c.fill)
                        dst_c.border = copy(src_c.border)
                        dst_c.alignment = copy(src_c.alignment)
                        dst_c.number_format = src_c.number_format
            if idx < len(cleaned_rows):
                vals = cleaned_rows[idx]
                for c, val in enumerate(vals, 1):
                    cell = sheet.cell(r, c)
                    if not val:
                        cell.value = None
                    elif c == 5:
                        cell.value = date.fromisoformat(val)
                        cell.number_format = "yyyy-mm-dd"
                    else:
                        cell.value = "'" + val if val.startswith("=") else val
                        cell.number_format = "@"
            else:
                for c in range(1, 10):
                    sheet.cell(r, c).value = None

        backup_dir = ROOT / "历史版本" / "账号表备份"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"账号表_{datetime.now():%Y%m%d_%H%M%S_%f}.xlsx"
        shutil.copy2(xlsx_path, backup_path)

        logs_dir = ROOT / "运行记录"
        logs_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".账号表保存-", suffix=".xlsx", dir=logs_dir, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        book.save(tmp_path)
        os.replace(tmp_path, xlsx_path)
        sync_txt_sources_from_rows([
            {
                "id": f[0],
                "email": f[1],
                "last_name": f[2],
                "first_name": f[3],
                "birthday": f[4],
                "gender": f[5],
                "password": f[6],
                "clientId": f[7],
                "refreshToken": f[8],
            }
            for f in cleaned_rows
        ])
        return {"saved_rows": len(cleaned_rows), "backup": str(backup_path.relative_to(ROOT))}
    finally:
        book.close()


def read_settings_and_txt():
    ensure_workspace_initialized()
    pacing_path = ROOT / "配置资料" / "输入节奏.json"
    autofill_path = ROOT / "配置资料" / "自动填表设置.json"
    email_txt_path = ROOT / "配置资料" / "邮箱原始资料.txt"
    people_txt_path = ROOT / "配置资料" / "人员资料.txt"

    try:
        typing_ms, pause_ms = load_input_pacing(pacing_path)
    except Exception:
        typing_ms, pause_ms = 120, 500

    try:
        autofill = json.loads(autofill_path.read_text(encoding="utf-8-sig")) if autofill_path.exists() else {}
        unified_password = autofill.get("统一注册密码", "") if isinstance(autofill, dict) else ""
    except Exception:
        unified_password = ""

    email_txt = email_txt_path.read_text(encoding="utf-8-sig") if email_txt_path.exists() else ""
    people_txt = people_txt_path.read_text(encoding="utf-8-sig") if people_txt_path.exists() else ""

    return {
        "pacing": {
            "每字间隔毫秒": typing_ms,
            "字段停顿毫秒": pause_ms,
        },
        "unified_password": unified_password,
        "email_txt": email_txt,
        "people_txt": people_txt,
    }


def save_settings(payload):
    ensure_workspace_initialized()
    pacing = payload.get("pacing", {})
    typing_ms = int(pacing.get("每字间隔毫秒", 120))
    pause_ms = int(pacing.get("字段停顿毫秒", 500))
    if not (0 <= typing_ms <= 2000):
        raise ValueError("每字间隔毫秒必须是 0 至 2000 之间的整数。")
    if not (0 <= pause_ms <= 10000):
        raise ValueError("字段停顿毫秒必须是 0 至 10000 之间的整数。")

    unified_password = str(payload.get("unified_password", ""))
    if any(ord(c) < 32 or ord(c) == 127 for c in unified_password):
        raise ValueError("统一注册密码不能包含换行或控制字符。")

    (ROOT / "配置资料" / "输入节奏.json").write_text(
        json.dumps({"每字间隔毫秒": typing_ms, "字段停顿毫秒": pause_ms}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (ROOT / "配置资料" / "自动填表设置.json").write_text(
        json.dumps({"统一注册密码": unified_password}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {"ok": True}


def save_and_import_txt(payload):
    """Save TXT files + unified password, auto-generate missing English profiles if enabled, and import into 批量账号.xlsx."""
    ensure_workspace_initialized()
    email_txt = str(payload.get("email_txt", ""))
    people_txt = str(payload.get("people_txt", ""))
    unified_password = str(payload.get("unified_password", ""))
    run_import = bool(payload.get("run_import", True))
    auto_generate_english = bool(payload.get("auto_generate_english", True))
    auto_generate_password = bool(payload.get("auto_generate_password", True))

    if any(ord(c) < 32 or ord(c) == 127 for c in unified_password):
        raise ValueError("统一注册密码不能包含控制字符。")

    email_path = ROOT / "配置资料" / "邮箱原始资料.txt"
    people_path = ROOT / "配置资料" / "人员资料.txt"
    settings_path = ROOT / "配置资料" / "自动填表设置.json"
    xlsx_path = ROOT / "批量账号.xlsx"

    email_path.write_text(email_txt, encoding="utf-8")
    people_path.write_text(people_txt, encoding="utf-8")
    settings_path.write_text(
        json.dumps({"统一注册密码": unified_password}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if not run_import:
        return {"ok": True, "imported": False, "message": "已保存 TXT 资料和统一注册密码。"}

    records = 资料导入.read_sources(email_path, people_path, settings_path)
    generated_count = 0
    if auto_generate_english:
        existing_rows, _ = read_excel_rows()
        existing_by_email = {r["email"].strip().casefold(): r for r in existing_rows if r.get("email")}
        people_lines_out = []
        for rec in records:
            prof = rec["profile"]
            email_val = rec["mailbox"]["email"]
            ex = existing_by_email.get(email_val.casefold(), {})
            eng = 英文资料生成.generate_english_profile(gender=prof.get("性别") or ex.get("gender"))
            did_gen = False
            for field, ex_key in (("姓氏", "last_name"), ("名字", "first_name"), ("出生日期", "birthday"), ("性别", "gender")):
                if not prof.get(field, "").strip() and not str(ex.get(ex_key, "")).strip():
                    prof[field] = eng[field]
                    did_gen = True
            if not prof.get("密码", "").strip() and not str(ex.get("password", "")).strip():
                if auto_generate_password:
                    prof["密码"] = eng["密码"]
                    did_gen = True
                elif unified_password.strip():
                    prof["密码"] = unified_password.strip()
            if did_gen:
                generated_count += 1
            people_lines_out.append(
                f"{email_val}----{prof.get('姓氏', ex.get('last_name', ''))}----"
                f"{prof.get('名字', ex.get('first_name', ''))}----"
                f"{prof.get('出生日期', ex.get('birthday', ''))}----"
                f"{prof.get('性别', ex.get('gender', ''))}----"
                f"{prof.get('密码', ex.get('password', ''))}"
            )
        if generated_count > 0 and not people_txt.strip():
            people_path.write_text("\n".join(people_lines_out) + "\n", encoding="utf-8")

    book = 资料导入.load_book(xlsx_path)
    try:
        plan = 资料导入.plan_import(book, records)
        backup = 资料导入.write_plan(xlsx_path, book, plan, ROOT / "历史版本" / "账号表备份")
    finally:
        book.close()

    gen_msg = f"（已调用英文资料脚本自动生成 {generated_count} 套姓名/年-月-日/性别）" if generated_count else ""
    TASK_MANAGER.append_log(
        f"📥 TXT 自动填表完成{gen_msg}：读取 {plan['source_count']} 套资料，补齐 {len(plan['changes'])} 个单元格（涉及 {plan['changed_rows']} 行）。",
        level="success",
    )
    return {
        "ok": True,
        "imported": True,
        "generated_count": generated_count,
        "source_count": plan["source_count"],
        "changes_count": len(plan["changes"]),
        "changed_rows": plan["changed_rows"],
        "new_rows": plan["new_rows"],
        "backup": str(backup.relative_to(ROOT)) if backup else None,
        "people_txt": people_path.read_text(encoding="utf-8-sig") if people_path.exists() else "",
        "message": (
            f"已成功导入批量账号.xlsx{gen_msg}：读取 {plan['source_count']} 套，补齐 {len(plan['changes'])} 个空白单元格（{plan['changed_rows']} 行）。"
            if backup else "资料与表格已有内容完全一致，无需修改。"
        ),
    }


def generate_english_for_accounts(payload):
    """Call 本地姓名库 to generate local multi-region (中文/台湾/日本/韩国/美国) First/Last Name, Year-Month-Day, Gender, and <=10 char Password."""
    mode = payload.get("mode", "fill_blank")
    if mode == "single":
        prof = 本地姓名库.get_random_local_profile()
        return {"ok": True, "profile": prof}

    rows_input = payload.get("rows")
    if not isinstance(rows_input, list):
        rows_input, _ = read_excel_rows()

    cfg = read_settings_and_txt()
    unified_pwd = cfg.get("unified_password", "").strip()
    auto_password = bool(payload.get("auto_password", True))
    overwrite = mode == "overwrite_unstarted"

    updated_count = 0
    new_rows = []
    for row in rows_input:
        state_name = (row.get("status") or {}).get("state", "not_started")
        can_overwrite = overwrite and state_name == "not_started"
        needs_fill = (
            can_overwrite
            or not str(row.get("last_name", "")).strip()
            or not str(row.get("first_name", "")).strip()
            or not str(row.get("birthday", "")).strip()
            or not str(row.get("gender", "")).strip()
            or (auto_password and not str(row.get("password", "")).strip())
        )
        if needs_fill and str(row.get("email", "")).strip():
            filled, _ = 本地姓名库.fill_row_profile(
                row,
                overwrite=can_overwrite,
                unified_password=unified_pwd,
                auto_password=auto_password,
            )
            new_rows.append(filled)
            updated_count += 1
        else:
            new_rows.append(row)

    if updated_count > 0:
        save_res = save_excel_rows(new_rows)
        TASK_MANAGER.append_log(
            f"🎲 已调用本地姓名库：自动补齐/生成 {updated_count} 套多地区姓名（中文/台湾/日本/韩国/美国）与年-月-日出生日期，并同步保存到 批量账号.xlsx。",
            level="success",
        )
        return {
            "ok": True,
            "updated_count": updated_count,
            "backup": save_res["backup"],
            "message": f"已自动生成并补齐 {updated_count} 套英文资料（姓、名、年-月-日、性别、密码），已保存到 批量账号.xlsx。",
        }
    return {
        "ok": True,
        "updated_count": 0,
        "message": "所有账号行的姓名、出生日期（年-月-日）、性别与密码均已完整，无需补齐。",
    }


def find_node_executable():
    """Locate Node.js binary for running 自建邮箱桥接.mjs."""
    node_bin = shutil.which("node")
    if node_bin:
        return node_bin
    for candidate in (
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        str(ROOT / ".cache" / "codex-runtimes" / "codex-primary-runtime" / "dependencies" / "node" / "node.exe"),
    ):
        if Path(candidate).is_file():
            return candidate
    raise RuntimeError("未检测到 Node.js 运行环境，无法调用 162i 邮箱桥接脚本。")


def run_mailhub_bridge(action, payload=None):
    """Invoke 程序/自建邮箱桥接.mjs and return parsed JSON result."""
    node_bin = find_node_executable()
    script_path = PROGRAM_DIR / "自建邮箱桥接.mjs"
    proc = subprocess.run(
        [node_bin, str(script_path), action, json.dumps(payload or {}, ensure_ascii=False)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    stdout = (proc.stdout or "").strip()
    if not stdout:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(f"162i 邮箱服务无响应：{stderr or '未知错误'}")
    last_line = stdout.splitlines()[-1]
    data = json.loads(last_line)
    if not data.get("ok"):
        raise RuntimeError(data.get("error") or "162i 邮箱操作失败。")
    return data


def get_mailhub_status():
    """Return 8010 admin status and hub mailbox inventory compared against 批量账号.xlsx."""
    try:
        hub = run_mailhub_bridge("status")
    except Exception as err:
        return {
            "ok": False,
            "adminLoggedIn": False,
            "domain": "162i.com",
            "total_in_hub": 0,
            "unimported_count": 0,
            "error": str(err),
        }
    rows, _ = read_excel_rows()
    existing_emails = {str(r.get("email", "")).strip().casefold() for r in rows if r.get("email")}
    hub_mailboxes = hub.get("mailboxes") or []
    unimported = [m for m in hub_mailboxes if str(m.get("email", "")).strip().casefold() not in existing_emails]
    return {
        "ok": True,
        "domain": hub.get("domain", "162i.com"),
        "mailbox_password_configured": bool(default_mailbox_password()),
        "adminUrl": hub.get("adminUrl", "http://mail.162i.com:8010"),
        "adminLoggedIn": bool(hub.get("adminLoggedIn")),
        "adminUsername": hub.get("adminUsername", ""),
        "total_in_hub": len(hub_mailboxes),
        "unimported_count": len(unimported),
        "mailboxes": hub_mailboxes,
    }


def sync_txt_sources_from_rows(rows):
    """Synchronize 配置资料/邮箱原始资料.txt and 配置资料/人员资料.txt with the account rows."""
    email_lines = []
    people_lines = []
    for r in rows:
        em = str(r.get("email", "")).strip()
        if not em:
            continue
        cid = str(r.get("clientId", "")).strip() or "162i"
        tok = str(r.get("refreshToken", "")).strip() or default_mailbox_password()
        mail_pwd = tok if cid.casefold() in {"162i", "162i.com", "ewomail", "rainloop"} else "mailpass"
        email_lines.append(f"{em}----{mail_pwd}----{cid}----{tok}")
        people_lines.append(
            f"{em}----{r.get('last_name', '')}----{r.get('first_name', '')}----"
            f"{r.get('birthday', '')}----{r.get('gender', '')}----{r.get('password', '')}"
        )
    (ROOT / "配置资料" / "邮箱原始资料.txt").write_text("\n".join(email_lines) + ("\n" if email_lines else ""), encoding="utf-8")
    (ROOT / "配置资料" / "人员资料.txt").write_text("\n".join(people_lines) + ("\n" if people_lines else ""), encoding="utf-8")


def prepare_mailhub_accounts(payload):
    """Create new @162i.com mailboxes or import existing ones from mail-otp-hub, generate English profiles (20-30yo, <=10 char password), write to 批量账号.xlsx, and optionally start Facebook registration."""
    mode = str(payload.get("mode", "create_new")).strip()
    count = int(payload.get("count", 5))
    replace_existing = bool(payload.get("replace_existing", False))
    auto_start_register = bool(payload.get("auto_start_register", False))

    existing_rows, _ = read_excel_rows()
    base_rows = [] if replace_existing else list(existing_rows)
    existing_emails = {str(r.get("email", "")).strip().casefold() for r in base_rows if r.get("email")}

    target_mailboxes = []
    failed_creations = []

    if mode == "import_existing":
        hub = run_mailhub_bridge("status")
        for m in hub.get("mailboxes") or []:
            em = str(m.get("email", "")).strip()
            if em and em.casefold() not in existing_emails:
                target_mailboxes.append({
                    "email": em,
                    "password": m.get("password") or default_mailbox_password(),
                })
        if not target_mailboxes:
            raise ValueError("汇聚台中的所有 162i.com 邮箱均已在当前表格中，无需重复导入；可选择“新建随机邮箱”。")
    else:
        if not (1 <= count <= 100):
            raise ValueError("单次生成邮箱数量需为 1 至 100 之间。")
        TASK_MANAGER.append_log(f"📬 正在连接 8010 后台批量创建 {count} 个 @162i.com 邮箱……", level="info")
        res = run_mailhub_bridge(
            "create_random",
            {
                "count": count,
                "name": "Facebook注册邮箱",
                "excludeEmails": list(existing_emails),
            },
        )
        target_mailboxes = res.get("created") or []
        failed_creations = res.get("failed") or []
        if not target_mailboxes:
            err_detail = failed_creations[0].get("error") if failed_creations else "未知原因"
            raise RuntimeError(f"创建 @162i.com 邮箱失败：{err_detail}")

    used_ids = {str(r.get("id", "")).strip() for r in base_rows if str(r.get("id", "")).strip()}
    next_id_num = 1
    added_count = 0

    for item in target_mailboxes:
        em = str(item.get("email", "")).strip()
        if not em or em.casefold() in existing_emails:
            continue
        while str(next_id_num) in used_ids:
            next_id_num += 1
        row_id = str(next_id_num)
        used_ids.add(row_id)
        existing_emails.add(em.casefold())

        eng = 本地姓名库.get_random_local_profile()
        base_rows.append({
            "id": row_id,
            "email": em,
            "last_name": eng["姓氏"],
            "first_name": eng["名字"],
            "birthday": eng["出生日期"],
            "gender": eng["性别"],
            "password": eng["密码"],
            "clientId": "162i",
            "refreshToken": str(item.get("password") or default_mailbox_password()),
        })
        added_count += 1

    # Also fill any existing rows that were missing English profiles
    for idx, row in enumerate(base_rows):
        if (
            not str(row.get("last_name", "")).strip()
            or not str(row.get("first_name", "")).strip()
            or not str(row.get("birthday", "")).strip()
            or not str(row.get("gender", "")).strip()
            or not str(row.get("password", "")).strip()
        ):
            filled, _ = 本地姓名库.fill_row_profile(row, overwrite=False, auto_password=True)
            base_rows[idx] = filled

    save_res = save_excel_rows(base_rows)
    sync_txt_sources_from_rows(base_rows)

    action_desc = "导入汇聚台已有" if mode == "import_existing" else "新建并写入"
    TASK_MANAGER.append_log(
        f"✅ 已{action_desc} {added_count} 个 @162i.com 邮箱，并从本地姓名库分配多地区姓名（中文/台湾/日本/韩国/美国）、20-30岁生日、性别与随机密码，已写入 批量账号.xlsx。",
        level="success",
    )

    started_task = None
    if auto_start_register:
        auto_replenish = bool(payload.get("auto_replenish", True))
        extra = ["--auto-replenish", "--replenish-count", str(max(1, min(100, count)))] if auto_replenish else ["--no-auto-replenish"]
        started_task = TASK_MANAGER.start("register", extra_args=extra)

    return {
        "ok": True,
        "added_count": added_count,
        "failed_creations": failed_creations,
        "saved_rows": save_res["saved_rows"],
        "backup": save_res["backup"],
        "auto_started": auto_start_register,
        "task": started_task or TASK_MANAGER.status(),
        "message": (
            f"已成功{action_desc} {added_count} 个 @162i.com 邮箱及配套英文资料"
            + ("，并已立即启动 Facebook 注册流程！" if auto_start_register else "，已保存到 批量账号.xlsx。")
        ),
    }


def read_results_and_batches():
    ensure_workspace_initialized()
    success_path = ROOT / "成功账号.txt"
    failure_path = ROOT / "失败账号.txt"
    stats_json_path = ROOT / "运行记录" / "批次统计.json"
    batches_dir = ROOT / "批次记录"

    success_text = success_path.read_text(encoding="utf-8-sig") if success_path.exists() else "暂无成功账号记录。"
    failure_text = failure_path.read_text(encoding="utf-8-sig") if failure_path.exists() else "暂无失败账号记录。"

    batch_folders = []
    if batches_dir.exists():
        for folder in sorted([p for p in batches_dir.iterdir() if p.is_dir()], key=lambda x: x.name, reverse=True):
            info_f = folder / "批次信息.txt"
            succ_f = folder / "成功账号.txt"
            fail_f = folder / "失败账号.txt"
            batch_folders.append({
                "name": folder.name,
                "info": info_f.read_text(encoding="utf-8-sig") if info_f.exists() else "",
                "success": succ_f.read_text(encoding="utf-8-sig") if succ_f.exists() else "",
                "failure": fail_f.read_text(encoding="utf-8-sig") if fail_f.exists() else "",
            })

    stats_batches = []
    if stats_json_path.exists():
        try:
            doc = json.loads(stats_json_path.read_text(encoding="utf-8-sig"))
            for item in doc.get("batches", {}).values():
                m = item.get("metrics", {})
                total = m.get("total", 0)
                succ = m.get("success", 0)
                stats_batches.append({
                    "batch_id": item.get("batch_id", ""),
                    "source": item.get("source", ""),
                    "updated_at": item.get("updated_at", ""),
                    "total": total,
                    "used": m.get("used", 0),
                    "submitted": m.get("submitted", 0),
                    "success": succ,
                    "failed": m.get("failed", 0),
                    "pending": m.get("pending", 0),
                    "unused": m.get("unused", 0),
                    "rate": round((succ / total) * 100, 1) if total > 0 else 0.0,
                })
            stats_batches.sort(key=lambda x: x["batch_id"], reverse=True)
        except Exception:
            pass

    return {
        "success_text": success_text,
        "failure_text": failure_text,
        "batch_folders": batch_folders,
        "stats_batches": stats_batches,
    }


class ConsoleRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format_str, *args):
        # Suppress noisy HTTP access logs in terminal
        pass

    def _send_json(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8-sig"))

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)

        try:
            if route in ("/", "/index.html"):
                html_path = PROGRAM_DIR / "网页界面.html"
                content = html_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return

            if route == "/api/overview":
                rows, metrics = read_excel_rows()
                config = read_settings_and_txt()
                self._send_json({
                    "ok": True,
                    "version": VERSION,
                    "workspace": str(ROOT),
                    "task": TASK_MANAGER.status(),
                    "metrics": metrics,
                    "accounts": rows,
                    "config": config,
                    "mailhub": get_mailhub_status(),
                    "proxy": 代理转发.proxy_pool_status(),
                })
                return

            if route == "/api/proxy/pool":
                self._send_json({"ok": True, "proxy": 代理转发.proxy_pool_status()})
                return

            if route == "/api/update/check":
                self._send_json({"ok": True, **版本更新.public_info(版本更新.latest())})
                return

            if route == "/api/update/status":
                self._send_json({"ok": True, **版本更新.STATE})
                return

            if route == "/api/tasks/status":
                self._send_json({"ok": True, "task": TASK_MANAGER.status()})
                return

            if route == "/api/mailhub/status":
                self._send_json(get_mailhub_status())
                return

            if route == "/api/mailhub/captcha":
                res = run_mailhub_bridge("captcha")
                self._send_json(res)
                return

            if route == "/api/logs":
                since = int(query.get("since", ["0"])[0])
                with TASK_MANAGER._lock:
                    logs = [item for item in TASK_MANAGER.logs if item["seq"] > since]
                self._send_json({
                    "ok": True,
                    "task": TASK_MANAGER.status(),
                    "logs": logs,
                })
                return

            if route == "/api/logs/stream":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                sub = TASK_MANAGER.subscribe()
                try:
                    import queue
                    while True:
                        try:
                            entry = sub.get(timeout=2.0)
                            message = ({"type": "progress", "progress": entry["progress"]}
                                       if entry.get("type") == "progress" else {"type": "log", "entry": entry})
                            payload = json.dumps({**message, "task": TASK_MANAGER.status()}, ensure_ascii=False)
                            self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            heartbeat = json.dumps({"type": "status", "task": TASK_MANAGER.status()}, ensure_ascii=False)
                            self.wfile.write(f"data: {heartbeat}\n\n".encode("utf-8"))
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    TASK_MANAGER.unsubscribe(sub)
                return

            if route == "/api/results":
                self._send_json({"ok": True, **read_results_and_batches()})
                return

            if route == "/api/download":
                target_name = unquote(query.get("file", [""])[0])
                allowed = {
                    "批量账号.xlsx": ROOT / "批量账号.xlsx",
                    "批次统计.xlsx": ROOT / "批次统计.xlsx",
                    "成功账号.xlsx": ROOT / "成功账号.xlsx",
                    "成功账号.txt": ROOT / "成功账号.txt",
                    "失败账号.txt": ROOT / "失败账号.txt",
                }
                file_path = allowed.get(target_name)
                if file_path is None or not file_path.is_file():
                    self._send_json({"ok": False, "error": "请求下载的文件尚未生成或不存在。"}, status=HTTPStatus.NOT_FOUND)
                    return
                data = file_path.read_bytes()
                mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if file_path.suffix == ".xlsx" else "text/plain; charset=utf-8"
                from urllib.parse import quote
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(file_path.name)}")
                self.end_headers()
                self.wfile.write(data)
                return

            self._send_json({"ok": False, "error": "未找到请求的接口。"}, status=HTTPStatus.NOT_FOUND)
        except Exception as err:
            self._send_json({"ok": False, "error": str(err)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self):
        parsed = urlparse(self.path)
        route = parsed.path

        try:
            body = self._read_json_body()

            if route == "/api/mailhub/settings":
                save_mailbox_password(body.get('password'))
                self._send_json({"ok": True, "configured": True})
                return

            if route == "/api/update/install":
                origin = self.headers.get('Origin')
                if origin and origin != 'http://' + self.headers.get('Host', ''):
                    self._send_json({"ok": False, "error": "更新请求来源无效。"}, status=HTTPStatus.FORBIDDEN)
                    return
                if TASK_MANAGER.status()['running']:
                    raise RuntimeError('请先停止当前注册任务，再更新程序。')
                if not 版本更新.LOCK.acquire(blocking=False):
                    raise RuntimeError('已有更新正在进行。')
                版本更新.STATE.update(busy=True, phase='checking')
                try:
                    stage = 版本更新.stage_update()
                    if TASK_MANAGER.status()['running']:
                        raise RuntimeError('任务正在运行，已取消安装。')
                    版本更新.schedule_apply(stage)
                    版本更新.STATE['phase'] = 'restarting'
                    self._send_json({"ok": True, "message": "校验完成，程序正在重启。"})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                except Exception:
                    版本更新.STATE.update(busy=False, phase='failed')
                    raise
                finally:
                    版本更新.LOCK.release()
                return

            if route == "/api/tasks/start":
                task_key = body.get("task_key", "")
                if task_key in ("check", "register", "retry_unsubmitted", "retry_round_three"):
                    try:
                        generate_english_for_accounts({"mode": "fill_blank", "auto_password": True})
                    except Exception:
                        pass
                extra = []
                if task_key == "register":
                    auto_replenish = bool(body.get("auto_replenish", True))
                    rep_count = max(1, min(100, int(body.get("replenish_count", 5))))
                    extra = ["--auto-replenish", "--replenish-count", str(rep_count)] if auto_replenish else ["--no-auto-replenish"]
                status = TASK_MANAGER.start(task_key, extra_args=extra)
                self._send_json({"ok": True, "task": status})
                return

            if route == "/api/accounts/generate-english":
                res = generate_english_for_accounts(body)
                if body.get("mode") == "single":
                    self._send_json(res)
                    return
                rows, metrics = read_excel_rows()
                self._send_json({
                    **res,
                    "accounts": rows,
                    "metrics": metrics,
                })
                return

            if route == "/api/tasks/stop":
                res = TASK_MANAGER.stop()
                self._send_json({"ok": True, **res, "task": TASK_MANAGER.status()})
                return

            if route == "/api/logs/clear":
                TASK_MANAGER.clear_logs()
                self._send_json({"ok": True})
                return

            if route == "/api/accounts/save":
                res = save_excel_rows(body.get("rows", []))
                rows, metrics = read_excel_rows()
                self._send_json({
                    "ok": True,
                    "message": f"已实时同步保存 {res['saved_rows']} 套账号到 批量账号.xlsx（原文件已备份至 {res['backup']}）。",
                    "accounts": rows,
                    "metrics": metrics,
                    "mailhub": get_mailhub_status(),
                })
                return

            if route == "/api/txt-sources/import":
                res = save_and_import_txt(body)
                rows, metrics = read_excel_rows()
                self._send_json({
                    "ok": True,
                    **res,
                    "accounts": rows,
                    "metrics": metrics,
                })
                return

            if route == "/api/settings":
                save_settings(body)
                self._send_json({"ok": True, "message": "参数设置已保存。"})
                return

            if route == "/api/mailhub/login":
                run_mailhub_bridge("login", body)
                hub_status = get_mailhub_status()
                TASK_MANAGER.append_log(f"🔐 已成功登录 162i 邮箱 8010 管理后台（账号：{hub_status.get('adminUsername') or 'admin'}）。", level="success")
                self._send_json({
                    "ok": True,
                    "message": "已成功连接 8010 邮箱管理后台！",
                    "mailhub": hub_status,
                })
                return

            if route == "/api/mailhub/prepare":
                res = prepare_mailhub_accounts(body)
                rows, metrics = read_excel_rows()
                self._send_json({
                    **res,
                    "accounts": rows,
                    "metrics": metrics,
                    "mailhub": get_mailhub_status(),
                })
                return

            if route == "/api/accounts/reset-status":
                emails = body.get("emails") or []
                removed = reset_ledger_for_emails(emails)
                rows, metrics = read_excel_rows()
                TASK_MANAGER.append_log(f"↺ 已将 {removed} 个账号的状态重置为“未开始（待注册）”。", level="info")
                self._send_json({
                    "ok": True,
                    "reset_count": removed,
                    "message": f"已将 {removed} 个账号的执行状态重置为“未开始”。",
                    "accounts": rows,
                    "metrics": metrics,
                })
                return

            if route in ("/api/proxy/pool/save", "/api/proxy/pool/test", "/api/proxy/pool/clear-dead"):
                if TASK_MANAGER.status().get("running"):
                    raise 代理转发.ProxyBusyError("任务执行期间不能修改或批量测活代理池，请等待任务结束。")
                if route.endswith("/save"):
                    代理转发.save_proxy_pool_config(body)
                    message = "代理池已保存。"
                elif route.endswith("/clear-dead"):
                    removed = 代理转发.clear_dead_proxies()
                    message = f"已清除 {removed} 条失效代理。"
                else:
                    代理转发.test_proxy_pool()
                    message = "批量测活完成。"
                self._send_json({"ok": True, "proxy": 代理转发.proxy_pool_status(), "message": message})
                return

            if route == "/api/proxy/save":
                cfg = 代理转发.save_proxy_config(body)
                state_desc = f"已启用（{cfg['host']}:{cfg['port']}）" if cfg["enabled"] else "已关闭"
                refresh_desc = "，已配置刷新 IP 链接" if cfg.get("refresh_url") else ""
                TASK_MANAGER.append_log(f"🌐 动态 SOCKS5 代理配置已保存：{state_desc}{refresh_desc}。", level="info")
                self._send_json({
                    "ok": True,
                    "proxy": cfg,
                    "message": f"动态 SOCKS5 代理设置已保存（{state_desc}{refresh_desc}）。",
                })
                return

            if route == "/api/proxy/test":
                if TASK_MANAGER.status().get("running") and bool(body.get("call_refresh", True)):
                    raise 代理转发.ProxyBusyError(
                        "后台批量注册任务正在运行中，禁止手动触发 IP 刷新以免中断当前注册窗口连接。"
                    )
                cfg = 代理转发.save_proxy_config(body)
                call_refresh = bool(body.get("call_refresh", True))
                info = 代理转发.probe_exit_ip(
                    cfg,
                    call_refresh=call_refresh,
                    timeout=14.0,
                    is_manual=True,
                    task_id="web-manual-test",
                )
                country = info.get("country") or info.get("location") or "未知"
                loc = f"（国家：{country}" + (f" · {info['location']}" if info.get("location") and info["location"] != country else "") + "）"
                ref_note = "已请求刷新链接并确认切换 IP，" if info.get("refreshed") else ""
                TASK_MANAGER.append_log(f"🌐 动态 SOCKS5 代理测试成功！{ref_note}当前出口 IP：{info['ip']} {loc}", level="success")
                self._send_json({
                    "ok": True,
                    "proxy": cfg,
                    "ip_info": info,
                    "message": f"代理连通成功！{ref_note}出口 IP：{info['ip']} {loc}",
                })
                return

            if route == "/api/results/clear-failures":
                fail_path = ROOT / "失败账号.txt"
                if fail_path.exists():
                    fail_path.write_text("", encoding="utf-8")
                self._send_json({"ok": True, "message": "已清空 失败账号.txt。", **read_results_and_batches()})
                return

            self._send_json({"ok": False, "error": "未知的操作接口。"}, status=HTTPStatus.NOT_FOUND)
        except (资料导入.ImportProblem, 批次统计.StatisticsError, ValueError, RuntimeError) as err:
            self._send_json({"ok": False, "error": str(err)}, status=HTTPStatus.BAD_REQUEST)
        except Exception as err:
            self._send_json({"ok": False, "error": f"操作失败（{type(err).__name__}）：{err}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)


def find_available_port(preferred=8765):
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return preferred


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main():
    parser = argparse.ArgumentParser(description="启动本地网页版 Facebook 注册与验证控制台。")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="首选端口，默认 8765")
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    ensure_workspace_initialized()
    port = find_available_port(args.port)
    url = f"http://{args.host}:{port}"

    server = QuietThreadingHTTPServer((args.host, port), ConsoleRequestHandler)
    print("=" * 60, flush=True)
    print(f" Facebook 批量注册本地网页工作台已启动（版本 {VERSION}）", flush=True)
    print(f" 访问地址：{url}", flush=True)
    print(f" 工作目录：{ROOT}", flush=True)
    print(" 关闭此窗口即可停止网页服务。", flush=True)
    print("=" * 60, flush=True)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭网页服务……", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
