#!/usr/bin/env python3
"""TikTok Auto Boost (Rich UI Edition + Cloudflare Bypass via curl_cffi).

Built directly on the verified ProviderClient backend
(tikfollowers.com & tikfames.com), with:
- curl_cffi Chrome TLS/JA3 impersonation for Cloudflare edge requests
- Auto Cloudflare Turnstile clearance (x-human-check) refreshed on expiry/consumption via
  Chromium chạy headed trong Xvfb ẩn (Termux, miễn phí) / Chrome CDP / CapSolver / 2Captcha
- Public IP monitor per provider (Cloudflare /cdn-cgi/trace): auto refresh on expiry,
  session + clearance rebind when the IP changes
- Clean Rich table dashboard, no noisy debug logs
- Live streaming countdown bar
- Auto-detect username vs video link
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import queue
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from urllib.parse import quote, urlparse

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as cffi_requests
    from curl_cffi.const import CurlIpResolve
except ImportError:
    sys.stderr.write(
        "Thiếu thư viện 'curl_cffi'. Cài đặt bằng: pip install curl_cffi\n"
    )
    raise SystemExit(1)

try:
    from rich import box
    from rich.align import Align
    from rich.console import Console
    from rich.markup import escape
    from rich.panel import Panel
    from rich.progress import BarColumn, Progress, TextColumn, TimeRemainingColumn
    from rich.prompt import Prompt
    from rich.table import Table
    from rich.text import Text
except ImportError:
    sys.stderr.write("Thiếu thư viện 'rich'. Cài đặt bằng: pip install rich\n")
    raise SystemExit(1)


# ================= CONFIG =================

PROVIDERS = {
    "tikfollowers": ("TikFollowers", "https://tikfollowers.com"),
    "tikfames": ("TikFames", "https://tikfames.com"),
}
PROVIDER_HOSTS = {
    urlparse(base).hostname.lower()
    for _, base in PROVIDERS.values()
    if urlparse(base).hostname
}
DEFAULT_PROVIDER = "all"
STATE_FILE = "tik_state.json"
FOLLOWERS_FILE = "tik_followers.json"
DEFAULT_FILE = "tt.txt"
MAX_TRIES = 5
FOLLOWER_URL = "https://www.tiktok.com/@{user}"
FOLLOWER_IMPERSONATE = "chrome133a"
FOLLOWER_TIMEOUT = 15.0
FOLLOWER_TRIES = 3
FOLLOWER_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
    "sec-fetch-site": "none",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
    "upgrade-insecure-requests": "1",
}

HEADERS = {
    "content-type": "application/json",
    "x-requested-with": "XMLHttpRequest",
}

SERVICES = {
    "1": ("followers", "Followers", "account", "followers", "username"),
    "2": ("likes", "Likes", "video", "like", "aweme_id"),
    "3": ("views", "Views", "video", "video_views", "aweme_id"),
    "4": ("shares", "Shares", "video", "video_shares", "aweme_id"),
}
SERVICE_META = {
    "1": {"badge": "FLO", "emoji": "👥", "color": "#00bbf9", "unit": "fl"},
    "2": {"badge": "LIKE", "emoji": "❤️", "color": "#ff4d6d", "unit": "like"},
    "3": {"badge": "VIEW", "emoji": "👁️", "color": "#38b000", "unit": "view"},
    "4": {"badge": "SHAR", "emoji": "↗️", "color": "#ffd60a", "unit": "share"},
}
ALL_CHOICE = "5"
ACCOUNT_SERVICES = [k for k, v in SERVICES.items() if v[2] == "account"]
VIDEO_SERVICES = [k for k, v in SERVICES.items() if v[2] == "video"]

# ================= CLOUDFLARE CLEARANCE / IP CONFIG =================
#
# Live measurements (2026-12-25, curl_cffi 0.17.1, from a Vietnamese dual-stack network):
#  - GET https://tikfollowers.com/api/token?scope=tools and the same on tikfames.com:
#      200 {"token": ..., "scope": "tools", "expires_in": 1800}
#      header x-human-check: 0x4AAAAAAG_jpXIdDZYT0yVP   (Turnstile sitekey)
#      set-cookie: request_binding=...; Path=/api; Max-Age=604800
#  - The request token is bound to the request_binding cookie: a token obtained in
#    session A is rejected in session B with 401 {"code":"token_invalid"}.
#  - POST /api/search and /api/process without a valid x-human-check token:
#      403 {"code":"human_check", ...} + header x-human-check: <sitekey>.
#  - POST /api/search from curl_cffi defaults (sec-fetch-site: none): 403 {"code":"cross_site"};
#    adding sec-fetch-site: same-origin reaches the human_check / token checks.
#  - Invalid request token: 401 {"code":"token_invalid"}; missing: 401 {"code":"token_missing"}.
#  - Website JS (tikfollowers.com/_astro/exvef63p.js and mfep89sl.js, same bundles on tikfames.com):
#      turnstile.render(el, {sitekey: <x-human-check value>, action: "api", ...})
#      token is sent as header X-Human-Check; a response header X-Human-Again means the
#      same token stays usable for the next call. 403 human_check/token_* trigger a retry
#      after solving/refreshing the token. Turnstile tokens live 300 s (Cloudflare).
TURNSTILE_ACTION = "api"
TURNSTILE_SITEKEY_FALLBACK = {
    "tikfollowers": "0x4AAAAAAG_jpXIdDZYT0yVP",
    "tikfames": "0x4AAAAAAG_jpXIdDZYT0yVP",
}
TURNSTILE_TOKEN_TTL = 240.0  # safety margin below Cloudflare's 300 s token lifetime

TOOL_PAGES = {
    "followers": "/free-tiktok-followers",
    "like": "/free-tiktok-like",
    "video_views": "/free-tiktok-video-views",
    "video_shares": "/free-tiktok-video-shares",
}

IP_CHECK_TTL = 60.0        # seconds between public IP re-checks
IP_MONITOR_INTERVAL = 15.0  # how often the background monitor wakes up

SOLVER_PROVIDERS = {
    "capsolver": {"base": "https://api.capsolver.com", "task_type": "AntiTurnstileTaskProxyLess", "action_path": ("metadata", "action")},
    "2captcha": {"base": "https://api.2captcha.com", "task_type": "TurnstileTaskProxyless", "action_path": ("action",)},
}
SOLVER_FATAL_CODES = {
    "ERROR_WRONG_USER_KEY",
    "ERROR_KEY_DOES_NOT_EXIST",
    "ERROR_KEY_DENIED_ACCESS",
    "ERROR_ZERO_BALANCE",
    "ERROR_ACCOUNT_SUSPENDED",
    "ERROR_IP_NOT_ALLOWED",
}

# Đo live 2026-12-25: Chrome Android thật (com.android.chrome) khi đang foreground mở
# được Turnstile "managed" (không cần bấm checkbox, ~10-12 giây, token x-human-check
# dùng được cho session curl_cffi riêng). Solver Chrome CDP nói chuyện qua DevTools
# Protocol (cổng mặc định 9222, thường đi qua `adb forward`).
CHROME_CDP_URL = "http://127.0.0.1:9222"
CHROME_SOLVE_TIMEOUT = 45.0
CHROME_LAUNCH_URL = "https://tikfollowers.com/free-tiktok-followers"
# Đo live 2026-12-26: Chrome Android 159.0.8154.112 với `--headless=new` trong
# /data/local/tmp/chrome-command-line vẫn bỏ qua cờ headless (activity
# ChromeTabbedActivity lên mResumedActivity, chiếm màn hình chính) => không dùng Android
# Chrome để chạy ẩn; muốn mở Chrome Android phải có --chrome-headed.
# Đường ẩn miễn phí đã đo live cùng ngày: Chromium 159.0.8154.112 của Termux/AntiGem
# chạy HEADED trong Xvfb 1366x900x24 (màn hình ảo hoàn toàn, app người dùng vẫn là
# mResumedActivity): UA Chrome desktop bình thường (không có HeadlessChrome),
# navigator.webdriver=false, visibilityState=visible; Turnstile tự giải ~22.8 giây,
# token x-human-check dài 752 ký tự. Cài trong Termux/AntiGem:
#   apt-get update && apt-get install -y chromium xorg-server-xvfb   (Termux: pkg install ...)
CHROMIUM_BIN_CANDIDATES = (
    "chromium-browser", "chromium", "google-chrome", "google-chrome-stable", "chrome",
    "chrome.exe", "msedge.exe", "chromium.exe",
)
CHROMIUM_XVFB_BIN_CANDIDATES = ("Xvfb",)
CHROMIUM_WINDOWS_REL_PATHS = (
    r"Google\Chrome\Application\chrome.exe",
    r"Google\Chrome Beta\Application\chrome.exe",
    r"Chromium\Application\chrome.exe",
    r"Microsoft\Edge\Application\msedge.exe",
)
CHROMIUM_XVFB_SCREEN = "1366x900x24"
CHROMIUM_WINDOW_SIZE = "1280,800"
CHROME_TURNSTILE_SCRIPT = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"

BANNER_ART = r"""
  ██████╗ ██╗   ██╗ ██████╗
  ██╔══██╗██║   ██║██╔════╝
  ██║  ██║██║   ██║██║     
  ██║  ██║██║   ██║██║     
  ██████╔╝╚██████╔╝╚██████╗
  ╚═════╝  ╚═════╝  ╚═════╝
