"""Lightweight native Chrome CDP driver without ChromeDriver or Selenium.

Launches the native Chrome binary directly and communicates over Chrome
DevTools Protocol (CDP) via a pure-stdlib WebSocket client without calling
``Runtime.enable``, avoiding ``cdc_``/``$cdc_``, ``UtilityScript.``, and
DevTools console formatting automation markers while dispatching trusted pointer
events via ``Input.dispatchMouseEvent``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


class BrowserError(Exception):
    """Base exception for native CDP browser driver errors."""


class BrowserTimeoutError(BrowserError):
    """Raised when a browser wait or CDP operation times out."""


class StaleElementError(BrowserError):
    """Raised when a DOM element is detached or no longer resolvable."""


class NoSuchElementError(BrowserError):
    """Raised when an element lookup finds no matching node."""


class By:
    """Locator strategies compatible with standard WebDriver callers."""

    ID = "id"
    NAME = "name"
    TAG_NAME = "tag name"
    CSS_SELECTOR = "css selector"
    XPATH = "xpath"


class BrowserWait:
    """Poll a condition until it returns a truthy value or expires."""

    def __init__(self, driver: Any, timeout: float, poll_frequency: float = 0.2):
        self.driver = driver
        self.timeout = max(0.0, float(timeout))
        self.poll_frequency = max(0.01, float(poll_frequency))

    def until(self, condition: Callable[[Any], Any], message: str = "") -> Any:
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                value = condition(self.driver)
                if value:
                    return value
            except NoSuchElementError:
                pass
            if time.monotonic() >= deadline:
                raise BrowserTimeoutError(message or "Timed out waiting for condition")
            time.sleep(self.poll_frequency)


class EC:
    """Expected-condition predicates matching Selenium's wait protocol."""

    @staticmethod
    def visibility_of_element_located(locator: tuple[str, str]):
        def _predicate(driver: Any):
            for el in driver.find_elements(*locator):
                try:
                    if el.is_displayed():
                        return el
                except StaleElementError:
                    continue
            return False

        return _predicate

    @staticmethod
    def element_to_be_clickable(locator: tuple[str, str]):
        def _predicate(driver: Any):
            for el in driver.find_elements(*locator):
                try:
                    if el.is_displayed() and el.is_enabled():
                        return el
                except StaleElementError:
                    continue
            return False

        return _predicate

    @staticmethod
    def visibility_of_any_elements_located(locator: tuple[str, str]):
        def _predicate(driver: Any):
            visible = []
            for el in driver.find_elements(*locator):
                try:
                    if el.is_displayed():
                        visible.append(el)
                except StaleElementError:
                    continue
            return visible if visible else False

        return _predicate

    @staticmethod
    def any_of(*conditions: Callable[[Any], Any]):
        def _predicate(driver: Any):
            for condition in conditions:
                try:
                    result = condition(driver)
                except (NoSuchElementError, StaleElementError):
                    result = False
                if result:
                    return result
            return False

        return _predicate


