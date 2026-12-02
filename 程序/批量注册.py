"""Sequential registration and email verification using locally supplied records."""

import argparse
from copy import copy
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from 打开注册页 import prepare_playwright
from 表单填写 import fill_form, name_fields, validate_data, exact, load_input_pacing, has_name_policy_error, replace_name_in_form
from 邮箱收码 import MailboxClient, MailboxError, MailboxWaitTimeout
from 批次记录 import BatchRecordStore, BatchRecordError
from 批次统计 import update_statistics, StatisticsError
from 表格读取 import HEADERS
import 资料导入
import 英文资料生成
import 本地姓名库
import 代理转发
import 便携运行
from 终端日志 import AccountStepLogger, log_net_switch
from 本地配置 import default_mailbox_password


PROGRAM_DIR = Path(__file__).resolve().parent
ROOT = PROGRAM_DIR.parent
VERSION = "2026.10.25.21"
MAX_ACCOUNT_ROUNDS = 3
MAX_MAIL_WAIT_ROUNDS = 3
MAX_REGISTRATION_REFRESHES = 50
MAX_CONSECUTIVE_NETWORK_FAILURES = 3
MAIL_API_COOLDOWN_SECONDS = 60
SUBMIT_LOOKUP_ERROR = "没有识别到唯一注册提交按钮，已停止以避免误点。"
DEFAULT_SETTINGS = {
    "mail_wait_seconds": 60, "poll_interval_seconds": 4,
    "request_timeout_seconds": 30, "between_accounts_seconds": 2,
    "api_headers": {},
}
EXTERNAL_STATES = {
    "registration_submit_pending", "registration_submitted", "verification_submit_pending",
    "verification_submitted", "verified", "needs_manual", "submitted_unverified",
    "code_resend_pending", "code_resent", "waiting_mail_retry",
    "registration_error_refresh_pending", "registration_error_refreshed",
    "registration_retry_submit_pending", "registration_retry_submitted",
    "registration_form_failed",
}


class WorkflowError(RuntimeError):
    pass


class ManualRequired(WorkflowError):
    pass


class VerificationMailUnavailable(WorkflowError):
    """Submitted once; mail did not arrive. Record and continue without registering again."""


class RegistrationFormRejected(WorkflowError):
    pass


class NamePolicyRejected(WorkflowError):
    """Facebook explicitly rejected the name due to everyday name policy rules."""


def utc_now():
    return datetime.now(timezone.utc)


def record_key(email):
    return hashlib.sha256(email.casefold().encode()).hexdigest()[:24]


def load_batch(path):
    if Path(path).suffix.casefold() == ".xlsx":
        from 表格读取 import load_excel_document, ExcelInputError
        try:
            document = load_excel_document(path)
        except ExcelInputError as failure:
            raise WorkflowError(str(failure)) from None
    else:
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raise WorkflowError("无法读取批量数据文件，请检查路径和 JSON 格式。") from None
    if not isinstance(document, dict) or set(document) - {"settings", "accounts"}:
        raise WorkflowError("数据文件顶层仅支持 settings、accounts。")
    settings = document.get("settings", {})
    if not isinstance(settings, dict) or set(settings) - set(DEFAULT_SETTINGS):
        raise WorkflowError("settings 包含未知配置项。")
    settings = {**DEFAULT_SETTINGS, **settings}
    for name, minimum, maximum in (
        ("mail_wait_seconds", 10, 900), ("poll_interval_seconds", 2, 60),
        ("request_timeout_seconds", 5, 60), ("between_accounts_seconds", 0, 300),
    ):
        if type(settings[name]) is not int or not minimum <= settings[name] <= maximum:
            raise WorkflowError(f"配置 {name} 必须为 {minimum} 至 {maximum} 之间的整数。")
    if not isinstance(settings["api_headers"], dict) or not all(
        isinstance(key, str) and isinstance(value, str) and "\n" not in key + value and "\r" not in key + value
        for key, value in settings["api_headers"].items()
    ):
        raise WorkflowError("api_headers 必须是字符串键值对象，且不能包含换行。")
    if any(key.casefold() in {"host", "content-length", "content-type"} for key in settings["api_headers"]):
        raise WorkflowError("api_headers 不允许覆盖 Host、Content-Length、Content-Type。")
    records = document.get("accounts")
    if not isinstance(records, list) or not records:
        raise WorkflowError("accounts 至少需要一套完整资料。")
    ids, emails = set(), set()
    for number, record in enumerate(records, 1):
        try:
            if not isinstance(record, dict) or set(record) != {"id", "profile", "mailbox"}:
                raise ValueError("每条记录必须包含且仅包含 id、profile、mailbox。")
            if not isinstance(record["id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", record["id"]):
                raise ValueError("id 只能包含字母、数字、短横线和下划线，长度 1 至 64。")
            validate_data(record["profile"])
            mailbox = record["mailbox"]
            if not isinstance(mailbox, dict) or set(mailbox) != {"email", "clientId", "refreshToken"}:
                raise ValueError("mailbox 必须包含 email、clientId、refreshToken。")
            if not all(isinstance(mailbox[key], str) and mailbox[key].strip() for key in mailbox):
                raise ValueError("请填写邮箱 email、clientId 和 refreshToken。")
            email = mailbox["email"]
            if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                raise ValueError("邮箱格式不正确，或包含多余空格。")
            if record["profile"]["手机号或邮箱"].casefold() != email.casefold():
                raise ValueError("注册邮箱与收码邮箱不一致。")
            if record["id"] in ids or email.casefold() in emails:
                raise ValueError("记录 id 或邮箱重复；同一文件中每个邮箱只能使用一次。")
            ids.add(record["id"])
            emails.add(email.casefold())
        except (ValueError, TypeError, KeyError) as failure:
            # Validation errors are fixed messages, never copies of credential values.
            raise WorkflowError(f"第 {number} 套资料：{failure}") from None
    return records, settings


def is_manual_challenge(page):
    from urllib.parse import urlsplit
    path = urlsplit(page.url).path.casefold()
    if any(part in path for part in ("/checkpoint", "/captcha", "/challenge", "/two_step_verification")):
        return True
    challenge = page.locator(
        'iframe[src*="/recaptcha/api2/bframe"], iframe[title*="captcha challenge" i], iframe[src*="hcaptcha.com/captcha"]'
    ).filter(visible=True)
    if challenge.count():
        return True
    wording = page.get_by_text(re.compile(
        r"确认你是真人|确认您是真人|確認你是真人|验证你是真人|验证您是真人|驗證你是真人|驗證您是真人|"
        r"来使用你的主页|來使用你的主頁|人机验证|人機驗證|上传.*身份证|上傳.*身分證|"
        r"输入手机号码以验证|确认你的手机号码|确认手机号码|添加手机号|確認.*手機號碼|"
        r"人脸识别|人臉識別|面部识别|脸部验证|臉部驗證|录制.*视频自拍|拍摄.*视频自拍|錄製.*影片自拍|"
        r"Confirm you.re human|Verify your identity|Upload your ID|Enter your mobile number|Confirm your mobile number|"
        r"Take a video selfie|Record a video selfie|Upload a video selfie|Facial verification", re.I
    )).filter(visible=True)
    return wording.count() > 0


class RegistrationPageError(WorkflowError):
    def __init__(self, message, can_retry=False):
        super().__init__(message)
        self.can_retry = can_retry


class BrowserNetworkError(RegistrationPageError):
    """Browser-level proxy, DNS, or socket connectivity error before submission."""

    def __init__(self, message, can_retry=False, error_code="browser_network_error", retryable=True):
        super().__init__(message, can_retry=can_retry)
        self.error_code = error_code
        self.retryable = retryable


PROXY_FATAL_NET_TAGS = {
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_NO_SUPPORTED_PROXIES",
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_PROXY_AUTH_UNSUPPORTED",
    "ERR_PROXY_CERTIFICATE_INVALID",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_NETWORK_CHANGED",
}

TRANSIENT_NET_TAGS = {
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_CLOSED",
    "ERR_EMPTY_RESPONSE",
    "ERR_TIMED_OUT",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_HTTP2_PROTOCOL_ERROR",
    "ERR_ABORTED",
}


def _open_registration_once(page):
    from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout
    step = "加载 Facebook 注册页面"
    try:
        response = page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=30000)
        status = response.status if response is not None else 0
        if status in (403, 429):
            raise ManualRequired(f"注册网站返回 HTTP {status}，访问受限，已暂停供人工检查。")
        if status >= 400:
            raise RegistrationPageError(f"注册网站返回 HTTP {status}。", can_retry=status in (502, 503, 504))
        if is_manual_challenge(page):
            raise ManualRequired("注册网站要求人工验证，已暂停。")
        step = "处理 Cookie 弹窗"
        cookie = page.get_by_role("button", name=re.compile(
            r"Decline optional cookies|Reject optional cookies|Only allow essential cookies|拒绝可选.*Cookie|拒絕可選.*Cookie|"
            r"Allow essential and optional cookies|Accept all|Allow all|全部允许|接受所有", re.I
        )).filter(visible=True)
        if cookie.count():
            try:
                cookie.first.click(timeout=5000)
            except Exception:
                pass
        first, last = name_fields(page)
        if not (first.is_visible() and last.is_visible()):
            step = "打开注册入口"
            name = re.compile(
                r"^\s*(创建(?:新)?(?:账号|帐号|账户|帐户)|建立(?:新)?(?:帳號|帳戶)|"
                r"註冊(?:新)?(?:帳號|帳戶)|Create\s+(?:a\s+)?(?:new\s+)?account|Sign\s*up|注册|註冊|"
                r"新しいアカウントを作成|アカウントを作成|登録|Crear cuenta nueva|Registrieren|Daftar)\s*$", re.I
            )
            signup_targets = page.locator('[data-testid="open-registration-form-button"]').or_(
                page.get_by_role("button", name=name)
            ).or_(page.get_by_role("link", name=name)).or_(
                page.locator('a[href*="/r.php"], a[href*="/reg/"]')
            ).filter(visible=True)
            if signup_targets.count() >= 1:
                signup_targets.first.click(timeout=20000)
            else:
                page.goto("https://www.facebook.com/r.php", wait_until="domcontentloaded", timeout=20000)
        step = "等待姓名字段"
        first, last = name_fields(page)
        try:
            first.wait_for(state="visible", timeout=12000)
            last.wait_for(state="visible", timeout=12000)
        except PlaywrightTimeout:
            if not page.is_closed() and not (first.is_visible() and last.is_visible()):
                # 若主页弹窗未成功弹出或渲染阻塞，直接跳转独立注册页 r.php 兜底
                try:
                    page.goto("https://www.facebook.com/r.php", wait_until="domcontentloaded", timeout=15000)
                    first, last = name_fields(page)
                    first.wait_for(state="visible", timeout=12000)
                    last.wait_for(state="visible", timeout=12000)
                except Exception:
                    pass
        first.wait_for(state="visible", timeout=5000)
        last.wait_for(state="visible", timeout=5000)
    except PlaywrightError as failure:
        code = re.search(r"(?:net::)?ERR_[A-Z0-9_]+", str(failure))
        if code:
            tag = code.group(0).removeprefix("net::")
            if tag in PROXY_FATAL_NET_TAGS:
                raise BrowserNetworkError(
                    f"{step}失败，代理或网络不可达（{tag}）。",
                    can_retry=False,
                    error_code=tag,
                    retryable=tag not in {"ERR_PROXY_AUTH_UNSUPPORTED", "ERR_NO_SUPPORTED_PROXIES"},
                ) from None
            if tag in TRANSIENT_NET_TAGS:
                raise BrowserNetworkError(
                    f"{step}失败，网络连接中断或超时（{tag}）。",
                    can_retry=True,
                    error_code=tag,
                    retryable=True,
                ) from None
            raise RegistrationPageError(f"{step}失败，网络错误码：{tag}。", can_retry=False) from None
        if page.is_closed():
            raise RegistrationPageError(f"{step}失败：浏览器页面已关闭。") from None
        if isinstance(failure, PlaywrightTimeout):
            if is_manual_challenge(page):
                raise ManualRequired("注册页面要求人工验证，已暂停。") from None
            raise RegistrationPageError(f"{step}超时，请检查网页是否完整加载。", can_retry=True) from None
        raise RegistrationPageError(f"{step}失败（{type(failure).__name__}）；尚未提交注册。") from None


