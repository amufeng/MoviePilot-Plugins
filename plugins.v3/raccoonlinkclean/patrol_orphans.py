# -*- coding: utf-8 -*-
"""Pure, fail-closed orphan-file and empty-directory scanning.

The scanner is deliberately independent of MoviePilot and downloaders.  It
only reads directory entries and identities supplied by the caller; it never
removes or changes anything on disk.
"""

from collections.abc import Mapping
import datetime as _datetime
import fnmatch
import hashlib
import json
import math
import os
import stat
import time


__all__ = [
    "normalize_scan_roots",
    "scan_orphans",
    "refresh_ownership",
]


_RECYCLE_BIN_NAME = ".raccoonlinkclean-recycle-bin"
# 回收桶目录按后缀识别：旧版目录名在迁移改名完成前（或改名
# 失败时）同样被排除，桶内文件永远不算孤儿。
_RECYCLE_BIN_SUFFIX = "-recycle-bin"
_FINGERPRINT_FIELDS = ("dev", "ino", "size", "mtime_ns", "nlink")
_MISSING = object()
# Downloaders write in-progress data under a temporary suffix on top of the
# final file name (qBittorrent ``.!qB``, Transmission/others ``.part``).
# Such a file belongs to the torrent that owns the final name; it is never
# an orphan candidate in its own right.
_PARTIAL_SUFFIXES = (".!qb", ".part")
# Sidecar files live next to media (subtitles, posters, metadata, torrent
# files, tool droppings).  They are reported separately and never enter a
# deletion plan as orphans: deleting a subtitle or poster because no
# torrent claims it would destroy user data the scan cannot attribute.
_SIDECAR_EXTENSIONS = frozenset((
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi", ".sup",
    ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
    ".torrent", ".cue", ".log", ".sfv", ".md5", ".sha1", ".sha256",
))
_SIDECAR_NAMES = frozenset((
    ".ds_store", "thumbs.db", "desktop.ini", "folder.jpg", "cover.jpg",
    "poster.jpg", "fanart.jpg", "backdrop.jpg", "banner.jpg",
    "clearlogo.png", "logo.png", "disc.png", "thumb.jpg",
))
_SIDECAR_STEM_SUFFIXES = ("-poster", "-fanart", "-backdrop", "-thumb",
                          "-banner", "-clearart", "-clearlogo", "-discart")
# A ctime far in the future means the supplied ``now`` and the filesystem
# clock disagree wildly; only a plausible ctime may extend the grace
# period (see scan_orphans).
_CTIME_FUTURE_TOLERANCE_NS = 7 * 24 * 3600 * 1_000_000_000


def _path_value(value):
    """Return a non-empty filesystem string, or ``None``."""
    if isinstance(value, bytes):
        try:
            value = os.fsdecode(value)
        except (OSError, UnicodeError, TypeError, ValueError):
            return None
    elif isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except (OSError, TypeError, ValueError):
            return None
        if isinstance(value, bytes):
            try:
                value = os.fsdecode(value)
            except (OSError, UnicodeError, TypeError, ValueError):
                return None
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    if not value.strip():
        return None
    return value


def _canonical_path(value):
    """Canonicalize an input path without retaining a symlink alias."""
    value = _path_value(value)
    if value is None:
        return None
    try:
        absolute = os.path.abspath(os.path.expanduser(value))
        return os.path.realpath(absolute)
    except (OSError, TypeError, ValueError):
        return None


def _path_key(value):
    try:
        return os.path.normcase(value)
    except (TypeError, ValueError):
        return value


def _is_within(path, root, include_root=True):
    try:
        common = os.path.commonpath((_path_key(path), _path_key(root)))
    except (OSError, TypeError, ValueError):
        return False
    if common != _path_key(root):
        return False
    return include_root or _path_key(path) != _path_key(root)


def _path_parts(path):
    """Split a canonical path for case-insensitive recycle-bin checks."""
    try:
        value = path.replace("\\", os.sep).replace("/", os.sep)
    except (AttributeError, TypeError):
        return ()
    return tuple(part.casefold() for part in value.split(os.sep) if part)


