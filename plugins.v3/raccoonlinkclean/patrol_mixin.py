# -*- coding: utf-8 -*-
"""Read-only patrol snapshot collection and classification.

The only write path in this module is the isolated patrol observation ledger;
no downloader or filesystem mutation is available here.
"""
import copy
import ntpath
import os
import re
import socket
import stat
import threading
import time
from collections.abc import Mapping
from urllib.parse import urlsplit

from .common import _state_digest, logger
from .downloaders import (FILES_BATCH_METHODS, FILES_ITEM_METHODS,
                          PRIORITY_FIELDS, TRACKERS_BATCH_METHODS,
                          TRACKERS_ITEM_METHODS, TRACKER_STATS_BATCH_METHODS,
                          TRACKER_STATS_ITEM_METHODS, WANTED_FIELDS,
                          find_method, query_torrents, tget, thash,
                          torrent_added_at, torrent_paused_flag,
                          torrent_progress)
from .patrol_engine import (classify_files, classify_tracker_health,
                            identify_cross_seeds, update_dead_site,
                            update_wait)


PATROL_STATE_KEY = "raccoonlinkclean_patrol_state_v1"
_PATROL_STATE_SCHEMA = 1
_PATROL_BUDGET_SECONDS = 300
_PATROL_RPC_BATCH = 100
_PATROL_ACTIVE_CACHE_SECONDS = 24 * 60 * 60
_PATROL_ACTIVE_STATES = {"seeding", "uploading", "stalledup", "queuedup",
                         "forcedup", "checkingup", "5", "6"}
_PAUSED_STATES = {"paused", "pausedup", "pauseddl", "stopped", "stoppedup",
                  "stoppeddl", "stop", "0"}
# States that prove the payload is complete even without a progress field.
_COMPLETE_STATES = _PATROL_ACTIVE_STATES | {
    "completed", "complete", "finished", "pausedup", "stoppedup"}
# States that prove the payload is still downloading.
_DOWNLOADING_STATES = {
    "downloading", "stalleddl", "queueddl", "forceddl", "metadl",
    "checkingdl", "allocating", "pauseddl", "stoppeddl", "3", "4"}
_TEMP_SUFFIXES = (".!qb", ".part")
_MIN_WAIT_SECONDS = 86400
_RPC_TIMEOUT = object()
_PATROL_LOCK_GUARD = threading.Lock()
_PATROL_INTERVAL_SECONDS = 15 * 60
# Bounded classification report: counts stay exact, the
# stored/returned item list is capped (production saw
# 7381 items persisted and deep-copied whole).
_PATROL_REPORT_ITEM_CAP = 1000


def _budgeted_call(method, args, deadline):
    """Run one blocking RPC without letting it exceed the round budget."""
    import threading

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False, None, True
    result = []

    def run():
        try:
            result.append((True, method(*args)))
        except BaseException as exc:
            result.append((False, exc))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(remaining)
    if worker.is_alive():
        return False, _RPC_TIMEOUT, True
    if not result:
        return False, RuntimeError("RPC returned no result"), False
    return result[0][0], result[0][1], False


def _items(value):
    if isinstance(value, tuple) and len(value) == 2 and not value[1]:
        value = value[0]
    if value is None or isinstance(value, (str, bytes)):
        return []
    if isinstance(value, Mapping):
        if any(key in value for key in (
                "name", "path", "filename", "fileName", "relative_path",
                "relativePath", "size", "length", "file_size", "wanted",
                "priority", "url", "announce", "trackerStats", "tracker_stats")):
            return [value]
        return list(value.values())
    try:
        return list(value)
    except TypeError:
        return []


def _value(item, *names, default=None):
    return tget(item, *names, default=default)


def _file_rows(raw, stats=None, kind=None):
    """Join file data and normalize downloader-specific wanted metadata."""
    files = _items(raw)
    stat_rows = _items(stats)
    if not files:
        return None
    result = []
    if stat_rows and len(stat_rows) != len(files):
        return None
    for index, entry in enumerate(files):
        name = _value(entry, "name", "path", "filename", "fileName",
                       "relative_path", "relativePath")
        size = _value(entry, "size", "length", "fileSize", "file_size")
        wanted = _value(entry, *WANTED_FIELDS)
        priority = _value(entry, *PRIORITY_FIELDS)
        progress = _value(entry, "progress", "percentDone", "percent_done",
                          "completion")
        if stat_rows:
            status = stat_rows[index]
            stat_wanted = _value(status, *WANTED_FIELDS)
            stat_priority = _value(status, *PRIORITY_FIELDS)
            if stat_wanted is not None:
                wanted = stat_wanted
                priority = None
            elif wanted is None and priority is None:
                priority = stat_priority
            if progress is None:
                progress = _value(status, "progress", "percentDone",
                                  "percent_done", "completion")
        if wanted is None and priority is not None and kind == "qB":
            if isinstance(priority, bool) or not isinstance(priority, (int, float)):
                return None
            wanted = priority > 0
        row = {"name": name, "size": size}
        if wanted is not None:
            row["wanted"] = wanted
        elif priority is not None and kind == "qB":
            row["priority"] = priority
        if isinstance(progress, (int, float)) and not isinstance(progress, bool):
            row["progress"] = progress
        result.append(row)
    return result


def _tracker_url(item):
    return _value(item, "url", "announce", "tracker", "host")


def _tracker_host(url):
    try:
        parsed = urlsplit(str(url or ""))
        return (parsed.hostname or "").strip(".").casefold()
    except (TypeError, ValueError):
        return ""


def _is_nxdomain_error(exc):
    """True only for a definitive NXDOMAIN-style resolver answer.

    Linux ``EAI_NONAME`` (-2, "Name or service not known") and Windows
    ``WSAHOST_NOT_FOUND`` (11001) mean the name does not exist.  Temporary
    failures (``EAI_AGAIN`` -3, timeouts, a NAS network outage) must stay
    unknown, or two patrols during an outage would promote a live site
    to dead_site.
    """
    errno_value = getattr(exc, "errno", None)
    if errno_value in (-2, 11001):
        return True
    message = str(exc).casefold()
    return any(marker in message for marker in (
        "name or service not known",
        "nodename nor servname",
        "no such host is known",
        "name does not resolve",
    ))


def _system_dns_lookup(host, deadline=None):
    """[] only for explicit NXDOMAIN; ``None`` for unknown/temporary.

    A non-empty address list means the name resolves.  The dead-site
    ledger treats ``None``/exceptions as unknown, never as failure.
    """
    try:
        if deadline is None:
            return socket.getaddrinfo(host, None)
        completed, result, timed_out = _budgeted_call(
            socket.getaddrinfo, (host, None), deadline)
        if timed_out:
            return None
        if not completed:
            if isinstance(result, socket.gaierror) and _is_nxdomain_error(result):
                return []
            return None
        return result
    except socket.gaierror as exc:
        return [] if _is_nxdomain_error(exc) else None
    except (TimeoutError, OSError):
        return None


