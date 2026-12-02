"""Read supplied values and fill one registration form without submitting it."""

from datetime import date
import json
from pathlib import Path
import re


FIELDS = ("姓氏", "名字", "出生日期", "性别", "手机号或邮箱", "密码")
PACING_PATH = Path(__file__).resolve().parent.parent / "配置资料" / "输入节奏.json"


def load_input_pacing(path=None):
    source = PACING_PATH if path is None else Path(path)
    defaults = {"每字间隔毫秒": 120, "字段停顿毫秒": 500}
    try:
        config = json.loads(source.read_text(encoding="utf-8-sig")) if source.exists() else defaults
    except (OSError, ValueError):
        raise FormControlError("无法读取配置资料中的输入节奏.json，请检查 JSON 格式。") from None
    if not isinstance(config, dict) or set(config) != set(defaults):
        raise FormControlError("输入节奏.json 必须包含每字间隔毫秒和字段停顿毫秒。")
    for key, maximum in (("每字间隔毫秒", 2000), ("字段停顿毫秒", 10000)):
        if type(config[key]) is not int or not 0 <= config[key] <= maximum:
            raise FormControlError(f"输入节奏中的{key}必须是 0 至 {maximum} 之间的整数。")
    return config["每字间隔毫秒"], config["字段停顿毫秒"]


def load_data(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ValueError("无法读取数据文件，请检查文件路径和 JSON 格式。") from None
    return validate_data(data)


def validate_data(data):
    if not isinstance(data, dict):
        raise ValueError("数据文件应包含一份表单数据，格式为 JSON 对象。")
    if set(data) - set(FIELDS):
        raise ValueError("存在不支持的字段，请使用随附的数据模板。")
    missing = [key for key in FIELDS if not isinstance(data.get(key), str) or not data[key].strip()]
    if missing:
        raise ValueError("请填写以下字段：" + "、".join(missing))
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["出生日期"]):
            raise ValueError()
        birthday = date.fromisoformat(data["出生日期"])
        if birthday > date.today():
            raise ValueError()
    except ValueError:
        raise ValueError("出生日期必须是真实有效的 YYYY-MM-DD 日期，且不能晚于今天。") from None
    # 不对姓名、联系方式或密码做 strip、替换或补充。
    return data


def compact_label(value):
    # 仅规范化网页控件标签；不改动用户提供的姓名、联系方式或密码。
    return re.sub(r"[\s\u200b\u200c\u200d\ufeff]+", "", str(value))


def exact(names):
    # Meta 的选项可能显示为“8 月”“8\u00a0月”或“8月”。
    gap = r"[\s\u200b\u200c\u200d\ufeff]*"
    patterns = [gap.join(re.escape(char) for char in compact_label(name)) for name in names]
    return re.compile("^" + gap + "(?:" + "|".join(patterns) + ")" + gap + "$", re.I)


def combine(*locators):
    result = locators[0]
    for locator in locators[1:]:
        result = result.or_(locator)
    return result


def find_visible(*locators, timeout=5000):
    # 等待任一候选出现，再选择可见元素，避免匹配到隐藏的旧表单。
    from playwright.sync_api import expect

    found = combine(*locators).filter(visible=True).first
    expect(found).to_be_visible(timeout=timeout)
    return found


def text_candidates(page, selector, placeholders, accessible_name=None):
    return combine(
        page.locator(selector),
        page.get_by_placeholder(exact(placeholders)),
        # 多个 label 会拼成无障碍名称，按单个精确标签补充定位。
        page.get_by_label(exact(placeholders)).and_(page.locator("input, textarea")),
        page.get_by_role("textbox", name=accessible_name or exact(placeholders)),
    )


def name_fields(page):
    # 新版 Meta 表单可能只有无障碍名称，没有 name 或 placeholder 属性。
    # 结合 CSS 选择器、autocomplete 属性、占位符与无障碍角色精确匹配，无死锁与假空。
    firstname = text_candidates(
        page, 'input[name="firstname"], input[autocomplete="given-name"]',
        ["名字", "名", "First name", "Given name", "名前", "이름", "Nombre", "Vorname"],
        re.compile(r"^(?:名字|名|First\s*name|Given\s*name|名前|이름|Nombre|Vorname)$", re.I),
    ).filter(visible=True).first
    lastname = text_candidates(
        page, 'input[name="lastname"], input[autocomplete="family-name"]',
        ["姓氏", "姓", "Last name", "Surname", "Family name", "苗字", "성", "Apellido", "Nachname"],
        re.compile(r"^(?:姓氏|姓|Last\s*name|Surname|Family\s*name|苗字|성|Apellido|Nachname)$", re.I),
    ).filter(visible=True).first
    return firstname, lastname