"""
GRADIENT_COLORS = [
    "#ff007f", "#ff4d6d", "#ff9e00", "#ffd60a",
    "#38b000", "#00f5d4", "#00bbf9", "#4361ee", "#9b5de5",
]

console = Console()
STOP = threading.Event()
STATE_LOCK = threading.Lock()


# ================= HELPERS =================

def human(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def as_epoch(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        if num > 1_000_000_000.0 * 10:
            return num / 1000.0
        return num
    except (TypeError, ValueError):
        pass
    try:
        text = str(value).strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def next_midnight() -> float:
    d = dt.datetime.now().date() + dt.timedelta(days=1)
    return dt.datetime.combine(d, dt.time(0, 0, 10)).timestamp()


def video_id(value: str) -> str | None:
    text = value.strip()
    for pattern in (r"/video/(\d+)", r"[?&](?:aweme_id|video_id)=(\d+)"):
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    if text.isdigit() and len(text) >= 10:
        return text
    return None


def resolve_short_url(value: str, session=None) -> str:
    text = value.strip()
    if not text.startswith("http"):
        return text
    host = (urlparse(text).hostname or "").lower()
    if host not in ("vt.tiktok.com", "vm.tiktok.com"):
        return text
    getter = session.get if session is not None else cffi_requests.get
    try:
        resp = getter(text, headers=HEADERS, allow_redirects=True, timeout=15)
        return resp.url or text
    except cffi_requests.RequestException:
        return text


def clean_name(value: str, session=None) -> str:
    resolved = resolve_short_url(value, session=session).strip()
    if resolved.startswith("http"):
        match = re.search(r"(?:^|/)@([A-Za-z0-9._]+)(?:/|$)", urlparse(resolved).path)
        if match:
            return match.group(1)
        return ""
    return resolved.split("?")[0].split("/")[0].lstrip("@").strip()


def short_error(message: str, limit: int = 44) -> str:
    clean = re.sub(r"^HTTP\s+\d+\s*[a-zA-Z0-9_]*:\s*", "", str(message)).strip()
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def format_ips(ips) -> str:
    unique = [ip for ip in dict.fromkeys(str(ip or "").strip() for ip in ips) if ip]
    return " / ".join(unique)


# ================= CLOUDFLARE TURNSTILE SOLVER =================

class ClearanceError(RuntimeError):
    """Không lấy được/không dùng được clearance (có thể thử lại)."""


class SolverFatal(ClearanceError):
    """Lỗi cấu hình solver (thiếu key, sai key, hết số dư) — thử lại vô ích."""


class SolverNotConfigured(SolverFatal):
    """Server đòi human check nhưng chưa cấu hình solver."""


class TurnstileSolver:
    """Giải Turnstile qua API tương thích CapSolver hoặc 2Captcha (proxyless)."""

    def __init__(
        self,
        provider: str,
        api_key: str,
        base: str | None = None,
        timeout: float = 30.0,
        poll_interval: float = 2.0,
        max_wait: float = 180.0,
    ):
        if provider not in SOLVER_PROVIDERS:
            raise ValueError(f"Solver không hỗ trợ: {provider}")
        if not api_key.strip():
            raise ValueError("Thiếu API key cho solver")
        self.provider = provider
        spec = SOLVER_PROVIDERS[provider]
        self.base = (base or spec["base"]).rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.max_wait = max_wait
        self._http = _create_cffi_session()
        self._http.headers.update({"accept": "application/json", "content-type": "application/json"})

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _post(self, path: str, payload: dict) -> dict:
        try:
            resp = self._http.post(self.base + path, json=payload, timeout=self.timeout)
        except cffi_requests.RequestException as exc:
            raise ClearanceError(f"Không gọi được solver {self.provider}: {exc}") from exc
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if not resp.ok and not data.get("errorId"):
            snippet = str(data or resp.text[:160])[:160]
            raise ClearanceError(f"Solver {self.provider} HTTP {resp.status_code}: {snippet}")
        return data

    def _raise_solver_error(self, data: dict, stage: str) -> None:
        code = str(data.get("errorCode") or data.get("errorId") or "UNKNOWN")
        desc = str(data.get("errorDescription") or "").strip()
        message = f"Solver {self.provider} ({stage}): {code}" + (f" — {desc}" if desc else "")
        if code in SOLVER_FATAL_CODES:
            raise SolverFatal(message)
        raise ClearanceError(message)

    def solve(self, website_url: str, sitekey: str, action: str) -> str:
        spec = SOLVER_PROVIDERS[self.provider]
        task: dict = {
            "type": spec["task_type"],
            "websiteURL": website_url,
            "websiteKey": sitekey,
        }
        action_path = spec["action_path"]
        if len(action_path) == 2:
            task.setdefault(action_path[0], {})[action_path[1]] = action
        else:
            task[action_path[0]] = action

        created = self._post("/createTask", {"clientKey": self.api_key, "task": task})
        if created.get("errorId"):
            self._raise_solver_error(created, "createTask")
        task_id = str(created.get("taskId") or "")
        if not task_id:
            raise ClearanceError(f"Solver {self.provider}: createTask không trả taskId")

        deadline = time.monotonic() + self.max_wait
        while time.monotonic() < deadline:
            if STOP.wait(self.poll_interval):
                raise ClearanceError("Đã dừng khi đang chờ solver trả clearance")
            data = self._post("/getTaskResult", {"clientKey": self.api_key, "taskId": task_id})
            code = str(data.get("errorCode") or "")
            status = str(data.get("status") or "").lower()
            if data.get("errorId"):
                if code == "CAPCHA_NOT_READY":
                    continue
                self._raise_solver_error(data, "getTaskResult")
            if status == "ready":
                solution = data.get("solution") or {}
                token = solution.get("token") if isinstance(solution, dict) else None
                if token:
                    return str(token)
                raise ClearanceError(f"Solver {self.provider}: kết quả thiếu token Turnstile")
            if status == "failed":
                self._raise_solver_error(data, "getTaskResult")
        raise ClearanceError(
            f"Solver {self.provider}: quá {int(self.max_wait)} giây chưa có token Turnstile"
        )


def _http_json(url: str, timeout: float = 5.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    return json.loads(raw)


def chrome_cdp_alive(cdp_url: str, timeout: float = 1.5) -> bool:
    try:
        data = _http_json((cdp_url or CHROME_CDP_URL).rstrip("/") + "/json/version", timeout=timeout)
        return isinstance(data, dict) and bool(data.get("webSocketDebuggerUrl"))
    except Exception:
        return False


def _cdp_simple(ws_mod, ws_url: str, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
    try:
        ws = ws_mod.create_connection(ws_url, timeout=timeout, suppress_origin=True)
    except Exception as exc:
        raise ClearanceError(f"Không kết nối được CDP {ws_url}: {exc}") from exc
    try:
        ws.settimeout(0.5)
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                raw = ws.recv()
            except ws_mod.WebSocketTimeoutException:
                continue
            msg = json.loads(raw)
            if isinstance(msg, dict) and msg.get("id") == 1:
                if msg.get("error"):
                    raise ClearanceError(f"CDP {method}: {msg['error']}")
                return msg.get("result") or {}
        raise ClearanceError(f"CDP {method}: quá {int(timeout)} giây")
    except ClearanceError:
        raise
    except Exception as exc:
        raise ClearanceError(f"CDP {method}: {exc}") from exc
    finally:
        try:
            ws.close()
        except Exception:
            pass


class _CdpPage:
    """Một tab Chrome nói chuyện bằng DevTools Protocol."""

    def __init__(self, ws_url: str, ws_mod, timeout: float = 60.0):
        self._ws_mod = ws_mod
        self._ws = ws_mod.create_connection(ws_url, timeout=timeout, suppress_origin=True)
        self._ws.settimeout(0.5)
        self._id = 0
        self._lock = threading.Lock()

    def call(self, method: str, params: dict | None = None, timeout: float = 60.0) -> dict:
        with self._lock:
            self._id += 1
            cid = self._id
            try:
                self._ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
            except Exception as exc:
                raise ClearanceError(f"CDP {method}: {exc}") from exc
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if STOP.is_set():
                    raise ClearanceError("Đã dừng khi đang chờ Chrome trả clearance")
                try:
                    raw = self._ws.recv()
                except self._ws_mod.WebSocketTimeoutException:
                    continue
                except Exception as exc:
                    raise ClearanceError(f"CDP {method}: {exc}") from exc
                msg = json.loads(raw)
                if not isinstance(msg, dict) or msg.get("id") != cid:
                    continue
                if msg.get("error"):
                    raise ClearanceError(f"CDP {method}: {msg['error']}")
                return msg.get("result") or {}
            raise ClearanceError(f"CDP {method}: quá {int(timeout)} giây")

    def evaluate(self, expression: str, await_promise: bool = False, timeout: float = 60.0):
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": await_promise},
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            raise ClearanceError("Chrome JS: " + str(result["exceptionDetails"])[:300])
        return (result.get("result") or {}).get("value")

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass


def _resolve_executable(name_or_path: str | None) -> str | None:
    if not name_or_path:
        return None
    candidate = os.path.expanduser(name_or_path.strip())
    if not candidate:
        return None
    has_separator = os.sep in candidate or (os.altsep and os.altsep in candidate)
    if has_separator:
        return candidate if os.path.isfile(candidate) and os.access(candidate, os.X_OK) else None
    return shutil.which(candidate)


def solver_uses_xvfb(platform_name: str | None = None) -> bool:
    """Windows dùng Chrome/Chromium headed trực tiếp; nền tảng khác dùng Xvfb ẩn."""
    return (platform_name or os.name) != "nt"


def solver_install_help(platform_name: str | None = None) -> str:
    """Hướng dẫn cài solver theo hệ điều hành hiện tại."""
    if not solver_uses_xvfb(platform_name):
        return (
            "Cách 1 (miễn phí): cài Google Chrome, Chromium hoặc Microsoft Edge bản desktop; "
            "chạy --solver chromium (bot: BOT_SOLVER=chromium). Trên Windows công cụ tự tìm Chrome/Edge, "
            "mở headless ẩn hoàn toàn (không cửa sổ/taskbar, KHÔNG cần Xvfb); nếu Turnstile không qua "
            "ở headless thì tự chuyển sang headed đẩy cửa sổ ra ngoài màn hình; "
            "thêm --chromium-visible (bot: BOT_CHROMIUM_HIDDEN=false) nếu muốn hiện cửa sổ. "
            "Nếu cài vị trí khác, truyền "
            "--chromium-bin \"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe\" "
            "(bot: BOT_CHROMIUM_BIN). Hoặc đặt CAPSOLVER_API_KEY / TWOCAPTCHA_API_KEY."
        )
    return (
        "Cách 1 (miễn phí, ẩn): cài Chromium + Xvfb rồi chạy --solver chromium:\n"
        "  Termux: pkg update && pkg install x11-repo && pkg install chromium xorg-server-xvfb\n"
        "  AntiGem/Debian: apt-get update && apt-get install -y chromium xorg-server-xvfb\n"
        "  Kiểm tra: python3 tiktok_auto_boost.py --solver chromium ...\n"
        "  Nếu cài vị trí khác, truyền --chromium-bin /đường/dẫn/chromium-browser và "
        "--xvfb-bin /đường/dẫn/Xvfb.\n"
        "Cách 2 (trả phí): đặt CAPSOLVER_API_KEY hoặc TWOCAPTCHA_API_KEY, hoặc chạy với "
        "--solver capsolver --solver-key ... / --solver 2captcha --solver-key ..."
    )


WINDOWS_OFFSCREEN_POSITION = "-32000,-32000"


def _windows_chromium_args(
    binary: str, port: int, profile: str, hidden_offscreen: bool = True, headless: bool = False
) -> list[str]:
    """Tham số mở Chrome/Chromium/Edge trên Windows (không dùng Xvfb).

    ``headless=True``: ẩn hoàn toàn kiểu agent gọi browser (không cửa sổ, không
    taskbar). ``headless=False`` + ``hidden_offscreen=True``: headed rồi đẩy cửa
    sổ ra ngoài màn hình; ``hidden_offscreen=False``: hiện cửa sổ bình thường.
    """
    position = WINDOWS_OFFSCREEN_POSITION if hidden_offscreen else "0,0"
    args = [binary]
    if headless:
        args.append("--headless=new")
    args.extend(
        [
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-fre",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            f"--window-size={CHROMIUM_WINDOW_SIZE}",
            f"--window-position={position}",
            "about:blank",
        ]
    )
    return args


def _windows_browser_candidates(env: dict | None = None, exists=None) -> list[str]:
    """Các đường dẫn Chrome/Chromium/Edge phổ biến trên Windows (không đoán bản build)."""
    env = env if env is not None else os.environ
    exists = exists or (lambda path: os.path.isfile(path))
    roots: list[str] = []
    for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA", "PROGRAMW6432"):
        value = str(env.get(key) or "").strip()
        if value and value not in roots:
            roots.append(value)
    found: list[str] = []
    for root in roots:
        for rel in CHROMIUM_WINDOWS_REL_PATHS:
            candidate = os.path.join(root, rel)
            if exists(candidate) and candidate not in found:
                found.append(candidate)
    if os.name == "nt":
        try:
            import winreg  # type: ignore
        except ImportError:
            winreg = None
        if winreg is not None:
            for exe in ("chrome.exe", "msedge.exe", "chromium.exe"):
                for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                    try:
                        with winreg.OpenKey(
                            hive,
                            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}",
                        ) as key:
                            value, _ = winreg.QueryValueEx(key, "")
                        candidate = str(value or "").strip().strip('"')
                        if candidate and exists(candidate) and candidate not in found:
                            found.append(candidate)
                    except OSError:
                        continue
    return found


def find_chromium(custom: str | None = None) -> str | None:
    """Tìm Chromium/Chrome/Edge cục bộ (Termux, Linux, Windows)."""
    env_bin = (os.environ.get("CHROMIUM_BIN") or "").strip()
    if custom and custom.strip():
        return _resolve_executable(custom)
    if env_bin:
        return _resolve_executable(env_bin)
    for name in CHROMIUM_BIN_CANDIDATES:
        found = _resolve_executable(name)
        if found:
            return found
    if os.name == "nt":
        for candidate in _windows_browser_candidates():
            if _resolve_executable(candidate):
                return candidate
    return None


def find_xvfb(custom: str | None = None) -> str | None:
    """Tìm Xvfb (màn hình X ảo, không hiện gì trên màn hình điện thoại)."""
    env_bin = (os.environ.get("XVFB_BIN") or "").strip()
    if custom and custom.strip():
        return _resolve_executable(custom)
    if env_bin:
        return _resolve_executable(env_bin)
    for name in CHROMIUM_XVFB_BIN_CANDIDATES:
        found = _resolve_executable(name)
        if found:
            return found
    return None


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ChromeCdpSolver:
    """Lấy token Turnstile thật qua Chrome/Chromium nói chuyện bằng CDP.

    Hai chế độ:
    - ``launch_local=True`` (khuyến nghị): tự bật Chromium/Chrome rồi điều khiển qua CDP.
      Trên Linux/Android: Chromium headed bên trong Xvfb (màn hình ảo, ẩn hoàn toàn).
      Trên Windows: mở Chrome/Chromium/Edge headless ẩn hoàn toàn trước
      (``hidden_offscreen=True`` mặc định; nếu Turnstile không qua ở headless thì
      tự chuyển sang headed đẩy cửa sổ ra ngoài màn hình) — không cần Xvfb.
      ``hidden_offscreen=False`` để hiện cửa sổ như bình thường.
      Không cần API key.
    - ``cdp_url`` + ``launch`` (Chrome Android qua adb): chỉ dùng khi Chrome Android
      đã bật remote debugging (``--chrome-cdp``) hoặc người dùng chủ động
      ``--chrome-launch --chrome-headed``; Chrome Android không có chế độ ẩn thật.
    Mỗi provider được mở một tab riêng và đóng lại khi ``close()``.
    """

    def __init__(
        self,
        cdp_url: str | None = None,
        launch: bool = False,
        timeout: float = CHROME_SOLVE_TIMEOUT,
        adb_bin: str | None = None,
        chromium_bin: str | None = None,
        xvfb_bin: str | None = None,
        launch_local: bool = False,
        hidden_offscreen: bool = True,
    ):
        try:
            import websocket  # type: ignore
        except ImportError as exc:
            raise SolverFatal(
                "Thiếu thư viện 'websocket-client'. Cài đặt bằng: pip install websocket-client"
            ) from exc
        self._ws_mod = websocket
        self.timeout = max(15.0, float(timeout))
        self.launch = bool(launch)
        self.launch_local = bool(launch_local)
        self.adb_bin = adb_bin or os.environ.get("ADB_BIN") or "adb"
        self.launch_url = CHROME_LAUNCH_URL
        self.chromium_bin = ""
        self.xvfb_bin = ""
        self.hidden_offscreen = bool(hidden_offscreen)
        self._windows_headless = False
        self._windows_fallback_done = False
        self.use_xvfb = solver_uses_xvfb()
        self._lock = threading.Lock()
        self._tabs: dict[str, tuple[str, _CdpPage]] = {}
        self._launched_chrome = False
        self._forwarded_port = False
        self._local_proc: subprocess.Popen | None = None
        self._xvfb_proc: subprocess.Popen | None = None
        self._local_profile = ""
        self._local_display = ""
        self._local_logs: list = []
        self._closed = False
        if self.launch_local:
            if cdp_url:
                raise SolverFatal("--solver chromium tự mở Chromium ẩn; không truyền kèm --chrome-cdp.")
            self.chromium_bin = find_chromium(chromium_bin) or ""
            if not self.chromium_bin:
                tried = chromium_bin or os.environ.get("CHROMIUM_BIN") or ", ".join(CHROMIUM_BIN_CANDIDATES)
                raise SolverFatal(f"Không tìm thấy Chromium/Chrome ({tried}). {solver_install_help()}")
            if self.use_xvfb:
                self.xvfb_bin = find_xvfb(xvfb_bin) or ""
                if not self.xvfb_bin:
                    tried = xvfb_bin or os.environ.get("XVFB_BIN") or "Xvfb"
                    raise SolverFatal(
                        f"Không tìm thấy Xvfb ({tried}). Cài bằng: "
                        "pkg install xorg-server-xvfb (AntiGem/Debian: apt-get install -y xorg-server-xvfb)."
                    )
            self.cdp_url = f"http://127.0.0.1:{_free_local_port()}"
        else:
            self.cdp_url = (cdp_url or os.environ.get("CHROME_CDP_URL") or CHROME_CDP_URL).strip().rstrip("/")
        parsed = urlparse(self.cdp_url)
        if parsed.scheme != "http" or not parsed.hostname or not parsed.port:
            raise SolverFatal(
                f"Địa chỉ Chrome CDP không hợp lệ: {self.cdp_url!r} (cần dạng http://127.0.0.1:9222)"
            )
        if self.launch_local:
            self._launch_local_chromium()
        elif not self._alive():
            if not self.launch:
                raise SolverFatal(
                    f"Không kết nối được Chrome CDP tại {self.cdp_url}. "
                    "Dùng --solver chromium để tự mở Chromium ẩn trong Xvfb (không đụng màn hình), "
                    "hoặc bật Chrome remote debugging + --chrome-cdp, hoặc --chrome-launch --chrome-headed."
                )
            self._launch_chrome()

    def _alive(self) -> bool:
        return chrome_cdp_alive(self.cdp_url, timeout=1.5)

    def _adb(self, *args: str, check: bool = True, timeout: float = 25.0) -> subprocess.CompletedProcess:
        serial = os.environ.get("ANDROID_SERIAL", "").strip()
        cmd = [self.adb_bin] + (["-s", serial] if serial else []) + list(args)
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise SolverFatal(
                f"Không tìm thấy adb ({self.adb_bin}). Cần adb trong PATH hoặc đặt ADB_BIN/ANDROID_SERIAL."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise SolverFatal(f"adb {' '.join(args[:2])} quá {int(timeout)} giây") from exc
        if check and proc.returncode != 0:
            out = (proc.stdout or "").strip()[-300:]
            raise SolverFatal(f"adb {' '.join(args[:2])} lỗi exit {proc.returncode}: {out}")
        return proc

    def _kill_proc_group(self, proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                return
            try:
                os.killpg(os.getpgid(proc.pid), 15)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), 9)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
        except Exception:
            pass

    def _cleanup_local(self) -> None:
        self._kill_proc_group(self._local_proc)
        self._local_proc = None
        self._kill_proc_group(self._xvfb_proc)
        self._xvfb_proc = None
        for handle in self._local_logs:
            try:
                handle.close()
            except Exception:
                pass
        self._local_logs = []
        if self._local_profile:
            shutil.rmtree(self._local_profile, ignore_errors=True)
            self._local_profile = ""
        self._local_display = ""

    def _cleanup_launch(self) -> None:
        self._cleanup_local()
        if self.launch_local:
            return
        port = urlparse(self.cdp_url).port
        if self._forwarded_port:
            try:
                self._adb("forward", "--remove", f"tcp:{port}", check=False, timeout=10)
            except Exception:
                pass
            self._forwarded_port = False
        if self._launched_chrome:
            try:
                self._adb("shell", "rm -f /data/local/tmp/chrome-command-line", check=False, timeout=10)
            except Exception:
                pass
            try:
                self._adb("shell", "am force-stop com.android.chrome", check=False, timeout=15)
            except Exception:
                pass
            self._launched_chrome = False

    def _chrome_in_foreground(self) -> bool:
        try:
            proc = self._adb(
                "shell",
                "dumpsys activity activities | grep -m1 mResumedActivity",
                check=False,
                timeout=10,
            )
        except Exception:
            return False
        return "com.android.chrome/" in (proc.stdout or "")

    def _chromium_log_tail(self, name: str, limit: int = 280) -> str:
        if not self._local_profile:
            return ""
        try:
            with open(os.path.join(self._local_profile, name), "r", encoding="utf-8", errors="replace") as fh:
                lines = [ln.strip() for ln in fh.read().splitlines() if ln.strip()]
            return " | ".join(lines[-3:])[-limit:]
        except Exception:
            return ""

    def _read_xvfb_display(self, fd: int, timeout: float = 10.0) -> str:
        data = b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.25)
            if ready:
                try:
                    chunk = os.read(fd, 64)
                except OSError:
                    break
                if not chunk:
                    break
                data += chunk
                if b"\n" in data:
                    break
            if self._xvfb_proc is not None and self._xvfb_proc.poll() is not None:
                break
        return data.decode("utf-8", "replace").strip().lstrip(":")

    def _launch_local_chromium(self) -> None:
        """Bật Chromium: headed trong Xvfb ẩn (Linux/Android) hoặc Chrome trên Windows."""
        if not self.use_xvfb:
            self._launch_windows_chromium()
            return
        port = int(urlparse(self.cdp_url).port or 0)
        profile = tempfile.mkdtemp(prefix="tiktok-chromium-")
        self._local_profile = profile
        try:
            xvfb_log = open(os.path.join(profile, "xvfb.log"), "w", encoding="utf-8", errors="replace")
            chrome_log = open(os.path.join(profile, "chromium.log"), "w", encoding="utf-8", errors="replace")
            self._local_logs = [xvfb_log, chrome_log]
            rfd, wfd = os.pipe()
            try:
                self._xvfb_proc = subprocess.Popen(
                    [
                        self.xvfb_bin,
                        "-displayfd",
                        str(wfd),
                        "-screen",
                        "0",
                        CHROMIUM_XVFB_SCREEN,
                        "-nolisten",
                        "tcp",
                        "-ac",
                    ],
                    pass_fds=(wfd,),
                    stdout=xvfb_log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            finally:
                os.close(wfd)
            try:
                display = self._read_xvfb_display(rfd, 10.0)
            finally:
                os.close(rfd)
            if not display:
                raise SolverFatal(
                    "Xvfb không khởi động được màn hình ảo: " + (self._chromium_log_tail("xvfb.log") or "không có log")
                )
            self._local_display = display
            env = os.environ.copy()
            env["DISPLAY"] = f":{display}"
            env["XDG_RUNTIME_DIR"] = profile
            env["HOME"] = profile
            args = [
                self.chromium_bin,
                "--no-sandbox",
                "--disable-gpu-sandbox",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-fre",
                "--disable-dev-shm-usage",
                f"--window-size={CHROMIUM_WINDOW_SIZE}",
                "--window-position=0,0",
                "--ozone-platform=x11",
                "about:blank",
            ]
            self._local_proc = subprocess.Popen(
                args,
                stdout=chrome_log,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
            deadline = time.time() + 40.0
            while time.time() < deadline:
                if self._alive():
                    return
                if self._local_proc.poll() is not None:
                    raise SolverFatal(
                        f"Chromium thoát sớm (mã {self._local_proc.returncode}): "
                        + (self._chromium_log_tail("chromium.log") or "không có log")
                    )
                time.sleep(0.3)
            raise SolverFatal(
                f"Chromium ẩn không mở CDP {self.cdp_url} sau 40 giây: "
                + (self._chromium_log_tail("chromium.log") or "không có log")
            )
        except Exception:
            self._cleanup_local()
            raise

    def _hide_windows_chromium_offscreen(self) -> None:
        """Đẩy cửa sổ Chrome trên Windows ra ngoài màn hình qua CDP (best-effort).

        Giữ headed nên trang vẫn ``visible`` cho Turnstile, nhưng người dùng không
        nhìn thấy cửa sổ. Lỗi ở bước này không được làm chết solver.
        """
        try:
            tabs = _http_json(self.cdp_url + "/json/list", timeout=3.0)
        except Exception:
            return
        if not isinstance(tabs, list):
            return
        target = next((t for t in tabs if isinstance(t, dict) and t.get("type") == "page" and t.get("id")), None)
        if target is None:
            return
        try:
            bounds = self._browser_call(
                "Browser.getWindowBounds", {"targetId": target["id"]}, timeout=5.0
            )
            window_id = bounds.get("windowId")
            if window_id is None:
                return
            inner = bounds.get("bounds") if isinstance(bounds.get("bounds"), dict) else {}
            try:
                width = int(inner.get("width") or 0)
            except (TypeError, ValueError):
                width = 0
            try:
                height = int(inner.get("height") or 0)
            except (TypeError, ValueError):
                height = 0
            if width <= 0 or height <= 0:
                size_parts = CHROMIUM_WINDOW_SIZE.split(",")
                width = int(size_parts[0]) if size_parts and size_parts[0].isdigit() else 1280
                height = int(size_parts[1]) if len(size_parts) > 1 and size_parts[1].isdigit() else 800
            self._browser_call(
                "Browser.setWindowBounds",
                {
                    "windowId": window_id,
                    "bounds": {
                        "left": -32000,
                        "top": -32000,
                        "width": width,
                        "height": height,
                        "windowState": "normal",
                    },
                },
                timeout=5.0,
            )
        except Exception:
            return

    def _fallback_to_headed_windows(self) -> bool:
        """Headless bị Turnstile từ chối: khởi động lại headed ngoài màn hình 1 lần."""
        if self._windows_fallback_done or self.use_xvfb or not self.launch_local or not self._windows_headless:
            return False
        self._windows_fallback_done = True
        for key in list(self._tabs):
            self._drop_tab(key, close_target=False)
        self._cleanup_launch()
        self.cdp_url = f"http://127.0.0.1:{_free_local_port()}"
        self._launch_windows_chromium(headless=False)
        return True

    def _launch_windows_chromium(self, headless: bool | None = None) -> None:
        """Mở Chrome/Chromium/Edge trên Windows với profile tạm, điều khiển qua CDP.

        Mặc định khi ẩn (hidden_offscreen): mở headless trước (ẩn hoàn toàn,
        không cửa sổ/taskbar); solve() sẽ tự fallback sang headed nếu cần.
        """
        if headless is None:
            headless = bool(self.hidden_offscreen)
        self._windows_headless = bool(headless)
        port = int(urlparse(self.cdp_url).port or 0)
        profile = tempfile.mkdtemp(prefix="tiktok-chrome-")
        self._local_profile = profile
        try:
            chrome_log = open(os.path.join(profile, "chromium.log"), "w", encoding="utf-8", errors="replace")
            self._local_logs = [chrome_log]
            args = _windows_chromium_args(
                self.chromium_bin, port, profile, hidden_offscreen=self.hidden_offscreen, headless=headless
            )
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            self._local_proc = subprocess.Popen(
                args,
                stdout=chrome_log,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
            deadline = time.time() + 40.0
            while time.time() < deadline:
                if self._alive():
                    if self.hidden_offscreen and not headless:
                        self._hide_windows_chromium_offscreen()
                    return
                if self._local_proc.poll() is not None:
                    raise SolverFatal(
                        f"Chrome/Chromium thoát sớm (mã {self._local_proc.returncode}): "
                        + (self._chromium_log_tail("chromium.log") or "không có log")
                    )
                time.sleep(0.3)
            raise SolverFatal(
                f"Chrome/Chromium không mở CDP {self.cdp_url} sau 40 giây: "
                + (self._chromium_log_tail("chromium.log") or "không có log")
            )
        except Exception:
            self._cleanup_local()
            raise

    def _launch_chrome(self) -> None:
        """Mở Chrome Android thật qua adb (CHIẾM màn hình chính; chỉ dùng khi đã đồng ý)."""
        parsed = urlparse(self.cdp_url)
        if parsed.hostname not in ("127.0.0.1", "localhost"):
            raise SolverFatal("--chrome-launch chỉ dùng với Chrome local (127.0.0.1 hoặc localhost).")
        port = int(parsed.port or 0)
        if self._chrome_in_foreground():
            raise SolverFatal(
                "Chrome đang mở trên màn hình chính; hãy đóng Chrome trước khi dùng --chrome-launch --chrome-headed."
            )
        try:
            self._adb(
                "shell",
                f'echo "chrome --remote-debugging-port={port} --enable-command-line-on-non-rooted-devices --no-first-run --disable-fre" '
                "> /data/local/tmp/chrome-command-line; chmod 644 /data/local/tmp/chrome-command-line",
            )
            self._launched_chrome = True
            self._adb("shell", "am force-stop com.android.chrome")
            time.sleep(1.0)
            self._adb(
                "shell",
                f'am start -a android.intent.action.VIEW -d "{self.launch_url}" com.android.chrome',
            )
            self._adb("forward", f"tcp:{port}", "localabstract:chrome_devtools_remote")
            self._forwarded_port = True
            deadline = time.time() + 40.0
            while time.time() < deadline:
                if self._alive():
                    return
                time.sleep(0.5)
            raise SolverFatal(f"Đã mở Chrome nhưng CDP {self.cdp_url} không phản hồi sau 40 giây.")
        except Exception:
            self._cleanup_launch()
            raise

    def _start_engine(self) -> None:
        if self.launch_local:
            self._launch_local_chromium()
        else:
            self._launch_chrome()

    def _browser_call(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        version = _http_json(self.cdp_url + "/json/version", timeout=5.0)
        ws_url = version.get("webSocketDebuggerUrl")
        if not ws_url:
            raise ClearanceError("Chrome CDP không trả webSocketDebuggerUrl")
        return _cdp_simple(self._ws_mod, ws_url, method, params, timeout=timeout)

    def _drop_tab(self, origin: str, close_target: bool = True) -> None:
        entry = self._tabs.pop(origin, None)
        if not entry:
            return
        target_id, page = entry
        page.close()
        if close_target and self._alive():
            try:
                self._browser_call("Target.closeTarget", {"targetId": target_id}, timeout=5.0)
            except Exception:
                pass

    def _new_tab(self, page_url: str) -> tuple[str, _CdpPage]:
        result = self._browser_call(
            "Target.createTarget",
            {"url": page_url, "background": False},
        )
        target_id = str(result.get("targetId") or "")
        if not target_id:
            raise ClearanceError("Chrome không tạo được tab mới")
        ws_url = ""
        deadline = time.time() + 12.0
        while time.time() < deadline and not ws_url:
            try:
                tabs = _http_json(self.cdp_url + "/json/list", timeout=2.0)
            except Exception:
                tabs = []
            entry = next((t for t in tabs if isinstance(t, dict) and t.get("id") == target_id), None)
            if entry and entry.get("webSocketDebuggerUrl"):
                ws_url = str(entry["webSocketDebuggerUrl"])
                break
            time.sleep(0.2)
        if not ws_url:
            try:
                self._browser_call("Target.closeTarget", {"targetId": target_id}, timeout=5.0)
            except Exception:
                pass
            raise ClearanceError("Chrome không mở được WebSocket cho tab mới")
        # Tab không active bị Chrome throttle và visibilityState=hidden, Turnstile trong
        # tab nền không chạy (đo live: treo tới quá timeout). Active tab để trang coi là
        # visible (Chromium trong Xvfb vẫn ẩn hoàn toàn với màn hình điện thoại).
        try:
            self._browser_call("Target.activateTarget", {"targetId": target_id}, timeout=5.0)
        except ClearanceError as exc:
            try:
                self._browser_call("Target.closeTarget", {"targetId": target_id}, timeout=5.0)
            except Exception:
                pass
            raise ClearanceError(f"Không active được tab Chrome: {exc}") from exc
        try:
            page = _CdpPage(ws_url, self._ws_mod)
        except Exception as exc:
            raise ClearanceError(f"Không kết nối được tab Chrome: {exc}") from exc
        # Chờ đúng URL đích: ngay sau Target.createTarget, tab mới có thể còn ở
        # about:blank với readyState=complete; nếu chỉ chờ readyState sẽ evaluate sớm
        # và dính "Execution context was destroyed" khi trang thật vừa navigate xong.
        deadline = time.time() + 25.0
        last_state = "about:blank"
        while time.time() < deadline:
            if STOP.is_set():
                page.close()
                raise ClearanceError("Đã dừng khi đang mở tab Chrome")
            try:
                state = page.evaluate(
                    "JSON.stringify({href: location.href, ready: document.readyState})",
                    timeout=3.0,
                )
                data = json.loads(state) if isinstance(state, str) else {}
                href = str(data.get("href") or "")
                ready = str(data.get("ready") or "")
                last_state = f"{href[:90]} ({ready or '?'})"
                if href.startswith(("http://", "https://")) and ready in ("interactive", "complete"):
                    return target_id, page
            except ClearanceError as exc:
                last_state = str(exc)[:120]
            time.sleep(0.25)
        page.close()
        try:
            self._browser_call("Target.closeTarget", {"targetId": target_id}, timeout=5.0)
        except Exception:
            pass
        raise ClearanceError(f"Tab Chrome không tải xong {page_url} trong 25 giây ({last_state})")

    def _get_tab(self, origin: str, page_url: str) -> _CdpPage:
        entry = self._tabs.get(origin)
        if entry:
            target_id, page = entry
            try:
                state = page.evaluate(
                    "JSON.stringify({href: location.href, ready: document.readyState})",
                    timeout=3.0,
                )
                data = json.loads(state) if isinstance(state, str) else {}
                if str(data.get("href") or "").startswith(("http://", "https://")) and data.get("ready") in (
                    "interactive",
                    "complete",
                ):
                    self._browser_call("Target.activateTarget", {"targetId": target_id}, timeout=5.0)
                    return page
            except ClearanceError:
                pass
            self._drop_tab(origin, close_target=True)
        target_id, page = self._new_tab(page_url)
        self._tabs[origin] = (target_id, page)
        return page

    def _solve_in_tab(self, page: _CdpPage, sitekey: str, action: str) -> str:
        timeout_ms = int(self.timeout * 1000)
        script = r"""
