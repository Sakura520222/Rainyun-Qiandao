import json
import os
import unittest
from unittest.mock import MagicMock, patch

import cdp_driver
import rainyun


READY_TRIGGER = json.dumps({"x": 200.0, "y": 300.0, "hostX": 150.0, "hostY": 280.0})


class HeadlessModeResolutionTest(unittest.TestCase):
    def test_explicit_headless_wins_over_ci_default(self):
        # CI 的 Cap 需要有头模式跑在 Xvfb 上，显式 HEADLESS=false 不能被 CI 默认值覆盖
        with patch.dict(os.environ, {"HEADLESS": "false", "GITHUB_ACTIONS": "true"}, clear=True):
            self.assertFalse(rainyun.browser_is_headless())
        with patch.dict(os.environ, {"HEADLESS": "true", "GITHUB_ACTIONS": "true"}, clear=True):
            self.assertTrue(rainyun.browser_is_headless())

    def test_ci_without_explicit_headless_stays_headless(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "HEADLESS": ""}, clear=True):
            self.assertTrue(rainyun.browser_is_headless())
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "false", "HEADLESS": ""}, clear=True):
            self.assertTrue(rainyun.browser_is_headless())

    def test_missing_display_falls_back_to_headless_on_linux(self):
        logger = MagicMock()
        with patch.dict(os.environ, {"HEADLESS": "false", "DISPLAY": ":99"}, clear=True), \
             patch.object(rainyun.os, "name", "posix"):
            self.assertFalse(rainyun.resolve_headless_mode(logger))
        with patch.dict(os.environ, {"HEADLESS": "false"}, clear=True), \
             patch.object(rainyun.os, "name", "posix"):
            self.assertTrue(rainyun.resolve_headless_mode(logger))
            logger.error.assert_called_once()


class BrowserLaunchEnvironmentTest(unittest.TestCase):
    def launch_arguments(self, env, headless=True):
        with patch.dict(os.environ, env, clear=True):
            args = cdp_driver.build_chrome_args(user_data_dir="/tmp/chrome-test", headless=headless)
        return args

    def test_window_fits_xvfb_screen_with_margin(self):
        # Cap 校验 window_exceeds_screen：窗口必须严格小于 Xvfb 屏幕 1280x1024
        args = self.launch_arguments({})
        self.assertIn("--window-size=1260,900", args)
        self.assertNotIn("--window-size=1920,1080", args)

    def test_timer_throttling_disabled_always(self):
        # 隐藏 iframe 里的 Cap instrumentation 脚本会被定时器节流拖到 instr_timeout
        args = self.launch_arguments({"HEADLESS": "true"})
        for flag in ("--disable-background-timer-throttling",
                     "--disable-backgrounding-occluded-windows",
                     "--disable-renderer-backgrounding",
                     "--disable-features=CalculateNativeWinOcclusion"):
            self.assertIn(flag, args)

    def test_no_forged_user_agent(self):
        # 伪造 UA 与 navigator.userAgentData 矛盾会被判 natives_tampered，PoW 无法完成
        for env in ({}, {"HEADLESS": "true"}, {"HEADLESS": "false"}):
            args = self.launch_arguments(env)
            forged = [a for a in args if a.startswith("--user-agent")]
            self.assertFalse(forged, f"不得注入伪造 UA，实际: {forged}")

    def test_headless_flag_follows_parameter(self):
        self.assertIn("--headless=new", self.launch_arguments({}, headless=True))
        self.assertFalse(any(a.startswith("--headless") for a in self.launch_arguments({}, headless=False)))

    def test_automation_flag_and_locale_match_real_browser(self):
        # Cap 按 automated_browser 中止提交（instr_blocked），Chrome 不得暴露
        # navigator.webdriver，也不得传入 --enable-automation
        args = self.launch_arguments({})
        self.assertIn("--disable-blink-features=AutomationControlled", args)
        self.assertIn("--lang=zh-CN", args)
        self.assertIn("--accept-lang=zh-CN,zh", args)
        self.assertIn("--no-first-run", args)
        self.assertIn("--no-default-browser-check", args)
        self.assertNotIn("--enable-automation", args)

    def test_init_browser_delegates_to_native_chrome_driver(self):
        with patch.object(rainyun, "NativeChromeDriver") as driver_cls, \
             patch.dict(os.environ, {"HEADLESS": "false"}, clear=True):
            rainyun.init_browser()
        driver_cls.assert_called_once_with(proxy=None, headless=False)