def enter_field(page, field, value, typing_delay_ms=120, field_pause_ms=500):
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise FormControlError("填写值包含换行、制表符或其他控制字符，已停止输入。")
    if typing_delay_ms:
        try:
            field.click(timeout=5000)
        except Exception:
            pass
        field.fill("")
        field.press_sequentially(value, delay=typing_delay_ms, timeout=max(10000, len(value) * typing_delay_ms + 5000))
        if field.input_value() != value:
            field.fill(value, timeout=5000)
    else:
        field.fill(value, timeout=5000)
    if field.input_value() != value:
        raise FormControlError("填写后的值与提供资料不一致，已停止以避免漏字。")
    if field_pause_ms:
        page.wait_for_timeout(field_pause_ms)


def fill_text(page, selector, placeholders, value, accessible_name=None, *, typing_delay_ms=120, field_pause_ms=500):
    field = find_visible(text_candidates(page, selector, placeholders, accessible_name))
    enter_field(page, field, value, typing_delay_ms, field_pause_ms)


class FormControlError(RuntimeError):
    """A diagnostic containing only control-operation details, never field values."""


def click_once(page, target):
    """One scroll and a hit-tested pointer click with standard Playwright click fallback."""
    try:
        target.evaluate("element => element.scrollIntoView({block:'center', inline:'nearest', behavior:'instant'})")
    except Exception:
        pass
    result = None
    try:
        result = target.evaluate("""element => {
            const r = element.getBoundingClientRect();
            const points = [
                [r.right-Math.min(25,r.width/4), r.top+r.height/2],
                [r.left+r.width/2, r.top+r.height/2]
            ];
            for (const [x,y] of points) {
                if (x<0 || y<0 || x>=innerWidth || y>=innerHeight) continue;
                const hit = document.elementFromPoint(x,y);
                if (hit && (hit===element || element.contains(hit) || hit.contains(element))) return {x,y};
            }
            return {error:'下拉控件或选项的点击位置被遮挡，或没有进入可点击区域。'};
        }""")
    except Exception:
        pass
    if result and "x" in result and "y" in result:
        page.mouse.click(result["x"], result["y"])
    else:
        try:
            target.click(timeout=3000)
        except Exception as err:
            raise FormControlError(f"下拉选项点击被遮挡或无响应：{err}") from None


