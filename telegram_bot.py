#!/usr/bin/env python3
"""Telegram bot cho TikTok Auto Boost: hàng đợi từng-đơn (mỗi mục 1 đơn) + 2 engine (trực tiếp / treo).

Chạy trên PC Windows (hoặc Linux/Termux):
    python telegram_bot.py

Cấu hình: config.json (xem config.example.json) hoặc biến môi trường
TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_IDS, BOT_SOLVER, BOT_CHROMIUM_BIN...
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import os
import re
import signal
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

import order_engine as oe


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = "config.json"
DEFAULT_ORDERS_FILE = "orders.json"
DEFAULT_QR_FILE = "donate_qr.jpg"
TELEGRAM_API_BASE = "https://api.telegram.org"
DONATE_CAPTION = "bạn có thể donate cho tôi ly cà phê với qr trên,đây là nguồn tài nguyên dồi dào để tôi chạy bot cho ae"
MAX_MESSAGE_CHARS = 3800
DEFAULT_POLL_TIMEOUT = 25
BOT_BUILD = "quota10-cuttreo-v7"

DEFAULT_CONFIG: dict = {
    "telegram_bot_token": "",
    "admin_ids": [],
    "provider": "all",
    "amount": 0,
    "cooldown": 900,
    "solver": "auto",
    "solver_key": "",
    "solver_base": "",
    "solver_pool": 2,
    "chromium_bin": "",
    "xvfb_bin": "",
    "chrome_cdp": "",
    "orders_file": DEFAULT_ORDERS_FILE,
    "accounts_file": "accounts.json",
    "donate_qr": DEFAULT_QR_FILE,
    "poll_timeout": DEFAULT_POLL_TIMEOUT,
    "chromium_hidden": True,
    "worker_threads": 2,
    "daily_order_limit": 10,
    "referral_bonus_orders": 5,
    "referral_bonus_mode": "persistent",
}

ENV_OVERRIDES = {
    "telegram_bot_token": ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN"),
    "admin_ids": ("TELEGRAM_ADMIN_IDS", "ADMIN_IDS"),
    "provider": ("BOT_PROVIDER",),
    "amount": ("BOT_AMOUNT",),
    "cooldown": ("BOT_COOLDOWN",),
    "solver": ("BOT_SOLVER",),
    "solver_key": ("BOT_SOLVER_KEY",),
    "solver_base": ("BOT_SOLVER_BASE",),
    "solver_pool": ("BOT_SOLVER_POOL",),
    "chromium_bin": ("BOT_CHROMIUM_BIN",),
    "xvfb_bin": ("BOT_XVFB_BIN",),
    "chrome_cdp": ("BOT_CHROME_CDP",),
    "orders_file": ("BOT_ORDERS_FILE",),
    "accounts_file": ("BOT_ACCOUNTS_FILE",),
    "donate_qr": ("BOT_DONATE_QR",),
    "poll_timeout": ("BOT_POLL_TIMEOUT",),
    "chromium_hidden": ("BOT_CHROMIUM_HIDDEN",),
    "worker_threads": ("BOT_WORKER_THREADS", "BOT_WORKERS"),
    "daily_order_limit": ("BOT_DAILY_LIMIT",),
    "referral_bonus_orders": ("BOT_REFERRAL_BONUS",),
    "referral_bonus_mode": ("BOT_REFERRAL_BONUS_MODE",),
}


class ConfigError(RuntimeError):
    """Cấu hình bot thiếu hoặc sai định dạng."""


def _parse_admin_ids(value) -> list[int]:
    if value is None or value == "":
        return []
    if isinstance(value, bool):
        raise ConfigError("admin_ids phải là danh sách số Telegram")
    if isinstance(value, (list, tuple, set)):
        parts = list(value)
    else:
        parts = re.split(r"[\s,;]+", str(value).strip())
    ids: list[int] = []
    for part in parts:
        text = str(part).strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError as exc:
            raise ConfigError(
                f"Admin ID không hợp lệ: {text!r} (cần ID Telegram dạng số, lấy bằng /whoami trong bot)"
            ) from exc
        if number == 0:
            raise ConfigError("Admin ID không thể là 0")
        if number not in ids:
            ids.append(number)
    return ids


def load_config(base_dir: str = BASE_DIR, env: dict | None = None, config_path: str | None = None) -> dict:
    """Đọc config.json + biến môi trường; đường dẫn tương đối tính theo base_dir."""
    env = os.environ if env is None else env
    config_path = config_path or env.get("BOT_CONFIG") or os.path.join(base_dir, CONFIG_FILE)
    config = dict(DEFAULT_CONFIG)
    if config_path and os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"Không đọc được {config_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"{config_path} phải là một object JSON")
        for key in DEFAULT_CONFIG:
            if key in raw:
                config[key] = raw[key]
        if "worker_threads" not in raw and "workers" in raw:
            config["worker_threads"] = raw["workers"]
    for key, env_names in ENV_OVERRIDES.items():
        for env_name in env_names:
            value = env.get(env_name)
            if value is not None and str(value).strip() != "":
                config[key] = value
                break

    config["telegram_bot_token"] = str(config.get("telegram_bot_token") or "").strip()
    config["admin_ids"] = _parse_admin_ids(config.get("admin_ids"))
    config["provider"] = str(config.get("provider") or "all").strip().lower()
    if config["provider"] not in ("all", "tikfollowers", "tikfames"):
        raise ConfigError("provider phải là all, tikfollowers hoặc tikfames")
    try:
        config["amount"] = int(config.get("amount") or 0)
    except (TypeError, ValueError) as exc:
        raise ConfigError("amount phải là số nguyên (0 = để provider tự mặc định)") from exc
    if config["amount"] < 0:
        raise ConfigError("amount không được âm")
    try:
        config["cooldown"] = float(config.get("cooldown") or 900)
    except (TypeError, ValueError) as exc:
        raise ConfigError("cooldown phải là số giây") from exc
    if config["cooldown"] <= 0:
        raise ConfigError("cooldown phải lớn hơn 0")
    try:
        config["poll_timeout"] = max(1, int(config.get("poll_timeout") or DEFAULT_POLL_TIMEOUT))
    except (TypeError, ValueError) as exc:
        raise ConfigError("poll_timeout phải là số nguyên giây") from exc
    config["chromium_hidden"] = oe._cfg_bool(config.get("chromium_hidden"), True)
    raw_workers = config.get("worker_threads")
    if raw_workers in (None, ""):
        raw_workers = DEFAULT_CONFIG["worker_threads"]
    try:
        config["worker_threads"] = int(raw_workers)
    except (TypeError, ValueError) as exc:
        raise ConfigError("worker_threads phải là số nguyên từ 1 đến 16") from exc
    if not 1 <= config["worker_threads"] <= 16:
        raise ConfigError("worker_threads phải nằm trong khoảng 1–16 (mặc định 2)")
    raw_solver_pool = config.get("solver_pool")
    if raw_solver_pool in (None, ""):
        raw_solver_pool = DEFAULT_CONFIG["solver_pool"]
    try:
        config["solver_pool"] = int(raw_solver_pool)
    except (TypeError, ValueError) as exc:
        raise ConfigError("solver_pool phải là số nguyên từ 1 đến 4") from exc
    if not 1 <= config["solver_pool"] <= 4:
        raise ConfigError("solver_pool phải nằm trong khoảng 1–4 (mặc định 2)")
    try:
        config["daily_order_limit"] = max(1, int(config.get("daily_order_limit")))
    except (TypeError, ValueError) as exc:
        raise ConfigError("daily_order_limit phải là số nguyên dương (mặc định 10)") from exc
    try:
        config["referral_bonus_orders"] = max(0, int(config.get("referral_bonus_orders")))
    except (TypeError, ValueError) as exc:
        raise ConfigError("referral_bonus_orders phải là số nguyên không âm (mặc định 5)") from exc
    bonus_mode = str(config.get("referral_bonus_mode") or "persistent").strip().lower()
    if bonus_mode not in ("persistent", "daily", "once"):
        raise ConfigError("referral_bonus_mode phải là 'persistent' (daily/once cũ vẫn được chấp nhận)")
    # Bonus ref luôn là quota thưởng cộng dồn vĩnh viễn, không reset theo ngày.
    config["referral_bonus_mode"] = "persistent"

    for key in ("solver", "solver_key", "solver_base", "chromium_bin", "xvfb_bin", "chrome_cdp"):
        config[key] = str(config.get(key) or "").strip()

    base_dir = os.path.abspath(base_dir)
    config["base_dir"] = base_dir
    for key, target_key in (
        ("orders_file", "orders_path"),
        ("accounts_file", "accounts_path"),
        ("donate_qr", "donate_qr_path"),
    ):
        path = str(config.get(key) or "").strip()
        if not path:
            if key == "orders_file":
                path = DEFAULT_ORDERS_FILE
            elif key == "accounts_file":
                path = "accounts.json"
            else:
                path = DEFAULT_QR_FILE
        if not os.path.isabs(path):
            path = os.path.join(base_dir, path)
        config[target_key] = os.path.abspath(path)
    return config


# ================= TELEGRAM HTTP CLIENT (stdlib) =================


class TelegramError(RuntimeError):
    """Lỗi gọi Telegram Bot API."""


class TelegramClient:
    """Bot API tối giản bằng urllib (không cần thư viện ngoài)."""

    def __init__(self, token: str, api_base: str = TELEGRAM_API_BASE, timeout: float = 40.0, urlopen=None):
        self.token = str(token or "").strip()
        if not self.token:
            raise TelegramError("Thiếu telegram_bot_token")
        self.api_base = str(api_base or TELEGRAM_API_BASE).rstrip("/")
        self.timeout = float(timeout)
        self._urlopen = urlopen or urllib.request.urlopen

    def _redact(self, text: str) -> str:
        return str(text).replace(self.token, "***") if self.token else str(text)

    @staticmethod
    def _encode_value(value) -> str:
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    def _encode_form(self, params: dict | None) -> bytes:
        encoded = {}
        for key, value in (params or {}).items():
            if value is not None:
                encoded[key] = self._encode_value(value)
        return urllib.parse.urlencode(encoded).encode("utf-8")

    def _encode_multipart(self, params: dict | None, files: dict) -> tuple[bytes, str]:
        boundary = "----TikTokBot" + uuid.uuid4().hex
        chunks: list[bytes] = []
        for key, value in (params or {}).items():
            if value is None:
                continue
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
            )
            chunks.append(self._encode_value(value).encode("utf-8"))
            chunks.append(b"\r\n")
        for field_name, file_path in files.items():
            filename = os.path.basename(file_path).replace('"', "")
            lower = filename.lower()
            if lower.endswith(".png"):
                content_type = "image/png"
            elif lower.endswith((".jpg", ".jpeg")):
                content_type = "image/jpeg"
            else:
                content_type = "application/octet-stream"
            with open(file_path, "rb") as handle:
                file_bytes = handle.read()
            chunks.append(
                (
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
                    f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
                ).encode("utf-8")
            )
            chunks.append(file_bytes)
            chunks.append(b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
        return b"".join(chunks), f"multipart/form-data; boundary={boundary}"

    @staticmethod
    def _extract_error(raw: bytes) -> tuple[str, str]:
        try:
            data = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except ValueError:
            data = {}
        if isinstance(data, dict):
            code = str(data.get("error_code") or "")
            description = str(data.get("description") or "")
            if description or code:
                return code, description
        text = raw.decode("utf-8", "replace").strip()
        return "", text[:300]

    def call(self, method: str, params: dict | None = None, files: dict | None = None, timeout: float | None = None):
        url = f"{self.api_base}/bot{self.token}/{method}"
        if files:
            body, content_type = self._encode_multipart(params, files)
        else:
            body, content_type = self._encode_form(params), "application/x-www-form-urlencoded"
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": content_type, "Accept": "application/json"},
            method="POST",
        )
        effective_timeout = self.timeout if timeout is None else float(timeout)
        try:
            with self._urlopen(request, timeout=effective_timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            try:
                error_raw = exc.read()
            except Exception:
                error_raw = b""
            code, description = self._extract_error(error_raw)
            detail = " ".join(part for part in (f"HTTP {exc.code}", code, description) if part)
            raise TelegramError(self._redact(f"Telegram {method} lỗi: {detail}")) from None
        except Exception as exc:
            raise TelegramError(
                self._redact(f"Telegram {method} lỗi mạng: {type(exc).__name__}: {exc}")
            ) from None
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise TelegramError(f"Telegram {method} trả dữ liệu không phải JSON") from exc
        if not isinstance(data, dict) or not data.get("ok"):
            if isinstance(data, dict):
                code = str(data.get("error_code") or "")
                description = str(data.get("description") or "")
                detail = " ".join(part for part in (code, description) if part) or "ok=false"
            else:
                detail = "phản hồi không hợp lệ"
            raise TelegramError(self._redact(f"Telegram {method} lỗi: {detail}"))
        return data.get("result")

    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int = 0, timeout: int = DEFAULT_POLL_TIMEOUT, allowed_updates=None) -> list:
        params: dict = {"timeout": int(timeout), "offset": int(offset)}
        if allowed_updates is not None:
            params["allowed_updates"] = list(allowed_updates)
        return self.call("getUpdates", params, timeout=max(self.timeout, float(timeout) + 15.0))

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
        params: dict = {"chat_id": int(chat_id), "text": str(text)}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        return self.call("sendMessage", params)

    def send_photo(self, chat_id: int, photo_path: str, caption: str | None = None) -> dict:
        if not os.path.isfile(photo_path):
            raise TelegramError(f"Không tìm thấy file ảnh QR: {photo_path}")
        params: dict = {"chat_id": int(chat_id)}
        if caption is not None:
            params["caption"] = str(caption)
        return self.call("sendPhoto", params, files={"photo": photo_path})


# ================= FORMATTING =================


STATUS_LABELS = {
    "queued": "đang chờ",
    "running": "đang chạy",
    "done": "hoàn tất",
    "stopped": "đã dừng",
    "cancelled": "đã hủy",
    "error": "lỗi",
    "pending": "chờ xử lý",
    "active": "đang buff",
}


def _fmt_signed(value) -> str:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = 0
    if number > 0:
        return f"+{number}"
    return str(number)


def _short(text, limit: int = 220) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _fmt_duration(seconds: float) -> str:
    remaining = max(0, int(round(float(seconds or 0))))
    hours, rem = divmod(remaining, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} giờ {minutes} phút"
    if minutes:
        return f"{minutes} phút {secs} giây"
    return f"{secs} giây"


def _status_label(status: str) -> str:
    return STATUS_LABELS.get(str(status or ""), str(status or "không rõ"))


def _provider_name(pid: str) -> str:
    return {"tikfollowers": "TF", "tikfames": "FM"}.get(str(pid), str(pid))


def _provider_parts(item: dict) -> list[str]:
    parts: list[str] = []
    providers = item.get("providers") if isinstance(item.get("providers"), dict) else {}
    ordered = ["tikfollowers", "tikfames"] + [pid for pid in providers if pid not in ("tikfollowers", "tikfames")]
    for pid in ordered:
        state = providers.get(pid)
        if not isinstance(state, dict):
            continue
        delivered = int(state.get("delivered") or 0)
        if delivered:
            parts.append(f"{_provider_name(pid)} +{delivered}")
        elif state.get("error"):
            parts.append(f"{_provider_name(pid)} lỗi")
    return parts


def _short_duration(seconds: float) -> str:
    """Đếm ngược gọn cho bảng terminal: 14p20s, 1h02p, 8s."""
    remaining = max(0, int(round(float(seconds or 0))))
    if remaining >= 3600:
        hours, rem = divmod(remaining, 3600)
        return f"{hours}h{rem // 60:02d}p"
    if remaining >= 60:
        minutes, secs = divmod(remaining, 60)
        return f"{minutes}p{secs:02d}s"
    return f"{remaining}s"


def _timer_provider_ids(provider_ids=None) -> list[str]:
    if provider_ids:
        return [str(pid) for pid in provider_ids]
    return ["tikfollowers", "tikfames"]


def _timer_provider_parts(
    timers: list[dict],
    short: bool = False,
) -> list[str]:
    parts: list[str] = []
    for timer in timers:
        name = _provider_name(timer.get("provider"))
        if timer.get("disabled"):
            parts.append(f"{name} tắt")
            continue
        remaining = float(timer.get("remaining") or 0.0)
        if remaining > 0:
            duration = _short_duration(remaining) if short else _fmt_duration(remaining)
            parts.append(f"{name} còn {duration}")
        else:
            parts.append(f"{name} sẵn sàng")
    return parts


def _account_timer_text(
    item: dict,
    store=None,
    provider_ids=None,
    now: float | None = None,
    short: bool = False,
) -> str:
    """Đồng hồ của riêng account/mục: chờ tới khi mọi API còn bật hết cooldown."""
    now_ts = time.time() if now is None else float(now)
    pids = _timer_provider_ids(provider_ids)
    ready_at = oe.item_next_ready_at(item, store, pids, now_ts)
    remaining = max(0.0, float(ready_at) - now_ts)
    if remaining > 0:
        duration = _short_duration(remaining) if short else _fmt_duration(remaining)
        return f"còn {duration}"
    return "sẵn sàng"


def _order_wait_until(order: dict, store=None, provider_ids=None, now: float | None = None) -> float:
    """Mốc đơn chạy được: muộn hơn giữa cooldown API và hẹn giờ của đơn."""
    now_ts = time.time() if now is None else float(now)
    try:
        wait_until = max(0.0, float(order.get("wait_until") or 0.0))
    except (TypeError, ValueError):
        wait_until = 0.0
    try:
        provider_ready = float(
            oe.order_ready_at(
                order, store, _timer_provider_ids(provider_ids), now_ts
            )
            or 0.0
        )
    except Exception:
        provider_ready = 0.0
    wait_until = oe.normalized_wait_until(order, provider_ready, now_ts)
    return max(wait_until, provider_ready)


def _order_display_note(
    order: dict,
    store=None,
    provider_ids=None,
    now: float | None = None,
) -> str:
    """Ghi chú trạng thái đơn: còn hẹn giờ thì kèm đếm ngược, hết hẹn thì không giữ chữ chờ cũ."""
    now_ts = time.time() if now is None else float(now)
    status = str(order.get("status") or "")
    note = str(order.get("status_note") or "").strip()
    if status != "queued":
        return note
    due = _order_wait_until(order, store, provider_ids, now_ts)
    if due > now_ts:
        remaining = _fmt_duration(due - now_ts)
        return f"{note} (còn {remaining})" if note else f"Chờ tới {remaining}"
    if note.startswith("⏳"):
        return "Đang chờ trong hàng đợi"
    return note


def _item_timer_lines(
    item: dict,
    store=None,
    provider_ids=None,
    now: float | None = None,
    indent: str = "     ",
    order_wait_until: float = 0.0,
    show_account: bool = True,
) -> list[str]:
    """Đếm ngược của account, riêng từng API (TF/FM) và hẹn giờ của cả đơn nếu dài hơn."""
    now_ts = time.time() if now is None else float(now)
    pids = _timer_provider_ids(provider_ids)
    timers = oe.item_provider_timers(item, store, pids, now_ts)
    if not timers:
        return []
    lines: list[str] = []
    try:
        order_wait = float(order_wait_until or 0.0)
    except (TypeError, ValueError):
        order_wait = 0.0
    # Mốc sớm nhất trong các API còn bật: đơn chạy được khi 1 API sẵn sàng.
    provider_ready = min(
        (float(t["ready_at"]) for t in timers if not t.get("disabled")),
        default=0.0,
    )
    if order_wait > now_ts and order_wait > max(now_ts, provider_ready) + 0.01:
        lines.append(
            f"{indent}⏳ Hẹn chạy: còn {_fmt_duration(order_wait - now_ts)}"
        )
    api_parts = _timer_provider_parts(timers)
    if show_account:
        # Acc = API nhanh nhất hết cooldown — trùng với dòng chờ/ETA ở admin nên admin tắt dòng này.
        acc_text = _account_timer_text(item, store, pids, now_ts)
        lines.append(f"{indent}⏳ Acc: {acc_text}")
    lines.append(f"{indent}⏱ API: {' • '.join(api_parts) if api_parts else 'chưa có'}")
    return lines


def _dashboard_timer_text(order: dict, store, provider_ids, now: float) -> str:
    """Chuỗi gọn cho cột terminal: hẹn chạy của đơn, đồng hồ acc hiện tại và từng API (TF/FM)."""
    items = [it for it in _order_items(order) if it.get("status") not in ("done", "error")]
    if not items:
        return "—"
    current = str(order.get("current_item") or "").strip()
    item = None
    if current:
        for candidate in items:
            if str(candidate.get("label") or candidate.get("raw") or "") == current:
                item = candidate
                break
    if item is None:
        for candidate in items:
            if candidate.get("status") in ("active", "pending"):
                item = candidate
                break
    item = item or items[0]
    pids = _timer_provider_ids(provider_ids)
    timers = oe.item_provider_timers(item, store, pids, now)
    if not timers:
        return "—"
    parts = _timer_provider_parts(timers, short=True)
    more = f" (+{len(items) - 1})" if len(items) > 1 else ""
    wait_until = _order_wait_until(order, store, pids, now)
    if wait_until > now + 0.01:
        provider_ready = float(oe.order_ready_at(order, store, pids, now) or 0.0)
        if wait_until > max(now, provider_ready) + 0.01:
            prefix = f"hẹn chạy {_short_duration(wait_until - now)}"
            return f"{prefix} | {' • '.join(parts)}{more}"
    acc_text = _account_timer_text(item, store, pids, now, short=True)
    return f"acc {acc_text} | {' • '.join(parts)}{more}"


def _follow_summary_line(item: dict) -> str:
    kind = item.get("kind")
    service = str(item.get("service") or "")
    rounds = item.get("rounds") if isinstance(item.get("rounds"), list) else []
    measured = [
        rnd
        for rnd in rounds
        if isinstance(rnd, dict)
        and isinstance(rnd.get("gain"), (int, float))
        and not isinstance(rnd.get("gain"), bool)
    ]
    if kind != "account" and service != "1":
        if rounds:
            return "Follow thực: — (mục video, không tính follow)"
        return "Follow thực: — (mục video)"
    if measured:
        total = sum(int(rnd.get("gain") or 0) for rnd in measured)
        latest = measured[-1]
        before = latest.get("before")
        after = latest.get("after_final")
        if not isinstance(after, int):
            after = latest.get("after_immediate")
        provisional = not latest.get("finalized")
        if isinstance(before, int) and isinstance(after, int):
            suffix = " (tạm tính, sẽ đọc lại sau cooldown)" if provisional else ""
            return (
                f"👥 Follow thực: {_fmt_signed(total)} "
                f"(vòng {latest.get('round')}: {_fmt_int(before)} → {_fmt_int(after)}){suffix}"
            )
        return f"👥 Follow thực: {_fmt_signed(total)}"
    if rounds:
        latest = rounds[-1]
        before = latest.get("before")
        error = str(item.get("follow_error") or latest.get("follow_error") or "").strip()
        if isinstance(before, int) and error:
            return f"👥 Follow thực: chưa đo ({_short(error, 150)})"
        if isinstance(before, int):
            return f"👥 Follow thực: trước {_fmt_int(before)}, chưa đọc sau"
        if error:
            return f"Follow thực: chưa đo được ({_short(error, 150)})"
    return "Follow thực: chưa đo"


STATUS_ICONS = {
    "queued": "⏳",
    "running": "🔁",
    "done": "✅",
    "stopped": "⛔",
    "cancelled": "⛔",
    "error": "❌",
    "pending": "•",
    "active": "🔥",
}


def _status_icon(status: str) -> str:
    return STATUS_ICONS.get(str(status or ""), "•")


def _mode_icon(mode: str) -> str:
    return "🔥" if str(mode or "") == "direct" else "♻️"


def _fmt_int(value) -> str:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return "—"
    return f"{number:,}".replace(",", ".")


def _progress_bar(done: int, total: int, width: int = 10) -> str:
    total = max(0, int(total or 0))
    done = max(0, min(int(done or 0), total))
    if total <= 0:
        return "░" * width
    filled = int(round(width * done / total))
    return "▓" * filled + "░" * (width - filled)


def _order_items(order: dict) -> list[dict]:
    items = order.get("items") if isinstance(order.get("items"), list) else []
    return [it for it in items if isinstance(it, dict)]


def _order_done_count(order: dict) -> int:
    return sum(1 for it in _order_items(order) if str(it.get("status") or "") in ("done", "error"))


def _round_after_value(rnd: dict):
    after = rnd.get("after_final")
    if not isinstance(after, int):
        after = rnd.get("after_immediate")
    return after if isinstance(after, int) else None


def _round_provider_parts(rnd: dict) -> list[str]:
    parts: list[str] = []
    providers = rnd.get("providers") if isinstance(rnd.get("providers"), dict) else {}
    ordered = ["tikfollowers", "tikfames"] + [pid for pid in providers if pid not in ("tikfollowers", "tikfames")]
    for pid in ordered:
        state = providers.get(pid)
        if not isinstance(state, dict):
            continue
        delivered = int(state.get("delivered") or 0)
        if delivered:
            parts.append(f"{_provider_name(pid)} +{_fmt_int(delivered)}")
        elif state.get("status") == "error":
            parts.append(f"{_provider_name(pid)} lỗi")
    return parts


def _find_item_index(order: dict, item: dict) -> int:
    items = _order_items(order)
    for idx, candidate in enumerate(items, start=1):
        if candidate == item:
            return idx
    target = str(item.get("target") or "")
    label = str(item.get("label") or "")
    for idx, candidate in enumerate(items, start=1):
        if target and str(candidate.get("target") or "") == target:
            return idx
        if label and str(candidate.get("label") or "") == label:
            return idx
    return 1


def format_account_round(order: dict, item: dict, rnd: dict) -> str:
    """Tin báo cáo ngay của 1 account vừa buff xong 1 vòng."""
    order_id = int(order.get("id") or 0)
    mode = str(order.get("mode") or "direct")
    label = str(item.get("label") or item.get("raw") or "?")
    round_no = int(rnd.get("round") or 1)
    round_status = str(rnd.get("status") or "")
    icon = "✅" if round_status == "ok" else ("⛔" if round_status == "interrupted" else "⚠️")
    items = _order_items(order)
    total_items = len(items)
    item_idx = _find_item_index(order, item)
    if mode == "continuous":
        done_in_pass = 0
        for it in items:
            for prior in it.get("rounds") or []:
                if isinstance(prior, dict) and int(prior.get("round") or 0) == round_no and prior.get("status") in ("ok", "error"):
                    done_in_pass += 1
                    break
        progress = f"{_progress_bar(done_in_pass, total_items)} {done_in_pass}/{total_items} acc vòng {round_no}"
    else:
        done_count = _order_done_count(order)
        progress = f"{_progress_bar(done_count, total_items)} {done_count}/{total_items} acc"
    api_parts = _round_provider_parts(rnd)
    api_round = int(rnd.get("api_delivered") or 0)
    state_text = "xong" if round_status == "ok" else ("đang chờ cooldown" if round_status == "waiting" else "lỗi")
    lines = [
        f"{icon} {label} — vòng {round_no} {state_text}",
        "━" * 24,
        f"🧾 Đơn #{order_id} • {_mode_icon(mode)} {oe.mode_label(mode)} • Mục {item_idx}/{total_items}",
        f"🎯 Tiến độ: {progress}",
        f"🚀 API vòng này: {', '.join(api_parts) if api_parts else ('+' + _fmt_int(api_round) if api_round else 'chưa có')}",
    ]
    if item.get("kind") == "account" or str(item.get("service") or "") == "1":
        before = rnd.get("before")
        after = _round_after_value(rnd)
        gain = rnd.get("gain")
        if isinstance(before, int) and isinstance(after, int):
            suffix = "" if rnd.get("finalized") else " (tạm tính)"
            lines.append(
                f"👥 Follow: {_fmt_int(before)} → {_fmt_int(after)} ({_fmt_signed(gain) if isinstance(gain, (int, float)) else '?'}){suffix}"
            )
        elif isinstance(before, int):
            lines.append(f"👥 Follow: trước {_fmt_int(before)}, chưa đọc được sau")
        else:
            err = str(rnd.get("follow_error") or item.get("follow_error") or "").strip()
            lines.append(f"👥 Follow: chưa đo được ({_short(err, 120)})" if err else "👥 Follow: chưa đo được")
    if round_status == "ok" and rnd.get("quota_charged"):
        lines.append("🎯 Đã trừ 1 quota cho acc này.")
    lines.append(
        f"📌 Tổng #{order_id}: API +{_fmt_int(order.get('api_total'))} • Follow thực {_fmt_signed(order.get('actual_total'))}"
    )
    error = str(item.get("last_error") or "").strip()
    if round_status != "ok" and error and not any(part.endswith("lỗi") for part in api_parts):
        lines.append(f"⚠️ Lỗi: {_short(error, 180)}")
    return "\n".join(lines)


def format_round_finalized(order: dict, item: dict, rnd: dict) -> str | None:
    """Tin chốt khi đọc lại sau cooldown cho số khác với lúc đọc ngay; None nếu không đổi."""
    after_final = rnd.get("after_final")
    after_immediate = rnd.get("after_immediate")
    if not isinstance(after_final, int):
        return None
    if isinstance(after_immediate, int) and after_final == after_immediate:
        return None
    before = rnd.get("before")
    gain = rnd.get("gain")
    label = str(item.get("label") or item.get("raw") or "?")
    order_id = int(order.get("id") or 0)
    lines = [
        f"🔒 Chốt {label} — vòng {int(rnd.get('round') or 1)}",
        "━" * 24,
    ]
    if isinstance(before, int):
        lines.append(
            f"👥 Follow: {_fmt_int(before)} → {_fmt_int(after_final)} ({_fmt_signed(gain) if isinstance(gain, (int, float)) else '?'})"
        )
    else:
        lines.append(f"👥 Follow sau chốt: {_fmt_int(after_final)}")
    if isinstance(after_immediate, int) and isinstance(before, int):
        old_gain = after_immediate - before
        lines.append(f"   (lúc đọc ngay sau buff: {_fmt_signed(old_gain)}, follow chưa về hết)")
    lines.append(
        f"📌 Tổng #{order_id}: API +{_fmt_int(order.get('api_total'))} • Follow thực {_fmt_signed(order.get('actual_total'))}"
    )
    return "\n".join(lines)


def _format_eta_line(seconds: float) -> str:
    if float(seconds or 0.0) <= 0.5:
        return "sẵn sàng chạy ngay"
    return _fmt_duration(seconds)


def _format_order_block(
    order: dict,
    now: float,
    store=None,
    provider_ids=None,
    eta_seconds: float | None = None,
) -> list[str]:
    order_id = int(order.get("id") or 0)
    status = str(order.get("status") or "queued")
    mode = str(order.get("mode") or "direct")
    items = _order_items(order)
    done_count = _order_done_count(order)
    live_order = status in ("queued", "running")
    lines = [
        f"{_status_icon(status)} Đơn #{order_id} • {_mode_icon(mode)} {oe.mode_label(mode)} • {_status_label(status)}"
    ]
    note = _order_display_note(order, store=store, provider_ids=provider_ids, now=now)
    wait_until = _order_wait_until(order, store, provider_ids, now)
    if note:
        lines.append(f"  {note}")
    if status == "queued" and eta_seconds is not None:
        lines.append(f"  ⏱ Dự kiến chờ: {_format_eta_line(eta_seconds)}")
    if items:
        lines.append(f"  🎯 {_progress_bar(done_count, len(items))} {done_count}/{len(items)} acc")
    if order.get("error"):
        lines.append(f"  ⚠️ Lỗi đơn: {_short(order.get('error'))}")
    for idx, item in enumerate(items, start=1):
        label = str(item.get("label") or item.get("raw") or "?")
        item_status = str(item.get("status") or "pending")
        lines.append(f"  {_status_icon(item_status)} {idx}. {label}")
        provider_parts = _provider_parts(item)
        lines.append(f"     🚀 API: {', '.join(provider_parts) if provider_parts else 'chưa có'}")
        lines.append(f"     {_follow_summary_line(item)}")
        if live_order and item_status not in ("done", "error"):
            lines.extend(
                _item_timer_lines(
                    item,
                    store=store,
                    provider_ids=provider_ids,
                    now=now,
                    indent="     ",
                    order_wait_until=wait_until if live_order else 0.0,
                )
            )
        error = str(item.get("last_error") or "").strip()
        if error:
            lines.append(f"     ⚠️ {_short(error, 160)}")
    lines.append(
        f"  📌 Tổng #{order_id}: API +{_fmt_int(order.get('api_total'))} • "
        f"Follow thực {_fmt_signed(order.get('actual_total'))}"
    )
    return lines


def format_user_status(
    orders: list[dict],
    user_id: int,
    now: float | None = None,
    limit: int = 10,
    store=None,
    provider_ids=None,
    worker_threads: int = 1,
) -> str:
    """Chỉ hiển thị đơn của đúng user_id này (kèm đồng hồ chờ riêng acc/API)."""
    now = time.time() if now is None else float(now)
    owned = [o for o in orders if int(o.get("user_id") or 0) == int(user_id)]
    if not owned:
        return "📊 Bạn chưa có đơn nào."
    owned.sort(key=lambda o: int(o.get("id") or 0), reverse=True)
    shown = owned[: max(1, int(limit))]
    lines = ["📊 TRẠNG THÁI ĐƠN CỦA BẠN", "━" * 24]
    if len(owned) > len(shown):
        lines.append(f"(Hiện {len(shown)}/{len(owned)} đơn mới nhất)")
    total_api = sum(int(o.get("api_total") or 0) for o in owned)
    total_actual = sum(int(o.get("actual_total") or 0) for o in owned)
    for order in shown:
        eta_seconds = None
        if str(order.get("status") or "") == "queued":
            eta_seconds = oe.estimate_queue_wait(
                int(order.get("id") or 0),
                orders=orders,
                store=store,
                provider_ids=provider_ids,
                worker_threads=worker_threads,
                now=now,
            )
        lines.append("")
        lines.extend(
            _format_order_block(
                order, now, store=store, provider_ids=provider_ids, eta_seconds=eta_seconds
            )
        )
    lines.append("")
    lines.append("━" * 24)
    lines.append(
        f"💰 Của bạn: API +{_fmt_int(total_api)} • Follow thực {_fmt_signed(total_actual)}"
    )
    return "\n".join(lines)


def _owner_label(order: dict) -> str:
    username = str(order.get("user_name") or "").strip().lstrip("@")
    user_id = int(order.get("user_id") or 0)
    if username:
        return f"@{username} (ID {user_id})"
    return f"ID {user_id}"


def _item_gain_text(item: dict) -> str:
    rounds = item.get("rounds") if isinstance(item.get("rounds"), list) else []
    measured = [
        rnd
        for rnd in rounds
        if isinstance(rnd, dict)
        and isinstance(rnd.get("gain"), (int, float))
        and not isinstance(rnd.get("gain"), bool)
    ]
    if measured:
        return f"{_fmt_signed(sum(int(r.get('gain') or 0) for r in measured))}"
    if rounds:
        return "chưa đo"
    return "chưa đo"


def _group_orders_by_owner(orders: list[dict]) -> list[tuple[str, list[dict]]]:
    """Gom đơn theo chủ Telegram (giữ thứ tự đơn tăng dần) để header user chỉ hiện 1 lần."""
    groups: list[tuple[str, list[dict]]] = []
    index: dict[int, int] = {}
    for order in orders:
        uid = int(order.get("user_id") or 0)
        if uid in index:
            groups[index[uid]][1].append(order)
        else:
            index[uid] = len(groups)
            groups.append((_owner_label(order), [order]))
    return groups


def format_admin_status(
    orders: list[dict],
    now: float | None = None,
    store=None,
    provider_ids=None,
    worker_threads: int = 1,
) -> str:
    """Toàn bộ user gom theo từng chủ: đơn đang buff, đơn/account đang chờ, tổng follow thực."""
    now = time.time() if now is None else float(now)
    running = sorted(
        (o for o in orders if o.get("status") == "running"),
        key=lambda o: int(o.get("id") or 0),
    )
    queued = sorted(
        (o for o in orders if o.get("status") == "queued"),
        key=lambda o: int(o.get("id") or 0),
    )
    try:
        ledger = oe.build_account_ledger(orders)
    except Exception:
        ledger = {}

    def _account_total_line(item: dict, indent: str) -> str:
        """Tổng follow thực tế + API của chính nick này trên mọi đơn của nó."""
        if not isinstance(item, dict):
            return ""
        kind = str(item.get("kind") or "")
        service = str(item.get("service") or "")
        target = str(item.get("target") or "").strip().lower()
        if kind == "video" or (service and service != "1"):
            return ""
        if kind == "account":
            pass
        elif target and not service:
            pass
        else:
            raw = str(item.get("raw") or "").strip()
            if not re.fullmatch(r"@?[A-Za-z0-9._]{1,64}", raw):
                return ""
            target = oe.normalize_block_name(raw)
        if not target:
            return ""
        entry = ledger.get(target)
        if not entry:
            return ""
        rounds = int(entry.get("rounds") or 0)
        api_total = int(entry.get("api_total") or 0)
        if rounds <= 0 and api_total <= 0:
            return ""
        label = str(entry.get("label") or item.get("label") or item.get("target") or "?")
        return (
            f"{indent}👥 Tổng thực tế {label}: {_fmt_signed(entry.get('actual_total'))} • "
            f"API +{_fmt_int(api_total)} • {int(entry.get('ok_rounds') or 0)}/{rounds} vòng OK"
        )

    lines = ["🛠 TRẠNG THÁI ADMIN", "━" * 24]
    lines.append(f"▶️ ĐANG BUFF ({len(running)}):")
    if not running:
        lines.append("  — trống —")
    for owner_label, owner_orders in _group_orders_by_owner(running):
        lines.append(f"👤 {owner_label} • {len(owner_orders)} đơn đang buff")
        for order in owner_orders:
            mode = str(order.get("mode") or "direct")
            items = _order_items(order)
            done_count = _order_done_count(order)
            lines.append(
                f"  {_status_icon('running')} #{int(order.get('id') or 0)} • "
                f"{_mode_icon(mode)} {oe.mode_label(mode)}"
            )
            note = _order_display_note(order, store=store, provider_ids=provider_ids, now=now)
            wait_until = _order_wait_until(order, store, provider_ids, now)
            if note:
                lines.append(f"    {note}")
            if items:
                lines.append(f"    🎯 {_progress_bar(done_count, len(items))} {done_count}/{len(items)} acc")
            for item in items:
                if mode == "direct" and item.get("status") in ("done", "error"):
                    continue
                label = str(item.get("label") or item.get("raw") or "?")
                provider_parts = _provider_parts(item)
                lines.append(
                    f"    {_status_icon(str(item.get('status') or 'pending'))} {label} | "
                    f"🚀 {', '.join(provider_parts) if provider_parts else 'chưa có'} | "
                    f"👥 {_item_gain_text(item)}"
                )
                if item.get("status") not in ("done", "error"):
                    lines.extend(
                        _item_timer_lines(
                            item,
                            store=store,
                            provider_ids=provider_ids,
                            now=now,
                            indent="       ",
                            order_wait_until=wait_until,
                            show_account=False,
                        )
                    )
                    total_text = _account_total_line(item, "       ")
                    if total_text:
                        lines.append(total_text)
    lines.append(f"⏳ ĐANG CHỜ ({len(queued)}):")
    if not queued:
        lines.append("  — trống —")
    for owner_label, owner_orders in _group_orders_by_owner(queued):
        lines.append(f"👤 {owner_label} • {len(owner_orders)} đơn chờ")
        for order in owner_orders:
            items = _order_items(order)
            labels = [str(it.get("label") or it.get("raw") or "?") for it in items]
            mode = str(order.get("mode") or "direct")
            target_text = labels[0] if len(labels) == 1 else f"{len(labels)} mục: {', '.join(labels) if labels else '—'}"
            lines.append(
                f"  #{int(order.get('id') or 0)} • {_mode_icon(mode)} {oe.mode_label(mode)} • {target_text}"
            )
            note = _order_display_note(order, store=store, provider_ids=provider_ids, now=now)
            wait_until = _order_wait_until(order, store, provider_ids, now)
            # Đã có dòng "Dự kiến chờ" tính cả cooldown/hẹn giờ vào ETA nên không lặp dòng chờ nữa.
            if note and not note.startswith(("⏳ Chờ cooldown", "⏳ Chờ thử lại", "⏳ Chờ hẹn giờ")):
                lines.append(f"    {note}")
            eta = oe.estimate_queue_wait(
                int(order.get("id") or 0),
                orders=orders,
                store=store,
                provider_ids=provider_ids,
                worker_threads=worker_threads,
                now=now,
            )
            lines.append(f"    ⏱ Dự kiến chờ: {_format_eta_line(eta)}")
            for item in items:
                if not isinstance(item, dict) or item.get("status") in ("done", "error"):
                    continue
                lines.extend(
                    _item_timer_lines(
                        item,
                        store=store,
                        provider_ids=provider_ids,
                        now=now,
                        indent="    ",
                        order_wait_until=wait_until,
                        show_account=False,
                    )
                )
                total_text = _account_total_line(item, "    ")
                if total_text:
                    lines.append(total_text)
    total_actual = sum(int(o.get("actual_total") or 0) for o in orders)
    total_api = sum(int(o.get("api_total") or 0) for o in orders)
    lines.append("━" * 24)
    lines.append(f"💰 TỔNG: API +{_fmt_int(total_api)} • Follow thực {_fmt_signed(total_actual)}")
    top_accounts = sorted(
        (entry for entry in ledger.values() if int(entry.get("actual_total") or 0)),
        key=lambda entry: int(entry.get("actual_total") or 0),
        reverse=True,
    )[:5]
    if top_accounts:
        lines.append("🏆 TOP ACCOUNT TĂNG NHIỀU NHẤT:")
        for rank, entry in enumerate(top_accounts, start=1):
            lines.append(
                f"  {rank}. {entry.get('label') or entry.get('target')} "
                f"{_fmt_signed(entry.get('actual_total'))} (API +{_fmt_int(entry.get('api_total'))})"
            )
    return "\n".join(lines)


def format_order_finished(order: dict) -> str:
    status = str(order.get("status") or "done")
    icon = {"done": "✅", "stopped": "⛔", "error": "❌", "cancelled": "⛔"}.get(status, "ℹ️")
    label = _status_label(status)
    mode = str(order.get("mode") or "direct")
    lines = [
        f"{icon} Đơn #{int(order.get('id') or 0)} • {_mode_icon(mode)} {oe.mode_label(mode)} • {label}",
        "━" * 24,
    ]
    note = str(order.get("status_note") or "").strip()
    if note:
        lines.append(note)
    if order.get("error"):
        lines.append(f"⚠️ Lỗi: {_short(order.get('error'), 350)}")
    lines.append(
        f"🚀 API báo: +{_fmt_int(order.get('api_total'))} • "
        f"👥 Follow thực: {_fmt_signed(order.get('actual_total'))}"
    )
    return "\n".join(lines)


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Chia tin nhắn dài theo dòng để không vượt giới hạn 4096 ký tự của Telegram."""
    text = str(text or "")
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        addition = line if not current else "\n" + line
        if len(current) + len(addition) > limit:
            if current:
                chunks.append(current)
            current = line
        else:
            current += addition
    if current:
        chunks.append(current)
    return chunks or [""]