def open_registration(page):
    for attempt in range(2):
        try:
            _open_registration_once(page)
            return
        except RegistrationPageError as failure:
            if attempt == 0 and failure.can_retry and not page.is_closed():
                print(f"{failure} 仅重试一次注册表单加载。", flush=True)
                page.wait_for_timeout(1000)
                continue
            raise


def otp_fields(page):
    single = page.locator(
        'input[autocomplete="one-time-code"], input[name="code"], input[name="confirmation_code"], '
        'input[name="verification_code"], input[name="approvals_code"], input[name="otp"], '
        'input[name="reg_email_confirmation_code"]'
    ).or_(page.get_by_role("textbox", name=re.compile(
        r"验证码|驗證碼|确认码|確認碼|confirmation code|verification code|enter.*code|代码|代碼", re.I
    ))).or_(
        page.get_by_placeholder(re.compile(
            r"验证码|驗證碼|确认码|確認碼|confirmation code|verification code|enter.*code|代码|代碼", re.I
        ))
    ).filter(visible=True)
    digits = page.locator('input[maxlength="1"][inputmode="numeric"]').filter(visible=True)
    if single.count() == 0 and digits.count() == 0:
        otp_hint = page.get_by_text(re.compile(
            r"Enter the confirmation code|Enter the code|confirmation code|verification code|"
            r"We sent a code|check your email|输入确认码|输入验证码|驗證碼|確認碼|コードを入力|코드 입력",
            re.I,
        )).filter(visible=True)
        vis_inputs = page.locator(
            'input[type="text"]:visible, input[type="number"]:visible, input[type="tel"]:visible, input:not([type]):visible'
        )
        if otp_hint.count() > 0 and vis_inputs.count() == 1:
            single = vis_inputs
    return single, digits


REGISTRATION_ERROR_REGEX = re.compile(
    r"An error occurred during (?:your )?registration\.?\s*Please try again|"
    r"error occurred during (?:your )?registration|"
    r"Something went wrong.*Please try again|"
    r"注册(?:过程)?(?:中)?(?:出现|发生)?错误.*请重试|注册时出错.*请重试|"
    r"註冊(?:過程|期間)?(?:中)?(?:發生|出現)?錯誤.*請(?:重試|再試一次)|註冊時發生錯誤.*請再試一次|"
    r"(?:Se produjo|Ocurrió) un error durante (?:tu |el )?registro|"
    r"Une erreur s'est produite lors de (?:votre |l')?inscription|"
    r"Bei (?:deiner |der )?Registrierung ist ein Fehler aufgetreten|"
    r"Ocorreu um erro durante (?:o )?(?:seu )?(?:registro|cadastro|registo)|"
    r"登録中にエラーが発生しました|"
    r"가입.*오류가 발생했습니다|"
    r"Terjadi kesalahan saat pendaftaran|"
    r"Đã xảy ra lỗi trong quá trình đăng ký",
    re.I,
)


def registration_form_error(page):
    message = page.get_by_text(REGISTRATION_ERROR_REGEX).filter(visible=True)
    return message.count() > 0


def refresh_rejected_registration(page, progress, *, submitted, refresh_budget=None):
    from playwright.sync_api import Error as PlaywrightError
    if refresh_budget is None:
        refresh_budget = {"used": 0}
    check_mail_wait_page(page)
    while refresh_budget["used"] < MAX_REGISTRATION_REFRESHES:
        check_mail_wait_page(page)
        refresh_budget["used"] += 1
        progress("registration_error_refresh_pending" if submitted else "registration_form_refresh",
                 f"识别到注册报错（Please try again），正在刷新页面并准备重填第 {refresh_budget['used']} 次")
        page.wait_for_timeout(1200)
        try:
            response = page.reload(wait_until="domcontentloaded", timeout=30000)
        except PlaywrightError:
            raise ManualRequired("注册错误后的自动刷新未完成，请人工检查；没有继续点击注册。") from None
        status = response.status if response is not None else 0
        if status in (403, 429):
            raise ManualRequired(f"刷新后网站返回 HTTP {status}，访问受限，已暂停。")
        if status >= 400:
            raise ManualRequired(f"刷新后网站返回 HTTP {status}，已暂停，没有继续点击注册。")
        deadline = time.monotonic() + 20
        error_since = None
        reopened_entry = False
        while time.monotonic() < deadline:
            check_mail_wait_page(page)
            if verification_complete(page):
                return "verified"
            single, digits = otp_fields(page)
            if single.count() == 1 or digits.count() in range(4, 9):
                return "otp"
            if registration_form_error(page):
                if error_since is None:
                    error_since = time.monotonic()
                if time.monotonic() - error_since >= 2:
                    # Allow a transient old banner to disappear before another reload.
                    break
                page.wait_for_timeout(300)
                continue
            error_since = None
            first, last = name_fields(page)
            if first.is_visible() and last.is_visible():
                page.wait_for_timeout(800)
                progress("registration_error_refreshed" if submitted else "registration_form_refreshed",
                         f"刷新后注册表单已恢复（第 {refresh_budget['used']} 次），继续填写同一套资料")
                return "form"
            # 如果刷新后回到了首页（未显示姓名输入框），自动点击“创建新账号”重新进入注册页
            if not reopened_entry and (time.monotonic() - (deadline - 20)) >= 3.0:
                reopened_entry = True
                try:
                    _open_registration_once(page)
                except Exception:
                    pass
            page.wait_for_timeout(300)
        else:
            raise ManualRequired("刷新后未识别到原注册表单、验证码页或成功状态，已暂停供人工检查。")
    raise RegistrationFormRejected(
        f"本轮已完成最多{MAX_REGISTRATION_REFRESHES}次刷新，仍未恢复注册流程；记录本轮失败，不再刷新或重复提交。")

def wait_for_otp_screen(page, timeout_seconds=40, ignore_error_seconds=0.5):
    start_time = time.monotonic()
    deadline = start_time + timeout_seconds
    while time.monotonic() < deadline:
        check_mail_wait_page(page)
        if verification_complete(page):
            return "verified"
        single, digits = otp_fields(page)
        if single.count() == 1 or digits.count() in range(4, 9):
            return "otp"
        elapsed = time.monotonic() - start_time
        if elapsed >= ignore_error_seconds:
            if has_name_policy_error(page):
                raise NamePolicyRejected("姓名不符合 Facebook 政策（要求使用日常姓名），需要更换新姓名。")
            if registration_form_error(page):
                raise RegistrationFormRejected("注册过程中出现错误。请重试。")
        page.wait_for_timeout(300)
    raise ManualRequired("提交后未识别到邮箱验证码界面；已停止，避免重复提交注册。")


