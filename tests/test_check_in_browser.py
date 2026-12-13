import json
import logging
import os
import threading
import time
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlsplit, urlunsplit

from cdp_driver import BrowserTimeoutError as TimeoutException, BrowserWait as WebDriverWait, By

import rainyun


PAGE = """<!doctype html><meta charset="utf-8">
<button id="unrelated">领取奖励</button>
<button class="daily-check-in-task">每日签到 <span id="badge">去签到</span></button>
<h3 id="balance">100分<a href="/account/reward/withdraw"></a></h3>
<div class="daily-check-in-modal" role="dialog" hidden>
  <h4 id="already" hidden>今日已签到</h4>
  <p class="daily-check-in__status" hidden>已领取 500 积分</p>
  <button id="reward" class="daily-check-in__reward">
    <span class="daily-check-in__icon--point">500 积分 可提现或抵扣续费</span>
  </button>
</div>
<section id="verification" role="dialog" hidden>
  <h2>人机验证</h2>
  <cap-widget id="cap" hidden></cap-widget>
  <button id="verify">点击验证</button>
  <form id="verification-form" hidden>
    <label>测试输入 <input id="confirmation" required></label>
    <button id="submit">确认</button>
  </form>
</section>
<script>
const scenario = location.pathname.split('/')[1];
const task = document.querySelector('.daily-check-in-task');
const modal = document.querySelector('.daily-check-in-modal');
const badge = document.querySelector('#badge');
const form = document.querySelector('#verification-form');
const points = document.querySelector('#balance');
const post = async (name, options) => {
  const response = await fetch(`/${scenario}/${name}`, {method:'POST', ...options});
  // Finish the fixture request before the next action so Chrome won't discard an unread response.
  await response.arrayBuffer();
  return response;
};
window.clicks = {task:0, reward:0, verify:0, unrelated:0};
document.querySelector('#unrelated').onclick = () => { clicks.unrelated++; };
// Minimal stand-in for the cap-widget custom element: open shadow DOM with a
// .captcha-trigger button, recording whether clicks arrive as trusted (real
// input pipeline) events rather than JS-dispatched ones.
class CapWidget extends HTMLElement {
  connectedCallback() {
    if (this.shadowRoot) return;
    const button = document.createElement('button');
    button.className = 'captcha-trigger';
    button.textContent = '点击验证';
    button.onclick = (event) => {
      window.capClicks = (window.capClicks || 0) + 1;
      if (window.capTrustedClick === undefined) window.capTrustedClick = event.isTrusted === true;
      if (scenario === 'cap-solved') setTimeout(finishClaim, 300);
      if (scenario === 'cap-fallback') {
        document.dispatchEvent(new CustomEvent('solve', {detail: {token: 'fixture-cap-token'}}));
        setTimeout(() => post('user/reward/tasks'), 150);
      }
      if (scenario === 'cap-rejected') {
        document.dispatchEvent(new CustomEvent('error', {
          detail: {isCap: true, code: 'cap_rejected', message: 'fixture-private-detail'}}));
        post('cap-error');
      }
    };
    this.attachShadow({mode: 'open'}).appendChild(button);
  }
}
customElements.define('cap-widget', CapWidget);
if (scenario === 'already' || scenario === 'bound-required') task.disabled = true;
if (scenario === 'already') badge.textContent = '已完成';
if (scenario === 'bound-required') badge.textContent = '需绑定';
if (scenario === 'hidden-badge') {
  task.insertAdjacentHTML('beforeend', '<span hidden>已完成</span>');
}
task.onclick = () => {
  clicks.task++;
  modal.hidden = false;
  if (scenario === 'already-dialog') {
    document.querySelector('#already').hidden = false;
    document.querySelector('#reward').disabled = true;
  }
  if (scenario === 'already-reward') {
    document.querySelector('.daily-check-in__status').hidden = false;
    document.querySelector('#reward').disabled = true;
  }
};
async function finishClaim() {
  if (!(await post('user/reward/tasks')).ok) return;
  points.firstChild.data = '600分';
  if (scenario === 'card-claim' || scenario === 'claim-late') badge.textContent = '已完成';
  if (scenario === 'assisted' || scenario === 'cap-solved') document.querySelector('.daily-check-in__status').hidden = false;
}
document.querySelector('#reward').onclick = async () => {
  clicks.reward++;
  switch (scenario) {
    case 'denied':
      await post('redeem');
      await post('challenge?token=fixture-private-query', {body:'fixture-private-request'});
      break;
    case 'aborted': {
      const controller = new AbortController();
      setTimeout(() => controller.abort(), 200);
      await post('redeem', {signal:controller.signal}).catch(() => {});
      break;
    }
    case 'card-claim':
    case 'claim-denied':
    case 'claim-late':
    case 'claim-pending':
    case 'points-only': await finishClaim(); break;
    default: setTimeout(() => {
      document.querySelector('#verification').hidden = false;
      if (scenario.startsWith('cap-')) document.querySelector('#cap').hidden = false;
    }, 350);
  }
};
document.querySelector('#verify').onclick = () => {
  clicks.verify++;
  form.hidden = false;
};
form.onsubmit = async (event) => {
  event.preventDefault();
  if (document.querySelector('#confirmation').value !== 'fixture') return;
  document.querySelector('#verification').hidden = true;
  if (scenario === 'assisted') await finishClaim();
  if (scenario === 'assisted-denied') await post('challenge');
};
</script>""".encode("utf-8")

