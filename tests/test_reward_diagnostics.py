import logging
import unittest
from unittest.mock import MagicMock

from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

import rainyun


class RewardModalDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.logger = MagicMock()

    def rendered_warnings(self):
        parts = []
        for call in self.logger.warning.call_args_list:
            args = call.args
            parts.append(args[0] % args[1:] if len(args) > 1 else args[0])
        return " ".join(parts)

    def driver_with_modal(self, title_text, option):
        driver = MagicMock()

        def finder(by, selector):
            if selector == ".daily-check-in-modal":
                return [MagicMock()]
            if "daily-check-in__title" in selector or selector.endswith("h4"):
                title = MagicMock()
                title.text = title_text
                return [title]
            if "daily-check-in__reward" in selector:
                return [option]
            return []

        driver.find_elements.side_effect = finder
        return driver

    def test_logs_modal_title_and_option_state(self):
        option = MagicMock()
        option.is_displayed.return_value = True
        option.is_enabled.return_value = False
        option.get_dom_attribute.return_value = "true"
        option.text = "500 积分"
        driver = self.driver_with_modal("签到前需完成绑定", option)

        title = rainyun.log_reward_modal_diagnostics(driver, self.logger)

        self.assertEqual(title, "签到前需完成绑定")
        messages = self.rendered_warnings()
        self.assertIn("弹窗数量=1", messages)
        self.assertIn("签到前需完成绑定", messages)
        self.assertIn("显示 禁用 aria-disabled=true", messages)
        self.assertIn("500 积分", messages)

    def test_reports_missing_modal_and_options(self):
        driver = MagicMock()
        driver.find_elements.return_value = []
        title = rainyun.log_reward_modal_diagnostics(driver, self.logger)
        self.assertIsNone(title)
        messages = self.rendered_warnings()
        self.assertIn("弹窗数量=0", messages)
        self.assertIn("未找到", messages)


class RewardSelectionBindingTest(unittest.TestCase):
    """奖励等待超时且弹窗标题带前置条件时，应给出不可重试的绑定结论并输出诊断。"""

    def _setup(self, title_text):
        driver = MagicMock()
        task = MagicMock()
        task.text = "去签到"
        task.is_displayed.return_value = True
        task.is_enabled.return_value = True
        task.get_dom_attribute.return_value = None
        option = MagicMock()
        option.is_displayed.return_value = True
        option.is_enabled.return_value = False
        option.get_dom_attribute.return_value = "true"
        option.text = "500 积分"
        title_el = MagicMock()
        title_el.text = title_text

        def finder(by, selector):
            if selector == "button.daily-check-in-task":
                return [task]
            if selector == ".daily-check-in-modal":
                return [MagicMock()]
            if "daily-check-in__title" in selector or selector.endswith("h4"):
                return [title_el]
            if "daily-check-in__reward" in selector:
                return [option]
            return []

        driver.find_elements.side_effect = finder
        driver.current_url = "https://app.rainyun.com/account/reward/earn"
        return driver

    def test_binding_title_raises_non_retryable_after_diagnostics(self):
        driver = self._setup("签到前需完成绑定")
        logger = logging.getLogger(self.id())
        logger.setLevel(logging.INFO)
        wait = WebDriverWait(driver, 0.4)
        with self.assertLogs(logger, "WARNING") as logs:
            with self.assertRaisesRegex(rainyun.CheckInBindingRequired, "需完成前置条件"):
                rainyun.check_in_daily_reward(driver, wait, logger)
        self.assertFalse(rainyun.CheckInBindingRequired.retryable)
        output = "\n".join(logs.output)
        self.assertIn("奖励选择超时诊断", output)
        self.assertIn("签到前需完成绑定", output)

    def test_unrelated_timeout_keeps_original_error(self):
        driver = self._setup("每日签到")
        logger = logging.getLogger(self.id())
        logger.setLevel(logging.INFO)
        wait = WebDriverWait(driver, 0.4)
        with self.assertRaises(TimeoutException):
            rainyun.check_in_daily_reward(driver, wait, logger)


if __name__ == "__main__":
    unittest.main()
