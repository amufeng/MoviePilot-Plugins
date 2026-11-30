# -*- coding: utf-8 -*-
"""Shared module-level helpers for the Raccoon plugin package.

Split out of __init__.py (v0.9.69) so the subsystem mixins
(ui_mixin / transfer_mixin / adult_mixin / music_mixin) and the
plugin core can all import the same constants, the state
serializer and the logger without circular imports. Pure code
motion — no behavior lives here beyond what these helpers always
did.
"""
import hashlib
import json
import threading
from functools import wraps
from pathlib import Path

from app.sdk.logging import logger  # noqa: F401  (re-exported)

# 缺简介重试阶梯（借鉴 AVHelper 的完整度分档）：JavDB 元数据先落地、
# javtxt 还没收录该番号时，按这个间隔回头补简介，五档走完仍没有
# 就不再重试。约 24 天总跨度，覆盖新片上架后 javtxt 的收录延迟。
PLOT_RETRY_DELAYS = (6 * 3600, 24 * 3600, 72 * 3600, 7 * 86400, 14 * 86400)
# A number no source indexes gets a local fallback record (title and
# actor parsed from the file name, nothing invented) so 飞牛 always
# has local data and never scrapes online behind our back. The
# fallback is re-checked against JavDB on this interval; a later
# real listing replaces it wholesale.
FALLBACK_RETRY_SECONDS = 30 * 86400
# Sentinel for _adult_apply_scrape's prefetched outcome (the organize
# gate resolves the scrape before linking and hands the outcome over,
# so the entry is never scraped twice nor left bare).
_PREFETCH_UNSET = object()
MEDIA_EXTS = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".iso", ".rmvb", ".flv", ".webm"}


def _is_media(path: str) -> bool:
    return Path(path).suffix.lower() in MEDIA_EXTS


def _serialized_state(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            return method(self, *args, **kwargs)
        with lock:
            return method(self, *args, **kwargs)
    return wrapper


def _pass_serialized(lock_attr):
    """Serialize one subsystem's long passes WITHOUT the global
    state lock (第三方审查 重-1): the scrape / organize / music
    passes hold sleeps, network calls and full tree walks, and
    holding the state lock across them starved delete detection
    and the other short jobs for minutes at a time. A dedicated
    per-subsystem pass lock keeps passes of the same subsystem
    from overlapping each other, while the state lock itself is
    only taken briefly inside the state commit. Non-blocking:
    when a pass is already running, the new round skips — the
    scheduler's cadence stamps make a later round retry."""
    def decorator(method):
        @wraps(method)
        def wrapper(self, *args, **kwargs):
            lock = getattr(self, lock_attr, None)
            if lock is None:
                lock = threading.RLock()
                try:
                    setattr(self, lock_attr, lock)
                except Exception:
                    return method(self, *args, **kwargs)
            if not lock.acquire(blocking=False):
                return None
            try:
                return method(self, *args, **kwargs)
            finally:
                lock.release()
        return wrapper
    return decorator


def _state_digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _state_value_type_ok(value, default):
    if isinstance(default, (int, float)) and not isinstance(default, bool):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return type(value) is type(default)