def _torrent_state(torrent):
    return _value(torrent, "status", "state", default="")


def _state_text(torrent):
    value = _torrent_state(torrent)
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else ""
    # Enum-ish shapes ("TorrentStatus.STOPPED") and separators
    # ("paused_up", "paused-up") normalize to the bare state word.
    text = str(value).strip().casefold().rsplit(".", 1)[-1]
    return re.sub(r"[^a-z0-9]", "", text)


def _is_paused_torrent(torrent):
    """Boolean paused/stopped flags OR a paused status shape.

    Either signal protects the torrent (仙逆 must stay paused); an
    explicit false flag never overrides a paused status.
    """
    if torrent_paused_flag(torrent) is True:
        return True
    state = _state_text(torrent)
    return state in _PAUSED_STATES or state.startswith(("paused", "stopped"))


def _is_active_torrent(torrent):
    if _is_paused_torrent(torrent):
        return False
    return _state_text(torrent) in _PATROL_ACTIVE_STATES


def _is_downloading_state(torrent):
    return _state_text(torrent) in _DOWNLOADING_STATES


def _is_complete_state(torrent):
    return _state_text(torrent) in _COMPLETE_STATES


def _warn_once(counters, message):
    """Record an explicit capability/field warning (log + report)."""
    warnings = counters.setdefault("warnings", [])
    if message not in warnings:
        warnings.append(message)
        logger.warning("浣熊 巡逻 %s", message)


def _cache_signature(root, files):
    fields = []
    for entry in files or ():
        fields.append((str(entry.get("name") or ""), entry.get("size"),
                       entry.get("wanted"), entry.get("priority")))
    return (str(root or ""), tuple(fields))


def _content_path(torrent, root, files):
    explicit = _value(torrent, "content_path", "contentPath")
    if isinstance(explicit, (str, os.PathLike)) and str(explicit).strip():
        return str(explicit)
    names = [entry.get("name") for entry in files or ()]
    parts = []
    for name in names:
        if not isinstance(name, str) or not name or ntpath.isabs(name):
            return ""
        split = [part for part in name.replace("\\", "/").split("/")
                 if part and part != "."]
        # Only a leading Windows drive letter is unsafe; a colon inside a
        # filename (Mission: Impossible) is legal on POSIX.
        if not split or ".." in split or re.match(r"^[A-Za-z]:", name):
            return ""
        parts.append(split)
    if not root or not parts:
        return ""
    first = parts[0][0]
    if any(item[0] != first for item in parts):
        return ""
    return os.path.join(str(root), first)


def _filesystem_signature(root, files):
    """Capture wanted-file identities before reusing a cached normal result."""
    try:
        root = os.path.abspath(os.path.expanduser(str(root)))
        if os.path.normcase(root) != os.path.normcase(os.path.realpath(root)):
            return None
        root_info = os.lstat(root)
        if not stat.S_ISDIR(root_info.st_mode) or not os.access(root, os.R_OK | os.X_OK):
            return None
        signature = []
        for entry in files or ():
            wanted = entry.get("wanted")
            if wanted is None:
                priority = entry.get("priority")
                if isinstance(priority, bool) or not isinstance(priority, (int, float)):
                    return None
                wanted = priority > 0
            if not isinstance(wanted, bool):
                return None
            if not wanted:
                continue
            name, size = entry.get("name"), entry.get("size")
            if not isinstance(name, str) or not name or isinstance(size, bool) \
                    or not isinstance(size, int) or size < 0:
                return None
            if name.startswith(("/", "\\")) or ntpath.isabs(name) or "\x00" in name \
                    or re.match(r"^[A-Za-z]:", name):
                return None
            parts = name.replace("\\", "/").split("/")
            if any(part in ("", ".", "..") for part in parts):
                return None
            current = root
            info = None
            for index, part in enumerate(parts):
                current = os.path.join(current, part)
                if os.path.normcase(current) != os.path.normcase(os.path.realpath(current)):
                    return None
                info = os.lstat(current)
                if stat.S_ISLNK(info.st_mode):
                    return None
                if index < len(parts) - 1:
                    if not stat.S_ISDIR(info.st_mode) or not os.access(current, os.R_OK | os.X_OK):
                        return None
                elif not stat.S_ISREG(info.st_mode) or info.st_size != size \
                        or not os.access(current, os.R_OK):
                    return None
            signature.append((name, info.st_dev, info.st_ino, info.st_size,
                              getattr(info, "st_mtime_ns", int(info.st_mtime * 1e9))))
        return (root_info.st_dev, root_info.st_ino, tuple(signature))
    except (OSError, TypeError, ValueError):
        return None


def _disk_temp_files(root, files):
    """Wanted paths with a ``.!qB``/``.part`` sibling on disk (names only)."""
    found = []
    if not root:
        return found
    for entry in files or ():
        if not isinstance(entry, Mapping):
            continue
        wanted = entry.get("wanted")
        if wanted is None and isinstance(entry.get("priority"), (int, float)) \
                and not isinstance(entry.get("priority"), bool):
            wanted = entry["priority"] > 0
        if wanted is not True:
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name or "\x00" in name:
            continue
        if name.casefold().endswith(_TEMP_SUFFIXES):
            found.append(name)
            continue
        parts = [part for part in name.replace("\\", "/").split("/")
                 if part and part != "."]
        if not parts or ".." in parts or re.match(r"^[A-Za-z]:", name) \
                or name.startswith(("/", "\\")):
            continue
        for suffix in (".!qB", ".part"):
            candidate = os.path.join(str(root), *parts[:-1],
                                     parts[-1] + suffix)
            try:
                os.lstat(candidate)
            except (OSError, TypeError, ValueError):
                continue
            found.append(name + suffix)
            break
    return found


def _base_report(now):
    return {"generated_at": now, "counts": {}, "waiting": 0,
            "items": [], "sources": {}, "budget_exhausted": False,
            "warnings": []}