def _is_recycle_bin_name(name):
    folded = str(name).casefold()
    return folded.startswith(".") and folded.endswith(_RECYCLE_BIN_SUFFIX)


def _is_recycle_path(path):
    return any(_is_recycle_bin_name(part) for part in _path_parts(path))


def _public_name(path):
    """File/dir name only, for warnings and other outward-facing data.

    Internal rows keep the full path (execution needs it); anything that
    can reach a public API or the page must not leak directory layout.
    """
    try:
        name = os.path.basename(str(path).rstrip("/\\"))
    except (TypeError, ValueError):
        return "未命名文件"
    return name or "未命名文件"


def _strip_partial_suffix(path):
    """Drop a trailing in-progress suffix (``.part``/``.!qB``), repeatedly."""
    text = str(path)
    lowered = text.casefold()
    changed = True
    while changed:
        changed = False
        for suffix in _PARTIAL_SUFFIXES:
            if lowered.endswith(suffix) and len(text) > len(suffix):
                text = text[:-len(suffix)]
                lowered = text.casefold()
                changed = True
    return text


def _ownership_key(path):
    """Ownership comparison key: partial files claim their final name."""
    return _path_key(_strip_partial_suffix(path))


def _is_partial_name(name):
    return str(name).casefold().endswith(_PARTIAL_SUFFIXES)


def _is_sidecar_name(name):
    text = str(name)
    lowered = text.casefold()
    if lowered in _SIDECAR_NAMES:
        return True
    if text.startswith("."):
        # Dotfiles are tool/OS droppings, not attributable media.
        return True
    stem, extension = os.path.splitext(lowered)
    if extension in _SIDECAR_EXTENSIONS:
        return True
    return stem.endswith(_SIDECAR_STEM_SUFFIXES)


def _iter_mp_entries(value):
    """Yield MP directory entries without treating torrent rows as config."""
    if value is None:
        return
    if isinstance(value, Mapping):
        if "download_path" in value:
            yield value
            return
        # MP adapters sometimes wrap the directory list in one of these
        # containers.  Do not recursively inspect arbitrary mapping values:
        # a torrent save_path must never become a scan root by accident.
        for key in ("entries", "directories", "items", "data", "paths"):
            if key in value:
                yield from _iter_mp_entries(value[key])
                return
        return
    if isinstance(value, (str, bytes, os.PathLike)):
        return
    try:
        iterator = iter(value)
    except TypeError:
        return
    for item in iterator:
        yield from _iter_mp_entries(item)


def _valid_directory(value, reject_recycle=True):
    path = _canonical_path(value)
    if path is None or (reject_recycle and _is_recycle_path(path)):
        return None
    try:
        info = os.lstat(path)
    except (OSError, TypeError, ValueError):
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    try:
        if not os.access(path, os.R_OK | os.X_OK):
            return None
    except (OSError, TypeError, ValueError):
        return None
    return path


def _deduplicate_roots(paths):
    """Keep one canonical root for each tree, preferring the highest parent."""
    result = []
    for path in paths:
        if any(_path_key(path) == _path_key(old) or
               _is_within(path, old, include_root=False) for old in result):
            continue
        result = [old for old in result if not _is_within(old, path, include_root=False)]
        result.append(path)
    return result


def normalize_scan_roots(mp_entries, extra_roots=()):
    """Return safe, canonical scan roots from MP config plus explicit roots.

    Only ``download_path`` fields in MP entries are accepted.  A ``save_path``
    field, including one from a torrent-shaped mapping, has no authority to
    grant traversal.  Invalid, missing, non-directory, symlink-alias recycle
    paths, and unreadable roots are ignored.  Canonicalization collapses
    symlink aliases before nested-root de-duplication.
    """
    values = []
    for entry in _iter_mp_entries(mp_entries):
        try:
            values.append(entry.get("download_path"))
        except (AttributeError, TypeError):
            continue

    if extra_roots is None:
        extra_values = []
    elif isinstance(extra_roots, (str, bytes, os.PathLike)):
        extra_values = [extra_roots]
    else:
        try:
            extra_values = list(extra_roots)
        except TypeError:
            extra_values = []
    values.extend(extra_values)

    roots = []
    for value in values:
        root = _valid_directory(value)
        if root is not None:
            roots.append(root)
    return _deduplicate_roots(roots)