class _CDPWebSocket:
    """Minimal RFC 6455 WebSocket client for local ws://127.0.0.1 CDP endpoints."""

    def __init__(self, ws_url: str, on_message: Callable[[str], None], on_close: Callable[[], None]):
        parsed = urlsplit(ws_url)
        if parsed.scheme != "ws" or not parsed.hostname or not parsed.port:
            raise BrowserError(f"不支持的 CDP WebSocket 地址: {ws_url}")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((parsed.hostname, parsed.port), timeout=10.0)
        self._send_lock = threading.Lock()
        self._closed = False
        self._on_message = on_message
        self._on_close = on_close

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(request.encode("ascii"))

        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self._sock.recv(4096)
            if not chunk:
                self._sock.close()
                raise BrowserError("CDP WebSocket 握手失败：连接提前关闭")
            response += chunk
        status_line = response.split(b"\r\n", 1)[0]
        if b"101" not in status_line:
            self._sock.close()
            raise BrowserError(f"CDP WebSocket 握手失败: {status_line.decode('latin1', 'replace')}")

        # Trailing bytes after HTTP headers belong to the first WebSocket frame.
        header_end = response.index(b"\r\n\r\n") + 4
        self._prebuffer = bytearray(response[header_end:])
        self._sock.settimeout(None)

        self._reader = threading.Thread(target=self._read_loop, name="cdp-ws-reader", daemon=True)
        self._reader.start()

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        if self._prebuffer:
            take = min(n, len(self._prebuffer))
            buf.extend(self._prebuffer[:take])
            del self._prebuffer[:take]
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("CDP WebSocket 已断开")
            buf.extend(chunk)
        return bytes(buf)

    def _send_frame(self, opcode: int, data: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        with self._send_lock:
            if self._closed:
                raise BrowserError("CDP WebSocket 已关闭")
            self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_loop(self) -> None:
        fragments: list[bytes] = []
        try:
            while not self._closed:
                b1, b2 = self._recv_exact(2)
                fin = (b1 & 0x80) != 0
                opcode = b1 & 0x0F
                length = b2 & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._recv_exact(8))[0]
                if b2 & 0x80:
                    mask = self._recv_exact(4)
                    raw = self._recv_exact(length)
                    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(raw))
                else:
                    payload = self._recv_exact(length)

                if opcode == 0x8:  # Close
                    break
                if opcode == 0x9:  # Ping -> Pong
                    try:
                        self._send_frame(0xA, payload)
                    except OSError:
                        break
                    continue
                if opcode == 0xA:  # Pong
                    continue

                if opcode in (0x1, 0x2, 0x0):
                    fragments.append(payload)
                    if fin:
                        message = b"".join(fragments).decode("utf-8", "replace")
                        fragments.clear()
                        self._on_message(message)
        except (OSError, EOFError):
            pass
        finally:
            self._closed = True
            self._on_close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


class _CDPSession:
    """Thread-safe synchronous request/event multiplexer over a CDP WebSocket."""

    _MAX_LOG_ENTRIES = 5000

    def __init__(self, ws_url: str, target_id: str):
        self.target_id = target_id
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._perf_logs: list[dict[str, Any]] = []
        self._browser_logs: list[dict[str, Any]] = []
        self._load_event = threading.Event()
        self._closed = False
        self._ws = _CDPWebSocket(ws_url, self._handle_message, self._handle_close)

    def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        if "id" in msg:
            with self._lock:
                entry = self._pending.get(msg["id"])
            if entry is not None:
                event, box = entry
                box["response"] = msg
                event.set()
            return

        method = msg.get("method")
        if not method:
            return
        params = msg.get("params") or {}
        if method == "Page.loadEventFired":
            self._load_event.set()
        if method.startswith(("Network.", "Page.")):
            record = {
                "timestamp": time.time() * 1000.0,
                "message": json.dumps({
                    "message": {"method": method, "params": params},
                    "webview": self.target_id,
                }),
            }
            with self._lock:
                self._perf_logs.append(record)
                if len(self._perf_logs) > self._MAX_LOG_ENTRIES:
                    del self._perf_logs[: len(self._perf_logs) - self._MAX_LOG_ENTRIES]
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            raw_level = str(entry.get("level", "info")).lower()
            level = {"error": "SEVERE", "warning": "WARNING"}.get(raw_level, raw_level.upper())
            url = entry.get("url") or ""
            text = entry.get("text") or ""
            message = f"{url} - {text}" if url and text else (text or url)
            record = {
                "level": level,
                "message": message,
                "timestamp": entry.get("timestamp"),
            }
            with self._lock:
                self._browser_logs.append(record)
                if len(self._browser_logs) > self._MAX_LOG_ENTRIES:
                    del self._browser_logs[: len(self._browser_logs) - self._MAX_LOG_ENTRIES]

    def _handle_close(self) -> None:
        with self._lock:
            self._closed = True
            pending = list(self._pending.values())
        for event, box in pending:
            box.setdefault("error", BrowserError("CDP 会话已断开"))
            event.set()

    def call(self, method: str, params: Optional[dict[str, Any]] = None, timeout: float = 30.0) -> dict[str, Any]:
        event = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            if self._closed:
                raise BrowserError(f"CDP 会话已关闭，无法调用 {method}")
            self._next_id += 1
            cmd_id = self._next_id
            self._pending[cmd_id] = (event, box)

        try:
            self._ws.send_text(json.dumps({"id": cmd_id, "method": method, "params": params or {}}))
            if not event.wait(timeout):
                raise BrowserTimeoutError(f"CDP 调用超时: {method}")
            if "error" in box:
                raise box["error"]
            resp = box["response"]
            if "error" in resp:
                err = resp["error"]
                err_msg = str(err.get("message") or err)
                if any(hint in err_msg for hint in (
                    "No node with given id",
                    "Could not find node",
                    "Cannot find context",
                    "Object reference chain is too long",
                )):
                    raise StaleElementError(err_msg)
                raise BrowserError(f"CDP {method} 失败: {err_msg}")
            return resp.get("result") or {}
        finally:
            with self._lock:
                self._pending.pop(cmd_id, None)

    def drain_perf_logs(self) -> list[dict[str, Any]]:
        with self._lock:
            entries, self._perf_logs = self._perf_logs, []
            return entries

    def drain_browser_logs(self) -> list[dict[str, Any]]:
        with self._lock:
            entries, self._browser_logs = self._browser_logs, []
            return entries

    def close(self) -> None:
        self._ws.close()
        self._handle_close()


