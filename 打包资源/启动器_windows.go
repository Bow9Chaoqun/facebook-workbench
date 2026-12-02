package main

import (
    "fmt"
    "os"
    "os/exec"
    "path/filepath"
    "strings"
    "syscall"
)

func fail(message string) {
    fmt.Fprintln(os.Stderr, message)
    fmt.Fprintln(os.Stderr, "按回车关闭窗口。")
    var line string
    fmt.Scanln(&line)
    os.Exit(1)
}

func main() {
    kernel := syscall.NewLazyDLL("kernel32.dll")
    kernel.NewProc("SetConsoleOutputCP").Call(65001)
    kernel.NewProc("SetConsoleCP").Call(65001)
    executable, err := os.Executable()
    if err != nil { fail("无法确定程序目录。"); return }
    root := filepath.Dir(executable)
    python := filepath.Join(root, "runtime", "python", "python.exe")
    driver := filepath.Join(root, "runtime", "python", "Lib", "site-packages", "playwright", "driver")
    browser := filepath.Join(root, "runtime", "apostate", "chrome.exe")
    for _, filename := range []string{python, browser, filepath.Join(root, "程序", "网页控制台.py")} {
        if _, err := os.Stat(filename); err != nil { fail("文件不完整，请先完整解压 Windows 发布包：" + filename); return }
    }
    os.Setenv("PYTHONUTF8", "1")
    os.Setenv("PYTHONDONTWRITEBYTECODE", "1")
    os.Setenv("POSTER_PROJECT_DIR", filepath.Join(root, "runtime", "browser-config"))
    os.Setenv("POSTER_APOSTATE_PATH", browser)
    os.Setenv("WORKBENCH_LAUNCHER_PID", fmt.Sprint(os.Getpid()))
    os.Setenv("PATH", filepath.Dir(python) + string(os.PathListSeparator) + driver + string(os.PathListSeparator) + os.Getenv("PATH"))
    arguments := append([]string{filepath.Join(root, "程序", "网页控制台.py")}, os.Args[1:]...)
    if len(os.Args) == 2 && os.Args[1] == "--self-test" {
        os.Setenv("DEBUG", "pw:browser")
        arguments = []string{"-c", `
from pathlib import Path
import sys, tempfile, traceback, subprocess, os
root = Path(sys.executable).resolve().parents[2]
sys.path.insert(0, str(root / '程序'))
import openpyxl, 网页控制台, 便携运行, 表单填写, 版本更新
from playwright.sync_api import sync_playwright
assert 版本更新.settings()['repository'] == 'Bow9Chaoqun/facebook-workbench'
with tempfile.TemporaryDirectory() as directory:
    便携运行.app_root = lambda: Path(directory)
    with sync_playwright() as playwright:
        launch = playwright.chromium.launch_persistent_context
        def diagnose_launch(*args, **kwargs):
            try:
                return launch(*args, **kwargs)
            except Exception:
                traceback.print_exc()
                try:
                    subprocess.run([os.environ['POSTER_APOSTATE_PATH'], '--version'], timeout=10, check=True)
                except Exception as error:
                    print('DIRECT_BROWSER_START:', repr(error), flush=True)
                raise
        playwright.chromium.launch_persistent_context = diagnose_launch
        browser = 便携运行.launch_fingerprint_browser(playwright, headless=True)
        try:
            context = browser.new_context(account_key='windows-release-self-test')
            context.set_offline(True)
            page = context.pages[0] if context.pages else context.new_page()
            便携运行.ensure_fingerprint_context(browser, context, page)
            page.set_content('<label for=f>Name First name Last name</label><label for=f>First name</label><input id=f><label for=l>Last name</label><input id=l>')
            first, last = 表单填写.name_fields(page)
            first.fill('Example'); last.fill('Localtest')
            assert first.input_value() == 'Example' and last.input_value() == 'Localtest'
            assert first.get_attribute('id') != last.get_attribute('id')
        finally:
            browser.close()
print('WINDOWS_SELF_TEST_OK: embedded Python, dependencies, Node bridge, Apostate and label selection')
`}
    }
    command := exec.Command(python, arguments...)
    command.Dir = root
    command.Stdout, command.Stderr, command.Stdin = os.Stdout, os.Stderr, os.Stdin
    err = command.Run()
    if err != nil {
        if exit, ok := err.(*exec.ExitError); ok && (exit.ExitCode() == 130 || strings.Contains(exit.Error(), "interrupt")) { return }
        fail("程序未正常启动或退出，请查看上方错误：" + err.Error())
    }
}