class CapHumanMoveTest(unittest.TestCase):
    def test_small_moves_stay_inside_visible_body(self):
        driver = MagicMock()
        body = MagicMock()
        driver.find_element.return_value = body
        driver.get_window_size.return_value = {"width": 1260, "height": 900}
        body.rect = {"width": 1200, "height": 800}
        with patch("rainyun.time.sleep"):
            rainyun._cap_human_move(driver)
        driver.find_element.assert_called_once_with("tag name", "body")
        moves = driver.move_pointer.call_args_list
        self.assertEqual(len(moves), 3)
        for call in moves:
            x, y = call.args[0], call.args[1]
            self.assertTrue(300 <= x <= 840, f"x 超出 body 可视范围: {x}")
            self.assertTrue(360 <= y <= 600, f"y 超出 body 可视范围: {y}")


class CapTriggerPointerClickTest(unittest.TestCase):
    def test_clicks_trigger_center_with_real_pointer_offset(self):
        driver = MagicMock()
        widget = MagicMock()
        driver.find_elements.return_value = [widget]
        driver.execute_script.return_value = READY_TRIGGER
        logger = MagicMock()
        clicked = rainyun.click_cap_trigger_with_pointer(driver, 1, logger)
        self.assertTrue(clicked)
        driver.click_at.assert_called_once_with(200.0, 300.0)
        self.assertEqual(driver.execute_script.call_args.args[0], rainyun.CAP_TRIGGER_POINT_JS)
        logger.info.assert_called_once()

    def test_missing_trigger_times_out_without_clicking(self):
        driver = MagicMock()
        widget = MagicMock()
        driver.find_elements.return_value = [widget]
        driver.execute_script.return_value = "no-trigger"
        logger = MagicMock()
        with patch("rainyun.time.sleep"):
            clicked = rainyun.click_cap_trigger_with_pointer(driver, 0.05, logger)
        self.assertFalse(clicked)
        driver.click_at.assert_not_called()
        logger.warning.assert_called_once()
        self.assertIn("no-trigger", str(logger.warning.call_args))

    def test_hidden_widget_falls_through_to_visible_one(self):
        driver = MagicMock()
        hidden, visible = MagicMock(), MagicMock()
        driver.find_elements.return_value = [hidden, visible]
        driver.execute_script.side_effect = ["hidden", READY_TRIGGER]
        logger = MagicMock()
        clicked = rainyun.click_cap_trigger_with_pointer(driver, 1, logger)
        self.assertTrue(clicked)
        driver.click_at.assert_called_once_with(200.0, 300.0)