def check_mail_wait_page(page):
    if is_manual_challenge(page):
        raise ManualRequired("等待邮件时网站要求额外身份验证，需要人工处理。")
    restricted = page.get_by_text(re.compile(
        r"请求过于频繁|請求過於頻繁|操作太频繁|尝试次数过多|嘗試次數過多|"
        r"请稍后再试|請稍後再試|暂时被禁止|暫時遭到封鎖|"
        r"Too many (?:requests|attempts)|Try again later|temporarily blocked|rate limit", re.I
    )).filter(visible=True)
    if restricted.count():
        raise ManualRequired("网站提示请求受限或稍后再试，已暂停，不继续重发或处理其他账号。")


def dismiss_otp_help_dialog(page):
    """If the '没有收到验证码？' dialog is still visible on screen, close it via its close button or Escape."""
    try:
        close_btn = page.locator(
            '[role="dialog"] [aria-label="关闭"], [role="dialog"] [aria-label="關閉"], '
            '[role="dialog"] [aria-label="Close"], [role="dialog"] [aria-label="close"]'
        ).filter(visible=True)
        if close_btn.count() >= 1:
            close_btn.first.click(timeout=3000)
            page.wait_for_timeout(350)
            return
        if page.locator('[role="dialog"]').filter(visible=True).count() >= 1:
            page.keyboard.press("Escape")
            page.wait_for_timeout(350)
    except Exception:
        pass


def resend_verification_code(page, progress):
    names = exact([
        "重发验证码", "重新发送验证码", "重新發送驗證碼", "重新发送代码", "重新发送邮件", "重新發送郵件",
        "重新发送电子邮件", "再次发送验证码", "再次发送", "重新发送", "重新發送",
        "发送新验证码", "Resend code", "Resend email", "Resend confirmation email",
        "Resend confirmation code", "Send code again", "Send email again", "Resend",
    ])
    def buttons(label):
        return (
            page.get_by_role("button", name=label)
            .or_(page.get_by_role("link", name=label))
            .or_(page.get_by_role("menuitem", name=label))
            .or_(page.get_by_text(label))
            .filter(visible=True)
        )
    check_mail_wait_page(page)
    print("首轮等待已结束，正在查找验证码重发入口……", flush=True)
    target = buttons(names)
    if target.count() == 0:
        help_names = exact([
            "我没有收到验证码", "没有收到验证码？", "没有收到验证码?", "没收到验证码？", "未收到验证码？",
            "没有收到邮件？", "没收到电子邮件？", "没有收到电子邮件？",
            "Didn't get a code?", "Didn't receive a code?", "Didn't get an email?",
        ])
        help_button = buttons(help_names)
        print(f"打开重发菜单入口匹配：{help_button.count()}项。", flush=True)
        if help_button.count() >= 1:
            print("正在打开重发验证码菜单……", flush=True)
            help_button.first.click(timeout=8000)
            deadline = time.monotonic() + 5
            while target.count() == 0 and time.monotonic() < deadline:
                check_mail_wait_page(page)
                page.wait_for_timeout(250)
    matches = target.count()
    print(f"重发验证码入口匹配：{matches}项。", flush=True)
    if matches < 1:
        dismiss_otp_help_dialog(page)
        raise VerificationMailUnavailable(f"等待验证码超时，未找到重新发送入口（匹配到{matches}项）；本条未验证，已记录并跳过。")
    resend_item = target.first
    deadline = time.monotonic() + 30
    if not resend_item.is_enabled():
        print("重发入口暂不可用，最多等待30秒，按钮可用后再点击。", flush=True)
    while not resend_item.is_enabled() and time.monotonic() < deadline:
        check_mail_wait_page(page)
        page.wait_for_timeout(250)
    check_mail_wait_page(page)
    if not resend_item.is_enabled():
        dismiss_otp_help_dialog(page)
        raise VerificationMailUnavailable("等待验证码超时，重新发送入口仍不可用；本条未验证，已记录并跳过。")
    # Persist before clicking. Never click the send action more than once in this run.
    progress("code_resend_pending", "首轮等待结束，准备重新发送验证码")
    resend_item.click(timeout=8000)
    page.wait_for_timeout(600)
    dismiss_otp_help_dialog(page)
    progress("code_resent", "已点击重新发送，继续等待新邮件")
    check_mail_wait_page(page)


def wait_for_mail_with_one_resend(page, mailbox, client, since, seen, settings, progress):
    for attempt in range(MAX_MAIL_WAIT_ROUNDS):
        progress("waiting_mail" if attempt == 0 else "waiting_mail_retry",
                 f"等待新邮件验证码（第{attempt + 1}/{MAX_MAIL_WAIT_ROUNDS}轮，最多{settings['mail_wait_seconds']}秒）")
        try:
            return client.wait_for_new_code(
                mailbox, since, seen, timeout_seconds=settings["mail_wait_seconds"],
                interval_seconds=settings["poll_interval_seconds"],
                on_poll=lambda: check_mail_wait_page(page),
            )
        except MailboxWaitTimeout:
            check_mail_wait_page(page)
            if attempt == MAX_MAIL_WAIT_ROUNDS - 1:
                raise VerificationMailUnavailable("已重新发送一次，并完成三轮等待，仍未收到本次验证码；本条未验证，已记录并跳过。") from None
            if attempt == 0:
                resend_verification_code(page, progress)


def registration_submit_button(page):
    if has_name_policy_error(page):
        raise NamePolicyRejected("姓名不符合 Facebook 政策（要求使用日常姓名），需要更换新姓名。")
    from playwright.sync_api import expect
    names = exact(["注册", "註冊", "提交", "Submit", "Sign up", "Create account", "Create new account", "同意并注册", "Agree and sign up"])
    button = page.get_by_role("button", name=names).or_(
        page.locator('button[name="websubmit"], button[type="submit"], input[type="submit"], div[role="button"]:has-text("Submit"), div[role="button"]:has-text("提交")')
    ).filter(visible=True)
    if button.count() != 1:
        raise WorkflowError(SUBMIT_LOOKUP_ERROR)
    expect(button.first).to_be_enabled(timeout=5000)
    return button.first


def submit_registration(page, button=None):
    target = registration_submit_button(page) if button is None else button
    target.click(timeout=8000)


def fill_and_submit_code(page, code):
    dismiss_otp_help_dialog(page)
    single, digits = otp_fields(page)
    if single.count() == 0 and digits.count() != len(code):
        dismiss_otp_help_dialog(page)
        single, digits = otp_fields(page)
    if single.count() >= 1:
        field = single.first
        field.fill(code, timeout=5000)
        if field.input_value() != code:
            raise WorkflowError("验证码未正确填入网页。")
    elif digits.count() == len(code):
        for index, digit in enumerate(code):
            digits.nth(index).fill(digit, timeout=5000)
    else:
        raise ManualRequired("验证码输入控件发生变化，请在页面中人工核对。")
    # Some OTP forms submit automatically after the last digit.
    if verification_complete(page):
        return
    names = exact(["继续", "繼續", "Continue", "确认", "確認", "Confirm", "验证", "驗證", "Verify", "下一步", "Next", "提交", "Submit"])
    button = page.get_by_role("button", name=names).filter(visible=True)
    if button.count() < 1:
        raise ManualRequired("验证码已填写，但没有识别到确认按钮。")
    button.first.click(timeout=8000)


def verification_complete(page):
    from urllib.parse import urlsplit
    message = page.get_by_text(re.compile(
        r"邮箱已验证|邮箱验证成功|電子郵件已確認|电邮已确认|Email (?:address )?(?:confirmed|verified)|"
        r"账号已确认|帳號已確認|Account confirmed", re.I
    )).filter(visible=True)
    if message.count():
        return True
    url = urlsplit(page.url)
    host = (url.hostname or "").casefold()
    if (host == "facebook.com" or host.endswith(".facebook.com")) and url.path in ("/", "/home.php"):
        if any(cookie["name"] == "c_user" for cookie in page.context.cookies()):
            single, digits = otp_fields(page)
            if single.count() == 0 and digits.count() == 0 and not name_fields(page)[0].is_visible():
                return True
    return False


def wait_for_verification(page, timeout_seconds=40):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if is_manual_challenge(page):
            raise ManualRequired("验证码提交后触发真人验证/风控页面，已判定为失败。")
        if verification_complete(page):
            return
        rejection = page.get_by_text(re.compile(
            r"验证码不正确|验证码已过期|驗證碼不正確|Invalid code|Incorrect code|Code expired", re.I
        )).filter(visible=True)
        if rejection.count():
            raise ManualRequired("网页提示验证码不正确或已过期，已判定为失败。")
        page.wait_for_timeout(300)
    raise ManualRequired("已提交验证码，但未观察到明确成功状态，已判定为失败。")


