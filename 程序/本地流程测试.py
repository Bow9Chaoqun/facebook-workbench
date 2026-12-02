"""Standalone, fixed local fixtures; no registration or account data is used."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

PROGRAM_DIR = Path(__file__).resolve().parent
ROOT = PROGRAM_DIR.parent
sys.path.insert(0, str(PROGRAM_DIR / '运行依赖'))

FIXTURES = (
    ('本地测试-01', 'manual_required', '模拟验证提示', '此页仅用于本地测试，当前项目将记录为未完成并关闭。'),
    ('本地测试-02', 'passed', '后续测试通过', '上一项关闭后，这个独立测试仍会执行。'),
    ('本地测试-03', 'passed', '最后一项通过', '模拟队列已执行到最后一项。'),
)


def fixture_html(identifier, status, title, detail):
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <title>{identifier}：本地模拟</title>
    <style>body{{font-family:"Microsoft YaHei",sans-serif;background:#eef2f7;color:#18324e;padding:70px 30px}}
    main{{max-width:650px;margin:auto;background:white;padding:36px;border-radius:14px}}
    small{{color:#526e8b}}h1{{font-size:25px}}p{{font-size:17px;line-height:1.7}}</style>
    <main data-local-test-status="{status}"><small>本地模拟 · {identifier}</small>
    <h1>{title}</h1><p>{detail}</p><p>使用固定测试内容，不包含账号资料。</p></main></html>'''


def save_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.本地测试-', suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None and temporary.parent.resolve() == path.parent.resolve():
            temporary.unlink(missing_ok=True)


def run_demo(destination, *, show_browser=False):
    from playwright.sync_api import sync_playwright
    results = []
    closed_pages = 0
    blocked_requests = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', headless=not show_browser)
        try:
            for identifier, expected, title, detail in FIXTURES:
                context = browser.new_context(locale='zh-CN', viewport={'width': 1000, 'height': 700})
                def block_network(route):
                    nonlocal blocked_requests
                    blocked_requests += 1
                    route.abort()
                context.route('**/*', block_network)
                page = context.new_page()
                try:
                    # set_content uses about:blank. There is no URL or credential input.
                    page.set_content(fixture_html(identifier, expected, title, detail))
                    actual = page.locator('main[data-local-test-status]').get_attribute('data-local-test-status', timeout=5000)
                    if actual == 'manual_required':
                        state = '未完成，已跳过（本地模拟）'
                    elif actual == 'passed':
                        state = '通过'
                    else:
                        state = '测试失败'
                    print(f'{identifier}：{state}', flush=True)
                    if show_browser:
                        page.wait_for_timeout(1500)
                    results.append({'测试编号': identifier, '状态': state})
                except Exception as failure:
                    results.append({'测试编号': identifier, '状态': '测试失败', '错误类型': type(failure).__name__})
                finally:
                    context.close()
                    closed_pages += int(page.is_closed())
                print('当前本地测试页已关闭，继续队列。', flush=True)
        finally:
            browser.close()
    report = {
        '类型': '固定内容的本地模拟测试', '结果': results,
        '通过': sum(item['状态'] == '通过' for item in results),
        '跳过': sum(item['状态'] == '未完成，已跳过（本地模拟）' for item in results),
        '失败': sum(item['状态'] == '测试失败' for item in results),
        '已关闭页面': closed_pages, '拦截的页面网络请求': blocked_requests,
    }
    save_report(destination, report)
    print(f"测试完成：通过{report['通过']}项，跳过{report['跳过']}项，失败{report['失败']}项。", flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description='运行三个固定本地模拟页面，测试记录、关页和继续队列。')
    parser.add_argument('--show-browser', action='store_true', help='显示本地测试窗口，每页停留1.5秒')
    parser.add_argument('--结果文件', type=Path, default=ROOT/'运行记录'/'本地流程测试结果.json')
    args = parser.parse_args()
    print('本地模拟测试：第1项模拟未完成并跳过，第2、3项继续执行。', flush=True)
    report = run_demo(args.结果文件, show_browser=args.show_browser)
    return 1 if report['失败'] else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('本地模拟测试已停止。')
        sys.exit(130)
    except Exception as failure:
        print(f'本地模拟测试未完成（{type(failure).__name__}），请检查 Chrome 和 Playwright 运行环境。', file=sys.stderr)
        sys.exit(1)
