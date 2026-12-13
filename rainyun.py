import logging
import os
import random
import time
import sys
import threading
import json
import hashlib
import re
import subprocess
from shutil import which
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlsplit

selenium_modules = None

def import_selenium_modules():
    global selenium_modules
    if selenium_modules is None:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service
        from selenium.webdriver.chrome.webdriver import WebDriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.wait import WebDriverWait
        from selenium.common import TimeoutException, WebDriverException
        
        selenium_modules = {
            'webdriver': webdriver,
            'Options': Options,
            'Service': Service,
            'WebDriver': WebDriver,
            'By': By,
            'EC': EC,
            'WebDriverWait': WebDriverWait,
            'TimeoutException': TimeoutException,
            'WebDriverException': WebDriverException,
        }
    return selenium_modules

def unload_selenium_modules():
    global selenium_modules
    if selenium_modules is not None:
        modules_to_remove = [
            'selenium',
            'selenium.webdriver',
            'selenium.webdriver.chrome',
            'selenium.webdriver.chrome.options',
            'selenium.webdriver.chrome.service',
            'selenium.webdriver.chrome.webdriver',
            'selenium.webdriver.common',
            'selenium.webdriver.common.by',
            'selenium.webdriver.support',
            'selenium.webdriver.support.expected_conditions',
            'selenium.webdriver.support.wait',
            'selenium.common'
        ]
        
        for module in modules_to_remove:
            if module in sys.modules:
                del sys.modules[module]
        
        selenium_modules = None

def setup_sigchld_handler():
    import signal
    
    def sigchld_handler(signum, frame):
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    break
            except ChildProcessError:
                break
            except Exception:
                break
    
    if os.name == 'posix':
        signal.signal(signal.SIGCHLD, sigchld_handler)
        logger.info("已设置子进程自动回收机制")

def cleanup_zombie_processes():
    try:
        if os.name == 'posix':
            try:
                result = subprocess.run(['pgrep', '-f', 'chrome|chromedriver'], 
                                      capture_output=True, text=True, timeout=5)
                if result.stdout:
                    pids = result.stdout.strip().split('\n')
                    zombie_count = 0
                    
                    for pid in pids:
                        if pid:
                            try:
                                stat_result = subprocess.run(['ps', '-p', pid, '-o', 'stat='], 
                                                           capture_output=True, text=True, timeout=2)
                                if 'Z' in stat_result.stdout:
                                    zombie_count += 1
                            except:
                                pass
                    
                    if zombie_count > 0:
                        logger.info(f"检测到 {zombie_count} 个僵尸进程")
                        subprocess.run(['pkill', '-9', '-f', 'chrome.*--type='], 
                                     timeout=5, stderr=subprocess.DEVNULL)
            except:
                pass
    except Exception as e:
        logger.debug(f"僵尸进程清理失败: {e}")

def browser_is_headless():
    # 显式 HEADLESS 优先于 CI 默认值：工作流在 Xvfb 上以有头模式跑 Cap（HEADLESS=false），
    # 无头下 Cap 的 PoW 无法完成，不能用 GITHUB_ACTIONS 覆盖显式配置。
    headless = os.getenv("HEADLESS")
    if headless not in (None, ""):
        return headless.lower() == "true"
    if os.getenv("GITHUB_ACTIONS", "").lower() == "true":
        return True
    return os.getenv("LINUX_MODE", "true").lower() == "true"


def resolve_headless_mode(logger_adapter):
    # Linux 下 HEADLESS=false 需要 X 显示（工作流由 xvfb-run 提供 DISPLAY）；
    # 没有显示时 Chrome 有头启动会直接失败，回退无头并告警。
    # 无头下 Cap PoW 无法完成，失败时会附带完整诊断。
    headless = browser_is_headless()
    if not headless and os.name == "posix" and not os.getenv("DISPLAY"):
        logger_adapter.error(
            "HEADLESS=false 但未检测到 DISPLAY，回退无头模式：Cap PoW 无法完成，"
            "Linux 环境请安装 xvfb 并用 xvfb-run 运行")
        return True
    return headless


def init_selenium(proxy: str = None, *, headless=None):
    modules = import_selenium_modules()
    webdriver = modules['webdriver']
    Options = modules['Options']
    Service = modules['Service']

    ops = Options()
    ops.add_argument("--no-sandbox")
    ops.add_argument("--disable-dev-shm-usage")
    ops.add_argument("--disable-extensions")
    ops.add_argument("--disable-plugins")
    # 告知 Chrome 不暴露自动化特征（navigator.webdriver 等）：Cap 的 instrumentation
    # 会按 automated_browser 直接中止提交（instr_blocked）。干净模式下不靠 JS 篡改
    # webdriver，用这个启动参数即可；2026-12-13 实站运行 49072732210 验证了缺失后果。
    ops.add_argument("--disable-blink-features=AutomationControlled")
    ops.add_argument("--no-first-run")
    ops.add_argument("--no-default-browser-check")
    # 中文环境与真实浏览器一致，避免语言指纹与 Cap 采集的环境特征冲突
    ops.add_argument("--lang=zh-CN")
    ops.add_argument("--accept-lang=zh-CN,zh")
    # 禁用后台节流（常开）：Cap 的 instrumentation 脚本运行在隐藏 iframe 里，
    # Chrome 对隐藏页面/iframe 的定时器节流会让脚本无法在 20 秒内应答（instr_timeout），
    # 表现为「能点到验证按钮但 PoW 永不完成」，与是否无头无关。
    ops.add_argument("--disable-background-timer-throttling")
    ops.add_argument("--disable-backgrounding-occluded-windows")
    ops.add_argument("--disable-renderer-backgrounding")
    ops.add_argument("--disable-features=CalculateNativeWinOcclusion")
    # browser 日志采集 Cap 失败的 console 错误，performance 用于网络请求诊断
    ops.set_capability("goog:loggingPrefs", {"performance": "ALL", "browser": "ALL"})
    # chromedriver 默认追加 --enable-automation，会重新打开 AutomationControlled，
    # 使上面的启动参数失效、navigator.webdriver 仍为 true（实站按 automated_browser
    # 中止提交）。排除该开关并停用自动化扩展，启动参数才真正生效。
    ops.add_experimental_option("excludeSwitches", ["enable-automation"])
    ops.add_experimental_option("useAutomationExtension", False)

    if proxy:
        ops.add_argument(f"--proxy-server=http://{proxy}")
        logger.info(f"浏览器已配置代理: {proxy}")

    if os.getenv("DEBUG", "false").lower() == "true":
        ops.add_experimental_option("detach", True)

    # 窗口必须严格小于 Xvfb 屏幕（工作流为 1280x1024x24）：Cap 会校验
    # window_exceeds_screen，窗口超出虚拟屏幕时 redeem 会被服务端拒绝（403）。
    # 宽度刻意留 20px 余量，不依赖「相等不算超出」的隐含假设。
    # 不注入伪造 --user-agent：UA 与 navigator.userAgentData 矛盾会被 Cap
    # 判定环境篡改（natives_tampered），PoW 无法完成，原生 UA 与真实内核一致才可通过。
    ops.add_argument("--window-size=1260,900")

    if headless is None:
        headless = browser_is_headless()
    if headless:
        ops.add_argument("--headless")

    chromedriver_path = os.getenv("CHROMEDRIVER_PATH")
    if chromedriver_path:
        class ConfiguredService(Service):
            # Selenium 会在构造 Service 和启动 Chrome 时各读取一次标准环境变量。
            def env_path(self):
                return None

        service = ConfiguredService(which(chromedriver_path) or chromedriver_path)
    elif os.path.isfile("/usr/bin/chromedriver"):
        service = Service(which("chromedriver") or "/usr/bin/chromedriver")
    else:
        service = Service()
    return webdriver.Chrome(service=service, options=ops)