def run_account(page, record, client, settings, progress, *, open_form=open_registration, on_verified=None, excel_path=None, logger=None):
    mailbox = {**record["mailbox"], "id": record["id"]}
    progress("mailbox_probe", "检查邮箱接口")
    previous = client.fetch(mailbox)
    seen = {message.fingerprint for message in previous}
    if logger:
        logger.step("检查邮箱接口")
    progress("open_form", "打开注册表单")
    open_form(page)
    if logger:
        logger.step("打开注册表单")
    check_mail_wait_page(page)
    # One shared limit across initial loading, filling and submitted error recovery.
    refresh_budget = {"used": 0}

    def recover(*, submitted):
        return refresh_rejected_registration(page, progress, submitted=submitted,
                                             refresh_budget=refresh_budget)

    def fill_current_form(*, submitted):
        while True:
            progress("filling_retry" if submitted else "filling",
                     f"刷新后重新填写同一套资料（第 {refresh_budget['used']} 次重填）" if submitted else "填写本套资料")
            old_last = record["profile"].get("姓氏")
            old_first = record["profile"].get("名字")
            fill_form(page, record["profile"], logger=logger)
            if excel_path and (record["profile"].get("姓氏") != old_last or record["profile"].get("名字") != old_first):
                sync_name_to_excel(
                    excel_path,
                    record["mailbox"]["email"],
                    record["profile"]["姓氏"],
                    record["profile"]["名字"],
                    record["profile"].get("性别"),
                    record["profile"].get("出生日期"),
                )
            check_mail_wait_page(page)
            if not registration_form_error(page):
                return "form"
            outcome = recover(submitted=submitted)
            if outcome != "form":
                if not submitted:
                    raise ManualRequired("填写时刷新出现其他账号状态，已暂停供人工核对，没有点击注册。")
                return outcome

    if registration_form_error(page):
        if recover(submitted=False) != "form":
            raise ManualRequired("首次提交前刷新出现其他账号状态，已暂停供人工核对，没有点击注册。")
    fill_current_form(submitted=False)
    # Validate the button before persisting an external action.
    button = registration_submit_button(page)
    since = utc_now() - timedelta(seconds=2)
    # 遇到“注册过程中出现错误。请重试。”时：不重新刷新页面，间隔几秒钟再次点击提交，最多重试 3 次；3 次后直接关闭窗口进入下一条
    max_form_error_retries = 3
    form_error_retries = 0
    submission = 0
    while True:
        if submission:
            button = registration_submit_button(page)
        progress("registration_retry_submit_pending" if submission else "registration_submit_pending",
                 f"准备第 {submission + 1} 次提交注册资料" if submission else "准备提交注册")
        submit_registration(page, button)
        progress("registration_retry_submitted" if submission else "registration_submitted",
                 f"已第 {submission + 1} 次提交注册，核对是否进入邮箱验证码界面" if submission else "注册已提交，等待邮箱验证码界面")
        try:
            outcome = wait_for_otp_screen(page, ignore_error_seconds=2.0 if form_error_retries else 0.5)
        except NamePolicyRejected:
            progress("name_policy_retry", "触发姓名政策限制（要求日常姓名），正在从本地姓名库更换新姓名重试")
            replace_name_in_form(page, record["profile"])
            new_name = f"{record['profile']['姓氏']} {record['profile']['名字']}".strip()
            if logger:
                logger.warn("提交注册", f"触发姓名政策, 自动换名为 {new_name} 重试")
            if excel_path:
                sync_name_to_excel(
                    excel_path,
                    record["mailbox"]["email"],
                    record["profile"]["姓氏"],
                    record["profile"]["名字"],
                    record["profile"].get("性别"),
                    record["profile"].get("出生日期"),
                )
            submission += 1
            page.wait_for_timeout(800)
            continue
        except RegistrationFormRejected:
            form_error_retries += 1
            if form_error_retries > max_form_error_retries:
                if logger:
                    logger.fail("提交注册", f'连续 {max_form_error_retries} 次提示"出现错误", 已终止并记录', is_final=True)
                else:
                    print(f"⚠️ [{record['id']}] 连续 {max_form_error_retries} 次遇到“注册过程中出现错误”，已达到最大重试限制，关闭当前窗口进入下一条账号。", flush=True)
                raise RegistrationFormRejected(f"连续 {max_form_error_retries} 次提示“注册过程中出现错误”，已停止重试并切换下一条。")
            wait_seconds = 3
            if logger:
                logger.warn("提交注册", f'提示"出现错误", {wait_seconds}s后重试 {form_error_retries}/{max_form_error_retries}')
            else:
                print(f"⚠️ [{record['id']}] 提示“注册过程中出现错误。请重试。”，不刷新页面，等待 {wait_seconds} 秒后重新点击提交（第 {form_error_retries}/{max_form_error_retries} 次重试）……", flush=True)
            page.wait_for_timeout(wait_seconds * 1000)
            submission += 1
            continue
        break
    if outcome != "verified":
        code = wait_for_mail_with_one_resend(page, mailbox, client, since, seen, settings, progress)
        if logger:
            logger.step(f"邮件收码 [{code}]")
        else:
            print(f"🔑 [{record['id']}] 邮箱 {record['mailbox']['email']} 已收到验证码：【{code}】", flush=True)
        progress("verification_submit_pending", f"已收到验证码【{code}】，准备填写并确认")
        fill_and_submit_code(page, code)
        progress("verification_submitted", f"验证码【{code}】已提交，核对网站结果")
        wait_for_verification(page)
        if logger:
            logger.step("提交验证码 -> 验证完成", is_final=True)
    else:
        if logger:
            logger.step("验证完成", is_final=True)
    if on_verified is not None:
        on_verified(utc_now())
    progress("verified", "网站已显示验证完成")

def read_completed(path, retry_unsubmitted=False):
    completed = set()
    if not path.exists():
        return completed
    try:
        previous = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            key = item["key"]
            if item.get("state") == "not_submitted_confirmed":
                prior = previous.get(key, {})
                if not is_known_preclick_failure(prior) or item.get("reason") != "button_lookup_failed_before_click":
                    raise ValueError("Unsupported recovery marker")
                completed.discard(key)
            elif item.get("external_action_started") or item.get("state") in EXTERNAL_STATES:
                completed.add(item["key"])
            elif item.get("state") == "failed_attempt_recorded" and not retry_unsubmitted:
                completed.add(item["key"])
            previous[key] = item
    except (OSError, ValueError, KeyError):
        raise WorkflowError("结果记录无法读取，请检查 运行记录/处理记录.jsonl；已停止，避免重复注册。") from None
    return completed


def is_known_preclick_failure(item):
    return (item.get("state") == "needs_manual"
            and item.get("stage") == "registration_submit_pending"
            and item.get("message") == SUBMIT_LOOKUP_ERROR)


def select_third_round_candidates(records, ledger):
    """Resume a known second-round failure once, without deleting submission history."""
    read_completed(ledger)  # Validate the ledger before considering any exception to normal skips.
    if not ledger.exists():
        return []
    history = {}
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            history.setdefault(event["key"], []).append(event)
    forbidden_states = {
        "verified", "needs_manual", "submitted_unverified", "waiting_mail", "waiting_mail_retry",
        "code_resend_pending", "code_resent", "verification_submit_pending", "verification_submitted",
    }
    pre_submit_stages = {"open_form", "filling", "registration_form_refresh", "registration_form_refreshed"}
    known_history_states = EXTERNAL_STATES | pre_submit_stages | {
        "mailbox_probe", "filling_retry", "failed_attempt_recorded", "retry_queued",
        "retry_round_started", "not_submitted_confirmed", "interrupted",
    }
    submit_states = {"registration_submit_pending", "registration_submitted",
                     "registration_retry_submit_pending", "registration_retry_submitted"}

    def eligible_terminal(event):
        if type(event.get("round")) is not int or event["round"] != 2:
            return False
        if event.get("state") == "registration_form_failed":
            return event.get("reason") == "registration_form_error"
        return (event.get("state") == "failed_attempt_recorded"
                and event.get("external_action_started") is False
                and event.get("stage") in pre_submit_stages
                and event.get("reason") in {"registration_form_error", "attempt_failed"})

    selected = []
    for record in records:
        events = history.get(record_key(record["mailbox"]["email"]), [])
        if not events or events[-1].get("id") != record["id"]:
            continue
        if any(("round" in event and (type(event["round"]) is not int or event["round"] < 1))
               or ("external_action_started" in event and type(event["external_action_started"]) is not bool)
               or ("run" in event and (not isinstance(event["run"], str) or not event["run"].strip()))
               or (event.get("state") in submit_states and not isinstance(event.get("run"), str))
               or (event.get("external_action_started") and event.get("state") not in known_history_states)
               for event in events):
            continue
        if any((type(event.get("round")) is int and event["round"] >= 3)
               or event.get("state") in forbidden_states
               or (event.get("state") == "interrupted" and event.get("external_action_started"))
               for event in events):
            continue
        unresolved_submissions = set()
        for event in events:
            attempt = (event.get("run"), event.get("round"))
            if event.get("state") in submit_states:
                unresolved_submissions.add(attempt)
            elif (event.get("state") == "registration_form_failed"
                  and event.get("reason") == "registration_form_error"):
                unresolved_submissions.discard(attempt)
        if unresolved_submissions:
            continue
        latest = events[-1]
        if (latest.get("state") == "retry_queued" and type(latest.get("round")) is int and latest["round"] == 2
                and type(latest.get("next_round")) is int and latest["next_round"] == 3
                and latest.get("reason") in {"registration_form_error", "pre_submission_failure"}):
            latest = events[-2] if len(events) >= 2 else {}
        if eligible_terminal(latest) and latest.get("id") == record["id"]:
            selected.append(record)
    return selected