class NativeWebElement:
    """DOM element backed by CDP ``backendNodeId`` and trusted input events."""

    def __init__(self, driver: "NativeChromeDriver", backend_node_id: int):
        self._driver = driver
        self.backend_node_id = int(backend_node_id)

    def _eval(self, fn_body: str, *args: Any) -> Any:
        try:
            resolved = self._driver._session.call(
                "DOM.resolveNode", {"backendNodeId": self.backend_node_id}
            )
        except BrowserError as exc:
            raise StaleElementError(str(exc)) from None
        object_id = (resolved.get("object") or {}).get("objectId")
        if not object_id:
            raise StaleElementError("元素已脱离文档")
        try:
            cdp_args = [{"value": arg} for arg in args]
            res = self._driver._session.call(
                "Runtime.callFunctionOn",
                {
                    "objectId": object_id,
                    "functionDeclaration": f"function() {{ const el = this;\n{fn_body}\n}}",
                    "arguments": cdp_args,
                    "returnByValue": True,
                },
            )
            if "exceptionDetails" in res:
                text = _format_exception(res["exceptionDetails"])
                if "__STALE__" in text:
                    raise StaleElementError("元素已脱离文档")
                raise BrowserError(f"元素脚本执行失败: {text}")
            return (res.get("result") or {}).get("value")
        finally:
            self._driver._release_object(object_id)

    @property
    def text(self) -> str:
        val = self._eval(
            "if (!el.isConnected) throw new Error('__STALE__');"
            "return el.innerText ?? el.textContent ?? '';"
        )
        return val if isinstance(val, str) else ""

    def is_displayed(self) -> bool:
        return bool(self._eval(
            "if (!el.isConnected) throw new Error('__STALE__');"
            "if (typeof el.checkVisibility === 'function' && "
            "!el.checkVisibility({checkOpacity: false, checkVisibilityCSS: true})) return false;"
            "const r = el.getBoundingClientRect();"
            "return el.getClientRects().length > 0 && (r.width > 0 || r.height > 0);"
        ))

    def is_enabled(self) -> bool:
        return bool(self._eval(
            "if (!el.isConnected) throw new Error('__STALE__');"
            "return !el.disabled;"
        ))

    def get_dom_attribute(self, name: str) -> Optional[str]:
        return self._eval(
            "if (!el.isConnected) throw new Error('__STALE__');"
            "return el.getAttribute(arguments[0]);",
            name,
        )

    @property
    def rect(self) -> dict[str, float]:
        return self._eval(
            "if (!el.isConnected) throw new Error('__STALE__');"
            "const r = el.getBoundingClientRect();"
            "return {x: r.x, y: r.y, width: r.width, height: r.height};"
        )

    def click(self) -> None:
        point = self._eval(
            "if (!el.isConnected) throw new Error('__STALE__');"
            "el.scrollIntoView({block: 'center', inline: 'center'});"
            "const r = el.getBoundingClientRect();"
            "if (r.width <= 0 && r.height <= 0) return null;"
            "return {x: r.left + r.width / 2, y: r.top + r.height / 2};"
        )
        if not point:
            raise BrowserError("元素不可点击（尺寸为空）")
        self._driver.click_at(point["x"], point["y"])

    def send_keys(self, value: str) -> None:
        self._eval(
            "if (!el.isConnected) throw new Error('__STALE__');"
            "el.scrollIntoView({block: 'center', inline: 'center'});"
            "el.focus();"
        )
        self._driver._session.call("Input.insertText", {"text": str(value)})


