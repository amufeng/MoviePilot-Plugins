# -*- coding: utf-8 -*-
"""Shared module-level helpers for the RaccoonLinkClean plugin package.

Split out of __init__.py (v0.9.69) so the subsystem mixins
(ui_mixin / sweep_mixin / adult_linkage_mixin / music_mixin) and the
plugin core can all import the same constants, the state
serializer and the logger without circular imports. Pure code
motion — no behavior lives here beyond what these helpers always
did.
"""
import contextlib
import hashlib
import json
import threading
from functools import wraps

from app.sdk.logging import logger  # noqa: F401  (re-exported)

MEDIA_EXTS = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".iso", ".rmvb", ".flv", ".webm"}

# 成人侧视频口径 = 通用媒体口径 + .mpeg/.mpg（原 adult.py:26-30，
# 刮削清除时搬来此处；只供成人联动删除侧与 ui_mixin._dir_has_video
# 判定目录里有没有视频，本身不是刮削逻辑）。
ADULT_VIDEO_EXTS = frozenset(MEDIA_EXTS | {".mpeg", ".mpg"})


def register_fingerprint(entry, st):
    """Backfill a ledger entry's size/mtime fingerprint from a stat
    result, filling ONLY what is missing. Missing means the key is
    absent or its value is None; ``fp_size == 0`` and
    ``fp_mtime == 0`` are legal values (an empty file / epoch
    mtime) and are never treated as missing or overwritten.
    An existing fingerprint is never overwritten: overwriting
    would wash away the evidence that the file was replaced by a
    new generation, and the delete gate could no longer tell an
    inode reuse apart. Returns True when anything was filled.

    Backfill-only: a site that registers a genuinely NEW path
    (a new observation, e.g. _register_tree_links rewriting an
    entry whose paths changed) must NOT route through here — it
    writes a fresh fingerprint from the new stat instead."""
    changed = False
    if entry.get("fp_size") is None:
        entry["fp_size"] = st.st_size
        changed = True
    if entry.get("fp_mtime") is None:
        entry["fp_mtime"] = int(st.st_mtime)
        changed = True
    return changed


class _GateFailedType:
    """Falsy sentinel for the second failure path of the delete
    executors (UNIFY-DESIGN §(c) failure table): the delete gate
    failed, i.e. the facts changed, so the item must NOT be
    retried. It is falsy on purpose — ``bool(DELETE_GATE_FAILED)
    is False`` — so existing ``assertFalse`` / ``bool(success)``
    call sites (approval batch counting, direct executor calls)
    keep treating it as "not executed", while
    ``_run_due_pendings`` can tell it apart from a transient
    failure (plain ``False``, retry in 5 minutes) by identity."""

    __slots__ = ()

    def __bool__(self):
        return False

    def __repr__(self):
        return "DELETE_GATE_FAILED"


DELETE_GATE_FAILED = _GateFailedType()


def _serialized_state(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            return method(self, *args, **kwargs)
        with lock:
            return method(self, *args, **kwargs)
    return wrapper


@contextlib.contextmanager
def _state_guard(plugin):
    """Hold the state lock around ONE small in-place state write
    made from inside a long pass (review P0-1). The passes
    deliberately run without the state lock (重-1), but their
    single-assignment stamps and small bookkeeping blocks can
    still be made atomic cheaply this way; anything structural
    (whole-ledger rebuilds) stays lock-free and relies on the
    commit taking its digest from its own snapshot. No-op when
    the instance carries no lock (bare instances in tests)."""
    lock = getattr(plugin, "_state_lock", None)
    if lock is None:
        yield
        return
    with lock:
        yield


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
                # Lazy creation under a module guard (review
                # P0-1): the bare getattr/setattr pair was
                # check-then-act — two threads racing a first
                # pass could each build a lock and hold different
                # ones. init_plugin also pre-creates these locks;
                # this is the backstop for bare instances.
                with _PASS_LOCK_GUARD:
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


_PASS_LOCK_GUARD = threading.Lock()


def _state_digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _state_value_type_ok(value, default):
    if isinstance(default, (int, float)) and not isinstance(default, bool):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return type(value) is type(default)
