import json
import logging
import unittest
from datetime import datetime, timezone

from rainyun import CheckInNetworkLog


EVENT_UTC = datetime(2026, 12, 12, 4, 0, 50, 838000, tzinfo=timezone.utc)


class NetworkEventDriver:
    def __init__(self):
        self.entries = []

    def get_log(self, _name):
        entries, self.entries = self.entries, []
        return entries

    def execute_cdp_cmd(self, command, _params):
        if command != "Network.enable":
            raise AssertionError(f"Unexpected CDP command {command}")

    def add(self, method, webview="active", **params):
        event = {"method": f"Network.{method}", "params": {"requestId": "test-id", **params}}
        self.entries.append({"timestamp": EVENT_UTC.timestamp() * 1000,
                             "message": json.dumps({"message": event, "webview": webview})})

    def start(self, url, **params):
        self.add("requestWillBeSent", request={"method": "POST", "url": url}, **params)


class CheckInNetworkLogTest(unittest.TestCase):
    def setUp(self):
        self.driver = NetworkEventDriver()
        self.logger = logging.getLogger(self.id())
        self.network = CheckInNetworkLog(self.driver, self.logger)

    def test_wire_only_denial_matches_webview_and_loading_failure(self):
        self.driver.start("https://cap.rainyun.cn/challenge")
        # A different Chrome target can reuse the same protocol request ID.
        self.driver.add("responseReceivedExtraInfo", webview="different", statusCode=403,
                        headers={"CF-Ray": "1a111d9085ecd5d7-LHR", "CF-Mitigated": "challenge"})
        self.driver.add("loadingFailed", errorText="net::ERR_FAILED", canceled=False,
                        corsErrorStatus={"corsError": "MissingAllowOriginHeader", "failedParameter": "private-value"})
        self.driver.add("responseReceivedExtraInfo", statusCode=403,
                        headers={"CF-Ray": "2a111d9085ecd5d7-SJC", "Server": "Cloudflare",
                                 "X-Request-ID": "a" * 80, "X-Correlation-ID": "bbbbbbbbbbbbbbbb\nprivate-value"})
        with self.assertLogs(self.logger, "WARNING") as logs:
            self.network.poll()

        output = "\n".join(logs.output)
        self.assertIn("UTC=2026-12-12T04:00:50.838Z", output)
        self.assertIn("HTTP=403 server=cloudflare mitigation=未见明确标记 cf-ray=2a111d9085ecd5d7-SJC", output)
        self.assertIn("net::ERR_FAILED, canceled=false, corsError=MissingAllowOriginHeader, HTTP 403", output)
        for excluded in ("1a111d9085ecd5d7-LHR", "private-value", "a" * 80):
            self.assertNotIn(excluded, output)
        self.assertIn("HTTP 403", self.network.cap_denial)

    def test_redirect_keeps_final_response_id_and_logs_only_once(self):
        self.driver.start("https://cap.rainyun.cn/challenge")
        self.driver.start("https://cap.rainyun.cn/redeem", redirectResponse={"status": 302})
        self.driver.add("responseReceivedExtraInfo", statusCode=302,
                        headers={"X-Request-ID": "cccccccccccccccc", "CF-Mitigated": "challenge"})
        self.driver.add("responseReceived", response={"status": 403,
                                                     "headers": {"X-Request-ID": "dddddddddddddddd"}})
        with self.assertLogs(self.logger, "INFO") as logs:
            self.network.poll()
            self.driver.add("loadingFinished")
            self.network.poll()

        output = "\n".join(logs.output)
        self.assertEqual(output.count("签到请求诊断"), 1)
        self.assertIn("stage=CAP 提交验证 HTTP=403", output)
        self.assertIn("mitigation=未见明确标记", output)
        self.assertIn("x-request-id=dddddddddddddddd", output)
        self.assertNotIn("cccccccccccccccc", output)

    def test_late_denial_from_superseded_challenge_stays_in_logs_only(self):
        self.driver.start("https://cap.rainyun.cn/challenge", requestId="old")
        self.network.poll()
        self.driver.start("https://cap.rainyun.cn/challenge", requestId="current")
        self.driver.add("responseReceived", requestId="old", response={"status": 403})
        self.driver.add("loadingFinished", requestId="old")
        with self.assertLogs(self.logger, "INFO") as logs:
            self.network.poll()
        self.assertIn("HTTP=403", "\n".join(logs.output))
        self.assertIsNone(self.network.cap_denial)

        self.driver.add("responseReceived", requestId="current", response={"status": 403})
        with self.assertLogs(self.logger, "WARNING"):
            self.network.poll()
        self.assertIn("HTTP 403", self.network.cap_denial)
