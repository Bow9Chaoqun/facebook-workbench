"""Open Facebook's registration form in a persistent Apostate environment."""

import importlib
import importlib.util
from datetime import datetime
from pathlib import Path
from 便携运行 import app_root, configure_runtime, ensure_fingerprint_context, launch_fingerprint_browser
import subprocess
import sys
import re
import argparse
from urllib.parse import urlsplit


PROGRAM_DIR = Path(__file__).resolve().parent
ROOT = app_root()


def prepare_playwright():
    configure_runtime()
    if importlib.util.find_spec("playwright") is None:
        raise RuntimeError("缺少 Playwright，请完整解压便携包。")


def main():
    parser = argparse.ArgumentParser(description="打开 Facebook 注册表单，可选按数据文件自动填写。")
    parser.add_argument("--data", type=Path, help="要填写的 JSON 数据文件")
    parser.add_argument("--check-data", action="store_true", help="仅检查数据，不启动浏览器")
    args = parser.parse_args()
    data = None
    if args.data:
        from 表单填写 import load_data, load_input_pacing
        data = load_data(args.data)
        load_input_pacing()
    if args.check_data:
        if data is None:
            raise ValueError("请使用 --data 指定数据文件。")
        print("数据格式检查通过。")
        return
    print("浏览器模式：发布项目 Apostate 独立持久化环境", flush=True)
    print(f"脚本目录：{ROOT}", flush=True)
    prepare_playwright()
    from playwright.sync_api import sync_playwright, expect, TimeoutError as PlaywrightTimeout

    with sync_playwright() as p:
        browser = launch_fingerprint_browser(p, headless=False)
        context = None
        try:
            identity = data["手机号或邮箱"] if data else "manual-preview"
            context = browser.new_context(account_key=identity)
            page = context.pages[0] if context.pages else context.new_page()
            ensure_fingerprint_context(browser, context, page)
        except BaseException:
            browser.close()
            raise
        page.set_default_timeout(30_000)
        stage = "打开 Facebook"
        filling_started = False
        try:
            print("1. 已打开 Apostate 指纹浏览器，并确认非无痕持久化环境。", flush=True)
            response = page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=60_000)
            if response is not None and response.status >= 400:
                raise RuntimeError(f"Facebook 返回 HTTP {response.status}，页面可能未正常加载。")
            print("2. 已打开 Facebook，正在查找注册入口……", flush=True)

            stage = "处理 Cookie 弹窗"
            # 部分地区会先显示 Cookie 对话框；优先选择拒绝可选 Cookie。
            cookie = page.get_by_role(
                "button",
                name=re.compile(
                    r"Decline optional cookies|Reject optional cookies|Only allow essential cookies|"
                    r"拒绝可选.*Cookie|拒絕可選.*Cookie|仅允许必要.*Cookie|僅允許必要.*Cookie",
                    re.IGNORECASE,
                ),
            )
            try:
                cookie.first.wait_for(state="visible", timeout=3_000)
            except PlaywrightTimeout:
                pass
            else:
                cookie.first.click()

            stage = "查找并点击注册入口"
            signup_name = re.compile(
                r"^\s*(创建(?:新)?(?:账号|帐号|账户|帐户)|建立(?:新)?(?:帳號|帳戶)|"
                r"註冊(?:新)?(?:帳號|帳戶)|Create\s+(?:a\s+)?(?:new\s+)?account|Sign\s*up|注册|註冊)\s*$",
                re.IGNORECASE,
            )
            signup = page.locator('[data-testid="open-registration-form-button"]').or_(
                page.get_by_role("button", name=signup_name)
            ).or_(page.get_by_role("link", name=signup_name)).or_(
                page.locator('a[href*="/r.php"], a[href*="/reg/"]')
            ).filter(visible=True)
            from 表单填写 import name_fields
            firstname, lastname = name_fields(page)
            if not (firstname.is_visible() and lastname.is_visible()):
                signup.first.click()
                print("2a. 已点击注册入口，等待姓名字段……", flush=True)

            stage = "等待注册表单显示"
            expect(firstname).to_be_visible(timeout=30_000)
            expect(lastname).to_be_visible(timeout=30_000)
            print("3. 测试通过：注册表单已显示。", flush=True)
            if data is not None:
                from 表单填写 import fill_form
                stage = "按数据文件填写"
                filling_started = True
                fill_form(page, data)
                print("4. 已按数据文件填写完成。请在浏览器中核对，脚本不会点击注册或提交。")
            else:
                print("浏览器将保持打开；本脚本停在此处，不填写或提交账号信息。")
            input("查看完成后，按回车关闭浏览器……")
        except Exception as error:
            print(f"\n失败步骤：{stage}", flush=True)
            print(f"错误类型：{type(error).__name__}", flush=True)
            if not filling_started:
                # 此时尚未填写数据，可以显示原始定位错误，帮助区分超时与 API 兼容问题。
                print(f"具体错误：{error}", flush=True)
                try:
                    current = urlsplit(page.url)
                    print(f"当前页面：{current.scheme}://{current.netloc}{current.path}", flush=True)
                    print(f"页面标题：{page.title()}", flush=True)
                except Exception:
                    pass
                if isinstance(error, TypeError) and "visible" in str(error):
                    print("Playwright 版本较旧，不支持可见元素筛选，请更新依赖。", flush=True)
                elif stage == "查找并点击注册入口":
                    print("请查看浏览器：是否显示了 Facebook 首页、Cookie 弹窗、网络错误或验证页面。", flush=True)
            else:
                print(str(error), flush=True)
            if data is not None:
                print("操作未完成，浏览器保持打开供检查。填写模式不保存页面截图。")
                input("查看完成后，按回车关闭浏览器……")
                raise RuntimeError(f"未完成：{stage}。详细原因见上方；没有提交注册。") from None
            result_dir = ROOT / "运行记录" / "页面截图"
            result_dir.mkdir(parents=True, exist_ok=True)
            screenshot = result_dir / f"failure_{datetime.now():%Y%m%d_%H%M%S}.png"
            try:
                page.screenshot(path=str(screenshot), full_page=True)
                print(f"失败时的页面截图：{screenshot}", flush=True)
            except Exception:
                pass
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已停止。")
        sys.exit(130)
    except Exception as error:
        print(f"\n运行失败：{error}", file=sys.stderr)
        print("请确认发布项目、Apostate 内核和 Node.js 可用，且本机能够访问 Facebook。", file=sys.stderr)
        sys.exit(1)