def _coerce_now(value):
    if value is None:
        return time.time()
    if isinstance(value, bool):
        return None
    if isinstance(value, _datetime.datetime):
        try:
            value = value.timestamp()
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, _datetime.date):
        try:
            value = _datetime.datetime.combine(value, _datetime.time()).timestamp()
        except (OverflowError, OSError, ValueError):
            return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _nonnegative_number(value, default):
    if isinstance(value, bool):
        return default
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(value) or value < 0:
        return default
    return value


def _identity_reader_call(reader, path):
    if reader is None:
        return os.lstat(path)
    if callable(reader):
        return reader(path)
    for name in ("lstat", "read", "identity"):
        method = getattr(reader, name, None)
        if callable(method):
            return method(path)
    raise TypeError("identity_reader must be callable or expose lstat/read")


def _raw_field(value, names):
    if isinstance(value, Mapping):
        for name in names:
            if name in value:
                return value[name]
        folded = {str(key).casefold(): key for key in value
                  if isinstance(key, str)}
        for name in names:
            key = folded.get(name.casefold())
            if key is not None:
                return value[key]
        return _MISSING
    for name in names:
        try:
            return getattr(value, name)
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            continue
    return _MISSING


def _as_bool(value):
    return value if isinstance(value, bool) else None


def _as_int(value, allow_negative=False):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not allow_negative and value < 0:
        return None
    return int(value)


def _identity_info(value):
    """Normalize an lstat-like value, including small test doubles."""
    mode = _raw_field(value, ("st_mode", "mode"))
    is_link = _raw_field(value, ("is_symlink", "symlink"))
    is_dir = _raw_field(value, ("is_dir", "directory"))
    is_file = _raw_field(value, ("is_file", "regular"))

    if mode is not _MISSING:
        mode = _as_int(mode, allow_negative=True)
    else:
        mode = None
    if mode is None:
        is_link = _as_bool(is_link)
        is_dir = _as_bool(is_dir)
        is_file = _as_bool(is_file)
        if is_link is None and is_dir is None and is_file is None:
            return None
        if is_link:
            mode = stat.S_IFLNK
        elif is_dir:
            mode = stat.S_IFDIR
        elif is_file:
            mode = stat.S_IFREG
        else:
            return None

    link = stat.S_ISLNK(mode)
    directory = stat.S_ISDIR(mode)
    regular = stat.S_ISREG(mode)
    if is_link is True:
        link = True
    if is_dir is True:
        directory = True
    if is_file is True:
        regular = True

    info = {"mode": mode, "is_symlink": bool(link),
            "is_dir": bool(directory), "is_file": bool(regular)}
    if not (info["is_dir"] or info["is_file"] or info["is_symlink"]):
        return info

    for field, aliases in (
        ("dev", ("st_dev", "dev")),
        ("ino", ("st_ino", "ino", "inode")),
        ("size", ("st_size", "size")),
        ("nlink", ("st_nlink", "nlink", "link_count")),
    ):
        raw = _raw_field(value, aliases)
        info[field] = _as_int(raw)
    raw_mtime_ns = _raw_field(value, ("st_mtime_ns", "mtime_ns"))
    mtime_ns = _as_int(raw_mtime_ns, allow_negative=True)
    if mtime_ns is None:
        raw_mtime = _raw_field(value, ("st_mtime", "mtime"))
        if isinstance(raw_mtime, bool):
            mtime_ns = None
        else:
            try:
                number = float(raw_mtime)
                mtime_ns = (int(number * 1_000_000_000)
                             if math.isfinite(number) else None)
            except (TypeError, ValueError, OverflowError):
                mtime_ns = None
    info["mtime_ns"] = mtime_ns
    raw_ctime_ns = _raw_field(value, ("st_ctime_ns", "ctime_ns"))
    ctime_ns = _as_int(raw_ctime_ns, allow_negative=True)
    if ctime_ns is None:
        raw_ctime = _raw_field(value, ("st_ctime", "ctime"))
        if isinstance(raw_ctime, bool) or raw_ctime is _MISSING:
            ctime_ns = None
        else:
            try:
                number = float(raw_ctime)
                ctime_ns = (int(number * 1_000_000_000)
                            if math.isfinite(number) else None)
            except (TypeError, ValueError, OverflowError):
                ctime_ns = None
    info["ctime_ns"] = ctime_ns
    return info


