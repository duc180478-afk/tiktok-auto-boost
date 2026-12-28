#!/usr/bin/env python3
"""Order queue + multi-worker boost engines for the Telegram bot.

- direct:     each target is boosted once (both configured providers), then done.
- continuous: each target is boosted again when a provider cooldown ends, until stopped; after each round the order is closed done and a new continuous order for the same target is auto-created with id = latest order id + 1. Quota is charged per successfully boosted account round (1 account = 1 quota), including auto-created continuous rounds; a round that sends nothing (failed/blocked/still cooling down) refunds its reservation.

Every @username / video link is its own order. ``worker_threads`` worker threads
claim ready orders (FIFO by id), skip orders whose target is already being
processed, and skip API calls still in per-account/per-provider cooldown so a
cooling order never blocks the worker. Cooldowns are stored per
``provider:service:target`` in orders.json; an order becomes ready when at least
one enabled provider for its account is past cooldown (earliest API timer), so
TF and FM never wait for each other's cooldown; already-cooling providers are
skipped for that round while other accounts can run in parallel on other
workers in the meantime.

Queued orders also have an estimated wait (``estimate_queue_wait``) based on
provider readiness, same-target blocking, free workers and recent round duration.

Persistent state lives in orders.json (orders, queue, API cooldowns). Direct
follower counts are read from TikTok before and after each account round; a
delayed final re-read runs when the provider cooldown allows it, so a slow
delivery is still reflected in the order's real follower gain.
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import os
import re
import threading
import time
import traceback
from types import SimpleNamespace

import tiktok_auto_boost as tab


ORDER_FILE = "orders.json"
DEFAULT_COOLDOWN = 900.0
FINAL_CHECK_RETRIES = 3
FINAL_CHECK_RETRY_DELAY = 60.0


class EngineError(RuntimeError):
    """Fatal error for the current order (solver/config/provider unavailable)."""


class EngineShutdown(BaseException):
    """Bot is shutting down; leave the current order queued for next start."""


class OrderStopped(Exception):
    """The order owner (or an admin) pressed Stop."""


def _now() -> float:
    return time.time()


def mode_label(mode: str) -> str:
    return "BUFF TRỰC TIẾP" if mode == "direct" else "TREO"


def make_item(raw: str) -> dict:
    return {
        "raw": raw,
        "kind": "",
        "service": "",
        "target": "",
        "label": raw,
        "status": "pending",
        "active": True,
        "providers": {},
        "rounds": [],
        "api_total": 0,
        "actual_total": 0,
        "follow_error": "",
        "last_error": "",
    }


def normalize_raw_items(values: list[str]) -> list[str]:
    cleaned: list[str] = []
    for value in values:
        text = str(value or "").strip().rstrip(".,;")
        if text:
            cleaned.append(text)
    return list(dict.fromkeys(cleaned))


def split_user_input(text: str) -> list[str]:
    tokens = [part.strip().rstrip(".,;") for part in re.split(r"[\s,;]+", str(text or "")) if part.strip()]
    return normalize_raw_items(tokens)


def recalc_order(order: dict) -> None:
    order_api = 0
    order_actual = 0
    for item in order.get("items", []):
        item_api = 0
        for state in (item.get("providers") or {}).values():
            if isinstance(state, dict):
                item_api += int(state.get("delivered") or 0)
        item["api_total"] = item_api
        actual = 0
        for rnd in item.get("rounds") or []:
            gain = rnd.get("gain")
            if isinstance(gain, (int, float)) and not isinstance(gain, bool):
                actual += int(gain)
        item["actual_total"] = actual
        order_api += item_api
        order_actual += actual
    order["api_total"] = order_api
    order["actual_total"] = order_actual


def last_round(item: dict) -> dict | None:
    rounds = item.get("rounds") or []
    return rounds[-1] if rounds else None


def interrupt_running_rounds(order: dict, when: float | None = None) -> bool:
    """Đánh dấu vòng buff đang dở là bị ngắt (dừng bot/khởi động lại) để không treo."""
    stamp = _now() if when is None else float(when)
    changed = False
    for item in order.get("items") or []:
        for rnd in item.get("rounds") or []:
            if rnd.get("status") == "running" and not rnd.get("finalized"):
                rnd["status"] = "interrupted"
                rnd["finished_at"] = stamp
                rnd["finalized"] = True
                if not rnd.get("follow_error"):
                    rnd["follow_error"] = "Vòng buff bị ngắt giữa chừng"
                changed = True
    return changed


def dedupe_key_for_raw(raw) -> str:
    """Khóa so trùng 1 mục gửi lên: theo video id nếu là link video, theo @username nếu là account."""
    text = str(raw or "").strip()
    try:
        vid = tab.video_id(text) or ""
    except Exception:
        vid = ""
    if vid:
        return f"video:{vid}"
    name = normalize_block_name(text)
    if name:
        return f"user:{name}"
    return f"raw:{text.lower()}"


def dedupe_key_for_item(item: dict) -> str:
    """Khóa so trùng từ 1 item đã lưu trong đơn (đã resolve hoặc chưa)."""
    if not isinstance(item, dict):
        return "raw:"
    target = str(item.get("target") or "").strip()
    kind = str(item.get("kind") or "")
    if kind == "account" and target:
        return f"user:{target.lstrip('@').lower()}"
    if kind == "video" and target:
        if target.isdigit():
            return f"video:{target}"
        return dedupe_key_for_raw(item.get("raw") or target)
    if target and target.isdigit() and str(item.get("service") or "") in ("2", "3", "4"):
        return f"video:{target}"
    return dedupe_key_for_raw(item.get("raw") or target)


def normalize_block_name(value) -> str:
    """Chuẩn hóa 1 username để chặn: bỏ '@', thường hóa; rỗng/sai định dạng -> ''."""
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.search(r"@([A-Za-z0-9._]+)", text)
    candidate = match.group(1) if match and (text.startswith("@") or "tiktok.com" in text.lower()) else text.lstrip("@")
    try:
        return tab.normalize_follow_user(candidate)
    except Exception:
        cleaned = candidate.strip().lower()
        return cleaned if re.fullmatch(r"[a-z0-9._]{1,64}", cleaned) else ""


def quota_date_key(now_ts: float | None = None) -> str:
    """Ngày quota theo giờ Việt Nam (UTC+7 cố định, VN không DST) — reset lúc 0h."""
    moment = _dt.datetime.fromtimestamp(
        time.time() if now_ts is None else float(now_ts),
        tz=_dt.timezone(_dt.timedelta(hours=7)),
    )
    return moment.date().isoformat()


def next_quota_reset_at(now_ts: float | None = None) -> float:
    """Mốc 0h giờ VN kế tiếp — quota ngày mới bắt đầu từ mốc này."""
    moment = _dt.datetime.fromtimestamp(
        time.time() if now_ts is None else float(now_ts),
        tz=_dt.timezone(_dt.timedelta(hours=7)),
    )
    tomorrow = moment.date() + _dt.timedelta(days=1)
    return _dt.datetime(
        tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=_dt.timezone(_dt.timedelta(hours=7))
    ).timestamp()


class OrderStore:
    """Thread-safe JSON store for the queue, orders and provider cooldowns."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._data: dict = {
            "version": 1, "next_order_id": 1, "orders": [], "cooldowns": {},
            "blocked": [], "quota": {}, "quota_bonus": {}, "referrals": {}, "users": {},
        }
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        orders = raw.get("orders") if isinstance(raw.get("orders"), list) else []
        clean_orders: list[dict] = []
        max_id = 0
        changed = False
        for order in orders:
            if not isinstance(order, dict):
                continue
            try:
                oid = int(order.get("id"))
            except (TypeError, ValueError):
                continue
            if oid <= 0:
                continue
            order["id"] = oid
            max_id = max(max_id, oid)
            order.setdefault("items", [])
            order.setdefault("mode", "direct")
            order.setdefault("user_id", 0)
            order.setdefault("user_name", "")
            order.setdefault("status", "queued")
            order.setdefault("stop_requested", False)
            order.setdefault("status_note", "")
            order.setdefault("wait_until", 0.0)
            order.setdefault("current_item", "")
            order.setdefault("api_total", 0)
            order.setdefault("actual_total", 0)
            order.setdefault("error", "")
            order.setdefault("quota_charged", bool(order.get("quota_date")))
            order.setdefault("auto_created", False)
            order.setdefault("parent_order_id", 0)
            order.setdefault("chain_id", oid)
            if "chain_round" not in order:
                # Đơn cũ chưa có chain_round: nếu đã chạy vòng nào thì vòng kế tiếp
                # phải nối tiếp số vòng thay vì quay lại vòng 1.
                legacy_round = 1
                if order.get("mode") == "continuous":
                    max_round = 0
                    for legacy_item in order.get("items") or []:
                        if not isinstance(legacy_item, dict):
                            continue
                        for legacy_round_rec in legacy_item.get("rounds") or []:
                            if not isinstance(legacy_round_rec, dict):
                                continue
                            try:
                                max_round = max(max_round, int(legacy_round_rec.get("round") or 0))
                            except (TypeError, ValueError):
                                continue
                    legacy_round = max_round + 1
                order["chain_round"] = legacy_round
            if order["status"] == "running":
                order["status"] = "queued"
                order["status_note"] = "Tiếp tục sau khi bot khởi động lại"
                order["wait_until"] = 0.0
                changed = True
            if interrupt_running_rounds(order, _now()):
                changed = True
            recalc_order(order)
            clean_orders.append(order)
        try:
            next_id = int(raw.get("next_order_id") or 1)
        except (TypeError, ValueError):
            next_id = 1
        next_id = max(next_id, max_id + 1)
        cooldowns_raw = raw.get("cooldowns") if isinstance(raw.get("cooldowns"), dict) else {}
        cooldowns: dict[str, float] = {}
        for key, value in cooldowns_raw.items():
            try:
                cooldowns[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        blocked_raw = raw.get("blocked") if isinstance(raw.get("blocked"), list) else []
        blocked: list[str] = []
        for value in blocked_raw:
            key = normalize_block_name(value)
            if key and key not in blocked:
                blocked.append(key)
        quota_raw = raw.get("quota") if isinstance(raw.get("quota"), dict) else {}
        quota: dict[str, dict[str, dict[str, int]]] = {}
        for date_key, per_user in quota_raw.items():
            if not isinstance(per_user, dict):
                continue
            clean_users: dict[str, dict[str, int]] = {}
            for uid_key, entry in per_user.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    used = max(0, int(entry.get("used") or 0))
                    bonus = max(0, int(entry.get("bonus") or 0))
                    int(str(uid_key))
                except (TypeError, ValueError):
                    continue
                clean_users[str(uid_key)] = {"used": used, "bonus": bonus}
            if clean_users:
                quota[str(date_key)] = clean_users
        bonus_raw = raw.get("quota_bonus") if isinstance(raw.get("quota_bonus"), dict) else {}
        quota_bonus: dict[str, dict[str, int]] = {}
        for uid_key, entry in bonus_raw.items():
            if not isinstance(entry, dict):
                continue
            try:
                uid = int(str(uid_key))
                balance = max(0, int(entry.get("balance") or 0))
                ref_credited = max(0, int(entry.get("ref_credited") or 0))
            except (TypeError, ValueError):
                continue
            if uid <= 0:
                continue
            quota_bonus[str(uid)] = {"balance": balance, "ref_credited": ref_credited}
        referrals_raw = raw.get("referrals") if isinstance(raw.get("referrals"), dict) else {}
        referrals: dict[str, int] = {}
        for referee_key, referrer_value in referrals_raw.items():
            try:
                referee_id = int(str(referee_key))
                referrer_id = int(referrer_value)
            except (TypeError, ValueError):
                continue
            if referee_id > 0 and referrer_id > 0 and referee_id != referrer_id:
                referrals[str(referee_id)] = referrer_id
        users_raw = raw.get("users") if isinstance(raw.get("users"), dict) else {}
        users: dict[str, dict] = {}
        for uid_key, entry in users_raw.items():
            try:
                uid = int(str(uid_key))
            except (TypeError, ValueError):
                continue
            if uid <= 0 or not isinstance(entry, dict):
                continue
            users[str(uid)] = {
                "username": str(entry.get("username") or ""),
                "first_seen": float(entry.get("first_seen") or 0.0),
                "last_seen": float(entry.get("last_seen") or 0.0),
            }
        self._data = {
            "version": 1,
            "next_order_id": next_id,
            "orders": clean_orders,
            "cooldowns": cooldowns,
            "blocked": blocked,
            "quota": quota,
            "quota_bonus": quota_bonus,
            "referrals": referrals,
            "users": users,
        }
        if changed:
            self._save_locked()

    def _save_locked(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self._data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def create_order(self, user_id: int, user_name: str, raw_items: list[str], mode: str) -> dict:
        items = normalize_raw_items(raw_items)
        if mode not in ("direct", "continuous"):
            raise ValueError("mode không hợp lệ")
        if not items:
            raise ValueError("Danh sách tài khoản/link trống")
        with self._lock:
            oid = int(self._data.get("next_order_id") or 1)
            self._data["next_order_id"] = oid + 1
            order = {
                "id": oid,
                "user_id": int(user_id),
                "user_name": str(user_name or ""),
                "mode": mode,
                "raw_items": items,
                "items": [make_item(raw) for raw in items],
                "status": "queued",
                "stop_requested": False,
                "status_note": "Đang chờ trong hàng đợi",
                "wait_until": 0.0,
                "current_item": "",
                "api_total": 0,
                "actual_total": 0,
                "error": "",
                "quota_charged": False,
                "auto_created": False,
                "parent_order_id": 0,
                "chain_id": oid,
                "chain_round": 1,
                "created_at": _now(),
                "started_at": 0.0,
                "finished_at": 0.0,
            }
            self._data["orders"].append(order)
            self._save_locked()
            return copy.deepcopy(order)

    def create_orders(self, user_id: int, user_name: str, raw_items: list[str], mode: str) -> list[dict]:
        """Tạo đơn theo kiểu mới: MỖI username/link video là một đơn riêng (số thứ tự liên tiếp).

        Đơn nào đang chờ cooldown sẽ được engine xếp lại tạm thời để chạy đơn đủ
        điều kiện khác trước, không còn giữ luồng chờ như trước.
        """
        items = normalize_raw_items(raw_items)
        if mode not in ("direct", "continuous"):
            raise ValueError("mode không hợp lệ")
        if not items:
            raise ValueError("Danh sách tài khoản/link trống")
        created: list[dict] = []
        with self._lock:
            for raw in items:
                oid = int(self._data.get("next_order_id") or 1)
                self._data["next_order_id"] = oid + 1
                order = {
                    "id": oid,
                    "user_id": int(user_id),
                    "user_name": str(user_name or ""),
                    "mode": mode,
                    "raw_items": [raw],
                    "items": [make_item(raw)],
                    "status": "queued",
                    "stop_requested": False,
                    "status_note": "Đang chờ trong hàng đợi",
                    "wait_until": 0.0,
                    "current_item": "",
                    "api_total": 0,
                    "actual_total": 0,
                    "error": "",
                    "quota_charged": False,
                    "auto_created": False,
                    "parent_order_id": 0,
                    "chain_id": oid,
                    "chain_round": 1,
                    "created_at": _now(),
                    "started_at": 0.0,
                    "finished_at": 0.0,
                }
                self._data["orders"].append(order)
                created.append(order)
            self._save_locked()
            return copy.deepcopy(created)

    def complete_continuous_order(
        self,
        order_id: int,
        next_ready_at: float,
        note: str,
        next_round: int = 2,
    ) -> tuple[dict | None, dict | None]:
        """Chốt đơn treo vừa xong 1 vòng và tự tạo đơn treo mới cho đúng account đó.

        Đơn mới lấy số thứ tự = đơn lớn nhất hiện có + 1, dùng lại các item đang
        bật (đã resolve username/link), mang cooldown hẹn giờ của vòng kế tiếp.
        Việc tạo đơn không trừ quota — engine trừ 1 quota khi vòng kế tiếp buff
        xong acc. Trả về (đơn cũ đã done, đơn mới queued).
        """
        with self._lock:
            orders = self._data.get("orders") or []
            current = None
            for candidate in orders:
                if isinstance(candidate, dict) and int(candidate.get("id") or 0) == int(order_id):
                    current = candidate
                    break
            if current is None or current.get("stop_requested"):
                return None, None
            source_items = [
                copy.deepcopy(it)
                for it in current.get("items") or []
                if isinstance(it, dict) and it.get("active", True)
            ]
            if not source_items:
                return None, None
            now = _now()
            latest_id = max(
                (int(o.get("id") or 0) for o in orders if isinstance(o, dict)),
                default=0,
            )
            new_id = latest_id + 1
            try:
                next_seq = int(self._data.get("next_order_id") or 1)
            except (TypeError, ValueError):
                next_seq = 1
            new_items: list[dict] = []
            for src in source_items:
                raw = str(src.get("raw") or src.get("label") or src.get("target") or "").strip()
                item = make_item(raw)
                for key in ("kind", "service", "target", "label"):
                    if src.get(key):
                        item[key] = src[key]
                item["status"] = "pending"
                item["active"] = True
                new_items.append(item)
            parent_id = int(current.get("id") or 0)
            chain_id = int(current.get("chain_id") or parent_id or new_id)
            new_order = {
                "id": new_id,
                "user_id": int(current.get("user_id") or 0),
                "user_name": str(current.get("user_name") or ""),
                "mode": "continuous",
                "raw_items": [str(src.get("raw") or "") for src in source_items],
                "items": new_items,
                "status": "queued",
                "stop_requested": False,
                "status_note": str(note or "⏳ Chờ cooldown cho vòng treo kế tiếp"),
                "wait_until": float(next_ready_at or 0.0),
                "current_item": "",
                "api_total": 0,
                "actual_total": 0,
                "error": "",
                "quota_charged": False,
                "auto_created": True,
                "parent_order_id": parent_id,
                "chain_id": chain_id,
                "chain_round": max(1, int(next_round or 1)),
                "created_at": now,
                "started_at": 0.0,
                "finished_at": 0.0,
            }
            recalc_order(new_order)
            current["status"] = "done"
            current["status_note"] = f"Hoàn tất vòng treo — tự tạo đơn #{new_id}"
            current["wait_until"] = 0.0
            current["current_item"] = ""
            current["finished_at"] = now
            current["error"] = ""
            current["next_order_id"] = new_id
            recalc_order(current)
            orders.append(new_order)
            self._data["next_order_id"] = max(next_seq, new_id + 1)
            self._save_locked()
            return copy.deepcopy(current), copy.deepcopy(new_order)

    def list_orders(self) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._data.get("orders") or [])

    def queue_position(self, order_id: int) -> tuple[int, int]:
        """Trả về (vị trí 1-based trong hàng đợi, tổng số đơn đang chờ).

        Vị trí 0 nghĩa là đơn không còn ở trạng thái queued (đang chạy/đã xong).
        """
        with self._lock:
            queued = sorted(
                (o for o in self._data.get("orders") or [] if o.get("status") == "queued"),
                key=lambda o: int(o.get("id") or 0),
            )
            for idx, order in enumerate(queued, start=1):
                if int(order.get("id") or 0) == int(order_id):
                    return idx, len(queued)
            return 0, len(queued)

    def get(self, order_id: int) -> dict | None:
        with self._lock:
            for order in self._data.get("orders") or []:
                if int(order.get("id") or 0) == int(order_id):
                    return copy.deepcopy(order)
        return None

    def replace(self, order: dict) -> None:
        with self._lock:
            target = None
            for candidate in self._data.get("orders") or []:
                if int(candidate.get("id") or 0) == int(order.get("id") or 0):
                    target = candidate
                    break
            if target is None:
                return
            incoming = copy.deepcopy(order)
            incoming["stop_requested"] = bool(target.get("stop_requested")) or bool(incoming.get("stop_requested"))
            incoming["created_at"] = target.get("created_at") or incoming.get("created_at") or _now()
            idx = (self._data["orders"]).index(target)
            self._data["orders"][idx] = incoming
            recalc_order(incoming)
            self._save_locked()

    def claim_order(self, order_id: int) -> dict | None:
        """Chuyển đúng 1 đơn queued thành running (dùng cho engine bỏ qua đơn đang chờ)."""
        with self._lock:
            target = None
            for candidate in self._data.get("orders") or []:
                if int(candidate.get("id") or 0) == int(order_id):
                    target = candidate
                    break
            if target is None or target.get("status") != "queued":
                return None
            target["status"] = "running"
            if not target.get("started_at"):
                target["started_at"] = _now()
            target["finished_at"] = 0.0
            target["wait_until"] = 0.0
            target["status_note"] = "Bắt đầu xử lý"
            target["error"] = ""
            self._save_locked()
            return copy.deepcopy(target)

    def claim_next(self) -> dict | None:
        with self._lock:
            queued = [o for o in self._data.get("orders") or [] if o.get("status") == "queued"]
            if not queued:
                return None
            first_id = int(min(queued, key=lambda o: int(o.get("id") or 0)).get("id") or 0)
        return self.claim_order(first_id) if first_id else None

    def is_stop_requested(self, order_id: int) -> bool:
        with self._lock:
            for order in self._data.get("orders") or []:
                if int(order.get("id") or 0) == int(order_id):
                    return bool(order.get("stop_requested"))
        return False

    def request_stop(self, order_id: int, user_id: int | None = None, is_admin: bool = False) -> tuple[bool, str]:
        with self._lock:
            orders = self._data.get("orders") or []
            order = None
            for candidate in orders:
                if int(candidate.get("id") or 0) == int(order_id):
                    order = candidate
                    break
            if order is None:
                return False, "Không tìm thấy đơn"
            if user_id is not None and int(order.get("user_id") or 0) != int(user_id) and not is_admin:
                return False, "Đây không phải đơn của bạn"
            chain_id = int(order.get("chain_id") or order.get("id") or 0)
            chain_orders = [
                candidate
                for candidate in orders
                if int(candidate.get("chain_id") or candidate.get("id") or 0) == chain_id
            ]
            active = [
                candidate
                for candidate in chain_orders
                if candidate.get("status") in ("queued", "running")
            ]
            if not active:
                return False, "Đơn đã kết thúc"
            now = _now()
            any_running = False
            for candidate in active:
                candidate["stop_requested"] = True
                if candidate.get("status") == "queued":
                    candidate["status"] = "cancelled"
                    candidate["finished_at"] = now
                    candidate["status_note"] = "Đã hủy khi đang chờ"
                    self._refund_quota_locked(candidate)
                else:
                    any_running = True
            self._save_locked()
            if any_running:
                return True, "Đã gửi yêu cầu dừng; bot sẽ dừng sau bước hiện tại"
            return True, "Đã hủy đơn đang chờ"

    def delete_order(self, order_id: int, user_id: int | None = None, is_admin: bool = False) -> tuple[bool, str]:
        """Xóa hẳn một đơn (nhập sai username...). Đơn đang chạy phải dừng trước."""
        with self._lock:
            orders = self._data.get("orders") or []
            for idx, candidate in enumerate(orders):
                if int(candidate.get("id") or 0) != int(order_id):
                    continue
                if user_id is not None and int(candidate.get("user_id") or 0) != int(user_id) and not is_admin:
                    return False, "Đây không phải đơn của bạn"
                if candidate.get("status") == "running":
                    return False, "Đơn đang chạy — bấm dừng trước rồi mới xóa được"
                if candidate.get("status") == "queued":
                    self._refund_quota_locked(candidate)
                orders.pop(idx)
                self._save_locked()
                return True, f"Đã xóa đơn #{int(order_id)}"
            return False, "Không tìm thấy đơn"

    def delete_orders_by_username(
        self, username, user_id: int | None = None, is_admin: bool = False
    ) -> tuple[bool, str, int]:
        """Xóa mọi đơn (trừ đơn đang chạy) chứa @username/video-id này.

        Người thường chỉ xóa được đơn của mình; admin xóa được mọi đơn.
        Đơn queued còn giữ quota kiểu cũ (đã trừ trước) được hoàn như delete_order.
        """
        key = normalize_block_name(username) or str(username or "").strip().lstrip("@").lower()
        if not key:
            return False, "Username không hợp lệ", 0
        with self._lock:
            orders = self._data.get("orders") or []
            removed_ids: list[int] = []
            skipped_running = 0
            for idx in range(len(orders) - 1, -1, -1):
                candidate = orders[idx]
                if user_id is not None and int(candidate.get("user_id") or 0) != int(user_id) and not is_admin:
                    continue
                matched = False
                for item in candidate.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    for field in ("target", "label", "raw"):
                        value = str(item.get(field) or "")
                        if not value:
                            continue
                        if value.strip().lstrip("@").lower() == key or normalize_block_name(value) == key:
                            matched = True
                            break
                    if matched:
                        break
                if not matched:
                    continue
                if candidate.get("status") == "running":
                    skipped_running += 1
                    continue
                if candidate.get("status") == "queued":
                    self._refund_quota_locked(candidate)
                removed_ids.append(int(candidate.get("id") or 0))
                orders.pop(idx)
            if not removed_ids:
                if skipped_running:
                    return False, "Đơn đang chạy — bấm dừng trước rồi mới xóa được", 0
                return False, f"Không tìm thấy đơn nào của @{key}" if not str(key).isdigit() else f"Không tìm thấy đơn nào chứa {key}", 0
            self._save_locked()
            label = key if str(key).isdigit() else f"@{key}"
            suffix = f" (bỏ qua {skipped_running} đơn đang chạy)" if skipped_running else ""
            ids_text = ", ".join(f"#{oid}" for oid in sorted(removed_ids))
            return True, f"Đã xóa {len(removed_ids)} đơn của {label}: {ids_text}{suffix}", len(removed_ids)

    def find_user_id_by_name(self, name) -> int | None:
        """Tra Telegram user_id theo @username Telegram đã lưu (users/orders)."""
        key = str(name or "").strip().lstrip("@").lower()
        if not key:
            return None
        with self._lock:
            for uid_key, entry in (self._data.get("users") or {}).items():
                if isinstance(entry, dict) and str(entry.get("username") or "").strip().lstrip("@").lower() == key:
                    try:
                        return int(uid_key)
                    except (TypeError, ValueError):
                        continue
            found = None
            for order in self._data.get("orders") or []:
                if str(order.get("user_name") or "").strip().lstrip("@").lower() == key:
                    try:
                        found = int(order.get("user_id") or 0) or found
                    except (TypeError, ValueError):
                        continue
            return found

    # ----- quota ngày + quota thưởng cộng dồn + giới thiệu (ref) -----

    def _quota_entry_locked(self, date_key: str, user_id: int, create: bool = False) -> dict:
        per_day = self._data.setdefault("quota", {}) if create else (self._data.get("quota") or {})
        per_user = per_day.setdefault(date_key, {}) if create else per_day.get(date_key)
        if not isinstance(per_user, dict):
            if not create:
                return {}
            per_user = {}
            per_day[date_key] = per_user
        entry = per_user.get(str(int(user_id)))
        if not isinstance(entry, dict):
            if not create:
                return {}
            entry = {"used": 0, "bonus": 0}
            per_user[str(int(user_id))] = entry
        else:
            entry.setdefault("used", 0)
            entry.setdefault("bonus", 0)
        return entry

    def _bonus_entry_locked(self, user_id: int, create: bool = False) -> dict:
        """Quỹ quota thưởng cộng dồn của user (không reset theo ngày)."""
        bonus_map = self._data.setdefault("quota_bonus", {}) if create else (self._data.get("quota_bonus") or {})
        uid_key = str(int(user_id))
        entry = bonus_map.get(uid_key)
        if not isinstance(entry, dict):
            if not create:
                return {}
            entry = {"balance": 0, "ref_credited": 0}
            bonus_map[uid_key] = entry
        else:
            entry.setdefault("balance", 0)
            entry.setdefault("ref_credited", 0)
        return entry

    def _sync_referral_bonus_locked(self, user_id: int, bonus_orders: int) -> bool:
        """Cộng phần quota thưởng ref còn thiếu vào quỹ vĩnh viễn của user.

        Quyền lợi = bonus_orders * (số người đã mời + 1 nếu chính user được giới thiệu).
        Mỗi đơn vị chỉ cấp một lần qua ref_credited nên không cộng trùng khi gọi lại
        và tự bao gồm các ref cũ đã có trong orders.json trước khi có quota_bonus.
        """
        try:
            uid = int(user_id)
            per_ref = max(0, int(bonus_orders or 0))
        except (TypeError, ValueError):
            return False
        if uid <= 0:
            return False
        invited = self._invited_count_locked(uid)
        referred = 1 if str(uid) in (self._data.get("referrals") or {}) else 0
        entitled = per_ref * (invited + referred)
        entry = self._bonus_entry_locked(uid, create=False)
        credited = int(entry.get("ref_credited") or 0) if entry else 0
        if entitled <= credited:
            return False
        entry = self._bonus_entry_locked(uid, create=True)
        entry["balance"] = max(0, int(entry.get("balance") or 0)) + (entitled - credited)
        entry["ref_credited"] = entitled
        return True

    def _refund_quota_locked(self, order: dict, count: int = 1) -> None:
        """Hoàn quota cho đơn chưa chạy có trừ trước kiểu cũ (không phải đơn treo tự sinh)."""
        charged = order.get("quota_charged")
        if charged is None:
            charged = bool(order.get("quota_date"))
        if not charged:
            return
        try:
            user_id = int(order.get("user_id") or 0)
            date_key = str(order.get("quota_date") or "") or quota_date_key(
                float(order.get("created_at") or _now())
            )
            entry = self._quota_entry_locked(date_key, user_id, create=False)
            if entry:
                entry["used"] = max(0, int(entry.get("used") or 0) - max(0, int(count)))
        except Exception:
            pass

    def refund_quota(
        self,
        user_id: int,
        count: int = 1,
        when: float | None = None,
        source: str = "daily",
        date_key: str | None = None,
    ) -> None:
        """Hoàn lượt đã giữ chỗ: nếu lượt đó lấy từ quota thưởng thì trả lại quỹ thưởng."""
        with self._lock:
            uid = int(user_id)
            amount = max(0, int(count))
            if amount <= 0:
                return
            if str(source or "") == "bonus":
                entry = self._bonus_entry_locked(uid, create=True)
                entry["balance"] = max(0, int(entry.get("balance") or 0)) + amount
            else:
                key = str(date_key or "") or quota_date_key(when)
                entry = self._quota_entry_locked(key, uid, create=False)
                if entry:
                    entry["used"] = max(0, int(entry.get("used") or 0) - amount)
            self._save_locked()

    def _invited_count_locked(self, user_id: int) -> int:
        uid = int(user_id)
        return sum(1 for value in (self._data.get("referrals") or {}).values() if int(value) == uid)

    def _user_known_locked(self, user_id: int) -> bool:
        uid = int(user_id)
        if str(uid) in (self._data.get("users") or {}):
            return True
        if str(uid) in (self._data.get("referrals") or {}):
            return True
        for order in self._data.get("orders") or []:
            if int(order.get("user_id") or 0) == uid:
                return True
        return False

    def touch_user(self, user_id: int, user_name: str = "", when: float | None = None) -> None:
        """Ghi nhận user đã tương tác với bot (để xác thực mã giới thiệu)."""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return
        if uid <= 0:
            return
        stamp = _now() if when is None else float(when)
        with self._lock:
            users = self._data.setdefault("users", {})
            entry = users.get(str(uid))
            if not isinstance(entry, dict):
                entry = {"username": "", "first_seen": stamp, "last_seen": stamp}
                users[str(uid)] = entry
            if user_name:
                entry["username"] = str(user_name)
            entry["last_seen"] = stamp
            self._save_locked()

    def _quota_status_locked(
        self,
        user_id: int,
        now: float | None,
        base_limit: int,
        bonus_orders: int,
        bonus_mode: str,
    ) -> dict:
        uid = int(user_id)
        _ = bonus_mode  # ref luôn là quota thưởng cộng dồn, không reset theo ngày
        self._sync_referral_bonus_locked(uid, bonus_orders)
        date_key = quota_date_key(now)
        entry = self._quota_entry_locked(date_key, uid, create=False)
        used = max(0, int(entry.get("used") or 0))
        bonus_entry = self._bonus_entry_locked(uid, create=False)
        bonus = max(0, int(bonus_entry.get("balance") or 0)) if bonus_entry else 0
        referrals = self._data.get("referrals") or {}
        invited_count = self._invited_count_locked(uid)
        referred_by = referrals.get(str(uid))
        is_referred = referred_by is not None
        base = max(0, int(base_limit))
        daily_remaining = max(0, base - used)
        limit = base + bonus
        return {
            "date": date_key,
            "user_id": uid,
            "base": base,
            "bonus_orders": max(0, int(bonus_orders)),
            "mode": "persistent",
            "invited_count": int(invited_count),
            "referred_by": int(referred_by) if referred_by else None,
            "is_referred": bool(is_referred),
            "used": used,
            "daily_remaining": int(daily_remaining),
            "bonus": int(bonus),
            "limit": int(limit),
            "remaining": int(daily_remaining + bonus),
        }

    def quota_status(
        self,
        user_id: int,
        now: float | None = None,
        base_limit: int = 10,
        bonus_orders: int = 5,
        bonus_mode: str = "daily",
    ) -> dict:
        """Quota: base lượt/ngày reset 0h VN + quỹ thưởng cộng dồn vĩnh viễn (admin + ref)."""
        with self._lock:
            changed = self._sync_referral_bonus_locked(int(user_id), bonus_orders)
            status = self._quota_status_locked(user_id, now, base_limit, bonus_orders, bonus_mode)
            if changed:
                self._save_locked()
            return status

    def consume_quota(
        self,
        user_id: int,
        count: int = 1,
        now: float | None = None,
        base_limit: int = 10,
        bonus_orders: int = 5,
        bonus_mode: str = "daily",
    ) -> tuple[bool, dict]:
        """Giữ chỗ quota: trừ lượt ngày trước, hết lượt ngày mới trừ quỹ thưởng.

        Trả về (đủ quota?, trạng thái sau khi trừ kèm source='daily'|'bonus'|'mixed').
        """
        count = max(1, int(count))
        with self._lock:
            changed = self._sync_referral_bonus_locked(int(user_id), bonus_orders)
            status = self._quota_status_locked(user_id, now, base_limit, bonus_orders, bonus_mode)
            if count > int(status["remaining"]):
                if changed:
                    self._save_locked()
                status["source"] = ""
                return False, status
            uid = int(user_id)
            date_key = str(status["date"])
            base = int(status["base"])
            used = int(status["used"])
            daily_remaining = max(0, base - used)
            daily_take = min(count, daily_remaining)
            bonus_take = count - daily_take
            if daily_take:
                entry = self._quota_entry_locked(date_key, uid, create=True)
                entry["used"] = used + daily_take
            if bonus_take:
                be = self._bonus_entry_locked(uid, create=True)
                be["balance"] = max(0, int(be.get("balance") or 0)) - bonus_take
            if daily_take and bonus_take:
                source = "mixed"
            elif bonus_take:
                source = "bonus"
            else:
                source = "daily"
            self._save_locked()
            status = self._quota_status_locked(uid, now, base_limit, bonus_orders, bonus_mode)
            status["source"] = source
            status["charged_daily"] = int(daily_take)
            status["charged_bonus"] = int(bonus_take)
            return True, status

    def adjust_quota(
        self,
        user_id: int,
        delta: int,
        when: float | None = None,
        base_limit: int = 10,
    ) -> tuple[bool, dict]:
        """Admin chỉnh quota thưởng vĩnh viễn (không reset, không kẹp trần).

        delta > 0: cộng delta vào quỹ thưởng.
        delta < 0: trừ quỹ thưởng trước, còn thiếu mới tăng lượt đã dùng hôm nay
        (không vượt quá base_limit của ngày).
        """
        try:
            uid = int(user_id)
            change = int(delta)
            base = max(0, int(base_limit))
        except (TypeError, ValueError):
            return False, {}
        if uid <= 0 or change == 0:
            return False, {}
        with self._lock:
            bonus_entry = self._bonus_entry_locked(uid, create=True)
            balance = max(0, int(bonus_entry.get("balance") or 0))
            if change > 0:
                bonus_entry["balance"] = balance + change
                self._save_locked()
                return True, {"added": change, "reduced": 0, "bonus": int(bonus_entry["balance"])}
            need = -change
            take_bonus = min(balance, need)
            bonus_entry["balance"] = balance - take_bonus
            need -= take_bonus
            daily_added = 0
            if need > 0:
                date_key = quota_date_key(when)
                qentry = self._quota_entry_locked(date_key, uid, create=True)
                used = max(0, int(qentry.get("used") or 0))
                new_used = max(used, min(base, used + need))
                daily_added = new_used - used
                qentry["used"] = new_used
            self._save_locked()
            return True, {
                "added": 0,
                "reduced": int(take_bonus + daily_added),
                "bonus_reduced": int(take_bonus),
                "daily_reduced": int(daily_added),
                "bonus": int(bonus_entry["balance"]),
            }

    def adjust_quota_used(
        self,
        user_id: int,
        delta_used: int,
        when: float | None = None,
        base_limit: int = 10,
    ) -> tuple[bool, int]:
        """Tương thích cũ: delta_used dương = giảm quota (như adjust_quota âm)."""
        if int(delta_used) == 0:
            return False, 0
        ok, info = self.adjust_quota(user_id, -int(delta_used), when=when, base_limit=base_limit)
        if not ok:
            return False, 0
        status = self.quota_status(user_id, now=when, base_limit=base_limit)
        return True, int(status.get("used") or 0)

    def register_referral(
        self,
        new_user_id: int,
        inviter_id: int,
        new_user_name: str = "",
        now: float | None = None,
        bonus_orders: int = 5,
        bonus_mode: str = "daily",
    ) -> tuple[bool, str, dict]:
        """Ghi nhận ref khi người mới nhắn /start ref_<id> lần đầu.

        Mỗi Telegram user chỉ được tính là người được giới thiệu 1 lần; không tự
        giới thiệu chính mình; inviter phải đã từng dùng bot. Bonus ref luôn cộng
        vào quỹ quota thưởng vĩnh viễn (không reset theo ngày) cho cả hai bên.
        """
        _ = bonus_mode  # giữ tham số để tương thích config cũ
        try:
            new_uid = int(new_user_id)
            inviter_uid = int(inviter_id)
        except (TypeError, ValueError):
            return False, "Mã giới thiệu không hợp lệ", {}
        if new_uid <= 0 or inviter_uid <= 0 or new_uid == inviter_uid:
            return False, "Không thể tự giới thiệu chính mình", {}
        with self._lock:
            referrals = self._data.setdefault("referrals", {})
            if str(new_uid) in referrals:
                return False, "Tài khoản này đã được giới thiệu trước đó", self._quota_status_locked(
                    new_uid, now, 10, bonus_orders, bonus_mode
                )
            if self._user_known_locked(new_uid):
                return False, "Chỉ tính giới thiệu cho người mới lần đầu dùng bot", self._quota_status_locked(
                    new_uid, now, 10, bonus_orders, bonus_mode
                )
            if not self._user_known_locked(inviter_uid):
                return False, "Mã giới thiệu không hợp lệ (người giới thiệu chưa dùng bot)", {}
            stamp = _now() if now is None else float(now)
            referrals[str(new_uid)] = inviter_uid
            bonus_amount = max(0, int(bonus_orders))
            self._sync_referral_bonus_locked(inviter_uid, bonus_amount)
            self._sync_referral_bonus_locked(new_uid, bonus_amount)
            users = self._data.setdefault("users", {})
            if str(new_uid) not in users:
                users[str(new_uid)] = {
                    "username": str(new_user_name or ""),
                    "first_seen": stamp,
                    "last_seen": stamp,
                }
            self._save_locked()
            return True, f"Đã ghi nhận giới thiệu từ ID {inviter_uid}", {
                "new_user_id": new_uid,
                "inviter_id": inviter_uid,
                "mode": "persistent",
                "bonus_orders": bonus_amount,
            }

    # ----- blocklist (admin chặn username) -----

    def find_active_order(self, user_id: int, dedupe_key: str) -> dict | None:
        """Tìm đơn queued/running của ĐÚNG user này chứa mục trùng khóa (chống gửi trùng)."""
        if not dedupe_key:
            return None
        with self._lock:
            for order in self._data.get("orders") or []:
                if order.get("status") not in ("queued", "running"):
                    continue
                if int(order.get("user_id") or 0) != int(user_id):
                    continue
                for item in order.get("items") or []:
                    if dedupe_key_for_item(item) == dedupe_key:
                        return copy.deepcopy(order)
        return None

    def is_blocked(self, target) -> bool:
        key = normalize_block_name(target)
        if not key:
            return False
        with self._lock:
            return key in (self._data.get("blocked") or [])

    def list_blocked(self) -> list[str]:
        with self._lock:
            return list(self._data.get("blocked") or [])

    def block_username(self, target) -> tuple[bool, str]:
        key = normalize_block_name(target)
        if not key:
            return False, "Username không hợp lệ"
        with self._lock:
            blocked = self._data.setdefault("blocked", [])
            if key in blocked:
                return False, f"@{key} đã bị chặn rồi"
            blocked.append(key)
            self._save_locked()
            return True, f"Đã chặn @{key}"

    def unblock_username(self, target) -> tuple[bool, str]:
        key = normalize_block_name(target)
        if not key:
            return False, "Username không hợp lệ"
        with self._lock:
            blocked = self._data.setdefault("blocked", [])
            if key not in blocked:
                return False, f"@{key} không nằm trong danh sách chặn"
            blocked.remove(key)
            self._save_locked()
            return True, f"Đã gỡ chặn @{key}"

    def get_cooldown(self, key: str) -> float:
        with self._lock:
            try:
                return float((self._data.get("cooldowns") or {}).get(key) or 0.0)
            except (TypeError, ValueError):
                return 0.0

    def set_cooldown(self, key: str, ready_at: float) -> None:
        with self._lock:
            cooldowns = self._data.setdefault("cooldowns", {})
            cooldowns[str(key)] = float(ready_at)
            self._save_locked()

    def earliest_final_due(self) -> float:
        earliest = 0.0
        with self._lock:
            for order in self._data.get("orders") or []:
                for item in order.get("items") or []:
                    for rnd in item.get("rounds") or []:
                        if rnd.get("finalized"):
                            continue
                        due = float(rnd.get("final_due") or 0.0)
                        if due > 0 and (earliest == 0.0 or due < earliest):
                            earliest = due
        return earliest


def _cfg_bool(value, default: bool = True) -> bool:
    """Đọc bool từ config (chấp nhận bool thật hoặc chuỗi true/false/1/0)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def _cooldown_target_for_item(item: dict) -> tuple[str, str] | None:
    """Suy ra (service, target) để tra cooldown ngay cả khi item chưa resolve."""
    if not isinstance(item, dict):
        return None
    service = str(item.get("service") or "")
    target = str(item.get("target") or "")
    if service and target:
        return service, target
    raw = str(item.get("raw") or "").strip()
    try:
        vid = tab.video_id(raw) or ""
    except Exception:
        vid = ""
    if vid:
        return "3", str(vid)
    match = re.search(r"@([A-Za-z0-9._]+)", raw)
    if match and (raw.startswith("@") or "tiktok.com" in raw.lower()):
        try:
            return "1", tab.normalize_follow_user(match.group(1))
        except Exception:
            return None
    if raw and "/" not in raw and " " not in raw:
        try:
            if re.fullmatch(r"@?[A-Za-z0-9._]{1,64}", raw):
                return "1", tab.normalize_follow_user(raw)
        except Exception:
            pass
    return None


def item_provider_timers(
    item: dict,
    store: OrderStore | None = None,
    provider_ids: list[str] | tuple[str, ...] | None = None,
    now: float | None = None,
) -> list[dict]:
    """Hoạt độ của từng API cho 1 account/mục: giờ hết cooldown riêng + còn bao lâu.

    Ready_at lấy mốc muộn hơn giữa trạng thái đã lưu trên item và cooldown dùng
    chung theo khóa ``provider:service:target`` trong orders.json (để đơn của
    người khác cùng acc cũng thấy đúng đồng hồ của API đó).
    """
    now_ts = _now() if now is None else float(now)
    if provider_ids is None:
        provider_ids = list(tab.PROVIDERS.keys())
    providers = item.get("providers") if isinstance(item.get("providers"), dict) else {}
    target_info = _cooldown_target_for_item(item)
    timers: list[dict] = []
    for pid in provider_ids:
        raw_state = providers.get(pid)
        state = raw_state if isinstance(raw_state, dict) else {}
        ready_at = 0.0
        try:
            ready_at = max(ready_at, float(state.get("ready_at") or 0.0))
        except (TypeError, ValueError):
            pass
        if target_info is not None and store is not None:
            try:
                ready_at = max(
                    ready_at,
                    float(store.get_cooldown(f"{pid}:{target_info[0]}:{target_info[1]}")),
                )
            except Exception:
                pass
        try:
            delivered = int(state.get("delivered") or 0)
        except (TypeError, ValueError):
            delivered = 0
        timers.append(
            {
                "provider": pid,
                "disabled": bool(state.get("disabled")),
                "ready_at": ready_at,
                "remaining": max(0.0, ready_at - now_ts),
                "state": state,
                "delivered": delivered,
                "error": str(state.get("error") or ""),
            }
        )
    return timers


def item_next_ready_at(
    item: dict,
    store: OrderStore | None = None,
    provider_ids: list[str] | tuple[str, ...] | None = None,
    now: float | None = None,
) -> float:
    """Mốc mục này gửi được ít nhất 1 API: 0 nếu có API đã sẵn sàng, ngược lại mốc sớm nhất."""
    now_ts = _now() if now is None else float(now)
    timers = [
        t for t in item_provider_timers(item, store, provider_ids, now_ts)
        if not t["disabled"]
    ]
    if not timers:
        return 0.0
    ready = min(float(t["ready_at"]) for t in timers)
    return ready if ready > now_ts else 0.0


def order_ready_at(
    order: dict,
    store: OrderStore | None = None,
    provider_ids: list[str] | tuple[str, ...] | None = None,
    now: float | None = None,
) -> float:
    """Mốc đơn chạy được (0 = sẵn sàng): mốc sớm nhất của các mục/API còn bật."""
    now_ts = _now() if now is None else float(now)
    ready = 0.0
    for item in order.get("items") or []:
        if not isinstance(item, dict):
            continue
        ready = max(ready, item_next_ready_at(item, store, provider_ids, now_ts))
    return ready


ESTIMATED_ROUND_FALLBACK = 60.0


def _estimate_round_seconds(orders: list[dict]) -> float:
    """Thời gian 1 vòng ước tính từ các vòng đã chạy xong; chưa có thì 60 giây."""
    samples: list[float] = []
    for order in orders:
        if not isinstance(order, dict):
            continue
        for item in order.get("items") or []:
            if not isinstance(item, dict):
                continue
            for rnd in item.get("rounds") or []:
                if not isinstance(rnd, dict) or rnd.get("status") != "ok":
                    continue
                try:
                    started = float(rnd.get("started_at") or 0.0)
                    finished = float(rnd.get("finished_at") or 0.0)
                except (TypeError, ValueError):
                    continue
                if started > 0 and finished > started:
                    samples.append(finished - started)
    if not samples:
        return ESTIMATED_ROUND_FALLBACK
    recent = samples[-20:]
    average = sum(recent) / len(recent)
    return max(5.0, min(300.0, average))


def normalized_wait_until(order: dict, ready_at: float, now: float | None = None) -> float:
    """Mốc hẹn giờ thực của đơn; bỏ mốc cooldown cũ (từng tính theo API muộn nhất)."""
    now_ts = _now() if now is None else float(now)
    try:
        wait_until = max(0.0, float(order.get("wait_until") or 0.0))
    except (TypeError, ValueError):
        wait_until = 0.0
    note = str(order.get("status_note") or "").lower()
    if wait_until > 0 and "cooldown" in note and ready_at < wait_until:
        wait_until = ready_at if ready_at > now_ts else 0.0
    return wait_until


def estimate_queue_wait(
    order_id: int,
    orders: list[dict] | None = None,
    store: OrderStore | None = None,
    provider_ids: list[str] | tuple[str, ...] | None = None,
    worker_threads: int = 1,
    now: float | None = None,
) -> float:
    """Ước tính số giây tới lúc đơn queued bắt đầu (0 nếu không còn chờ/không tìm thấy).

    Mô phỏng theo sự kiện giống engine: đơn đủ điều kiện (cooldown API sớm nhất và
    wait_until) được nhặt theo id; đơn đang cooldown bị bỏ qua để đơn khác chạy;
    cùng-target không chạy chồng; tôn trọng số worker và thời lượng vòng thực đo gần đây.
    """
    now_ts = _now() if now is None else float(now)
    if orders is None:
        if store is None:
            return 0.0
        orders = store.list_orders()
    else:
        orders = list(orders)
    try:
        target_id = int(order_id)
        workers = max(1, int(worker_threads or 1))
    except (TypeError, ValueError):
        return 0.0
    target = None
    for order in orders:
        if isinstance(order, dict) and int(order.get("id") or 0) == target_id:
            target = order
            break
    if target is None or target.get("status") != "queued":
        return 0.0

    def target_keys(order: dict) -> tuple[str, ...]:
        keys: list[str] = []
        for item in order.get("items") or []:
            if not isinstance(item, dict):
                continue
            key = dedupe_key_for_item(item)
            if key and key not in keys:
                keys.append(key)
        return tuple(keys)

    def item_work(order: dict) -> float:
        if str(order.get("mode") or "") != "direct":
            return round_est
        pending = sum(
            1 for item in order.get("items") or []
            if isinstance(item, dict) and item.get("status") not in ("done", "error")
        )
        return round_est * max(1, pending)

    round_est = _estimate_round_seconds(orders)
    running = sorted(
        (o for o in orders if isinstance(o, dict) and o.get("status") == "running"),
        key=lambda o: int(o.get("id") or 0),
    )
    slots = [now_ts] * workers
    target_free: dict[str, float] = {}
    for order in running:
        slot = min(range(workers), key=lambda i: slots[i])
        try:
            started = float(order.get("started_at") or 0.0)
        except (TypeError, ValueError):
            started = 0.0
        elapsed = max(0.0, now_ts - started) if started > 0 else 0.0
        finish = now_ts + max(5.0, item_work(order) - elapsed)
        slots[slot] = max(slots[slot], finish)
        for key in target_keys(order):
            target_free[key] = max(target_free.get(key, 0.0), finish)

    pending: list[dict] = []
    for order in orders:
        if not isinstance(order, dict) or order.get("status") != "queued":
            continue
        oid = int(order.get("id") or 0)
        ready_at = order_ready_at(order, store, provider_ids, now_ts)
        release = max(now_ts, ready_at, normalized_wait_until(order, ready_at, now_ts))
        pending.append(
            {
                "id": oid,
                "release": release,
                "keys": target_keys(order),
                "work": item_work(order),
            }
        )
    pending.sort(key=lambda job: (job["release"], job["id"]))
    eps = 1e-6
    clock = now_ts
    while pending:
        progressed = True
        while progressed:
            progressed = False
            free_slots = [i for i, free in enumerate(slots) if free <= clock + eps]
            if not free_slots:
                break
            pick = None
            for job in pending:  # pending đã sắp theo (release, id)
                if job["release"] > clock + eps:
                    break
                if all(target_free.get(key, 0.0) <= clock + eps for key in job["keys"]):
                    pick = job
                    break
            if pick is None:
                break
            slot = free_slots[0]
            finish = clock + pick["work"]
            slots[slot] = finish
            for key in pick["keys"]:
                target_free[key] = max(target_free.get(key, 0.0), finish)
            pending.remove(pick)
            if pick["id"] == target_id:
                return max(0.0, clock - now_ts)
            progressed = True
        if not pending:
            break
        events = [free for free in slots if free > clock + eps]
        events.extend(job["release"] for job in pending if job["release"] > clock + eps)
        for job in pending:
            for key in job["keys"]:
                due = target_free.get(key, 0.0)
                if due > clock + eps:
                    events.append(due)
        if not events:
            break
        clock = min(events)
    return 0.0

def build_account_ledger(orders: list[dict]) -> dict:
    """Tổng hợp theo từng @account từ toàn bộ đơn (nguồn sự thật vẫn là orders.json).

    Mỗi account có: tổng API báo, tổng follow thực (cộng gain các vòng đã đo —
    vòng chưa chốt dùng số đọc ngay, khi chốt sẽ tự sửa vì gain bị ghi đè),
    số vòng đã chạy/OK, trước→sau+gần nhất, các đơn đã gắn.
    """
    ledger: dict[str, dict] = {}
    for order in orders or []:
        if not isinstance(order, dict):
            continue
        for item in order.get("items") or []:
            if not isinstance(item, dict):
                continue
            if item.get("kind") != "account" or str(item.get("service") or "") != "1":
                continue
            target = str(item.get("target") or "").strip().lower()
            if not target:
                continue
            entry = ledger.get(target)
            if entry is None:
                entry = {
                    "target": target,
                    "label": f"@{target}",
                    "api_total": 0,
                    "actual_total": 0,
                    "rounds": 0,
                    "ok_rounds": 0,
                    "last_before": None,
                    "last_after": None,
                    "last_gain": None,
                    "last_at": 0.0,
                    "order_ids": [],
                    "user_ids": [],
                }
                ledger[target] = entry
            label = str(item.get("label") or "").strip()
            if label:
                entry["label"] = label
            providers = item.get("providers") if isinstance(item.get("providers"), dict) else {}
            for state in providers.values():
                if isinstance(state, dict):
                    try:
                        entry["api_total"] += int(state.get("delivered") or 0)
                    except (TypeError, ValueError):
                        pass
            for rnd in item.get("rounds") or []:
                if not isinstance(rnd, dict):
                    continue
                entry["rounds"] += 1
                if rnd.get("status") == "ok":
                    entry["ok_rounds"] += 1
                gain = rnd.get("gain")
                if isinstance(gain, (int, float)) and not isinstance(gain, bool):
                    entry["actual_total"] += int(gain)
                    entry["last_gain"] = int(gain)
                before = rnd.get("before")
                if isinstance(before, int):
                    entry["last_before"] = before
                after = rnd.get("after_final")
                if not isinstance(after, int):
                    after = rnd.get("after_immediate")
                if isinstance(after, int):
                    entry["last_after"] = after
                stamp = float(rnd.get("finished_at") or rnd.get("started_at") or 0.0)
                if stamp >= float(entry.get("last_at") or 0.0):
                    entry["last_at"] = stamp
            oid = int(order.get("id") or 0)
            if oid and oid not in entry["order_ids"]:
                entry["order_ids"].append(oid)
            uid = int(order.get("user_id") or 0)
            if uid and uid not in entry["user_ids"]:
                entry["user_ids"].append(uid)
    for entry in ledger.values():
        entry["order_ids"].sort()
        entry["user_ids"].sort()
    return ledger


def write_account_ledger(path: str, orders: list[dict]) -> dict:
    """Ghi accounts.json (tổng hợp theo @account) cạnh orders.json, ghi atomic."""
    ledger = build_account_ledger(orders)
    if not path:
        return ledger
    try:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(ledger, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
    except OSError:
        pass
    return ledger


class OrderEngine:
    """Multi-worker queue engine: each worker claims ready orders; same target is serialized."""

    def __init__(
        self,
        store: OrderStore,
        config: dict,
        client_factory=None,
        follower_reader=None,
        solver_factory=None,
        on_order_done=None,
        on_account_round=None,
        on_round_finalized=None,
        accounts_path: str | None = None,
        quota_clock=None,
    ):
        self.store = store
        self.config = dict(config or {})
        self.reader = follower_reader or tab.TikTokFollowerReader()
        self._client_factory = client_factory
        self._solver_factory = solver_factory
        self._on_order_done = on_order_done
        self._on_account_round = on_account_round
        self._on_round_finalized = on_round_finalized
        self._quota_clock = quota_clock or self.config.get("quota_clock")
        try:
            self.quota_admin_ids = {int(x) for x in (self.config.get("admin_ids") or [])}
        except (TypeError, ValueError):
            self.quota_admin_ids = set()
        if accounts_path:
            self._accounts_path = str(accounts_path)
        elif self.config.get("accounts_path"):
            self._accounts_path = str(self.config.get("accounts_path"))
        elif self.config.get("accounts_file"):
            raw_acc = str(self.config.get("accounts_file"))
            self._accounts_path = raw_acc if os.path.isabs(raw_acc) else os.path.join(
                os.path.dirname(os.path.abspath(store.path)), raw_acc
            )
        else:
            self._accounts_path = os.path.join(os.path.dirname(os.path.abspath(store.path)), "accounts.json")
        provider_choice = str(self.config.get("provider") or "all").lower()
        self.provider_ids = tab.resolve_providers(provider_choice)
        try:
            self.amount = int(self.config.get("amount") or 0) or None
        except (TypeError, ValueError):
            self.amount = None
        try:
            self.default_cooldown = max(1.0, float(self.config.get("cooldown") or DEFAULT_COOLDOWN))
        except (TypeError, ValueError):
            self.default_cooldown = DEFAULT_COOLDOWN
        raw_workers = self.config.get("worker_threads", self.config.get("workers", 2))
        try:
            workers = int(raw_workers)
        except (TypeError, ValueError):
            workers = 2
        self.worker_threads = max(1, min(16, workers or 1))
        self._shutdown = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self._thread: threading.Thread | None = None
        self._worker_wakes: list[threading.Event] = []
        self._sched_lock = threading.RLock()
        self._active_targets: dict[str, int] = {}
        self._active_orders: set[int] = set()
        self._reserved_keys: dict[int, tuple[str, ...]] = {}
        self._order_locks: dict[int, threading.RLock] = {}
        self._due_lock = threading.Lock()
        self._ledger_lock = threading.Lock()
        self._clients: dict = {}
        self._clients_lock = threading.RLock()
        self._solver = None
        self._watchers: dict = {}
        self.init_error = ""

    # ----- lifecycle -----

    def start(self) -> None:
        with self._sched_lock:
            if any(t.is_alive() for t in self._threads):
                return
            self._shutdown.clear()
            self._wake.clear()
            self._worker_wakes = [threading.Event() for _ in range(self.worker_threads)]
            self._threads = [
                threading.Thread(
                    target=self._worker_loop,
                    args=(index,),
                    name=f"order-worker-{index + 1}",
                    daemon=True,
                )
                for index in range(self.worker_threads)
            ]
            self._thread = self._threads[0]
            for thread in self._threads:
                thread.start()

    def wake(self) -> None:
        self._wake.set()
        with self._sched_lock:
            events = list(self._worker_wakes)
        for event in events:
            event.set()

    def shutdown(self, timeout: float = 8.0) -> None:
        self._shutdown.set()
        self.wake()
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._sched_lock:
            threads = list(self._threads)
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining > 0 and thread.is_alive():
                thread.join(timeout=remaining)
        with self._sched_lock:
            self._threads = []
            self._worker_wakes = []
            self._thread = None
        self._close_clients()

    def _order_lock(self, order_id: int) -> threading.RLock:
        with self._sched_lock:
            lock = self._order_locks.get(int(order_id))
            if lock is None:
                lock = threading.RLock()
                self._order_locks[int(order_id)] = lock
            return lock

    def _idle_timeout(self) -> float:
        wake_at = self._next_wake_at()
        if not wake_at:
            return 5.0
        return max(0.2, min(5.0, wake_at - _now()))

    def _worker_loop(self, index: int) -> None:
        with self._sched_lock:
            wake_event = self._worker_wakes[index]
        while not self._shutdown.is_set():
            try:
                self._expire_abandoned_cooldowns()
                self._maybe_run_due_checks()
            except EngineShutdown:
                break
            except Exception:
                traceback.print_exc()
            order = None
            try:
                order = self._claim_ready_order()
            except Exception:
                traceback.print_exc()
            if order is None:
                wake_event.wait(self._idle_timeout())
                wake_event.clear()
                continue
            try:
                self._process_order(order)
            except OrderStopped:
                with self._order_lock(int(order["id"])):
                    self._finish_order(order, "stopped", "Đã dừng theo yêu cầu")
            except EngineShutdown:
                # Hand the order back to the queue; cooldowns and completed items stay saved.
                saved = self.store.get(order["id"]) or order
                now = _now()
                self._interrupt_running_rounds(saved, now)
                if saved.get("stop_requested"):
                    with self._order_lock(int(saved["id"])):
                        self._finish_order(saved, "stopped", "Đã dừng theo yêu cầu")
                else:
                    saved["status"] = "queued"
                    saved["status_note"] = "Tiếp tục sau khi bot khởi động lại"
                    saved["wait_until"] = 0.0
                    self.store.replace(saved)
            except EngineError as exc:
                with self._order_lock(int(order["id"])):
                    self._finish_order(order, "error", f"Lỗi: {exc}", error=str(exc))
            except Exception as exc:  # keep the bot alive for later orders
                traceback.print_exc()
                with self._order_lock(int(order["id"])):
                    self._finish_order(order, "error", f"Lỗi không mong đợi: {exc}", error=str(exc))
            finally:
                self._release_target_reservation(order)
                if not self._shutdown.is_set():
                    self.wake()

    def _interrupt_running_rounds(self, order: dict, when: float | None = None) -> None:
        interrupt_running_rounds(order, when)

    def _finish_order(self, order: dict, status: str, note: str, error: str = "") -> None:
        saved = self.store.get(order["id"]) or order
        now = _now()
        self._interrupt_running_rounds(saved, now)
        saved["status"] = status
        saved["status_note"] = note
        if error:
            saved["error"] = error
        saved["finished_at"] = now
        saved["wait_until"] = 0.0
        saved["current_item"] = ""
        self.store.replace(saved)
        if self._on_order_done is not None:
            try:
                snapshot = self.store.get(saved["id"]) or saved
                self._on_order_done(snapshot)
            except Exception:
                traceback.print_exc()

    # ----- per-account notifications + accounts ledger -----

    def _update_ledger(self) -> None:
        try:
            with self._ledger_lock:
                write_account_ledger(self._accounts_path, self.store.list_orders())
        except Exception:
            traceback.print_exc()

    def _find_round(self, order: dict, item_idx: int, round_no: int):
        items = order.get("items") or []
        if item_idx < 0 or item_idx >= len(items):
            return None, None
        item = items[item_idx]
        found = None
        for rnd in item.get("rounds") or []:
            try:
                if int(rnd.get("round") or 0) == int(round_no):
                    found = rnd
            except (TypeError, ValueError):
                continue
        return item, found

    def _notify_account_round(self, order_id: int, item_idx: int, round_no: int) -> None:
        """Báo cáo ngay cho 1 account vừa buff xong 1 vòng (kể cả treo từng vòng)."""
        self._update_ledger()
        if self._on_account_round is None:
            return
        snapshot = self.store.get(order_id)
        if snapshot is None:
            return
        item, rnd = self._find_round(snapshot, item_idx, round_no)
        if item is None or rnd is None:
            return
        try:
            self._on_account_round(copy.deepcopy(snapshot), copy.deepcopy(item), copy.deepcopy(rnd))
        except Exception:
            traceback.print_exc()

    def _notify_round_finalized(self, order_id: int, item_idx: int, round_no: int) -> None:
        """Báo chốt số follow thực của 1 vòng khi đã đọc lại sau cooldown."""
        self._update_ledger()
        if self._on_round_finalized is None:
            return
        snapshot = self.store.get(order_id)
        if snapshot is None:
            return
        item, rnd = self._find_round(snapshot, item_idx, round_no)
        if item is None or rnd is None:
            return
        try:
            self._on_round_finalized(copy.deepcopy(snapshot), copy.deepcopy(item), copy.deepcopy(rnd))
        except Exception:
            traceback.print_exc()

    # ----- clients / solver -----

    def _default_solver_factory(self):
        cfg = self.config
        args = SimpleNamespace(
            solver=str(cfg.get("solver") or "auto"),
            solver_key=str(cfg.get("solver_key") or ""),
            solver_base=str(cfg.get("solver_base") or ""),
            chrome_cdp=str(cfg.get("chrome_cdp") or ""),
            chrome_launch=False,
            chrome_headed=True,
            chromium_bin=str(cfg.get("chromium_bin") or ""),
            xvfb_bin=str(cfg.get("xvfb_bin") or ""),
        )
        provider, key, base = tab.resolve_solver_config(args)
        if provider == "chromium":
            raw_pool = cfg.get("solver_pool")
            try:
                pool_size = 2 if raw_pool in (None, "") else int(raw_pool)
            except (TypeError, ValueError):
                pool_size = 2
            pool_size = max(1, min(4, pool_size))
            return tab.ChromeSolverPool(
                size=pool_size,
                launch_local=True,
                chromium_bin=args.chromium_bin or None,
                xvfb_bin=args.xvfb_bin or None,
                hidden_offscreen=_cfg_bool(cfg.get("chromium_hidden"), True),
            )
        if provider == "chrome":
            return tab.ChromeCdpSolver(cdp_url=key or None, launch=False)
        if provider in tab.SOLVER_PROVIDERS:
            return tab.TurnstileSolver(provider, key, base=base)
        return None

    def _ensure_clients(self) -> dict:
        with self._clients_lock:
            if self._clients:
                return self._clients
            self.init_error = ""
            solver = None
            watchers: dict = {}
            clients: dict = {}
            try:
                if self._solver_factory is not None:
                    solver = self._solver_factory()
                elif self._client_factory is None:
                    solver = self._default_solver_factory()
                if self._client_factory is not None:
                    for pid in self.provider_ids:
                        clients[pid] = self._client_factory(pid, solver)
                else:
                    for pid in self.provider_ids:
                        watchers[pid] = tab.IpWatcher(
                            endpoints=tab.provider_ip_endpoints(tab.PROVIDERS[pid][1])
                        )
                    for watcher in watchers.values():
                        watcher.current(force=True)
                    for pid in self.provider_ids:
                        label, base_url = tab.PROVIDERS[pid]
                        cli = tab.ProviderClient(
                            pid,
                            base_url,
                            pool=1,
                            solver=solver,
                            ip_watcher=watchers[pid],
                        )
                        clients[pid] = cli
                    for pid, cli in clients.items():
                        with tab.console.status(f"[bold #00bbf9]Bot: lấy token {tab.PROVIDERS[pid][0]}…[/]", spinner="dots12"):
                            cli.token()
                    if solver is None:
                        blocked = [pid for pid, cli in clients.items() if getattr(cli, "human_required", False)]
                        if blocked:
                            names = ", ".join(tab.PROVIDERS[pid][0] for pid in blocked)
                            raise EngineError(
                                f"Cloudflare Turnstile đang bật cho {names} nhưng chưa có solver. "
                                "Trên Windows cần cài Chrome/Chromium/Edge hoặc đặt CAPSOLVER_API_KEY / "
                                "TWOCAPTCHA_API_KEY."
                            )
            except Exception as exc:
                for cli in clients.values():
                    try:
                        cli.close()
                    except Exception:
                        pass
                for watcher in watchers.values():
                    try:
                        watcher.close()
                    except Exception:
                        pass
                if solver is not None:
                    try:
                        solver.close()
                    except Exception:
                        pass
                message = str(exc)
                self.init_error = message
                if isinstance(exc, EngineError):
                    raise
                raise EngineError(message) from exc
            self._solver = solver
            self._watchers = watchers
            self._clients = clients
            self.init_error = ""
            return self._clients

    def _close_clients(self) -> None:
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients = {}
            watchers = list(self._watchers.values())
            self._watchers = {}
            solver = self._solver
            self._solver = None
        for cli in clients:
            try:
                cli.close()
            except Exception:
                pass
        for watcher in watchers:
            try:
                watcher.close()
            except Exception:
                pass
        if solver is not None:
            try:
                solver.close()
            except Exception:
                pass

    # ----- waiting helpers -----

    def _check_stop(self, order_id: int) -> None:
        if self._shutdown.is_set():
            raise EngineShutdown()
        if self.store.is_stop_requested(order_id):
            raise OrderStopped()

    def _wait_until(self, order: dict, when: float, reason: str) -> None:
        when = float(when or 0.0)
        if when <= _now():
            return
        order["wait_until"] = when
        order["status_note"] = reason
        self.store.replace(order)
        try:
            while True:
                self._check_stop(order["id"])
                remaining = when - _now()
                if remaining <= 0:
                    return
                self._maybe_run_due_checks()
                self._shutdown.wait(min(0.5, max(0.05, remaining)))
        finally:
            order["wait_until"] = 0.0
            order["status_note"] = ""

    def _expire_abandoned_cooldowns(self) -> None:
        """No-op hook kept so stale cooldowns can be inspected by tests later."""

    # ----- order processing -----

    def _order_ready_at(self, order: dict) -> float:
        """Mốc sớm nhất trong các mục/API còn bật để đơn chạy được (0 = chạy ngay)."""
        return order_ready_at(order, self.store, self.provider_ids)

    def _normalized_wait_until(self, order: dict, ready_at: float, now: float | None = None) -> float:
        return normalized_wait_until(order, ready_at, now)

    def _order_target_keys(self, order: dict) -> tuple[str, ...]:
        keys: list[str] = []
        for item in order.get("items") or []:
            if not isinstance(item, dict):
                continue
            key = dedupe_key_for_item(item)
            if key and key not in keys:
                keys.append(key)
        return tuple(keys)

    def _release_target_reservation(self, order: dict | None) -> None:
        if not isinstance(order, dict):
            return
        try:
            oid = int(order.get("id") or 0)
        except (TypeError, ValueError):
            return
        with self._sched_lock:
            if oid not in self._active_orders:
                return
            self._active_orders.discard(oid)
            keys = self._reserved_keys.pop(oid, ())
            for key in keys:
                count = int(self._active_targets.get(key, 0)) - 1
                if count > 0:
                    self._active_targets[key] = count
                else:
                    self._active_targets.pop(key, None)

    def _effective_ready_at(self, order: dict) -> float:
        """Mốc đơn chạy được: muộn hơn giữa cooldown API sớm nhất và mốc hẹn giờ của đơn."""
        now = _now()
        ready_at = self._order_ready_at(order)
        wait_until = self._normalized_wait_until(order, ready_at, now)
        return max(ready_at, wait_until)

    def _next_wake_at(self) -> float:
        candidates: list[float] = []
        due = self.store.earliest_final_due()
        if due:
            candidates.append(float(due))
        now = _now()
        for order in self.store.list_orders():
            if order.get("status") == "queued":
                ready = self._effective_ready_at(order)
                if ready > now:
                    candidates.append(float(ready))
        return min(candidates) if candidates else 0.0

    def _claim_ready_order(self) -> dict | None:
        """Lấy đơn queued đã hết cooldown sớm nhất; bỏ qua đơn đang chờ hoặc trùng target đang chạy."""
        with self._sched_lock:
            now = _now()
            for order in sorted(
                self.store.list_orders(), key=lambda o: int(o.get("id") or 0)
            ):
                if order.get("status") != "queued":
                    continue
                oid = int(order.get("id") or 0)
                ready_at = self._order_ready_at(order)
                stored_wait = float(order.get("wait_until") or 0.0)
                wait_until = self._normalized_wait_until(order, ready_at, now)
                due_at = max(ready_at, wait_until)
                if due_at > now:
                    if abs(stored_wait - due_at) > 0.5:
                        order_lock = self._order_lock(oid)
                        if order_lock.acquire(blocking=False):
                            try:
                                fresh = self.store.get(oid)
                                if fresh is not None and fresh.get("status") == "queued":
                                    fresh["wait_until"] = due_at
                                    if not str(fresh.get("status_note") or "").startswith("⏳"):
                                        fresh["status_note"] = "⏳ Chờ cooldown API"
                                    self.store.replace(fresh)
                            finally:
                                order_lock.release()
                    continue
                keys = self._order_target_keys(order)
                if any(int(self._active_targets.get(key, 0)) > 0 for key in keys):
                    continue
                if oid in self._active_orders:
                    continue
                order_lock = self._order_lock(oid)
                if not order_lock.acquire(blocking=False):
                    continue
                try:
                    claimed = self.store.claim_order(oid)
                    if claimed is None:
                        continue
                    self._active_orders.add(oid)
                    self._reserved_keys[oid] = keys
                    for key in keys:
                        self._active_targets[key] = int(self._active_targets.get(key, 0)) + 1
                    return claimed
                finally:
                    order_lock.release()
            return None

    def _defer_order(self, order: dict, ready_at: float, note: str = "") -> None:
        """Xếp đơn lại vào hàng đợi tới mốc hết cooldown để chạy đơn khác trước."""
        saved = self.store.get(int(order["id"])) or order
        if saved.get("stop_requested") or self.store.is_stop_requested(int(saved["id"])):
            raise OrderStopped()
        saved["status"] = "queued"
        saved["wait_until"] = float(ready_at or 0.0)
        saved["current_item"] = ""
        saved["status_note"] = note or "⏳ Chờ cooldown API"
        self.store.replace(saved)

    def _process_order(self, order: dict) -> str:
        order_id = int(order["id"])
        with self._order_lock(order_id):
            try:
                return self._process_order_locked(order)
            finally:
                self._release_target_reservation(order)

    def _process_order_locked(self, order: dict) -> str:
        clients = self._ensure_clients()
        order_id = int(order["id"])
        order = self.store.get(order_id) or order
        order["status"] = "running"
        if not order.get("started_at"):
            order["started_at"] = _now()
        order["status_note"] = "Đang chuẩn bị"
        self.store.replace(order)
        self._resolve_items(order, clients)
        if order.get("stop_requested") or self.store.is_stop_requested(order_id):
            raise OrderStopped()
        order = self.store.get(order_id) or order
        ready_at = self._order_ready_at(order)
        now = _now()
        wait_until = float(order.get("wait_until") or 0.0)
        due_at = max(ready_at, wait_until)
        if due_at > now:
            note = order.get("status_note") or ""
            if not str(note).startswith("⏳"):
                note = "⏳ Chờ cooldown API" if ready_at > now else "⏳ Chờ hẹn giờ"
            self._defer_order(order, due_at, note)
            return "deferred"
        self._maybe_run_due_checks()
        order = self.store.get(order_id) or order
        if order.get("mode") == "continuous":
            return self._run_continuous(order, clients)
        return self._run_direct(order, clients)

    def _first_client(self, clients: dict):
        for pid in self.provider_ids:
            if pid in clients:
                return clients[pid]
        return None

    def _resolve_items(self, order: dict, clients: dict) -> None:
        client = self._first_client(clients)
        session = client.session() if client is not None else None
        changed = False
        for item in order.get("items") or []:
            if item.get("kind") and item.get("target"):
                continue
            raw = str(item.get("raw") or "").strip()
            try:
                if raw.lower().startswith(("www.", "vt.tiktok.com", "vm.tiktok.com")):
                    raw = "https://" + raw.lstrip("/")
                mode, resolved, target = tab.classify_target(raw, session=session)
                if mode == "account":
                    user = tab.normalize_follow_user(target)
                    item["kind"] = "account"
                    item["service"] = "1"
                    item["target"] = user
                    item["label"] = f"@{user}"
                    if self.store.is_blocked(user):
                        item["status"] = "error"
                        item["active"] = False
                        item["last_error"] = "Username đang bị admin chặn"
                else:
                    if not target:
                        raise ValueError("Không nhận diện được video TikTok")
                    item["kind"] = "video"
                    item["service"] = "3"
                    item["target"] = target
                    item["label"] = target
            except Exception as exc:
                item["status"] = "error"
                item["active"] = False
                item["last_error"] = str(exc)
                item["label"] = item.get("raw") or "?"
            changed = True
        if changed:
            self.store.replace(order)

    def _get_client(self, pid: str, clients: dict):
        cli = clients.get(pid)
        if cli is None:
            cli = self._ensure_clients().get(pid)
        if cli is None:
            raise EngineError(f"Provider {pid} chưa sẵn sàng")
        return cli

    def _provider_state(self, item: dict, pid: str) -> dict:
        providers = item.setdefault("providers", {})
        state = providers.get(pid)
        if not isinstance(state, dict):
            state = {"delivered": 0, "ok": 0, "disabled": False, "error": "", "ready_at": 0.0}
            providers[pid] = state
        state.setdefault("delivered", 0)
        state.setdefault("ok", 0)
        state.setdefault("disabled", False)
        state.setdefault("error", "")
        state.setdefault("ready_at", 0.0)
        return state

    def _cooldown_key(self, pid: str, service: str, target: str) -> str:
        return f"{pid}:{service}:{target}"

    # ----- quota theo từng acc được buff (kể cả vòng treo tự sinh) -----

    def _quota_now(self) -> float:
        clock = self._quota_clock
        try:
            return float(clock()) if callable(clock) else _now()
        except Exception:
            return _now()

    def _quota_params(self) -> tuple[int, int, str]:
        try:
            base = int(self.config.get("daily_order_limit", 10) or 10)
        except (TypeError, ValueError):
            base = 10
        try:
            bonus = int(self.config.get("referral_bonus_orders", 5) or 0)
        except (TypeError, ValueError):
            bonus = 5
        mode = "once" if str(self.config.get("referral_bonus_mode") or "daily").lower() == "once" else "daily"
        return max(0, base), max(0, bonus), mode

    def _round_had_success(self, order_id: int, round_no: int) -> bool:
        fresh = self.store.get(int(order_id))
        if fresh is None:
            return False
        for it in fresh.get("items") or []:
            for rnd in it.get("rounds") or []:
                try:
                    if int(rnd.get("round") or 0) != int(round_no):
                        continue
                except (TypeError, ValueError):
                    continue
                if int(rnd.get("api_delivered") or 0) > 0:
                    return True
                for st in (rnd.get("providers") or {}).values():
                    if isinstance(st, dict) and st.get("status") == "ok":
                        return True
        return False

    def _mark_round_quota(self, order: dict, item: dict, round_no: int, charged: bool, exempt: bool = False) -> None:
        try:
            # Đánh dấu ngay trên object của caller trước: caller sẽ replace(order)
            # lại sau khi vòng chạy xong, nên object sống phải mang cờ đúng.
            for rnd in (item.get("rounds") or []) if isinstance(item, dict) else []:
                try:
                    if int(rnd.get("round") or 0) == int(round_no):
                        rnd["quota_charged"] = bool(charged)
                        if exempt:
                            rnd["quota_exempt"] = True
                except (TypeError, ValueError):
                    continue
            order_id = int(order.get("id") or 0)
            item_idx = None
            for idx, cand in enumerate(order.get("items") or []):
                if cand is item:
                    item_idx = idx
                    break
            fresh = self.store.get(order_id)
            if fresh is None or item_idx is None:
                return
            items = fresh.get("items") or []
            if item_idx >= len(items):
                return
            for rnd in items[item_idx].get("rounds") or []:
                try:
                    if int(rnd.get("round") or 0) == int(round_no):
                        rnd["quota_charged"] = bool(charged)
                        if exempt:
                            rnd["quota_exempt"] = True
                except (TypeError, ValueError):
                    continue
            self.store.replace(fresh)
        except Exception:
            pass

    def _finalize_round_with_count(self, rnd: dict, count: int, when: float, error: str = "") -> None:
        rnd["after_final"] = int(count)
        rnd["after_final_at"] = when
        before = rnd.get("before")
        if isinstance(before, int):
            rnd["gain"] = int(count) - before
        else:
            rnd["gain"] = None
        rnd["finalized"] = True
        rnd["final_check_tries"] = int(rnd.get("final_check_tries") or 0)
        if error:
            rnd["follow_error"] = error
        else:
            rnd["follow_error"] = ""

    def _run_due_checks(self) -> None:
        """Re-read final follower count for rounds whose API cooldown has elapsed."""
        if self._shutdown.is_set():
            return
        with self._due_lock:
            self._run_due_checks_unlocked()

    def _maybe_run_due_checks(self) -> None:
        """Chạy kiểm tra chốt follow nếu không worker khác đang làm (không chặn luồng)."""
        if self._shutdown.is_set():
            return
        if not self._due_lock.acquire(blocking=False):
            return
        try:
            self._run_due_checks_unlocked()
        finally:
            self._due_lock.release()

    def _run_due_checks_unlocked(self) -> None:
        if self._shutdown.is_set():
            return
        now = _now()
        snapshots = self.store.list_orders()
        checks_done = 0
        for snapshot in snapshots:
            try:
                oid = int(snapshot.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if oid <= 0:
                continue
            order_lock = self._order_lock(oid)
            if not order_lock.acquire(blocking=False):
                continue
            try:
                order = self.store.get(oid)
                if order is None or order.get("status") == "running":
                    # A running order handles its own rounds before sending again.
                    continue
                for item_idx, item in enumerate(order.get("items") or []):
                    if not isinstance(item, dict):
                        continue
                    if item.get("kind") != "account" or item.get("service") != "1":
                        continue
                    for rnd in item.get("rounds") or []:
                        if not isinstance(rnd, dict) or rnd.get("finalized"):
                            continue
                        due = float(rnd.get("final_due") or 0.0)
                        if due <= 0 or due > now:
                            continue
                        if checks_done >= 20:
                            return
                        checks_done += 1
                        username = str(item.get("target") or "")
                        try:
                            count = int(self.reader.read(username))
                            if count < 0:
                                raise tab.FollowerReadError(f"followerCount âm: {count}")
                        except Exception as exc:
                            tries = int(rnd.get("final_check_tries") or 0) + 1
                            rnd["final_check_tries"] = tries
                            rnd["follow_error"] = str(exc)
                            if tries >= FINAL_CHECK_RETRIES:
                                immediate = rnd.get("after_immediate")
                                before = rnd.get("before")
                                rnd["after_final"] = immediate if isinstance(immediate, int) else None
                                if isinstance(before, int) and isinstance(immediate, int):
                                    rnd["gain"] = immediate - before
                                rnd["finalized"] = True
                                rnd["after_final_at"] = _now()
                            else:
                                rnd["final_due"] = _now() + FINAL_CHECK_RETRY_DELAY
                        else:
                            self._finalize_round_with_count(rnd, count, _now())
                        recalc_order(order)
                        self.store.replace(order)
                        if rnd.get("finalized"):
                            self._notify_round_finalized(oid, item_idx, int(rnd.get("round") or 0))
            finally:
                order_lock.release()

    def _final_due_for_providers(self, round_rec: dict) -> float:
        due = 0.0
        now = _now()
        for state in round_rec.get("providers", {}).values():
            if state.get("status") == "ok":
                due = max(due, float(state.get("ready_at") or 0.0))
        if due <= now:
            due = now + max(1.0, self.default_cooldown)
        return due

    def _run_item_round(
        self,
        order: dict,
        item: dict,
        round_no: int,
        clients: dict,
    ) -> dict:
        """Quota theo acc được buff: giữ chỗ 1 lượt trước khi gửi API, chỉ giữ
        lại khi vòng này gửi thành công ít nhất 1 provider; gửi thất bại/vẫn
        cooldown/bị chặn/dừng trước khi gửi được thì hoàn lượt đã giữ. Đơn cũ
        đã trừ trước ở lúc tạo (quota_charged, vòng 1) và admin không trừ."""
        user_id = int(order.get("user_id") or 0)
        exempt = user_id in self.quota_admin_ids
        prepaid = bool(order.get("quota_charged")) and int(round_no) == 1
        reserved = False
        quota_source = "daily"
        quota_date = ""
        if not exempt and not prepaid:
            base, bonus, mode = self._quota_params()
            ok, st = self.store.consume_quota(
                user_id, 1, now=self._quota_now(),
                base_limit=base, bonus_orders=bonus, bonus_mode=mode,
            )
            if not ok:
                return {
                    "success_any": False, "waiting_any": False,
                    "all_disabled": False, "stopped": False,
                    "quota_exhausted": True,
                }
            reserved = True
            quota_source = str(st.get("source") or "daily")
            quota_date = str(st.get("date") or "")

        def _refund_reserved() -> None:
            try:
                self.store.refund_quota(
                    user_id, 1, when=self._quota_now(),
                    source=quota_source, date_key=quota_date or None,
                )
            except Exception:
                pass

        try:
            result = self._run_item_round_inner(order, item, round_no, clients)
        except BaseException:
            if reserved:
                if self._round_had_success(int(order["id"]), round_no):
                    self._mark_round_quota(order, item, round_no, True)
                else:
                    _refund_reserved()
                    self._mark_round_quota(order, item, round_no, False)
            raise
        if reserved:
            if result.get("success_any"):
                self._mark_round_quota(order, item, round_no, True)
            else:
                _refund_reserved()
                self._mark_round_quota(order, item, round_no, False)
        elif prepaid or exempt:
            self._mark_round_quota(order, item, round_no, True, exempt=exempt)
        return result

    def _run_item_round_inner(
        self,
        order: dict,
        item: dict,
        round_no: int,
        clients: dict,
    ) -> dict:
        order_id = int(order["id"])
        service = str(item.get("service") or "")
        target = str(item.get("target") or "")
        if not service or not target:
            item["status"] = "error"
            item["active"] = False
            item["last_error"] = item.get("last_error") or "Không nhận diện được mục"
            return {"success_any": False, "all_disabled": True, "stopped": False}
        if service == "1" and self.store.is_blocked(target):
            item["status"] = "error"
            item["active"] = False
            item["last_error"] = "Username đang bị admin chặn"
            item["label"] = f"@{target}"
            return {"success_any": False, "all_disabled": True, "stopped": False, "blocked": True}

        provider_map = {pid: self._provider_state(item, pid) for pid in self.provider_ids}
        enabled = [pid for pid in self.provider_ids if not provider_map[pid].get("disabled")]
        if not enabled:
            item["active"] = False
            item["status"] = "error"
            item["last_error"] = "Tất cả provider đã lỗi ở mục này"
            return {"success_any": False, "all_disabled": True, "stopped": False}

        # Read follower BEFORE sending. If a previous round is still waiting for
        # its final re-read, this fresh reading is also its final value.
        before = None
        before_error = ""
        finalized_prev: list[int] = []
        if service == "1":
            try:
                before = int(self.reader.read(target))
                if before < 0:
                    raise tab.FollowerReadError(f"followerCount âm: {before}")
            except Exception as exc:
                before = None
                before_error = str(exc)
            if before is not None:
                for old in item.get("rounds") or []:
                    if not old.get("finalized"):
                        self._finalize_round_with_count(old, before, _now())
                        try:
                            finalized_prev.append(int(old.get("round") or 0))
                        except (TypeError, ValueError):
                            pass

        round_rec = {
            "round": int(round_no),
            "started_at": _now(),
            "finished_at": 0.0,
            "status": "running",
            "before": before,
            "before_at": _now() if before is not None else 0.0,
            "after_immediate": None,
            "after_immediate_at": 0.0,
            "after_final": None,
            "after_final_at": 0.0,
            "gain": None,
            "finalized": False,
            "final_due": 0.0,
            "final_check_tries": 0,
            "api_delivered": 0,
            "providers": {},
            "follow_error": before_error,
            "quota_charged": False,
        }
        item["rounds"].append(round_rec)
        order["current_item"] = str(item.get("label") or target)
        order["status_note"] = f"Đang buff {order['current_item']}"
        recalc_order(order)
        self.store.replace(order)

        stopped = False
        success_any = False
        waiting_any = False
        for pid in enabled:
            self._check_stop(order_id)
            if self.store.is_stop_requested(order_id):
                stopped = True
                break
            cli = self._get_client(pid, clients)
            key = self._cooldown_key(pid, service, target)
            st = provider_map[pid]
            already_ready = max(float(st.get("ready_at") or 0.0), self.store.get_cooldown(key))
            if already_ready > _now():
                # Provider này đang cooldown: bỏ qua provider này trong vòng này,
                # KHÔNG giữ luồng chờ — đơn sẽ xếp lại hàng đợi hoặc chạy provider khác.
                waiting_any = True
                st["ready_at"] = already_ready
                if not st.get("error"):
                    st["error"] = f"Cooldown tới {already_ready:.0f}"
                round_rec["providers"][pid] = {
                    "status": "waiting",
                    "delivered": 0,
                    "ready_at": already_ready,
                    "error": "",
                }
                recalc_order(order)
                self.store.replace(order)
                continue
            attempts = 0
            while True:
                self._check_stop(order_id)
                attempts += 1
                try:
                    info = cli.lookup(str(item.get("raw") or target), service)
                    label = ""
                    if service == "1":
                        username = str(info.get("username") or target)
                        label = f"@{username}"
                    else:
                        label = str(info.get("aweme_id") or target)
                    if label:
                        item["label"] = label
                    response = cli.send(service, info, amount=self.amount)
                    delivered = tab.amount_from(response)
                    next_at = tab.as_epoch(response.get("next_at"))
                    ready_at = next_at if next_at and next_at > _now() else (_now() + self.default_cooldown)
                    st["delivered"] = int(st.get("delivered") or 0) + int(delivered)
                    st["ok"] = int(st.get("ok") or 0) + 1
                    st["disabled"] = False
                    st["error"] = ""
                    st["ready_at"] = ready_at
                    self.store.set_cooldown(key, ready_at)
                    round_rec["providers"][pid] = {
                        "status": "ok",
                        "delivered": int(delivered),
                        "ready_at": ready_at,
                        "error": "",
                    }
                    round_rec["api_delivered"] = int(round_rec.get("api_delivered") or 0) + int(delivered)
                    success_any = True
                    recalc_order(order)
                    self.store.replace(order)
                    break
                except tab.ApiError as exc:
                    if exc.cooldown:
                        # API báo cooldown ngay: ghi mốc chờ rồi chuyển đơn khác,
                        # không giữ luồng chờ trong vòng này.
                        wake = exc.wake_at() or (_now() + self.default_cooldown)
                        self.store.set_cooldown(key, wake)
                        st["ready_at"] = wake
                        st["error"] = str(exc)
                        waiting_any = True
                        round_rec["providers"][pid] = {
                            "status": "waiting",
                            "delivered": 0,
                            "ready_at": wake,
                            "error": str(exc),
                        }
                        recalc_order(order)
                        self.store.replace(order)
                        break
                    permanent = exc.not_found or exc.unknown_tool or exc.daily
                    st["error"] = str(exc)
                    if permanent:
                        st["disabled"] = True
                    round_rec["providers"][pid] = {
                        "status": "error",
                        "delivered": 0,
                        "ready_at": 0.0,
                        "error": str(exc),
                    }
                    item["last_error"] = str(exc)
                    break
                except (tab.SolverFatal, tab.SolverNotConfigured) as exc:
                    st["error"] = str(exc)
                    round_rec["providers"][pid] = {
                        "status": "error",
                        "delivered": 0,
                        "ready_at": 0.0,
                        "error": str(exc),
                    }
                    round_rec["status"] = "error"
                    round_rec["finished_at"] = _now()
                    item["last_error"] = str(exc)
                    recalc_order(order)
                    self.store.replace(order)
                    raise EngineError(str(exc)) from exc
                except Exception as exc:
                    if self._shutdown.is_set():
                        raise EngineShutdown() from exc
                    st["error"] = str(exc)
                    round_rec["providers"][pid] = {
                        "status": "error",
                        "delivered": 0,
                        "ready_at": 0.0,
                        "error": str(exc),
                    }
                    item["last_error"] = str(exc)
                    break

        if service == "1" and success_any and not stopped:
            try:
                # "Khi API báo xong" -> đọc ngay follower sau.
                after_now = int(self.reader.read(target))
                if after_now < 0:
                    raise tab.FollowerReadError(f"followerCount âm: {after_now}")
                round_rec["after_immediate"] = after_now
                round_rec["after_immediate_at"] = _now()
                if isinstance(before, int):
                    round_rec["gain"] = after_now - before
                round_rec["follow_error"] = before_error
            except Exception as exc:
                round_rec["follow_error"] = str(exc) or before_error
        elif service == "1" and before_error:
            round_rec["follow_error"] = before_error

        round_rec["finished_at"] = _now()
        round_rec["status"] = "ok" if success_any else ("waiting" if waiting_any else "error")
        if service == "1" and success_any:
            round_rec["final_due"] = self._final_due_for_providers(round_rec)
            if not round_rec.get("finalized"):
                pass
        else:
            round_rec["finalized"] = True

        item_active_providers = []
        for pid in self.provider_ids:
            st = provider_map[pid]
            if not st.get("disabled"):
                item_active_providers.append(pid)
        if not item_active_providers:
            item["active"] = False
            item["status"] = "error"
        elif waiting_any and not success_any:
            # Chưa gửi được provider nào vì cooldown: giữ mục ở pending/active
            # để đơn xếp lại hàng đợi và chạy tiếp khi hết chờ.
            item["status"] = "active" if order.get("mode") == "continuous" else "pending"
        elif order.get("mode") == "direct":
            item["status"] = "done" if success_any else "error"
        elif success_any:
            item["status"] = "active"
        else:
            item["status"] = "error" if not item_active_providers else "active"

        order["wait_until"] = 0.0
        order["status_note"] = ""
        recalc_order(order)
        self.store.replace(order)
        return {
            "success_any": success_any,
            "waiting_any": waiting_any,
            "all_disabled": not bool(item_active_providers),
            "stopped": stopped,
            "finalized_prev": finalized_prev,
        }

    def _run_direct(self, order: dict, clients: dict) -> str:
        order_id = int(order["id"])
        pending = [idx for idx, it in enumerate(order.get("items") or []) if it.get("status") == "pending"]
        errors = 0
        for idx in pending:
            if self.store.is_stop_requested(order_id):
                raise OrderStopped()
            order = self.store.get(order_id) or order
            item = order["items"][idx]
            if not item.get("active", True):
                errors += 1
                continue
            self._maybe_run_due_checks()
            order = self.store.get(order_id) or order
            item = order["items"][idx]
            result = self._run_item_round(order, item, 1, clients)
            if result.get("quota_exhausted"):
                fresh = self.store.get(order_id) or order
                self._defer_order(
                    fresh, next_quota_reset_at(self._quota_now()),
                    "⏳ Hết quota hôm nay — chờ ngày mới",
                )
                return "deferred"
            recalc_order(order)
            self.store.replace(order)
            self._notify_account_round(order_id, idx, 1)
            for prev_no in result.get("finalized_prev") or []:
                self._notify_round_finalized(order_id, idx, int(prev_no))
            if result.get("stopped") or self.store.is_stop_requested(order_id):
                raise OrderStopped()
            if result.get("waiting_any") and not result.get("success_any"):
                # Chưa gửi được vì cooldown: xếp đơn lại hàng đợi, chạy đơn khác trước.
                fresh = self.store.get(order_id) or order
                ready_at = self._order_ready_at(fresh)
                now = _now()
                if ready_at > now:
                    self._defer_order(fresh, ready_at, "⏳ Chờ cooldown API")
                else:
                    self._defer_order(fresh, now + max(1.0, self.default_cooldown), "⏳ Chờ thử lại API")
                return "deferred"
            if not result.get("success_any"):
                errors += 1
        order = self.store.get(order_id) or order
        if self.store.is_stop_requested(order_id):
            raise OrderStopped()
        any_done = any(it.get("status") == "done" for it in order.get("items") or [])
        failed_items = sum(1 for it in order.get("items") or [] if it.get("status") == "error")
        if not any_done and failed_items:
            self._finish_order(order, "error", f"Không buff được mục nào ({failed_items} lỗi)", error=order.get("error") or "Tất cả mục đều lỗi")
        else:
            note = "Hoàn tất"
            if failed_items:
                note = f"Hoàn tất (có {failed_items} mục lỗi)"
            self._finish_order(order, "done", note)
        return "done"

    def _run_continuous(self, order: dict, clients: dict) -> str:
        """Chạy đúng MỘT vòng treo rồi chốt đơn này và tự tạo đơn treo mới cùng acc.

        Đơn mới nhận số thứ tự = đơn lớn nhất + 1, giữ cooldown API trong
        ``wait_until``; vòng kế tiếp trừ 1 quota khi buff xong acc đó. Đơn cũ chuyển ``done``; đơn mới
        vào hàng đợi nên worker rảnh chạy các account khác song song, hết
        cooldown mới nhặt đơn mới chạy vòng kế tiếp.
        """
        order_id = int(order["id"])
        self._check_stop(order_id)
        order = self.store.get(order_id) or order
        active_items = [it for it in order.get("items") or [] if it.get("active", True)]
        if not active_items:
            self._finish_order(order, "error", "Không còn mục nào có thể buff", error=order.get("error") or "Tất cả mục đều lỗi")
            return "done"
        max_round = 0
        for existing_item in order.get("items") or []:
            for existing_round in existing_item.get("rounds") or []:
                try:
                    max_round = max(max_round, int(existing_round.get("round") or 0))
                except (TypeError, ValueError):
                    continue
        try:
            stored_round = int(order.get("chain_round") or 0)
        except (TypeError, ValueError):
            stored_round = 0
        round_no = stored_round if stored_round > 0 else max_round + 1
        success_any_round = False
        for idx, item in enumerate(order.get("items") or []):
            if not item.get("active", True):
                continue
            self._check_stop(order_id)
            self._maybe_run_due_checks()
            order = self.store.get(order_id) or order
            item = order["items"][idx]
            if not item.get("active", True):
                continue
            result = self._run_item_round(order, item, round_no, clients)
            if result.get("quota_exhausted"):
                # Hết quota: ngắt hẳn chuỗi treo của user này (không sinh đơn
                # kế tiếp, không chờ qua đêm chạy tiếp kiểu từ thiện).
                fresh = self.store.get(order_id) or order
                self._finish_order(
                    fresh, "stopped", "⛔ Hết quota hôm nay — đã ngắt treo"
                )
                return "done"
            if result.get("success_any"):
                success_any_round = True
            recalc_order(order)
            self.store.replace(order)
            self._notify_account_round(order_id, idx, round_no)
            for prev_no in result.get("finalized_prev") or []:
                self._notify_round_finalized(order_id, idx, int(prev_no))
            if result.get("stopped") or self.store.is_stop_requested(order_id):
                raise OrderStopped()
        order = self.store.get(order_id) or order
        if self.store.is_stop_requested(order_id):
            raise OrderStopped()
        active_items = [it for it in order.get("items") or [] if it.get("active", True)]
        if not active_items:
            self._finish_order(order, "error", "Không còn mục nào có thể buff", error=order.get("error") or "Tất cả mục đều lỗi")
            return "done"
        next_ready = self._order_ready_at(order)
        now = _now()
        provider_ready_now = False
        for item in active_items:
            for timer in item_provider_timers(item, self.store, self.provider_ids, now):
                err = str(timer.get("error") or "").strip()
                if not timer.get("disabled") and float(timer.get("remaining") or 0.0) <= 0.0 and (
                    not err or err.startswith("Cooldown tới")
                ):
                    provider_ready_now = True
                    break
            if provider_ready_now:
                break
        if next_ready > now:
            ready_at = next_ready
            note = f"⏳ Chờ cooldown cho vòng treo {round_no + 1}"
        elif success_any_round and provider_ready_now:
            # Provider còn lại đã hết cooldown trong lúc vòng này chạy: cho vòng kế tiếp
            # chạy ngay thay vì ngủ chờ đủ default_cooldown.
            ready_at = now
            note = f"Tiếp tục provider còn lại cho vòng treo {round_no + 1}"
        else:
            ready_at = now + max(1.0, self.default_cooldown)
            note = f"⏳ Chờ thử lại vòng treo {round_no + 1}"
        finished, followup = self.store.complete_continuous_order(
            order_id, ready_at, note, next_round=round_no + 1
        )
        if finished is None or followup is None:
            fresh = self.store.get(order_id) or order
            if self.store.is_stop_requested(order_id):
                raise OrderStopped()
            self._finish_order(
                fresh,
                "error",
                "Không tạo được đơn treo kế tiếp",
                error=order.get("error") or "Không còn mục nào có thể buff",
            )
            return "done"
        if self._on_order_done is not None:
            try:
                self._on_order_done(copy.deepcopy(finished))
            except Exception:
                traceback.print_exc()
        return "deferred"
