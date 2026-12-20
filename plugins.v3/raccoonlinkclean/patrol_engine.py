# -*- coding: utf-8 -*-
"""Pure, deletion-free patrol classification helpers.

This module deliberately has no MoviePilot or downloader imports.  It only
classifies observations and updates caller-owned, in-memory ledgers; it never
removes a task or touches file contents.
"""

from collections.abc import Mapping
import datetime as _datetime
import math
import ntpath
import os
import re
import stat
import time
from urllib.parse import urlsplit


__all__ = [
    "classify_tracker_health",
    "classify_files",
    "update_wait",
    "update_dead_site",
    "identify_cross_seeds",
]

_MISSING = object()
_ONE_HOUR = 60 * 60
_DEAD_SITE_SECONDS = 30 * 24 * 60 * 60

_URL_RE = re.compile(r"(?i)(?:\b[a-z][a-z0-9+.-]*://|www\.)[^\s<>\"']+")
_PATH_SPLIT_RE = re.compile(r"[\\/]+")


# ---------------------------------------------------------------------------
# Small generic observation helpers


def _field_values(value, names):
    """Return values for aliases present on a mapping or an object.

    APIs in this area use both camelCase and snake_case.  A case-insensitive
    mapping fallback is useful for lightweight test doubles, while properties
    that raise are treated as unavailable rather than escaping the classifier.
    """
    names = tuple(names)
    values = []
    seen = set()
    if isinstance(value, Mapping):
        for name in names:
            if name in value and name not in seen:
                values.append(value[name])
                seen.add(name)
        folded = {str(key).casefold(): key for key in value if isinstance(key, str)}
        for name in names:
            key = folded.get(name.casefold())
            if key is not None and key not in seen:
                values.append(value[key])
                seen.add(key)
        return values

    for name in names:
        try:
            item = getattr(value, name)
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            continue
        if name not in seen:
            values.append(item)
            seen.add(name)
    return values


def _field(value, names):
    values = _field_values(value, names)
    return values[0] if values else _MISSING


def _same_value(left, right):
    try:
        result = left == right
    except Exception:
        return left is right
    return bool(result) if isinstance(result, bool) else left is right


def _consistent_field(value, names):
    """Return one alias value, or ``_MISSING`` when absent/ambiguous."""
    values = _field_values(value, names)
    if not values:
        return _MISSING
    first = values[0]
    if any(not _same_value(first, item) for item in values[1:]):
        return _MISSING
    return first


def _as_collection(value, nested_names=()):
    if value is None or value is _MISSING:
        return []
    if isinstance(value, Mapping):
        if nested_names:
            nested = _field(value, nested_names)
            if nested is not _MISSING and nested is not value:
                return _as_collection(nested)
        return [value]
    if isinstance(value, (str, bytes)):
        return [value]
    try:
        return list(value)
    except (TypeError, ValueError):
        return [value]


def _epoch(value, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else default
    if isinstance(value, _datetime.datetime):
        try:
            number = value.timestamp()
        except (OverflowError, OSError, ValueError):
            return default
        return number if math.isfinite(number) else default
    if isinstance(value, _datetime.date):
        try:
            number = _datetime.datetime.combine(value, _datetime.time()).timestamp()
        except (OverflowError, OSError, ValueError):
            return default
        return number if math.isfinite(number) else default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            number = float(text)
        except ValueError:
            try:
                number = _datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError, OverflowError, OSError):
                return default
        return number if math.isfinite(number) else default
    return default


def _message_text(value):
    if value is None or value is _MISSING:
        return ""
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            value = str(value)
    if not isinstance(value, str):
        value = str(value)
    # A tracker URL can contain words such as "unregistered" in a path or
    # query.  It is never evidence about the announce result itself.
    return _URL_RE.sub(" ", value).strip().casefold()


# ---------------------------------------------------------------------------
# Tracker health