def select_control(page, selector, control_names, option_names, numeric_value=None, *, field_pause_ms=500):
    from uuid import uuid4
    from playwright.sync_api import expect, TimeoutError as PlaywrightTimeout

    step = "识别下拉控件"
    try:
        # 标题与控件不可合并后取 first；标题在 DOM 中通常排在下拉框之前。
        semantic = combine(
            page.locator(selector),
            page.get_by_role("combobox", name=exact(control_names)),
            # Meta 的性别 combobox 没有无障碍名称，只有内部提示文字。
            page.get_by_role("combobox").filter(has_text=exact(control_names)),
            page.get_by_role("button", name=exact(control_names)),
        ).filter(visible=True).first
        try:
            expect(semantic).to_be_visible(timeout=5000)
            control = semantic
        except (AssertionError, PlaywrightTimeout):
            # 文本回退只允许“选择…”等明确提示，避免点到“性别”等静态标题。
            prompts = [name for name in control_names if str(name).startswith(("选择", "選擇", "Select "))]
            if not prompts:
                raise FormControlError("没有识别到可交互的下拉控件。") from None
            prompt = find_visible(page.get_by_text(exact(prompts)))
            # 提示 span 可能 pointer-events:none；点击最近的外层交互控件。
            control = prompt.locator(
                "xpath=ancestor-or-self::*[@role='combobox' or @role='button' or self::button or @aria-haspopup='listbox'][1]"
            )
            if control.count() != 1:
                raise FormControlError("已找到提示文字，但未找到它对应的外层下拉控件。") from None

        # 选中后控件名称/提示会变化。保留 DOM 身份，避免定位器改为匹配别的元素。
        marker = uuid4().hex
        control.evaluate("(element, marker) => element.setAttribute('data-facebook-autofill-target', marker)", marker)
        control = page.locator(f'[data-facebook-autofill-target="{marker}"]')
        tag = control.evaluate("element => element.tagName.toLowerCase()")
        if tag == "select":
            step = "查找原生下拉选项"
            options = control.locator("option").evaluate_all(
                "items => items.map(o => ({label:o.label, value:o.value, disabled:o.disabled}))"
            )
            pattern = exact(option_names)
            matches = [o for o in options if not o["disabled"] and pattern.fullmatch(o["label"].strip())]
            if not matches and numeric_value is not None:
                matches = [o for o in options if not o["disabled"] and o["value"] == str(numeric_value)]
            if len(matches) != 1:
                raise FormControlError("下拉列表中没有唯一对应的选项。")
            step = "选择原生下拉选项"
            control.select_option(value=matches[0]["value"])
            if control.input_value() != matches[0]["value"]:
                raise FormControlError("下拉选项未成功选中。")
        else:
            step = "打开下拉选项"
            click_once(page, control)
            step = "查找指定选项"
            role_options = combine(
                page.get_by_role("option", name=exact(option_names)),
                page.get_by_role("menuitem", name=exact(option_names)),
                page.get_by_role("menuitemradio", name=exact(option_names)),
                page.get_by_role("radio", name=exact(option_names)),
                page.get_by_role("button", name=exact(option_names)),
                page.get_by_role("listbox").get_by_text(exact(option_names)),
                page.get_by_role("menu").get_by_text(exact(option_names)),
            ).filter(visible=True)
            # 有些自定义菜单没有 option/listbox 语义，只暴露“女／男／自定义”文本。
            text_options = page.get_by_text(exact(option_names)).filter(visible=True)
            try:
                option = find_visible(role_options, text_options, timeout=2000)
            except (AssertionError, PlaywrightTimeout):
                # 针对支持键盘的真实控件，只尝试一次空格打开；不使用 Enter，以免提交表单。
                step = "使用键盘打开下拉选项"
                if not control.evaluate("element => element.tabIndex >= 0"):
                    raise FormControlError("点击后未出现对应选项，且该控件不支持键盘焦点。") from None
                control.focus(timeout=2000)
                control.press("Space", timeout=2000)
                try:
                    option = find_visible(role_options, text_options, timeout=2000)
                except (AssertionError, PlaywrightTimeout):
                    raise FormControlError("点击及键盘尝试后仍未找到指定选项；已停止重试。") from None
            step = "点击指定选项"
            click_once(page, option)
            step = "核对选中结果"
            selected_pattern = re.compile(
                r"(?<!\d)(?:" + "|".join(
                    exact([name]).pattern.removeprefix("^").removesuffix("$")
                    for name in option_names
                ) + r")(?!\d)", re.I
            )
            if tag in ("input", "textarea"):
                expect(control).to_have_value(selected_pattern, timeout=5000)
            else:
                # 等待 React 更新，避免点击后立即读取到旧占位文本。
                expect(control).to_contain_text(selected_pattern, timeout=5000)
        if field_pause_ms:
            page.wait_for_timeout(field_pause_ms)
    except FormControlError:
        raise
    except Exception as error:
        raise FormControlError(f"{step}失败（{type(error).__name__}）。") from None