def recover_preclick_lookup_failures(path):
    if not path.exists():
        return 0
    # Validate the existing ledger first; never repair corrupt or uncertain histories.
    read_completed(path)
    latest = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            latest[item["key"]] = item
    count = 0
    for key, item in latest.items():
        if is_known_preclick_failure(item):
            append_result(path, {
                "run": "preclick-recovery", "id": item["id"], "key": key,
                "state": "not_submitted_confirmed", "external_action_started": False,
                "reason": "button_lookup_failed_before_click", "time": utc_now().isoformat(),
                "message": "旧版在查找提交按钮时停止，未发生点击；保留原记录并恢复此条的执行资格。",
            })
            count += 1
    return count


def append_result(path, item):
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def explain_skipped_records(records, ledger, completed):
    latest = {}
    if ledger.exists():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                latest[item["key"]] = item
    for record in records:
        key = record_key(record["mailbox"]["email"])
        if key not in completed:
            continue
        item = latest.get(key, {})
        state, stage = item.get("state"), item.get("stage")
        if state == "verified":
            reason = "已确认成功"
        elif state == "failed_attempt_recorded":
            reason = "提交前失败；核对原因后，可用仅重试未提交记录的入口"
        elif state == "submitted_unverified":
            reason = "已提交注册但未收到验证码，已记录跳过；不自动重新注册"
        elif state == "registration_form_failed":
            reason = "注册表单明确报错，集中重试后仍未完成；请查看失败记录"
        elif state == "needs_manual" and stage == "waiting_mail":
            reason = "已提交注册，但收码未完成；应继续原验证流程，不能重新注册"
        else:
            reason = "已有提交记录或需人工核对；不自动重新注册"
        print(f"跳过 {record['id']}：{reason}。", flush=True)


def sync_name_to_excel(xlsx_path, email, last_name, first_name, gender=None, birthday=None):
    """Safely update the name, gender, birthday in 批量账号.xlsx if the file is an xlsx."""
    try:
        p = Path(xlsx_path)
        if not p.is_file() or p.suffix.casefold() != ".xlsx":
            return
        from openpyxl import load_workbook
        wb = load_workbook(p)
        try:
            if "账号资料" in wb.sheetnames:
                ws = wb["账号资料"]
                email_target = str(email).strip().casefold()
                for row in ws.iter_rows(min_row=6, max_col=9):
                    if str(row[1].value or "").strip().casefold() == email_target:
                        row[2].value = last_name
                        row[3].value = first_name
                        if birthday:
                            row[4].value = birthday
                        if gender:
                            row[5].value = gender
                        break
                wb.save(p)
        finally:
            wb.close()
    except Exception:
        pass


def save_success_account(path, record, verified_at, ip_info=None):
    """Write credentials only after website verification, to both Excel workbook and text files."""
    xlsx_path = path.with_suffix(".xlsx")
    txt_path = path.with_suffix(".txt")

    # 1. 写入结构化成功表格 (.xlsx)
    try:
        from 成功表格 import save_success_workbook
        save_success_workbook(xlsx_path, record, verified_at)
    except Exception:
        pass

    # 2. 写入成功账号纯文本 (.txt)
    email, password = record["mailbox"]["email"], record["profile"]["密码"]
    if any(character in email + password for character in "\r\n"):
        raise WorkflowError("成功账号资料包含换行，已停止写入，请人工核对。")
    ip_val = (ip_info or {}).get("ip") or "未知"
    country_val = (ip_info or {}).get("country") or (ip_info or {}).get("location") or "未知"
    last_val = record["profile"].get("姓氏") or ""
    first_val = record["profile"].get("名字") or ""
    gender_val = record["profile"].get("性别") or ""
    name_line = f"姓名：{last_val} {first_val}\n性别：{gender_val}\n" if (last_val or first_val) else ""
    temporary = None
    try:
        text = txt_path.read_text(encoding="utf-8-sig") if txt_path.exists() else "成功注册账号\n仅收录网页已确认验证成功的记录。\n\n"
        emails = {line.removeprefix("邮箱：").casefold() for line in text.splitlines() if line.startswith("邮箱：")}
        if email.casefold() in emails:
            return False
        block = (f"记录编号：{record['id']}\n邮箱：{email}\n密码：{password}\n"
                 f"{name_line}"
                 f"使用IP：{ip_val}\n所属国家：{country_val}\n"
                 f"确认时间：{verified_at.astimezone(timezone.utc).isoformat()}\n"
                 "----------------------------------------\n\n")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=txt_path.parent,
                                         prefix=".successful-accounts-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text + ("\n" if text and not text.endswith("\n") else "") + block)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, txt_path)
        temporary = None
        return True
    except (OSError, UnicodeError):
        raise WorkflowError("网站已确认成功，但写入成功账号.txt失败；请核对本机文件和权限。") from None
    finally:
        if temporary is not None and temporary.parent.resolve() == txt_path.parent.resolve():
            temporary.unlink(missing_ok=True)


def export_previous_successes(records, ledger, destination, config_path):
    if not ledger.exists():
        return 0
    read_completed(ledger)
    verified = {}
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if item.get("state") == "verified":
            verified[item["key"]] = item
    count = 0
    modified = config_path.stat().st_mtime
    for record in records:
        event = verified.get(record_key(record["mailbox"]["email"]))
        if event is None:
            continue
        try:
            when = datetime.fromisoformat(event["time"])
        except (ValueError, KeyError, TypeError):
            continue
        # Never guess an old account's password if the configuration changed after verification.
        if when.tzinfo is not None and modified <= when.timestamp():
            count += save_success_account(destination, record, when, ip_info={"ip": event.get("ip", ""), "country": event.get("country", "")})
    return count


def observe_manual_success(page, record, destination, ledger, run_id, *, batch_destination=None, batch_id=None, on_confirmed=None, ip_info=None):
    if page.is_closed():
        return True
    if is_manual_challenge(page) or not verification_complete(page):
        return False
    when = utc_now()
    if batch_destination is not None:
        save_success_account(batch_destination, record, when, ip_info=ip_info)
    save_success_account(destination, record, when, ip_info=ip_info)
    append_result(ledger, {"run": run_id, "id": record["id"], "key": record_key(record["mailbox"]["email"]),
        "state": "verified", "external_action_started": True, "time": utc_now().isoformat(),
        "ip": (ip_info or {}).get("ip", ""), "country": (ip_info or {}).get("country", ""),
        "message": "人工处理后网页已明确显示验证完成。", **({"batch_id": batch_id} if batch_id else {})})
    print(f"{record['id']} 人工验证后已确认成功，资料已整理到成功账号.txt。重新启动时从下一条未处理资料开始。", flush=True)
    if on_confirmed is not None:
        on_confirmed()
    return True


def save_failure_account(path, record, stage, message, manual=False, ip_info=None):
    ip_val = (ip_info or {}).get("ip") or "未知"
    country_val = (ip_info or {}).get("country") or (ip_info or {}).get("location") or "未知"
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"记录编号：{record['id']}\n邮箱：{record['mailbox']['email']}\n"
                         f"使用IP：{ip_val}\n所属国家：{country_val}\n"
                         f"状态：{'注册失败（触发真人验证/风控）' if manual else '本次未完成'}\n阶段：{stage}\n原因：{message}\n"
                         f"时间：{utc_now().isoformat()}\n----------------------------------------\n\n")
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except OSError:
        print("失败账号.txt 写入失败；阶段记录仍保留在 运行记录/处理记录.jsonl。", flush=True)
        return False


def keep_browser_pages_open(browser, watchers=None):
    from playwright.sync_api import Error as PlaywrightError
    watchers = list(watchers or [])
    print("待人工处理的页面保持打开。请先手动完成验证；重新启动任务时会跳过该条，从下一套开始。", flush=True)
    while browser.is_connected():
        for watcher in list(watchers):
            try:
                if watcher():
                    watchers.remove(watcher)
            except PlaywrightError:
                watchers.remove(watcher)
            except WorkflowError as failure:
                print(str(failure), flush=True)
                watchers.remove(watcher)
        pages = [page for context in browser.contexts for page in context.pages if not page.is_closed()]
        if not pages:
            return
        try:
            pages[0].wait_for_timeout(500)
        except PlaywrightError:
            if not browser.is_connected():
                return


def _find_node_executable():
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
    raise WorkflowError("未检测到 Node.js 运行环境，无法自动新建 @162i.com 邮箱。")