def _file_fingerprint(path, info):
    fields = {field: info.get(field) for field in _FINGERPRINT_FIELDS}
    if any(not isinstance(fields[field], int) or isinstance(fields[field], bool)
           for field in _FINGERPRINT_FIELDS):
        return None
    if any(fields[field] < 0 for field in ("dev", "ino", "size", "nlink")):
        return None
    # The fingerprint carries the full path and size: plan/execution
    # consume the manifest directly and must be able to locate and
    # re-verify the exact file without a side lookup.  This is internal
    # data; public surfaces strip it down to the file name.
    return {"path": path, "dev": fields["dev"], "ino": fields["ino"],
            "size": fields["size"], "mtime_ns": fields["mtime_ns"],
            "nlink": fields["nlink"]}


def _owned_values(value):
    if value is None:
        return []
    if isinstance(value, Mapping):
        for key in ("paths", "owned_paths", "by_path"):
            if key in value:
                nested = value[key]
                if isinstance(nested, Mapping):
                    return list(nested.keys())
                if isinstance(nested, (str, bytes, os.PathLike)):
                    return [nested]
                try:
                    return list(nested)
                except TypeError:
                    return []
        return list(value.keys())
    if isinstance(value, (str, bytes, os.PathLike)):
        return [value]
    try:
        return list(value)
    except TypeError:
        return []


def _canonical_owned(value):
    paths = set()
    invalid = []
    for raw in _owned_values(value):
        path = _canonical_path(raw)
        if path is None:
            invalid.append(raw)
        else:
            paths.add(path)
    return paths, invalid


def _digest(value):
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _paths_digest(paths):
    return _digest(sorted(paths, key=_path_key))


def _candidate_digest(candidates):
    material = []
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        fingerprint = candidate.get("fingerprint")
        material.append({
            "path": candidate.get("path"),
            "fingerprint": dict(fingerprint) if isinstance(fingerprint, Mapping)
            else fingerprint,
            "bytes": candidate.get("bytes"),
            "category": candidate.get("category"),
        })
    material.sort(key=lambda item: str(item.get("path") or ""))
    return _digest(material)