def _account_text(text):
    """Account/passkey/permission problems: protected, never cleaned.

    Checked before the unregistered rules, so an account-context message
    that also contains 未注册/没有在 (用户未注册、您没有在本站下载的权限)
    can never be read as "this torrent is unregistered".
    """
    if not text:
        return False
    if any(marker in text for marker in (
        "帐户已禁用",
        "账户已禁用",
        "账号已禁用",
        "帐户被禁用",
        "账户被禁用",
        "账号被禁用",
        "帐户已封禁",
        "账户已封禁",
        "账号已封禁",
        # Account-subject 未注册 is about the user, not the torrent.
        "用户未注册",
        "账号未注册",
        "帐户未注册",
        "账户未注册",
        "未注册用户",
        "用户不存在",
        "账号不存在",
        "帐户不存在",
        "账户不存在",
        "用户没有在",
        "账号没有在",
        "您没有在",
        "你没有在",
        "请先注册",
        "需要注册",
        # Download-permission denials are account state, not torrent state.
        "没有在本站下载的权限",
        "没有下载权限",
        "无下载权限",
        "没有权限下载",
        "下载权限不足",
        "权限不足",
        "没有权限",
        "无权限",
        "被禁止下载",
        "禁止下载",
        "passkey",
        "pass key",
        "private key",
        "not authorized",
        "not authorised",
        "unauthorized",
        "unauthorised",
        "authentication failed",
        "login required",
        "registration required",
        "user does not exist",
        "user not found",
        "username not found",
        "invalid password",
        "wrong password",
        "password authentication failed",
        "permission denied",
        "not allowed to download",
        "download not allowed",
        "no download permission",
        "not permitted to download",
    )):
        return True
    # English account-subject registration messages, either word order.
    if re.search(r"\b(?:unregistered|not\s+registered)\s+(?:user|account|member)\b", text):
        return True
    if re.search(r"\b(?:user|account|member|username)\b.{0,30}"
                 r"\b(?:unregistered|not\s+registered|not\s+found|does\s+not\s+exist)\b", text):
        return True
    if re.search(r"\byou\s+(?:are\s+)?not\s+(?:a\s+)?registered\b", text):
        return True
    if re.search(r"\bnot\s+a\s+registered\s+(?:user|member)\b", text):
        return True
    if re.search(r"(?:\baccount\b|\bcredential\w*\b|\blogin\b|\busername\b).{0,45}"
                 r"(?:invalid|wrong|bad|expired|revoked|banned|disabled|suspend|"
                 r"forbidden|unauthori[sz]ed|denied|error|fail)", text):
        return True
    if re.search(r"(?:invalid|wrong|bad|expired|revoked|banned|disabled|suspend|"
                 r"forbidden|unauthori[sz]ed|denied|error|fail).{0,45}"
                 r"(?:\baccount\b|\bcredential\w*\b|\blogin\b|\busername\b)", text):
        return True
    if ("账号" in text or "帐户" in text or "账户" in text or "用户" in text) and any(
            marker in text for marker in ("错误", "失效", "过期", "封", "停用", "禁用",
                                          "未注册", "尚未注册", "不存在", "权限")):
        return True
    if "尚未注册" in text and "种子" not in text and "资源" not in text:
        return True
    return False


def _unregistered_text(text):
    if not text:
        return False
    # A whole-message 未注册/unregistered in an announce reply is about
    # this torrent; the same words inside a longer sentence are only
    # evidence with an explicit torrent subject (account context has
    # already been claimed by _account_text).
    bare = text.strip(" \t\r\n.!。！:：;；")
    if bare in ("未注册", "unregistered", "not registered", "种子未注册"):
        return True
    if any(marker in text for marker in (
        "种子不存在",
        "该种子不存在",
        "没有这个种子",
        "no such torrent",
    )):
        return True
    # Chinese 没有在 is the established torrent-gone phrasing (BASELINE);
    # account subjects/permissions were claimed by _account_text above.
    if "没有在" in text:
        return True
    # Explicit torrent-subject 未注册, either word order.
    if re.search(r"(?:种子|资源).{0,20}(?:未注册|未在.{0,10}注册|不存在)", text):
        return True
    if re.search(r"未注册的?(?:种子|资源)", text):
        return True
    if re.search(r"\b(?:unregistered|not\s+registered)\s+(?:torrent|seed)\b", text):
        return True
    # Do not use a bare "not found" or "unknown" rule: those are often
    # endpoint/network responses, not proof that this torrent was removed.
    if re.search(r"\b(?:torrent|seed)\b.{0,55}\b(?:not\s+registered|unregistered|does\s+not\s+exist|not\s+found)\b", text):
        return True
    if re.search(r"\b(?:not\s+registered|does\s+not\s+exist)\b.{0,55}\b(?:torrent|seed)\b", text):
        return True
    if re.search(r"\b(?:this\s+)?torrent\b.{0,35}\b(?:has\s+been|was|is)\s+deleted\b", text):
        return True
    return False


def _down_text(text):
    if not text:
        return False
    if any(marker in text for marker in (
        "连接失败",
        "无法连接",
        "连接超时",
        "服务器无响应",
        "域名解析失败",
        "站点失联",
        "请求超时",
        "announce timeout",
        "bad gateway",
        "service unavailable",
        "service temporarily unavailable",
        "站点维护",
        "服务器维护",
    )):
        return True
    return bool(re.search(
        r"\b(?:timed?\s*out|timeout|connection\s+(?:refused|failed|reset|timed\s*out)|"
        r"could\s+not\s+connect|unable\s+to\s+connect|failed\s+to\s+connect|"
        r"network\s+unreachable|host\s+not\s+found|name\s+or\s+service\s+not\s+known|"
        r"no\s+route|tracker\s+(?:is\s+)?(?:not\s+working|unavailable|offline|down|"
        r"not\s+responding)|temporarily\s+offline|connection\s+lost)\b",
        text,
    ))