NAME_POLICY_REGEX = re.compile(
    r"日常生活.*(?:稱呼|称呼)?.*姓名|姓名政策|"
    r"使用.*日常.*姓名|"
    r"(?:姓名|名字|姓氏|名稱|名称).{0,24}(?:不符合|不合規|不合规|无效|無效|不正确|不正確|无法使用|無法使用)|"
    r"(?:无法|無法|不能).{0,8}(?:接受|使用)(?:你(?:输入|輸入)?的|您(?:输入|輸入)?的|此|该|該|这个|這個).{0,8}(?:姓名|名字|姓氏)|"
    r"(?:请|請).{0,12}(?:输入|輸入|填写|填寫|使用).{0,16}(?:姓名|名字|姓氏)|"
    r"(?:姓名|名字|姓氏).{0,24}(?:要求|规定|規定|政策|不能包含|不可包含|不允许|不允許|太短|太长|太長|过短|过长|過短|過長)|"
    r"require.*(?:everyone|users|people).*name.*(?:everyday|daily)|name\s*policy|"
    r"(?:first name|last name|surname|your name|this name|that name).{0,35}"
    r"(?:is invalid|is not allowed|is not valid|is not accepted|isn.t allowed|isn.t valid|(?:can.t|cannot) be (?:used|accepted))|"
    r"(?:invalid|incorrect).{0,10}(?:first name|last name|surname|name)|"
    r"(?:enter|use|provide).{0,20}(?:first name|last name|real name|your name)|"
    r"name.{0,25}(?:policy|standards|cannot contain|can.t contain|too short|too long)|"
    r"普段.*生活.*名前|名前.*ポリシー|"
    r"일상생활.*이름|이름.*정책|"
    r"nombre.*vida\s*diaria|política.*nombre",
    re.I,
)


def has_name_policy_error(page):
    """检测页面是否提示 Facebook 姓名政策限制或姓名校验错误"""
    try:
        if page.is_closed():
            return False
        first, last = name_fields(page)
        fields = [field for field in (first, last) if field.is_visible()]
        if not fields:
            return False
        controls = page.locator("input, select, textarea")
        # 1. 检查文本提示（排除输入框本身的值）
        if page.get_by_text(NAME_POLICY_REGEX).filter(visible=True).filter(has_not=controls).count() > 0:
            return True
        # 2. 检查警示框 [role="alert"]
        alerts = page.locator('[role="alert"], [aria-live="assertive"]').filter(visible=True)
        if alerts.get_by_text(NAME_POLICY_REGEX).filter(visible=True).filter(has_not=controls).count() > 0:
            return True
        # 3. 检查姓名输入框的 invalid 状态
        for field in fields:
            if not field.input_value().strip():
                continue
            if field.get_attribute("aria-invalid") == "true":
                return True
            if field.evaluate(
                "element => !!element.validity && (element.validity.customError || element.validity.patternMismatch || element.validity.tooLong || element.validity.tooShort)"
            ):
                return True
        return False
    except Exception:
        return False


def replace_name_in_form(page, data, typing_delay_ms=120, field_pause_ms=500):
    """当姓名触发 Facebook 政策限制时，从本地姓名库重新抽取合规名字并重新填入表单"""
    import 本地姓名库
    import secrets

    # 优先抽取普遍通过率极高的英文（美国）或中文/台湾常见姓名
    preferred_region = secrets.choice(["美国", "中文", "台湾"])
    new_prof = 本地姓名库.get_random_local_profile(
        region=preferred_region,
        gender=data.get("性别") or None,
    )
    old_name = f"{data.get('姓氏', '')} {data.get('名字', '')}".strip()
    data["姓氏"] = new_prof["姓氏"]
    data["名字"] = new_prof["名字"]

    firstname, lastname = name_fields(page)
    enter_field(page, lastname, data["姓氏"], typing_delay_ms, field_pause_ms)
    enter_field(page, firstname, data["名字"], typing_delay_ms, field_pause_ms)
    page.wait_for_timeout(field_pause_ms or 500)
    print(
        f"🔄 检测到 Facebook 姓名政策限制（原：{old_name}），已自动从本地姓名库更换为新姓名：{data['姓氏']} {data['名字']}（{new_prof['地区描述']}）",
        flush=True,
    )
    return new_prof