class PatrolMixin:
    """Read-only patrol cycle; no task or file mutation methods are exposed."""

    @staticmethod
    def _empty_patrol_state():
        return {"schema_version": _PATROL_STATE_SCHEMA, "waits": {},
                "dead_sites": {}, "tracker_down_since": {}, "report": {},
                "source_unknown": {}}

    def _patrol_site_wait_seconds(self, row, category, default_seconds):
        if category != "unregistered":
            return default_seconds
        rules = str(getattr(self, "_patrol_site_rules", "") or "")
        if not rules:
            return default_seconds
        hosts = {_tracker_host(_tracker_url(item))
                 for item in row.get("trackers", [])}
        hosts.discard("")
        selected = default_seconds
        self._patrol_site_rule_errors = []
        for line_number, raw in enumerate(rules.splitlines(), 1):
            text = raw.strip()
            if not text or text.startswith("#"):
                continue
            match = re.match(r"^(.*?)(?:\s*=\s*(\d+))\s*$", text)
            if not match:
                if "=" in text:
                    self._patrol_site_rule_errors.append(line_number)
                continue
            expression, days_text = match.groups()
            try:
                pattern = re.compile(expression, re.IGNORECASE)
                days = int(days_text)
                if days > 365:
                    raise ValueError("days out of range")
            except (re.error, ValueError):
                self._patrol_site_rule_errors.append(line_number)
                continue
            if any(pattern.search(host) for host in hosts):
                # Zero wait is never allowed: a site rule may lengthen the
                # wait, but the floor is one day.
                selected = max(1, days) * 86400
                break
        return max(_MIN_WAIT_SECONDS, int(selected))

    def _patrol_state(self):
        if getattr(self, "_patrol_state_loaded", False):
            return copy.deepcopy(self._patrol_state_value)
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            return self._empty_patrol_state()
        with lock:
            try:
                raw = self.get_data(PATROL_STATE_KEY)
            except Exception as exc:
                self._patrol_state_conflict = True
                logger.error("浣熊 读取巡逻账本失败，暂停巡逻状态写入: %s",
                             type(exc).__name__)
                raw = None
                self._patrol_state_persisted_digest = _state_digest(None)
            else:
                self._patrol_state_persisted_digest = _state_digest(raw)
            if raw is None:
                value = self._empty_patrol_state()
            elif not isinstance(raw, dict) or raw.get("schema_version") != _PATROL_STATE_SCHEMA:
                self._patrol_state_conflict = True
                logger.error("浣熊 巡逻账本格式无效，暂停巡逻状态写入")
                value = self._empty_patrol_state()
            else:
                value = copy.deepcopy(raw)
                for key in ("waits", "dead_sites", "tracker_down_since", "report"):
                    if not isinstance(value.get(key), dict):
                        self._patrol_state_conflict = True
                        logger.error("浣熊 巡逻账本字段无效，暂停巡逻状态写入: %s", key)
                        value = self._empty_patrol_state()
                        break
            self._patrol_state_value = copy.deepcopy(value)
            self._patrol_state_loaded = True
            return copy.deepcopy(value)

    def _save_patrol_state(self, state):
        """Persist only the independent patrol ledger, including in dry-run.

        The dry-run exception is narrowly scoped to PATROL_STATE_KEY; main
        raccoonlinkclean_state_v2 remains behind StateStore's existing write gate.
        Deepcopy/digest/serialization run outside the shared state
        lock (saves serialize on a dedicated lock); the state lock
        is held only for the external-modification read and the
        in-memory pointer swap.
        """
        lock = getattr(self, "_state_lock", None)
        if (lock is None or getattr(self, "_state_conflict", False)
                or getattr(self, "_patrol_state_conflict", False)):
            return False
        snapshot = copy.deepcopy(state)
        snapshot["schema_version"] = _PATROL_STATE_SCHEMA
        snapshot_digest = _state_digest(snapshot)
        save_lock = getattr(self, "_patrol_state_save_lock", None)
        if save_lock is None:
            save_lock = threading.Lock()
            self._patrol_state_save_lock = save_lock
        with save_lock:
            if getattr(self, "_state_conflict", False) or getattr(
                    self, "_patrol_state_conflict", False):
                return False
            with lock:
                try:
                    current = self.get_data(PATROL_STATE_KEY)
                except Exception as exc:
                    self._patrol_state_conflict = True
                    logger.error("浣熊 校验巡逻账本失败，拒绝覆盖: %s",
                                 type(exc).__name__)
                    return False
            if _state_digest(current) != getattr(
                    self, "_patrol_state_persisted_digest", None):
                self._patrol_state_conflict = True
                logger.error("浣熊 检测到巡逻账本被外部修改，拒绝覆盖")
                return False
            try:
                self.save_data(PATROL_STATE_KEY, snapshot)
            except Exception as exc:
                logger.error("浣熊 保存巡逻账本失败: %s", type(exc).__name__)
                return False
            with lock:
                self._patrol_state_value = copy.deepcopy(snapshot)
                self._patrol_state_persisted_digest = snapshot_digest
                self._patrol_state_loaded = True
            return True

    @staticmethod
    def _item_prefetch(item_method, hashes, deadline, counters, label=""):
        """Single-torrent fallback when no batch method exists."""
        output = {}
        for start in range(0, len(hashes), 8):
            if time.monotonic() >= deadline:
                counters["budget_exhausted"] = True
                break
            batch = hashes[start:start + 8]
            pending = []
            for torrent_hash in batch:
                result = []
                def run_one(method=item_method, key=torrent_hash, box=result):
                    try:
                        box.append((True, method(key)))
                    except BaseException as exc:
                        box.append((False, exc))
                worker = threading.Thread(target=run_one, daemon=True)
                worker.start()
                pending.append((torrent_hash, worker, result))
            for torrent_hash, worker, result in pending:
                worker.join(max(0.0, deadline - time.monotonic()))
                if worker.is_alive():
                    counters["budget_exhausted"] = True
                    break
                if not result or not result[0][0]:
                    output[torrent_hash] = None
                    _warn_once(counters,
                               "%s单查接口调用失败，相关判定按未知保留"
                               % (label or "下载器"))
                else:
                    output[torrent_hash] = result[0][1]
            if counters["budget_exhausted"]:
                break
        return output

    @staticmethod
    def _batch_prefetch(instance, method_name, hashes, deadline, counters,
                        item_method_name=None, batch_method_names=None,
                        item_method_names=None, label=""):
        """Prefetch via a batch method, falling back to single lookups.

        ``method_name``/``item_method_name`` keep the historical call
        shape; the ``*_names`` tuples probe every plausible MP alias.
        When neither a batch nor a single method exists the gap is an
        explicit warning (log + report), never a silent unknown.
        """
        if not hashes:
            return {}, False
        batch_names = tuple(batch_method_names or ((method_name,) if method_name else ()))
        item_names = tuple(item_method_names or
                           ((item_method_name,) if item_method_name else ()))
        found_name, method = find_method(instance, batch_names)
        if method is None:
            _item_name, item_method = find_method(instance, item_names)
            if item_method is None:
                _warn_once(counters,
                           "%s接口缺失（批量 %s / 单查 %s 均不存在），"
                           "相关判定按未知保留" % (
                               label or "下载器",
                               "/".join(batch_names) or "-",
                               "/".join(item_names) or "-"))
                return {}, False
            return PatrolMixin._item_prefetch(
                item_method, hashes, deadline, counters,
                label=label), True
        method_name = found_name
        output = {}
        for start in range(0, len(hashes), _PATROL_RPC_BATCH):
            if time.monotonic() >= deadline:
                counters["budget_exhausted"] = True
                break
            batch = hashes[start:start + _PATROL_RPC_BATCH]
            completed, result, timed_out = _budgeted_call(
                method, (list(batch),), deadline)
            if timed_out:
                counters["budget_exhausted"] = True
                break
            if not completed:
                if isinstance(result, (AttributeError, NotImplementedError)):
                    # The probed batch name exists but is not implemented
                    # by this server shape; fall back to single lookups
                    # for the hashes not fetched yet.
                    _item_name, item_method = find_method(instance, item_names)
                    if item_method is not None:
                        _warn_once(counters,
                                   "%s批量接口 %s 未实现，已回退单查 %s" % (
                                       label or "下载器", method_name,
                                       _item_name))
                        remaining = [h for h in hashes if h not in output]
                        output.update(PatrolMixin._item_prefetch(
                            item_method, remaining, deadline, counters,
                            label=label))
                        return output, True
                counters["failures"] += 1
                counters["consecutive_failures"] += 1
                logger.warning("浣熊 巡逻批量预取 %s 失败: %s",
                               method_name, type(result).__name__)
                if counters["consecutive_failures"] >= 2:
                    counters["circuit_open"] = True
                    break
                continue
            try:
                if isinstance(result, tuple) and len(result) == 2:
                    if result[1]:
                        raise RuntimeError("batch RPC returned an error")
                    result = result[0]
                if isinstance(result, Mapping):
                    current = {key: result[key] for key in batch if key in result}
                    if len(current) != len(batch):
                        _warn_once(counters,
                                   "%s批量接口 %s 结果缺少部分种子，"
                                   "缺失部分按未知保留" % (
                                       label or "下载器", method_name))
                else:
                    values = list(result) if result is not None else []
                    if len(values) != len(batch):
                        raise ValueError("batch result count does not match request")
                    current = dict(zip(batch, values))
                output.update(current)
                counters["consecutive_failures"] = 0
            except Exception as exc:
                counters["failures"] += 1
                counters["consecutive_failures"] += 1
                logger.warning("浣熊 巡逻批量预取 %s 失败: %s", method_name,
                               type(exc).__name__)
                if counters["consecutive_failures"] >= 2:
                    counters["circuit_open"] = True
                    break
        return output, True

    def _patrol_get_files(self, kind, instance, torrent, deadline, counters,
                          prefetched=None, batch_used=False):
        hash_value = self._thash(torrent)
        raw = self._tget(torrent, "files")
        stats = self._tget(torrent, "fileStats", "file_stats")
        if callable(raw):
            raw = None
        if raw is None and batch_used:
            raw = (prefetched or {}).get(hash_value)
            if raw is None:
                counters["failures"] += 1
                return None
        elif raw is None:
            if time.monotonic() >= deadline:
                counters["budget_exhausted"] = True
                return None
            _getter_name, getter = find_method(instance, FILES_ITEM_METHODS)
            if getter is None:
                _warn_once(counters,
                           "%s文件清单接口缺失（%s 均不存在），"
                           "文件判定按未知保留" % (
                               kind, "/".join(FILES_ITEM_METHODS)))
                counters["failures"] += 1
                return None
            completed, raw, timed_out = _budgeted_call(
                getter, (hash_value,), deadline)
            if timed_out:
                counters["budget_exhausted"] = True
                return None
            if not completed:
                counters["failures"] += 1
                logger.warning("浣熊 巡逻读取%s文件清单失败: %s", kind,
                               type(raw).__name__)
                return None
        if isinstance(raw, tuple) and len(raw) == 2:
            if raw[1]:
                counters["failures"] += 1
                return None
            raw = raw[0]
        rows = _file_rows(raw, stats, kind=kind)
        if rows is None:
            counters["failures"] += 1
            return None
        expected_count = self._tget(torrent, "file_count", "fileCount", "files_count")
        if expected_count is not None:
            try:
                if int(expected_count) != len(rows):
                    counters["failures"] += 1
                    return None
            except (TypeError, ValueError, OverflowError):
                counters["failures"] += 1
                return None
        return rows

    def _patrol_get_trackers(self, kind, instance, torrent, deadline, counters,
                             prefetched=None, batch_used=False):
        trackers = self._tget(torrent, "trackerStats", "tracker_stats", "trackers")
        if callable(trackers):
            trackers = None
        if trackers is not None:
            return trackers
        if batch_used:
            result = (prefetched or {}).get(self._thash(torrent))
            if result is None:
                counters["failures"] += 1
            return result
        item_names = (TRACKERS_ITEM_METHODS if kind == "qB"
                      else TRACKER_STATS_ITEM_METHODS)
        _getter_name, getter = find_method(instance, item_names)
        if getter is None:
            _warn_once(counters,
                       "%s tracker 接口缺失（%s 均不存在），"
                       "tracker 判定按未知保留" % (kind, "/".join(item_names)))
            counters["failures"] += 1
            return None
        if time.monotonic() >= deadline:
            counters["budget_exhausted"] = True
            return None
        completed, result, timed_out = _budgeted_call(
            getter, (self._thash(torrent),), deadline)
        if timed_out:
            counters["budget_exhausted"] = True
            return None
        if completed:
            return result
        counters["failures"] += 1
        logger.warning("浣熊 巡逻读取 %s tracker 失败: %s", kind,
                       type(result).__name__)
        return None

    def _patrol_source_snapshot(self, kind, instance, now, deadline):
        counters = {"failures": 0, "consecutive_failures": 0,
                    "budget_exhausted": False, "circuit_open": False,
                    "warnings": []}
        field_missing = {"progress": 0, "added": 0, "wanted": 0,
                         "tracker_fields": 0}
        reader = getattr(self, "_query_torrents", None)
        if not callable(reader):
            reader = query_torrents
        completed, listing, timed_out = _budgeted_call(
            reader, (instance,), deadline)
        if timed_out:
            counters["budget_exhausted"] = True
            return [], counters
        if not completed or not isinstance(listing, tuple) or len(listing) != 2:
            counters["failures"] = 2
            counters["consecutive_failures"] = 2
            counters["circuit_open"] = True
            return [], counters
        ok, torrents = listing
        if not ok:
            counters["failures"] = 2
            counters["consecutive_failures"] = 2
            counters["circuit_open"] = True
            return [], counters
        if time.monotonic() > deadline:
            counters["budget_exhausted"] = True
            return [], counters

        file_hashes = [self._thash(torrent) for torrent in torrents
                       if self._tget(torrent, "files") is None
                       or callable(self._tget(torrent, "files"))]
        tracker_hashes = [self._thash(torrent) for torrent in torrents
                          if self._tget(torrent, "trackerStats", "tracker_stats",
                                        "trackers") is None]
        prefetched_files, files_batch_used = self._batch_prefetch(
            instance, "get_files_batch", file_hashes, deadline, counters,
            item_method_name="get_files",
            batch_method_names=FILES_BATCH_METHODS,
            item_method_names=FILES_ITEM_METHODS,
            label="%s 文件清单" % kind)
        if counters["budget_exhausted"]:
            return [], counters
        prefetched_trackers, trackers_batch_used = ({}, False)
        if not counters["circuit_open"]:
            prefetched_trackers, trackers_batch_used = self._batch_prefetch(
                instance, "get_trackers_batch" if kind == "qB" else "get_tracker_stats_batch",
                tracker_hashes, deadline, counters,
                item_method_name="get_trackers" if kind == "qB" else "get_tracker_stats",
                batch_method_names=(TRACKERS_BATCH_METHODS if kind == "qB"
                                    else TRACKER_STATS_BATCH_METHODS),
                item_method_names=(TRACKERS_ITEM_METHODS if kind == "qB"
                                   else TRACKER_STATS_ITEM_METHODS),
                label="%s tracker" % kind)
        if counters["budget_exhausted"]:
            return [], counters

        rows = []
        for torrent in torrents:
            if time.monotonic() >= deadline:
                counters["budget_exhausted"] = True
                break
            torrent_hash = self._thash(torrent)
            if not isinstance(torrent_hash, str) or not torrent_hash:
                counters["failures"] += 1
                counters["consecutive_failures"] += 1
                if counters["consecutive_failures"] >= 2:
                    counters["circuit_open"] = True
                    break
                continue
            files = self._patrol_get_files(
                kind, instance, torrent, deadline, counters,
                prefetched_files, files_batch_used or counters["circuit_open"])
            if counters["budget_exhausted"]:
                break
            if files is None:
                counters["consecutive_failures"] += 1
                if counters["consecutive_failures"] >= 2:
                    counters["circuit_open"] = True
            else:
                counters["consecutive_failures"] = 0
            trackers = self._patrol_get_trackers(
                kind, instance, torrent, deadline, counters,
                prefetched_trackers,
                trackers_batch_used or counters["circuit_open"])
            if counters["budget_exhausted"]:
                break
            if trackers is None:
                counters["consecutive_failures"] += 1
                if counters["consecutive_failures"] >= 2:
                    counters["circuit_open"] = True
            else:
                counters["consecutive_failures"] = 0
            added_at = torrent_added_at(torrent)
            tracker_verdict = classify_tracker_health(
                kind, trackers, added_at=added_at, now=now)
            tracker_items = _items(trackers)
            if tracker_items and not any(
                    _value(item, "msg", "message", "lastMessage",
                           "last_message", "status", "trackerStatus",
                           "lastAnnounceResult", "last_announce_result",
                           "lastAnnounceSucceeded", "last_announce_succeeded",
                           "success", "succeeded") is not None
                    for item in tracker_items):
                field_missing["tracker_fields"] += 1
            if files and any("wanted" not in entry and "priority" not in entry
                             for entry in files if isinstance(entry, Mapping)):
                field_missing["wanted"] += 1
            # Downloading gate: progress aliases first, then status shape.
            # Completeness must be provable before a missing-file verdict;
            # an unjudgeable torrent is unknown, never full/partial missing.
            progress, progress_present, progress_conflict = \
                torrent_progress(torrent)
            paused = _is_paused_torrent(torrent)
            downloading_state = _is_downloading_state(torrent)
            complete_state = _is_complete_state(torrent)
            entry_temp = any(
                isinstance(entry, Mapping)
                and isinstance(entry.get("name"), str)
                and entry["name"].casefold().endswith(_TEMP_SUFFIXES)
                for entry in files or ())
            downloading = bool(
                downloading_state or entry_temp
                or (progress is not None and progress < 1.0 - 1e-9))
            progress_complete = bool(
                (progress is not None and progress >= 1.0 - 1e-9)
                or (progress is None and not progress_conflict
                    and complete_state and not downloading_state))
            progress_known = progress is not None or complete_state \
                or downloading_state
            if not paused and added_at is None:
                field_missing["added"] += 1
            if not paused and (not progress_known or progress_conflict):
                field_missing["progress"] += 1
            root = self._tget(torrent, "save_path", "savePath", "download_dir",
                              "downloadDir")
            file_result = {"status": "unknown", "class": "unknown",
                           "wanted": 0, "present": 0, "missing": 0,
                           "missing_files": [], "problem_files": []}
            if files is not None and root:
                signature = _cache_signature(root, files)
                cache = getattr(self, "_patrol_active_cache", {})
                cache_key = f"{kind}:{torrent_hash}"
                cached = cache.get(cache_key) if isinstance(cache, dict) else None
                active = _is_active_torrent(torrent)
                current_fs = None
                if active and isinstance(cached, dict):
                    completed, current_fs, timed_out = _budgeted_call(
                        _filesystem_signature, (root, files), deadline)
                    if timed_out:
                        counters["budget_exhausted"] = True
                    elif not completed:
                        counters["failures"] += 1
                cache_hit = (active and not downloading and progress_complete
                             and isinstance(cached, dict)
                             and cached.get("signature") == signature
                             and cached.get("filesystem_signature") == current_fs
                             and current_fs is not None
                             and now - float(cached.get("ts", 0) or 0)
                             < _PATROL_ACTIVE_CACHE_SECONDS)
                if cache_hit:
                    file_result = copy.deepcopy(cached.get("result") or file_result)
                elif not counters["budget_exhausted"]:
                    def _classify(root=root, files=files, progress=progress,
                                  downloading=downloading):
                        return classify_files(root, files, progress=progress,
                                              downloading=downloading)
                    completed, checked, timed_out = _budgeted_call(
                        _classify, (), deadline)
                    if timed_out:
                        counters["budget_exhausted"] = True
                    elif completed:
                        file_result = checked
                    else:
                        counters["failures"] += 1
                    filesystem_signature = None
                    if (active and file_result.get("status") == "normal"
                            and not counters["budget_exhausted"]):
                        completed, filesystem_signature, timed_out = _budgeted_call(
                            _filesystem_signature, (root, files), deadline)
                        if timed_out:
                            counters["budget_exhausted"] = True
                            filesystem_signature = None
                    if (active and file_result.get("status") == "normal"
                            and filesystem_signature is not None):
                        if not isinstance(cache, dict):
                            cache = {}
                        cache[cache_key] = {
                            "ts": now, "signature": signature,
                            "filesystem_signature": filesystem_signature,
                            "result": copy.deepcopy(file_result)}
                        if not getattr(self, "_dry_run", True) and not getattr(
                                self, "_state_conflict", False):
                            self._patrol_active_cache = cache
                    elif isinstance(cache, dict) and not getattr(
                            self, "_dry_run", True) and not getattr(
                                self, "_state_conflict", False):
                        cache.pop(cache_key, None)
            # A .!qB/.part sibling on disk proves the payload is still
            # downloading even when progress claims 100%.
            temp_files = []
            if file_result.get("status") in ("full_missing", "partial_missing"):
                temp_files = _disk_temp_files(root, files)
                if temp_files:
                    downloading = True
                    file_result["status"] = "downloading"
                    file_result["class"] = "downloading"
                    file_result["downloading"] = True
                    file_result["temp_files"] = True
            if file_result.get("status") in ("full_missing", "partial_missing") \
                    and not progress_complete and not downloading:
                # Progress fields absent/conflicting and the status shape
                # proves neither completeness nor downloading: unknown.
                file_result["status"] = "unknown"
                file_result["class"] = "unknown"
            file_result.setdefault("downloading", downloading)
            file_result.setdefault("progress", progress)
            name = self._tget(torrent, "name", "torrent_name", "title")
            content_path = _content_path(torrent, root, files)
            percent_done = None if progress is None else progress * 100.0
            rows.append({"hash": torrent_hash, "name": str(name or "未知种子"),
                         "save_path": str(content_path or ""), "save_root": str(root or ""),
                         "manifest_complete": files is not None,
                         "kind": kind, "tracker": tracker_verdict, "files": file_result,
                         "file_entries": copy.deepcopy(files or []),
                         "trackers": tracker_items,
                         "tags": self._tget(torrent, "tags", "labels", "label"),
                         "active": _is_active_torrent(torrent),
                         "paused": paused,
                         "stopped": paused,
                         # Judgeable progress fields for plan/execution:
                         # fraction + percentage spellings, completeness
                         # and downloading as explicit booleans.
                         "progress": progress,
                         "completion": progress,
                         "percent_done": percent_done,
                         "percentDone": percent_done,
                         "progress_known": bool(progress_known
                                                and not progress_conflict),
                         "progress_complete": progress_complete,
                         "downloading": downloading,
                         "has_temp_files": bool(temp_files or entry_temp),
                         "temp_files": temp_files,
                         "added_at": added_at})
            if counters["circuit_open"] or counters["budget_exhausted"]:
                break
        counters["consecutive_failures"] = min(2, counters["consecutive_failures"])
        counters["circuit_open"] = bool(counters["circuit_open"])
        # Missing API fields must be explicit, not a silent unknown layer.
        if field_missing["progress"]:
            _warn_once(counters,
                       "%s 有 %d 颗种子进度字段缺失或冲突"
                       "（percentDone/progress/completion 等），"
                       "文件缺失判定按未知保留" % (kind, field_missing["progress"]))
        if field_missing["added"]:
            _warn_once(counters,
                       "%s 有 %d 颗种子添加时间字段缺失"
                       "（added_on/addedDate/date_added 等），"
                       "新种子宽限无法判定" % (kind, field_missing["added"]))
        if field_missing["wanted"]:
            _warn_once(counters,
                       "%s 有 %d 颗种子文件 wanted 字段缺失"
                       "（wanted/is_wanted/priority 等），"
                       "文件判定按未知保留" % (kind, field_missing["wanted"]))
        if field_missing["tracker_fields"]:
            _warn_once(counters,
                       "%s 有 %d 颗种子 tracker 状态字段缺失"
                       "（msg/status/lastAnnounceResult 等），"
                       "tracker 判定按未知保留" % (kind, field_missing["tracker_fields"]))
        counters["field_missing"] = dict(field_missing)
        return rows, counters

    @staticmethod
    def _public_item(row):
        import ntpath
        import re

        name = str(row.get("name") or "未知种子").replace("/", "\\")
        name = ntpath.basename(name).strip() or "未知种子"
        if re.fullmatch(r"(?i)[a-f0-9]{32,64}", name):
            name = "种子"
        tracker = row.get("tracker") or {}
        files = row.get("files") or {}
        categories = []
        if row.get("paused"):
            categories.append("paused_protected")
        elif tracker.get("status") == "account_issue":
            categories.append("account_issue")
        else:
            if files.get("status") in ("full_missing", "partial_missing",
                                       "unknown", "downloading"):
                categories.append(files["status"])
            elif row.get("downloading"):
                categories.append("downloading")
            if row.get("dead_site"):
                categories.append("dead_site")
            elif tracker.get("status") in ("unregistered", "down", "error", "unknown"):
                categories.append(tracker["status"])
            if row.get("crossseeding"):
                categories.append("crossseeding")
            if row.get("duplicate"):
                categories.append("duplicate")
        tracker_reasons = {
            "unregistered": "全部站点都报告种子不存在，仍需等待满期",
            "down": "站点暂时无法连接，不按未注册处理",
            "error": "站点返回错误，暂不作清理判断",
            "account_issue": "站点提示账号或 passkey 有误，此类种子不会清理",
            "unknown": "站点信息不完整，暂时保留",
        }
        file_reasons = {
            "full_missing": "wanted 文件均未找到，仍需等待满期",
            "partial_missing": "有 wanted 文件缺失或大小不符，只列入报告",
            "unknown": "文件状态无法确认，暂时保留",
            "downloading": "下载尚未完成，不按文件缺失处理",
        }
        reasons = []
        if row.get("paused"):
            reasons.append("暂停任务受到保护")
        elif tracker.get("status") == "account_issue":
            reasons.append(tracker_reasons["account_issue"])
        else:
            if files.get("status") in file_reasons:
                reasons.append(file_reasons[files["status"]])
            if tracker.get("status") in tracker_reasons:
                reasons.append(tracker_reasons[tracker["status"]])
        candidate = (not row.get("paused")
                     and tracker.get("status") != "account_issue"
                     and (bool(tracker.get("candidate"))
                          or (files.get("status") in ("full_missing",
                                                      "partial_missing")
                              and not row.get("downloading"))
                          or bool(row.get("dead_site"))))
        progress = row.get("progress")
        return {"name": name[:160], "categories": categories,
                "candidate": candidate,
                "downloading": bool(row.get("downloading")),
                "progress_percent": (None if not isinstance(progress, (int, float))
                                     or isinstance(progress, bool)
                                     else round(float(progress) * 100.0, 1)),
                "grace": bool(tracker.get("grace")),
                "reason": "；".join(reasons),
                "wanted_files": int(files.get("wanted", 0) or 0),
                "present_files": int(files.get("present", 0) or 0),
                "missing_files": int(files.get("missing", 0) or 0),
                "size_mismatch_files": int(files.get("size_mismatch_count", 0) or 0),
                "waiting_until": copy.deepcopy(row.get("waiting_until", {})),
                "wait_ready": copy.deepcopy(row.get("wait_ready", {}))}

    def _run_patrol_cycle(self, now=None):
        """Collect one read-only classification round and return a safe report."""
        now = time.time() if now is None else float(now)
        deadline = time.monotonic() + _PATROL_BUDGET_SECONDS
        started = time.monotonic()
        completed, downloaders, timed_out = _budgeted_call(
            self._downloaders, (), deadline)
        if not completed or timed_out:
            logger.warning("浣熊 巡逻获取下载器%s",
                           "超出本轮时间预算" if timed_out else "失败")
            qb = tr = None
        else:
            _qb_name, qb, _tr_name, tr = downloaders
        self._patrol_last_downloaders = {
            "qB": (_qb_name if completed and not timed_out else None, qb),
            "TR": (_tr_name if completed and not timed_out else None, tr),
        }
        observations = []
        source_reports = {}
        for kind, instance in (("qB", qb), ("TR", tr)):
            if instance is None:
                source_reports[kind] = {"status": "disabled", "items": 0,
                                        "failures": 0, "circuit_open": False}
                continue
            rows, counters = self._patrol_source_snapshot(kind, instance, now,
                                                           deadline)
            observations.extend(rows)
            source_reports[kind] = {"status": "unknown" if counters["failures"]
                                     or counters["budget_exhausted"] else "read",
                                     "items": len(rows),
                                     "failures": counters["failures"],
                                     "budget_exhausted": counters["budget_exhausted"],
                                     "circuit_open": counters["circuit_open"],
                                     "warnings": list(counters.get("warnings", [])),
                                     "field_missing": dict(
                                         counters.get("field_missing", {}))}
        cross = identify_cross_seeds([
            {"hash": row["hash"], "name": row["name"],
             "save_path": row["save_path"],
             "tracker_status": ("unknown" if row["tracker"].get("grace")
                                else row["tracker"].get("status"))}
            for row in observations if not row.get("paused")])
        cross_hashes = set(cross.get("crossseeding", []))
        duplicate_hashes = {item for group in cross.get("duplicate_groups", [])
                            for item in group}
        stored = self._patrol_state()
        state = copy.deepcopy(stored)
        waits = state.setdefault("waits", {})
        dns_ledger = state.setdefault("dead_sites", {})
        down_since_ledger = state.setdefault("tracker_down_since", {})
        # A source that is unknown this round (one failed item is enough)
        # keeps every wait/down/dead-site timer for that source; only the
        # consecutive-unknown streak is recorded.  Clearing the whole
        # source ledger would make 1/2/30-day timers never mature on a
        # large downloader.  Definitive observations below still update
        # their own timers; an unknown observation from an unknown source
        # (e.g. one failed fetch) skips its reset this round, and
        # unseen-row cleanup only runs for fully-read sources.
        source_unknown = state.get("source_unknown")
        if not isinstance(source_unknown, dict):
            source_unknown = {}
            state["source_unknown"] = source_unknown
        for kind, source in source_reports.items():
            if source.get("status") == "unknown":
                streak = source_unknown.get(kind, 0)
                streak = streak + 1 if isinstance(streak, int) \
                    and not isinstance(streak, bool) and streak >= 0 else 1
                source_unknown[kind] = streak
                source["unknown_streak"] = streak
            elif source.get("status") == "read":
                source_unknown[kind] = 0
                source["unknown_streak"] = 0
        wait_seconds = {
            "unregistered": max(_MIN_WAIT_SECONDS, int(getattr(
                self, "_patrol_wait_unregistered_days", 2)) * 86400),
            "full_missing": max(_MIN_WAIT_SECONDS, int(getattr(
                self, "_patrol_wait_full_missing_days", 1)) * 86400),
        }
        for row in observations:
            h = row["hash"]
            file_status = row["files"].get("status", "unknown")
            tracker_status = row["tracker"].get("status", "unknown")
            source_kind = row["kind"]
            source_is_unknown = source_reports.get(
                source_kind, {}).get("status") == "unknown"
            wait_key = f"{source_kind}:{h}:unregistered"
            row["waiting_until"] = {}
            row["wait_ready"] = {}
            if row.get("paused"):
                update_wait(waits, wait_key, "unregistered", now,
                            wait_seconds["unregistered"], active=False)
                update_wait(waits, f"{source_kind}:{h}:full_missing",
                            "full_missing", now,
                            wait_seconds["full_missing"], active=False)
                prefix = f"{source_kind}:{h}:"
                for key in list(down_since_ledger):
                    if key.startswith(prefix):
                        down_since_ledger.pop(key, None)
                        dns_ledger.pop(key, None)
                row["crossseeding"] = False
                row["duplicate"] = False
                continue
            tracker_candidate = (tracker_status == "unregistered"
                                 and not row["tracker"].get("grace", False))
            unregistered_wait_seconds = self._patrol_site_wait_seconds(
                row, "unregistered", wait_seconds["unregistered"])
            if tracker_candidate:
                wait = update_wait(waits, wait_key, "unregistered", now,
                                   unregistered_wait_seconds, active=True)
                row["waiting_until"]["unregistered"] = wait.get("due_at")
                row["wait_ready"]["unregistered"] = bool(wait.get("ready"))
            elif tracker_status in ("normal", "down", "error", "account_issue",
                                    "unknown", "unregistered"):
                if not (tracker_status == "unknown" and source_is_unknown):
                    update_wait(waits, wait_key, "unregistered", now,
                                wait_seconds["unregistered"], active=False)
            file_wait_key = f"{source_kind}:{h}:full_missing"
            if file_status == "full_missing" and tracker_status != "account_issue":
                wait = update_wait(waits, file_wait_key, "full_missing", now,
                                   wait_seconds["full_missing"], active=True)
                row["waiting_until"]["full_missing"] = wait.get("due_at")
                row["wait_ready"]["full_missing"] = bool(wait.get("ready"))
            elif file_status in ("normal", "partial_missing", "unknown",
                                 "downloading") \
                    or tracker_status == "account_issue":
                if not (file_status == "unknown" and source_is_unknown
                        and tracker_status != "account_issue"):
                    update_wait(waits, file_wait_key, "full_missing", now,
                                wait_seconds["full_missing"], active=False)

            if tracker_status in ("down", "error"):
                by_host = {}
                for tracker in row.get("trackers", []):
                    host = _tracker_host(_tracker_url(tracker))
                    if host:
                        by_host.setdefault(host, []).append(tracker)
                observed_hosts = set(by_host)
                prefix = f"{source_kind}:{h}:"
                for host, trackers in by_host.items():
                    per_tracker = classify_tracker_health(source_kind, trackers, now=now)
                    key = prefix + host
                    if per_tracker.get("status") != "down":
                        if per_tracker.get("status") in ("normal", "unregistered",
                                                          "error", "account_issue",
                                                          "unknown"):
                            down_since_ledger.pop(key, None)
                            dns_ledger.pop(key, None)
                        continue
                    url = _tracker_url(trackers[0])
                    down_since = down_since_ledger.get(key)
                    if down_since is None:
                        down_since = now
                        down_since_ledger[key] = down_since
                    dead = update_dead_site(
                        dns_ledger, key, url, down_since, now,
                        lambda host: _system_dns_lookup(host, deadline))
                    if dead.get("dead_site"):
                        # Data side of the dead-site gate: plan layer
                        # requires wait_ready["dead_site"] is True.
                        row["dead_site"] = True
                        row["wait_ready"]["dead_site"] = True
                        row["waiting_until"]["dead_site"] = \
                            float(down_since) + 30 * 86400
                for key in list(down_since_ledger):
                    if not key.startswith(prefix):
                        continue
                    host = key[len(prefix):]
                    if host not in observed_hosts:
                        down_since_ledger.pop(key, None)
                        dns_ledger.pop(key, None)
            elif tracker_status == "unknown":
                if not source_is_unknown:
                    prefix = f"{source_kind}:{h}:"
                    for key in list(down_since_ledger):
                        if key.startswith(prefix):
                            down_since_ledger.pop(key, None)
                            dns_ledger.pop(key, None)
            elif tracker_status in ("normal", "unregistered", "error", "account_issue"):
                prefix = f"{source_kind}:{h}:"
                for key in list(down_since_ledger):
                    if key.startswith(prefix):
                        down_since_ledger.pop(key, None)
                        dns_ledger.pop(key, None)
            row["crossseeding"] = h in cross_hashes
            row["duplicate"] = h in duplicate_hashes
        seen_by_source = {kind: {row["hash"] for row in observations
                                 if row["kind"] == kind}
                          for kind in source_reports}
        for kind, source in source_reports.items():
            if source.get("status") != "read":
                continue
            prefix = f"{kind}:"
            seen_hashes = seen_by_source.get(kind, set())
            for ledger in (waits, down_since_ledger, dns_ledger):
                for key in list(ledger):
                    if not str(key).startswith(prefix):
                        continue
                    identity = str(key)[len(prefix):].split(":", 1)[0]
                    if identity not in seen_hashes:
                        ledger.pop(key, None)
        public_items = [self._public_item(row) for row in observations
                        if row.get("paused")
                        or row.get("tracker", {}).get("status") != "normal"
                        or row.get("files", {}).get("status") != "normal"
                        or row.get("crossseeding") or row.get("duplicate")]
        counts = {}
        for item in public_items:
            for category in item["categories"]:
                counts[category] = counts.get(category, 0) + 1
            if any(not ready for ready in item.get("wait_ready", {}).values()):
                counts["waiting"] = counts.get("waiting", 0) + 1
        report = _base_report(now)
        report.update({"counts": counts,
                       "waiting": counts.get("waiting", 0),
                       "items": public_items[:_PATROL_REPORT_ITEM_CAP],
                       "items_total": len(public_items),
                       "items_truncated": max(
                           0, len(public_items) - _PATROL_REPORT_ITEM_CAP),
                       "sources": source_reports,
                       "warnings": [warning for source in source_reports.values()
                                    for warning in source.get("warnings", [])],
                       "mode": "试运行" if getattr(self, "_dry_run", True) else "正式运行",
                       "budget_exhausted": (time.monotonic() >= deadline
                                            or any(report.get("budget_exhausted")
                                                   for report in source_reports.values())),
                       "duration_seconds": max(0.0, time.monotonic() - started)})
        state["last_run"] = now
        state["report"] = copy.deepcopy(report)
        self._save_patrol_state(state)
        self._patrol_last_rows = copy.deepcopy(observations)
        self._patrol_last_sources = dict(source_reports)
        self._patrol_last_report = copy.deepcopy(report)
        return report

    def _schedule_patrol_if_due(self):
        if not getattr(self, "_enabled", False) or getattr(self, "_stopping", False):
            return None
        if (getattr(self, "_state_lock", None) is None
                or not callable(getattr(self, "get_data", None))
                or not callable(getattr(self, "save_data", None))):
            return None
        lock = getattr(self, "_patrol_cycle_lock", None)
        if lock is None:
            with _PATROL_LOCK_GUARD:
                lock = getattr(self, "_patrol_cycle_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._patrol_cycle_lock = lock
        if not lock.acquire(blocking=False):
            return None
        try:
            now = time.time()
            state = self._patrol_state()
            last = max(float(state.get("last_run", 0) or 0),
                       float(getattr(self, "_patrol_cycle_last_started", 0) or 0))
            if now - last < _PATROL_INTERVAL_SECONDS:
                lock.release()
                return None
            self._patrol_cycle_last_started = now
            starter = getattr(self, "_start_background", None)
            if not callable(starter):
                lock.release()
                return None
            starter(self._run_scheduled_patrol_cycle, lock, now)
            return True
        except Exception as exc:
            logger.error("浣熊 巡逻分类调度失败: %s", type(exc).__name__, exc_info=True)
            if lock.locked():
                lock.release()
            return None

    def _run_scheduled_patrol_cycle(self, lock, now):
        # The cycle lock guards classification only.  Stage-2
        # plan building runs after release under its own
        # single-flight build lock, so a slow build can no
        # longer block the next classification round (or hold
        # the cycle lock indefinitely).
        started = time.monotonic()
        try:
            report = self._run_patrol_cycle(now=now)
        except Exception as exc:
            logger.error("浣熊 巡逻分类失败: %s", type(exc).__name__, exc_info=True)
            return None
        finally:
            lock.release()
        classified = time.monotonic()
        logger.info(
            "浣熊 巡逻分类完成：%.2f 秒（cycle lock 持有 %.2f 秒），"
            "分类项 %d，重复 %d，未知 %d",
            classified - started, classified - started,
            int(report.get("items_total", len(report.get("items", []))) or 0)
            if isinstance(report, dict) else 0,
            int((report.get("counts") or {}).get("duplicate", 0) or 0)
            if isinstance(report, dict) else 0,
            int((report.get("counts") or {}).get("unknown", 0) or 0)
            if isinstance(report, dict) else 0)
        stage2 = getattr(self, "_stage2_after_patrol", None)
        if callable(stage2):
            try:
                stage2()
            except Exception as exc:
                logger.error("浣熊 巡逻计划阶段失败: %s",
                             type(exc).__name__, exc_info=True)
        logger.info("浣熊 巡逻周期完成：分类 %.2f 秒，计划阶段 %.2f 秒",
                    classified - started, time.monotonic() - classified)
        return report

    def _patrol_public_report(self):
        report = getattr(self, "_patrol_last_report", None)
        if not isinstance(report, dict):
            stored = self._patrol_state().get("report")
            report = stored if isinstance(stored, dict) else _base_report(time.time())
        return copy.deepcopy(report)

    def api_patrol_report(self):
        return {"success": True, "message": "",
                "data": self._patrol_public_report()}
