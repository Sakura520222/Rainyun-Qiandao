import os
import unittest
from unittest.mock import MagicMock, patch

import cdp_driver
import rainyun


class ChromeBinaryDiscoveryTest(unittest.TestCase):
    def test_explicit_chrome_bin_env_wins_over_path(self):
        with patch.dict(os.environ, {"CHROME_BIN": "/opt/chrome/chrome"}, clear=True), \
             patch("cdp_driver.shutil.which", return_value="/opt/chrome/chrome"), \
             patch("cdp_driver.os.path.isfile", return_value=True):
            self.assertEqual(cdp_driver.find_chrome_binary(), "/opt/chrome/chrome")

    def test_invalid_configured_chrome_bin_raises_clear_error(self):
        with patch.dict(os.environ, {"CHROME_BIN": "/missing/chrome"}, clear=True), \
             patch("cdp_driver.shutil.which", return_value=None), \
             patch("cdp_driver.os.path.isfile", return_value=False):
            with self.assertRaisesRegex(cdp_driver.BrowserError, "CHROME_BIN"):
                cdp_driver.find_chrome_binary()

    def test_falls_back_to_system_chrome_when_env_unset(self):
        def which_side_effect(name):
            return "/usr/bin/google-chrome" if name == "google-chrome" else None

        with patch.dict(os.environ, {}, clear=True), \
             patch("cdp_driver.os.name", "posix"), \
             patch("cdp_driver.shutil.which", side_effect=which_side_effect):
            self.assertEqual(cdp_driver.find_chrome_binary(), "/usr/bin/google-chrome")


class NativeDriverProtocolTest(unittest.TestCase):
    def test_native_driver_does_not_enable_runtime_domain(self):
        session = MagicMock()
        proc = MagicMock()
        proc.poll.return_value = None

        with patch("cdp_driver.find_chrome_binary", return_value="/usr/bin/google-chrome"), \
             patch("cdp_driver.subprocess.Popen", return_value=proc), \
             patch("cdp_driver._read_devtools_port", return_value=9222), \
             patch.object(
                 cdp_driver.NativeChromeDriver,
                 "_wait_for_page_target",
                 return_value={"id": "T1", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/T1"},
             ), \
             patch("cdp_driver._CDPSession", return_value=session):
            driver = cdp_driver.NativeChromeDriver(headless=True)
            try:
                called_methods = [c.args[0] for c in session.call.call_args_list]
                self.assertEqual(called_methods, ["Page.enable", "Network.enable", "Log.enable"])
                self.assertNotIn("Runtime.enable", called_methods)
            finally:
                driver.quit()


class NotifyControlTest(unittest.TestCase):
    def test_notify_enabled_false_skips_notification(self):
        fake_result = {
            "status": True,
            "msg": "签到领取已确认",
            "points": 600,
            "username": "1***53",
            "retries": 0,
        }
        with patch.dict(os.environ, {"RAINYUN_USER": "13800138000", "RAINYUN_PASS": "secret", "NOTIFY_ENABLED": "false"}, clear=True), \
             patch.object(rainyun, "logger", MagicMock(), create=True), \
             patch.object(rainyun, "run_checkin", return_value=fake_result), \
             patch.object(rainyun, "cleanup_zombie_processes"), \
             patch.dict("sys.modules", {"notify": MagicMock()}) as modules:
            ok = rainyun.run_all_accounts()
            self.assertTrue(ok)
            modules["notify"].send.assert_not_called()