def _normal_text(text):
    if not text:
        return False
    if any(marker in text for marker in ("正常", "工作中", "已连接")):
        return True
    return bool(re.search(
        r"(?:^|\b)(?:success|succeeded|successful|working|available|active|ok|"
        r"announce\s+(?:ok|succeeded))(?:$|\b)",
        text,
    ))


def _error_text(text):
    if not text:
        return False
    if "失败" in text or "错误" in text:
        return True
    return bool(re.search(
        r"\b(?:error|failed|failure|invalid\s+response|announce\s+error|"
        r"client\s+error|server\s+error|http\s*[45]\d\d)\b",
        text,
    ))


def _text_verdict(value):
    text = _message_text(value)
    if not text:
        return "unknown"
    if _account_text(text):
        return "account_issue"
    if _unregistered_text(text):
        return "unregistered"
    if _down_text(text):
        return "down"
    if _normal_text(text):
        return "normal"
    if _error_text(text):
        return "error"
    return "unknown"


def _status_verdict(value):
    if value is _MISSING or value is None or isinstance(value, bool):
        return "unknown"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = int(value) if float(value).is_integer() else None
        if number in (2, 3):
            return "normal"
        if number == 4:
            return "down"
        if number == 5:
            return "error"
        # qB's disabled/not-contacted states are deliberately unknown; they
        # do not prove either a dead tracker or an unregistered torrent.
        return "unknown"
    return _text_verdict(value)