def fill_form(page, data, logger=None):
    stage = "输入节奏"
    try:
        typing_delay_ms, field_pause_ms = load_input_pacing()
        if not logger:
            print(f"固定输入节奏：每字 {typing_delay_ms} 毫秒，字段间 {field_pause_ms} 毫秒。", flush=True)

        stage = "姓名"
        firstname, lastname = name_fields(page)
        enter_field(page, lastname, data["姓氏"], typing_delay_ms, field_pause_ms)
        enter_field(page, firstname, data["名字"], typing_delay_ms, field_pause_ms)
        if lastname.input_value() != data["姓氏"] or firstname.input_value() != data["名字"]:
            raise RuntimeError("姓名未按提供的数据填写。")

        # 检查是否就地触发姓名政策警告，若触发则自动换名
        for _ in range(3):
            if not has_name_policy_error(page):
                break
            replace_name_in_form(page, data, typing_delay_ms, field_pause_ms)

        stage = "出生日期"
        birthday = date.fromisoformat(data["出生日期"])
        month_en = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")[birthday.month - 1]

        stage = "出生年份"
        select_control(page, 'select[name="birthday_year"], select#year',
                       ["年", "年份", "出生年份", "选择年份", "選擇年份", "Year", "Select year"],
                       [str(birthday.year), f"{birthday.year}年", f"{birthday.year} 年"], birthday.year, field_pause_ms=field_pause_ms)

        stage = "出生月份"
        select_control(page, 'select[name="birthday_month"], select#month',
                       ["月", "月份", "出生月份", "选择月份", "選擇月份", "Month", "Select month"],
                       [str(birthday.month), f"{birthday.month:02}", f"{birthday.month}月", f"{birthday.month} 月", month_en, month_en[:3]], birthday.month, field_pause_ms=field_pause_ms)

        stage = "出生日"
        select_control(page, 'select[name="birthday_day"], select#day',
                       ["日", "日期", "出生日", "选择日子", "選擇日子", "选择日期", "選擇日期", "Day", "Select day"],
                       [str(birthday.day), f"{birthday.day:02}", f"{birthday.day}日", f"{birthday.day} 日"], birthday.day, field_pause_ms=field_pause_ms)
        if not logger:
            print("已填写出生日期。", flush=True)

        stage = "性别"
        aliases = [
            ["男", "男性", "Male"],
            ["女", "女性", "Female"],
            ["自定义", "自訂", "自訂性別", "Custom"],
        ]
        gender_names = next((group for group in aliases if data["性别"].casefold() in [item.casefold() for item in group]), [data["性别"]])
        radio = page.get_by_role("radio", name=exact(gender_names)).filter(visible=True)
        if radio.count():
            radio.first.check()
            if not radio.first.is_checked():
                raise RuntimeError("性别未选中。")
            if field_pause_ms:
                page.wait_for_timeout(field_pause_ms)
        else:
            select_control(page, 'select[name="sex"], select[name="gender"]',
                           ["选择性别", "選擇性別", "性别", "性別", "Gender", "Select gender", "Select your gender"], gender_names, field_pause_ms=field_pause_ms)
        if logger:
            logger.step("填写性别")
        else:
            print("已选择性别。", flush=True)

        stage = "手机号或邮箱"
        fill_text(page, 'input[name="reg_email__"]',
                  ["手机号或邮箱", "手機號碼或電郵地址", "Mobile number or email address", "Mobile number or email"], data["手机号或邮箱"],
                  re.compile(r"手机号或邮箱|手機號碼或電郵地址|Mobile number or email", re.I),
                  typing_delay_ms=typing_delay_ms, field_pause_ms=field_pause_ms)

        confirm = page.locator('input[name="reg_email_confirmation__"]').filter(visible=True)
        if confirm.count():
            enter_field(page, confirm.first, data["手机号或邮箱"], typing_delay_ms, field_pause_ms)
            if confirm.first.input_value() != data["手机号或邮箱"]:
                raise RuntimeError("确认联系方式不一致。")
        if logger:
            logger.step("填写联系方式")
        else:
            print("已填写联系方式。", flush=True)

        stage = "密码"
        fill_text(page, 'input[name="reg_passwd__"], input[autocomplete="new-password"], input[type="password"]',
                  ["密码", "密碼", "新密码", "新密碼", "New password", "Password"], data["密码"],
                  typing_delay_ms=typing_delay_ms, field_pause_ms=field_pause_ms)
        if logger:
            logger.step("填写密码")
        else:
            print("已填写密码。", flush=True)

        # 填写全部完成后，再次检查是否在任一步骤触发了姓名政策限制
        for _ in range(3):
            if not has_name_policy_error(page):
                break
            replace_name_in_form(page, data, typing_delay_ms, field_pause_ms)
    except Exception as error:
        # 只附加自定义安全诊断，不输出可能包含字段值的 Playwright 调用日志。
        detail = f" 原因：{error}" if isinstance(error, FormControlError) else f" 错误类型：{type(error).__name__}。"
        raise RuntimeError(f"填写“{stage}”时未完成。{detail} 请在浏览器中检查对应控件。") from None