(async () => {
  try {
    if (!window.turnstile) {
      await new Promise((resolve, reject) => {
        const existing = document.querySelector('script[data-cf-turnstile-loader]');
        const s = existing || document.createElement('script');
        let settled = false;
        const done = (fn, arg) => { if (settled) return; settled = true; fn(arg); };
        if (!existing) {
          s.src = %s;
          s.async = true;
          s.setAttribute('data-cf-turnstile-loader', '1');
          s.onload = () => done(resolve);
          s.onerror = () => done(reject, new Error('Turnstile script load failed'));
          document.head.appendChild(s);
        } else {
          if (window.turnstile) return resolve();
          s.addEventListener('load', () => done(resolve), {once: true});
          s.addEventListener('error', () => done(reject, new Error('Turnstile script load failed')), {once: true});
        }
        setTimeout(() => done(reject, new Error('Turnstile script timeout')), 12000);
      });
    }
    if (!window.turnstile) return {error: 'turnstile unavailable'};
    const old = document.getElementById('__tab_solver_slot');
    if (old) old.remove();
    const div = document.createElement('div');
    div.id = '__tab_solver_slot';
    div.style.cssText = 'position:fixed;left:10px;top:200px;width:300px;height:75px;z-index:2147483647;background:#fff';
    document.body.appendChild(div);
    let widgetId = null;
    const result = await new Promise((resolve) => {
      let finished = false;
      const finish = (token, why) => { if (finished) return; finished = true; resolve({token, why}); };
      try {
        widgetId = turnstile.render(div, {
          sitekey: %s,
          action: %s,
          callback: (tok) => finish(tok, 'ok'),
          'error-callback': (e) => finish(null, 'error:' + e),
          'timeout-callback': () => finish(null, 'timeout-callback'),
          'expired-callback': () => finish(null, 'expired')
        });
      } catch (e) { finish(null, 'throw:' + e); }
      setTimeout(() => finish(null, 'timeout'), %d);
    });
    try { if (widgetId !== null) turnstile.remove(widgetId); } catch (e) {}
    try { div.remove(); } catch (e) {}
    if (!result.token) return {error: result.why || 'no token'};
    return {token: String(result.token), len: String(result.token).length};
  } catch (e) { return {error: String(e)}; }
})()
""" % (
            json.dumps(CHROME_TURNSTILE_SCRIPT),
            json.dumps(sitekey),
            json.dumps(action),
            timeout_ms,
        )
        value = page.evaluate(script, await_promise=True, timeout=self.timeout + 20.0)
        if not isinstance(value, dict):
            raise ClearanceError(f"Chrome Turnstile trả kết quả lạ: {str(value)[:160]}")
        if value.get("error"):
            raise ClearanceError(f"Chrome Turnstile lỗi: {value['error']}")
        token = str(value.get("token") or "")
        if len(token) < 20:
            raise ClearanceError("Chrome Turnstile trả token rỗng/không hợp lệ")
        return token

    def solve(self, website_url: str, sitekey: str, action: str) -> str:
        """Giải Turnstile; nếu đang headless trên Windows mà hụt thì tự fallback headed 1 lần."""
        try:
            return self._solve_once(website_url, sitekey, action)
        except ClearanceError as exc:
            if (
                STOP.is_set()
                or isinstance(exc, SolverFatal)
                or not getattr(self, "_windows_headless", False)
                or self.use_xvfb
                or not self.launch_local
            ):
                raise
            with self._lock:
                if self._closed or not self._fallback_to_headed_windows():
                    raise exc
            return self._solve_once(website_url, sitekey, action)

    def _solve_once(self, website_url: str, sitekey: str, action: str) -> str:
        if not sitekey:
            raise ClearanceError("Thiếu Turnstile sitekey")
        parsed = urlparse(website_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ClearanceError(f"URL trang Turnstile không hợp lệ: {website_url!r}")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        page_url = website_url if parsed.path and parsed.path != "/" else origin + "/"
        with self._lock:
            if self._closed:
                raise ClearanceError("Chrome solver đã đóng")
            if not self._alive():
                if not (self.launch or self.launch_local):
                    raise ClearanceError(
                        f"Chrome CDP {self.cdp_url} không phản hồi (Chrome đã đóng?). "
                        "Dùng --solver chromium để tự mở Chromium ẩn."
                    )
                for key in list(self._tabs):
                    self._drop_tab(key, close_target=False)
                self._cleanup_launch()
                if self.launch_local:
                    self.cdp_url = f"http://127.0.0.1:{_free_local_port()}"
                self._start_engine()
            last_error: ClearanceError | None = None
            # Thử tối đa 3 tab mới: trang có thể tự reload/đổi context giữa lúc giải
            # (đo live 2026-12-26: tab tikfollowers dính "Execution context was destroyed").
            for attempt in range(3):
                if STOP.is_set():
                    raise ClearanceError("Đã dừng khi đang chờ Chrome giải Turnstile")
                try:
                    page = self._get_tab(origin, page_url)
                    return self._solve_in_tab(page, sitekey, action)
                except ClearanceError as exc:
                    last_error = exc
                    self._drop_tab(origin, close_target=True)
                    if STOP.is_set() or isinstance(exc, SolverFatal):
                        raise
                    if attempt < 2:
                        time.sleep(0.8 + attempt * 0.7)
            assert last_error is not None
            raise last_error

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            tabs = list(self._tabs.items())
            self._tabs.clear()
            alive = self._alive()
            for origin, (target_id, page) in tabs:
                page.close()
                if alive:
                    try:
                        self._browser_call("Target.closeTarget", {"targetId": target_id}, timeout=5.0)
                    except Exception:
                        pass
            if (
                self._launched_chrome
                or self._forwarded_port
                or self.launch_local
                or self._local_proc is not None
                or self._xvfb_proc is not None
                or self._local_profile
            ):
                self._cleanup_launch()

    def close_tabs_except(self, origin: str) -> None:
        """Đóng các tab khác origin để mỗi cửa sổ Chrome chỉ có 1 tab active."""
        with self._lock:
            if self._closed:
                return
            for key in [k for k in self._tabs if k != origin]:
                self._drop_tab(key, close_target=True)


class ChromeSolverPool:
    """N tiến trình Chrome độc lập, mỗi solve() mượn 1 solver rảnh tới khi xong.

    Nhờ mỗi solver có cửa sổ/profile/CDP riêng, TF và FM giải Turnstile song song
    thật sự thay vì mở nhiều tab trong cùng một cửa sổ (tab nền bị throttle).
    """

    def __init__(self, size: int = 2, factory=None, **solver_kwargs):
        try:
            count = int(size)
        except (TypeError, ValueError):
            count = 2
        self.size = max(1, count)
        self._lock = threading.RLock()
        self._close_lock = threading.Lock()
        self._idle: queue.Queue = queue.Queue()
        self._solvers: list = []
        self._closed = False
        make = factory or (lambda: ChromeCdpSolver(**solver_kwargs))
        try:
            for _ in range(self.size):
                solver = make()
                self._solvers.append(solver)
                self._idle.put(solver)
        except Exception:
            self._closed = True
            for solver in self._solvers:
                try:
                    solver.close()
                except Exception:
                    pass
            self._solvers = []
            raise

    def solve(self, website_url: str, sitekey: str, action: str) -> str:
        while True:
            if STOP.is_set():
                raise ClearanceError("Đã dừng khi đang chờ Chrome giải Turnstile")
            with self._lock:
                if self._closed:
                    raise ClearanceError("Chrome solver pool đã đóng")
            try:
                solver = self._idle.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                with self._lock:
                    if self._closed:
                        raise ClearanceError("Chrome solver pool đã đóng")
                prepare = getattr(solver, "close_tabs_except", None)
                if callable(prepare):
                    parsed = urlparse(website_url)
                    prepare(f"{parsed.scheme}://{parsed.netloc}")
                return solver.solve(website_url, sitekey, action)
            finally:
                with self._lock:
                    closed = self._closed
                if not closed:
                    self._idle.put(solver)

    def close(self) -> None:
        # Khóa riêng cho close(): nếu 2 luồng cùng gọi close, luồng sau chờ luồng
        # trước đóng xong hết Chrome rồi mới trả về (không trả về sớm khi còn tiến trình).
        with self._close_lock:
            with self._lock:
                if self._closed and not self._solvers:
                    return
                self._closed = True
                solvers = list(self._solvers)
                self._solvers = []
            while True:
                try:
                    self._idle.get_nowait()
                except queue.Empty:
                    break
            for solver in solvers:
                try:
                    solver.close()
                except Exception:
                    pass


def resolve_solver_config(args) -> tuple[str | None, str, str | None]:
    """Chọn solver từ CLI/env. Trả về (provider, key_or_cdp_url, base).

    provider=None nếu không cấu hình; provider='chrome' dùng key làm CDP URL;
    provider='chromium' tự mở Chromium headed trong Xvfb ẩn (Linux/Android) hoặc
    Chrome/Chromium/Edge trên Windows (không cần key).
    """
    provider = (getattr(args, "solver", None) or os.environ.get("SOLVER_PROVIDER") or "auto").strip().lower()
    key = (getattr(args, "solver_key", None) or os.environ.get("SOLVER_API_KEY") or "").strip()
    base = (getattr(args, "solver_base", None) or os.environ.get("SOLVER_BASE") or "").strip() or None
    chrome_cdp = (
        getattr(args, "chrome_cdp", None)
        or os.environ.get("CHROME_CDP_URL")
        or CHROME_CDP_URL
    ).strip().rstrip("/")
    chrome_launch = bool(getattr(args, "chrome_launch", False))
    chromium_bin = getattr(args, "chromium_bin", None) or None
    xvfb_bin = getattr(args, "xvfb_bin", None) or None
    if provider in ("none", "off", "no", "false", "0"):
        return None, "", base
    if provider in ("chromium", "chromium-headless", "headless", "termux"):
        return "chromium", "", base
    if provider in ("chrome", "browser", "cdp"):
        return "chrome", chrome_cdp, base
    if provider in ("", "auto"):
        if not key:
            for name, env_name in (("capsolver", "CAPSOLVER_API_KEY"), ("2captcha", "TWOCAPTCHA_API_KEY")):
                candidate = os.environ.get(env_name, "").strip()
                if candidate:
                    provider, key = name, candidate
                    break
        if provider in ("", "auto"):
            if chrome_launch or chrome_cdp_alive(chrome_cdp, timeout=1.0):
                return "chrome", chrome_cdp, base
            if find_chromium(chromium_bin):
                return "chromium", "", base
            provider = "capsolver"
    elif provider in ("capsolver", "2captcha") and not key:
        env_name = "CAPSOLVER_API_KEY" if provider == "capsolver" else "TWOCAPTCHA_API_KEY"
        key = os.environ.get(env_name, "").strip()
    if provider not in SOLVER_PROVIDERS:
        raise ValueError(
            f"Solver không hỗ trợ: {provider}. Chọn: chromium, chrome, capsolver, 2captcha, auto (hoặc none)."
        )
    if not key:
        return None, "", base
    return provider, key, base


# ================= PUBLIC IP WATCHER =================

def provider_ip_endpoints(base: str) -> tuple[tuple[str, str], ...]:
    base = base.rstrip("/")
    return (
        (f"{base}/cdn-cgi/trace", "trace:ip"),  # IP exactly as this provider's Cloudflare edge sees it
        ("https://api.ipify.org?format=json", "json:ip"),
        ("https://api64.ipify.org?format=json", "json:ip"),
        ("https://www.cloudflare.com/cdn-cgi/trace", "trace:ip"),
    )


class IpWatcher:
    """Theo dõi IP công khai; hết TTL thì tự lấy lại, IP đổi thì tăng generation."""

    def __init__(
        self,
        endpoints: tuple[tuple[str, str], ...] | list[tuple[str, str]] | None = None,
        ttl: float = IP_CHECK_TTL,
        timeout: float = 8.0,
    ):
        self.endpoints = tuple(endpoints or provider_ip_endpoints(PROVIDERS["tikfollowers"][1]))
        self.ttl = max(1.0, float(ttl))
        self.timeout = timeout
        self._lock = threading.Lock()
        self._lookup_lock = threading.Lock()
        self._http = _create_cffi_session()
        self._http.headers.update({"accept": "application/json, text/plain, */*"})
        self._ip = ""
        self._generation = 0
        self._expires = 0.0
        self._last_error = ""

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def ip(self) -> str:
        with self._lock:
            return self._ip

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _lookup(self) -> str:
        for url, kind in self.endpoints:
            if STOP.is_set():
                return ""
            try:
                resp = self._http.get(url, timeout=self.timeout)
            except cffi_requests.RequestException as exc:
                self._last_error = str(exc)
                continue
            if not resp.ok:
                self._last_error = f"HTTP {resp.status_code} ({url})"
                continue
            ip = ""
            if str(kind).startswith("json"):
                try:
                    data = resp.json()
                    ip = str((data or {}).get("ip") or "").strip()
                except (ValueError, AttributeError):
                    ip = ""
            else:
                match = re.search(r"^ip=(.+)$", resp.text or "", re.M)
                ip = match.group(1).strip() if match else ""
            if ip and len(ip) <= 64 and re.fullmatch(r"[0-9A-Fa-f:.]+", ip):
                return ip
            self._last_error = f"phản hồi IP không hợp lệ từ {url}"
        return ""

    def current(self, force: bool = False) -> tuple[str, int]:
        now = time.time()
        with self._lock:
            if not force and self._ip and now < self._expires:
                return self._ip, self._generation
        with self._lookup_lock:
            now = time.time()
            with self._lock:
                if not force and self._ip and now < self._expires:
                    return self._ip, self._generation
            fresh = self._lookup()
            now = time.time()
            with self._lock:
                if fresh:
                    if self._ip and fresh != self._ip:
                        self._generation += 1
                    self._ip = fresh
                    self._expires = now + self.ttl
                elif self._ip:
                    self._expires = now + min(10.0, max(2.0, self.ttl / 4.0))
                else:
                    self._expires = now + 5.0
                return self._ip, self._generation


# ================= BACKEND CLIENT (CLOUDFLARE BYPASS) =================

class ApiError(RuntimeError):
    def __init__(self, status: int, body: dict | None = None, text: str = ""):
        self.status = status
        self.body = body if isinstance(body, dict) else {}
        self.code = str(self.body.get("code") or "")
        message = str(self.body.get("message") or text[:220] or f"HTTP {status}")
        self.message = f"HTTP {status} {self.code}: {message}".strip() if self.code else f"HTTP {status}: {message}"
        super().__init__(self.message)

    @property
    def cooldown(self) -> bool:
        return self.status == 429 or self.code in ("cooldown", "rate_limited", "too_many_requests")

    @property
    def daily(self) -> bool:
        return bool(self.body.get("daily_limit"))

    @property
    def token_bad(self) -> bool:
        return self.status == 401 or self.code in ("token_missing", "token_invalid", "token_expired")

    @property
    def human_check(self) -> bool:
        return self.code == "human_check"

    @property
    def not_found(self) -> bool:
        return self.status == 404 or self.code in ("not_found", "user_not_found", "video_not_found", "bad_video")

    @property
    def unknown_tool(self) -> bool:
        return self.status == 400 and "unknown tool" in self.message.lower()

    def wake_at(self) -> float | None:
        body = self.body
        for key in ("retry_at", "next_at"):
            value = as_epoch(body.get(key))
            if value:
                return value
        for key in ("retry_after", "cooldown_seconds"):
            try:
                seconds = float(body.get(key))
                if seconds > 0:
                    return time.time() + seconds
            except (TypeError, ValueError):
                pass
        for key in ("cooldown_minutes", "minutes"):
            try:
                minutes = float(body.get(key))
                if minutes > 0:
                    return time.time() + minutes * 60
            except (TypeError, ValueError):
                pass
        return None


IMPERSONATE_LADDER = [
    "chrome133a", "chrome131", "chrome124",
    "chrome120", "chrome116", "safari17_0", "firefox",
]

# Đo live 2026-12-25 trên mạng dual-stack: session curl_cffi mặc định ưu tiên IPv6
# (2402:800:...), nhưng vài lần fallback sang IPv4 (27.79.121.69). Nếu session của
# IP watcher và session gọi provider đi khác họ IP, IP watcher sẽ báo "đổi IP" giả
# và reset clearance liên tục. Ghim IPv4 (CURLOPT_IPRESOLVE=4) cho mọi session:
# 6/6 session thăm dò sau đó đều thấy 27.79.121.69. Đặt False nếu mạng chỉ có IPv6.
FORCE_IPV4 = True


def _create_cffi_session(proxy: str | None = None):
    """Tạo session curl_cffi, thử ladder nhiều profile để tránh bị Cloudflare chặn."""
    curl_options = {CurlOpt.IPRESOLVE: CurlIpResolve.V4} if FORCE_IPV4 else None
    last_err = None
    for imp in IMPERSONATE_LADDER:
        try:
            kw = {"impersonate": imp}
            if curl_options:
                kw["curl_options"] = dict(curl_options)
            if proxy:
                kw["proxies"] = {"https": proxy, "http": proxy}
            return cffi_requests.Session(**kw)
        except Exception as exc:
            last_err = exc
            continue
    try:
        kw = {"curl_options": curl_options} if curl_options else {}
        if proxy:
            kw["proxies"] = {"https": proxy, "http": proxy}
        return cffi_requests.Session(**kw)
    except Exception:
        raise RuntimeError(f"Không tạo được cffi session: {last_err}")


class ProviderClient:
    def __init__(
        self,
        provider: str,
        base: str,
        pool: int = 4,
        timeout: float = 30.0,
        solver: TurnstileSolver | ChromeCdpSolver | None = None,
        ip_watcher: IpWatcher | None = None,
    ):
        self.provider = provider
        self.base = base.rstrip("/")
        self.pool = pool
        self.timeout = timeout
        self.solver = solver
        self.ip_watcher = ip_watcher
        self._state = threading.RLock()
        self._human_lock = threading.Lock()
        self._session = None
        self._retired: list = []
        self._binding_gen = -1
        self._ip = ""
        self.token_value = ""
        self.token_deadline = 0.0
        self.human_token = ""
        self.human_until = 0.0
        self.human_required = False
        self.human_solved = 0
        self.reset_count = 0
        self.sitekey = TURNSTILE_SITEKEY_FALLBACK.get(provider, "")
        self.lock = threading.RLock()
        self.requests_made = 0

    # ----- session / binding -----

    def _new_session(self):
        sess = _create_cffi_session()
        sess.headers.update(HEADERS)
        sess.headers.update({"origin": self.base, "referer": f"{self.base}/"})
        return sess

    def session(self):
        with self._state:
            if self._session is None:
                ip, gen = self.ip_watcher.current() if self.ip_watcher is not None else ("", 0)
                self._binding_gen = gen
                self._ip = ip
                self._session = self._new_session()
            return self._session

    def _drop_human_locked(self) -> None:
        self.human_token = ""
        self.human_until = 0.0

    def _reset_binding_locked(self) -> None:
        old = self._session
        self._session = self._new_session()
        if old is not None:
            self._retired.append(old)
        self.token_value = ""
        self.token_deadline = 0.0
        self._drop_human_locked()
        self.reset_count += 1

    def _sync_binding(self, force_ip: bool = False) -> None:
        if self.ip_watcher is None:
            self.session()
            return
        ip, gen = self.ip_watcher.current(force=force_ip)
        with self._state:
            if self._session is None:
                self._binding_gen = gen
                self._ip = ip
                self._session = self._new_session()
                return
            if gen != self._binding_gen:
                self._binding_gen = gen
                self._ip = ip
                self._reset_binding_locked()
            elif ip:
                self._ip = ip

    def close(self) -> None:
        with self._state:
            sessions = list(self._retired)
            self._retired = []
            if self._session is not None:
                sessions.append(self._session)
                self._session = None
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass

    def _inc_requests(self) -> None:
        with self.lock:
            self.requests_made += 1

    # ----- request headers -----

    def _fetch_headers(self, page: str = "/") -> dict:
        # curl_cffi's Chrome profile defaults to sec-fetch-site: none (navigation);
        # the provider rejects that with 403 cross_site. A same-origin fetch() sends:
        return {
            "accept": "*/*",
            "content-type": "application/json",
            "x-requested-with": "XMLHttpRequest",
            "origin": self.base,
            "referer": self.base + page,
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }

    def _page_for(self, path: str, payload: dict) -> str:
        slug = ""
        if path == "/api/search":
            slug = str(payload.get("tool") or "")
        elif path == "/api/process":
            slug = str(payload.get("type") or "")
        return TOOL_PAGES.get(slug, "/")

    def _api_headers(self, path: str, payload: dict, token: str, human: str | None) -> dict:
        headers = self._fetch_headers(self._page_for(path, payload))
        headers["x-request-token"] = token
        if human:
            headers["x-human-check"] = human
        return headers

    # ----- request token (expires_in 1800) -----

    def _note_token_headers(self, headers) -> None:
        sitekey = str(headers.get("x-human-check") or "").strip()
        with self._state:
            if sitekey:
                self.sitekey = sitekey
                self.human_required = True
            else:
                self.human_required = False

    def token(self, bad: str = "") -> str:
        now = time.time()
        with self._state:
            if self.token_value and now < self.token_deadline and (not bad or bad != self.token_value):
                return self.token_value
        with self.lock:
            now = time.time()
            with self._state:
                if self.token_value and now < self.token_deadline and (not bad or bad != self.token_value):
                    return self.token_value
            last_err = ""
            for attempt in range(4):
                if STOP.is_set():
                    raise RuntimeError("Đã dừng")
                sess = self.session()
                try:
                    response = sess.get(
                        f"{self.base}/api/token",
                        params={"scope": "tools"},
                        headers=self._fetch_headers("/"),
                        timeout=self.timeout,
                    )
                    if response.ok:
                        data = response.json()
                        value = str(data.get("token") or "")
                        if value:
                            try:
                                expires = float(data.get("expires_in") or 1800.0)
                            except (TypeError, ValueError):
                                expires = 1800.0
                            with self._state:
                                self.token_value = value
                                self.token_deadline = time.time() + max(30.0, expires - 60.0)
                            self._note_token_headers(response.headers)
                            return value
                        last_err = "phản hồi /api/token thiếu token"
                    else:
                        last_err = f"HTTP {response.status_code}"
                except (cffi_requests.RequestException, KeyError, ValueError) as exc:
                    last_err = str(exc)
                if attempt == 3:
                    raise RuntimeError(f"Không lấy được token từ {self.base}: {last_err}")
                time.sleep(2 + attempt * 2)
        raise RuntimeError(f"Không lấy được token từ {self.base}")

    def _forget_token(self, token: str) -> None:
        with self._state:
            if not token or self.token_value == token:
                self.token_value = ""
                self.token_deadline = 0.0

    # ----- Turnstile clearance (x-human-check) -----

    def _human_token_locked(self, page: str = "/") -> str | None:
        now = time.time()
        with self._state:
            if self.human_token and now < self.human_until:
                return self.human_token
            self.human_token = ""
            self.human_until = 0.0
            sitekey = self.sitekey or TURNSTILE_SITEKEY_FALLBACK.get(self.provider, "")
            required = self.human_required
        if not required or not sitekey:
            return None
        if self.solver is None:
            raise SolverNotConfigured(
                "Cloudflare Turnstile (x-human-check) đang bật nhưng chưa có solver: "
                "dùng --solver chromium (Windows: tự mở Chrome/Chromium/Edge; Linux/Android: Chromium "
                "headed trong Xvfb ẩn) hoặc đặt CAPSOLVER_API_KEY / TWOCAPTCHA_API_KEY "
                "(hoặc --solver capsolver|2captcha --solver-key ...)."
            )
        token = self.solver.solve(self.base + page, sitekey, TURNSTILE_ACTION)
        with self._state:
            self.human_token = token
            self.human_until = time.time() + TURNSTILE_TOKEN_TTL
            self.human_solved += 1
        return token

    def _settle_clearance_locked(self, headers, human: str | None, code: str) -> None:
        """Cập nhật sitekey và trạng thái tái sử dụng của human token theo phản hồi."""
        sitekey = str(headers.get("x-human-check") or "").strip()
        again = headers.get("x-human-again") is not None
        with self._state:
            if sitekey:
                self.sitekey = sitekey
                self.human_required = True
            if code == "human_check":
                self.human_required = True
                if not self.sitekey:
                    self.sitekey = TURNSTILE_SITEKEY_FALLBACK.get(self.provider, "")
            if not human or human != self.human_token:
                return
            if again or code.startswith("token_"):
                # X-Human-Again = server cho tái sử dụng token này; token_* = request bị
                # chặn trước bước human check nên chưa bị tiêu thụ. Token vẫn hết hạn
                # theo mốc cấp ban đầu (giống JS giữ tối đa 240 s), không gia hạn thêm.
                pass
            else:
                self.human_token = ""
                self.human_until = 0.0

    # ----- API calls -----

    def post(
        self,
        path: str,
        payload: dict,
        extra_headers: dict | None = None,
        retries: int = 3,
    ) -> dict:
        seen: set[str] = set()
        net_tries = 0
        force_ip = False
        page = self._page_for(path, payload)
        while True:
            if STOP.is_set():
                raise RuntimeError("Đã dừng")
            error: ApiError | None = None
            network_error: Exception | None = None
            token = ""
            with self._human_lock:
                self._sync_binding(force_ip=force_ip)
                force_ip = False
                token = self.token()
                human = self._human_token_locked(page)
                headers = self._api_headers(path, payload, token, human)
                if extra_headers:
                    headers.update(extra_headers)
                try:
                    sess = self.session()
                    response = sess.post(
                        self.base + path,
                        json=payload,
                        headers=headers,
                        timeout=self.timeout,
                    )
                    self._inc_requests()
                except cffi_requests.RequestException as exc:
                    network_error = exc
                else:
                    try:
                        body = response.json() if response.text else {}
                    except ValueError:
                        body = {}
                    if not isinstance(body, dict):
                        body = {}
                    if response.ok:
                        self._settle_clearance_locked(response.headers, human, "")
                        return body
                    error = ApiError(response.status_code, body, response.text)
                    self._settle_clearance_locked(response.headers, human, error.code)

            if network_error is not None:
                net_tries += 1
                if net_tries > retries:
                    raise RuntimeError(f"Lỗi mạng ({self.base}): {network_error}") from network_error
                time.sleep(min(10.0, 2.0 * net_tries))
                force_ip = True
                continue
            if error is None:
                raise RuntimeError(f"Phản hồi không xác định từ {self.base}{path}")

            if error.code.startswith("token_") or error.human_check:
                kind = "token" if error.code.startswith("token_") else "human_check"
                if kind not in seen:
                    seen.add(kind)
                    if kind == "token":
                        self._forget_token(token)
                    force_ip = True
                    continue

            if (
                error.cooldown
                or error.daily
                or error.not_found
                or error.unknown_tool
                or error.status == 429
                or error.status < 500
            ):
                raise error
            net_tries += 1
            if net_tries > retries:
                raise error
            delay = (10 * (2 ** (net_tries - 1))) if error.status == 503 else (5 * net_tries)
            time.sleep(delay)
            force_ip = True

    def lookup(self, raw: str, service: str) -> dict:
        slug, _, mode, _, _ = SERVICES[service]
        if mode == "account":
            value = clean_name(raw, session=self.session())
            if not value:
                raise ApiError(400, {"code": "invalid_username", "message": "Username không hợp lệ"})
            return self.post(
                "/api/search",
                {"input": value, "type": "getUserDetails", "tool": slug},
            )
        value = raw.strip()
        if not value.startswith("http") and video_id(value):
            value = f"https://www.tiktok.com/@x/video/{video_id(value)}"
        return self.post(
            "/api/search",
            {"input": value, "type": "videoDetails", "tool": slug},
        )

    def send(self, service: str, info: dict, amount: int | None = None) -> dict:
        key = SERVICES[service][4]
        payload = {"type": SERVICES[service][3]}
        if key == "username":
            payload["username"] = str(info.get("username") or "")
            if info.get("user_id"):
                payload["user_id"] = str(info["user_id"])
        else:
            payload["aweme_id"] = str(info.get("aweme_id") or "")
            username = info.get("username") or (info.get("author") or {}).get("unique_id")
            if username:
                payload["username"] = str(username)
        if amount:
            payload["amount"] = amount
        ticket = info.get("a74nk")
        headers = {"x-a74nk": str(ticket)} if ticket else None
        return self.post("/api/process", payload, extra_headers=headers)


# ================= DIRECT FOLLOWER COUNT =================
#
# Đo live 2026-12-26: GET https://www.tiktok.com/@<user> (curl_cffi chrome133a,
# không cần cookie/Turnstile) trả HTML có <script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">;
# __DEFAULT_SCOPE__["webapp.user-detail"]["userInfo"]["stats"]["followerCount"] là số
# follow thật. VD @ducdz552 = 1852 qua nhiều session, ~0.5 giây/lần. Username không
# tồn tại trả statusCode 10221 ("user banned"), không có stats. Trang có thể đổi cấu
# trúc hoặc chặn theo IP, nên lỗi đọc chỉ cảnh báo và không làm dừng boost.

class FollowerReadError(RuntimeError):
    """Không đọc được follower count trực tiếp từ TikTok."""


def normalize_follow_user(value: str) -> str:
    user = str(value or "").strip().lstrip("@").strip().lower()
    if not user or not re.fullmatch(r"[a-z0-9._]{1,64}", user):
        raise FollowerReadError(f"Username TikTok không hợp lệ: {value!r}")
    return user


def parse_follower_count(html: str, username: str | None = None) -> int:
    if not isinstance(html, str) or not html:
        raise FollowerReadError("TikTok trả trang rỗng")
    match = re.search(
        r'<script[^>]*\bid=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
        html,
        re.S,
    )
    if not match:
        raise FollowerReadError("Không thấy dữ liệu profile TikTok trong trang")
    try:
        data = json.loads(match.group(1))
    except (TypeError, ValueError) as exc:
        raise FollowerReadError(f"Dữ liệu profile TikTok không đọc được: {exc}") from exc
    scope = data.get("__DEFAULT_SCOPE__") if isinstance(data, dict) else None
    detail = scope.get("webapp.user-detail") if isinstance(scope, dict) else None
    if not isinstance(detail, dict):
        raise FollowerReadError("TikTok không trả webapp.user-detail")
    status = detail.get("statusCode")
    if status not in (None, 0, "0"):
        message = str(detail.get("statusMsg") or "").strip()
        raise FollowerReadError(
            f"TikTok từ chối profile (statusCode {status}{': ' + message if message else ''})"
        )
    info = detail.get("userInfo")
    if not isinstance(info, dict):
        raise FollowerReadError("TikTok không trả userInfo")
    user = info.get("user") if isinstance(info.get("user"), dict) else {}
    unique_id = user.get("uniqueId")
    if username and unique_id and str(unique_id).lower() != username.lower():
        raise FollowerReadError(f"TikTok trả nhầm user @{unique_id} thay vì @{username}")
    stats = info.get("stats")
    count = stats.get("followerCount") if isinstance(stats, dict) else None
    if isinstance(count, str):
        digits = count.replace(",", "").strip()
        if digits.isdigit():
            count = int(digits)
    if isinstance(count, bool) or not isinstance(count, (int, float)):
        raise FollowerReadError("Trang TikTok không có followerCount")
    if isinstance(count, float):
        if not count.is_integer():
            raise FollowerReadError(f"followerCount không phải số nguyên: {count!r}")
        count = int(count)
    if count < 0:
        raise FollowerReadError(f"followerCount âm: {count}")
    return int(count)


class TikTokFollowerReader:
    """Đọc followerCount trực tiếp từ trang profile công khai của TikTok."""

    def __init__(
        self,
        impersonate: str = FOLLOWER_IMPERSONATE,
        timeout: float = FOLLOWER_TIMEOUT,
        tries: int = FOLLOWER_TRIES,
    ):
        self.impersonate = impersonate
        self.timeout = timeout
        self.tries = max(1, int(tries))

    def read(self, username: str) -> int:
        user = normalize_follow_user(username)
        url = FOLLOWER_URL.format(user=quote(user, safe=""))
        last_error: Exception | None = None
        for attempt in range(self.tries):
            if STOP.is_set():
                raise FollowerReadError("Đã dừng trước khi đọc follow")
            session = None
            response = None
            try:
                session = cffi_requests.Session(impersonate=self.impersonate)
                response = session.get(url, headers=FOLLOWER_HEADERS, timeout=self.timeout)
                if response.status_code != 200:
                    raise FollowerReadError(f"TikTok trả HTTP {response.status_code}")
                return parse_follower_count(response.text, user)
            except Exception as exc:  # network / parse / HTTP
                last_error = exc
                if attempt + 1 < self.tries and not STOP.is_set():
                    time.sleep(0.6 * (attempt + 1))
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        pass
        if isinstance(last_error, FollowerReadError):
            raise FollowerReadError(f"@{user}: {last_error}") from last_error
        raise FollowerReadError(f"@{user}: {type(last_error).__name__}: {last_error}") from last_error


class FollowerTracker:
    """Lưu mốc follow thật theo từng account, dùng chung cho mọi provider.

    - before: số follow đo trước lần boost đầu tiên (mốc gốc).
    - pending[task_key] = ready_at: các lần boost đã gửi, chờ tới lúc provider cho
      phép đơn kế tiếp mới đọc lại (đơn TikTok thường trả dần trong cooldown).
    - after/gain: số follow ở lần đọc khi đã có ít nhất một đơn tới hạn, và mức tăng
      thực = after - before. Đây là số của cả account, không phải công của riêng
      provider nào; vì vậy dashboard chỉ hiển thị một dòng cho mỗi account.
    """

    def __init__(self, reader=None, path: str | None = None, clock=None):
        self.reader = reader or TikTokFollowerReader()
        self.path = path
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self.accounts: dict[str, dict] = {}
        if self.path:
            self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for raw_user, raw in data.items():
            if not isinstance(raw, dict):
                continue
            try:
                user = normalize_follow_user(str(raw_user))
            except FollowerReadError:
                continue
            before = raw.get("before")
            if isinstance(before, bool) or not isinstance(before, (int, float)):
                continue
            after = raw.get("after")
            if isinstance(after, bool) or not isinstance(after, (int, float)):
                after = None
            current = raw.get("current")
            if isinstance(current, bool) or not isinstance(current, (int, float)):
                current = before
            pending: dict[str, float] = {}
            if isinstance(raw.get("pending"), dict):
                for key, ts in raw["pending"].items():
                    try:
                        pending[str(key)] = float(ts)
                    except (TypeError, ValueError):
                        continue
            self.accounts[user] = {
                "before": int(before),
                "before_at": float(raw.get("before_at") or 0.0),
                "after": int(after) if after is not None else None,
                "after_at": float(raw.get("after_at") or 0.0) if after is not None else None,
                "current": int(current),
                "current_at": float(raw.get("current_at") or raw.get("before_at") or 0.0),
                "updated_at": float(raw.get("updated_at") or raw.get("before_at") or 0.0),
                "last_send_at": float(raw.get("last_send_at") or 0.0),
                "pending": pending,
            }

    def _save_locked(self) -> None:
        if not self.path:
            return
        tmp = f"{self.path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.accounts, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def _snapshot_locked(self, user: str, error: str = "") -> dict:
        state = self.accounts.get(user) or {}
        before = state.get("before")
        after = state.get("after")
        measured = isinstance(before, int) and isinstance(after, int)
        pending = state.get("pending") or {}
        return {
            "user": user,
            "before": before if isinstance(before, int) else None,
            "after": after if measured else None,
            "gain": (after - before) if measured else None,
            "measured": measured,
            "current": state.get("current"),
            "before_at": state.get("before_at"),
            "after_at": state.get("after_at"),
            "updated_at": state.get("updated_at"),
            "pending": len(pending),
            "error": error,
        }

    def snapshot(self, username: str) -> dict:
        user = normalize_follow_user(username)
        with self._lock:
            return self._snapshot_locked(user)

    def observe(self, username: str) -> dict:
        """Đọc follow thật hiện tại; tự chốt 'after' nếu có đơn đã tới hạn."""
        user = normalize_follow_user(username)
        count: int | None = None
        error = ""
        try:
            count = int(self.reader.read(user))
            if count < 0:
                raise FollowerReadError(f"followerCount âm: {count}")
        except Exception as exc:  # lỗi mạng/parse không được làm chết boost
            error = str(exc) or type(exc).__name__
        now = float(self._clock())
        with self._lock:
            changed = False
            if count is not None:
                state = self.accounts.get(user)
                if state is None:
                    state = {
                        "before": count,
                        "before_at": now,
                        "after": None,
                        "after_at": None,
                        "current": count,
                        "current_at": now,
                        "updated_at": now,
                        "last_send_at": 0.0,
                        "pending": {},
                    }
                else:
                    state["current"] = count
                    state["current_at"] = now
                    pending = state.setdefault("pending", {})
                    due = [key for key, ts in pending.items() if float(ts) <= now]
                    if due:
                        for key in due:
                            pending.pop(key, None)
                        state["after"] = count
                        state["after_at"] = now
                    state["updated_at"] = now
                self.accounts[user] = state
                changed = True
            if changed:
                self._save_locked()
            return self._snapshot_locked(user, error=error)

    def note_boost(self, username: str, task_key: str, ready_at: float) -> dict | None:
        """Ghi nhận một đơn đã gửi thành công và mốc được phép đọc 'after'."""
        user = normalize_follow_user(username)
        now = float(self._clock())
        with self._lock:
            state = self.accounts.get(user)
            if state is None:
                return None
            state.setdefault("pending", {})[str(task_key)] = float(ready_at)
            state["last_send_at"] = now
            self._save_locked()
            return self._snapshot_locked(user)


def follow_task_fields(snapshot: dict) -> dict:
    measured = bool(snapshot.get("measured"))
    before = snapshot.get("before")
    after = snapshot.get("after")
    gain = snapshot.get("gain")
    return {
        "follow_before": before if isinstance(before, int) else None,
        "follow_after": after if measured and isinstance(after, int) else None,
        "follow_gain": gain if measured and isinstance(gain, int) else None,
        "follow_error": str(snapshot.get("error") or ""),
    }


# ================= RICH UI =================

def clear_screen() -> None:
    print("\033[2J\033[3J\033[H", end="", flush=True)
    console.clear()


def render_banner(subtitle_extra: str = "REALTIME STATS") -> None:
    clear_screen()
    lines = BANNER_ART.strip("\n").splitlines()
    styled = Text()
    for line_idx, line in enumerate(lines):
        for char_idx, ch in enumerate(line):
            color = GRADIENT_COLORS[(char_idx // 3 + line_idx) % len(GRADIENT_COLORS)]
            styled.append(ch, style=f"bold {color}")
        styled.append("\n")

    subtitle = Text()
    subtitle.append("⚡ ", style="bold #ffd60a")
    subtitle.append("TIKTOK AUTO BOOST", style="bold #00f5d4")
    subtitle.append("  •  ", style="dim white")
    subtitle.append("TF + FM", style="bold #ff007f")
    subtitle.append("  •  ", style="dim white")
    subtitle.append(subtitle_extra.upper(), style="bold #9b5de5")
    subtitle.append(" ⚡", style="bold #ffd60a")

    panel = Panel(
        Align.center(styled + Text("\n") + subtitle),
        border_style="bright_magenta",
        box=box.DOUBLE_EDGE,
        padding=(0, 2),
        title="[bold #00f5d4]★ SYSTEM ONLINE ★[/]",
        subtitle="[bold #ff9e00]TikFollowers & TikFames[/]",
    )
    console.print(panel)


class Dashboard:
    def __init__(self, service_title: str):
        self.service_title = service_title
        self.lock = threading.Lock()
        self.tasks: dict[str, dict] = {}
        self.follows: dict[str, dict] = {}
        self.round_num = 1
        self.last_status_msg = ""
        self.ip = ""

    def add(self, task: dict) -> None:
        with self.lock:
            self.tasks[task["key"]] = task

    def update(self, key: str, **fields) -> None:
        with self.lock:
            if key in self.tasks:
                self.tasks[key].update(fields)

    def update_follow(self, user: str, snapshot: dict) -> None:
        """Cập nhật bảng follow thật và đồng bộ các task cùng account."""
        fields = follow_task_fields(snapshot)
        with self.lock:
            state = dict(self.follows.get(user) or {})
            state.update(
                {
                    "user": user,
                    "before": snapshot.get("before"),
                    "after": snapshot.get("after"),
                    "gain": snapshot.get("gain"),
                    "measured": bool(snapshot.get("measured")),
                    "pending": int(snapshot.get("pending") or 0),
                    "before_at": snapshot.get("before_at"),
                    "after_at": snapshot.get("after_at"),
                    "updated_at": snapshot.get("updated_at"),
                    "error": str(snapshot.get("error") or ""),
                }
            )
            self.follows[user] = state
            for task in self.tasks.values():
                if task.get("follow_user") == user:
                    task.update(fields)

    def snapshot_tasks(self) -> list[dict]:
        with self.lock:
            return [dict(t) for t in self.tasks.values()]

    def set_round(self, num: int) -> None:
        with self.lock:
            self.round_num = num

    def set_note(self, msg: str) -> None:
        with self.lock:
            self.last_status_msg = msg

    def set_ip(self, ip: str) -> None:
        with self.lock:
            self.ip = ip or ""

    def _banner_title(self) -> str:
        # Caller (render) already holds self.lock; do not re-acquire the non-reentrant Lock.
        title = self.service_title
        ip = self.ip
        return f"{title}  •  IP {ip}" if ip else title

    def _format_status(self, task: dict) -> str:
        st = str(task.get("status") or "đang chờ")
        note = str(task.get("note") or "")
        ready_at = float(task.get("ready_at") or 0.0)
        rem = ready_at - time.time()

        if st == "hoàn tất":
            if rem > 0:
                wake = dt.datetime.fromtimestamp(ready_at).strftime("%H:%M:%S")
                return f"[bold #38b000]✔ Xong[/] [dim](lại {wake})[/]"
            return "[bold #38b000]✔ Hoàn tất[/]"
        if st == "cooldown":
            if rem > 0:
                return f"[bold #ff9e00]⏳ Chờ {human(rem)}[/]"
            return "[bold #ff9e00]⏳ Hết cooldown[/]"
        if st == "hết lượt ngày":
            if rem > 0:
                return f"[bold #ff9e00]⚠ Hết lượt ({human(rem)})[/]"
            return "[bold #ff9e00]⚠ Hết lượt ngày[/]"
        if st == "đang tra cứu":
            return "[bold #00bbf9]🔎 Đang tìm…[/]"
        if st == "đang gửi":
            return "[bold #00f5d4]🚀 Đang gửi…[/]"
        if st == "không tìm thấy":
            return "[bold #ff4d6d]✖ Không tìm thấy[/]"
        if st == "bỏ qua":
            return f"[bold #ff4d6d]✖ {short_error(note, 28)}[/]"
        if st in ("lỗi", "lỗi server"):
            return f"[bold #ff4d6d]✖ {short_error(note, 34)}[/]"
        return "[dim]Chờ chạy…[/]"

    def build_table(self) -> Table:
        table = Table(
            title=f"[bold #00f5d4]📊 BẢNG THỐNG KÊ  •  {self.service_title.upper()}  •  VÒNG #{self.round_num}[/]",
            box=box.HEAVY_HEAD,
            border_style="#9b5de5",
            header_style="bold #ffd60a",
            show_lines=True,
            expand=True,
        )
        table.add_column("#", justify="center", width=3, style="dim")
        table.add_column("NGUỒN", width=13)
        table.add_column("LOẠI", width=7, justify="center")
        table.add_column("MỤC TIÊU", style="bold #00bbf9")
        table.add_column("API BÁO", justify="right", width=9, style="bold #38b000")
        table.add_column("TRẠNG THÁI", style="white")

        tasks = list(self.tasks.values())
        totals_by_svc: dict[str, int] = {}

        for i, task in enumerate(tasks, start=1):
            pid = str(task.get("provider") or "")
            plabel = "TF" if pid == "tikfollowers" else ("FM" if pid == "tikfames" else str(task.get("provider_label") or pid))
            pcolor = "#00f5d4" if pid == "tikfollowers" else "#ff007f"
            svc = str(task.get("service") or "1")
            meta = SERVICE_META.get(svc, {"badge": "TASK", "emoji": "•", "color": "white", "unit": ""})
            label = str(task.get("label") or task.get("raw") or "")
            delivered = int(task.get("delivered") or 0)
            totals_by_svc[svc] = totals_by_svc.get(svc, 0) + delivered

            table.add_row(
                str(i),
                f"[bold {pcolor}]{plabel}[/] [dim]{task.get('provider_label', '')}[/]",
                f"[bold {meta['color']}]{meta['badge']}[/]",
                label,
                f"+{delivered:,}",
                self._format_status(task),
            )

        table.add_section()
        grand_total = sum(totals_by_svc.values())
        summary_parts = [
            f"{SERVICE_META[s]['badge']}: +{v:,}"
            for s, v in sorted(totals_by_svc.items())
            if s in SERVICE_META
        ]
        table.add_row(
            "★",
            "[bold #ff007f]TỔNG[/]",
            "[bold #ffd60a]ALL[/]",
            f"[dim]{' • '.join(summary_parts) if summary_parts else '—'}[/]",
            f"[bold #ffd60a]+{grand_total:,}[/]",
            f"[bold #00f5d4]{len(tasks)} tác vụ[/]",
        )
        return table

    def _follow_status(self, state: dict) -> str:
        error = str(state.get("error") or "")
        pending = int(state.get("pending") or 0)
        before_at = state.get("before_at")
        after_at = state.get("after_at")
        measured = bool(state.get("measured"))
        stamp = after_at if measured and after_at else before_at
        try:
            clock = dt.datetime.fromtimestamp(float(stamp)).strftime("%H:%M:%S") if stamp else ""
        except (TypeError, ValueError, OSError):
            clock = ""
        if error:
            return f"[bold #ff4d6d]⚠ {escape(short_error(error, 34))}[/]"
        if not measured:
            if pending > 0:
                return f"[bold #ff9e00]đang buff[/] [dim](đọc lúc {clock or '—'})[/]"
            return f"[dim]chờ sau buff (đọc lúc {clock or '—'})[/]"
        suffix = " • đang buff" if pending > 0 else ""
        return f"[dim]đo lúc {clock or '—'}{suffix}[/]"

    def build_follow_table(self) -> Table:
        table = Table(
            title="[bold #00bbf9]👥 FOLLOW THỰC TẾ  •  đọc trực tiếp TikTok  •  trước → sau[/]",
            box=box.SIMPLE_HEAVY,
            border_style="#00bbf9",
            header_style="bold #ffd60a",
            show_lines=True,
            expand=True,
        )
        table.add_column("MỤC TIÊU", style="bold #00bbf9")
        table.add_column("TRƯỚC", justify="right", width=8)
        table.add_column("SAU", justify="right", width=8)
        table.add_column("TĂNG THỰC", justify="right", width=11)
        table.add_column("CẬP NHẬT", style="white")

        for user in sorted(self.follows):
            state = self.follows[user]
            before = state.get("before")
            measured = bool(state.get("measured"))
            after = state.get("after") if measured else None
            gain = state.get("gain") if measured else None
            before_text = f"{int(before):,}" if isinstance(before, int) else "—"
            after_text = f"{int(after):,}" if isinstance(after, int) else "—"
            if not measured or not isinstance(gain, int):
                gain_text = "[dim]chờ đo[/]"
            elif gain > 0:
                gain_text = f"[bold #38b000]+{gain:,}[/]"
            elif gain < 0:
                gain_text = f"[bold #ff4d6d]{gain:,}[/]"
            else:
                gain_text = "[dim]0[/]"
            table.add_row(
                f"@{escape(str(user))}",
                before_text,
                after_text,
                gain_text,
                self._follow_status(state),
            )
        return table

    def render(self) -> None:
        with self.lock:
            render_banner(self._banner_title())
            console.print(self.build_table())
            if self.follows:
                console.print(self.build_follow_table())
            if self.last_status_msg:
                console.print(f"[dim]{self.last_status_msg}[/]")


def start_ip_monitor(
    watchers: dict[str, IpWatcher],
    dashboard: Dashboard,
    stop_event: threading.Event,
) -> threading.Thread:
    last_gen = {pid: watcher.generation for pid, watcher in watchers.items()}

    def loop() -> None:
        while not stop_event.wait(IP_MONITOR_INTERVAL):
            if STOP.is_set():
                break
            changed: list[str] = []
            for pid, watcher in watchers.items():
                ip, gen = watcher.current()
                if gen != last_gen.get(pid, 0):
                    last_gen[pid] = gen
                    label = PROVIDERS.get(pid, (pid, ""))[0]
                    changed.append(f"{label}: {ip or '?'}")
            current = format_ips(watcher.ip for watcher in watchers.values())
            if current:
                dashboard.set_ip(current)
            if changed:
                dashboard.set_note(
                    "IP công khai đổi (" + ", ".join(changed) + ") → phiên, request token và clearance cũ sẽ tự lấy lại."
                )

    thread = threading.Thread(target=loop, name="ip-monitor", daemon=True)
    thread.start()
    return thread


def countdown_sleep(seconds: float, dashboard: Dashboard) -> None:
    total_sec = max(1, int(round(seconds)))
    wake_ts = time.time() + total_sec
    wake_time = dt.datetime.fromtimestamp(wake_ts).strftime("%H:%M:%S")

    dashboard.render()
    console.print("[dim]Nhấn Ctrl+C để dừng & giữ nguyên thống kê.[/]\n")

    with Progress(
        TextColumn("[bold #ff9e00]⏳ ĐẾM NGƯỢC[/]"),
        BarColumn(bar_width=None, style="#2b2d42", complete_style="#00f5d4", finished_style="#38b000"),
        TextColumn("[bold #ffd60a]{task.fields[clock]}[/]"),
        TimeRemainingColumn(),
        console=console,
        expand=True,
    ) as progress:
        task = progress.add_task("wait", total=total_sec, clock=f"lúc {wake_time}")
        for _ in range(total_sec):
            if STOP.is_set():
                break
            remaining = max(0, int(round(wake_ts - time.time())))
            mins, secs = divmod(remaining, 60)
            progress.update(
                task,
                completed=total_sec - remaining,
                clock=f"{mins:02d}:{secs:02d} (lúc {wake_time})",
            )
            if remaining <= 0:
                break
            time.sleep(1)


# ================= STATE & TASKS =================

def load_lines(path: str | None = None, inline: str | None = None) -> list[str]:
    values: list[str] = []
    if inline:
        values.extend(re.split(r"[,\n]+", inline))
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as handle:
            values.extend(handle.read().splitlines())
    result: list[str] = []
    for raw in values:
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        host = (urlparse(value).hostname or "").lower()
        if host and host in PROVIDER_HOSTS:
            continue
        result.append(value)
    return list(dict.fromkeys(result))


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(tasks_snap: list[dict]) -> None:
    fields = (
        "provider",
        "service",
        "raw",
        "label",
        "delivered",
        "ok",
        "note",
        "ready_at",
        "follow_user",
        "follow_before",
        "follow_after",
        "follow_gain",
        "follow_error",
    )
    with STATE_LOCK:
        data = load_state()
        for t in tasks_snap:
            k = t.get("key")
            if not k:
                continue
            merged = dict(data.get(k) or {})
            for x in fields:
                if x in t:
                    merged[x] = t[x]
            data[k] = merged
        tmp = f"{STATE_FILE}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, STATE_FILE)
        except OSError:
            pass


def normalize_target(raw: str, mode: str, session=None) -> tuple[str, str]:
    resolved = resolve_short_url(raw, session=session)
    if mode == "video":
        vid = video_id(resolved)
        return resolved, (vid if vid else resolved.lower())
    user = clean_name(resolved, session=session)
    return resolved, (user.lower() if user else resolved.lower())


def is_video_hint(value: str) -> bool:
    low = value.strip().lower()
    if "/video/" in low or "/photo/" in low:
        return True
    if any(tok in low for tok in ("vt.tiktok.com", "vm.tiktok.com")):
        return True
    if video_id(value):
        return True
    if low.startswith(("http://", "https://", "www.")) and not re.search(r"/@[A-Za-z0-9._]+/?(?:\?.*)?$", low):
        return True
    return False


def classify_target(raw: str, session=None) -> tuple[str, str, str]:
    text = raw.strip()
    if text.lower().startswith(("www.", "vt.tiktok.com", "vm.tiktok.com")):
        text = "https://" + text.lstrip("/")
    resolved = resolve_short_url(text, session=session)
    vid = video_id(resolved)
    if vid:
        return "video", resolved, vid
    if is_video_hint(resolved):
        return "video", resolved, resolved.lower()
    user = clean_name(resolved, session=session)
    return "account", resolved, (user.lower() if user else resolved.lower())


def task_for(
    raw: str,
    target: str,
    service: str,
    saved: dict,
    provider: str,
    group_idx: int = 0,
    group_name: str = "",
) -> dict:
    provider_label = PROVIDERS[provider][0]
    slug = SERVICES[service][0]
    key = f"{provider}:{service}:{target}"
    old = saved.get(key) if isinstance(saved.get(key), dict) else {}
    saved_ready = float(old.get("ready_at") or 0.0)
    ready_at = saved_ready if saved_ready > time.time() else 0.0
    return {
        "key": key,
        "provider": provider,
        "provider_label": provider_label,
        "service": service,
        "service_slug": slug,
        "group_idx": group_idx,
        "group_name": group_name or f"#{group_idx}",
        "raw": raw,
        "label": old.get("label") or raw,
        "info": None,
        "delivered": int(old.get("delivered") or 0),
        "last_gain": 0,
        "ok": int(old.get("ok") or 0),
        "note": str(old.get("note") or ""),
        "follow_user": str(old.get("follow_user") or ""),
        "follow_before": old.get("follow_before") if isinstance(old.get("follow_before"), int) else None,
        "follow_after": old.get("follow_after") if isinstance(old.get("follow_after"), int) else None,
        "follow_gain": old.get("follow_gain") if isinstance(old.get("follow_gain"), int) else None,
        "follow_error": str(old.get("follow_error") or ""),
        "status": "cooldown" if ready_at > time.time() else "đang chờ",
        "ready_at": ready_at,
        "tries": 0,
        "dead": False,
    }


def amount_from(response: dict) -> int:
    value = (response.get("delivery") or {}).get("amount")
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def process_task(
    cli: ProviderClient,
    task: dict,
    amount: int | None,
    cooldown: float,
    dashboard: Dashboard,
    follower_tracker: FollowerTracker | None = None,
) -> None:
    if STOP.is_set() or task.get("dead"):
        return
    service = task["service"]

    try:
        info = task.get("info")
        if not info:
            dashboard.update(task["key"], status="đang tra cứu")
            dashboard.render()
            info = cli.lookup(task["raw"], service)
            task["info"] = info
            if SERVICES[service][2] == "account":
                label = f"@{info.get('username') or clean_name(task['raw'])}"
            else:
                label = str(info.get("aweme_id") or video_id(task["raw"]) or task["raw"])
            task["label"] = label
            dashboard.update(task["key"], label=label)

        follow_user = ""
        follow_snapshot: dict | None = None
        if service == "1" and follower_tracker is not None:
            raw_user = str(info.get("username") or clean_name(task["raw"]) or "").strip()
            try:
                follow_user = normalize_follow_user(raw_user)
            except FollowerReadError as error:
                task["follow_error"] = str(error)
            else:
                task["follow_user"] = follow_user
                dashboard.update(task["key"], status="đang đọc follow")
                dashboard.render()
                follow_snapshot = follower_tracker.observe(follow_user)
                task.update(follow_task_fields(follow_snapshot))
                dashboard.update_follow(follow_user, follow_snapshot)

        dashboard.update(task["key"], status="đang gửi")
        dashboard.render()
        response = cli.send(service, info, amount=amount)
        delivered = amount_from(response)
        next_at = as_epoch(response.get("next_at"))
        ready_at = next_at if next_at and next_at > time.time() else (time.time() + cooldown)
        if follow_user and follower_tracker is not None:
            pending_snapshot = follower_tracker.note_boost(follow_user, task["key"], ready_at)
            if pending_snapshot is not None and not str((follow_snapshot or {}).get("error") or ""):
                task.update(follow_task_fields(pending_snapshot))
                dashboard.update_follow(follow_user, pending_snapshot)

        task["delivered"] = int(task.get("delivered") or 0) + delivered
        task["last_gain"] = delivered
        task["ok"] = int(task.get("ok") or 0) + 1
        task["tries"] = 0
        task["note"] = ""
        task["ready_at"] = ready_at
        dashboard.update(
            task["key"],
            status="hoàn tất",
            delivered=task["delivered"],
            last_gain=delivered,
            ok=task["ok"],
            note="",
            ready_at=ready_at,
        )
    except SolverFatal as error:
        task["dead"] = True
        task["note"] = str(error)
        dashboard.set_note(f"⚠ {error}")
        dashboard.update(task["key"], status="lỗi", note=str(error))
    except ClearanceError as error:
        task["tries"] = int(task.get("tries") or 0) + 1
        delay = min(300, 20 * task["tries"])
        task["ready_at"] = time.time() + delay
        task["note"] = str(error)
        dashboard.set_note(f"⚠ {error}")
        if task["tries"] >= MAX_TRIES:
            task["dead"] = True
            dashboard.update(task["key"], status="lỗi", note=str(error))
        else:
            dashboard.update(task["key"], status="lỗi server", ready_at=task["ready_at"], note=str(error))
    except ApiError as error:
        if error.not_found:
            task["dead"] = True
            dashboard.update(task["key"], status="không tìm thấy", note=error.message)
            return
        if error.unknown_tool:
            task["dead"] = True
            dashboard.update(task["key"], status="bỏ qua", note=error.message)
            return
        if error.daily:
            wake = error.wake_at() or next_midnight()
            task["ready_at"] = wake
            dashboard.update(task["key"], status="hết lượt ngày", ready_at=wake, note=error.message)
            return
        if error.cooldown:
            wake = error.wake_at() or (time.time() + cooldown)
            task["ready_at"] = wake
            dashboard.update(task["key"], status="cooldown", ready_at=wake, note=error.message)
            return
        task["tries"] = int(task.get("tries") or 0) + 1
        delay = min(300, 30 * task["tries"])
        task["ready_at"] = time.time() + delay
        if task["tries"] >= MAX_TRIES:
            task["dead"] = True
            dashboard.update(task["key"], status="lỗi", note=error.message)
        else:
            dashboard.update(task["key"], status="lỗi server", ready_at=task["ready_at"], note=error.message)
    except Exception as error:
        task["tries"] = int(task.get("tries") or 0) + 1
        delay = min(300, 15 * task["tries"])
        task["ready_at"] = time.time() + delay
        if task["tries"] >= MAX_TRIES:
            task["dead"] = True
            dashboard.update(task["key"], status="lỗi", note=str(error))
        else:
            dashboard.update(task["key"], status="lỗi", ready_at=task["ready_at"], note=str(error))


def run(
    clients: dict[str, ProviderClient],
    tasks: list[dict],
    workers: int,
    amount: int | None,
    cooldown: float,
    dashboard: Dashboard,
    follower_tracker: FollowerTracker | None = None,
) -> None:
    pending: dict[Future, dict] = {}
    round_num = 1
    dashboard.set_round(round_num)
    had_batch = False

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        try:
            while not STOP.is_set():
                now_ts = time.time()
                live = [t for t in tasks if not t.get("dead")]
                if not live and not pending:
                    break

                in_flight = {t["key"] for t in pending.values()}
                ready = [
                    t for t in live
                    if t["key"] not in in_flight and float(t.get("ready_at") or 0.0) <= now_ts
                ]

                if ready:
                    had_batch = True
                    free_slots = max(0, workers - len(pending))
                    for task in ready[:free_slots]:
                        cli = clients[task["provider"]]
                        fut = pool.submit(process_task, cli, task, amount, cooldown, dashboard, follower_tracker)
                        pending[fut] = task

                if pending:
                    done, _ = wait(list(pending.keys()), timeout=1.0, return_when=FIRST_COMPLETED)
                    for fut in done:
                        pending.pop(fut, None)
                    if done:
                        save_state(dashboard.snapshot_tasks())
                        dashboard.render()
                    continue

                wakes = [
                    float(t.get("ready_at") or 0.0)
                    for t in live
                    if float(t.get("ready_at") or 0.0) > now_ts
                ]
                if not wakes:
                    break

                wake = min(wakes)
                remaining = wake - time.time()
                countdown_sleep(remaining, dashboard)
                if had_batch and not STOP.is_set():
                    round_num += 1
                    dashboard.set_round(round_num)
                    had_batch = False
        except KeyboardInterrupt:
            STOP.set()
        finally:
            save_state(dashboard.snapshot_tasks())


# ================= CLI PROMPTS =================

def resolve_providers(choice: str) -> list[str]:
    if choice == "all":
        return list(PROVIDERS.keys())
    return [choice] if choice in PROVIDERS else list(PROVIDERS.keys())


def choose_service() -> str:
    render_banner("CHỌN DỊCH VỤ")
    table = Table(box=box.ROUNDED, border_style="#00bbf9", show_header=False, expand=True)
    table.add_column("KEY", width=5, justify="center", style="bold #ffd60a")
    table.add_column("SERVICE", style="bold white")
    for key, data in SERVICES.items():
        meta = SERVICE_META[key]
        table.add_row(key, f"[{meta['color']}]{meta['emoji']} {data[1]}[/]")
    table.add_row(ALL_CHOICE, "[bold #ff007f]⚡ All (Followers + Likes + Views + Shares)[/]")
    console.print(table)

    valid = set(SERVICES.keys()) | {ALL_CHOICE, "all"}
    while True:
        choice = Prompt.ask(f"[bold #ffd60a]❯ Chọn dịch vụ [1-{ALL_CHOICE}][/]").strip().lower()
        if choice in valid:
            return ALL_CHOICE if choice == "all" else choice
        console.print(f"[bold #ff4d6d]✖ Vui lòng chọn từ 1 đến {ALL_CHOICE} (hoặc all).[/]")


def prompt_line(prompt: str) -> str:
    try:
        return Prompt.ask(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def collect_interactive_all_groups(
    default_file: str | None = None,
) -> tuple[list[tuple[list[str], list[str]]], list[str]]:
    console.print("[dim]Nhập từng acc theo thứ tự (Enter ở cả hồ sơ và video để kết thúc).[/]")
    groups: list[tuple[list[str], list[str]]] = []
    mixed_inputs: list[str] = []
    idx = 1
    while True:
        raw_profile = prompt_line(f"[bold #ff007f]Acc #{idx} - Hồ sơ/username (Enter bỏ qua)[/]")
        raw_video = prompt_line(f"[bold #00f5d4]Acc #{idx} - Link video/ID (Enter bỏ qua)[/]")
        if not raw_profile and not raw_video:
            break
        profiles = load_lines(inline=raw_profile) if raw_profile else []
        videos = load_lines(inline=raw_video) if raw_video else []
        if profiles or videos:
            groups.append((profiles, videos))
            idx += 1
    if not groups and default_file and os.path.exists(default_file):
        mixed_inputs = load_lines(path=default_file)
    return groups, mixed_inputs


def main() -> None:
    # Bị kill bằng SIGTERM/SIGHUP (timeout, Termux đóng shell...) vẫn đi qua finally
    # để tắt Chromium/Xvfb ẩn và dọn profile tạm, không để tiến trình mồ côi.
    def _on_terminate(signum, frame):
        STOP.set()
        raise KeyboardInterrupt

    for _sig_name in ("SIGTERM", "SIGHUP"):
        _sig = getattr(signal, _sig_name, None)
        if _sig is not None:
            try:
                signal.signal(_sig, _on_terminate)
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="TikTok Auto Boost (Rich UI + curl_cffi)")
    parser.add_argument("-p", "--provider", default=DEFAULT_PROVIDER, help="tikfollowers / tikfames / all")
    parser.add_argument("-s", "--service", default="auto", help="auto (mặc định), 1 followers, 2 likes, 3 views, 4 shares, 5/all")
    parser.add_argument("-u", "--input", default="", help="username hoặc link (cách bằng dấu phẩy)")
    parser.add_argument("--profile", default="", help="danh sách hồ sơ TikTok cho chế độ all")
    parser.add_argument("--video", default="", help="danh sách video TikTok cho chế độ all")
    parser.add_argument("-f", "--file", default=DEFAULT_FILE, help="file mỗi dòng một username/link")
    parser.add_argument("-a", "--amount", type=int, default=0)
    parser.add_argument("-w", "--workers", type=int, default=2)
    parser.add_argument("--cooldown", type=float, default=900.0)
    parser.add_argument("--solver", default="auto", help="auto / chromium / chrome / capsolver / 2captcha / none")
    parser.add_argument("--solver-key", default="", help="API key của solver (hoặc env CAPSOLVER_API_KEY / TWOCAPTCHA_API_KEY)")
    parser.add_argument("--solver-base", default="", help="ghi đè endpoint solver (tùy chọn)")
    parser.add_argument("--chrome-cdp", default="", help="URL CDP của Chrome/Chromium đã bật sẵn (mặc định env CHROME_CDP_URL hoặc http://127.0.0.1:9222)")
    parser.add_argument("--chrome-launch", action="store_true", help="Mở Chrome Android thật qua adb (bắt buộc kèm --chrome-headed; cửa sổ sẽ chiếm màn hình)")
    parser.add_argument("--chrome-headed", action="store_true", help="Xác nhận cho phép mở Chrome Android hiện trên màn hình khi dùng --chrome-launch")
    parser.add_argument("--chromium-bin", default="", help="Đường dẫn Chromium/Chrome/Edge cho --solver chromium (mặc định tự tìm trong PATH/Windows)")
    parser.add_argument("--chromium-visible", action="store_true", help="Trên Windows: hiện cửa sổ Chrome thay vì đẩy ra ngoài màn hình (mặc định ẩn ngoài màn hình)")
    parser.add_argument("--xvfb-bin", default="", help="Đường dẫn Xvfb cho --solver chromium trên Linux/Android (mặc định tự tìm trong PATH)")
    args = parser.parse_args()

    provider_ids = resolve_providers((args.provider or DEFAULT_PROVIDER).lower())
    service_choice = (args.service or "auto").strip().lower()
    if service_choice == "all":
        service_choice = ALL_CHOICE
    elif service_choice == "menu":
        service_choice = choose_service()
    elif service_choice not in (set(SERVICES.keys()) | {ALL_CHOICE, "auto"}):
        service_choice = "auto"

    all_groups: list[tuple[list[str], list[str]]] = []
    mixed_inputs: list[str] = []
    single_inputs: list[str] = []

    if service_choice == "auto":
        if args.input:
            mixed_inputs = load_lines(inline=args.input)
        elif args.file and os.path.exists(args.file):
            mixed_inputs = load_lines(path=args.file)
        if not mixed_inputs:
            render_banner("AUTO FOLLOW / VIEW")
            console.print("[dim]Tự nhận diện: @username / link hồ sơ → Follow • Link / ID video → View[/]")
            mixed_inputs = load_lines(
                inline=prompt_line("[bold #00f5d4]❯ Nhập @username hoặc link video (cách bằng dấu phẩy)[/]")
            )
        if not mixed_inputs:
            console.print("[bold #ff4d6d]✖ Không có mục nào hợp lệ.[/]")
            return
    elif service_choice == ALL_CHOICE:
        profiles = load_lines(inline=args.profile)
        videos = load_lines(inline=args.video)
        if profiles or videos:
            count = max(len(profiles), len(videos))
            for i in range(count):
                p_list = [profiles[i]] if i < len(profiles) else []
                v_list = [videos[i]] if i < len(videos) else []
                all_groups.append((p_list, v_list))
        elif args.input:
            mixed_inputs = load_lines(inline=args.input)
        else:
            all_groups, mixed_inputs = collect_interactive_all_groups(args.file)
        if not all_groups and not mixed_inputs:
            console.print("[bold #ff4d6d]✖ Không có hồ sơ hoặc video nào hợp lệ.[/]")
            return
    else:
        if args.input:
            single_inputs = load_lines(inline=args.input)
        elif args.file and os.path.exists(args.file):
            single_inputs = load_lines(path=args.file)
        if not single_inputs:
            mode = SERVICES[service_choice][2]
            prompt = (
                "[bold #00bbf9]❯ Username / link hồ sơ (cách bằng dấu phẩy)[/]"
                if mode == "account"
                else "[bold #38b000]❯ Link / ID video (cách bằng dấu phẩy)[/]"
            )
            single_inputs = load_lines(inline=prompt_line(prompt))
        if not single_inputs:
            console.print("[bold #ff4d6d]✖ Không có mục nào hợp lệ.[/]")
            return

    if service_choice == "auto":
        service_title = "AUTO (FOLLOW + VIEW)"
    elif service_choice == ALL_CHOICE:
        service_title = "All (FLO+LIKE+VIEW+SHAR)"
    else:
        service_title = SERVICES[service_choice][1]
    dashboard = Dashboard(service_title)
    saved = load_state()
    follower_tracker = FollowerTracker(TikTokFollowerReader(), path=FOLLOWERS_FILE)
    clients: dict[str, ProviderClient] = {}

    try:
        solver_provider, solver_key, solver_base = resolve_solver_config(args)
    except ValueError as error:
        console.print(f"[bold #ff4d6d]✖ {error}[/]")
        return
    solver: TurnstileSolver | ChromeCdpSolver | None = None
    if solver_provider == "chrome":
        if args.chrome_launch and not args.chrome_headed:
            console.print(
                "[bold #ff4d6d]✖ Chrome Android không có chế độ ẩn thật: cờ --headless bị bỏ qua, "
                "ChromeTabbedActivity vẫn chiếm màn hình chính. Dùng --solver chromium "
                "(Chromium headed trong Xvfb ẩn, không mở cửa sổ), hoặc thêm --chrome-headed nếu "
                "thật sự muốn mở Chrome Android trên màn hình.[/]"
            )
            return
        try:
            solver = ChromeCdpSolver(
                cdp_url=solver_key or None,
                launch=args.chrome_launch,
            )
        except ClearanceError as error:
            console.print(f"[bold #ff4d6d]✖ {error}[/]")
            return
    elif solver_provider == "chromium":
        try:
            solver = ChromeCdpSolver(
                launch_local=True,
                chromium_bin=args.chromium_bin or None,
                xvfb_bin=args.xvfb_bin or None,
                hidden_offscreen=not bool(getattr(args, "chromium_visible", False)),
            )
        except ClearanceError as error:
            console.print(f"[bold #ff4d6d]✖ {error}[/]")
            return
    elif solver_provider:
        solver = TurnstileSolver(solver_provider, solver_key, base=solver_base)

    watchers: dict[str, IpWatcher] = {
        pid: IpWatcher(endpoints=provider_ip_endpoints(PROVIDERS[pid][1]))
        for pid in provider_ids
    }
    try:
        for watcher in watchers.values():
            watcher.current(force=True)
        dashboard.set_ip(format_ips(watcher.ip for watcher in watchers.values()))

        render_banner(f"{service_title}  •  IP {dashboard.ip}" if dashboard.ip else service_title)
        monitor_stop = threading.Event()
        monitor_thread: threading.Thread | None = None
        try:
            for pid in provider_ids:
                label, base_url = PROVIDERS[pid]
                cli = ProviderClient(
                    pid,
                    base_url,
                    pool=max(2, args.workers),
                    solver=solver,
                    ip_watcher=watchers[pid],
                )
                with console.status(f"[bold #00bbf9]Đang lấy token {label}…[/]", spinner="dots12"):
                    try:
                        cli.token()
                        clients[pid] = cli
                        console.print(f"  [bold #38b000]✔ {label}:[/] token sẵn sàng")
                    except RuntimeError as error:
                        cli.close()
                        console.print(f"  [bold #ff4d6d]✖ {label}:[/] {error}")

            if not clients:
                console.print("[bold #ff4d6d]✖ Không lấy được token từ nguồn nào.[/]")
                return

            if solver is None:
                blocked = [pid for pid, cli in clients.items() if cli.human_required]
                if blocked:
                    for pid in blocked:
                        clients.pop(pid).close()
                    if not clients:
                        console.print(
                            "[bold #ff4d6d]✖ Cloudflare Turnstile (x-human-check) đang bật nhưng chưa có solver.[/]"
                        )
                        console.print(escape(solver_install_help()))
                        return
                    names = ", ".join(PROVIDERS.get(pid, (pid, ""))[0] for pid in blocked)
                    dashboard.set_note(
                        f"⚠ Bỏ qua {names}: Cloudflare Turnstile (x-human-check) đang bật nhưng chưa có solver. "
                        "Cài Chromium/Chrome hoặc đặt CAPSOLVER_API_KEY / TWOCAPTCHA_API_KEY."
                    )

            monitor_thread = start_ip_monitor(watchers, dashboard, monitor_stop)
            init_session = next(iter(clients.values())).session()
            tasks: list[dict] = []

            if service_choice == "auto":
                for idx, raw_m in enumerate(mixed_inputs, start=1):
                    mode, resolved, target = classify_target(raw_m, session=init_session)
                    svc_id = "1" if mode == "account" else "3"
                    for pid in clients:
                        t = task_for(resolved, target, svc_id, saved, pid, idx, raw_m)
                        tasks.append(t)
                        dashboard.add(t)
            elif service_choice == ALL_CHOICE:
                group_idx = 1
                for p_list, v_list in all_groups:
                    gname = " / ".join(p_list[:1] + v_list[:1])
                    for raw_p in p_list:
                        resolved, target = normalize_target(raw_p, "account", session=init_session)
                        for svc_id in ACCOUNT_SERVICES:
                            for pid in clients:
                                t = task_for(resolved, target, svc_id, saved, pid, group_idx, gname)
                                tasks.append(t)
                                dashboard.add(t)
                    for raw_v in v_list:
                        resolved, target = normalize_target(raw_v, "video", session=init_session)
                        for svc_id in VIDEO_SERVICES:
                            for pid in clients:
                                t = task_for(resolved, target, svc_id, saved, pid, group_idx, gname)
                                tasks.append(t)
                                dashboard.add(t)
                    group_idx += 1

                for raw_m in mixed_inputs:
                    mode, resolved, target = classify_target(raw_m, session=init_session)
                    svc_list = ACCOUNT_SERVICES if mode == "account" else VIDEO_SERVICES
                    for svc_id in svc_list:
                        for pid in clients:
                            t = task_for(resolved, target, svc_id, saved, pid, group_idx, raw_m)
                            tasks.append(t)
                            dashboard.add(t)
                    group_idx += 1
            else:
                mode = SERVICES[service_choice][2]
                for idx, raw_item in enumerate(single_inputs, start=1):
                    resolved, target = normalize_target(raw_item, mode, session=init_session)
                    for pid in clients:
                        t = task_for(resolved, target, service_choice, saved, pid, idx, raw_item)
                        tasks.append(t)
                        dashboard.add(t)

            dashboard.render()
            amount = args.amount if args.amount > 0 else None
            run(
                clients,
                tasks,
                max(1, args.workers),
                amount,
                args.cooldown,
                dashboard,
                follower_tracker=follower_tracker,
            )
        finally:
            monitor_stop.set()
            if monitor_thread is not None:
                monitor_thread.join(timeout=1.0)
            for cli in clients.values():
                cli.close()
    finally:
        for watcher in watchers.values():
            watcher.close()
        if solver is not None:
            solver.close()

    snapshot = dashboard.snapshot_tasks()
    if snapshot:
        render_banner("ĐÃ DỪNG")
        console.print(dashboard.build_table())
        if dashboard.follows:
            console.print(dashboard.build_follow_table())
        path = f"report_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        fields = (
            "provider",
            "service",
            "group_name",
            "label",
            "status",
            "delivered",
            "follow_before",
            "follow_after",
            "follow_gain",
            "follow_error",
            "ok",
            "note",
        )
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(snapshot)
            console.print(f"[dim]Đã lưu trạng thái {STATE_FILE} và báo cáo {path}.[/]")
        except OSError:
            pass
        ip_parts = [
            f"{PROVIDERS[pid][0]}: {watchers[pid].ip}"
            for pid in provider_ids
            if watchers[pid].ip
        ]
        solved = sum(int(cli.human_solved) for cli in clients.values())
        if ip_parts or solved:
            console.print(
                f"[dim]IP hiện tại: {' • '.join(ip_parts) if ip_parts else 'không rõ'} • "
                f"đã tự lấy {solved} clearance Turnstile.[/]"
            )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