def auto_replenish_mailboxes(data_path, count=5):
    """Automatically create `count` new @162i.com mailboxes on 8010, generate adult 20-30yo English profiles & <=10 char passwords, append to 批量账号.xlsx, and return new records."""
    xlsx_path = Path(data_path)
    if xlsx_path.suffix.casefold() != ".xlsx":
        xlsx_path = ROOT / "批量账号.xlsx"
    count = max(1, min(100, int(count)))

    book = 资料导入.load_book(xlsx_path)
    existing_emails = set()
    used_ids = set()
    max_data_row = 5
    try:
        sheet = book["账号资料"]
        for r in range(6, sheet.max_row + 1):
            vals = [资料导入.cell_value(sheet.cell(r, c).value) for c in range(1, 10)]
            if all(v is None or str(v) == "" for v in vals):
                continue
            max_data_row = r
            if vals[0] is not None and str(vals[0]).strip():
                used_ids.add(str(vals[0]).strip())
            if vals[1] is not None and str(vals[1]).strip():
                existing_emails.add(str(vals[1]).strip().casefold())
    finally:
        book.close()

    node_bin = _find_node_executable()
    bridge_script = PROGRAM_DIR / "自建邮箱桥接.mjs"
    last_err = None
    created_items = []
    for attempt in range(3):
        try:
            proc = subprocess.run(
                [
                    node_bin,
                    str(bridge_script),
                    "create_random",
                    json.dumps(
                        {
                            "count": count,
                            "name": "Facebook自动续建邮箱",
                            "excludeEmails": list(existing_emails),
                        },
                        ensure_ascii=False,
                    ),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
            stdout = (proc.stdout or "").strip()
            if not stdout:
                raise RuntimeError((proc.stderr or "").strip() or "8010 接口无响应")
            payload = json.loads(stdout.splitlines()[-1])
            if not payload.get("ok"):
                raise RuntimeError(payload.get("error") or "8010 创建邮箱失败")
            created_items = payload.get("created") or []
            if created_items:
                break
            failed_list = payload.get("failed") or []
            raise RuntimeError(failed_list[0].get("error") if failed_list else "未成功创建新邮箱")
        except Exception as err:
            last_err = err
            if attempt < 2:
                print(f"自动新建邮箱连接重试中（{err}）……", flush=True)
                time.sleep(3)
    if not created_items:
        raise WorkflowError(f"自动新建 @162i.com 邮箱失败：{last_err}")

    book = 资料导入.load_book(xlsx_path)
    new_records = []
    next_id_num = 1
    try:
        sheet = book["账号资料"]
        style_row = 6
        cur_row = max(max_data_row + 1, 6)
        for item in created_items:
            em = str(item.get("email", "")).strip()
            if not em or em.casefold() in existing_emails:
                continue
            while str(next_id_num) in used_ids:
                next_id_num += 1
            row_id = str(next_id_num)
            used_ids.add(row_id)
            existing_emails.add(em.casefold())

            eng = 本地姓名库.get_random_local_profile()
            mail_pwd = str(item.get("password") or default_mailbox_password())
            row_vals = [
                row_id,
                em,
                eng["姓氏"],
                eng["名字"],
                eng["出生日期"],
                eng["性别"],
                eng["密码"],
                "162i",
                mail_pwd,
            ]
            if cur_row > sheet.max_row:
                sheet.row_dimensions[cur_row].height = sheet.row_dimensions[style_row].height
                for c in range(1, 10):
                    src_c = sheet.cell(style_row, c)
                    dst_c = sheet.cell(cur_row, c)
                    if src_c.has_style:
                        dst_c.font = copy(src_c.font)
                        dst_c.fill = copy(src_c.fill)
                        dst_c.border = copy(src_c.border)
                        dst_c.alignment = copy(src_c.alignment)
                        dst_c.number_format = src_c.number_format
            for c, val in enumerate(row_vals, 1):
                cell = sheet.cell(cur_row, c)
                if c == 5:
                    cell.value = date.fromisoformat(val)
                    cell.number_format = "yyyy-mm-dd"
                else:
                    cell.value = val
                    cell.number_format = "@"
            cur_row += 1

            new_records.append({
                "id": row_id,
                "profile": {
                    "姓氏": eng["姓氏"],
                    "名字": eng["名字"],
                    "出生日期": eng["出生日期"],
                    "性别": eng["性别"],
                    "手机号或邮箱": em,
                    "密码": eng["密码"],
                },
                "mailbox": {
                    "email": em,
                    "clientId": "162i",
                    "refreshToken": mail_pwd,
                },
            })

        logs_dir = ROOT / "运行记录"
        logs_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".自动续建账号-", suffix=".xlsx", dir=logs_dir, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        book.save(tmp_path)
        os.replace(tmp_path, xlsx_path)
    finally:
        book.close()

    print(
        f"✅ 已自动新建 {len(new_records)} 个 @162i.com 邮箱并分配本地多地区资料（中文/台湾/日本/韩国/美国姓名、20-30岁生日、性别、随机密码），已追加写入 {xlsx_path.name}。",
        flush=True,
    )
    return new_records


def main():
    parser = argparse.ArgumentParser(description="按资料条数顺序执行注册及邮箱验证码流程。")
    parser.add_argument("--data", type=Path, default=ROOT / "配置资料" / "批量资料.json")
    parser.add_argument("--check", action="store_true", help="仅校验数据，不访问网页或邮箱接口")
    parser.add_argument("--auto-replenish", dest="auto_replenish", action="store_true", default=True, help="邮箱用完后自动新建 @162i.com 邮箱并生成英文资料继续循环注册（默认开启）")
    parser.add_argument("--no-auto-replenish", dest="auto_replenish", action="store_false", help="关闭邮箱用完后自动新建循环")
    parser.add_argument("--replenish-count", type=int, default=5, help="每次邮箱用完后自动新建的邮箱数量（默认 5 个）")
    retry_mode = parser.add_mutually_exclusive_group()
    retry_mode.add_argument("--retry-unsubmitted", action="store_true", help="仅允许重试明确发生在提交前的失败记录；不重试人工验证或已提交记录")
    retry_mode.add_argument("--retry-round-three", action="store_true", help="仅补跑历史第二轮明确失败且从未进入第三轮的合适记录")
    args = parser.parse_args()
    if not args.data.exists():
        raise WorkflowError("找不到数据文件。请填写 配置资料/批量资料.json 或批量账号.xlsx，并使用对应启动入口。")
    try:
        records, settings = load_batch(args.data)
    except WorkflowError as err:
        if not args.check and args.auto_replenish and "至少需要一套完整资料" in str(err):
            print(f"当前表格为空，正在自动新建 {args.replenish_count} 个 @162i.com 邮箱及英文资料……", flush=True)
            auto_replenish_mailboxes(args.data, count=args.replenish_count)
            records, settings = load_batch(args.data)
        else:
            raise
    try:
        load_input_pacing()
    except RuntimeError as failure:
        raise WorkflowError(str(failure)) from None
    print(f"连贯脚本版本：{VERSION}；有效资料：{len(records)} 套。", flush=True)
    if args.check:
        print("校验通过；没有访问网站或收码接口。")
        return 0
    with batch_run_guard(ROOT / "运行记录"):
        return execute_batch(records, settings, args)


@contextmanager
def batch_run_guard(directory):
    """Hold one process lock through history selection and all external actions."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".注册任务.lock").open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise WorkflowError("已有注册任务正在运行或等待人工处理，请结束当前任务后再启动补跑。") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def execute_batch(records, settings, args):
    def report_statistics():
        try:
            statistics_keys = [record_key(record['mailbox']['email']) for record in records]
            destination, counts = update_statistics(ROOT, statistics_keys, args.data.name)
            status = ('全部处理完' if counts['success'] + counts['failed'] == counts['total'] else
                      '已使用完，待确认' if counts['unused'] == 0 else '未全部处理完')
            print(f"整批统计：总邮箱{counts['total']}，已使用{counts['used']}，已提交注册{counts['submitted']}，确认成功{counts['success']}，{status}。见 {destination.name}。", flush=True)
        except StatisticsError as failure:
            print(f'统计表未更新：{failure}', flush=True)
        except Exception as failure:
            print(f'统计表未更新（{type(failure).__name__}）；账号处理记录仍保留，可用06入口重新生成。', flush=True)

    try:
        return _execute_batch(records, settings, args, on_statistics=report_statistics)
    finally:
        report_statistics()


def _execute_batch(records, settings, args, *, on_statistics=None):
    results = ROOT / "运行记录" / "处理记录.jsonl"
    results.parent.mkdir(parents=True, exist_ok=True)
    successful_accounts = ROOT / "成功账号.txt"
    failed_accounts = ROOT / "失败账号.txt"
    can_auto_replenish = bool(getattr(args, "auto_replenish", True)) and not args.retry_unsubmitted and not args.retry_round_three
    replenish_count = max(1, min(100, int(getattr(args, "replenish_count", 5))))

    recovered = 0 if args.retry_round_three else recover_preclick_lookup_failures(results)
    if recovered:
        print(f"已恢复明确未发生点击的旧版记录：{recovered} 套。", flush=True)
    completed = read_completed(results, retry_unsubmitted=args.retry_unsubmitted)
    exported = 0 if args.retry_round_three else export_previous_successes(records, results, successful_accounts, args.data)
    if exported:
        print(f"已整理历史确认成功的账号：{exported} 套，见成功账号.txt。", flush=True)
    if args.retry_round_three:
        queue = select_third_round_candidates(records, results)
        print(f"补跑第三遍：筛选到 {len(queue)} 套第二遍仍明确失败、尚未进入第三遍的合适资料。", flush=True)
    else:
        queue = [record for record in records if record_key(record["mailbox"]["email"]) not in completed]
    if args.retry_round_three:
        print(f"排除不符合补跑条件：{len(records)-len(queue)} 套；第三遍执行：{len(queue)} 套。", flush=True)
    else:
        print(f"跳过已有处理记录：{len(records)-len(queue)} 套；本次执行：{len(queue)} 套。", flush=True)
    if not args.retry_round_three:
        explain_skipped_records(records, results, completed)
    if not queue:
        if can_auto_replenish:
            print(f"🔄 当前表格中的邮箱已全部使用完毕，正在自动连接 8010 后台新建 {replenish_count} 个 @162i.com 邮箱并生成英文资料继续注册……", flush=True)
            new_records = auto_replenish_mailboxes(args.data, count=replenish_count)
            records.extend(new_records)
            queue.extend(new_records)
        else:
            if args.retry_round_three:
                print("没有可补跑的第二遍失败项。成功、人工验证、待收码、结果不明及已进入第三遍的账号不会重新注册。", flush=True)
            else:
                print("当前资料均已有记录。请查看失败账号.txt；仅未提交的普通失败项可使用 03-重试未提交项.bat 显式重试。", flush=True)
            return 0
    history_keys = set()
    if results.exists():
        for line in results.read_text(encoding="utf-8").splitlines():
            if line.strip():
                history_keys.add(json.loads(line)["key"])
    try:
        batch_paths = BatchRecordStore(ROOT).prepare(
            [record_key(record["mailbox"]["email"]) for record in queue], args.data.name,
            historical_keys=history_keys,
        )
    except BatchRecordError as failure:
        raise WorkflowError(str(failure)) from None
    for directory in sorted({paths.directory for paths in batch_paths.values()}):
        print(f"本批次独立结果目录：{directory}", flush=True)
    prepare_playwright()
    from playwright.sync_api import sync_playwright
    client = MailboxClient(settings["request_timeout_seconds"], settings["api_headers"])
    run_id = uuid.uuid4().hex[:12]
    failures = set()
    round_number = 3 if args.retry_round_three else 1
    round_start = 0
    round_end = len(queue)
    deferred = []
    proxy_pool = 代理转发.load_proxy_pool_config()
    if proxy_pool.get("enabled"):
        candidates = [n for n in proxy_pool["nodes"] if n["status"] != "dead"]
        if not candidates:
            raise WorkflowError("代理池没有可用节点，已停止；不会自动直连。")
        print(f"已启用 SOCKS5 代理池：{len(candidates)} 个候选节点，未检测节点也可取用。", flush=True)
    proxy_sessions = {}
    proxy_retry_counts = {}

    def network_for_proxy(selected):
        identifier = selected["id"] if selected else "_direct"
        if identifier not in proxy_sessions:
            forwarder = None
            try:
                cfg = selected or {**代理转发.DEFAULT_PROXY_CONFIG, "enabled": False}
                if selected:
                    forwarder = 代理转发.LocalSocks5Forwarder(cfg).start()
                manager = 代理转发.NetworkStateManager(proxy_cfg=cfg, forwarder=forwarder)
                proxy_sessions[identifier] = (forwarder, manager)
            except BaseException:
                if forwarder is not None:
                    forwarder.stop()
                raise
        return proxy_sessions[identifier]

    def reject_proxy(identifier, account_key):
        代理转发.mark_proxy_health(identifier, False)
        session = proxy_sessions.pop(identifier, None)
        if session and session[0] is not None:
            session[0].stop()
        retries = proxy_retry_counts.get(account_key, 0)
        if retries >= 3:
            return False
        proxy_retry_counts[account_key] = retries + 1
        return True

    with sync_playwright() as p:
        print("正在连接发布项目的 Apostate 指纹浏览器……", flush=True)
        try:
            browser = 便携运行.launch_fingerprint_browser(p, headless=False)
        except RuntimeError as failure:
            raise WorkflowError(str(failure)) from None
        print("已选择 Apostate；每个账号使用独立持久化环境，不使用本地无痕模式。", flush=True)

        def open_fresh_window(account_id, account_key):
            """Verify network state, then open the account's persistent Apostate environment."""
            task_tag = f"{run_id}:{account_id or 'unknown'}"
            while True:
                selected = 代理转发.select_pool_proxy()
                identifier = selected["id"] if selected else None
                try:
                    proxy_forwarder, net_manager = network_for_proxy(selected)
                    t0 = time.monotonic()
                    prev_ip = net_manager.last_ip
                    ip_info = net_manager.refresh_and_verify(
                        task_id=task_tag, call_refresh=False, timeout=14.0, is_manual=False,
                        max_retries=1 if selected else None,
                    )
                    if selected:
                        代理转发.mark_proxy_health(identifier, True)
                        ip_info = {**ip_info, "proxy_id": identifier}
                    duration_ms = int((time.monotonic() - t0) * 1000)
                    country_str = ip_info.get("country") or ip_info.get("location") or "未知"
                    if proxy_forwarder is not None:
                        log_net_switch(ip_info["ip"], country_str, duration_ms=duration_ms,
                                       is_switch=bool(prev_ip and prev_ip != ip_info.get("ip")) or not prev_ip)
                    break
                except 代理转发.ProxyNetworkError:
                    if not identifier:
                        raise
                    if not reject_proxy(identifier, account_key):
                        raise 代理转发.ProxyConfigError("代理切换已达到最多 3 次重试，已停止当前任务。") from None
                    print(f"代理连接失败，已标记失效；正在切换重试 {proxy_retry_counts[account_key]}/3。", flush=True)
            for attempt in range(2):
                new_context = None
                try:
                    ctx_kwargs = {"account_key": account_key}
                    if proxy_forwarder is not None:
                        ctx_kwargs["proxy"] = proxy_forwarder.playwright_proxy
                    new_context = browser.new_context(**ctx_kwargs)
                    new_page = new_context.pages[0] if new_context.pages else new_context.new_page()
                    便携运行.ensure_fingerprint_context(browser, new_context, new_page)
                    new_page.set_default_timeout(10000)
                    return new_context, new_page, ip_info
                except Exception as launch_err:
                    if new_context is not None:
                        try:
                            new_context.close()
                        except Exception:
                            pass
                    if attempt == 1:
                        raise WorkflowError(f"Apostate 账号环境创建失败：{launch_err}") from None
                    print("打开 Apostate 账号环境失败，正在重试一次……", flush=True)
                    time.sleep(1)
            raise WorkflowError("无法打开 Apostate 账号环境。")
        retained_contexts = []
        manual_watchers = []
        consecutive_net_failures = 0
        try:
            index = 0
            while index < len(queue):
                number = index + 1
                record = queue[index]
                index += 1
                context = None
                page = None
                current_ip_info = {"ip": "未知", "country": "未知", "location": ""}
                ip_label = "未知 / 未知"
                state = "not_started"
                external_started = False
                key = record_key(record["mailbox"]["email"])
                current_batch = batch_paths[key]

                def record_success(when):
                    report_visual("saving_results")
                    save_success_account(current_batch.success, record, when, ip_info=current_ip_info)
                    save_success_account(successful_accounts, record, when, ip_info=current_ip_info)

                def progress(next_state, description):
                    nonlocal state, external_started
                    state = next_state
                    if next_state in EXTERNAL_STATES:
                        external_started = True
                    append_result(results, {
                        "run": run_id, "id": record["id"], "key": key, "state": state,
                        "external_action_started": external_started, "time": utc_now().isoformat(),
                        "round": round_number,
                        "ip": current_ip_info.get("ip", ""),
                        "country": current_ip_info.get("country") or current_ip_info.get("location", ""),
                        "batch_id": current_batch.batch_id,
                    })
                    report_visual(next_state)

                attempt_id = uuid.uuid4().hex

                def report_visual(stage, outcome="running"):
                    print("[REGISTRATION_PROGRESS]" + json.dumps({
                        "attempt": attempt_id, "stage": stage, "state": outcome,
                    }), flush=True)

                stop = False
                keep_current = False
                net_retry_same_record = False
                logger = None
                visual_outcome = "failed"
                visual_stage = "attempt_failed"
                try:
                    report_visual("allocating_environment")
                    context, page, current_ip_info = open_fresh_window(record["id"], record["mailbox"]["email"])
                    report_visual("environment_ready")
                    country_str = current_ip_info.get("country") or current_ip_info.get("location") or "未知"
                    ip_label = f"{current_ip_info.get('ip') or '未知'} ({country_str})"

                    # 本地姓名库分配（取消根据出口 IP 动态生成姓名，优先使用表格已有姓名，缺失时从本地姓名库随机分配）
                    curr_last = str(record["profile"].get("姓氏") or "").strip()
                    curr_first = str(record["profile"].get("名字") or "").strip()
                    curr_gender = str(record["profile"].get("性别") or "").strip()

                    if not curr_last or not curr_first:
                        local_prof = 本地姓名库.get_random_local_profile(gender=curr_gender or None)
                        record["profile"]["姓氏"] = local_prof["姓氏"]
                        record["profile"]["名字"] = local_prof["名字"]
                        if not curr_gender:
                            record["profile"]["性别"] = local_prof["性别"]
                        if not record["profile"].get("出生日期"):
                            record["profile"]["出生日期"] = local_prof["出生日期"]

                    full_name = f"{record['profile']['姓氏']} {record['profile']['名字']}".strip()
                    logger = AccountStepLogger(
                        account_id=record["id"],
                        round_number=round_number,
                        max_rounds=MAX_ACCOUNT_ROUNDS,
                        ip=current_ip_info.get("ip"),
                        country=country_str,
                        name=full_name,
                    )
                    logger.log_init()

                    run_account(page, record, client, settings, progress,
                                on_verified=record_success,
                                excel_path=args.data,
                                logger=logger)
                    consecutive_net_failures = 0
                    failures.discard(key)
                    sync_name_to_excel(args.data, record["mailbox"]["email"], record["profile"]["姓氏"], record["profile"]["名字"], record["profile"].get("性别"), record["profile"].get("出生日期"))
                    logger.finish(success=True)
                    visual_outcome = "success"
                except KeyboardInterrupt:
                    visual_stage = "interrupted"
                    append_result(results, {"run": run_id, "id": record["id"], "key": key,
                        "state": "interrupted", "external_action_started": external_started, "time": utc_now().isoformat(),
                        "ip": current_ip_info.get("ip", ""),
                        "country": current_ip_info.get("country") or current_ip_info.get("location", ""),
                        "batch_id": current_batch.batch_id})
                    raise
                except (代理转发.ProxyNetworkError, BrowserNetworkError) as net_err:
                    visual_stage = "network_failure_detected"
                    report_visual(visual_stage, "failed")
                    if not external_started:
                        consecutive_net_failures += 1
                        safe_net_msg = 代理转发.sanitize_sensitive_text(str(net_err))
                        can_retry_net = bool(getattr(net_err, "retryable", True)) and consecutive_net_failures < MAX_CONSECUTIVE_NETWORK_FAILURES
                        # Only pre-submission network failures may restart on another proxy.
                        if current_ip_info.get("proxy_id"):
                            can_retry_net = reject_proxy(current_ip_info["proxy_id"], record["mailbox"]["email"])
                        append_result(results, {
                            "run": run_id, "id": record["id"], "key": key,
                            "state": "network_failure_detected",
                            "stage": state, "external_action_started": False,
                            "message": safe_net_msg, "time": utc_now().isoformat(),
                            "round": round_number,
                            "ip": current_ip_info.get("ip", ""),
                            "country": current_ip_info.get("country") or current_ip_info.get("location", ""),
                            "reason": getattr(net_err, "error_code", "network_error"),
                            "retry_count": consecutive_net_failures,
                            "batch_id": current_batch.batch_id,
                        })
                        if not can_retry_net:
                            failures.add(key)
                            if logger:
                                logger.fail("网络连接", f"连续异常达终止条件: {safe_net_msg}", is_final=True)
                                logger.finish(success=False)
                            stop = True
                        else:
                            backoff_sec = min(16, 2 ** consecutive_net_failures)
                            if logger:
                                logger.warn("网络异常", f"{safe_net_msg}, 退避 {backoff_sec}s 后重试")
                            index -= 1
                            net_retry_same_record = True
                            time.sleep(backoff_sec)
                    else:
                        if current_ip_info.get("proxy_id"):
                            代理转发.mark_proxy_health(current_ip_info["proxy_id"], False)
                        # Network dropped AFTER registration was already submitted on the website.
                        failures.add(key)
                        safe = 代理转发.sanitize_sensitive_text(str(net_err))
                        append_result(results, {
                            "run": run_id, "id": record["id"], "key": key,
                            "state": "needs_manual",
                            "stage": state, "external_action_started": True,
                            "message": safe, "time": utc_now().isoformat(), "round": round_number,
                            "ip": current_ip_info.get("ip", ""),
                            "country": current_ip_info.get("country") or current_ip_info.get("location", ""),
                            "reason": getattr(net_err, "error_code", "network_error_after_submit"),
                            "batch_id": current_batch.batch_id,
                        })
                        if logger and not logger.finished:
                            logger.fail("提交后网络中断", safe, is_final=True)
                            logger.finish(success=False)
                        save_failure_account(current_batch.failure, record, f"第{round_number}轮/{state}", safe, manual=False, ip_info=current_ip_info)
                        save_failure_account(failed_accounts, record, state, safe, manual=False, ip_info=current_ip_info)
                except Exception as failure:
                    consecutive_net_failures = 0
                    failures.add(key)
                    # fill_form's plain RuntimeErrors contain sanitized stage descriptions.
                    safe = str(failure) if isinstance(failure, (WorkflowError, MailboxError)) or type(failure) is RuntimeError else f"步骤失败（{type(failure).__name__}）。"
                    safe = 代理转发.sanitize_sensitive_text(safe)
                    manual = isinstance(failure, ManualRequired)
                    mail_unavailable = isinstance(failure, VerificationMailUnavailable)
                    form_rejected = isinstance(failure, RegistrationFormRejected)
                    api_limited = isinstance(failure, MailboxError) and "HTTP 429" in safe
                    retryable = not mail_unavailable and (form_rejected or not external_started)
                    final_state = ("submitted_unverified" if mail_unavailable else
                                   "registration_form_failed" if form_rejected and external_started else
                                   "needs_manual" if external_started else "failed_attempt_recorded")
                    visual_stage = final_state
                    report_visual(visual_stage, "failed")
                    append_result(results, {"run": run_id, "id": record["id"], "key": key,
                        "state": final_state,
                        "stage": state, "external_action_started": external_started,
                        "message": safe, "time": utc_now().isoformat(), "round": round_number,
                        "ip": current_ip_info.get("ip", ""),
                        "country": current_ip_info.get("country") or current_ip_info.get("location", ""),
                        "reason": "registration_form_error" if form_rejected else "attempt_failed",
                        "batch_id": current_batch.batch_id})
                    if logger and not logger.finished:
                        stage_label = "提交验证码" if "验证码" in state else ("提交注册" if "submit" in state or "form" in state else state)
                        logger.fail(stage_label, f"{safe} (已终止并记录)", is_final=True)
                        logger.finish(success=False)
                    batch_saved = save_failure_account(current_batch.failure, record, f"第{round_number}轮/{state}", safe, manual=manual, ip_info=current_ip_info)
                    save_failure_account(failed_accounts, record, state, safe, manual=manual, ip_info=current_ip_info)
                    if not batch_saved:
                        print("本批次失败文档写入失败（阶段记录已保存到 处理记录.jsonl），继续下一条。", flush=True)
                    if round_number < MAX_ACCOUNT_ROUNDS and retryable:
                        deferred.append(record)
                        append_result(results, {"run": run_id, "id": record["id"], "key": key,
                            "state": "retry_queued", "stage": state, "round": round_number,
                            "next_round": round_number + 1,
                            "reason": "registration_form_error" if form_rejected else "pre_submission_failure",
                            "external_action_started": external_started, "time": utc_now().isoformat(),
                            "batch_id": current_batch.batch_id})
                    if api_limited:
                        print(f"邮箱接口限流冷却 {MAIL_API_COOLDOWN_SECONDS} 秒……", flush=True)
                        time.sleep(MAIL_API_COOLDOWN_SECONDS)
                finally:
                    report_visual("closing_environment" if visual_outcome == "success" else visual_stage,
                                  "running" if visual_outcome == "success" else "failed")
                    if context is not None:
                        if keep_current:
                            retained_contexts.append(context)
                        else:
                            try:
                                context.close()
                            except Exception:
                                if visual_outcome == "success":
                                    visual_stage = "cleanup_failed"
                                visual_outcome = "failed"
                    report_visual("completed" if visual_outcome == "success" else visual_stage,
                                  visual_outcome)
                if stop:
                    break
                if net_retry_same_record:
                    continue
                if number == round_end and deferred and round_number < MAX_ACCOUNT_ROUNDS:
                    print(f"第{round_number}轮已全部完成，开始第{round_number+1}轮集中重试，共{len(deferred)}条，最多{MAX_ACCOUNT_ROUNDS}轮。", flush=True)
                    queue.extend(deferred)
                    round_start = round_end
                    round_end = len(queue)
                    round_number += 1
                    deferred = []
                if number == len(queue) and can_auto_replenish:
                    if on_statistics is not None:
                        on_statistics()
                    print(f"🔄 本批邮箱已全部处理完毕，正在自动连接 8010 后台新建 {replenish_count} 个 @162i.com 邮箱并生成英文资料，继续循环注册……", flush=True)
                    history_keys.update(record_key(r["mailbox"]["email"]) for r in queue)
                    new_records = auto_replenish_mailboxes(args.data, count=replenish_count)
                    new_keys = [record_key(r["mailbox"]["email"]) for r in new_records]
                    new_paths = BatchRecordStore(ROOT).prepare(new_keys, args.data.name, historical_keys=history_keys)
                    batch_paths.update(new_paths)
                    records.extend(new_records)
                    queue.extend(new_records)
                    round_number = 1
                    round_start = number
                    round_end = len(queue)
                    deferred = []
                if number < len(queue):
                    time.sleep(settings["between_accounts_seconds"])
            if retained_contexts:
                print("确认成功的账号见成功账号.txt；阶段记录见 运行记录/处理记录.jsonl。", flush=True)
                if on_statistics is not None:
                    on_statistics()
                keep_browser_pages_open(browser, manual_watchers)
        finally:
            for forwarder, _ in proxy_sessions.values():
                if forwarder is not None:
                    try:
                        forwarder.stop()
                    except Exception:
                        pass
            try:
                browser.close()
            except Exception:
                pass
    print(f"本次队列已处理完毕。最终未完成：{len(failures)} 套。结果见 运行记录/处理记录.jsonl。")
    return 1 if failures else 0


def handle_console_break(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    if os.name == 'nt' and hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, handle_console_break)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已停止；已有提交记录已保留。")
        sys.exit(130)
    except WorkflowError as failure:
        print(f"无法开始：{failure}", file=sys.stderr)
        sys.exit(1)
    except Exception as failure:
        print(f"无法开始：工具启动或文件操作失败（{type(failure).__name__}）。", file=sys.stderr)
        sys.exit(1)