class AttemptCapVerificationTest(unittest.TestCase):
    def driver_with_ready_widget(self):
        driver = MagicMock()
        widget = MagicMock()
        driver.find_elements.return_value = [widget]

        def script(script_text, *args):
            if "captcha-trigger" in script_text:
                return READY_TRIGGER
            if "navigator.webdriver" in script_text:
                return False
            if "__capDiagInstalled" in script_text:
                return None
            if "data-cap-worker-count" in script_text:
                return None
            if "__capEvents" in script_text:
                return "[]"
            raise AssertionError(f"Unexpected script: {script_text[:60]}")

        driver.execute_script.side_effect = script
        driver.get_log.return_value = []
        return driver

    def driver_without_widget(self, events_json='[{"t":"error","c":"instr_timeout","m":"fixture"}]'):
        driver = MagicMock()
        driver.find_elements.return_value = []

        def script(script_text, *args):
            if "navigator.webdriver" in script_text:
                return False
            if "__capEvents" in script_text and "__capDiagInstalled" not in script_text:
                return events_json
            return None

        driver.execute_script.side_effect = script
        driver.get_log.return_value = [{"level": "SEVERE", "message": "cap pow failed"}]
        return driver

    def test_installs_listeners_limits_workers_and_returns_completion(self):
        driver = self.driver_with_ready_widget()
        logger = MagicMock()
        completions = iter([False, "confirmed"])
        with patch.object(rainyun, "_cap_human_move") as human_move:
            outcome = rainyun.attempt_cap_verification(
                driver, lambda d: next(completions), logger,
                completion_timeout=5, trigger_timeout=1, poll_interval=0.01)
        self.assertEqual(outcome, "confirmed")
        scripts = [call.args[0] for call in driver.execute_script.call_args_list]
        self.assertTrue(any("__capDiagInstalled" in s for s in scripts),
                        "必须注入 solve/error 事件监听以区分「算完被拒」与「没算完」")
        self.assertTrue(any("data-cap-worker-count" in s and "'2'" in s for s in scripts),
                        "必须把 solver 线程数限制为 2")
        human_move.assert_called_once()

    def test_missing_widget_reports_failure_with_events_and_console(self):
        driver = self.driver_without_widget()
        logger = MagicMock()
        with patch.object(rainyun, "_cap_human_move"), patch("rainyun.time.sleep"):
            outcome = rainyun.attempt_cap_verification(
                driver, lambda d: False, logger,
                completion_timeout=0.3, trigger_timeout=0.2, poll_interval=0.02)
        self.assertIsNone(outcome)
        messages = " ".join(str(call) for call in logger.warning.call_args_list)
        self.assertIn("无人值守未点击到 Cap 触发按钮", messages)
        self.assertIn("instr_timeout", messages)
        self.assertIn("cap pow failed", messages)

    def test_failure_report_includes_environment_profile(self):
        driver = MagicMock()
        driver.find_elements.return_value = []
        driver.execute_script.return_value = '{"webdriver":false,"hasFocus":false}'
        logger = MagicMock()
        with patch.object(rainyun, "_cap_human_move"), patch("rainyun.time.sleep"):
            outcome = rainyun.attempt_cap_verification(
                driver, lambda d: False, logger,
                completion_timeout=0.3, trigger_timeout=0.2, poll_interval=0.02)
        self.assertIsNone(outcome)
        messages = " ".join(str(call) for call in logger.warning.call_args_list)
        self.assertIn("环境特征", messages)
        self.assertIn('"hasFocus":false', messages)

    def test_completion_timeout_reports_last_events_and_console(self):
        driver = self.driver_with_ready_widget()
        driver.get_log.return_value = [{"level": "SEVERE", "message": "cap: redeem 403"}]
        logger = MagicMock()
        with patch.object(rainyun, "_cap_human_move"), patch("rainyun.time.sleep"):
            outcome = rainyun.attempt_cap_verification(
                driver, lambda d: False, logger,
                completion_timeout=0.2, trigger_timeout=1, poll_interval=0.02)
        self.assertIsNone(outcome)
        messages = " ".join(str(call) for call in logger.warning.call_args_list)
        self.assertIn("Cap PoW 未能在确认窗口内完成", messages)
        self.assertIn("cap: redeem 403", messages)

    def test_denial_during_completion_wait_is_reported_then_raised(self):
        driver = self.driver_with_ready_widget()
        logger = MagicMock()

        def completed(_driver):
            raise rainyun.CheckInAccessDenied("雨云拒绝CAP 提交验证请求（HTTP 403）")

        with patch.object(rainyun, "_cap_human_move"), patch("rainyun.time.sleep"):
            with self.assertRaises(rainyun.CheckInAccessDenied):
                rainyun.attempt_cap_verification(
                    driver, completed, logger,
                    completion_timeout=1, trigger_timeout=1, poll_interval=0.02)
        messages = " ".join(str(call) for call in logger.warning.call_args_list)
        self.assertIn("CAP 验证等待期间出现明确失败", messages)


if __name__ == "__main__":
    unittest.main()