def _bool_success(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _classify_qb_tracker(tracker):
    status = _consistent_field(tracker, ("status", "trackerStatus", "tracker_status"))
    message = _consistent_field(tracker, ("msg", "message", "lastMessage", "last_message"))
    status_state = _status_verdict(status)
    message_state = _text_verdict(message)

    if status_state == "account_issue" or message_state == "account_issue":
        return "account_issue"
    # A known healthy status is a hard veto, even if a stale message says the
    # torrent is unregistered.
    if status_state == "normal":
        return "normal"
    if message_state == "normal" and status_state == "unknown":
        return "normal"
    if message_state == "unregistered" or status_state == "unregistered":
        return "unregistered"
    # qB status 4 means "not working"; the message refines that broad
    # transport state into a protocol error versus an actual outage.
    if message_state == "error":
        return "error"
    if status_state in ("error", "down"):
        return status_state
    if message_state == "down":
        return "down"
    return "unknown"


def _classify_tr_tracker(tracker):
    stats = _consistent_field(tracker, ("trackerStats", "tracker_stats"))
    # Transmission's trackerStats.lastAnnounceResult is more authoritative
    # than a generic message/status field.  Keep that preference even when a
    # result is an unfamiliar string.
    source = stats if stats not in (_MISSING, None) else tracker
    result = _consistent_field(source, (
        "lastAnnounceResult",
        "last_announce_result",
        "lastAnnounceMessage",
        "last_announce_message",
    ))
    succeeded = _consistent_field(source, (
        "lastAnnounceSucceeded",
        "last_announce_succeeded",
        "lastAnnounceSuccess",
        "last_announce_success",
        "success",
        "succeeded",
    ))

    if result is not _MISSING:
        result_state = _text_verdict(result) if not isinstance(result, bool) else (
            "normal" if result else "error")
        if result_state != "unknown":
            if result_state == "account_issue":
                return "account_issue"
            return result_state
        success = _bool_success(succeeded)
        if success is not None:
            return "normal" if success else "error"
        # An explicit but unrecognized announce result is unknown; do not
        # substitute a less authoritative top-level success/message value.
        if stats not in (_MISSING, None):
            return "unknown"
    else:
        success = _bool_success(succeeded)
        if success is not None:
            return "normal" if success else "error"

    # If no announce-specific field exists, accept a generic message/status as
    # a compatibility fallback for small Transmission test doubles.
    if stats in (_MISSING, None) or (result is _MISSING and succeeded is _MISSING):
        message = _consistent_field(tracker, ("msg", "message", "status"))
        return _text_verdict(message)
    return "unknown"


def _tracker_items(trackers):
    if isinstance(trackers, Mapping):
        nested = _field(trackers, ("trackers", "trackerStats", "tracker_stats"))
        if nested is not _MISSING and _field(trackers, ("status", "msg", "message")) is _MISSING:
            return _as_collection(nested)
        return [trackers]
    return _as_collection(trackers)


def classify_tracker_health(kind, trackers, added_at=None, now=None):
    """Classify tracker observations without performing any cleanup.

    ``candidate`` is true only for a non-grace ``unregistered`` aggregate.
    Any unknown observation, healthy tracker, down/error tracker, or account
    problem vetoes that candidate.
    """
    grace = False
    current = _epoch(now, time.time())
    added = _epoch(added_at)
    if added is not None and current is not None:
        age = current - added
        grace = age < _ONE_HOUR

    if kind not in ("qB", "TR"):
        return {"status": "unknown", "candidate": False, "grace": grace,
                "reason": "unsupported tracker kind"}

    items = _tracker_items(trackers)
    if not items:
        return {"status": "unknown", "candidate": False, "grace": grace,
                "reason": "no tracker observations"}

    states = []
    for tracker in items:
        if kind == "qB":
            states.append(_classify_qb_tracker(tracker))
        else:
            states.append(_classify_tr_tracker(tracker))

    if "account_issue" in states:
        status = "account_issue"
        reason = "a tracker reports an account or passkey problem"
    elif "normal" in states:
        status = "normal"
        reason = "at least one tracker is known healthy"
    elif "error" in states:
        status = "error"
        reason = "a tracker returned an announce error"
    elif "down" in states:
        status = "down"
        reason = "a tracker is known down or unreachable"
    elif "unknown" in states:
        status = "unknown"
        reason = "tracker data is missing or ambiguous"
    else:
        status = "unregistered"
        reason = "all usable trackers report this torrent as unregistered"

    candidate = status == "unregistered" and not grace
    if grace and status == "unregistered":
        reason = "unregistered result is within the one-hour new-torrent grace"
    return {"status": status, "candidate": candidate, "grace": grace, "reason": reason}


# ---------------------------------------------------------------------------
# File classification


def _file_result(status, wanted=0, present=0, missing=0, missing_files=None,
                 size_mismatch_files=None):
    """Build a stable file report with separate absence/size evidence."""
    safe_missing = list(missing_files or [])
    safe_size_mismatch = list(size_mismatch_files or [])
    problem_files = list(safe_missing)
    problem_files.extend(name for name in safe_size_mismatch if name not in problem_files)
    return {
        "status": status,
        "class": status,
        "wanted": wanted,
        "present": present,
        "missing": missing,
        "missing_files": safe_missing,
        "missing_names": list(safe_missing),
        "size_mismatch": len(safe_size_mismatch),
        "size_mismatch_count": len(safe_size_mismatch),
        "size_mismatch_files": safe_size_mismatch,
        "problem_files": problem_files,
    }


def _unknown_file_result(wanted=0, present=0, missing=0, missing_names=None,
                         size_mismatch_files=None):
    return _file_result("unknown", wanted, present, missing, missing_names,
                        size_mismatch_files)


def _file_items(files):
    if files is None or files is _MISSING:
        return None
    if isinstance(files, Mapping):
        nested = _field(files, ("files", "fileStats", "file_stats"))
        if nested is not _MISSING and not any(
                _field(files, names) is not _MISSING for names in (
                    ("name", "path", "fileName", "file_name", "relativePath", "relative_path"),
                    ("size", "length", "fileSize", "file_size"),
                )):
            return _as_collection(nested)
        if any(_field(files, names) is not _MISSING for names in (
                ("name", "path", "fileName", "file_name", "relativePath", "relative_path"),
                ("size", "length", "fileSize", "file_size"),
                ("wanted", "is_wanted", "isWanted", "selected", "isSelected",
                 "priority", "file_priority", "filePriority"),
        )):
            return [files]
        # A hash/name keyed mapping is accepted as a collection of entries.
        return list(files.values())
    if isinstance(files, (str, bytes)):
        return [files]
    try:
        return list(files)
    except (TypeError, ValueError):
        return [files]


def _wanted_state(entry):
    wanted_values = _field_values(entry, (
        "wanted", "is_wanted", "isWanted", "selected", "isSelected"))
    parsed = []
    for value in wanted_values:
        if isinstance(value, bool):
            parsed.append(value)
        elif isinstance(value, int) and value in (0, 1):
            parsed.append(bool(value))
        else:
            return None
    priority = _consistent_field(entry, ("priority", "file_priority", "filePriority"))
    if priority is not _MISSING:
        if isinstance(priority, bool) or not isinstance(priority, (int, float)):
            return None
        if not math.isfinite(float(priority)) or float(priority) < 0:
            return None
        parsed.append(float(priority) > 0)
    if not parsed or any(value != parsed[0] for value in parsed[1:]):
        return None
    return parsed[0]


def _relative_parts(value):
    if isinstance(value, bytes):
        try:
            value = os.fsdecode(value)
        except Exception:
            return None
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except (TypeError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    if not value or "\x00" in value or value.endswith(("/", "\\")):
        return None
    if os.path.isabs(value) or ntpath.isabs(value) or posixpath_isabs(value):
        return None
    drive, _ = ntpath.splitdrive(value)
    if drive:
        return None
    parts = []
    for part in _PATH_SPLIT_RE.split(value):
        if not part or part == ".":
            continue
        # A colon inside a component is a legal POSIX filename character
        # (Mission: Impossible); only a leading drive letter (rejected by
        # the splitdrive check above) is unsafe.  Rejecting every colon
        # would mark the whole torrent unknown.
        if part == "..":
            return None
        parts.append(part)
    return parts or None


def posixpath_isabs(value):
    # Keep this separate from os.path.isabs so Windows callers also reject a
    # POSIX-style path and POSIX callers reject a Windows drive path.
    return value.startswith("/")


def _same_resolved_path(path):
    try:
        absolute = os.path.abspath(path)
        resolved = os.path.realpath(absolute)
    except (OSError, TypeError, ValueError):
        return False
    return os.path.normcase(absolute) == os.path.normcase(resolved)


def _directory_readable(path):
    try:
        if not os.access(path, os.R_OK | os.X_OK):
            return False
        iterator = os.scandir(path)
        iterator.close()
        return True
    except (OSError, TypeError, ValueError):
        return False


def _visible_directory(path):
    if not path or not _same_resolved_path(path):
        return False
    try:
        info = os.lstat(path)
    except (OSError, TypeError, ValueError):
        return False
    return stat.S_ISDIR(info.st_mode) and _directory_readable(path)


def _root_state(root):
    if isinstance(root, bytes):
        try:
            root = os.fsdecode(root)
        except Exception:
            return None, None
    if isinstance(root, os.PathLike):
        try:
            root = os.fspath(root)
        except (TypeError, ValueError):
            return None, None
    if not isinstance(root, str) or not root or "\x00" in root:
        return None, None
    try:
        root_abs = os.path.abspath(os.path.expanduser(root))
    except (OSError, TypeError, ValueError):
        return None, None
    if not _same_resolved_path(root_abs):
        return None, None
    try:
        info = os.lstat(root_abs)
    except FileNotFoundError:
        parent = os.path.dirname(root_abs)
        if _visible_directory(parent):
            return root_abs, "absent"
        return None, None
    except (OSError, TypeError, ValueError):
        return None, None
    if not stat.S_ISDIR(info.st_mode) or not _directory_readable(root_abs):
        return None, None
    return root_abs, "present"


def _inspect_file(root, parts):
    current = root
    for part in parts[:-1]:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return "missing", None
        except (OSError, TypeError, ValueError):
            return "unknown", None
        if not _same_resolved_path(current):
            return "unknown", None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return "unknown", None
        if not _directory_readable(current):
            return "unknown", None

    target = os.path.join(current, parts[-1])
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return "missing", None
    except (OSError, TypeError, ValueError):
        return "unknown", None
    if not _same_resolved_path(target):
        return "unknown", None
    if stat.S_ISLNK(info.st_mode):
        return "unknown", None
    if stat.S_ISDIR(info.st_mode):
        return "missing", None
    if not stat.S_ISREG(info.st_mode):
        return "unknown", None
    try:
        if not os.access(target, os.R_OK):
            return "unknown", None
    except (OSError, TypeError, ValueError):
        return "unknown", None
    return "present", info.st_size


_TEMP_SUFFIXES = (".!qb", ".part")


def _entry_is_temp(entry):
    name = _consistent_field(entry, (
        "name", "path", "fileName", "file_name", "relativePath", "relative_path"))
    return isinstance(name, str) and name.casefold().endswith(_TEMP_SUFFIXES)


def _entry_progress_fraction(entry):
    value = _consistent_field(entry, (
        "progress", "percentDone", "percent_done", "completion"))
    if value is _MISSING or isinstance(value, bool) \
            or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    if number > 1:
        if number > 100:
            return None
        number = number / 100.0
    return min(1.0, number)


def classify_files(root, files, now=None, progress=None, downloading=False):
    """Classify wanted files using read-only, fail-closed filesystem checks.

    A torrent that is still downloading (``progress`` below 100%, an
    explicit ``downloading`` flag, a wanted ``.!qB``/``.part`` entry, or a
    wanted per-file progress below 100%) never yields a full/partial
    missing candidate: files that have not been created yet are not
    evidence of deletion.  Such rows are labelled ``downloading``.
    """
    result = _classify_files_observed(root, files, now=now)
    fraction = None
    if isinstance(progress, (int, float)) and not isinstance(progress, bool):
        number = float(progress)
        if math.isfinite(number) and number >= 0:
            fraction = min(1.0, number / 100.0 if number > 1 else number) \
                if number <= 100 else None
    entries = _file_items(files) or []
    temp_entry = False
    file_incomplete = False
    for entry in entries:
        if _wanted_state(entry) is not True:
            continue
        if _entry_is_temp(entry):
            temp_entry = True
        entry_fraction = _entry_progress_fraction(entry)
        if entry_fraction is not None and entry_fraction < 1.0 - 1e-9:
            file_incomplete = True
    incomplete = bool(downloading) or temp_entry or file_incomplete or (
        fraction is not None and fraction < 1.0 - 1e-9)
    result["downloading"] = incomplete
    result["progress"] = fraction
    result["temp_files"] = temp_entry
    if incomplete and result.get("status") in ("full_missing", "partial_missing"):
        result["status"] = "downloading"
        result["class"] = "downloading"
    return result


def _classify_files_observed(root, files, now=None):
    del now  # Reserved for callers that normalize snapshots by observation time.
    entries = _file_items(files)
    if entries is None or not entries:
        return _unknown_file_result()

    wanted_entries = []
    for entry in entries:
        wanted = _wanted_state(entry)
        if wanted is None:
            return _unknown_file_result()
        if not wanted:
            continue
        name = _consistent_field(entry, (
            "name", "path", "fileName", "file_name", "relativePath", "relative_path",
        ))
        expected = _consistent_field(entry, ("size", "length", "fileSize", "file_size"))
        parts = _relative_parts(name)
        if parts is None or expected is _MISSING:
            return _unknown_file_result(wanted=len(wanted_entries))
        if isinstance(expected, bool) or not isinstance(expected, (int, float)):
            return _unknown_file_result(wanted=len(wanted_entries))
        if not math.isfinite(float(expected)) or float(expected) < 0 or float(expected).is_integer() is False:
            return _unknown_file_result(wanted=len(wanted_entries))
        wanted_entries.append((parts, int(expected)))

    # A valid snapshot with no wanted files has no missing payload to prove.
    if not wanted_entries:
        return _file_result("normal")

    root_abs, root_kind = _root_state(root)
    if root_abs is None:
        return _unknown_file_result(wanted=len(wanted_entries))
    if root_kind == "absent":
        names = [os.path.join(*parts) for parts, _ in wanted_entries]
        return _file_result("full_missing", len(wanted_entries), 0,
                            len(wanted_entries), names)

    present = 0
    missing = 0
    missing_names = []
    size_mismatch_names = []
    for parts, expected in wanted_entries:
        state, actual_size = _inspect_file(root_abs, parts)
        if state == "unknown":
            return _unknown_file_result(
                wanted=len(wanted_entries), present=present, missing=missing,
                missing_names=missing_names,
                size_mismatch_files=size_mismatch_names)
        name = os.path.join(*parts)
        if state == "missing":
            missing += 1
            missing_names.append(name)
            continue
        present += 1
        if actual_size != expected:
            size_mismatch_names.append(name)

    if missing == 0 and not size_mismatch_names:
        result_class = "normal"
    elif present == 0:
        result_class = "full_missing"
    else:
        result_class = "partial_missing"
    return _file_result(result_class, len(wanted_entries), present, missing,
                        missing_names, size_mismatch_names)


# ---------------------------------------------------------------------------
# Wait ledger


def update_wait(ledger, torrent_hash, category, now, wait_seconds, active=True):
    """Persist a category's first-seen time and report whether it is due."""
    if not isinstance(ledger, Mapping) or not hasattr(ledger, "get"):
        return {"category": category, "first_seen": None, "due_at": None,
                "ready": False, "active": bool(active), "reset": False,
                "reason": "invalid wait ledger"}

    current = _epoch(now)
    delay = _epoch(wait_seconds)
    valid_hash = torrent_hash is not None and torrent_hash != ""
    valid_category = isinstance(category, str) and bool(category)
    if not valid_hash or current is None or delay is None or delay < 0 or not valid_category:
        if not active and valid_hash:
            try:
                ledger.pop(torrent_hash, None)
            except (AttributeError, TypeError):
                pass
        return {"category": category, "first_seen": None, "due_at": None,
                "ready": False, "active": bool(active), "reset": False,
                "reason": "invalid wait observation"}

    if not active:
        try:
            ledger.pop(torrent_hash, None)
        except (AttributeError, TypeError):
            pass
        return {"category": category, "first_seen": None, "due_at": None,
                "ready": False, "active": False, "reset": True,
                "reason": "inactive or recovered"}

    old = ledger.get(torrent_hash)
    first_seen = None
    if isinstance(old, Mapping) and old.get("category") == category:
        first_seen = _epoch(old.get("first_seen"))
    reset = first_seen is None
    if reset:
        first_seen = current
    due_at = first_seen + delay
    record = {"category": category, "first_seen": first_seen}
    try:
        ledger[torrent_hash] = record
    except (AttributeError, TypeError):
        return {"category": category, "first_seen": first_seen, "due_at": due_at,
                "ready": False, "active": True, "reset": reset,
                "reason": "wait ledger is not writable"}
    return {"category": category, "first_seen": first_seen, "due_at": due_at,
            "ready": current >= due_at, "active": True, "reset": reset,
            "reason": "category wait is due" if current >= due_at else "category wait is active"}


# ---------------------------------------------------------------------------
# Dead-site confirmation


def _tracker_hostname(url):
    if isinstance(url, bytes):
        try:
            url = os.fsdecode(url)
        except Exception:
            return None
    if not isinstance(url, str) or not url or "\x00" in url or any(char.isspace() for char in url):
        return None
    try:
        parsed = urlsplit(url)
        if not parsed.scheme or not parsed.netloc or not parsed.hostname:
            return None
        # Force validation of malformed ports as well as malformed IPv6.
        _ = parsed.port
        host = parsed.hostname.strip().rstrip(".").casefold()
    except (AttributeError, TypeError, ValueError):
        return None
    return host or None


def _explicit_dns_failure(result):
    if result is False:
        return True
    if isinstance(result, (str, bytes)) and not result:
        return True
    if isinstance(result, (list, tuple, set, frozenset, dict)) and not result:
        return True
    return False


def update_dead_site(ledger, torrent_hash, tracker_url, down_since, now, dns_resolver):
    """Track consecutive, explicit DNS failures for a continuously-down site."""
    host = _tracker_hostname(tracker_url)
    down_at = _epoch(down_since)
    current = _epoch(now)
    valid_hash = torrent_hash is not None and torrent_hash != ""
    if host is None or down_at is None or current is None or current < down_at:
        if valid_hash and hasattr(ledger, "pop"):
            try:
                ledger.pop(torrent_hash, None)
            except (AttributeError, TypeError):
                pass
        return {"dead_site": False, "confirmed": False, "category": "unknown",
                "status": "unknown", "hostname": host, "confirmations": 0,
                "dns_failures": 0, "eligible": False,
                "reason": "tracker host or down interval is invalid"}

    old = ledger.get(torrent_hash) if isinstance(ledger, Mapping) else None
    if (isinstance(old, Mapping) and old.get("hostname") == host and
            _epoch(old.get("down_since")) == down_at):
        confirmations = old.get("dns_failures", old.get("confirmations", 0))
        if isinstance(confirmations, bool) or not isinstance(confirmations, (int, float)):
            confirmations = 0
        confirmations = max(0, min(2, int(confirmations)))
    else:
        confirmations = 0

    resolution = "unknown"
    try:
        resolver = dns_resolver
        if not callable(resolver):
            resolver = getattr(resolver, "resolve")
        result = resolver(host)
    except Exception:
        # A resolver exception is not proof of DNS failure.  Reset the
        # consecutive streak so two outages cannot be promoted accidentally.
        confirmations = 0
        resolution = "exception"
    else:
        if result is None:
            confirmations = 0
            resolution = "unknown"
        elif _explicit_dns_failure(result):
            confirmations = min(2, confirmations + 1)
            resolution = "failure"
        else:
            confirmations = 0
            resolution = "success"

    elapsed = current - down_at
    eligible = elapsed >= _DEAD_SITE_SECONDS and confirmations >= 2
    category = "dead_site" if eligible else "down"
    try:
        if isinstance(ledger, Mapping):
            ledger[torrent_hash] = {
                "hostname": host,
                "down_since": down_at,
                "dns_failures": confirmations,
            }
    except (AttributeError, TypeError):
        pass
    if eligible:
        reason = "continuous down interval is at least 30 days and DNS failed twice"
    elif resolution == "success":
        reason = "DNS resolution succeeded and reset confirmations"
    elif resolution in ("exception", "unknown"):
        reason = "DNS result is unknown and not proof of failure"
    elif elapsed < _DEAD_SITE_SECONDS:
        reason = "continuous down interval is under 30 days"
    else:
        reason = "fewer than two consecutive explicit DNS failures"
    return {"dead_site": eligible, "confirmed": confirmations >= 2,
            "category": category, "status": category, "hostname": host,
            "confirmations": confirmations, "dns_failures": confirmations,
            "eligible": eligible, "down_seconds": elapsed, "reason": reason}


# ---------------------------------------------------------------------------
# Cross-seed grouping


def _torrent_items(torrents):
    if torrents is None:
        return []
    if isinstance(torrents, Mapping):
        nested = _field(torrents, ("torrents", "items"))
        if nested is not _MISSING and nested is not torrents:
            return _as_collection(nested)
        if any(_field(torrents, names) is not _MISSING for names in (
                ("name", "torrent_name", "torrentName", "title"),
                ("save_path", "savePath", "content_path", "contentPath", "downloadDir", "download_dir"),
        )):
            return [torrents]
        return list(torrents.values())
    if isinstance(torrents, (str, bytes)):
        return [torrents]
    try:
        return list(torrents)
    except (TypeError, ValueError):
        return [torrents]


def _normalized_content_path(value):
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except (TypeError, ValueError):
            return None
    if isinstance(value, bytes):
        try:
            value = os.fsdecode(value)
        except Exception:
            return None
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    try:
        value = value.replace("\\", os.sep)
        normalized = os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(value))))
    except (OSError, TypeError, ValueError):
        return None
    return normalized or None