def dismiss_modal_confirm(driver, timeout):
    modules = import_selenium_modules()
    WebDriverWait = modules['WebDriverWait']
    EC = modules['EC']
    By = modules['By']
    TimeoutException = modules['TimeoutException']

    wait = WebDriverWait(driver, min(timeout, 5))
    try:
        confirm = wait.until(
            EC.element_to_be_clickable(
                (By.XPATH, "//footer[contains(@id,'modal') and contains(@id,'footer')]//button[contains(normalize-space(.), '确认')]")
            )
        )
        try:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", confirm)
        except Exception:
            pass
        time.sleep(0.2)
        confirm.click()
        logger.info("已关闭弹窗：确认")
        time.sleep(0.5)
        return True
    except TimeoutException:
        return False
    except Exception:
        try:
            confirm = driver.find_element(By.XPATH, "//button[contains(normalize-space(.), '确认') and contains(@class,'btn')]")
            driver.execute_script("arguments[0].click();", confirm)
            logger.info("已关闭弹窗：确认")
            time.sleep(0.5)
            return True
        except Exception:
            return False

class CheckInUnconfirmed(Exception):
    retryable = True


class CheckInAccessDenied(CheckInUnconfirmed):
    retryable = False


class CheckInRequestPending(CheckInUnconfirmed):
    retryable = False


class CheckInManualVerification(CheckInUnconfirmed):
    retryable = False


class CheckInBindingRequired(CheckInUnconfirmed):
    retryable = False


@dataclass(frozen=True)
class DailyReward:
    points: Optional[int]
    already_signed_in: bool = False


@dataclass
class CheckInRequest:
    label: str
    site: str
    status: Optional[int] = None
    wire_status: Optional[int] = None
    redirected: bool = False
    response_timestamp: Optional[float] = None
    response_headers: dict[str, str] = field(default_factory=dict)
    wire_headers: dict[str, str] = field(default_factory=dict)
    diagnostic_logged: bool = False
    failure: Optional[str] = None