def _pattern_values(patterns):
    if patterns is None:
        return [], []
    if isinstance(patterns, str):
        # Config fields hold one pattern per line; accept that text
        # verbatim so callers can pass the setting straight through.
        patterns = [line.strip() for line in patterns.splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
    elif isinstance(patterns, (bytes, os.PathLike)):
        patterns = [patterns]
    try:
        values = list(patterns)
    except TypeError:
        values = []
    result, warnings = [], []
    for raw in values:
        value = _path_value(raw)
        if value is None:
            warnings.append("有一条排除规则无效，已忽略该条")
            continue
        result.append(value.replace("\\", "/"))
    return result, warnings


def _ignored(path, root, patterns):
    if not patterns:
        return False
    path_text = path.replace(os.sep, "/")
    basename = os.path.basename(path).replace(os.sep, "/")
    try:
        relative = os.path.relpath(path, root).replace(os.sep, "/")
    except (OSError, TypeError, ValueError):
        relative = path_text
    for pattern in patterns:
        pattern_text = pattern
        if os.path.isabs(pattern_text):
            canonical_pattern = _canonical_path(pattern_text)
            if canonical_pattern is not None:
                pattern_text = canonical_pattern.replace(os.sep, "/")
        if (fnmatch.fnmatchcase(path_text, pattern_text) or
                fnmatch.fnmatchcase(relative, pattern_text) or
                fnmatch.fnmatchcase(basename, pattern_text)):
            return True
        # A plain directory name (optionally written with a trailing
        # slash) excludes everything under that directory.
        directory = pattern_text.rstrip("/")
        if directory and "*" not in directory and "?" not in directory:
            if (relative == directory
                    or relative.startswith(directory + "/")
                    or ("/" + directory + "/") in ("/" + relative + "/")):
                return True
    return False


def _root_inputs(roots):
    if roots is None:
        return []
    if isinstance(roots, (str, bytes, os.PathLike)):
        return [roots]
    try:
        return list(roots)
    except TypeError:
        return []


def scan_orphans(roots, owned_paths, *, now=None, grace_seconds=3600,
                 max_candidates=1000, identity_reader=None,
                 protected_roots=(), ignore_patterns=(), dry_run=False,
                 mode=None):
    """Scan configured roots for unowned, old, single-link regular files.

    The walk is read-only and fail-closed.  The report is JSON-compatible and
    keeps a complete candidate list even when the count fuse trips.  ``mode``
    may be ``"dry_run"``/``"real"``; ``dry_run`` remains accepted as a clear
    convenience for callers that do not use a mode string.
    """
    if mode is not None:
        mode_text = str(mode).strip().casefold()
        dry_run = mode_text in ("dry_run", "dry-run", "preview", "report")
        if mode_text not in ("dry_run", "dry-run", "preview", "report", "real",
                             "execute", "execution"):
            mode_text = "dry_run" if dry_run else "real"
    else:
        mode_text = "dry_run" if bool(dry_run) else "real"

    current = _coerce_now(now)
    warnings = []
    if current is None:
        current = time.time()
        warnings.append("扫描时间无效，已改用当前时间")
    grace = _nonnegative_number(grace_seconds, 3600.0)
    if grace != grace_seconds:
        warnings.append("保护期设置无效，已改用默认 60 分钟")
    try:
        limit = int(max_candidates)
        if isinstance(max_candidates, bool) or limit < 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        limit = 1000
        warnings.append("每轮上限设置无效，已改用默认 1000 项")

    root_values = _root_inputs(roots)
    valid_roots = []
    invalid_roots = []
    for raw in root_values:
        root = _valid_directory(raw)
        if root is None:
            invalid_roots.append(raw)
        else:
            valid_roots.append(root)
    valid_roots = _deduplicate_roots(valid_roots)
    if invalid_roots:
        warnings.append("有扫描目录无效、不存在、不可读或受到保护")
    if not valid_roots:
        warnings.append("没有可用的扫描目录")

    owned, invalid_owned = _canonical_owned(owned_paths)
    ownership_complete = not invalid_owned
    if invalid_owned:
        warnings.append("有文件归属信息无效")

    protected, invalid_protected = _canonical_owned(protected_roots)
    if invalid_protected:
        warnings.append("有受保护目录信息无效")
    patterns, pattern_warnings = _pattern_values(ignore_patterns)
    warnings.extend(pattern_warnings)

    ownership_digest = _paths_digest(owned)
    owned_keys = {_ownership_key(path) for path in owned}
    protected_keys = {_path_key(path) for path in protected}
    candidates = []
    empty_dirs = []
    report_only = []
    identity_complete = bool(valid_roots) and ownership_complete
    identity_error = False
    seen_errors = set()

    def identity(path):
        nonlocal identity_complete, identity_error
        try:
            raw = _identity_reader_call(identity_reader, path)
        except Exception as exc:  # a permission/race/error is a safety stop
            identity_complete = False
            identity_error = True
            key = (path, type(exc).__name__)
            if key not in seen_errors:
                warnings.append("无法读取文件身份：%s" % _public_name(path))
                seen_errors.add(key)
            return None
        try:
            info = _identity_info(raw)
        except Exception as exc:
            identity_complete = False
            identity_error = True
            key = (path, type(exc).__name__)
            if key not in seen_errors:
                warnings.append("无法确认文件身份：%s" % _public_name(path))
                seen_errors.add(key)
            return None
        if info is None:
            identity_complete = False
            identity_error = True
            if path not in seen_errors:
                warnings.append("无法确认文件身份：%s" % _public_name(path))
                seen_errors.add(path)
            return None
        return info

    now_ns = int(current * 1_000_000_000)
    grace_ns = int(grace * 1_000_000_000)

    def walk(directory, root, is_root=False, directory_info=None):
        nonlocal identity_complete, identity_error
        if identity_error:
            return
        info = directory_info if directory_info is not None else identity(directory)
        if info is None:
            return
        if info.get("is_symlink") or not info.get("is_dir"):
            identity_complete = False
            identity_error = True
            warnings.append("扫描目录不是真实目录：%s" % _public_name(directory))
            return
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(list(iterator), key=lambda item: str(item.name))
        except Exception as exc:
            identity_complete = False
            identity_error = True
            warnings.append("无法读取目录：%s" % _public_name(directory))
            return

        has_entries = bool(entries)
        for entry in entries:
            if identity_error:
                return
            try:
                name = entry.name
                child = os.path.join(directory, name)
            except (OSError, TypeError, ValueError):
                identity_complete = False
                identity_error = True
                warnings.append("无法确认目录中的一个条目")
                return

            # The recycle tree is never inspected, even when a root contains it.
            if _is_recycle_bin_name(name):
                continue
            if _ignored(child, root, patterns):
                continue

            child_info = identity(child)
            if child_info is None:
                return
            canonical_child = _canonical_path(child)
            if canonical_child is None:
                identity_complete = False
                identity_error = True
                warnings.append("无法确认条目位置：%s" % _public_name(child))
                return
            if _path_key(canonical_child) != _path_key(child):
                # A custom reader must not turn a symlink alias into a regular
                # candidate; canonical path comparison is an independent gate.
                continue
            if child_info.get("is_symlink"):
                # Symlinks are visible but never descended or reported.
                continue
            if child_info.get("is_dir"):
                walk(child, root, False, child_info)
                continue
            if not child_info.get("is_file"):
                continue

            fingerprint = _file_fingerprint(child, child_info)
            if fingerprint is None:
                identity_complete = False
                identity_error = True
                warnings.append("文件身份信息不完整：%s" % _public_name(child))
                return
            if child_info["nlink"] != 1:
                # Only single-link files are candidates; hard-linked media files
                # and any anomalous link count fail the physical-delete gate.
                continue
            # Grace uses the newer of mtime/ctime: a file copied in with
            # its old mtime preserved (cp -p / rsync -a) still gets the
            # full protection period from when it arrived.  A ctime
            # implausibly far in the future is ignored rather than
            # trusted (clock disagreement must not freeze scanning).
            newest_ns = child_info["mtime_ns"]
            ctime_ns = child_info.get("ctime_ns")
            if (isinstance(ctime_ns, int)
                    and ctime_ns <= now_ns + _CTIME_FUTURE_TOLERANCE_NS):
                newest_ns = max(newest_ns, ctime_ns)
            if newest_ns > now_ns - grace_ns:
                continue
            if _ownership_key(child) in owned_keys:
                # Includes partial downloads: ``movie.mkv.!qB`` is
                # claimed by the torrent owning ``movie.mkv``.
                continue
            if _is_partial_name(name) or _is_sidecar_name(name):
                # In-progress downloads and sidecars (subtitles,
                # posters, metadata, torrent files) are listed for
                # visibility only; they never enter a deletion plan.
                # Name-only rows: this list may reach public surfaces.
                report_only.append({
                    "name": str(name),
                    "size": child_info["size"],
                    "bytes": child_info["size"],
                    "category": ("partial_file" if _is_partial_name(name)
                                 else "sidecar_file"),
                })
                continue
            candidates.append({
                "path": child,
                "fingerprint": fingerprint,
                "size": child_info["size"],
                "bytes": child_info["size"],
                "category": "orphan_file",
            })

        if (not is_root and not has_entries and
                _path_key(directory) not in protected_keys):
            empty_dirs.append({"path": directory, "category": "empty_directory"})

    if identity_complete:
        for root in valid_roots:
            if identity_error:
                break
            walk(root, root, True)

    # A blocked scan must not expose anything as deletion-authorized.  The
    # fuse case is different: its complete report is intentionally retained.
    if invalid_roots or not valid_roots:
        status = "unknown_roots"
        identity_complete = False
    elif identity_error or not identity_complete:
        status = "blocked_identity"
        candidates = []
        empty_dirs = []
        report_only = []
    elif len(candidates) + len(empty_dirs) > limit:
        status = "fuse_tripped"
        warnings.append("孤儿文件与空目录数量超过每轮上限，本轮已停止执行")
    else:
        status = "ready"

    candidates.sort(key=lambda item: _path_key(item["path"]))
    empty_dirs.sort(key=lambda item: _path_key(item["path"]))
    report_only.sort(key=lambda item: str(item["name"]).casefold())
    candidate_digest = _candidate_digest(candidates)
    execution_blocked = status != "ready"
    return {
        "status": status,
        "mode": mode_text,
        "dry_run": bool(dry_run),
        "execution_blocked": bool(execution_blocked),
        "roots": list(valid_roots),
        "candidates": candidates,
        "empty_dirs": empty_dirs,
        "candidate_count": len(candidates),
        "empty_dir_count": len(empty_dirs),
        "report_only": report_only,
        "report_only_count": len(report_only),
        "warnings": warnings,
        "identity_complete": bool(identity_complete),
        "ownership_complete": bool(ownership_complete),
        "ownership_digest": ownership_digest,
        "candidate_digest": candidate_digest,
        "max_candidates": limit,
        "grace_seconds": grace,
    }


def refresh_ownership(candidates, fresh_owned_paths):
    """Remove candidates claimed during the walk and expose a safe digest.

    ``candidates`` may be the candidate list or a full scan report.  When a
    report (or candidate rows carrying ``ownership_digest``) supplies the
    previous ownership digest, a changed topology is explicitly marked
    ``execution_blocked`` so a caller cannot continue with a stale deletion
    batch.  The returned candidate list is detached from the input.
    """
    previous_digest = None
    if isinstance(candidates, Mapping):
        previous_digest = candidates.get("ownership_digest")
        rows = candidates.get("candidates", [])
    else:
        rows = candidates
    if rows is None or isinstance(rows, (str, bytes)):
        rows = []
    try:
        rows = list(rows)
    except TypeError:
        rows = []

    if previous_digest is None:
        for row in rows:
            if isinstance(row, Mapping) and isinstance(row.get("ownership_digest"), str):
                previous_digest = row.get("ownership_digest")
                break

    fresh, invalid = _canonical_owned(fresh_owned_paths)
    fresh_digest = _paths_digest(fresh)
    kept = []
    removed = []
    warnings = []
    malformed = False
    fresh_keys = {_ownership_key(path) for path in fresh}
    for row in rows:
        if not isinstance(row, Mapping):
            malformed = True
            warnings.append("有一条候选记录无效，已保留不处理")
            kept.append(row)
            continue
        path = _canonical_path(row.get("path"))
        if path is None:
            malformed = True
            warnings.append("有一条候选记录位置无效，已保留不处理")
            kept.append(dict(row))
            continue
        if _ownership_key(path) in fresh_keys:
            removed.append(dict(row))
        else:
            kept.append(dict(row))

    digest_changed = (isinstance(previous_digest, str) and bool(previous_digest)
                      and previous_digest != fresh_digest)
    changed = bool(removed or digest_changed or invalid or malformed)
    # A newly claimed candidate is itself an ownership-topology change.  Even
    # when the caller supplied only a bare candidate list (without the prior
    # scan digest), fail closed rather than continuing with a stale batch.
    topology_changed = bool(removed or digest_changed or invalid or malformed)
    execution_blocked = bool(topology_changed)
    if invalid:
        warnings.append("复核时有文件归属信息无效")
    return {
        "status": "blocked_ownership" if execution_blocked else "ready",
        "candidates": kept,
        "remaining": kept,
        "kept": kept,
        "removed": removed,
        # Outward-facing: file names only, never full paths.  The
        # internal ``removed`` rows keep their paths for execution.
        "removed_paths": [_public_name(item.get("path")) for item in removed],
        "removed_names": [_public_name(item.get("path")) for item in removed],
        "removed_count": len(removed),
        "changed": changed,
        "digest_changed": bool(digest_changed),
        "topology_changed": topology_changed,
        "execution_blocked": execution_blocked,
        "warnings": warnings,
        "ownership_digest": fresh_digest,
        "candidate_digest": _candidate_digest(kept),
    }