def _torrent_identity(torrent):
    path = _consistent_field(torrent, (
        "content_path", "contentPath", "save_path", "savePath",
        "download_dir", "downloadDir", "path",
    ))
    name = _consistent_field(torrent, ("name", "torrent_name", "torrentName", "title"))
    if path is _MISSING or name is _MISSING:
        return None
    normalized_path = _normalized_content_path(path)
    if normalized_path is None or not isinstance(name, str) or not name.strip():
        return None
    return normalized_path, name.strip().casefold()


def _torrent_hash(torrent):
    value = _consistent_field(torrent, ("hash", "torrent_hash", "torrentHash"))
    if value is _MISSING or value is None:
        return None
    if isinstance(value, bytes):
        try:
            value = os.fsdecode(value)
        except Exception:
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _status_value(value):
    if isinstance(value, Mapping):
        value = _field(value, ("status", "category", "classification", "health"))
    if value is _MISSING or not isinstance(value, str):
        return None
    return value.strip().casefold()


def _unregistered_state(torrent):
    values = []
    flag = _consistent_field(torrent, ("unregistered", "is_unregistered", "isUnregistered"))
    if flag is not _MISSING:
        if not isinstance(flag, bool):
            return "unknown"
        values.append("yes" if flag else "no")

    sources = _field_values(torrent, ("tracker_status", "trackerStatus", "tracker_health", "trackerHealth"))
    if not sources:
        # Accept a normalized status row as a convenience, but do not infer
        # tracker health from file_status (file missingness is independent).
        sources = _field_values(torrent, ("status", "health", "category", "classification"))
    for value in sources:
        text = _status_value(value)
        if text is None:
            return "unknown"
        if text in ("unregistered", "qbitunregistered", "unregistered:crossseeding",
                    "partial_unregistered", "partial-unregistered"):
            values.append("yes")
        elif text in ("normal", "registered", "healthy", "down", "error",
                      "dead_site", "full_missing", "partial_missing"):
            values.append("no")
        elif text in ("unknown", "", "ambiguous"):
            return "unknown"
        else:
            return "unknown"

    if not values or any(value != values[0] for value in values[1:]):
        return "unknown"
    return values[0]