class CheckInNetworkLog:
    CORRELATION_ID = re.compile(r"(?:[0-9a-f]{16,32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", re.ASCII | re.IGNORECASE)
    SAFE_RESPONSE_HEADERS = {
        "cf-ray": re.compile(r"[0-9a-f]{16,32}-[a-z]{3}", re.ASCII | re.IGNORECASE),
        "x-request-id": CORRELATION_ID,
        "x-correlation-id": CORRELATION_ID,
        "server": re.compile(r"(?:cloudflare|cloudfront|envoy|nginx|openresty)(?:/[0-9.]{1,16})?", re.ASCII | re.IGNORECASE),
        "cf-mitigated": re.compile(r"challenge"),
    }
    FRAME_EVENTS = {
        "Page.frameStartedLoading": "开始加载",
        "Page.frameNavigated": "完成文档导航",
        "Page.navigatedWithinDocument": "同文档导航",
        "Page.frameDetached": "已分离",
    }

    def __init__(self, driver, logger_adapter):
        self.driver = driver
        self.logger = logger_adapter
        self.webdriver_error = import_selenium_modules()['WebDriverException']
        self.requests = {}
        self.cap_requests = {}
        self.frames = set()
        self.claim_started = False
        self.claim_failure = None
        self.available = True
        try:
            driver.execute_cdp_cmd("Network.enable", {})
            driver.get_log("performance")
        except self.webdriver_error:
            self.mark_unavailable()

    def mark_unavailable(self):
        self.available = False
        self.logger.warning("无法读取签到网络日志")

    def poll(self):
        if not self.available:
            return
        try:
            entries = self.driver.get_log("performance")
        except self.webdriver_error:
            self.mark_unavailable()
            return

        terminal = {}
        for entry in entries:
            envelope = json.loads(entry["message"])
            event = envelope["message"]
            method = event["method"]
            params = event.get("params", {})
            request_key = (envelope.get("webview"), params.get("requestId"))
            if method == "Network.requestWillBeSent":
                terminal.pop(request_key, None)
                self.track_request(request_key, params)
            elif method in self.FRAME_EVENTS:
                frame_id = params.get("frameId") or params.get("frame", {}).get("id")
                if frame_id in self.frames:
                    self.logger.info("签到请求所在框架%s", self.FRAME_EVENTS[method])
                    if method == "Page.frameDetached":
                        self.frames.discard(frame_id)
            elif request_key in self.requests:
                request = self.requests[request_key]
                if method == "Network.responseReceived":
                    response = params["response"]
                    request.status = int(response["status"])
                    request.response_timestamp = entry.get("timestamp")
                    request.response_headers = self.safe_response_headers(response.get("headers", {}))
                elif method == "Network.responseReceivedExtraInfo" and not request.redirected:
                    # 重定向复用请求 ID，附加事件可能对应前一跳的响应。
                    request.wire_status = params["statusCode"]
                    request.wire_headers = self.safe_response_headers(params.get("headers", {}))
                elif method in {"Network.loadingFinished", "Network.loadingFailed"}:
                    terminal[request_key] = (method, params, entry.get("timestamp"))

        # 处理整批事件后再记录，附加响应信息可能晚于同一批里的响应或终止事件。
        for request_key, request in list(self.requests.items()):
            method, params, timestamp = terminal.get(request_key, (None, {}, None))
            status = request.status or (request.wire_status if method else None)
            http_failed = status is not None and status >= 400
            if not request.diagnostic_logged and (http_failed or method == "Network.loadingFailed"):
                event_timestamp = (request.response_timestamp if http_failed else None) or timestamp
                self.log_failure_evidence(request, status, event_timestamp)
                request.diagnostic_logged = True
            if method:
                request.status = status
                del self.requests[request_key]
                if method == "Network.loadingFailed":
                    self.record_failure(request, params, status)
                else:
                    self.logger.info("%s响应 HTTP %s", request.label, status or "未知")

    def track_request(self, request_key, params):
        redirected = "redirectResponse" in params
        if redirected and request_key in self.requests:
            previous = self.requests.pop(request_key)
            self.logger.info("%s请求发生 HTTP %d 重定向", previous.label, params["redirectResponse"]["status"])

        request = params["request"]
        verb = request["method"]
        if verb not in {"POST", "OPTIONS"}:
            return
        url = urlsplit(request["url"])
        label = None
        if verb == "POST" and url.hostname == "api.v2.rainyun.com" and url.path.rstrip("/") == "/user/reward/tasks":
            self.claim_started = True
            self.claim_failure = None
            label = "签到领取"
        elif url.hostname == "cap.rainyun.cn":
            endpoint = url.path.rstrip("/").rsplit("/", 1)[-1]
            if endpoint in {"challenge", "redeem"}:
                label = "CAP 获取挑战" if endpoint == "challenge" else "CAP 提交验证"
                if verb == "OPTIONS":
                    label += "预检"

        if label:
            tracked = CheckInRequest(label, url.hostname, redirected=redirected)
            self.requests[request_key] = tracked
            if label.startswith("CAP "):
                # 旧响应仍写日志，只有同一浏览器目标、同一阶段当前的请求决定签到结果。
                self.cap_requests[(request_key[0], label)] = tracked
            if params.get("frameId"):
                self.frames.add(params["frameId"])
            self.logger.info("浏览器开始处理请求 %s", label)

    @classmethod
    def safe_response_headers(cls, headers):
        allowed = {}
        if not isinstance(headers, dict):
            return allowed
        for name, raw_value in headers.items():
            name = name.lower()
            pattern = cls.SAFE_RESPONSE_HEADERS.get(name)
            if pattern is None or not isinstance(raw_value, str) or len(raw_value) > 64:
                continue
            value = raw_value.strip(" \t")
            if pattern.fullmatch(value):
                allowed[name] = value.partition("/")[0].lower() if name == "server" else value
        return allowed

    def log_failure_evidence(self, request, status, timestamp):
        time_source = "chromedriver"
        try:
            observed_at = datetime.fromtimestamp(timestamp / 1000, timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            observed_at = datetime.now(timezone.utc)
            time_source = "observer"
        fields = request.wire_headers.copy() if request.wire_status == status else {}
        fields.update(request.response_headers)
        self.logger.warning(
            "签到请求诊断 UTC=%s time_source=%s site=%s stage=%s HTTP=%s server=%s mitigation=%s "
            "cf-ray=%s x-request-id=%s x-correlation-id=%s",
            observed_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            time_source, request.site, request.label, status or "未观察到",
            fields.get("server", "未观察到"),
            "cf-mitigated:challenge" if "cf-mitigated" in fields else "未见明确标记",
            fields.get("cf-ray", "未观察到"), fields.get("x-request-id", "未观察到"),
            fields.get("x-correlation-id", "未观察到"),
        )

    def record_failure(self, request, params, status):
        # 只记录浏览器的错误代码和分类，不读取响应体或输出具体请求参数。
        reason = params.get("errorText", "")
        details = [reason if re.fullmatch(r"net::ERR_[A-Z0-9_]{1,64}", reason) else "未知网络错误"]
        canceled = params.get("canceled")
        if isinstance(canceled, bool):
            details.append(f"canceled={str(canceled).lower()}")
        blocked = params.get("blockedReason", "")
        if re.fullmatch(r"[a-zA-Z0-9-]{1,64}", blocked):
            details.append(f"blockedReason={blocked}")
        cors_error = params.get("corsErrorStatus", {}).get("corsError", "")
        if re.fullmatch(r"[a-zA-Z0-9]{1,64}", cors_error):
            details.append(f"corsError={cors_error}")
        if status:
            details.append(f"HTTP {status}")
        failure = f"{request.label}请求失败（{', '.join(details)}）"
        if request.label == "签到领取":
            self.claim_failure = failure
        else:
            request.failure = failure
        self.logger.warning("%s", failure)

    def finish(self, _driver):
        self.poll()
        return not self.requests or not self.available

    @property
    def cap_denial(self):
        for request in reversed(self.cap_requests.values()):
            if request.status in (401, 403):
                return f"雨云拒绝{request.label}请求（HTTP {request.status}），请在雨云网页检查验证要求"
        return None

    @property
    def failure(self):
        if self.claim_started:
            return self.claim_failure
        return next((request.failure for request in reversed(self.cap_requests.values()) if request.failure), None)


CAP_EVENT_INSTALL_JS = """
    window.__capEvents = window.__capEvents || [];
    if (!window.__capDiagInstalled) {
      window.__capDiagInstalled = true;
      document.addEventListener('solve', function(e){
        try { window.__capEvents.push({t:'solve', d:String(JSON.stringify(e.detail||{})).slice(0,160)}); } catch(_) {}
      }, true);
      document.addEventListener('error', function(e){
        try { var d = e.detail||{}; if (d && d.isCap) { window.__capEvents.push({t:'error', c:String(d.code||''), m:String(d.message||'').slice(0,120)}); } } catch(_) {}
      }, true);
    }
"""

CAP_WORKER_COUNT_JS = (
    "const w=document.querySelector('cap-widget');"
    "if(w) w.setAttribute('data-cap-worker-count','2');")

CAP_TRIGGER_POINT_JS = """
    const host = arguments[0];
    const root = host.shadowRoot;
    if (!root) return 'no-shadow-root';
    const t = root.querySelector('.captcha-trigger');
    if (!t) return 'no-trigger';
    if (t.hasAttribute('disabled')) return 'disabled';
    const t_rect = t.getBoundingClientRect();
    const h_rect = host.getBoundingClientRect();
    if (!(t_rect.width > 0 && t_rect.height > 0 && h_rect.width > 0 && h_rect.height > 0)) return 'hidden';
    return JSON.stringify({
        x: t_rect.x + t_rect.width / 2,
        y: t_rect.y + t_rect.height / 2,
        hostX: h_rect.x + h_rect.width / 2,
        hostY: h_rect.y + h_rect.height / 2
    });
"""


def install_cap_event_listeners(driver):
    # 注入 solve/error 事件监听：Cap 的失败原因（PoW 超时、校验被拒）只能通过
    # 组件事件获取，仅看 DOM 状态无法区分「PoW 算完被拒」与「没算完」。
    try:
        driver.execute_script(CAP_EVENT_INSTALL_JS)
    except Exception:
        pass


def read_cap_events(driver):
    try:
        return driver.execute_script(
            "return JSON.stringify((window.__capEvents || []).slice(-6));")
    except Exception:
        return None


def drain_cap_console_errors(driver, logger_adapter):
    # 采集浏览器 console 错误：redeem 403、PoW 失败通常会先写 console。
    # get_log 取后清空，每次只输出新增条目；只保留告警级别，避免刷屏。
    try:
        entries = driver.get_log("browser") or []
    except Exception:
        return
    for entry in entries:
        message = entry.get("message") or ""
        level = entry.get("level")
        low = message.lower()
        # 只保留与签到/Cap 相关的告警，过滤第三方库与页面加载的常规噪音（与上游一致）
        if level in ("SEVERE", "WARNING") and any(
                keyword in low for keyword in ("cap", "reward", "redeem", "400", "403", "error", "abort")):
            logger_adapter.warning("浏览器日志 [%s]: %s", level, message[:300])


def log_environment_profile(driver, logger_adapter):
    # 采集与 Cap instr 遥测同源的环境字段（自动化判定可能基于其中任何一项），
    # 失败时输出便于与真实浏览器比对：焦点/可见性是 Xvfb 环境最常见的差异点。
    try:
        profile = driver.execute_script("""
            const i = navigator;
            return JSON.stringify({
                webdriver: i.webdriver, hasFocus: document.hasFocus(),
                visibility: document.visibilityState,
                languages: i.languages, cores: i.hardwareConcurrency,
                memory: i.deviceMemory ?? null, plugins: i.plugins ? i.plugins.length : null,
                screen: [screen.width, screen.height, devicePixelRatio],
                viewport: [innerWidth, innerHeight],
                tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
                chromeRuntime: !!(window.chrome && window.chrome.runtime)
            });
        """)
        logger_adapter.warning("环境特征: %s", profile)
    except Exception:
        pass


def report_cap_failure(driver, logger_adapter, headline):
    # CAP 明确失败的完整诊断：__capEvents 区分「PoW 算完被拒（有 solve）」
    # 与「没算完（为空）」，console 错误补充组件自身的报错。
    logger_adapter.warning("%s", headline)
    events = read_cap_events(driver)
    logger_adapter.warning("Cap 事件: %s", events if events is not None else "读取失败")
    drain_cap_console_errors(driver, logger_adapter)
    log_environment_profile(driver, logger_adapter)


def _cap_human_move(driver, times=3):
    """点击验证按钮前产生少量真实鼠标移动。

    Cap 会采集行为特征：零鼠标位移的点击容易被判定为脚本触发，表现为组件
    能点到、随后消失，但 PoW 结果不被服务端接受、弹窗状态不变。
    这里只在页面空白区域做小幅移动，不点击任何元素。
    """
    from selenium.webdriver.common.action_chains import ActionChains
    try:
        body = driver.find_element("tag name", "body")
        # 落点按窗口尺寸动态取页面中下部：避开顶部导航栏（hover 到导航项可能弹出
        # 下拉菜单遮挡签到弹窗与 Cap 组件）。用相对比例而非固定坐标，
        # 避免换窗口尺寸后坐标落到视口之外。
        try:
            size = driver.get_window_size()
            width, height = int(size.get("width", 1260)), int(size.get("height", 900))
        except Exception:
            width, height = 1260, 900
        # move_to_element_with_offset 的偏移若超出 body 的可视尺寸，鼠标会落到
        # 元素外、轨迹等于没动。取 body 与窗口的较小值作为可用范围。
        try:
            rect = body.rect or {}
            body_w = int(rect.get("width") or 0)
            body_h = int(rect.get("height") or 0)
        except Exception:
            body_w = body_h = 0
        span_w = min(width, body_w) if body_w > 0 else width
        span_h = min(height, body_h) if body_h > 0 else height
        for _ in range(times):
            x = random.randint(int(span_w * 0.25), max(int(span_w * 0.25) + 1, int(span_w * 0.70)))
            y = random.randint(int(span_h * 0.45), max(int(span_h * 0.45) + 1, int(span_h * 0.75)))
            ActionChains(driver).move_to_element_with_offset(body, x, y).perform()
            time.sleep(random.uniform(0.08, 0.22))
    except Exception:
        pass


def click_cap_trigger_with_pointer(driver, wait_seconds, logger_adapter):
    """用真实输入事件点击 Cap 验证组件的触发按钮。

    cap-widget 是自定义元素 + open shadow DOM，触发按钮位于 shadowRoot 的
    .captcha-trigger，点击后才开始 PoW 计算；widget 就绪前带 disabled 属性。
    不能用 JS click：零鼠标位移的合成点击会被 Cap 判定为脚本行为，
    PoW 结果不被服务端接受。ActionChains 走浏览器输入管线，与真人点击等价；
    W3C 元素原点的偏移相对元素可视中心点，先换算触发按钮中心相对 widget 中心。
    """
    from selenium.webdriver.common.action_chains import ActionChains
    By = import_selenium_modules()['By']
    deadline = time.time() + wait_seconds
    last_state = "init"
    while time.time() < deadline:
        try:
            widgets = driver.find_elements(By.CSS_SELECTOR, "cap-widget")
        except Exception:
            widgets = []
        for widget in widgets:
            try:
                state = driver.execute_script(CAP_TRIGGER_POINT_JS, widget)
            except Exception:
                continue
            if isinstance(state, str) and not state.startswith("{"):
                # 状态字符串：no-shadow-root / no-trigger / disabled / hidden
                last_state = state
                continue
            try:
                target = json.loads(state)
                offset_x = int(round(target["x"] - target["hostX"]))
                offset_y = int(round(target["y"] - target["hostY"]))
                ActionChains(driver).move_to_element_with_offset(
                    widget, offset_x, offset_y).click().perform()
            except Exception:
                continue
            logger_adapter.info("已用真实输入事件点击 Cap 触发按钮，等待 PoW 计算")
            return True
        time.sleep(0.4)
    logger_adapter.warning("未点击到 Cap 触发按钮（最后状态: %s）", last_state)
    return False


def attempt_cap_verification(driver, completed, logger_adapter, *,
                             completion_timeout=120, trigger_timeout=10, poll_interval=2):
    """无人值守尝试完成 Cap 人机验证，返回页面确认结果，未完成返回 None。

    只做环境正确性修正：注入事件监听、限制 solver 线程数、真实鼠标位移与
    真实输入点击。PoW 计算与服务端校验全部由 Cap 组件自身完成，不伪造、
    不重放验证结果。上游实测 PoW 加领取约 13~35 秒，确认窗口放宽到 120 秒，
    等待期间周期采样 __capEvents 与 console 错误用于诊断。
    """
    install_cap_event_listeners(driver)
    try:
        # 记录自动化特征实测值：instr_blocked 时用于确认 navigator.webdriver 是否暴露
        webdriver_flag = driver.execute_script("return navigator.webdriver")
        logger_adapter.info("navigator.webdriver=%s", webdriver_flag)
    except Exception:
        pass
    # 默认 solver 数可能占满全部核心，让 instrumentation 脚本抢不到 CPU
    # 而在 20 秒内无法应答（instr_timeout），限制为 2 个 worker。
    try:
        driver.execute_script(CAP_WORKER_COUNT_JS)
    except Exception:
        pass
    _cap_human_move(driver)
    if not click_cap_trigger_with_pointer(driver, trigger_timeout, logger_adapter):
        report_cap_failure(driver, logger_adapter, "无人值守未点击到 Cap 触发按钮")
        return None
    deadline = time.time() + completion_timeout
    last_events = None
    while True:
        try:
            outcome = completed(driver)
        except Exception:
            report_cap_failure(driver, logger_adapter, "CAP 验证等待期间出现明确失败")
            raise
        if outcome:
            return outcome
        if time.time() >= deadline:
            break
        time.sleep(poll_interval)
        events = read_cap_events(driver)
        if events != last_events:
            logger_adapter.info("Cap 事件采样: %s", events)
            last_events = events
        drain_cap_console_errors(driver, logger_adapter)
    report_cap_failure(driver, logger_adapter, "Cap PoW 未能在确认窗口内完成")
    return None


def requires_human_verification(driver):
    modules = import_selenium_modules()
    By, EC = modules['By'], modules['EC']
    title = (By.XPATH, "//*[normalize-space(.)='人机验证' and not(*[normalize-space(.)='人机验证'])]")
    widget = (By.CSS_SELECTOR, "cap-widget, iframe[id^='tcaptcha_iframe']")
    return EC.any_of(EC.visibility_of_any_elements_located(title),
                     EC.visibility_of_any_elements_located(widget))(driver)


def wait_for_human(driver, condition, manual_timeout, logger_adapter, action):
    if manual_timeout <= 0:
        raise CheckInManualVerification(f"{action}需要人工验证，请在雨云网页完成验证")
    logger_adapter.info("%s需要人工验证，请在当前 Chrome 窗口操作，最多等待 %s 秒", action, manual_timeout)
    modules = import_selenium_modules()
    try:
        return modules['WebDriverWait'](driver, manual_timeout).until(condition)
    except modules['TimeoutException']:
        raise CheckInManualVerification(f"{action}等待人工验证超时，页面尚未确认完成") from None


def log_reward_modal_diagnostics(driver, logger_adapter):
    """选择奖励超时时的结构诊断，返回弹窗标题文案（读取失败返回 None）。

    前置条件（绑定/实名）只体现在弹窗标题，选项文案变化也会导致匹配失败；
    不输出这些内容就无法区分「弹窗没打开」「选项不匹配」和「需前置条件」。
    仅输出签到弹窗内的提示文案，不含请求参数。
    """
    By = import_selenium_modules()['By']
    title_text = None
    try:
        modals = driver.find_elements(By.CSS_SELECTOR, ".daily-check-in-modal")
        logger_adapter.warning("奖励选择超时诊断: 弹窗数量=%d", len(modals))
        for title in driver.find_elements(
                By.CSS_SELECTOR,
                ".daily-check-in-modal .daily-check-in__title, .daily-check-in-modal h4"):
            text = " ".join((title.text or "").split())
            if text and title_text is None:
                title_text = text
                logger_adapter.warning("弹窗标题: [%s]", text[:40])
        options = []
        for option in driver.find_elements(
                By.CSS_SELECTOR, ".daily-check-in-modal button.daily-check-in__reward"):
            try:
                state = ("显示" if option.is_displayed() else "隐藏",
                         "启用" if option.is_enabled() else "禁用")
                aria = option.get_dom_attribute("aria-disabled")
                if aria is not None:
                    state = state + (f"aria-disabled={aria}",)
                options.append(f"[{' '.join(state)}] {' '.join((option.text or '').split())[:24]}")
            except Exception:
                options.append("[读取失败]")
        logger_adapter.warning("奖励选项: %s", "; ".join(options) if options else "未找到")
    except Exception as diag_error:
        logger_adapter.warning("奖励选择诊断失败: %s", type(diag_error).__name__)
    return title_text


def check_in_daily_reward(driver, wait, logger_adapter, *, manual_timeout=0,
                          confirmation_timeout=60, cap_timeout=120):
    from selenium.common.exceptions import StaleElementReferenceException

    modules = import_selenium_modules()
    EC, By = modules['EC'], modules['By']
    TimeoutException = modules['TimeoutException']
    WebDriverWait = modules['WebDriverWait']

    task_locator = (By.CSS_SELECTOR, "button.daily-check-in-task")
    reward_locator = (By.CSS_SELECTOR,
                      ".daily-check-in-modal button.daily-check-in__reward:has(.daily-check-in__icon--point)")
    completed_dialog = EC.visibility_of_any_elements_located(
        (By.XPATH, "//*[@role='dialog']//h4[normalize-space(.)='今日已签到']")
    )
    completed_reward = EC.visibility_of_any_elements_located(
        (By.CSS_SELECTOR, ".daily-check-in-modal .daily-check-in__status")
    )

    def read_task(current_driver):
        try:
            for task in current_driver.find_elements(*task_locator):
                if task.is_displayed():
                    label = " ".join(task.text.split())
                    if "需绑定" in label or "未绑定" in label:
                        raise CheckInBindingRequired("每日签到需绑定账号，请在雨云网页按提示完成绑定")
                    return task, label
        except StaleElementReferenceException:
            pass
        return None, ""

    def ready_task(current_driver):
        task, label = read_task(current_driver)
        if label.endswith(("已完成", "今日已签到")):
            return "already"
        if task and task.is_enabled() and task.get_dom_attribute("aria-disabled") != "true":
            return task
        return False

    def completed(current_driver):
        try:
            if any(status.text.startswith("已领取") for status in (completed_reward(current_driver) or ())):
                return "confirmed"
            if completed_dialog(current_driver):
                return "already"
            _, label = read_task(current_driver)
            if label.endswith("今日已签到"):
                return "already"
            if label.endswith("已完成"):
                return "confirmed"
        except StaleElementReferenceException:
            pass
        return False

    def already_signed_in():
        logger_adapter.info("今日已签到")
        return DailyReward(wait_for_reward_points(wait), already_signed_in=True)

    task = wait.until(ready_task, "找不到可操作的「每日签到」入口或签到状态")
    if task == "already":
        return already_signed_in()
    task.click()

    def clickable_reward(current_driver):
        try:
            for option in current_driver.find_elements(*reward_locator):
                if not option.is_displayed() or not option.is_enabled():
                    continue
                if option.get_dom_attribute("aria-disabled") == "true":
                    continue
                # 同一弹窗可能有多个积分档位，不能把「1,500 积分」当成「500 积分」。
                # 实站按钮文案带说明（2026-12-13 实测「500 积分 可提现或抵扣续费」），
                # 只要求以「500 积分」开头且其后是空白或结尾，说明文字不参与匹配。
                if re.match(r"(?:领取\s*)?\+?\s*500\s*积分(?:\s|$)", option.text.strip()):
                    return option
        except StaleElementReferenceException:
            pass
        return False

    try:
        reward = wait.until(lambda current_driver: completed(current_driver) or clickable_reward(current_driver),
                            "签到弹窗中的 500 积分奖励不可领取")
    except TimeoutException:
        title = log_reward_modal_diagnostics(driver, logger_adapter)
        if title and any(keyword in title for keyword in ("绑定", "实名")):
            # 前置条件未满足时重试不会改变结果，直接给出不可重试的明确结论
            raise CheckInBindingRequired(
                f"每日签到需完成前置条件：{title[:30]}，请在雨云网页按提示完成") from None
        raise
    if isinstance(reward, str):
        return already_signed_in()

    previous_points = read_reward_points(driver)
    network = CheckInNetworkLog(driver, logger_adapter)

    def observed_completion(current_driver):
        network.poll()
        result = completed(current_driver)
        if not result and network.cap_denial:
            raise CheckInAccessDenied(network.cap_denial)
        return result

    def observe(current_driver):
        result = observed_completion(current_driver)
        if result:
            return result
        if requires_human_verification(current_driver):
            return "manual"
        return False

    logger_adapter.info("选择签到积分奖励")
    reward.click()
    try:
        outcome = WebDriverWait(driver, confirmation_timeout).until(observe)
    except TimeoutException:
        outcome = observe(driver)
        if not outcome and network.requests:
            try:
                outcome = wait.until(observe)
            except TimeoutException:
                outcome = observe(driver)
        if not outcome:
            if network.requests:
                raise CheckInRequestPending("浏览器未能确认请求结果，页面尚未确认签到成功") from None
            failure = network.failure
            if failure:
                raise CheckInUnconfirmed(f"{failure}，页面尚未确认签到成功") from None
            if not network.available:
                raise CheckInUnconfirmed("浏览器未能确认请求结果，页面尚未确认签到成功") from None
            logger_adapter.info("刷新积分页，重新确认今日签到状态")
            driver.refresh()
            try:
                outcome = wait.until(completed)
            except TimeoutException:
                raise CheckInUnconfirmed("刷新后仍未确认签到成功") from None

    if outcome == "manual":
        if manual_timeout <= 0:
            # 无人值守（CI/无头）：不再直接退出「签到需人工验证」，按环境修正
            # 自行尝试完成 Cap。失败时已附带 __capEvents 与 console 错误，
            # 干净升级为人工验证报告；本地可见 Chrome 的人工接手保留为兜底
            # （下方 manual_timeout > 0 分支）。
            attempted = attempt_cap_verification(
                driver, observed_completion, logger_adapter,
                completion_timeout=cap_timeout, trigger_timeout=min(10, cap_timeout))
            if attempted:
                outcome = attempted
            else:
                message = "无人值守完成 Cap 验证失败，签到需要人工验证，请在雨云网页完成验证"
                failure = network.failure or network.cap_denial
                if failure:
                    message = f"{message}，{failure}"
                raise CheckInManualVerification(message) from None
        else:
            try:
                outcome = wait_for_human(driver, observed_completion, manual_timeout, logger_adapter, "签到")
            except CheckInManualVerification as error:
                if network.failure:
                    raise CheckInManualVerification(f"{error}，{network.failure}") from None
                raise
    if outcome == "already":
        return already_signed_in()

    try:
        WebDriverWait(driver, 2).until(network.finish)
    except TimeoutException:
        for request in network.requests.values():
            logger_adapter.info("%s响应尚未读完，HTTP %s", request.label, request.status or "未知")
    logger_adapter.info("页面已确认签到完成")
    return DailyReward(wait_for_reward_points(wait, previous_points))


def read_reward_points(driver):
    By = import_selenium_modules()['By']
    points_heading = "//h3[.//a[contains(@href, '/account/reward/withdraw')]]"
    for heading in driver.find_elements(By.XPATH, points_heading):
        match = re.match(r"\s*([0-9][0-9,]*)\s*分", heading.text)
        if match:
            return int(match[1].replace(",", ""))
    return None

def wait_for_reward_points(wait, previous_points=None):
    TimeoutException = import_selenium_modules()['TimeoutException']

    def updated_balance(driver):
        points = read_reward_points(driver)
        # 用元组区分零积分和 WebDriverWait 的未就绪状态。
        return (points,) if points is not None and points != previous_points else False

    try:
        points, = wait.until(updated_balance)
        return points
    except TimeoutException:
        return None

def save_cookies(driver, account_id):
    if not account_id:
        return
    os.makedirs("temp/cookies", exist_ok=True)
    account_hash = hashlib.md5(account_id.encode()).hexdigest()[:16]
    cookie_path = os.path.join("temp", "cookies", f"{account_hash}.json")
    
    try:
        cookies = driver.get_cookies()
        with open(cookie_path, 'w', encoding='utf-8') as f:
            json.dump(cookies, f, ensure_ascii=False)
        logger.info("Cookie 已保存到本地")
    except Exception as e:
        logger.warning(f"保存 Cookie 失败: {e}")

def load_cookies(driver, account_id):
    if not account_id:
        return False
    account_hash = hashlib.md5(account_id.encode()).hexdigest()[:16]
    cookie_path = os.path.join("temp", "cookies", f"{account_hash}.json")
    
    if not os.path.exists(cookie_path):
        logger.info("未找到本地 Cookie，将使用账号密码登录")
        return False
    
    try:
        with open(cookie_path, 'r', encoding='utf-8') as f:
            cookies = json.load(f)
        
        driver.get("https://app.rainyun.com/")
        time.sleep(1)
        
        for cookie in cookies:
            if 'expiry' in cookie:
                cookie['expiry'] = int(cookie['expiry'])
            try:
                driver.add_cookie(cookie)
            except Exception:
                pass
        
        logger.info("已加载本地 Cookie")
        return True
    except Exception as e:
        logger.warning(f"加载 Cookie 失败: {e}")
        return False

def run_checkin(account_user=None, account_pwd=None):
    modules = import_selenium_modules()
    By = modules['By']
    EC = modules['EC']
    WebDriverWait = modules['WebDriverWait']
    TimeoutException = modules['TimeoutException']
    
    current_user = account_user or user
    current_pwd = account_pwd or pwd
    driver = None
    retry_stats = {'count': 0}

    masked_user = f"{current_user[:1]}***{current_user[-2:] if len(current_user) > 3 else current_user}"
    
    class PrefixAdapter(logging.LoggerAdapter):
        def process(self, msg, kwargs):
            return '[%s] %s' % (self.extra['prefix'], msg), kwargs

    logger_adapter = PrefixAdapter(logger, {'prefix': masked_user})
    
    try:
        logger_adapter.info(f"开始执行签到任务...")
        
        logger_adapter.info("启动独立 Chrome 会话")
        headless = resolve_headless_mode(logger_adapter)
        # 无人值守（CI/无头）没有可接手的人：等待人工之前先自行尝试完成 Cap。
        unattended = headless or os.getenv("GITHUB_ACTIONS", "").lower() == "true"
        manual_timeout = 0 if unattended else int(os.getenv("MANUAL_VERIFICATION_TIMEOUT", "180"))
        driver = init_selenium(headless=headless)

        wait = WebDriverWait(driver, timeout)
        
        load_cookies(driver, current_user)
        logger_adapter.info("正在跳转积分页...")
        driver.get("https://app.rainyun.com/account/reward/earn")
        time.sleep(3)
        
        if "/auth/login" in driver.current_url:
            logger_adapter.info("Cookie 已失效，使用账号密码登录")
            
            try:
                username = wait.until(EC.visibility_of_element_located((By.NAME, 'login-field')))
                password = wait.until(EC.visibility_of_element_located((By.NAME, 'login-password')))
                login_button = wait.until(EC.visibility_of_element_located((By.XPATH,
                    '//*[@id="app"]/div[1]/div[1]/div/div[2]/fade/div/div/span/form/button')))
                username.send_keys(current_user)
                password.send_keys(current_pwd)
                login_button.click()
            except TimeoutException:
                logger_adapter.error("页面加载超时")
                return {
                    'status': False, 'msg': '页面加载超时', 'points': 0,
                    'username': masked_user,
                    'retries': retry_stats['count']
                }
            
            def account_page(browser):
                return urlsplit(browser.current_url).path.startswith(("/dashboard", "/account"))

            def login_outcome(browser):
                if account_page(browser):
                    return "authenticated"
                if requires_human_verification(browser):
                    return "manual"
                return False

            try:
                login_result = wait.until(login_outcome)
            except TimeoutException:
                raise CheckInUnconfirmed("登录后未进入账户页") from None
            if login_result == "manual":
                wait_for_human(driver, account_page, manual_timeout, logger_adapter, "登录")
            logger_adapter.info("登录成功！")
            save_cookies(driver, current_user)
        else:
            logger_adapter.info("Cookie 有效，免密登录成功！")
        
        if "/account/reward/earn" not in driver.current_url:
            driver.get("https://app.rainyun.com/account/reward/earn")

        dismiss_modal_confirm(driver, timeout)
        dismiss_modal_confirm(driver, timeout)

        reward = check_in_daily_reward(driver, wait, logger_adapter, manual_timeout=manual_timeout)
        # 积分不打印到日志（公开可见），仅通过通知渠道发送
        logger_adapter.info("签到任务执行成功！")
        return {
            'status': True,
            'msg': '今日已签到' if reward.already_signed_in else '签到领取已确认',
            'points': reward.points,
            'username': masked_user,
            'retries': retry_stats['count']
        }
            
    except CheckInUnconfirmed as e:
        logger_adapter.error("签到任务执行失败：%s", e)
        return {
            'status': False, 'msg': str(e), 'points': 0,
            'username': masked_user, 'retries': retry_stats['count'], 'retryable': e.retryable,
        }
    except Exception as e:
        logger_adapter.error(f"签到任务执行失败: {e}")
        import traceback
        logger_adapter.error(f"详细错误信息: {traceback.format_exc()}")
        return {
            'status': False,
            'msg': f'执行异常: {str(e)[:50]}...',
            'points': 0,
            'username': masked_user,
            'retries': retry_stats['count']
        }
    finally:
        if driver is not None:
            try:
                logger_adapter.info("正在关闭 WebDriver...")
                try:
                    driver.quit()
                    logger_adapter.info("WebDriver 已安全关闭")
                except Exception as e:
                    logger_adapter.error(f"关闭 WebDriver 时出错: {e}")
                
                time.sleep(1)
                
                try:
                    if hasattr(driver, 'service') and driver.service.process:
                        process = driver.service.process
                        pid = process.pid
                        
                        if os.name == 'posix' and pid:
                            try:
                                subprocess.run(['pkill', '-9', '-P', str(pid)], stderr=subprocess.DEVNULL)
                            except Exception:
                                pass

                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                            logger_adapter.info(f"已终止 ChromeDriver 进程 (PID: {pid})")
                except Exception as e:
                    logger_adapter.debug(f"清理 ChromeDriver 进程时出错: {e}")
                        
            except Exception as e:
                logger_adapter.error(f"WebDriver 清理过程出现异常: {e}")
        
        try:
            unload_selenium_modules()
        except:
            pass

def parse_accounts():
    usernames_raw = os.getenv("RAINYUN_USER", "").replace("\r\n", "\n").replace("\r", "\n")
    passwords_raw = os.getenv("RAINYUN_PASS", "").replace("\r\n", "\n").replace("\r", "\n")
    
    usernames = [u for u in usernames_raw.split("\n") if u.strip()]
    passwords = [p for p in passwords_raw.split("\n") if p.strip()]
    
    if len(usernames) != len(passwords):
        logger.warning("用户名和密码数量不匹配，只使用匹配的部分")
        min_len = min(len(usernames), len(passwords))
        usernames = usernames[:min_len]
        passwords = passwords[:min_len]
    
    accounts = [(u.strip(), p.strip()) for u, p in zip(usernames, passwords) if u.strip() and p.strip()]
    
    if not accounts:
        single_user = os.getenv("RAINYUN_USER", "username")
        single_pwd = os.getenv("RAINYUN_PASS", "password")
        accounts = [(single_user, single_pwd)]
    
    logger.info(f"检测到 {len(accounts)} 个账号")
    for i, (username, _) in enumerate(accounts, 1):
        masked_user = f"{username[:1]}***{username[-2:] if len(username) > 3 else username}"
        logger.info(f"账号 {i}: {masked_user}")
    
    return accounts

def run_all_accounts():
    import concurrent.futures

    max_retries = int(os.getenv("CHECKIN_MAX_RETRIES") or os.getenv("MAX_RETRIES") or "2")
    max_workers = int(os.getenv("MAX_WORKERS", "3"))
    stagger_delay = int(os.getenv("MAX_DELAY", "15"))
    
    accounts = parse_accounts()
    results = {}
    
    for i, (username, password) in enumerate(accounts):
        results[username] = {
            'password': password,
            'result': None,
            'retry_count': 0,
            'index': i + 1
        }
    
    pending_accounts = list(accounts)
    current_attempt = 0
    
    while pending_accounts and current_attempt <= max_retries:
        if current_attempt == 0:
            logger.info(f"========== 开始执行签到任务（共 {len(pending_accounts)} 个账号，并发数: {max_workers}） ==========")
        else:
            logger.info(f"========== 第 {current_attempt} 次重试（共 {len(pending_accounts)} 个失败账号） ==========")
        
        failed_accounts = []
        future_to_account = {}
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            for i, (username, password) in enumerate(pending_accounts):
                if i > 0 and stagger_delay > 0:
                     lower_bound = 5
                     upper_bound = max(5, stagger_delay)
                     actual_delay = random.randint(lower_bound, upper_bound)
                     logger.info(f"随机等待 {actual_delay} 秒后启动下一个账号任务...")
                     time.sleep(actual_delay)
                
                account_idx = results[username]['index']
                retry_info = f"（第 {results[username]['retry_count'] + 1} 次尝试）" if results[username]['retry_count'] > 0 else ""
                logger.info(f"========== 启动账号 {account_idx}/{len(accounts)} {retry_info} ==========")
                
                future = executor.submit(run_checkin, username, password)
                future_to_account[future] = username

            for future in concurrent.futures.as_completed(future_to_account):
                username = future_to_account[future]
                account_idx = results[username]['index']
                
                try:
                    result = future.result()
                    results[username]['result'] = result
                    
                    if result['status']:
                        logger.info(f"✅ 账号 {account_idx} {result['msg']}")
                    else:
                        logger.error(f"❌ 账号 {account_idx} 签到失败: {result['msg']}")
                        if not result.get('retryable', True):
                            continue
                        results[username]['retry_count'] += 1
                        if results[username]['retry_count'] <= max_retries:
                            failed_accounts.append((username, results[username]['password']))
                except Exception as e:
                    logger.error(f"❌ 账号 {account_idx} 执行异常: {e}")
                    results[username]['retry_count'] += 1
                    if results[username]['retry_count'] <= max_retries:
                        failed_accounts.append((username, results[username]['password']))

        pending_accounts = failed_accounts
        current_attempt += 1
        
        if pending_accounts:
            retry_wait = 60
            logger.info(f"等待 {retry_wait} 秒后开始重试 {len(pending_accounts)} 个失败账号...")
            time.sleep(retry_wait)
    
    final_results = [results[username]['result'] for username, _ in accounts]
    success_count = len([r for r in final_results if r and r['status']])
    
    retry_accounts = [(username, results[username]['retry_count']) for username, _ in accounts if results[username]['retry_count'] > 0]
    if retry_accounts:
        logger.info(f"重试统计: {len(retry_accounts)} 个账号进行了重试")
        for username, count in retry_accounts:
            masked_user = f"{username[:1]}***{username[-2:] if len(username) > 3 else username}"
            final_status = "成功" if results[username]['result'] and results[username]['result']['status'] else "失败"
            logger.info(f"  - {masked_user}: 重试 {count} 次, 最终{final_status}")
    
    failed_count = len(accounts) - success_count
    notify_only_failure = os.getenv("NOTIFY_ONLY_FAILURE", "false").lower() == "true"
    
    if accounts:
        if notify_only_failure and failed_count == 0:
            logger.info("所有账号签到成功，跳过推送通知（NOTIFY_ONLY_FAILURE=true）")
        else:
            try:
                import notify
                logger.info("正在发送通知...")
                
                notification_title = f"雨云签到: {success_count}/{len(accounts)} 成功"
                notification_content = f"雨云自动签到结果汇总：\n\n总账户数: {len(accounts)}\n成功账户数: {success_count}\n失败账户数: {failed_count}\n\n详细结果：\n"
                
                for i, result in enumerate(final_results, 1):
                    if result:
                        if result['status']:
                            points = result['points']
                            balance = f"积分 {points}" if points is not None else "积分暂未读取"
                            notification_content += f"\n{i}. {result['username']}: ✅ {result['msg']} - {balance}"
                        else:
                            notification_content += f"\n{i}. {result['username']}: ❌ 失败 - {result['msg']}"
                
                notify.send(notification_title, notification_content)
            except Exception as e:
                logger.warning(f"发送通知失败: {e}")
    
    logger.info("任务完成，执行最终清理...")
    cleanup_zombie_processes()
    
    return bool(accounts) and failed_count == 0


if __name__ == "__main__":
    timeout = int(os.getenv("TIMEOUT", "15000")) // 1000
    max_delay = int(os.getenv("MAX_DELAY", "5"))
    
    user = os.getenv("RAINYUN_USER", "username").split("|")[0]
    pwd = os.getenv("RAINYUN_PASS", "password").split("|")[0]
    
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
    logger = logging.getLogger(__name__)

    ver = "2.7"
    logger.info("------------------------------------------------------------------")
    logger.info(f"雨云自动签到工作流 v{ver}")
    logger.info("------------------------------------------------------------------")
    
    setup_sigchld_handler()
    cleanup_zombie_processes()
    
    sys.exit(0 if run_all_accounts() else 1)
