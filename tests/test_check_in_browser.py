import json
import logging
import os
import threading
import time
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlsplit

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

import rainyun


PAGE = """<!doctype html><meta charset="utf-8">
<button id="unrelated">领取奖励</button>
<button class="daily-check-in-task">每日签到 <span id="badge">去签到</span></button>
<h3 id="balance">100分<a href="/account/reward/withdraw"></a></h3>
<div class="daily-check-in-modal" role="dialog" hidden>
  <h4 id="already" hidden>今日已签到</h4>
  <p class="daily-check-in__status" hidden>已领取 500 积分</p>
  <button id="reward" class="daily-check-in__reward">
    <span class="daily-check-in__icon--point">500 积分</span>
  </button>
</div>
<section id="verification" role="dialog" hidden>
  <h2>人机验证</h2>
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
const post = (name, options) => fetch(`/${scenario}/${name}`, {method:'POST', ...options});
window.clicks = {task:0, reward:0, verify:0, unrelated:0};
document.querySelector('#unrelated').onclick = () => { clicks.unrelated++; };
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
  if (scenario === 'card-claim') badge.textContent = '已完成';
  if (scenario === 'assisted') document.querySelector('.daily-check-in__status').hidden = false;
}
document.querySelector('#reward').onclick = async () => {
  clicks.reward++;
  switch (scenario) {
    case 'denied': await post('challenge'); break;
    case 'aborted': {
      const controller = new AbortController();
      setTimeout(() => controller.abort(), 200);
      await post('redeem', {signal:controller.signal}).catch(() => {});
      break;
    }
    case 'card-claim':
    case 'points-only': await finishClaim(); break;
    default: setTimeout(() => { document.querySelector('#verification').hidden = false; }, 350);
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


class FixtureSite(BaseHTTPRequestHandler):
    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            pass

    def log_message(self, *_args):
        pass

    def respond(self, status, body=b"", content_type="text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/page"):
            self.server.visits[self.path] += 1
            self.respond(200, PAGE, "text/html; charset=utf-8")
        else:
            self.respond(404)

    def do_POST(self):
        self.server.posts[self.path] += 1
        if self.path.endswith("/challenge"):
            self.respond(403, b"fixture-private-body")
        elif self.path.endswith("/redeem"):
            time.sleep(1.5)
            self.respond(200)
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
        # Relabel loopback events for the production observer. The browser only sends local requests.
        for entry in entries:
            envelope = json.loads(entry["message"])
            event = envelope["message"]
            if event["method"] != "Network.requestWillBeSent":
                continue
            request = event["params"]["request"]
            if not request["url"].startswith(self.origin + "/"):
                continue
            path = urlsplit(request["url"]).path.split("/", 2)[-1]
            if path == "user/reward/tasks":
                request["url"] = f"https://api.v2.rainyun.com/{path}"
            elif path in {"challenge", "redeem"}:
                request["url"] = f"https://cap.rainyun.cn/{path}"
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
        cls.origin = f"http://127.0.0.1:{cls.site.server_port}"
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.site.server_close)
        cls.addClassCleanup(cls.site.shutdown)
        headless = rainyun.init_selenium(headless=True)
        cls.addClassCleanup(headless.quit)
        cls.headless = FixtureDriver(headless, cls.origin)
        visible = rainyun.init_selenium(headless=False)
        cls.addClassCleanup(visible.quit)
        cls.visible = FixtureDriver(visible, cls.origin)

    def setUp(self):
        self.logger = logging.getLogger(self.id())
        self.logger.setLevel(logging.INFO)

    def open_page(self, scenario, driver=None):
        driver = driver or self.headless
        driver.get(f"{self.origin}/{scenario}/page")
        return driver

    def check_in(self, driver, manual_timeout=0):
        wait = WebDriverWait(driver, 1.5)
        return rainyun.check_in_daily_reward(driver, wait, self.logger,
                                             manual_timeout=manual_timeout, confirmation_timeout=1.6)

    def test_ci_forces_headless_and_local_honors_headless_setting(self):
        with patch.dict(os.environ, {"HEADLESS": "false", "GITHUB_ACTIONS": "false"}):
            self.assertFalse(rainyun.browser_is_headless())
        with patch.dict(os.environ, {"HEADLESS": "false", "GITHUB_ACTIONS": "true"}):
            self.assertTrue(rainyun.browser_is_headless())
        self.assertTrue(self.visible.execute_script("return navigator.webdriver"))
        self.assertNotIn("HeadlessChrome/", self.visible.execute_script("return navigator.userAgent"))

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

    def test_disabled_card_requires_binding_without_clicks(self):
        driver = self.open_page("bound-required")
        with self.assertRaisesRegex(rainyun.CheckInBindingRequired, "需绑定") as result:
            self.check_in(driver)
        self.assertFalse(result.exception.retryable)
        self.assertEqual(driver.execute_script("return clicks.task"), 0)

    def test_delayed_human_verification_in_ci_stops_without_clicking(self):
        for scenario in ("manual", "hidden-badge"):
            with self.subTest(scenario=scenario):
                driver = self.open_page(scenario)
                with self.assertRaisesRegex(rainyun.CheckInManualVerification, "签到需要人工验证") as result:
                    self.check_in(driver)
                self.assertFalse(result.exception.retryable)
                self.assertEqual(driver.execute_script("return clicks"),
                                 {"task": 1, "reward": 1, "verify": 0, "unrelated": 0})
                self.assertEqual(self.site.visits[f"/{scenario}/page"], 1)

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
        self.assertNotIn("fixture-private-body", "\n".join(logs.output))

    def test_abort_retains_browser_error_without_reporting_success(self):
        driver = self.open_page("aborted")
        with self.assertLogs(self.logger, "WARNING"):
            with self.assertRaisesRegex(rainyun.CheckInUnconfirmed, "ERR_ABORTED, canceled=true") as result:
                self.check_in(driver)
        self.assertIs(type(result.exception), rainyun.CheckInUnconfirmed)
        self.assertEqual(self.site.visits["/aborted/page"], 1)

    def test_visible_completed_card_confirms_claim(self):
        driver = self.open_page("card-claim")
        self.assertEqual(self.check_in(driver), rainyun.DailyReward(600))

    def test_points_and_http_200_alone_do_not_confirm_claim(self):
        driver = self.open_page("points-only")
        with self.assertRaisesRegex(rainyun.CheckInUnconfirmed, "仍未确认签到成功"):
            self.check_in(driver)
        self.assertEqual(self.site.posts["/points-only/user/reward/tasks"], 1)