CHALLENGE_ID = "d0b6fc1e-d0a0-4d89-9d61-bf12755e97b8"
CLAIM_ID = "a051e03b-419f-4554-b023-73bd245137c6"
SUCCESS_ID = "8f60f7e1-539b-44b5-95f0-7bd706df6d1e"


class FixtureSite(BaseHTTPRequestHandler):
    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            pass

    def log_message(self, *_args):
        pass

    def version_string(self):
        return "nginx/1.25.4"

    def respond(self, status, body=b"", content_type="text/plain", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/page"):
            self.server.visits[self.path] += 1
            body = PAGE
            if self.path.startswith("/cap-fallback/") and self.server.posts["/cap-fallback/user/reward/tasks"] >= 2:
                body = PAGE.replace(
                    b'<p class="daily-check-in__status" hidden>',
                    b'<p class="daily-check-in__status">',
                ).replace(
                    '<span id="badge">去签到</span>'.encode("utf-8"),
                    '<span id="badge">已完成</span>'.encode("utf-8"),
                ).replace('100分'.encode("utf-8"), '600分'.encode("utf-8"))
            self.respond(200, body, "text/html; charset=utf-8")
        else:
            self.respond(404)

    def do_POST(self):
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""
        self.server.posts[path] += 1
        if path.endswith("/challenge"):
            self.respond(403, b"fixture-private-body", headers=(
                ("X-Request-ID", CHALLENGE_ID), ("CF-Ray", "8411d9085ecd5d7c-LHR"),
                ("CF-Mitigated", "challenge"), ("Set-Cookie", "fixture-private-cookie=1"),
                ("X-Correlation-ID", "fixture-private-malformed-id"),
            ))
        elif path == "/cap-rejected/cap-error":
            self.respond(403, b"cap-rejected")
        elif path == "/cap-fallback/user/reward/tasks":
            if self.server.posts[path] == 1:
                self.respond(400, b'{"code":10004}')
            else:
                payload = json.loads(raw_body.decode("utf-8"))
                self.assert_fallback_payload = payload
                self.server.fallback_payloads.append(payload)
                self.respond(200, b'{"code":200}')
        elif path == "/claim-denied/user/reward/tasks":
            self.respond(403, headers=(("X-Correlation-ID", CLAIM_ID),))
        elif path == "/claim-late/user/reward/tasks" or path == "/claim-pending/user/reward/tasks":
            time.sleep(1.1 if path.startswith("/claim-late/") else 3.0)
            self.respond(200)
        elif path.endswith("/redeem"):
            if path == "/aborted/redeem":
                time.sleep(1.5)
            self.respond(200, b"fixture-private-body", headers=(("X-Request-ID", SUCCESS_ID),))
        else:
            self.respond(200, b"fixture-private-body")


class FixtureDriver:
    def __init__(self, driver, origin):
        self.driver = driver
        self.origin = origin

    def __getattr__(self, name):
        return getattr(self.driver, name)

    def execute_cdp_cmd(self, command, params):
        if command != "Network.enable":
            raise AssertionError(f"Unexpected CDP command {command}")
        return self.driver.execute_cdp_cmd(command, params)

    def get_log(self, name):
        entries = self.driver.get_log(name)
        if name != "performance":
            # Browser console entries carry plain text, not performance JSON.
            return entries
        # Relabel loopback events for the production observer. The browser only sends local requests.
        for entry in entries:
            envelope = json.loads(entry["message"])
            event = envelope["message"]
            if event["method"] != "Network.requestWillBeSent":
                continue
            request = event["params"]["request"]
            if not request["url"].startswith(self.origin + "/"):
                continue
            url = urlsplit(request["url"])
            path = url.path.split("/", 2)[-1]
            if path == "user/reward/tasks":
                site = "api.v2.rainyun.com"
            elif path in {"challenge", "redeem"}:
                site = "cap.rainyun.cn"
            else:
                continue
            request["url"] = urlunsplit(("https", site, f"/{path}", url.query, ""))
            entry["message"] = json.dumps(envelope)
        return entries


class HandoffHandler(logging.Handler):
    def __init__(self, interact):
        super().__init__()
        self.interact = interact

    def emit(self, record):
        if "请在当前 Chrome 窗口操作" in record.getMessage():
            self.interact()


class CheckInBrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = ThreadingHTTPServer(("127.0.0.1", 0), FixtureSite)
        cls.site.visits = Counter()
        cls.site.posts = Counter()
        cls.site.fallback_payloads = []
        cls.origin = f"http://127.0.0.1:{cls.site.server_port}"
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.site.server_close)
        cls.addClassCleanup(cls.site.shutdown)
        headless = rainyun.init_browser(headless=True)
        cls.addClassCleanup(headless.quit)
        cls.headless = FixtureDriver(headless, cls.origin)
        visible = rainyun.init_browser(headless=False)
        cls.addClassCleanup(visible.quit)
        cls.visible = FixtureDriver(visible, cls.origin)

    def setUp(self):
        self.logger = logging.getLogger(self.id())
        self.logger.setLevel(logging.INFO)

    def open_page(self, scenario, driver=None):
        driver = driver or self.headless
        driver.get(f"{self.origin}/{scenario}/page")
        return driver

    def check_in(self, driver, manual_timeout=0, confirmation_timeout=1.6, cap_timeout=120):
        wait = WebDriverWait(driver, 1.5)
        return rainyun.check_in_daily_reward(driver, wait, self.logger,
                                             manual_timeout=manual_timeout, confirmation_timeout=confirmation_timeout,
                                             cap_timeout=cap_timeout)

    def test_headless_env_wins_over_ci_default_for_xvfb(self):
        # CI 的 Cap 需要有头模式跑在 Xvfb 上：显式 HEADLESS=false 必须压过 CI 默认无头
        with patch.dict(os.environ, {"HEADLESS": "false", "GITHUB_ACTIONS": "true"}):
            self.assertFalse(rainyun.browser_is_headless())
        with patch.dict(os.environ, {"HEADLESS": "true", "GITHUB_ACTIONS": "true"}):
            self.assertTrue(rainyun.browser_is_headless())
        with patch.dict(os.environ, {"HEADLESS": "false", "GITHUB_ACTIONS": "false"}):
            self.assertFalse(rainyun.browser_is_headless())
        with patch.dict(os.environ, {"HEADLESS": "", "GITHUB_ACTIONS": "true"}):
            self.assertTrue(rainyun.browser_is_headless())
        # AutomationControlled 关闭且脱离 chromedriver 后：不暴露 webdriver、
        # 无 cdc_/$cdc_ 与 UtilityScript.、有 window.chrome、CDP console trap 为 false
        self.assertIs(self.visible.execute_script("return navigator.webdriver"), False)
        self.assertNotIn("HeadlessChrome/", self.visible.execute_script("return navigator.userAgent"))
        signals = self.visible.execute_script("""
            const winCdc = Object.getOwnPropertyNames(window).filter(
                k => /^(cdc_|\\$cdc_|puppeteer_)/.test(k) || /_(Array|Promise|Symbol)$/.test(k)
            );
            const docCdc = Object.getOwnPropertyNames(document).filter(
                k => /^(cdc_|\\$cdc_)/.test(k) || /selenium|webdriver/.test(k)
            );
            const stack = (new Error()).stack || '';
            const cdpTrap = (function(E,C,w,n){
                var p=0,k=0,e,m='[cap] probe',s=Object.getOwnPropertyDescriptor(E,'prepareStackTrace');
                if(!s||s.configurable){
                    Object.defineProperty(E,'prepareStackTrace',{configurable:true,writable:true,value:function(x){if(x===e)p++;return String(x)}});
                    try{for(var i=0;i<3;i++){e=new E(m);C.debug(e)}}finally{if(s)Object.defineProperty(E,'prepareStackTrace',s);else delete E.prepareStackTrace}
                }
                var X=class extends E{get name(){k++;return 'Error'}};
                for(var j=0;j<3;j++)C.debug(new X(m));
                return p>0||(k>6&&(typeof w.chrome!=='undefined'||!!n.userAgentData));
            })(Error,console,window,navigator);
            return {
                winCdc, docCdc,
                hasChrome: typeof window.chrome !== 'undefined',
                hasUtilityStack: stack.includes('UtilityScript.') || stack.includes('pptr:'),
                cdpTrap
            };
        """)
        self.assertEqual(signals["winCdc"], [])
        self.assertEqual(signals["docCdc"], [])
        self.assertTrue(signals["hasChrome"])
        self.assertFalse(signals["hasUtilityStack"])
        self.assertFalse(signals["cdpTrap"])

    def test_disabled_card_reports_already_signed_in_without_clicks(self):
        driver = self.open_page("already")
        self.assertEqual(self.check_in(driver), rainyun.DailyReward(100, already_signed_in=True))
        self.assertEqual(driver.execute_script("return clicks.task"), 0)

    def test_already_signed_in_dialog_before_reward_selection(self):
        for scenario in ("already-dialog", "already-reward"):
            with self.subTest(scenario=scenario):
                driver = self.open_page(scenario)
                self.assertEqual(self.check_in(driver), rainyun.DailyReward(100, already_signed_in=True))
                self.assertEqual(driver.execute_script("return clicks.reward"), 0)

    def test_skips_larger_points_option_before_500(self):
        driver = self.open_page("card-claim")
        driver.execute_script("""
            const reward = document.querySelector('#reward');
            const larger = reward.cloneNode(true);
            larger.id = 'larger';
            larger.firstElementChild.textContent = '1,500 积分';
            larger.onclick = () => { clicks.unrelated++; };
            reward.before(larger);
        """)
        self.assertEqual(self.check_in(driver), rainyun.DailyReward(600))
        self.assertEqual(driver.execute_script("return [clicks.reward, clicks.unrelated]"), [1, 0])

    def test_never_picks_an_unexpected_lone_reward(self):
        for label in ("1,500 积分", "1500 积分", "抽奖券"):
            with self.subTest(label=label):
                driver = self.open_page("unexpected-reward")
                driver.execute_script("""
                    const icon = document.querySelector('#reward span');
                    icon.textContent = arguments[0];
                    if (arguments[0] === '抽奖券') icon.className = 'daily-check-in__icon--ticket';
                """, label)
                with self.assertRaisesRegex(TimeoutException, "500 积分奖励不可领取"):
                    rainyun.check_in_daily_reward(driver, WebDriverWait(driver, 0.5), self.logger)
                self.assertEqual(driver.execute_script("return clicks.reward"), 0)

    def test_disabled_card_requires_binding_without_clicks(self):
        driver = self.open_page("bound-required")
        with self.assertRaisesRegex(rainyun.CheckInBindingRequired, "需绑定") as result:
            self.check_in(driver)
        self.assertFalse(result.exception.retryable)
        self.assertEqual(driver.execute_script("return clicks.task"), 0)

    def test_unattended_attempt_without_cap_widget_reports_manual_verification(self):
        # 无人值守（manual_timeout=0）出现人工验证界面时，脚本先尝试自行完成；
        # 页面上没有 cap-widget（如旧版滑块验证）时不得乱点，干净报告人工验证。
        for scenario in ("manual", "hidden-badge"):
            with self.subTest(scenario=scenario):
                driver = self.open_page(scenario)
                with self.assertRaisesRegex(rainyun.CheckInManualVerification, "签到需要人工验证") as result:
                    self.check_in(driver, cap_timeout=2)
                self.assertFalse(result.exception.retryable)
                self.assertEqual(driver.execute_script("return clicks"),
                                 {"task": 1, "reward": 1, "verify": 0, "unrelated": 0})
                self.assertEqual(driver.execute_script("return window.capClicks || 0"), 0)
                self.assertEqual(self.site.visits[f"/{scenario}/page"], 1)

    def test_unattended_cap_attempt_claims_with_trusted_pointer_click(self):
        driver = self.open_page("cap-solved")
        result = self.check_in(driver, cap_timeout=6)
        self.assertEqual(result, rainyun.DailyReward(600))
        self.assertEqual(driver.execute_script("return window.capClicks"), 1)
        # 点击必须来自真实输入管线（isTrusted），JS 合成点击会被 Cap 判定为脚本行为
        self.assertIs(driver.execute_script("return window.capTrustedClick"), True)
        self.assertEqual(self.site.posts["/cap-solved/user/reward/tasks"], 1)

    def test_cap_fallback_submit_recovers_when_frontend_returns_400(self):
        driver = self.open_page("cap-fallback")
        with patch.object(rainyun, "CAP_REWARD_CLAIM_URL", f"{self.origin}/cap-fallback/user/reward/tasks"):
            result = self.check_in(driver, cap_timeout=6)
        self.assertEqual(result, rainyun.DailyReward(600))
        self.assertEqual(self.site.posts["/cap-fallback/user/reward/tasks"], 2)
        self.assertEqual(
            self.site.fallback_payloads,
            [{"task_name": "每日签到", "reward": "point", "cap_token": "fixture-cap-token"}],
        )

    def test_unattended_cap_rejection_reports_events_and_console_errors(self):
        driver = self.open_page("cap-rejected")
        with self.assertLogs(self.logger, "INFO") as logs:
            with self.assertRaisesRegex(rainyun.CheckInManualVerification,
                                        "无人值守完成 Cap 验证失败") as result:
                self.check_in(driver, cap_timeout=2)
        self.assertFalse(result.exception.retryable)
        output = "\n".join(logs.output)
        self.assertIn("cap_rejected", output)
        self.assertIn("浏览器日志 [SEVERE]", output)
        self.assertEqual(driver.execute_script("return window.capClicks"), 1)

    def complete_fixture_form(self):
        self.assertEqual(self.visible.execute_script("return clicks.verify"), 0)
        self.visible.find_element(By.ID, "verify").click()
        self.visible.find_element(By.ID, "confirmation").send_keys("fixture")
        self.visible.find_element(By.ID, "submit").click()

    def test_visible_browser_waits_for_form_and_claim_marker(self):
        driver = self.open_page("assisted", self.visible)
        handler = HandoffHandler(self.complete_fixture_form)
        self.logger.addHandler(handler)
        self.addCleanup(self.logger.removeHandler, handler)
        self.assertEqual(self.check_in(driver, manual_timeout=3), rainyun.DailyReward(600))
        self.assertEqual(self.site.posts["/assisted/user/reward/tasks"], 1)

    def test_clearing_verification_alone_does_not_confirm_claim(self):
        driver = self.open_page("manual-no-claim", self.visible)
        handler = HandoffHandler(self.complete_fixture_form)
        self.logger.addHandler(handler)
        self.addCleanup(self.logger.removeHandler, handler)
        with self.assertRaisesRegex(rainyun.CheckInManualVerification, "页面尚未确认完成"):
            self.check_in(driver, manual_timeout=1)
        self.assertEqual(self.site.visits["/manual-no-claim/page"], 1)

    def test_denial_during_visible_handoff_ends_the_attempt(self):
        driver = self.open_page("assisted-denied", self.visible)
        handler = HandoffHandler(self.complete_fixture_form)
        self.logger.addHandler(handler)
        self.addCleanup(self.logger.removeHandler, handler)
        with self.assertRaisesRegex(rainyun.CheckInAccessDenied, "HTTP 403") as result:
            self.check_in(driver, manual_timeout=3)
        self.assertFalse(result.exception.retryable)
        self.assertEqual(self.site.posts["/assisted-denied/challenge"], 1)
        self.assertEqual(self.site.visits["/assisted-denied/page"], 1)

    def test_denial_keeps_http_status_and_does_not_retry_or_reload(self):
        driver = self.open_page("denied")
        with self.assertLogs(self.logger, "INFO") as logs:
            with self.assertRaisesRegex(rainyun.CheckInAccessDenied, "获取挑战.*HTTP 403") as result:
                self.check_in(driver)
        self.assertFalse(result.exception.retryable)
        self.assertEqual(self.site.visits["/denied/page"], 1)
        self.assertEqual(self.site.posts["/denied/challenge"], 1)
        output = "\n".join(logs.output)
        self.assertRegex(output, r"UTC=\d{4}-\d{2}-\d{2}T[\d:.]+Z time_source=cdp")
        self.assertIn("site=cap.rainyun.cn stage=CAP 获取挑战 HTTP=403 server=nginx", output)
        self.assertIn(f"mitigation=cf-mitigated:challenge cf-ray=8411d9085ecd5d7c-LHR x-request-id={CHALLENGE_ID}", output)
        self.assertNotIn(SUCCESS_ID, output)
        self.assertNotIn("fixture-private", output)

    def test_abort_retains_browser_error_without_reporting_success(self):
        driver = self.open_page("aborted")
        with self.assertLogs(self.logger, "WARNING") as logs:
            with self.assertRaisesRegex(rainyun.CheckInUnconfirmed, "ERR_ABORTED, canceled=true") as result:
                self.check_in(driver)
        self.assertIs(type(result.exception), rainyun.CheckInUnconfirmed)
        self.assertIn("site=cap.rainyun.cn stage=CAP 提交验证 HTTP=未观察到", "\n".join(logs.output))
        self.assertEqual(self.site.visits["/aborted/page"], 1)

    def test_claim_denial_has_its_own_id_and_no_explicit_mitigation(self):
        driver = self.open_page("claim-denied")
        with self.assertLogs(self.logger, "WARNING") as logs:
            with self.assertRaises(rainyun.CheckInUnconfirmed):
                self.check_in(driver)
        output = "\n".join(logs.output)
        self.assertIn("site=api.v2.rainyun.com stage=签到领取 HTTP=403 server=nginx mitigation=未见明确标记", output)
        self.assertIn(f"x-correlation-id={CLAIM_ID}", output)
        self.assertNotIn(CHALLENGE_ID, output)

    def test_visible_completed_card_confirms_claim(self):
        driver = self.open_page("card-claim")
        self.assertEqual(self.check_in(driver), rainyun.DailyReward(600))

    def test_pending_claim_can_complete_without_reopening_the_page(self):
        driver = self.open_page("claim-late")
        self.assertEqual(self.check_in(driver, confirmation_timeout=0.4), rainyun.DailyReward(600))
        self.assertEqual(self.site.visits["/claim-late/page"], 1)
        self.assertEqual(self.site.posts["/claim-late/user/reward/tasks"], 1)

    def test_still_pending_claim_is_not_retryable(self):
        driver = self.open_page("claim-pending")
        with self.assertRaisesRegex(rainyun.CheckInUnconfirmed, "尚未确认签到成功") as result:
            self.check_in(driver, confirmation_timeout=0.4)
        self.assertFalse(result.exception.retryable)
        self.assertEqual(self.site.visits["/claim-pending/page"], 1)
        self.assertEqual(self.site.posts["/claim-pending/user/reward/tasks"], 1)

    def test_points_and_http_200_alone_do_not_confirm_claim(self):
        driver = self.open_page("points-only")
        with self.assertRaisesRegex(rainyun.CheckInUnconfirmed, "仍未确认签到成功"):
            self.check_in(driver)
        self.assertEqual(self.site.posts["/points-only/user/reward/tasks"], 1)

    def test_cookie_roundtrip_via_native_cdp(self):
        driver = self.open_page("already")
        driver.add_cookie({
            "name": "rainyun_test_cookie",
            "value": "ok_value",
            "domain": "127.0.0.1",
            "path": "/",
            "expiry": int(time.time()) + 3600,
        })
        cookies = {c["name"]: c for c in driver.get_cookies()}
        self.assertIn("rainyun_test_cookie", cookies)
        self.assertEqual(cookies["rainyun_test_cookie"]["value"], "ok_value")
        self.assertIn("expiry", cookies["rainyun_test_cookie"])