def identify_cross_seeds(torrents):
    """Return ``{"duplicate_groups": [[hash, ...]], "crossseeding": [hash, ...]}``.

    A duplicate group requires both a normalized content/save path and a
    case-folded torrent name match.  ``crossseeding`` contains only hashes of
    definitely-unregistered rows in a same-path group that also has a
    definitely non-unregistered row; same-path/all-unregistered groups and
    ambiguous rows are not marked.
    """
    duplicate_groups_by_key = {}
    path_groups = {}
    for item in _torrent_items(torrents):
        identity = _torrent_identity(item)
        torrent_hash = _torrent_hash(item)
        if identity is None or torrent_hash is None:
            continue
        path_key, name_key = identity
        row = (torrent_hash, item)
        duplicate_groups_by_key.setdefault((path_key, name_key), []).append(row)
        path_groups.setdefault(path_key, []).append(row)

    duplicate_groups = [
        [torrent_hash for torrent_hash, _ in group]
        for group in duplicate_groups_by_key.values() if len(group) > 1
    ]
    crossseeding = []
    for group in path_groups.values():
        states = [_unregistered_state(item) for _, item in group]
        if "yes" not in states or "unknown" in states or "no" not in states:
            continue
        crossseeding.extend(
            torrent_hash for (torrent_hash, _), state in zip(group, states)
            if state == "yes"
        )
    return {"duplicate_groups": duplicate_groups, "crossseeding": crossseeding}
