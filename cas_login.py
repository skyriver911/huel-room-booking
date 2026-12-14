"""使用学校统一认证表单获取当前账号的图书馆会话。"""
from pathlib import Path
from urllib.parse import urlsplit


class LoginProblem(Exception):
    """适合直接展示的续登录提示。"""


def renew(account, password, host):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise LoginProblem("续登录需要 Playwright，请按 README 安装") from None

    root = "https://" + host
    try:
        with sync_playwright() as playwright:
            chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
            browser = playwright.chromium.launch(executable_path=chrome if Path(chrome).is_file() else None)
            context = browser.new_context()
            page = context.new_page()
            page.goto(root, wait_until="domcontentloaded")
            form = page.locator("#fm1")
            form.locator("#ppassword").wait_for(timeout=20000)
            if urlsplit(page.url)[:2] != ("https", "cas.huel.edu.cn"):
                raise LoginProblem("登录页面来源与学校统一认证地址不符")
            form.locator("#username").fill(account)
            form.locator("#ppassword").fill(password)
            if form.locator("#authcode").is_visible():
                raise LoginProblem("统一认证要求人工验证码，请在学校页面完成验证并更新会话")
            form.locator("#dl").click()
            try:
                page.wait_for_url(root + "/**", timeout=20000, wait_until="domcontentloaded")
            except Error:
                raise LoginProblem("登录未完成，请核对账号密码或在学校页面检查验证提示") from None
            url = root + "/ic-web/auth/userInfo"
            cookies = context.cookies([url])
            cookie = "; ".join(c["name"] + "=" + c["value"] for c in cookies)
            if not cookie:
                raise LoginProblem("统一认证返回后未获得图书馆 Cookie")
            return cookie
    except Error:
        raise LoginProblem("无法完成浏览器登录，请检查 Chromium 安装、学校页面和网络") from None