def _format_exception(details: dict[str, Any]) -> str:
    exc = details.get("exception") or {}
    return str(exc.get("description") or details.get("text") or "JS execution error")


def find_chrome_binary() -> str:
    """Locate a native Google Chrome or Chromium executable."""
    for env_var in ("CHROME_BIN", "GOOGLE_CHROME_BIN"):
        configured = os.getenv(env_var)
        if configured:
            resolved = shutil.which(configured) or configured
            if os.path.isfile(resolved):
                return resolved
            raise BrowserError(f"{env_var} 指向的可执行文件不存在: {configured}")

    candidates = (
        ["chrome", "chrome.exe"]
        if os.name == "nt"
        else ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]
    )
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found

    static_paths: list[str] = []
    if os.name == "nt":
        for root_env in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
            root = os.getenv(root_env)
            if root:
                static_paths.append(os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"))
    elif sys.platform == "darwin":
        static_paths.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    else:
        static_paths.extend(["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium"])

    for path in static_paths:
        if os.path.isfile(path):
            return path

    raise BrowserError("未找到 Google Chrome 可执行文件，请安装 Chrome 或设置 CHROME_BIN")


def build_chrome_args(
    *,
    user_data_dir: str,
    headless: bool = True,
    proxy: Optional[str] = None,
    window_size: tuple[int, int] = (1260, 900),
) -> list[str]:
    """Build native Chrome launch flags matching real browser fingerprints."""
    width, height = window_size
    args = [
        "--remote-debugging-port=0",
        f"--user-data-dir={user_data_dir}",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-extensions",
        "--disable-plugins",
        # Keep navigator.webdriver === false (neither true nor undefined).
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
        "--lang=zh-CN",
        "--accept-lang=zh-CN,zh",
        # Cap's instrumentation runs in a hidden iframe; avoid background timer throttling.
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=CalculateNativeWinOcclusion",
        f"--window-size={width},{height}",
        "--window-position=0,0",
    ]
    if proxy:
        args.append(f"--proxy-server=http://{proxy}")
    if headless:
        args.append("--headless=new")
    args.append("about:blank")
    return args


def _read_devtools_port(user_data_dir: str, proc: subprocess.Popen, stderr_lines: list[str], timeout: float) -> int:
    """Wait for Chrome to advertise its local DevTools TCP port."""
    port_file = os.path.join(user_data_dir, "DevToolsActivePort")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            detail = " ".join(stderr_lines[-5:])
            raise BrowserError(f"Chrome 启动后提前退出 (code={proc.returncode}): {detail[:300]}")
        if os.path.isfile(port_file):
            try:
                with open(port_file, "r", encoding="utf-8") as fh:
                    first_line = fh.readline().strip()
                if first_line.isdigit():
                    return int(first_line)
            except OSError:
                pass
        for line in list(stderr_lines):
            match = re.search(r"ws://127\.0\.0\.1:(\d+)/", line)
            if match:
                return int(match.group(1))
        time.sleep(0.05)
    raise BrowserTimeoutError("等待 Chrome DevTools 端口超时")


class NativeChromeDriver:
    """Synchronous native Chrome driver using raw CDP over WebSocket."""

    _FIND_ELEMENTS_JS = """
        const by = arguments[0], value = arguments[1];
        if (by === 'css selector') return Array.from(document.querySelectorAll(value));
        if (by === 'id') {
            const el = document.getElementById(value);
            return el ? [el] : [];
        }
        if (by === 'name') return Array.from(document.querySelectorAll('[name="' + CSS.escape(value) + '"]'));
        if (by === 'tag name') return Array.from(document.getElementsByTagName(value));
        if (by === 'xpath') {
            const snap = document.evaluate(value, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
            const out = [];
            for (let i = 0; i < snap.snapshotLength; i++) {
                const node = snap.snapshotItem(i);
                if (node && node.nodeType === 1) out.push(node);
            }
            return out;
        }
        throw new Error('Unsupported locator: ' + by);
    """

    def __init__(self, *, proxy: Optional[str] = None, headless: bool = True, startup_timeout: float = 15.0):
        self.chrome_binary = find_chrome_binary()
        self._user_data_dir = tempfile.mkdtemp(prefix="rainyun_chrome_")
        self._proc: Optional[subprocess.Popen] = None
        self._session: Optional[_CDPSession] = None
        self._pointer_x = 200.0
        self._pointer_y = 200.0
        self._quit_done = False

        args = build_chrome_args(user_data_dir=self._user_data_dir, headless=headless, proxy=proxy)
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.PIPE,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        try:
            self._proc = subprocess.Popen([self.chrome_binary, *args], **popen_kwargs)
            stderr_lines: list[str] = []
            threading.Thread(
                target=self._drain_stderr,
                args=(self._proc.stderr, stderr_lines),
                name="chrome-stderr-drain",
                daemon=True,
            ).start()

            port = _read_devtools_port(self._user_data_dir, self._proc, stderr_lines, startup_timeout)
            page_target = self._wait_for_page_target(port, startup_timeout)
            self._session = _CDPSession(page_target["webSocketDebuggerUrl"], page_target["id"])

            # Do NOT call Runtime.enable: avoiding Runtime.enable keeps Error.prepareStackTrace
            # DevTools formatting inactive (cdp_console_trap remains false).
            self._session.call("Page.enable")
            self._session.call("Network.enable")
            self._session.call("Log.enable")
        except Exception:
            self.quit()
            raise

    @staticmethod
    def _drain_stderr(pipe: Any, lines: list[str]) -> None:
        if pipe is None:
            return
        try:
            for raw in iter(pipe.readline, b""):
                text = raw.decode("utf-8", "replace").strip()
                if text:
                    lines.append(text)
                    if len(lines) > 50:
                        del lines[: len(lines) - 50]
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    @staticmethod
    def _wait_for_page_target(port: int, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        url = f"http://127.0.0.1:{port}/json/list"
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=2.0) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                for target in targets:
                    if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                        return target
            except Exception:
                pass
            time.sleep(0.05)
        raise BrowserTimeoutError("等待 Chrome 页面目标就绪超时")

    def _release_object(self, object_id: str) -> None:
        if not object_id or self._session is None:
            return
        try:
            self._session.call("Runtime.releaseObject", {"objectId": object_id}, timeout=5.0)
        except Exception:
            pass

    def _wait_document_ready(self, timeout: float = 20.0, wait_load_event: bool = False) -> None:
        deadline = time.monotonic() + timeout
        if wait_load_event:
            self._session._load_event.wait(timeout=min(timeout, 15.0))
        while time.monotonic() < deadline:
            try:
                res = self._session.call(
                    "Runtime.evaluate",
                    {"expression": "document.readyState", "returnByValue": True},
                    timeout=5.0,
                )
                state = (res.get("result") or {}).get("value")
                if state == "complete":
                    return
            except Exception:
                pass
            time.sleep(0.05)

    def get(self, url: str) -> None:
        self._session._load_event.clear()
        res = self._session.call("Page.navigate", {"url": url}, timeout=30.0)
        error_text = res.get("errorText")
        if error_text and error_text != "net::ERR_ABORTED":
            raise BrowserError(f"页面导航失败 ({error_text}): {url}")
        self._wait_document_ready(wait_load_event=bool(res.get("loaderId")))

    def refresh(self) -> None:
        self._session._load_event.clear()
        self._session.call("Page.reload", {"ignoreCache": False}, timeout=30.0)
        self._wait_document_ready(wait_load_event=True)

    @property
    def current_url(self) -> str:
        res = self._session.call(
            "Runtime.evaluate",
            {"expression": "window.location.href", "returnByValue": True},
            timeout=10.0,
        )
        return str((res.get("result") or {}).get("value") or "")

    def execute_script(self, script: str, *args: Any) -> Any:
        win_res = self._session.call(
            "Runtime.evaluate",
            {"expression": "window", "returnByValue": False},
            timeout=15.0,
        )
        win_obj_id = (win_res.get("result") or {}).get("objectId")
        if not win_obj_id:
            raise BrowserError("无法获取 window 对象句柄")

        allocated_ids = [win_obj_id]
        cdp_args: list[dict[str, Any]] = []
        try:
            for arg in args:
                if isinstance(arg, NativeWebElement):
                    resolved = self._session.call("DOM.resolveNode", {"backendNodeId": arg.backend_node_id})
                    node_obj_id = (resolved.get("object") or {}).get("objectId")
                    if not node_obj_id:
                        raise StaleElementError("元素已脱离文档")
                    allocated_ids.append(node_obj_id)
                    cdp_args.append({"objectId": node_obj_id})
                else:
                    cdp_args.append({"value": arg})

            res = self._session.call(
                "Runtime.callFunctionOn",
                {
                    "objectId": win_obj_id,
                    "functionDeclaration": f"function() {{\n{script}\n}}",
                    "arguments": cdp_args,
                    "returnByValue": False,
                },
                timeout=30.0,
            )
            if "exceptionDetails" in res:
                raise BrowserError(f"脚本执行异常: {_format_exception(res['exceptionDetails'])}")

            remote = res.get("result") or {}
            rtype = remote.get("type")
            subtype = remote.get("subtype")
            if rtype == "undefined" or subtype == "null":
                return None
            if rtype in ("boolean", "number", "string"):
                return remote.get("value")

            res_obj_id = remote.get("objectId")
            if not res_obj_id:
                return remote.get("value")
            allocated_ids.append(res_obj_id)

            if subtype == "node":
                desc = self._session.call("DOM.describeNode", {"objectId": res_obj_id})
                backend_id = (desc.get("node") or {}).get("backendNodeId")
                if backend_id is None:
                    raise StaleElementError("无法描述返回的 DOM 节点")
                return NativeWebElement(self, backend_id)

            by_val = self._session.call(
                "Runtime.callFunctionOn",
                {
                    "objectId": res_obj_id,
                    "functionDeclaration": "function() { return this; }",
                    "returnByValue": True,
                },
                timeout=15.0,
            )
            return (by_val.get("result") or {}).get("value")
        finally:
            for obj_id in allocated_ids:
                self._release_object(obj_id)

    def find_elements(self, by: str, value: str) -> list[NativeWebElement]:
        win_res = self._session.call(
            "Runtime.evaluate",
            {"expression": "window", "returnByValue": False},
            timeout=15.0,
        )
        win_obj_id = (win_res.get("result") or {}).get("objectId")
        if not win_obj_id:
            return []

        allocated_ids = [win_obj_id]
        try:
            res = self._session.call(
                "Runtime.callFunctionOn",
                {
                    "objectId": win_obj_id,
                    "functionDeclaration": f"function() {{\n{self._FIND_ELEMENTS_JS}\n}}",
                    "arguments": [{"value": by}, {"value": value}],
                    "returnByValue": False,
                },
                timeout=15.0,
            )
            if "exceptionDetails" in res:
                raise BrowserError(f"查找元素失败: {_format_exception(res['exceptionDetails'])}")
            arr_obj_id = (res.get("result") or {}).get("objectId")
            if not arr_obj_id:
                return []
            allocated_ids.append(arr_obj_id)

            props = self._session.call(
                "Runtime.getProperties",
                {"objectId": arr_obj_id, "ownProperties": True},
                timeout=15.0,
            )
            items: list[tuple[int, str]] = []
            for prop in props.get("result") or []:
                name = prop.get("name", "")
                if not name.isdigit():
                    continue
                obj_id = (prop.get("value") or {}).get("objectId")
                if obj_id:
                    allocated_ids.append(obj_id)
                    items.append((int(name), obj_id))
            items.sort(key=lambda pair: pair[0])

            elements: list[NativeWebElement] = []
            for _, obj_id in items:
                try:
                    desc = self._session.call("DOM.describeNode", {"objectId": obj_id})
                    backend_id = (desc.get("node") or {}).get("backendNodeId")
                    if backend_id is not None:
                        elements.append(NativeWebElement(self, backend_id))
                except StaleElementError:
                    continue
            return elements
        finally:
            for obj_id in allocated_ids:
                self._release_object(obj_id)

    def find_element(self, by: str, value: str) -> NativeWebElement:
        elements = self.find_elements(by, value)
        if not elements:
            raise NoSuchElementError(f"未找到元素: ({by}, {value})")
        return elements[0]

    def get_window_size(self) -> dict[str, int]:
        dims = self.execute_script("return [window.outerWidth || 1260, window.outerHeight || 900];")
        if isinstance(dims, list) and len(dims) == 2:
            return {"width": int(dims[0]), "height": int(dims[1])}
        return {"width": 1260, "height": 900}

    def move_pointer(self, x: float, y: float, steps: int = 4) -> None:
        """Move pointer smoothly using native CDP Input.dispatchMouseEvent."""
        start_x, start_y = self._pointer_x, self._pointer_y
        steps = max(1, int(steps))
        for step in range(1, steps + 1):
            t = step / steps
            # Slight ease-out curve for realistic motion.
            eased = 1 - (1 - t) * (1 - t)
            cur_x = start_x + (x - start_x) * eased
            cur_y = start_y + (y - start_y) * eased
            self._session.call(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseMoved",
                    "x": round(cur_x, 2),
                    "y": round(cur_y, 2),
                    "pointerType": "mouse",
                },
            )
            if step < steps:
                time.sleep(random.uniform(0.015, 0.035))
        self._pointer_x, self._pointer_y = float(x), float(y)

    def click_at(self, x: float, y: float) -> None:
        """Move pointer to (x, y) and dispatch trusted left click events."""
        self.move_pointer(x, y, steps=4)
        time.sleep(random.uniform(0.03, 0.07))
        px, py = round(float(x), 2), round(float(y), 2)
        self._session.call(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": px,
                "y": py,
                "button": "left",
                "buttons": 1,
                "clickCount": 1,
                "pointerType": "mouse",
            },
        )
        time.sleep(random.uniform(0.04, 0.09))
        self._session.call(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": px,
                "y": py,
                "button": "left",
                "buttons": 0,
                "clickCount": 1,
                "pointerType": "mouse",
            },
        )

    def get_cookies(self) -> list[dict[str, Any]]:
        res = self._session.call("Network.getCookies", {})
        cookies = []
        for c in res.get("cookies") or []:
            item = {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ""),
                "path": c.get("path", "/"),
                "secure": bool(c.get("secure", False)),
                "httpOnly": bool(c.get("httpOnly", False)),
            }
            if c.get("sameSite") in ("Strict", "Lax", "None"):
                item["sameSite"] = c["sameSite"]
            expires = c.get("expires")
            if isinstance(expires, (int, float)) and expires > 0:
                item["expiry"] = int(expires)
            cookies.append(item)
        return cookies

    def add_cookie(self, cookie: dict[str, Any]) -> None:
        params: dict[str, Any] = {
            "name": cookie["name"],
            "value": cookie["value"],
            "path": cookie.get("path", "/"),
        }
        if cookie.get("domain"):
            params["domain"] = cookie["domain"]
        elif cookie.get("url"):
            params["url"] = cookie["url"]
        else:
            params["url"] = self.current_url

        if "secure" in cookie:
            params["secure"] = bool(cookie["secure"])
        if "httpOnly" in cookie:
            params["httpOnly"] = bool(cookie["httpOnly"])
        if cookie.get("sameSite") in ("Strict", "Lax", "None"):
            params["sameSite"] = cookie["sameSite"]
        expiry = cookie.get("expiry", cookie.get("expires"))
        if isinstance(expiry, (int, float)) and expiry > 0:
            params["expires"] = float(expiry)

        self._session.call("Network.setCookie", params)

    def execute_cdp_cmd(self, command: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return self._session.call(command, params or {})

    def get_log(self, log_type: str) -> list[dict[str, Any]]:
        if log_type == "performance":
            return self._session.drain_perf_logs()
        if log_type == "browser":
            return self._session.drain_browser_logs()
        return []

    def quit(self) -> None:
        if self._quit_done:
            return
        self._quit_done = True

        if self._session is not None:
            try:
                self._session.call("Browser.close", {}, timeout=2.0)
            except Exception:
                pass
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        if os.name == "posix":
                            try:
                                os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
                            except Exception:
                                self._proc.kill()
                        else:
                            self._proc.kill()
                        try:
                            self._proc.wait(timeout=2.0)
                        except Exception:
                            pass
            except Exception:
                pass
            self._proc = None

        if self._user_data_dir:
            shutil.rmtree(self._user_data_dir, ignore_errors=True)