def _normalize_button_text(text: str) -> str:
    lowered = str(text or "").strip().lower()
    cleaned = re.sub(r"[^\w\s]", " ", lowered, flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()


ACTION_ALIASES = {
    # buff trực tiếp (một lần)
    "buff trực tiếp": "direct",
    "buff truc tiep": "direct",
    "trực tiếp": "direct",
    "truc tiep": "direct",
    "buff": "direct",
    "direct": "direct",
    "bufftructiep": "direct",
    "tructiep": "direct",
    # treo (lặp liên tục tới khi dừng)
    "treo": "continuous",
    "treo liên tục": "continuous",
    "treo lien tuc": "continuous",
    "continuous": "continuous",
    # lý cà phê
    "lý cà phê": "donate",
    "ly ca phe": "donate",
    "cà phê": "donate",
    "ca phe": "donate",
    "cafe": "donate",
    "donate": "donate",
    "lycafe": "donate",
    "qr": "donate",
    # trạng thái đơn của user
    "trạng thái đơn": "status",
    "trang thai don": "status",
    "trạng thái": "status",
    "trang thai": "status",
    "status": "status",
    "trangthai": "status",
    # dừng đơn
    "dừng": "stop",
    "dung": "stop",
    "stop": "stop",
    "hủy": "stop",
    "huy": "stop",
    "hủy đơn": "stop",
    "huy don": "stop",
    "cancel": "stop",
    "dungdon": "stop",
    # admin
    "trạng thái admin": "admin_status",
    "trang thai admin": "admin_status",
    "admin": "admin_status",
    "admin status": "admin_status",
    "admin_status": "admin_status",
    "trangthaiadmin": "admin_status",
    # khác
    "help": "help",
    "start": "help",
    "giúp": "help",
    "hướng dẫn": "help",
    "huong dan": "help",
    "whoami": "whoami",
    "id": "whoami",
    "myid": "whoami",
    "xóa nháp": "clear_pending",
    "xoa nhap": "clear_pending",
    "xoa": "clear_pending",
    "clear": "clear_pending",
    "xóa đơn": "delete_order",
    "xoa don": "delete_order",
    "xoadon": "delete_order",
    "deleteorder": "delete_order",
    "xoadonuser": "delete_order",
    "xoadonusername": "delete_order",
    "chan": "block_user",
    "chặn": "block_user",
    "block": "block_user",
    "giam quota": "reduce_quota",
    "giảm quota": "reduce_quota",
    "giamquota": "reduce_quota",
    "reducequota": "reduce_quota",
    "tang quota": "add_quota",
    "tăng quota": "add_quota",
    "tangquota": "add_quota",
    "addquota": "add_quota",
    "bochan": "unblock_user",
    "unblock": "unblock_user",
    "dschan": "list_blocked",
    "danhsachchan": "list_blocked",
    "blockedlist": "list_blocked",
    "ref": "referral",
    "referral": "referral",
    "gioi thieu": "referral",
    "giới thiệu": "referral",
    "moi ban": "referral",
    "mời bạn": "referral",
    "invite": "referral",
}


HELP_TEXT = (
    "Gửi @username hoặc link video TikTok rồi bấm 🔥 buff trực tiếp / ♻️ treo.\n"
    "Buff xong từng account bot báo ngay follow trước → sau; 📊 trạng thái đơn xem tổng tiến độ.\n"
    "☕ lý cà phê ở bàn phím dưới."
)


def main_keyboard(is_admin: bool) -> dict:
    rows = [
        ["🔥 buff trực tiếp", "♻️ treo"],
        ["☕ lý cà phê", "📊 trạng thái đơn"],
        ["🎁 giới thiệu", "⛔ dừng"],
    ]
    if is_admin:
        # Gộp chung 1 hàng: thêm hàng thứ 5 bị Telegram mobile cắt dưới màn hình
        # (người dùng không thấy nút chặn/xóa/giảm quota dù keyboard đã gửi đủ).
        rows.append(["🛠 trạng thái admin", "🚫 chặn", "🗑 xóa đơn", "📉 giảm quota"])
    return {
        "keyboard": [[{"text": label} for label in row] for row in rows],
        "resize_keyboard": True,
    }


class OrderBot:
    """Nhận update Telegram, quản lý đơn nháp, tạo đơn và trả lời trạng thái."""

    def __init__(
        self,
        telegram,
        store: oe.OrderStore,
        engine=None,
        admin_ids=(),
        qr_path: str = "",
        base_dir: str = BASE_DIR,
        poll_timeout: int = DEFAULT_POLL_TIMEOUT,
        on_event=None,
        bot_username: str = "",
        daily_order_limit: int = 10,
        referral_bonus_orders: int = 5,
        referral_bonus_mode: str = "persistent",
        quota_clock=None,
    ):
        self.telegram = telegram
        self.store = store
        self.engine = engine
        self.admin_ids = {int(x) for x in admin_ids}
        self.qr_path = qr_path or os.path.join(base_dir, DEFAULT_QR_FILE)
        self.poll_timeout = max(1, int(poll_timeout))
        self.pending: dict[int, list[str]] = {}
        self._admin_prompt: dict[int, str] = {}
        self._on_event = on_event
        self.bot_username = str(bot_username or "").strip().lstrip("@")
        self.daily_order_limit = max(1, int(daily_order_limit))
        self.referral_bonus_orders = max(0, int(referral_bonus_orders))
        self.referral_bonus_mode = "persistent"
        self._quota_clock = quota_clock or time.time

    def _log(self, text: str) -> None:
        if self._on_event is not None:
            try:
                self._on_event(str(text))
                return
            except Exception:
                pass
        print(str(text), flush=True)

    def is_admin(self, user_id: int) -> bool:
        try:
            return int(user_id) in self.admin_ids
        except (TypeError, ValueError):
            return False

    # ----- sending -----

    def _send_text(self, chat_id: int, text: str, keyboard: bool | None = None) -> None:
        if keyboard is None:
            keyboard = int(chat_id) > 0
        markup = main_keyboard(self.is_admin(chat_id)) if keyboard else None
        for chunk in split_message(text):
            self.telegram.send_message(int(chat_id), chunk, reply_markup=markup)

    def _send_photo(self, chat_id: int) -> None:
        if not os.path.isfile(self.qr_path):
            self._send_text(
                chat_id,
                f"⚠️ Không tìm thấy ảnh QR donate tại: {self.qr_path}. "
                "Hãy đặt file donate_qr.jpg cạnh telegram_bot.py.",
            )
            return
        try:
            # Nội dung caption giữ đúng nguyên văn yêu cầu, không thêm chữ nào khác.
            self.telegram.send_photo(int(chat_id), self.qr_path, caption=DONATE_CAPTION)
        except Exception as exc:
            self._send_text(chat_id, f"⚠️ Không gửi được ảnh QR: {_short(exc, 250)}")

    # ----- update handling -----

    def handle_update(self, update: dict) -> None:
        if not isinstance(update, dict):
            return
        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        chat_id = chat.get("id")
        user_id = sender.get("id")
        if chat_id is None or user_id is None:
            return
        chat_id = int(chat_id)
        user_id = int(user_id)
        if sender.get("is_bot"):
            # Không trả lời tin của bot khác để tránh vòng lặp tự rep trong group.
            return
        chat_type = str(chat.get("type") or "private")
        if chat_type != "private":
            # Trong group chỉ trả lời khi được gọi đúng cách (lệnh /..., @bot, hoặc reply bot);
            # tin nhắn thường không ping thì im lặng, không tự rep.
            if not self._group_message_for_bot(message, text):
                return
            self._send_text(
                chat_id,
                "Nhắn riêng với bot để đặt đơn.",
                keyboard=False,
            )
            return
        username = str(sender.get("username") or "").strip()
        if not username:
            full_name = " ".join(
                part for part in (sender.get("first_name"), sender.get("last_name")) if part
            ).strip()
            username = full_name
        stripped = text.strip()
        ref_match = re.match(r"^/start(?:@\S+)?\s+ref_(\d+)\b", stripped, re.IGNORECASE)
        if ref_match:
            self._handle_referral_start(chat_id, user_id, username, int(ref_match.group(1)))
            return
        self.store.touch_user(user_id, username)
        self._handle_text(chat_id, user_id, username, stripped)

    def _provider_ids(self) -> list[str] | None:
        engine = getattr(self, "engine", None)
        provider_ids = getattr(engine, "provider_ids", None)
        return list(provider_ids) if provider_ids else None

    def _worker_threads(self) -> int:
        engine = getattr(self, "engine", None)
        try:
            return max(1, int(getattr(engine, "worker_threads", 1) or 1))
        except (TypeError, ValueError):
            return 1

    def _estimate_wait(self, order_id: int) -> float:
        try:
            return oe.estimate_queue_wait(
                int(order_id),
                orders=self.store.list_orders(),
                store=self.store,
                provider_ids=self._provider_ids(),
                worker_threads=self._worker_threads(),
            )
        except Exception:
            return 0.0

    def _group_message_for_bot(self, message: dict, text: str) -> bool:
        """True nếu tin trong group là lệnh /@bot hoặc có nhắc/reply trực tiếp tới bot."""
        stripped = str(text or "").strip()
        if not stripped:
            return False
        username = self.bot_username.strip().lower()
        command = re.match(r"^/([A-Za-z0-9_]+)(?:@([A-Za-z0-9_]+))?(?:\s|$)", stripped)
        if command:
            target = str(command.group(2) or "").strip().lower()
            if not target:
                # Lệnh không gắn @bot khác: coi như người dùng cố ý gọi bot.
                return True
            return bool(username and target == username)
        if username:
            if re.search(rf"(?<![\w@])@{re.escape(username)}(?![\w])", stripped, re.IGNORECASE):
                return True
            reply_to = message.get("reply_to_message")
            reply_from = (
                reply_to.get("from") if isinstance(reply_to, dict) and isinstance(reply_to.get("from"), dict) else {}
            )
            if str(reply_from.get("username") or "").strip().lower() == username:
                return True
        return False

    def _handle_text(self, chat_id: int, user_id: int, user_name: str, text: str) -> None:
        # Admin vừa bấm nút 🚫 chặn / 🗑 xóa đơn / 📉 giảm quota: tin nhắn kế
        # tiếp của chính admin đó là đối số (username / mã đơn / "<id> [số lượt]").
        prompt_action = self._admin_prompt.pop(user_id, None)
        if prompt_action and not text.startswith("/"):
            _norm = _normalize_button_text(text)
            if _norm not in (
                "chặn", "chan", "xóa đơn", "xoá đơn", "xoa don",
                "giảm quota", "giam quota", "tăng quota", "tang quota",
            ):
                if prompt_action == "block_user":
                    self._handle_block_admin(chat_id, user_id, "block_user", text)
                elif prompt_action == "delete_order":
                    self._handle_delete_order(chat_id, user_id, text)
                elif prompt_action == "reduce_quota":
                    self._handle_quota_admin(chat_id, user_id, "reduce", text)
                elif prompt_action == "add_quota":
                    self._handle_quota_admin(chat_id, user_id, "add", text)
                return
        arg = ""
        action = None
        if text.startswith("/"):
            token, _, arg = text.partition(" ")
            command = token[1:].split("@", 1)[0].strip().lower()
            action = ACTION_ALIASES.get(command)
            arg = arg.strip()
            if action is None:
                self._send_text(chat_id, "Lệnh này không có.")
                return
        else:
            normalized = _normalize_button_text(text)
            action = ACTION_ALIASES.get(normalized)
            if action is None:
                first_word, _, rest = text.strip().partition(" ")
                first_norm = _normalize_button_text(first_word)
                if first_norm in ("xoa", "xóa", "delete", "remove") and rest.strip():
                    action = "clear_pending"
                    arg = rest.strip()
                elif first_norm in ("xoadon", "xoadonuser", "xoadonusername") and rest.strip():
                    action = "delete_order"
                    arg = rest.strip()
                elif first_norm in ("chan", "chặn", "block") and rest.strip():
                    action = "block_user"
                    arg = rest.strip()
                elif first_norm in ("giamquota", "giảmquota", "reducequota") and rest.strip():
                    action = "reduce_quota"
                    arg = rest.strip()
                elif first_norm in ("tangquota", "tăngquota", "addquota") and rest.strip():
                    action = "add_quota"
                    arg = rest.strip()
                elif first_norm in ("giam", "giảm") and _normalize_button_text(rest).startswith("quota") and rest.strip()[5:].strip():
                    action = "reduce_quota"
                    arg = rest.strip()[5:].strip()
                elif first_norm in ("tang", "tăng") and _normalize_button_text(rest).startswith("quota") and rest.strip()[5:].strip():
                    action = "add_quota"
                    arg = rest.strip()[5:].strip()
                elif first_norm in ("bochan", "unblock") and rest.strip():
                    action = "unblock_user"
                    arg = rest.strip()
                else:
                    self._handle_input(chat_id, user_id, text)
                    return

        if action == "direct":
            self._handle_mode(chat_id, user_id, user_name, "direct", arg)
        elif action == "continuous":
            self._handle_mode(chat_id, user_id, user_name, "continuous", arg)
        elif action == "donate":
            self._send_photo(chat_id)
        elif action == "status":
            orders = self.store.list_orders()
            self._send_text(
                chat_id,
                format_user_status(
                    orders,
                    user_id,
                    store=self.store,
                    provider_ids=self._provider_ids(),
                    worker_threads=self._worker_threads(),
                ),
            )
        elif action == "admin_status":
            if not self.is_admin(user_id):
                self._send_text(chat_id, "⛔ Bạn không phải admin.")
                return
            orders = self.store.list_orders()
            self._send_text(
                chat_id,
                format_admin_status(
                    orders,
                    store=self.store,
                    provider_ids=self._provider_ids(),
                    worker_threads=self._worker_threads(),
                ),
            )
        elif action == "stop":
            self._handle_stop(chat_id, user_id, arg)
        elif action == "whoami":
            role = "admin" if self.is_admin(user_id) else "user"
            self._send_text(
                chat_id,
                f"🪪 ID {user_id} • {user_name or '—'} • {role}\n"
                f"🧩 Build: {BOT_BUILD} • quota/ngày: {self.daily_order_limit}",
            )
        elif action == "clear_pending":
            self._handle_clear_pending(chat_id, user_id, arg)
        elif action == "delete_order":
            self._handle_delete_order(chat_id, user_id, arg)
        elif action in ("block_user", "unblock_user", "list_blocked"):
            self._handle_block_admin(chat_id, user_id, action, arg)
        elif action == "reduce_quota":
            self._handle_quota_admin(chat_id, user_id, "reduce", arg)
        elif action == "add_quota":
            self._handle_quota_admin(chat_id, user_id, "add", arg)
        elif action == "referral":
            self._handle_referral(chat_id, user_id, user_name)
        else:
            self._send_text(chat_id, HELP_TEXT)

    # ----- quota ngày + quota thưởng cộng dồn + giới thiệu (ref) -----

    def _referral_link(self, user_id: int) -> str:
        code = f"ref_{int(user_id)}"
        if self.bot_username:
            return f"https://t.me/{self.bot_username}?start={code}"
        return code

    def _quota_line(self, user_id: int) -> str:
        if self.is_admin(user_id):
            return "🎯 Admin: không giới hạn lượt."
        status = self.store.quota_status(
            user_id,
            now=self._quota_clock(),
            base_limit=self.daily_order_limit,
            bonus_orders=self.referral_bonus_orders,
            bonus_mode=self.referral_bonus_mode,
        )
        return (
            f"🎯 Hôm nay: {status['used']}/{status['base']} lượt (còn {status['daily_remaining']}) "
            f"• 🎁 Quota thưởng (không reset): {status['bonus']} • Tổng còn: {status['remaining']}"
        )

    def _handle_referral(self, chat_id: int, user_id: int, user_name: str = "") -> None:
        status = self.store.quota_status(
            user_id,
            now=self._quota_clock(),
            base_limit=self.daily_order_limit,
            bonus_orders=self.referral_bonus_orders,
            bonus_mode=self.referral_bonus_mode,
        )
        rule = (
            f"Mỗi người bạn mời thành công: cả hai được +{self.referral_bonus_orders} lượt thưởng "
            "cộng dồn vào quỹ (không reset theo ngày, không giới hạn trần)."
        )
        lines = [
            "🎁 GIỚI THIỆU BẠN BÈ",
            "━" * 24,
            f"🔗 Link của bạn: {self._referral_link(user_id)}",
        ]
        if not self.bot_username:
            lines.append(f"(Gửi mã {self._referral_link(user_id)} cho người mới — họ nhắn /start kèm mã đó)")
        lines.append(f"👥 Đã mời thành công: {status['invited_count']} người")
        if status.get("referred_by"):
            lines.append(f"🙌 Bạn được giới thiệu bởi ID {status['referred_by']}")
        lines.append(self._quota_line(user_id))
        lines.append(rule)
        lines.append("Chỉ tính khi người mới nhắn /start kèm link/mã lần đầu; không tự giới thiệu mình.")
        self._send_text(chat_id, "\n".join(lines))

    def _handle_referral_start(self, chat_id: int, user_id: int, user_name: str, inviter_id: int) -> None:
        ok, message, _info = self.store.register_referral(
            user_id,
            inviter_id,
            new_user_name=user_name,
            now=self._quota_clock(),
            bonus_orders=self.referral_bonus_orders,
            bonus_mode=self.referral_bonus_mode,
        )
        self.store.touch_user(user_id, user_name)
        if ok:
            bonus = self.referral_bonus_orders
            self._log(f"🎁 User {user_id} (@{user_name or user_id}) được ref bởi {inviter_id}: +{bonus} lượt thưởng")
            self._send_text(
                chat_id,
                f"🎉 Bạn được giới thiệu bởi ID {inviter_id} — cả hai được +{bonus} lượt thưởng "
                "cộng dồn (không reset)!\n\n"
                + HELP_TEXT
                + "\n\n"
                + self._quota_line(user_id),
            )
            try:
                self._send_text(
                    inviter_id,
                    f"🎉 @{user_name or user_id} vừa nhập mã giới thiệu của bạn!\n"
                    f"Bạn được +{bonus} lượt thưởng cộng dồn (không reset).\n"
                    + self._quota_line(inviter_id),
                )
            except Exception as exc:
                self._log(f"[bot] Không báo được cho người giới thiệu {inviter_id}: {exc}")
            return
        self._send_text(chat_id, f"⚠️ {message}\n\n" + HELP_TEXT + "\n\n" + self._quota_line(user_id))

    def _handle_clear_pending(self, chat_id: int, user_id: int, arg: str = "") -> None:
        pending = list(self.pending.get(user_id) or [])
        if not pending:
            self._send_text(chat_id, "Danh sách chờ đang trống.")
            return
        if not arg:
            self.pending.pop(user_id, None)
            self._send_text(chat_id, f"🧹 Đã xóa {len(pending)} mục trong danh sách chờ.")
            return
        targets = oe.split_user_input(arg)

        def _key(value: str) -> str:
            return str(value or "").strip().lstrip("@").lower()

        target_keys = {_key(t) for t in targets}
        target_raw = {str(t).strip().lower() for t in targets}
        removed: list[str] = []
        kept: list[str] = []
        for item in pending:
            if _key(item) in target_keys or str(item).strip().lower() in target_raw:
                removed.append(item)
            else:
                kept.append(item)
        if not removed:
            self._send_text(chat_id, "Không thấy mục đó trong danh sách chờ.")
            return
        if kept:
            self.pending[user_id] = kept
        else:
            self.pending.pop(user_id, None)
        preview = ", ".join(removed[:5])
        if len(removed) > 5:
            preview += f" +{len(removed) - 5} nữa"
        suffix = f"\nCòn {len(kept)} mục." if kept else ""
        self._send_text(chat_id, f"🧹 Đã xóa {len(removed)} mục: {preview}{suffix}")

    def _handle_delete_order(self, chat_id: int, user_id: int, arg: str = "") -> None:
        raw_arg = str(arg or "").strip()
        match = re.fullmatch(r"#?(\d+)", raw_arg)
        if not match:
            if not raw_arg and self.is_admin(user_id):
                self._admin_prompt[user_id] = "delete_order"
                self._send_text(
                    chat_id,
                    "🗑 Gửi mã đơn hoặc @username cần xóa đơn, ví dụ 3 hoặc @alice "
                    "(đơn đang chạy phải dừng trước).",
                )
                return
            if raw_arg:
                # Xóa đơn theo @username TikTok (mọi đơn khớp, trừ đơn đang chạy).
                ok, message, _count = self.store.delete_orders_by_username(
                    raw_arg, user_id=user_id, is_admin=self.is_admin(user_id)
                )
                self._send_text(chat_id, f"{'🧹' if ok else '⚠️'} {message}")
                if ok:
                    self._log(f"🧹 Đã xóa đơn theo username {raw_arg} theo yêu cầu của user {user_id}")
                return
            self._send_text(chat_id, "Dùng /xoadon <mã đơn> hoặc /xoadonuser @username, ví dụ /xoadon 3, /xoadonuser @alice.")
            return
        target_id = int(match.group(1))
        ok, message = self.store.delete_order(
            target_id, user_id=user_id, is_admin=self.is_admin(user_id)
        )
        self._send_text(chat_id, f"{'🧹' if ok else '⚠️'} {message}")
        if ok:
            self._log(f"🧹 Đã xóa đơn #{target_id} theo yêu cầu của user {user_id}")

    def _filter_blocked(self, items: list[str]) -> tuple[list[str], list[str]]:
        """Tách mục bị admin chặn khỏi danh sách sắp tạo đơn/đưa vào nháp."""
        allowed: list[str] = []
        blocked: list[str] = []
        for raw in items:
            key = oe.normalize_block_name(raw)
            if key and self.store.is_blocked(key):
                blocked.append(raw)
            else:
                allowed.append(raw)
        return allowed, blocked

    def _handle_block_admin(self, chat_id: int, user_id: int, action: str, arg: str = "") -> None:
        if not self.is_admin(user_id):
            self._send_text(chat_id, "⛔ Bạn không phải admin.")
            return
        if action == "list_blocked":
            blocked = self.store.list_blocked()
            if not blocked:
                self._send_text(chat_id, "🚫 Danh sách chặn trống.")
            else:
                lines = [f"🚫 Đang chặn {len(blocked)} username:"]
                lines.extend(f"• @{name}" for name in blocked)
                self._send_text(chat_id, "\n".join(lines))
            return
        tokens = oe.split_user_input(arg or "")
        if not tokens:
            if action == "block_user":
                self._admin_prompt[user_id] = "block_user"
                self._send_text(chat_id, "🚫 Gửi @username cần chặn.")
                return
            self._send_text(chat_id, "Dùng /bochan @username.")
            return
        target = tokens[0]
        if action == "block_user":
            ok, message = self.store.block_username(target)
        else:
            ok, message = self.store.unblock_username(target)
        self._send_text(chat_id, f"{'🚫' if ok and action == 'block_user' else ('✅' if ok else '⚠️')} {message}")
        if ok:
            self._log(f"🛡 Admin {user_id} {'chặn' if action == 'block_user' else 'gỡ chặn'}: {message}")

    def _handle_quota_admin(self, chat_id: int, user_id: int, kind: str, arg: str = "") -> None:
        """Admin tăng/giảm quota của 1 user theo Telegram ID hoặc @telegram_username.

        Tăng: cộng vào quỹ quota thưởng vĩnh viễn (không reset, không kẹp trần).
        Giảm: trừ quỹ thưởng trước, còn thiếu mới trừ lượt hôm nay.
        Dạng: /tangquota|/giamquota <id hoặc @username> [số lượt, mặc định 1].
        """
        if not self.is_admin(user_id):
            self._send_text(chat_id, "⛔ Bạn không phải admin.")
            return
        verb_cmd = "/giamquota" if kind == "reduce" else "/tangquota"
        tokens = str(arg or "").strip().split()
        if not tokens:
            self._admin_prompt[user_id] = "reduce_quota" if kind == "reduce" else "add_quota"
            hint = "giảm (trừ quỹ thưởng trước, rồi tới lượt hôm nay)" if kind == "reduce" else "tăng vào quỹ thưởng cộng dồn (không reset)"
            self._send_text(
                chat_id,
                f"📉 Gửi theo mẫu: <telegram_id hoặc @telegram_username> [số lượt] để {hint}, "
                f"ví dụ 111 3 hoặc @alice 3 (hoặc {verb_cmd} 111 3).",
            )
            return
        try:
            amount = int(tokens[1]) if len(tokens) > 1 else 1
        except (TypeError, ValueError):
            self._send_text(chat_id, f"Dùng {verb_cmd} <telegram_id hoặc @username> [số lượt], ví dụ {verb_cmd} 111 3.")
            return
        first = tokens[0].lstrip("@#")
        if first.isdigit():
            target_id = int(first)
        else:
            resolved = self.store.find_user_id_by_name(tokens[0])
            if resolved is None:
                self._send_text(
                    chat_id,
                    f"Không tìm thấy Telegram user @{tokens[0].lstrip('@')} — gửi Telegram ID (gõ /whoami ở tài khoản đó).",
                )
                return
            target_id = resolved
        if target_id <= 0 or not (1 <= amount <= 10000):
            self._send_text(chat_id, "Telegram ID và số lượt không hợp lệ (số lượt 1–10000).")
            return
        delta = -amount if kind == "reduce" else amount
        ok, info = self.store.adjust_quota(
            target_id, delta, when=self._quota_clock(), base_limit=self.daily_order_limit
        )
        if not ok:
            self._send_text(chat_id, "⚠️ Không chỉnh được quota.")
            return
        status = self.store.quota_status(
            target_id,
            now=self._quota_clock(),
            base_limit=self.daily_order_limit,
            bonus_orders=self.referral_bonus_orders,
            bonus_mode=self.referral_bonus_mode,
        )
        word = "giảm" if kind == "reduce" else "tăng"
        if kind == "reduce":
            applied = int(info.get("reduced") or 0)
            detail = (
                f"Đã {word} {applied} lượt của user {target_id} "
                f"(quỹ thưởng -{int(info.get('bonus_reduced') or 0)}, lượt hôm nay -{int(info.get('daily_reduced') or 0)})"
            )
        else:
            applied = int(info.get("added") or 0)
            detail = f"Đã {word} {applied} lượt thưởng (không reset) cho user {target_id}"
        self._send_text(
            chat_id,
            f"📉 {detail}: hôm nay {status['used']}/{status['base']} lượt • "
            f"quỹ thưởng {status['bonus']} • tổng còn {status['remaining']}.",
        )
        self._log(
            f"📉 Admin {user_id} {word} {applied} quota của user {target_id} "
            f"(quỹ thưởng còn {status['bonus']})"
        )

    def _handle_input(self, chat_id: int, user_id: int, text: str) -> None:
        tokens = oe.split_user_input(text)
        if not tokens:
            self._send_text(chat_id, "Chưa thấy @username/link nào.")
            return
        tokens, blocked_now = self._filter_blocked(tokens)
        if blocked_now and not tokens:
            preview_blocked = ", ".join(blocked_now[:5])
            self._send_text(chat_id, f"🚫 {preview_blocked} đang bị admin chặn.")
            return
        existing = self.pending.get(user_id) or []
        merged = oe.normalize_raw_items(existing + tokens)
        self.pending[user_id] = merged
        preview_lines = [f"• {item}" for item in merged[:10]]
        if len(merged) > 10:
            preview_lines.append(f"… và {len(merged) - 10} mục nữa")
        blocked_line = ""
        if blocked_now:
            blocked_line = f"🚫 Bỏ qua bị chặn: {', '.join(blocked_now[:5])}\n"
        self._send_text(
            chat_id,
            blocked_line
            + f"📝 Đã nhận {len(merged)} mục:\n" + "\n".join(preview_lines)
            + "\n🗑 /xoa @sai để xóa 1 mục • /xoa để xóa hết",
        )

    def _handle_mode(
        self,
        chat_id: int,
        user_id: int,
        user_name: str,
        mode: str,
        arg: str = "",
    ) -> None:
        from_pending = not bool(arg)
        if arg:
            items = oe.split_user_input(arg)
        else:
            items = list(self.pending.get(user_id) or [])
        if not items:
            self._send_text(chat_id, "Chưa có mục nào — gửi @username/link trước.")
            return
        items, blocked_now = self._filter_blocked(items)
        if blocked_now and not items:
            self._send_text(chat_id, f"🚫 {', '.join(blocked_now[:5])} đang bị admin chặn — không tạo đơn được.")
            return
        # Chống gửi trùng của chính user này: username/link đã có đơn queued/running
        # của mình thì không tạo thêm đơn mới (đơn khác của người khác không ảnh hưởng).
        allowed_items: list[str] = []
        dup_notes: list[str] = []
        seen_keys: set[str] = set()
        for raw_item in items:
            key = oe.dedupe_key_for_raw(raw_item)
            if key in seen_keys:
                dup_notes.append(f"trong tin: {raw_item}")
                continue
            seen_keys.add(key)
            existing_order = self.store.find_active_order(user_id, key)
            if existing_order is not None:
                dup_notes.append(f"#{existing_order['id']} {raw_item}")
            else:
                allowed_items.append(raw_item)
        if dup_notes and not allowed_items:
            self._send_text(
                chat_id,
                f"♻️ Đã có đơn đang chờ/chạy rồi: {', '.join(dup_notes[:5])} — không tạo thêm.",
            )
            return
        items = allowed_items
        # Quota tính theo từng acc được buff thành công: engine trừ 1 lượt khi
        # buff xong mỗi acc/vòng (kể cả đơn treo tự sinh), vòng không gửi được
        # gì thì không mất lượt. Tạo đơn không trừ trước — chỉ chặn khi hôm nay
        # đã hết lượt. Admin được bỏ qua giới hạn.
        if not self.is_admin(user_id):
            status_before = self.store.quota_status(
                user_id,
                now=self._quota_clock(),
                base_limit=self.daily_order_limit,
                bonus_orders=self.referral_bonus_orders,
                bonus_mode=self.referral_bonus_mode,
            )
            if int(status_before["remaining"]) <= 0:
                self._send_text(
                    chat_id,
                    f"⛔ Hết lượt hôm nay ({status_before['used']}/{status_before['base']}) và quỹ thưởng đã hết. "
                    f"Mời bạn bè bằng /ref để được +{self.referral_bonus_orders} lượt thưởng (không reset).",
                )
                return
        try:
            created = self.store.create_orders(user_id, user_name, items, mode)
        except ValueError as exc:
            self._send_text(chat_id, f"⚠️ Không tạo được đơn: {exc}")
            return
        if from_pending:
            self.pending.pop(user_id, None)
        first = created[0]
        position, queued_count = self.store.queue_position(first["id"])
        if self.engine is not None:
            self.engine.wake()
        preview_lines = []
        for o in created[:10]:
            line = f"• #{o['id']} {o['raw_items'][0]}"
            if position > 0:
                wait_text = _format_eta_line(self._estimate_wait(int(o['id'])))
                line += f" — ⏱ dự kiến chờ: {wait_text}"
            preview_lines.append(line)
        if len(created) > 10:
            preview_lines.append(f"… và {len(created) - 10} đơn nữa")
        if position > 0:
            eta_text = _format_eta_line(self._estimate_wait(int(first["id"])))
            queue_line = f"⏳ Hàng đợi: {position}/{queued_count} • dự kiến chờ: {eta_text}"
        else:
            queue_line = "▶️ Đang bắt đầu…"
        range_text = f"#{created[0]['id']}" if len(created) == 1 else f"#{created[0]['id']}–#{created[-1]['id']}"
        blocked_line = ""
        if blocked_now:
            blocked_line = f"\n🚫 Bỏ qua bị chặn: {', '.join(blocked_now[:5])}"
        if dup_notes:
            blocked_line += f"\n♻️ Trùng đơn đang có nên bỏ qua: {', '.join(dup_notes[:5])}"
        if not self.is_admin(user_id):
            blocked_line += f"\n{self._quota_line(user_id)}"
            blocked_line += "\n🎯 Trừ 1 lượt mỗi acc buff xong thành công (treo tự sinh cũng trừ)."
        self._send_text(
            chat_id,
            f"✅ Đã tạo {len(created)} đơn {range_text} • {_mode_icon(mode)} {oe.mode_label(mode)}\n"
            + "\n".join(preview_lines)
            + f"\n{queue_line}{blocked_line}",
        )
        self._log(
            f"🧾 Đơn {range_text} ({oe.mode_label(mode)}) của @{user_name or user_id}: "
            f"{len(created)} đơn / {len(created)} mục"
        )

    def _handle_stop(self, chat_id: int, user_id: int, arg: str) -> None:
        target_id = None
        if arg:
            match = re.fullmatch(r"#?(\d+)", arg.strip())
            if not match:
                self._send_text(chat_id, "Cú pháp: /dung [mã đơn], ví dụ /dung 3 hoặc /dung #3.")
                return
            target_id = int(match.group(1))
        if target_id is not None:
            ok, message = self.store.request_stop(
                target_id, user_id=user_id, is_admin=self.is_admin(user_id)
            )
            if ok and self.engine is not None:
                self.engine.wake()
            icon = "✅" if ok else "⚠️"
            self._send_text(chat_id, f"{icon} {message} (đơn #{target_id}).")
            return
        own = [
            order
            for order in self.store.list_orders()
            if int(order.get("user_id") or 0) == int(user_id)
            and order.get("status") in ("running", "queued")
        ]
        if not own:
            self._send_text(chat_id, "Không có đơn nào đang chạy/chờ của bạn.")
            return
        own.sort(key=lambda o: (0 if o.get("status") == "running" else 1, int(o.get("id") or 0)))
        target = own[0]
        ok, message = self.store.request_stop(
            int(target["id"]), user_id=user_id, is_admin=self.is_admin(user_id)
        )
        if ok and self.engine is not None:
            self.engine.wake()
        icon = "✅" if ok else "⚠️"
        extra = ""
        if len(own) > 1:
            extra = f" (còn {len(own) - 1} đơn nữa)"
        self._send_text(chat_id, f"{icon} {message} (đơn #{int(target['id'])}).{extra}")

    # ----- notifications from engine -----

    def _owner_chat_id(self, order: dict) -> int:
        try:
            return int(order.get("user_id") or 0)
        except (TypeError, ValueError):
            return 0

    def notify_account_round(self, order: dict, item: dict, rnd: dict) -> None:
        """Báo cáo ngay cho chủ đơn khi 1 account vừa buff xong 1 vòng."""
        label = str(item.get("label") or item.get("raw") or "?")
        before = rnd.get("before")
        after = _round_after_value(rnd)
        gain_text = _fmt_signed(rnd.get("gain")) if isinstance(rnd.get("gain"), (int, float)) else "chưa đo"
        api_round = _fmt_int(rnd.get("api_delivered"))
        self._log(
            f"{'✔' if rnd.get('status') == 'ok' else '⚠'} #{order.get('id')} {label} vòng {rnd.get('round')}: "
            f"API +{api_round} • Follow {before} → {after} ({gain_text})"
        )
        user_id = self._owner_chat_id(order)
        if user_id <= 0:
            return
        try:
            self._send_text(user_id, format_account_round(order, item, rnd))
        except Exception as exc:
            self._log(f"[bot] Không gửi được báo cáo #{order.get('id')} {label}: {exc}")

    def notify_round_finalized(self, order: dict, item: dict, rnd: dict) -> None:
        """Báo chốt sau cooldown nếu số follow thực đổi so với lúc đọc ngay."""
        text = format_round_finalized(order, item, rnd)
        label = str(item.get("label") or item.get("raw") or "?")
        self._log(
            f"🔒 Chốt #{order.get('id')} {label} vòng {rnd.get('round')}: follow {_fmt_signed(rnd.get('gain'))}"
        )
        if text is None:
            return
        user_id = self._owner_chat_id(order)
        if user_id <= 0:
            return
        try:
            self._send_text(user_id, text)
        except Exception as exc:
            self._log(f"[bot] Không gửi được tin chốt #{order.get('id')} {label}: {exc}")

    def notify_order_finished(self, order: dict) -> None:
        try:
            user_id = int(order.get("user_id") or 0)
        except (TypeError, ValueError):
            return
        if user_id <= 0:
            return
        self._log(
            f"🏁 Đơn #{order.get('id')} {order.get('status')}: "
            f"API +{_fmt_int(order.get('api_total'))} • Follow {_fmt_signed(order.get('actual_total'))}"
        )
        try:
            self._send_text(user_id, format_order_finished(order))
        except Exception as exc:
            self._log(f"[bot] Không gửi được thông báo đơn #{order.get('id')}: {exc}")

    # ----- polling loop -----

    def run_polling(self, stop_event: threading.Event) -> None:
        offset = 0
        backoff = 2.0
        self._log("[bot] Đang lắng nghe Telegram...")
        while not stop_event.is_set():
            try:
                updates = self.telegram.get_updates(
                    offset=offset, timeout=self.poll_timeout, allowed_updates=["message"]
                )
                backoff = 2.0
            except TelegramError as exc:
                self._log(f"[bot] Lỗi nhận tin nhắn: {exc}")
                stop_event.wait(backoff)
                backoff = min(30.0, backoff * 2.0)
                continue
            except Exception as exc:
                self._log(f"[bot] Lỗi vòng lặp polling: {type(exc).__name__}: {exc}")
                stop_event.wait(backoff)
                backoff = min(30.0, backoff * 2.0)
                continue
            if not isinstance(updates, list):
                continue
            for update in updates:
                if not isinstance(update, dict):
                    continue
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    offset = max(offset, update_id + 1)
                try:
                    self.handle_update(update)
                except Exception:
                    traceback.print_exc()


# ================= TERMINAL LIVE DASHBOARD (RICH) =================
# Dữ liệu và hiển thị tách riêng: các luồng bot chỉ ghi sự kiện/số liệu vào
# _state/events dưới _data_lock; không luồng nào tự vẽ bảng. Một luồng sampler
# cập nhật snapshot 2 lần/giây, còn rich.live.Live tự vẽ lại tại chỗ
# (refresh_per_second=2, screen=True) nên bảng không cuộn, không nháy.


class TerminalDashboard:
    """Bảng TikTok Bot cập nhật tại chỗ bằng Rich Live, dữ liệu khóa bằng Lock."""

    REFRESH_PER_SECOND = 2.0
    RUNNING_ROW_STYLE = "bold green on #134e1a"
    WAITING_ROW_STYLE = "dim"

    def __init__(
        self,
        store: oe.OrderStore,
        events=None,
        provider_ids=None,
        refresh_per_second: float = REFRESH_PER_SECOND,
        screen: bool = True,
        worker_threads: int = 1,
    ):
        self.store = store
        self.events = events if events is not None else collections.deque(maxlen=200)
        self.provider_ids = list(provider_ids) if provider_ids else None
        try:
            self.worker_threads = max(1, int(worker_threads or 1))
        except (TypeError, ValueError):
            self.worker_threads = 1
        try:
            rate = float(refresh_per_second)
        except (TypeError, ValueError):
            rate = self.REFRESH_PER_SECOND
        self.refresh_per_second = max(1.0, min(2.0, rate or self.REFRESH_PER_SECOND))
        self.screen = bool(screen)
        self._data_lock = threading.Lock()
        self._state: dict = {
            "orders": [],
            "summary": {"running": 0, "queued": 0, "total_api": 0, "total_actual": 0},
            "updated_at": 0.0,
            "generation": 0,
        }
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._live = None
        self._viewport_height = 0
        self._console = None

    # ----- shared data (chỉ ghi số liệu, không vẽ) -----

    def log(self, text: str) -> None:
        """Ghi 1 dòng sự kiện vào bộ đệm chung; không in/vẽ trực tiếp."""
        stamp = dt.datetime.now().strftime("%H:%M:%S")
        line = f"{stamp}  {text}"
        with self._data_lock:
            try:
                self.events.append(line)
            except Exception:
                pass

    def _publish_orders(self, orders: list[dict] | None = None, now: float | None = None) -> None:
        """Chụp danh sách đơn vào cấu trúc dữ liệu chung dưới khóa."""
        if orders is None:
            orders = self.store.list_orders()
        else:
            orders = list(orders)
        stamp = time.time() if now is None else float(now)
        running = 0
        queued = 0
        total_api = 0
        total_actual = 0
        for order in orders:
            if not isinstance(order, dict):
                continue
            status = str(order.get("status") or "")
            if status == "running":
                running += 1
            elif status == "queued":
                queued += 1
            total_api += int(order.get("api_total") or 0)
            total_actual += int(order.get("actual_total") or 0)
        with self._data_lock:
            self._state["orders"] = orders
            self._state["summary"] = {
                "running": running,
                "queued": queued,
                "total_api": total_api,
                "total_actual": total_actual,
            }
            self._state["updated_at"] = stamp
            self._state["generation"] = int(self._state.get("generation") or 0) + 1

    def _snapshot_shared(self) -> tuple[list[dict], dict, list[str]]:
        """Lấy bản sao dữ liệu chung để render, không giữ khóa khi vẽ."""
        with self._data_lock:
            orders = list(self._state.get("orders") or [])
            summary = dict(self._state.get("summary") or {})
            events = list(self.events)
        return orders, summary, events

    # ----- render -----

    def render(self, include_log: bool = True, refresh: bool = True):
        from rich import box
        from rich.console import Group
        from rich.panel import Panel
        from rich.table import Table
        from rich.text import Text

        if refresh:
            self._publish_orders()
        orders, summary, events = self._snapshot_shared()
        running = sorted(
            (o for o in orders if isinstance(o, dict) and o.get("status") == "running"),
            key=lambda o: int(o.get("id") or 0),
        )
        queued = sorted(
            (o for o in orders if isinstance(o, dict) and o.get("status") == "queued"),
            key=lambda o: int(o.get("id") or 0),
        )
        now = time.time()
        running_count = int(summary.get("running") or len(running))
        queued_count = int(summary.get("queued") or len(queued))
        total_api = int(summary.get("total_api") or 0)
        total_actual = int(summary.get("total_actual") or 0)

        table = Table(
            box=box.SIMPLE_HEAVY,
            header_style="bold cyan",
            expand=True,
            show_lines=False,
            padding=(0, 1),
        )
        table.add_column("STT / Tài khoản", justify="left", no_wrap=True, overflow="ellipsis", ratio=2)
        table.add_column("Chế độ", justify="left", no_wrap=True, overflow="ellipsis", ratio=2)
        table.add_column("Đang buff", justify="left", no_wrap=True, overflow="ellipsis", ratio=2)
        table.add_column("API", justify="right", no_wrap=True, overflow="ellipsis")
        table.add_column("Follow thực", justify="right", no_wrap=True, overflow="ellipsis")
        table.add_column("Acc / API", justify="left", no_wrap=True, overflow="ellipsis", ratio=5)
        table.add_column("Trạng thái", justify="left", no_wrap=True, overflow="ellipsis", ratio=2)

        visible = running + queued
        height = int(self._viewport_height or 0)
        if not height and self._console is not None:
            try:
                height = int(self._console.size.height or 0)
            except Exception:
                height = 0
        cap = 18 if height <= 0 else max(3, height - 18)
        shown = visible[:cap]
        for order in shown:
            mode = str(order.get("mode") or "direct")
            current = str(order.get("current_item") or "").strip()
            if not current:
                for item in _order_items(order):
                    if item.get("status") in ("active", "pending"):
                        current = str(item.get("label") or item.get("raw") or "")
                        break
            note = _order_display_note(order, store=self.store, provider_ids=self.provider_ids, now=now)
            if not note:
                note = _status_label(str(order.get("status") or ""))
            if str(order.get("status") or "") == "queued":
                eta = oe.estimate_queue_wait(
                    int(order.get("id") or 0),
                    orders=orders,
                    store=self.store,
                    provider_ids=self.provider_ids,
                    worker_threads=self.worker_threads,
                    now=now,
                )
                if eta > 0.5:
                    note = f"⏱ ~{_short_duration(eta)} • {note}"
            is_running = str(order.get("status") or "") == "running" or note.startswith("Đang buff")
            row_style = self.RUNNING_ROW_STYLE if is_running else self.WAITING_ROW_STYLE
            table.add_row(
                _short(f"#{int(order.get('id') or 0)} {_owner_label(order)}", 34),
                f"{_mode_icon(mode)} {oe.mode_label(mode)}",
                _short(current or "—", 24),
                f"+{_fmt_int(order.get('api_total'))}",
                _fmt_signed(order.get("actual_total")),
                _short(_dashboard_timer_text(order, self.store, self.provider_ids, now), 44),
                _short(note, 32),
                style=row_style,
            )
        if not shown:
            table.add_row(
                "—", "—", "—", "—", "—", "—", "Chưa có đơn nào",
                style=self.WAITING_ROW_STYLE,
            )
        summary_text = Text(
            f"▶ Đang chạy {running_count}   •   ⏳ Chờ {queued_count}   •   "
            f"🚀 API tổng +{_fmt_int(total_api)}   •   👥 Follow thực tổng {_fmt_signed(total_actual)}",
            style="bold",
        )
        extra = ""
        if len(visible) > len(shown):
            extra = f"\n… +{len(visible) - len(shown)} đơn chờ nữa"
        if include_log:
            log_lines = events[-8:]
            if not log_lines:
                log_lines = ["Chưa có sự kiện."]
            # Cố định khung log đúng 8 dòng: chiều cao bảng không nhảy theo số log.
            log_lines = (log_lines + [""] * 8)[:8]
            log_text = Text("\n".join(log_lines), style="dim")
            content = Group(
                summary_text, Text(""), table, Text(extra) if extra else Text(""),
                Text(""), log_text,
            )
        else:
            content = Group(summary_text, Text(""), table, Text(extra) if extra else Text(""))
        return Panel(
            content,
            title="📊 TIKTOK BOT — THỐNG KÊ TRỰC TIẾP",
            subtitle="Ctrl+C để dừng",
            border_style="cyan",
            expand=True,
        )

    def _live_renderable(self):
        """Callback của Live: đọc snapshot chung đã được sampler cập nhật."""
        return self.render(include_log=True, refresh=False)

    def _panel_signature(self, panel, width=None) -> str:
        """Chữ của bảng ở một bề rộng cố định — dùng để kiểm tra tính ổn định."""
        from rich.console import Console

        try:
            capture_width = max(40, int(width or 120))
        except (TypeError, ValueError):
            capture_width = 120
        capture = Console(record=True, width=capture_width, force_terminal=False)
        capture.print(panel)
        return capture.export_text()

    def _data_signature(self):
        """Chữ ký dữ liệu (không gồm text đếm ngược) — chỉ đổi khi trạng thái thật đổi."""
        orders = self.store.list_orders()
        parts = []
        for order in orders:
            if order.get("status") not in ("running", "queued"):
                continue
            timers_sig = []
            for item in order.get("items") or []:
                if not isinstance(item, dict):
                    continue
                providers = item.get("providers") if isinstance(item.get("providers"), dict) else {}
                states = []
                for pid, state in sorted(providers.items()):
                    if not isinstance(state, dict):
                        continue
                    states.append(
                        (
                            str(pid),
                            int(float(state.get("ready_at") or 0.0)),
                            bool(state.get("disabled")),
                        )
                    )
                timers_sig.append(
                    (
                        str(item.get("status") or ""),
                        str(item.get("label") or ""),
                        tuple(states),
                    )
                )
            parts.append(
                (
                    int(order.get("id") or 0),
                    str(order.get("status") or ""),
                    str(order.get("mode") or ""),
                    str(order.get("current_item") or ""),
                    int(order.get("api_total") or 0),
                    int(order.get("actual_total") or 0),
                    int(float(order.get("wait_until") or 0.0)),
                    str(order.get("status_note") or ""),
                    tuple(timers_sig),
                )
            )
        totals = (
            sum(int(o.get("api_total") or 0) for o in orders),
            sum(int(o.get("actual_total") or 0) for o in orders),
            len([o for o in orders if o.get("status") == "running"]),
            len([o for o in orders if o.get("status") == "queued"]),
        )
        return (tuple(parts), totals)

    # ----- Live lifecycle -----

    def _get_console(self):
        if self._console is None:
            from rich.console import Console

            self._console = Console()
        return self._console

    def _update_viewport(self, console) -> None:
        try:
            self._viewport_height = int(console.size.height or 0)
        except Exception:
            pass

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        try:
            self._publish_orders()
        except Exception:
            traceback.print_exc()
        self._thread = threading.Thread(target=self._run, name="terminal-dashboard", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        from rich.live import Live

        console = self._get_console()
        live = None
        try:
            live = Live(
                get_renderable=self._live_renderable,
                console=console,
                refresh_per_second=self.refresh_per_second,
                screen=self.screen,
                transient=False,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            self._live = live
            interval = 1.0 / max(1.0, float(self.refresh_per_second))
            with live:
                while not self._stop.wait(interval):
                    try:
                        self._update_viewport(console)
                        self._publish_orders()
                    except Exception:
                        traceback.print_exc()
        except Exception:
            traceback.print_exc()
        finally:
            self._live = None

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None


# ================= ENTRY POINT =================


def main() -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"LỖI CẤU HÌNH: {exc}", flush=True)
        return 2
    if not config.get("telegram_bot_token"):
        print(
            "Thiếu token Telegram. Tạo bot với @BotFather, rồi đặt telegram_bot_token trong config.json "
            "(copy từ config.example.json) hoặc biến môi trường TELEGRAM_BOT_TOKEN.",
            flush=True,
        )
        return 2
    if not os.path.isfile(config["donate_qr_path"]):
        print(f"[bot] CẢNH BÁO: không thấy ảnh QR tại {config['donate_qr_path']}.", flush=True)
    if not config["admin_ids"]:
        print(
            "[bot] CẢNH BÁO: chưa cấu hình admin_ids. Nhắn /whoami cho bot để lấy Telegram ID, "
            "rồi thêm vào config.json hoặc TELEGRAM_ADMIN_IDS.",
            flush=True,
        )
    try:
        telegram = TelegramClient(config["telegram_bot_token"])
        me = telegram.get_me()
    except TelegramError as exc:
        print(f"Không kết nối được Telegram Bot API: {exc}", flush=True)
        return 2
    bot_name = me.get("username") if isinstance(me, dict) else ""
    print(f"[bot] Đã đăng nhập: @{bot_name}" if bot_name else "[bot] Đã đăng nhập Telegram Bot API.", flush=True)
    print(f"[bot] Build: {BOT_BUILD} • quota/ngày: {config['daily_order_limit']}", flush=True)

    store = oe.OrderStore(config["orders_path"])
    provider_ids = oe.tab.resolve_providers(config["provider"])
    dashboard = TerminalDashboard(
        store, provider_ids=provider_ids, worker_threads=config["worker_threads"]
    )
    bot = OrderBot(
        telegram=telegram,
        store=store,
        admin_ids=config["admin_ids"],
        qr_path=config["donate_qr_path"],
        base_dir=config["base_dir"],
        poll_timeout=config["poll_timeout"],
        on_event=dashboard.log,
        bot_username=bot_name,
        daily_order_limit=config["daily_order_limit"],
        referral_bonus_orders=config["referral_bonus_orders"],
        referral_bonus_mode=config["referral_bonus_mode"],
    )
    engine = oe.OrderEngine(
        store,
        config,
        on_order_done=bot.notify_order_finished,
        on_account_round=bot.notify_account_round,
        on_round_finalized=bot.notify_round_finalized,
    )
    bot.engine = engine

    stop_event = threading.Event()

    def _on_signal(signum, frame):  # noqa: ARG001
        stop_event.set()
        # Tín hiệu dừng tới sớm: đánh thức ngay vòng chờ Turnstile/CDP để nhả Chrome kịp thời.
        try:
            oe.tab.STOP.set()
        except Exception:
            pass

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass

    engine.start()
    print(
        f"[bot] Hàng đợi: {config['orders_path']} • Provider: {config['provider']} • "
        f"Worker: {config['worker_threads']} • Solver: {config['solver'] or 'auto'} • "
        f"Pool Chrome: {config['solver_pool']} • "
        f"Admin IDs: {config['admin_ids'] or 'chưa cấu hình'}",
        flush=True,
    )
    dashboard.start()
    dashboard.log(f"[bot] Đã đăng nhập @{bot_name}" if bot_name else "[bot] Đã đăng nhập Telegram Bot API.")
    # Đẩy bàn phím mới cho admin ngay lúc khởi động: Telegram giữ bàn phím cũ
    # tới khi nhận reply_markup mới, nên không bắt admin phải gõ /start lại.
    for admin_id in config.get("admin_ids") or []:
        try:
            telegram.send_message(
                int(admin_id),
                f"🧩 Bot khởi động lại — Build: {BOT_BUILD}\n{HELP_TEXT}",
                reply_markup=main_keyboard(True),
            )
        except Exception as exc:
            print(f"[bot] Không gửi được bàn phím mới cho admin {admin_id}: {exc}", flush=True)
    try:
        bot.run_polling(stop_event)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        stop_event.set()
        # Đánh thức solver/HTTP đang chờ để pool đóng hết Chrome kịp thời, không bỏ tiến trình mồ côi.
        try:
            oe.tab.STOP.set()
        except Exception:
            pass
        dashboard.stop()
        print("[bot] Đang dừng bot và đóng tài nguyên...", flush=True)
        engine.shutdown(timeout=15.0)
    print("[bot] Đã dừng.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
