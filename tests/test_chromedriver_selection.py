import os
import unittest
from unittest.mock import patch

import rainyun


class ChromeDriverSelectionTest(unittest.TestCase):
    def service_for(self, env, path_driver, preinstalled=True):
        webdriver = rainyun.import_selenium_modules()["webdriver"]
        with patch.dict(os.environ, env, clear=True), patch("rainyun.which", return_value=path_driver), \
             patch("rainyun.os.path.isfile", return_value=preinstalled), patch.object(webdriver, "Chrome") as chrome:
            rainyun.init_selenium(headless=True)
        return chrome.call_args.kwargs["service"]

    def test_explicit_project_setting_takes_priority_over_selenium_override(self):
        service = self.service_for({"CHROMEDRIVER_PATH": "chromedriver",
                                    "SE_CHROMEDRIVER": "/usr/bin/chromedriver"},
                                   "/usr/local/bin/chromedriver")
        self.assertEqual(service.path, "/usr/local/bin/chromedriver")
        with patch.dict(os.environ, {"SE_CHROMEDRIVER": "/usr/bin/chromedriver"}):
            self.assertIsNone(service.env_path())

    def test_path_driver_takes_priority_over_preinstalled_driver(self):
        service = self.service_for({}, "/usr/local/bin/chromedriver")
        self.assertEqual(service.path, "/usr/local/bin/chromedriver")

    def test_preinstalled_driver_remains_a_fallback(self):
        self.assertEqual(self.service_for({}, None).path, "/usr/bin/chromedriver")

    def test_selenium_manager_remains_default_without_a_preinstalled_driver(self):
        self.assertFalse(self.service_for({}, None, preinstalled=False).path)

    def test_standard_selenium_override_works_without_project_setting(self):
        service = self.service_for({"SE_CHROMEDRIVER": "/custom/chromedriver"}, "/usr/local/bin/chromedriver")
        self.assertEqual(service.path, "/custom/chromedriver")
