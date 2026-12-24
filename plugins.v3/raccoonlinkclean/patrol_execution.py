# -*- coding: utf-8 -*-
"""Stage 2 patrol plan persistence, review, revalidation, and execution."""
import copy
import os
import stat
import threading
import time
import uuid
from collections.abc import Mapping

from .common import _state_digest, logger
from .downloaders import query_torrents, tget
from .patrol_plan import build_plan, revalidate_plan
from .patrol_recycle import RecycleBin
from .patrol_orphans import refresh_ownership, scan_orphans
from .safety import SafetyError, is_within, validate_path


PLAN_STATE_KEY = "raccoonlinkclean_patrol_plan_v1"
PLAN_SCHEMA = 1
# Hard budget for one stage-2 plan build (ownership capture +
# plan construction).  The optimized build finishes in seconds
# at production scale; the budget only bounds pathological
# cases so a build can never occupy its thread (or, formerly,
# the patrol cycle lock) indefinitely.  On expiry the previous
# pending plan is kept and the build is retried next cycle.
PLAN_BUILD_BUDGET_SECONDS = 600


class _PlanBuildBudgetExceeded(RuntimeError):
    """One stage-2 plan build exceeded its time budget; the
    previous pending plan is kept and the build retries next
    patrol cycle instead of occupying the thread indefinitely."""



_FORBIDDEN_SCAN_ROOT = "/vol3"


def _canonical_path(value):
    try:
        return os.path.realpath(os.path.abspath(os.path.expanduser(str(value))))
    except (OSError, TypeError, ValueError):
        return ""


def _is_forbidden_path(value):
    """Hard guard: /vol3 is never scanned, purged, or file-operated on."""
    for candidate in (str(value or ""), _canonical_path(value)):
        if not candidate:
            continue
        normalized = os.path.normcase(os.path.abspath(candidate))
        if normalized == _FORBIDDEN_SCAN_ROOT or normalized.startswith(
                _FORBIDDEN_SCAN_ROOT + os.sep):
            return True
    return False


def _path_within(path, root, include_root=True):
    try:
        path_key = os.path.normcase(_canonical_path(path))
        root_key = os.path.normcase(_canonical_path(root))
        common = os.path.commonpath((path_key, root_key))
    except (OSError, TypeError, ValueError):
        return False
    if common != root_key:
        return False
    return include_root or path_key != root_key


def _path_depth(path):
    return len([part for part in _canonical_path(path).split(os.sep) if part])


def _lexical_within(path, root):
    """Component-wise lexical containment, no filesystem access.

    Same convention as linkage detect: exact ``is_within``
    equivalence for the normal case is established by the caller
    via the directory-chain check; anything unusual falls back
    to the realpath check."""
    if not path or not root:
        return False
    if isinstance(path, str) and isinstance(root, str) \
            and path.startswith(root + os.sep) \
            and "/../" not in path and "/./" not in path \
            and not path.endswith("/.."):
        return True
    target = os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))
    base = os.path.normcase(os.path.abspath(os.path.expanduser(str(root))))
    if target == base:
        return False
    return target.startswith(base + os.sep)


def _chain_ok(directory, root, cache):
    """True when every existing component of ``directory`` below
    the canonical ``root`` is a non-symlink directory and the
    chain is unbroken — the exact condition under which
    ``validate_path`` accepts a path under that root and lexical
    joins agree with realpath.  Verdicts are cached per directory
    for one capture pass, so a torrent tree pays one lstat per
    directory, not per file (mirrors linkage detect)."""
    if directory == root:
        return True
    cached = cache.get(directory)
    if cached is not None:
        return cached
    parent = os.path.dirname(directory)
    if parent == directory or not _lexical_within(directory, root):
        cache[directory] = False
        return False
    if not _chain_ok(parent, root, cache):
        cache[directory] = False
        return False
    try:
        mode = os.lstat(directory).st_mode
    except FileNotFoundError:
        # Missing intermediate directory: validate_path continues
        # past ENOENT components and realpath agrees lexically.
        cache[directory] = True
        return True
    except OSError:
        cache[directory] = False
        return False
    ok = stat.S_ISDIR(mode)
    cache[directory] = ok
    return ok

class PatrolExecutionMixin:
    """Isolated Stage 2 patrol queue. Does not reuse linkage approvals."""

    @staticmethod
    def _empty_patrol_plan_state():
        return {"schema_version": PLAN_SCHEMA, "pending": None,
                "history": [], "inflight": None}

    def _patrol_plan_build_lock(self):
        lock = getattr(self, "_patrol_plan_build_lock_value", None)
        if lock is None:
            lock = threading.Lock()
            self._patrol_plan_build_lock_value = lock
        return lock

    def _patrol_plan_save_lock(self):
        lock = getattr(self, "_patrol_plan_save_lock_value", None)
        if lock is None:
            lock = threading.Lock()
            self._patrol_plan_save_lock_value = lock
        return lock

    def _load_patrol_plan_state(self):
        if getattr(self, "_patrol_plan_state_loaded", False):
            return copy.deepcopy(self._patrol_plan_state_value)
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            return self._empty_patrol_plan_state()
        # Only the raw read happens under the state lock; digest
        # and deepcopy of the (formerly unbounded) plan state run
        # outside it so other subsystems are not stalled.
        with lock:
            if getattr(self, "_patrol_plan_state_loaded", False):
                return copy.deepcopy(self._patrol_plan_state_value)
            try:
                raw = self.get_data(PLAN_STATE_KEY)
            except Exception as exc:
                self._patrol_plan_state_conflict = True
                logger.error("浣熊 读取巡逻待删计划失败: %s", type(exc).__name__)
                raw = None
                persisted_digest = _state_digest(None)
            else:
                persisted_digest = None  # computed outside the lock
        if persisted_digest is None:
            persisted_digest = _state_digest(raw)
        if raw is None:
            state = self._empty_patrol_plan_state()
        elif not isinstance(raw, dict) or raw.get("schema_version") != PLAN_SCHEMA:
            self._patrol_plan_state_conflict = True
            logger.error("浣熊 巡逻待删计划格式无效，停止执行")
            state = self._empty_patrol_plan_state()
        else:
            state = copy.deepcopy(raw)
            if (not isinstance(state.get("history"), list)
                    or (state.get("pending") is not None
                        and not isinstance(state.get("pending"), dict))
                    or (state.get("inflight") is not None
                        and not isinstance(state.get("inflight"), dict))):
                self._patrol_plan_state_conflict = True
                logger.error("浣熊 巡逻待删计划状态损坏，停止执行")
                state = self._empty_patrol_plan_state()
        with lock:
            if not getattr(self, "_patrol_plan_state_loaded", False):
                self._patrol_plan_state_persisted_digest = persisted_digest
                self._patrol_plan_state_value = copy.deepcopy(state)
                self._patrol_plan_state_loaded = True
                return copy.deepcopy(state)
            return copy.deepcopy(self._patrol_plan_state_value)

    def _save_patrol_plan_state(self, state):
        if getattr(self, "_dry_run", True):
            return False
        lock = getattr(self, "_state_lock", None)
        if (lock is None or getattr(self, "_state_conflict", False)
                or getattr(self, "_patrol_plan_state_conflict", False)):
            return False
        # Deepcopy + digest outside any lock.  Saves serialize on
        # a dedicated plan-save lock; the shared state lock is
        # held only for the external-modification check and the
        # in-memory pointer swap.  save_data serialization runs
        # under the plan-save lock alone, never the state lock.
        snapshot = copy.deepcopy(state)
        snapshot["schema_version"] = PLAN_SCHEMA
        snapshot_digest = _state_digest(snapshot)
        with self._patrol_plan_save_lock():
            if getattr(self, "_state_conflict", False) or getattr(
                    self, "_patrol_plan_state_conflict", False):
                return False
            with lock:
                try:
                    current = self.get_data(PLAN_STATE_KEY)
                except Exception as exc:
                    self._patrol_plan_state_conflict = True
                    logger.error("浣熊 校验待删计划状态失败: %s",
                                 type(exc).__name__)
                    return False
            if _state_digest(current) != getattr(
                    self, "_patrol_plan_state_persisted_digest", None):
                self._patrol_plan_state_conflict = True
                logger.error("浣熊 检测到待删计划被外部修改，停止执行")
                return False
            try:
                self.save_data(PLAN_STATE_KEY, snapshot)
            except Exception as exc:
                logger.error("浣熊 保存待删计划失败: %s", type(exc).__name__)
                return False
            with lock:
                self._patrol_plan_state_value = copy.deepcopy(snapshot)
                self._patrol_plan_state_persisted_digest = snapshot_digest
                self._patrol_plan_state_loaded = True
            return True

    def _configured_patrol_download_roots(self):
        # Patrol destructive file operations are scoped strictly to roots from
        # MoviePilot's directory settings; legacy plugin path fallbacks do not
        # grant traversal or deletion authority.  /vol3 is hard-refused even
        # when an MP directory points at it.
        try:
            entries = self._mp_directory_entries()
        except Exception:
            return []
        roots = set()
        for entry in entries or []:
            if not isinstance(entry, Mapping) or not entry.get("download_path"):
                continue
            raw = entry["download_path"]
            if _is_forbidden_path(raw):
                logger.warning("浣熊 巡逻拒绝使用 /vol3 下载目录：%s", raw)
                continue
            roots.add(_canonical_path(raw))
        return sorted(root for root in roots if root)

    def _configured_patrol_client_counts(self):
        try:
            from app.sdk.services import DownloaderHelper
            helper = DownloaderHelper()
            getter = getattr(helper, "get_configs", None)
            if not callable(getter):
                return None
            configs = getter() or {}
        except Exception:
            return None
        counts = {"qB": [], "TR": []}
        for name, config in configs.items():
            kind = str(self._tget(config, "type", default="") or "").casefold()
            if "qbittorrent" in kind:
                counts["qB"].append(str(name))
            elif "transmission" in kind:
                counts["TR"].append(str(name))
        return counts

    def _capture_patrol_ownership(self, rows, source_reports, deadline=None):
        """Normalize rows and build the ownership snapshot.

        Two different failures are kept apart:

        - *Coverage* incomplete (a configured downloader unreadable, more
          than one configured client per kind, no MP download roots, state
          conflict): ownership topology is unknown as a whole, so no plan
          items are produced at all.
        - *Single torrent* incomplete (save root outside MP directories,
          empty/unreadable file list, symlink file, non-bool wanted): only
          that row is downgraded (``ownership_complete=False`` -> file
          actions forced to preserve-files/task-only in the plan).  It must
          never poison the whole plan.

        Cost shape (0.9.124.3): per distinct save root one realpath,
        per distinct directory one cached chain verdict, per file one
        lstat.  Lexical joins under a symlink-free chain agree with
        realpath/validate_path exactly (same convention as linkage
        detect); any unusual shape (alias save root, symlink
        component, unreadable component) falls back to the exact
        realpath + validate_path checks for that file.  With
        ``deadline`` the capture raises _PlanBuildBudgetExceeded
        instead of running unbounded.
        """
        roots = self._configured_patrol_download_roots()
        if (getattr(self, "_state_conflict", False)
                or getattr(self, "_path_root_errors", False)):
            return [], {"by_path": {}, "by_inode": {}, "complete": False,
                        "coverage_complete": False}
        by_path = {}
        by_inode = {}
        normalized_rows = []
        coverage_complete = bool(roots) and all(
            source_reports.get(kind, {}).get("status") in ("read", "disabled")
            and not source_reports.get(kind, {}).get("budget_exhausted")
            for kind in ("qB", "TR"))
        configured = self._configured_patrol_client_counts()
        if configured is not None:
            selected = getattr(self, "_patrol_last_downloaders", {}) or {}
            for kind, names in configured.items():
                if len(names) > 1:
                    coverage_complete = False
                elif names:
                    selected_name, selected_instance = selected.get(kind, (None, None))
                    if selected_instance is None or selected_name not in names \
                            or source_reports.get(kind, {}).get("status") != "read":
                        coverage_complete = False
        if any(report.get("status") == "read" and report.get("budget_exhausted")
               for report in source_reports.values()):
            coverage_complete = False
        for source, report in source_reports.items():
            if report.get("status") not in ("read", "disabled") \
                    or report.get("budget_exhausted"):
                name, instance = (getattr(self, "_patrol_last_downloaders", {})
                                  .get(source, (None, None)))
                if instance is not None:
                    coverage_complete = False
        # Hoisted once: _patrol_state() deep-copies the whole patrol
        # ledger (including the classification report); calling it
        # per row was quadratic at production scale.
        waits = self._patrol_state().get("waits", {})
        if not isinstance(waits, dict):
            waits = {}
        chain_cache = {}
        root_cache = {}

        def root_info(root):
            """(allowed_root, canonical_root, alias_free) per save root."""
            cached = root_cache.get(root)
            if cached is not None:
                return cached
            lexical_root = os.path.normcase(os.path.abspath(
                os.path.expanduser(str(root))))
            canonical_root = os.path.normcase(os.path.realpath(lexical_root))
            alias_free = lexical_root == canonical_root
            allowed_root = None
            for candidate in roots:
                if lexical_root == candidate or (
                        _lexical_within(lexical_root, candidate)
                        and _chain_ok(lexical_root, candidate, chain_cache)):
                    allowed_root = candidate
                    break
                if is_within(root, candidate, include_root=True):
                    allowed_root = candidate
                    break
            info = (allowed_root, canonical_root, alias_free, lexical_root)
            root_cache[root] = info
            return info

        for index, observed in enumerate(rows):
            if deadline is not None and index % 128 == 0 \
                    and time.monotonic() >= deadline:
                raise _PlanBuildBudgetExceeded(
                    f"ownership capture budget exceeded at row {index}")
            # Shallow copy: only top-level keys are overwritten;
            # nested snapshot structures are read-only here.  The
            # former per-row deepcopy copied every file_entries /
            # trackers list again.
            row = dict(observed)
            source = str(row.get("kind") or row.get("source") or "")
            torrent_hash = str(row.get("hash") or row.get("torrent_hash") or "")
            owner_id = f"{source}:{torrent_hash}"
            root = row.get("save_root") or ""
            if source == "orphan" and row.get("orphan_candidate"):
                normalized_rows.append(self._normalize_orphan_row(row))
                continue
            if source == "empty_dir" and row.get("empty_dir_candidate"):
                normalized_rows.append(self._normalize_empty_dir_row(row))
                continue
            allowed_root = None
            canonical_root = ""
            alias_free = False
            lexical_root = ""
            if root:
                allowed_root, canonical_root, alias_free, lexical_root = \
                    root_info(root)
            entries = row.get("file_entries")
            row_complete = True
            if not allowed_root or not root:
                row_complete = False
            if not isinstance(entries, list) or not entries:
                row_complete = False
                entries = entries if isinstance(entries, list) else []
            if row.get("manifest_complete") is not True:
                row_complete = False
            manifest = []
            manifest_complete = row_complete
            for entry in entries:
                rel = entry.get("name") if isinstance(entry, dict) else None
                if not isinstance(rel, str) or not rel or os.path.isabs(rel) \
                        or "\\" in rel or any(part in ("", ".", "..")
                                             for part in rel.split("/")):
                    manifest_complete = False
                    row_complete = False
                    continue
                if not root:
                    manifest_complete = False
                    row_complete = False
                    continue
                parts = rel.split("/")
                path = os.path.join(lexical_root, *parts)
                canonical_join = os.path.join(canonical_root, *parts)
                directory = os.path.dirname(canonical_join)
                chain_clean = _chain_ok(directory, canonical_root,
                                        chain_cache)
                try:
                    info = os.lstat(path)
                except FileNotFoundError:
                    info = None
                except OSError:
                    info = False
                if chain_clean and info is not False and not (
                        info is not None and stat.S_ISLNK(info.st_mode)):
                    # Symlink-free chain + non-symlink final
                    # component: lexical canonical form and the
                    # validate_path verdict agree with the exact
                    # realpath checks.
                    canonical = os.path.normcase(canonical_join)
                    valid = bool(allowed_root) and alias_free and _chain_ok(
                        os.path.dirname(path), allowed_root, chain_cache)
                    if allowed_root and not alias_free:
                        try:
                            validate_path(path, allowed_root,
                                          include_root=False)
                            valid = True
                        except (SafetyError, OSError, ValueError):
                            valid = False
                else:
                    canonical = os.path.normcase(os.path.realpath(path))
                    valid = False
                    if allowed_root:
                        try:
                            validate_path(path, allowed_root,
                                          include_root=False)
                            valid = True
                        except (SafetyError, OSError, ValueError):
                            valid = False
                # Path ownership is registered even for a downgraded row, so
                # another torrent sharing this path is still seen as shared.
                by_path.setdefault(canonical, set()).add(owner_id)
                if not allowed_root:
                    continue
                if not valid:
                    manifest_complete = False
                    row_complete = False
                    continue
                if info is None:
                    # Missing files remain owners in the path snapshot.
                    continue
                if info is False:
                    manifest_complete = False
                    row_complete = False
                    continue
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    manifest_complete = False
                    row_complete = False
                    continue
                fingerprint = {
                    "path": canonical, "dev": int(info.st_dev),
                    "ino": int(info.st_ino), "size": int(info.st_size),
                    "mtime_ns": int(getattr(info, "st_mtime_ns",
                                             int(info.st_mtime * 1_000_000_000))),
                    "nlink": int(info.st_nlink),
                }
                if not isinstance(entry.get("wanted"), bool):
                    manifest_complete = False
                    row_complete = False
                    continue
                if entry.get("wanted"):
                    manifest.append(fingerprint)
                inode_key = f"{info.st_dev}:{info.st_ino}"
                by_inode.setdefault(inode_key, set()).add(owner_id)
            if not manifest_complete:
                row_complete = False
            row["source"] = source
            row["source_name"] = getattr(self, "_patrol_last_downloaders", {}) \
                .get(source, (None, None))[0] or row.get("source_name") or ""
            row["torrent_hash"] = torrent_hash
            row["torrent_name"] = row.get("name") or row.get("torrent_name") \
                or "未知种子"
            row["owner_id"] = owner_id
            row["fingerprint_manifest"] = manifest
            row["fingerprints_complete"] = manifest_complete
            row["files_readable"] = manifest_complete
            row["ownership_complete"] = row_complete
            categories = []
            if row.get("paused"):
                categories.append("paused_protected")
            tracker = row.get("tracker") if isinstance(row.get("tracker"), dict) else {}
            if tracker.get("status") == "account_issue":
                categories.append("account_issue")
            files = row.get("files") if isinstance(row.get("files"), dict) else {}
            file_status = files.get("status", "unknown")
            if file_status in ("full_missing", "partial_missing", "unknown"):
                categories.append(file_status)
            tracker_status = tracker.get("status", "unknown")
            if tracker_status in ("normal", "unregistered", "down", "error", "unknown"):
                categories.append(tracker_status)
            if row.get("dead_site"):
                categories.append("dead_site")
            if row.get("duplicate"):
                categories.append("duplicate")
            if row.get("crossseeding"):
                categories.append("crossseeding")
            if self._patrol_sweeper_owns(source, torrent_hash):
                categories.append("sweeper_in_progress")
            row["categories"] = categories
            row["category"] = next((value for value in (
                "duplicate", "crossseeding", "partial_missing",
                "full_missing", "dead_site", "unregistered")
                if value in categories), "")
            row["tracker_hosts"] = [
                host for host in {self._patrol_host(tracker_entry)
                                  for tracker_entry in row.get("trackers", [])} if host]
            row["wait_first_seen"] = dict(row.get("wait_first_seen") or {})
            row["site_rules"] = str(getattr(self, "_patrol_site_rules", "") or "")
            row["sweeper_in_progress"] = "sweeper_in_progress" in categories
            for category_name in ("full_missing", "unregistered", "dead_site"):
                wait_row = waits.get(f"{source}:{torrent_hash}:{category_name}")
                if isinstance(wait_row, dict):
                    row["wait_first_seen"][category_name] = wait_row.get("first_seen")
            # wait_ready (including dead_site maturity written by the patrol
            # layer) is consumed as-is by the plan layer.
            row["wait_ready"] = copy.deepcopy(row.get("wait_ready") or {})
            normalized_rows.append(row)
        ownership = {
            "by_path": {key: sorted(value) for key, value in by_path.items()},
            "by_inode": {key: sorted(value) for key, value in by_inode.items()},
            "complete": coverage_complete,
            "coverage_complete": coverage_complete,
        }
        return normalized_rows, ownership

    def _normalize_orphan_row(self, row):
        """Join an orphan candidate's path into its fingerprint and verify
        the file on disk still matches; a stale orphan loses its category
        instead of entering the plan."""
        path = str(row.get("path") or row.get("file_path") or "")
        manifest = row.get("fingerprint_manifest")
        if not isinstance(manifest, list) or not manifest:
            files = row.get("files")
            fingerprints = []
            if isinstance(files, Mapping):
                fingerprints = files.get("fingerprints") or []
            manifest = fingerprints if isinstance(fingerprints, list) else []
        if not manifest and isinstance(row.get("fingerprint"), Mapping):
            manifest = [dict(row["fingerprint"])]
        normalized_manifest = []
        for entry in manifest:
            if not isinstance(entry, Mapping):
                continue
            fingerprint = dict(entry)
            entry_path = str(fingerprint.get("path")
                             or fingerprint.get("file_path") or path or "")
            if entry_path:
                fingerprint["path"] = os.path.normcase(
                    os.path.realpath(os.path.abspath(entry_path)))
                path = path or fingerprint["path"]
            normalized_manifest.append(fingerprint)
        complete = bool(normalized_manifest) and all(
            fingerprint.get("path") for fingerprint in normalized_manifest)
        if complete:
            for fingerprint in normalized_manifest:
                try:
                    info = os.lstat(fingerprint["path"])
                except OSError:
                    complete = False
                    break
                actual = {
                    "dev": int(info.st_dev), "ino": int(info.st_ino),
                    "size": int(info.st_size),
                    "mtime_ns": int(getattr(
                        info, "st_mtime_ns",
                        int(info.st_mtime * 1_000_000_000))),
                    "nlink": int(info.st_nlink),
                }
                if (stat.S_ISLNK(info.st_mode)
                        or not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or any(fingerprint.get(field) != actual[field]
                               for field in actual)):
                    complete = False
                    break
        row["source"] = "orphan"
        row["source_name"] = "孤儿扫描"
        row["torrent_hash"] = str(row.get("torrent_hash") or row.get("hash")
                                  or ("orphan:" + _state_digest(
                                      {"path": path})[:32] if path else ""))
        row["torrent_name"] = (row.get("torrent_name") or row.get("name")
                               or os.path.basename(path) or "孤儿文件")
        row["path"] = path
        row["bytes"] = sum(int(fp.get("size") or 0)
                           for fp in normalized_manifest)
        row["fingerprint_manifest"] = normalized_manifest
        row["fingerprints_complete"] = complete
        row["files_readable"] = complete
        row["ownership_complete"] = complete
        row["manifest_complete"] = complete
        row["categories"] = ["orphan_file"] if complete else []
        row["category"] = "orphan_file" if complete else ""
        row["orphan_stale"] = not complete
        row["wait_ready"] = {}
        row["tracker_hosts"] = []
        row["tags"] = []
        row["paused"] = False
        return row

    def _normalize_empty_dir_row(self, row):
        """Verify an empty-directory candidate against disk right now.

        Complete only when the directory still exists as a real (non-
        symlink) directory, its fingerprint matches, it is still empty
        including hidden entries, and it sits strictly inside its scan
        root without being a scan/library/excluded root itself.  A stale
        candidate loses its category instead of entering the plan.
        """
        path = str(row.get("path") or row.get("file_path") or "")
        manifest = row.get("fingerprint_manifest")
        if not isinstance(manifest, list) or len(manifest) != 1 \
                or not isinstance(manifest[0], Mapping):
            manifest = []
        fingerprint = dict(manifest[0]) if manifest else {}
        if path:
            fingerprint["path"] = os.path.normcase(
                os.path.realpath(os.path.abspath(path)))
            path = fingerprint["path"]
        complete = bool(path and fingerprint)
        if complete and _is_forbidden_path(path):
            complete = False
        if complete:
            root = str(row.get("save_root") or "")
            if not root or not _path_within(path, root, include_root=False):
                complete = False
        if complete:
            # Never a scan root, library root, or excluded subtree.
            roots = self._orphan_scan_roots()
            if not any(_path_within(path, item, include_root=False)
                       for item in roots):
                complete = False
            elif any(_path_within(path, item, include_root=True)
                     for item in self._orphan_effective_excludes()):
                complete = False
        if complete:
            try:
                info = os.lstat(path)
            except OSError:
                complete = False
            else:
                actual = {
                    "dev": int(info.st_dev), "ino": int(info.st_ino),
                    "size": int(info.st_size),
                    "mtime_ns": int(getattr(
                        info, "st_mtime_ns",
                        int(info.st_mtime * 1_000_000_000))),
                    "nlink": int(info.st_nlink),
                }
                if (stat.S_ISLNK(info.st_mode)
                        or not stat.S_ISDIR(info.st_mode)
                        or any(fingerprint.get(field) != actual[field]
                               for field in actual)):
                    complete = False
        if complete:
            try:
                with os.scandir(path) as iterator:
                    if next(iterator, None) is not None:
                        complete = False
            except OSError:
                complete = False
        row["source"] = "empty_dir"
        row["source_name"] = "孤儿扫描"
        row["torrent_hash"] = str(row.get("torrent_hash") or row.get("hash")
                                  or ("empty:" + _state_digest(
                                      {"path": path})[:32] if path else ""))
        row["torrent_name"] = (row.get("torrent_name") or row.get("name")
                               or os.path.basename(path) or "空目录")
        row["path"] = path
        row["bytes"] = 0
        row["fingerprint_manifest"] = [fingerprint] if fingerprint else []
        row["fingerprints_complete"] = complete
        row["files_readable"] = complete
        row["ownership_complete"] = complete
        row["manifest_complete"] = complete
        row["categories"] = ["empty_directory"] if complete else []
        row["category"] = "empty_directory" if complete else ""
        row["empty_dir_stale"] = not complete
        row["wait_ready"] = {}
        row["tracker_hosts"] = []
        row["tags"] = []
        row["paused"] = False
        return row

    def _patrol_sweeper_owns(self, source, torrent_hash):
        state = getattr(self, "_state", {}) or {}
        pending_key = "pending_verify_qb" if source == "qB" else "pending_verify"
        pending = state.get(pending_key, {})
        if isinstance(pending, dict) and torrent_hash in pending:
            return True
        for queue_name in ("pending_approval", "record_pending_review"):
            queue = state.get(queue_name, [])
            if not isinstance(queue, list):
                continue
            for item in queue:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or item.get("operation_type") or "")
                item_hash = str(item.get("hash") or item.get("torrent_hash") or "")
                if (kind in ("record", "torrent-record", "sweep-record")
                        and item_hash == torrent_hash
                        and str(item.get("source") or source) == source):
                    return True
        inflight = state.get("inflight_actions", {})
        if isinstance(inflight, dict):
            for action in inflight.values():
                if not isinstance(action, dict):
                    continue
                entries = action.get("items")
                entries = entries if isinstance(entries, list) else [action.get("item", action)]
                for item in entries:
                    if isinstance(item, dict) and str(
                            item.get("hash") or item.get("torrent_hash") or "") == torrent_hash:
                        return True
        return False

    @staticmethod
    def _patrol_host(tracker):
        from urllib.parse import urlsplit
        if isinstance(tracker, dict):
            value = tracker.get("url") or tracker.get("announce") or tracker.get("tracker")
        else:
            value = None
        try:
            parsed = urlsplit(str(value or ""))
            return (parsed.hostname or "").strip(".").casefold()
        except (TypeError, ValueError):
            return ""

    def _patrol_plan_settings(self):
        return {
            "action_defaults": copy.deepcopy(
                getattr(self, "_patrol_action_defaults", {}) or {}),
            "auto_enabled": copy.deepcopy(getattr(self, "_patrol_auto", {}) or {}),
            "site_exclusions": str(getattr(self, "_patrol_site_rules", "") or ""),
            "site_wait_rules": str(getattr(self, "_patrol_site_rules", "") or ""),
            "extra_protected_tags": str(
                getattr(self, "_patrol_extra_protected_tags", "") or ""),
            "global_wait_days": {
                "unregistered": getattr(self, "_patrol_wait_unregistered_days", 2),
                "full_missing": getattr(self, "_patrol_wait_full_missing_days", 1),
            },
        }

    @staticmethod
    def _plan_id(plan):
        stable = copy.deepcopy(plan)
        stable.pop("created_at", None)
        return _state_digest(stable)

    @staticmethod
    def _display_name(value):
        import ntpath
        import re
        text = str(value or "未知种子").replace("/", "\\")
        text = ntpath.basename(text).strip() or "未知种子"
        if re.fullmatch(r"(?i)[a-f0-9]{32,64}", text):
            return "种子"
        return text[:160]

    def _make_patrol_plan(self, rows, ownership, item_actions=None, auto=False):
        return build_plan(rows, ownership, self._patrol_plan_settings(),
                          item_actions=item_actions or {}, auto=auto,
                          ready_categories=None, now=time.time())

    def _patrol_execution_inflight(self):
        state = self._load_patrol_plan_state()
        return isinstance(state.get("inflight"), dict)

    def _public_patrol_plan(self, state=None):
        # recovery_required must reflect the stored inflight marker
        # in every branch: with no pending plan (or only a dry-run
        # preview) the marker still needs its human-review entry on
        # the detail page, so it cannot be reported only alongside
        # a pending plan.
        stored_recovery = False
        if state is None and getattr(self, "_dry_run", True):
            preview = getattr(self, "_patrol_plan_preview", None)
            state = {"pending": preview} if isinstance(preview, dict) else {}
            try:
                stored_recovery = bool(
                    self._load_patrol_plan_state().get("inflight"))
            except Exception:
                stored_recovery = False
        else:
            state = state or self._load_patrol_plan_state()
        recovery_required = stored_recovery or bool(
            isinstance(state, dict) and state.get("inflight"))
        pending = state.get("pending") if isinstance(state, dict) else None
        if not isinstance(pending, dict) or not isinstance(
                pending.get("plan"), dict):
            state_history = state.get("history", []) if isinstance(state, dict) else []
            orphan_report = getattr(self, "_patrol_orphan_report", {}) or {}
            return {"confirmation": "", "items": [], "impact": {},
                    "warnings": [], "config_valid": True,
                    "plan_status": "building" if getattr(
                        self, "_patrol_plan_building", False) else "not_ready",
                    "building": bool(getattr(
                        self, "_patrol_plan_building", False)),
                    "recovery_required": recovery_required,
                    "history": self._public_patrol_history(state_history),
                "orphan_summary": {
                    "status": orphan_report.get("status", "not_scanned"),
                    "candidate_count": orphan_report.get("candidate_count", 0),
                    "empty_dir_count": orphan_report.get("empty_dir_count", 0),
                    "empty_dirs": [{"name": os.path.basename(item.get("path", "")),
                                    "category": item.get("category")}
                                   for item in orphan_report.get("empty_dirs", [])],
                    "execution_blocked": bool(orphan_report.get("execution_blocked", True))},

                    "dry_run": self._dry_run}
        plan = pending.get("plan") or {}
        public_ids = pending.get("public_ids") or {}
        # Slim pending carries owner display names directly;
        # legacy pending (older builds) carried full rows.
        owner_names = dict(pending.get("owner_names") or {})
        if not owner_names:
            for row in pending.get("rows", []):
                if isinstance(row, dict):
                    owner_names[f"{row.get('source')}:{row.get('torrent_hash')}"] = (
                        row.get("torrent_name") or "其他任务")
        items = []
        for item in plan.get("items", []):
            if not isinstance(item, dict):
                continue
            items.append({
                "id": public_ids.get(item.get("id"), ""),
                "name": self._display_name(item.get("torrent_name")),
                "source": item.get("source_name") or item.get("source") or "下载器",
                "category": item.get("category"), "reason": item.get("reason"),
                "action": item.get("action"),
                "selected_action": item.get("selected_action",
                                            item.get("action")),
                "system_default_action": item.get("system_default_action"),
                "available_actions": item.get("available_actions", []),
                "owners": sorted({owner_names.get(owner, "其他任务")
                                  for owner in item.get("owners", [])}),
                "expected_bytes": item.get("expected_bytes", 0),
                "file_count": item.get("file_count", 0),
                "warning": item.get("warning") or "",
            })
        row_names = dict(owner_names)
        for item in plan.get("items", []):
            if isinstance(item, dict) and item.get("id"):
                row_names.setdefault(item["id"],
                                     item.get("torrent_name") or "未知种子")
        for row in pending.get("rows", []):
            if isinstance(row, dict):
                row_names[f"{row.get('source')}:{row.get('torrent_hash')}"] = (
                    row.get("torrent_name") or "未知种子")
        public_warnings = []
        for warning in plan.get("warnings", []):
            if not isinstance(warning, dict):
                continue
            clean = {key: value for key, value in warning.items()
                     if key not in ("item_id", "torrent_hash", "path")}
            internal_id = warning.get("item_id")
            if internal_id:
                clean["name"] = row_names.get(internal_id, "未知种子")
            public_warnings.append(clean)
        orphan_report = getattr(self, "_patrol_orphan_report", {}) or {}
        orphan_summary = {"status": orphan_report.get("status", "not_scanned"),
                          "candidate_count": orphan_report.get("candidate_count", 0),
                          "empty_dir_count": orphan_report.get("empty_dir_count", 0),
                          "empty_dirs": [{"name": os.path.basename(item.get("path", "")),
                                          "category": item.get("category")}
                                         for item in orphan_report.get("empty_dirs", [])],
                          "execution_blocked": bool(orphan_report.get("execution_blocked", True))}
        return {"confirmation": pending.get("confirmation") or "",
                "plan_status": pending.get("status") or "pending",
                "building": bool(getattr(self, "_patrol_plan_building", False)),
                "items": items, "impact": copy.deepcopy(plan.get("impact", {})),
                "orphan_summary": orphan_summary,
                "warnings": public_warnings,
                "history": self._public_patrol_history(
                    state.get("history", []) if isinstance(state, dict) else []),
                "config_errors": copy.deepcopy(plan.get("config_errors", [])),
                "config_valid": bool(plan.get("config_valid", False)),
                "recovery_required": recovery_required,
                "dry_run": bool(self._dry_run)}

    @staticmethod
    def _public_patrol_history(history):
        output = []
        for entry in history if isinstance(history, list) else []:
            if not isinstance(entry, dict):
                continue
            output.append({key: value for key, value in entry.items()
                           if key not in ("item_id", "torrent_hash", "path",
                                          "rollback_errors",
                                          "fingerprint_manifest")})
        return output[-20:]

    def _patrol_classified_directory_entries(self):
        """MP directory entries with kind: video / music / adult."""
        try:
            entries = self._mp_directory_entries() or []
        except Exception:
            entries = []
        adult_pick = str(getattr(self, "_adult_directory_pick", "") or "")
        classified = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            item = dict(entry)
            kind = str(item.get("kind") or "").strip().casefold()
            name = str(item.get("name") or item.get("key") or "").strip()
            media_type = str(item.get("media_type") or "").strip()
            if kind not in ("video", "music", "adult"):
                if (adult_pick and str(item.get("key") or "") == adult_pick) \
                        or name.casefold() in ("成人", "adult"):
                    kind = "adult"
                elif media_type == "音乐" or name.casefold() in ("音乐", "music"):
                    kind = "music"
                else:
                    kind = "video"
            item["kind"] = kind
            classified.append(item)
        return classified

    def _orphan_scan_enabled(self):
        # Config patrol_orphan_scan_enabled (production default off, wired
        # in __init__/ui into _patrol_orphan_scan_enabled).  A missing
        # attribute (legacy/test objects) keeps the previous behaviour;
        # an explicit false turns scanning off entirely.
        value = getattr(self, "_patrol_orphan_scan_enabled", True)
        if isinstance(value, str):
            return value.strip().casefold() not in ("", "0", "false", "no", "off")
        return bool(value)

    def _orphan_scan_exclude_paths(self):
        raw = getattr(self, "_patrol_orphan_scan_excludes", "")
        if isinstance(raw, (list, tuple, set)):
            lines = [str(item) for item in raw]
        else:
            lines = str(raw or "").splitlines()
        paths = []
        for line in lines:
            text = line.strip()
            if text and not text.startswith("#"):
                canonical = _canonical_path(text)
                if canonical and canonical not in paths:
                    paths.append(canonical)
        return paths

    def _orphan_scan_roots(self):
        """Filtered orphan scan roots.

        Only video-kind MP download directories plus explicitly configured
        extra roots.  Music/adult directories never enter, /vol3 is hard
        refused (MP or extra, including symlink aliases into it), extra
        roots may not overlap a library root, be the filesystem root or
        another over-wide ancestor, or be a symlink alias.  Nested roots
        keep the most specific (child) root.  User excludes
        (patrol_orphan_scan_excludes, one path per line) drop roots inside
        the excluded subtree.  The enabled switch gates scanning itself in
        _run_orphan_scan; root computation stays available for recycle-bin
        purge and already-approved orphan execution.
        """
        warnings = []

        def reject(raw, reason):
            message = f"孤儿扫描根已拒绝（{reason}）：{raw}"
            warnings.append(message)
            logger.warning("浣熊 %s", message)

        entries = self._patrol_classified_directory_entries()
        library_paths = [_canonical_path(entry["library_path"])
                         for entry in entries if entry.get("library_path")]
        library_paths = [path for path in library_paths if path]
        download_paths = [_canonical_path(entry["download_path"])
                          for entry in entries if entry.get("download_path")]
        download_paths = [path for path in download_paths if path]
        non_video_downloads = [
            _canonical_path(entry["download_path"]) for entry in entries
            if entry.get("download_path") and entry.get("kind") != "video"]
        non_video_downloads = [path for path in non_video_downloads if path]
        excludes = self._orphan_scan_exclude_paths()

        def excluded(path):
            return any(_path_within(path, item, include_root=True)
                       for item in excludes)

        def valid_dir(path):
            try:
                info = os.lstat(path)
            except OSError:
                return False
            return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)

        roots = []
        for entry in entries:
            if entry.get("kind") != "video":
                continue
            raw = entry.get("download_path")
            if not raw:
                continue
            if _is_forbidden_path(raw):
                reject(raw, "/vol3 禁区，永不扫描")
                continue
            root = _canonical_path(raw)
            if not root or any(part.startswith(".") and part.endswith("-recycle-bin")
                   for part in root.split(os.sep)):
                reject(raw, "路径无效或是回收桶目录")
                continue
            if any(_path_within(root, library, include_root=True)
                   for library in library_paths):
                reject(raw, "下载目录位于媒体库目录内")
                continue
            if excluded(root):
                reject(raw, "命中排除清单")
                continue
            if not valid_dir(root):
                reject(raw, "目录不存在或不可读")
                continue
            roots.append(root)

        extra = str(getattr(self, "_patrol_orphan_extra_roots", "") or "")
        extra_roots = [line.strip() for line in extra.splitlines()
                       if line.strip() and not line.lstrip().startswith("#")]
        for raw in extra_roots:
            if _is_forbidden_path(raw):
                reject(raw, "/vol3 禁区，永不扫描")
                continue
            absolute = os.path.abspath(os.path.expanduser(raw))
            root = _canonical_path(raw)
            if not root or os.path.normcase(absolute) != os.path.normcase(root):
                reject(raw, "符号链接别名不接受")
                continue
            if _path_depth(root) <= 1:
                reject(raw, "路径过宽")
                continue
            if any(part.startswith(".") and part.endswith("-recycle-bin")
                   for part in root.split(os.sep)):
                reject(raw, "回收桶目录")
                continue
            if any(_path_within(root, library, include_root=True)
                   or _path_within(library, root, include_root=True)
                   for library in library_paths):
                reject(raw, "与媒体库目录重叠")
                continue
            if any(_path_within(download, root, include_root=False)
                   for download in download_paths):
                reject(raw, "是下载目录的上级目录，范围过宽")
                continue
            if any(_path_within(root, download, include_root=True)
                   or _path_within(download, root, include_root=True)
                   for download in non_video_downloads):
                reject(raw, "与音乐或成人下载目录重叠")
                continue
            if excluded(root):
                reject(raw, "命中排除清单")
                continue
            if not valid_dir(root):
                reject(raw, "目录不存在或不可读")
                continue
            roots.append(root)

        # Nested roots: keep the most specific (deepest) root only.
        kept = []
        for root in sorted(set(roots), key=lambda item: (-_path_depth(item), item)):
            if any(_path_within(kept_root, root, include_root=True)
                   for kept_root in kept):
                continue
            kept.append(root)
        self._patrol_orphan_scan_warnings = warnings
        return sorted(kept)

    def _orphan_effective_excludes(self):
        """Subtrees never walked: user excludes plus every library root."""
        paths = list(self._orphan_scan_exclude_paths())
        for entry in self._patrol_classified_directory_entries():
            library = entry.get("library_path")
            if library:
                canonical = _canonical_path(library)
                if canonical and canonical not in paths:
                    paths.append(canonical)
        return paths

    @staticmethod
    def _exclude_ignore_patterns(paths):
        patterns = []
        for path in paths:
            escaped = (path.replace("[", "[[]").replace("]", "[]]")
                       .replace("*", "[*]").replace("?", "[?]"))
            patterns.append(escaped)
        return patterns

    def _orphan_owned_paths(self):
        owned = []
        for row in getattr(self, "_patrol_last_rows", []) or []:
            root = row.get("save_root") or ""
            for entry in row.get("file_entries", []) or []:
                if not isinstance(entry, dict) or not entry.get("name"):
                    continue
                owned.append(os.path.join(root, *str(entry["name"]).split("/")))
        state = getattr(self, "_state", {}) or {}
        for ledger_key, fields in (("links", ("dl", "lib")),
                                   ("music_album_map", ("src", "view")),
                                   ("music_base_map", ("src", "view")),
                                   ("adult_links", ("dl", "lib"))):
            ledger = state.get(ledger_key, {})
            if isinstance(ledger, Mapping):
                for item in ledger.values():
                    if isinstance(item, Mapping):
                        owned.extend(item.get(field) for field in fields
                                     if item.get(field))
        return owned

    def _run_orphan_scan(self):
        if not self._orphan_scan_enabled():
            report = {"status": "disabled", "candidates": [], "empty_dirs": [],
                      "candidate_count": 0, "empty_dir_count": 0,
                      "execution_blocked": True, "roots": [],
                      "warnings": ["孤儿文件扫描已关闭（patrol_orphan_scan_enabled）"]}
            self._patrol_orphan_report = copy.deepcopy(report)
            self._patrol_orphan_rows = []
            return report
        roots = self._orphan_scan_roots()
        scan_warnings = list(getattr(self, "_patrol_orphan_scan_warnings", []))
        report = scan_orphans(
            roots, self._orphan_owned_paths(), now=time.time(),
            grace_seconds=int(getattr(self, "_patrol_orphan_grace_minutes", 60)) * 60,
            max_candidates=int(getattr(self, "_patrol_orphan_max_candidates", 1000)),
            protected_roots=[row.get("save_root") for row in
                             getattr(self, "_patrol_last_rows", []) or []
                             if row.get("save_root")],
            ignore_patterns=self._exclude_ignore_patterns(
                self._orphan_effective_excludes()),
            dry_run=getattr(self, "_dry_run", True))
        if scan_warnings:
            report.setdefault("warnings", []).extend(scan_warnings)
        # Defence in depth: an excluded or forbidden candidate never
        # survives, whatever the scanner returned.
        excludes = self._orphan_effective_excludes()
        report["candidates"] = [
            candidate for candidate in report.get("candidates", [])
            if not _is_forbidden_path(candidate.get("path"))
            and not any(_path_within(candidate.get("path"), item,
                                     include_root=True) for item in excludes)]
        report["candidate_count"] = len(report["candidates"])
        report["empty_dirs"] = [
            item for item in report.get("empty_dirs", [])
            if not _is_forbidden_path(item.get("path"))
            and not any(_path_within(item.get("path"), excluded,
                                     include_root=True)
                        for excluded in excludes)
            and any(_path_within(item.get("path"), root, include_root=False)
                    for root in roots)]
        report["empty_dir_count"] = len(report["empty_dirs"])
        # Re-read both downloader manifests after the filesystem walk; a file
        # claimed while scanning must not survive into the plan as an orphan.
        self._run_patrol_cycle(now=time.time())
        fresh_rows, fresh_ownership = self._capture_patrol_ownership(
            getattr(self, "_patrol_last_rows", []) or [],
            getattr(self, "_patrol_last_sources", {}) or {})
        refreshed = refresh_ownership(report, self._orphan_owned_paths())
        # Orphans need complete identity: coverage incomplete, or any single
        # torrent whose file list is unknown, blocks orphan execution (the
        # normal plan still downgrades only that torrent).
        identity_incomplete = (
            not fresh_ownership.get("complete")
            or any(row.get("ownership_complete") is False
                   for row in fresh_rows
                   if row.get("source") != "orphan"))
        if identity_incomplete or refreshed.get("execution_blocked"):
            report["status"] = "blocked_identity" if identity_incomplete \
                else "blocked_ownership"
            report["execution_blocked"] = True
            report["ownership_refresh"] = {key: value for key, value in refreshed.items()
                                            if key not in ("candidates", "kept", "removed")}
            report.setdefault("warnings", []).append(
                "遍历后所有权核对发生变化或不完整；本轮孤儿文件不进入待删计划")
            report["candidates"] = refreshed.get("remaining", report.get("candidates", []))
            report["candidate_count"] = len(report["candidates"])
        else:
            report["candidates"] = refreshed.get("remaining", report.get("candidates", []))
            report["candidate_count"] = len(report["candidates"])
            report["ownership_digest"] = refreshed.get("ownership_digest")
            report["candidate_digest"] = refreshed.get("candidate_digest")
        self._patrol_orphan_report = copy.deepcopy(report)
        orphan_rows = []
        for candidate in report.get("candidates", []):
            path = candidate.get("path")
            if not path:
                continue
            digest = _state_digest({"path": path})[:32]
            fingerprint = dict(candidate.get("fingerprint") or {})
            fingerprint["path"] = path
            containing_root = next(
                (root for root in roots
                 if _path_within(path, root, include_root=False)), "")
            orphan_rows.append({
                "source": "orphan", "kind": "orphan", "source_name": "孤儿扫描",
                "torrent_hash": "orphan:" + digest,
                "hash": "orphan:" + digest,
                "torrent_name": os.path.basename(path),
                "name": os.path.basename(path), "path": path,
                "bytes": candidate.get("bytes", fingerprint.get("size", 0)),
                "category": "orphan_file", "categories": ["orphan_file"],
                "reason": "扫描根内未被任务或媒体库硬链接认领的文件",
                "files": {"fingerprints": [dict(fingerprint)]},
                "fingerprint": dict(fingerprint),
                "fingerprint_manifest": [dict(fingerprint)],
                "fingerprints_complete": True, "wait_ready": {},
                "tracker_hosts": [], "tags": [], "paused": False,
                "manifest_complete": True, "save_root": containing_root,
                "file_entries": [], "orphan_candidate": True,
            })
        # Q4: empty directories enter the same pending plan as manual-only
        # delete_empty_dir items (never automatic).  Fingerprint is taken
        # now and re-verified at plan build and again before rmdir.
        for item in report.get("empty_dirs", []):
            path = item.get("path")
            if not path:
                continue
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                continue
            fingerprint = {
                "path": path, "dev": int(info.st_dev),
                "ino": int(info.st_ino), "size": int(info.st_size),
                "mtime_ns": int(getattr(
                    info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))),
                "nlink": int(info.st_nlink),
            }
            digest = _state_digest({"path": path})[:32]
            containing_root = next(
                (root for root in roots
                 if _path_within(path, root, include_root=False)), "")
            if not containing_root:
                continue
            orphan_rows.append({
                "source": "empty_dir", "kind": "empty_dir",
                "source_name": "孤儿扫描",
                "torrent_hash": "empty:" + digest,
                "hash": "empty:" + digest,
                "torrent_name": os.path.basename(path),
                "name": os.path.basename(path), "path": path,
                "bytes": 0,
                "category": "empty_directory",
                "categories": ["empty_directory"],
                "reason": "扫描范围内确认无任何文件（含隐藏文件）的空目录；"
                          "只能人工确认删除，永不自动",
                "files": {"fingerprints": [dict(fingerprint)]},
                "fingerprint": dict(fingerprint),
                "fingerprint_manifest": [dict(fingerprint)],
                "fingerprints_complete": True, "wait_ready": {},
                "tracker_hosts": [], "tags": [], "paused": False,
                "manifest_complete": True, "save_root": containing_root,
                "file_entries": [], "empty_dir_candidate": True,
            })
        self._patrol_orphan_rows = orphan_rows if report.get("status") == "ready" else []
        return report

    def api_patrol_orphans(self):
        report = copy.deepcopy(getattr(self, "_patrol_orphan_report", {
            "status": "not_scanned", "candidates": [], "empty_dirs": [],
            "warnings": [], "execution_blocked": True}))
        public = {key: value for key, value in report.items()
                  if key not in ("roots", "ownership_digest", "candidate_digest")}
        public["candidates"] = [{
            "name": os.path.basename(item.get("path", "")),
            "bytes": item.get("bytes", 0), "category": item.get("category")
        } for item in report.get("candidates", [])]
        public["empty_dirs"] = [{"name": os.path.basename(item.get("path", "")),
                                 "category": item.get("category")}
                                for item in report.get("empty_dirs", [])]
        return {"success": True, "message": "", "data": public}

    def _collect_patrol_plan_input(self, deadline=None):
        # Shallow list copies: capture shallow-copies each row and
        # never mutates nested snapshot structures, so the former
        # whole-snapshot deepcopy (thousands of rows with file
        # entries) is unnecessary.
        rows = list(getattr(self, "_patrol_last_rows", []) or [])
        rows.extend(getattr(self, "_patrol_orphan_rows", []) or [])
        sources = dict(getattr(self, "_patrol_last_sources", {}) or {})
        normalized, ownership = self._capture_patrol_ownership(
            rows, sources, deadline=deadline)
        for row in normalized:
            categories = list(row.get("categories", []))
            category = next((value for value in (
                "empty_directory", "orphan_file", "duplicate",
                "crossseeding", "partial_missing",
                "full_missing", "dead_site", "unregistered")
                if value in categories), "")
            row["category"] = category
            row["reason"] = self._patrol_plan_reason(row, category)
        return normalized, ownership

    @staticmethod
    def _patrol_plan_reason(row, category):
        if category == "empty_directory":
            return ("扫描范围内确认无任何文件（含隐藏文件）的空目录；"
                    "只能人工确认删除，永不自动")
        if category == "orphan_file":
            return "扫描范围内未发现对应任务，且硬链接/身份检查通过；文件将先放入回收桶"
        if row.get("paused"):
            return "暂停任务受到保护，不进入待删计划"
        if row.get("tracker", {}).get("status") == "account_issue":
            return "站点提示账号或 passkey 问题，此类任务不会清理"
        reasons = {
            "full_missing": "wanted 文件均已确认缺失且已满等待期",
            "partial_missing": "wanted 文件部分缺失或大小不符，仅供人工确认",
            "unregistered": "全部站点确认种子不存在且已满等待期",
            "dead_site": "站点域名连续两次 DNS 确认失败且已宕机满 30 天",
            "duplicate": "检测到内容路径与种子名相同的重复任务，仅人工处理",
            "crossseeding": "同目录有其他任务正常做种，本任务站点已确认不存在，仅人工处理",
        }
        return reasons.get(category, "巡逻分类尚未确认")

    def _patrol_plan_payload(self, *, item_actions=None, auto=False,
                             deadline=None):
        rows, ownership = self._collect_patrol_plan_input(deadline=deadline)
        plan = build_plan(rows, ownership, self._patrol_plan_settings(),
                          item_actions=item_actions or {}, auto=auto,
                          ready_categories=None, now=time.time())
        if ownership.get("coverage_complete", ownership.get("complete")) is not True:
            # Coverage unknown as a whole: no items, but config errors
            # (including invalid-regex line numbers) and warnings from the
            # plan layer stay visible instead of being masked.
            plan["items"] = []
            plan["warnings"] = [{
                "message": "所有权信息不完整，无法建立安全计划"
            }] + list(plan.get("warnings", []))
            plan["impact"] = {"torrent_count": 0, "file_count": 0,
                              "expected_bytes": 0,
                              "warning_count": len(plan["warnings"])}
        return plan, rows, ownership

    @staticmethod
    def _plan_public_ids(plan):
        return {item["id"]: uuid.uuid4().hex for item in plan.get("items", [])}

    @staticmethod
    def _plan_owner_names(plan, rows):
        """Display names for owners referenced by plan items only.

        The persisted pending plan no longer carries the full rows
        + ownership snapshot (unbounded at production scale); the
        public view only ever needed owner display names."""
        wanted = set()
        for item in plan.get("items", []):
            if isinstance(item, dict):
                wanted.update(item.get("owners", []) or [])
        names = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            owner_id = f"{row.get('source')}:{row.get('torrent_hash')}"
            if owner_id in wanted:
                names[owner_id] = row.get("torrent_name") or "其他任务"
        return names

    def _stage2_refresh_manual_plan(self, persist=True, _input=None):
        """Single-flight plan refresh.

        Concurrent callers serialize on the build lock instead of
        each running a full ownership capture + plan build (the
        former rebuild storm: patrol thread plus API handlers all
        building at once, none finishing).  Read-only GET paths
        never call this; refresh is triggered by the patrol cycle
        (and the post-execution rebuild), one build at a time.
        """
        with self._patrol_plan_build_lock():
            self._patrol_plan_building = True
            try:
                return self._stage2_refresh_manual_plan_locked(persist, _input)
            finally:
                self._patrol_plan_building = False

    def _stage2_refresh_manual_plan_locked(self, persist=True, _input=None):
        started = time.monotonic()
        deadline = started + PLAN_BUILD_BUDGET_SECONDS
        try:
            if _input is not None:
                rows, ownership = _input
                plan = build_plan(rows, ownership,
                                  self._patrol_plan_settings(),
                                  item_actions={}, auto=False,
                                  ready_categories=None, now=time.time())
                if ownership.get("coverage_complete",
                                 ownership.get("complete")) is not True:
                    plan["items"] = []
                    plan["warnings"] = [{
                        "message": "所有权信息不完整，无法建立安全计划"
                    }] + list(plan.get("warnings", []))
                    plan["impact"] = {
                        "torrent_count": 0, "file_count": 0,
                        "expected_bytes": 0,
                        "warning_count": len(plan["warnings"])}
            else:
                plan, rows, ownership = self._patrol_plan_payload(
                    auto=False, deadline=deadline)
        except _PlanBuildBudgetExceeded:
            logger.warning(
                "浣熊 巡逻待删计划构建超出 %.0f 秒预算，本轮保留上一份计划，"
                "下一轮巡逻重试", PLAN_BUILD_BUDGET_SECONDS)
            state = self._load_patrol_plan_state()
            return state.get("pending") or {}
        built_at = time.monotonic()
        previous_pending = None
        if persist and not getattr(self, "_dry_run", True):
            previous_pending = self._load_patrol_plan_state().get("pending")
        if (plan.get("config_valid") is not False
                and isinstance(previous_pending, dict)
                and isinstance(previous_pending.get("plan"), dict)):
            previous_plan = previous_pending["plan"]
            refreshed = revalidate_plan(previous_plan, rows, ownership,
                                        settings=self._patrol_plan_settings())
            selected = {item.get("id"): item.get("action")
                        for item in refreshed.get("kept", [])
                        if item.get("selected_by_user")}
            if selected:
                plan = build_plan(rows, ownership, self._patrol_plan_settings(),
                                  item_actions=selected, manually_confirmed=True,
                                  auto=False, now=time.time())
        # Slim pending: plan items + fingerprints + owner display
        # names only.  Rows/ownership stay in the in-memory input
        # cache for action re-selection; execution always
        # recollects and revalidates against live state, so the
        # persisted snapshot is never a safety input.
        pending = {"plan": plan,
                   "owner_names": self._plan_owner_names(plan, rows),
                   "confirmation": self._plan_id(plan),
                   "public_ids": self._plan_public_ids(plan),
                   "status": "config_error"
                   if plan.get("config_valid") is False else "pending",
                   "updated_at": time.time()}
        self._patrol_plan_input_cache = {
            "confirmation": pending["confirmation"],
            "rows": rows, "ownership": ownership}
        if getattr(self, "_dry_run", True) or not persist:
            self._patrol_plan_preview = pending
            logger.info(
                "浣熊 巡逻待删计划预览构建完成：%d 项，构建 %.2f 秒",
                len(plan.get("items", [])), built_at - started)
            return pending
        state = self._load_patrol_plan_state()
        old_pending = state.get("pending")
        state["pending"] = pending
        saved = self._save_patrol_plan_state(state)
        logger.info(
            "浣熊 巡逻待删计划构建完成：%d 项，构建 %.2f 秒，落盘 %.2f 秒%s",
            len(plan.get("items", [])), built_at - started,
            time.monotonic() - built_at, "" if saved else "（落盘失败）")
        new_count = len(pending.get("plan", {}).get("items", []))
        old_count = (len(old_pending.get("plan", {}).get("items", []))
                     if isinstance(old_pending, dict) else 0)
        if (saved and pending.get("status") != "config_error"
                and new_count and new_count > old_count
                and getattr(self, "_notify_enabled", False)):
            self._record_event(
                "patrol", "巡逻待确认",
                f"新增 {new_count - old_count} 项，共 {new_count} 项等你确认")
            self._save_state()
            self._notify("浣熊 · 巡逻待确认",
                         f"新增 {new_count - old_count} 项巡逻待确认；"
                         "请打开插件详情查看原因与处理方式。")
        return pending

    def _linkage_recycle_roots(self):
        """MP directory roots that may hold a linkage recycle bin.

        Linkage twins can sit on either side of a pair, so with
        ``linkage_recycle_enabled`` on, bins may exist under the
        download or library root of any video/music/adult pair.
        Only the bin's own manifest registry is ever read there
        (purge_expired), never a tree scan; /vol3 is hard-refused
        (linkage files there are never recycled). Switch off
        returns no roots, keeping purge scope exactly as before.
        """
        if not getattr(self, "_linkage_recycle_enabled", False):
            return []
        pairs = []
        for getter in ("_video_pairs", "_music_pairs"):
            try:
                pairs.extend(getattr(self, getter)() or [])
            except Exception:
                continue
        try:
            adult = self._adult_pair()
        except Exception:
            adult = None
        if adult:
            pairs.append(adult)
        adult_roots = (getattr(self, "_adult_download_root", ""),
                       getattr(self, "_adult_library_root", ""))
        if all(adult_roots):
            pairs.append(adult_roots)
        roots = []
        for pair in pairs:
            for raw in pair or ():
                if not raw:
                    continue
                # Lexical /vol3 check first: refuse without resolving
                # (touching) that tree; _is_forbidden_path then only
                # has to catch symlink aliases from outside it.
                lexical = os.path.normcase(os.path.abspath(
                    os.path.expanduser(str(raw))))
                if lexical == "/vol3" or lexical.startswith(
                        "/vol3" + os.sep) or _is_forbidden_path(raw):
                    continue
                root = _canonical_path(raw)
                if (not root or root in roots
                        or any(part.startswith(".") and part.endswith("-recycle-bin")
                   for part in root.split(os.sep))):
                    continue
                try:
                    info = os.lstat(root)
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode) \
                        and not stat.S_ISLNK(info.st_mode):
                    roots.append(root)
        return sorted(roots)

    def _purge_patrol_recycle_bins(self):
        """Expire recycle-bin files, behind the read-only safety gate.

        Never runs in dry-run / read-only state, never while a recovery
        marker is outstanding (those files need human review first), and
        only traverses the filtered scan roots (video MP download dirs +
        validated extra roots; never /vol3, music, or adult dirs) plus,
        when linkage recycling is enabled, the MP pair roots that may
        hold a linkage bin (manifest registry only, still never /vol3).
        The bin itself only purges manifest-registered files.
        """
        if getattr(self, "_dry_run", True) or not self._side_effects_allowed():
            return {"success": False, "skipped": True,
                    "reason": "试运行或只读保护状态下不清理回收桶"}
        state = self._load_patrol_plan_state()
        inflight = state.get("inflight")
        if isinstance(inflight, dict) and inflight:
            return {"success": False, "skipped": True,
                    "recovery_required": inflight.get("phase") == "recovery_required",
                    "reason": "有未完成或待人工复核的执行标记，回收桶到期清理已暂停"}
        retention = int(getattr(self, "_patrol_recycle_retention_days", 7) or 7)
        summary = {"success": True, "items": 0, "bytes": 0, "errors": []}
        purge_roots = list(self._orphan_scan_roots())
        for root in self._linkage_recycle_roots():
            if root not in purge_roots:
                purge_roots.append(root)
        for root in purge_roots:
            try:
                result = RecycleBin(root).purge_expired(retention_days=retention)
                summary["items"] += int(result.get("items") or 0)
                summary["bytes"] += int(result.get("bytes") or 0)
                if not result.get("success"):
                    summary["success"] = False
                    summary["errors"].extend(result.get("errors", []))
                    logger.warning("浣熊 回收桶到期清理有错误：%s", result.get("errors", []))
            except Exception as exc:
                summary["success"] = False
                summary["errors"].append(type(exc).__name__)
                logger.warning("浣熊 回收桶到期清理失败：%s", type(exc).__name__)
        return summary

    def _stage3_after_patrol(self):
        return self._run_orphan_scan()

    def _stage2_after_patrol(self):
        started = time.monotonic()
        self._stage3_after_patrol()
        if self._patrol_execution_inflight():
            self._recover_patrol_inflight()
            if self._patrol_execution_inflight():
                return
        if getattr(self, "_dry_run", True) or getattr(self, "_state_conflict", False):
            result = self._stage2_refresh_manual_plan(persist=False)
            logger.info("浣熊 巡逻计划阶段完成（预览）：%.2f 秒",
                        time.monotonic() - started)
            return result
        self._purge_patrol_recycle_bins()
        # One ownership capture serves both the auto plan and,
        # when nothing was auto-executed, the manual plan; the
        # former code captured twice per cycle.
        deadline = time.monotonic() + PLAN_BUILD_BUDGET_SECONDS
        try:
            auto_plan, rows, ownership = self._patrol_plan_payload(
                auto=True, deadline=deadline)
        except _PlanBuildBudgetExceeded:
            logger.warning(
                "浣熊 巡逻计划构建超出 %.0f 秒预算，本轮保留上一份计划，"
                "下一轮巡逻重试", PLAN_BUILD_BUDGET_SECONDS)
            return None
        if auto_plan.get("config_valid") and auto_plan.get("items"):
            self._execute_patrol_plan(auto_plan, auto=True)
            # Recollect after any automatic removals so the manual queue is built
            # from the new downloader state and ownership topology.
            self._run_patrol_cycle(now=time.time())
            result = self._stage2_refresh_manual_plan(persist=True)
        else:
            result = self._stage2_refresh_manual_plan(
                persist=True, _input=(rows, ownership))
        logger.info("浣熊 巡逻计划阶段完成：%.2f 秒",
                    time.monotonic() - started)
        return result

    def _ensure_patrol_plan(self):
        """Read-only pending lookup for GET paths.

        Never builds: a missing plan means the patrol cycle has
        not produced one yet (or a build is in flight), and the
        caller reports that state instead of synchronously
        running a full ownership capture inside the request —
        the former behaviour let concurrent page loads each run
        a full rebuild and starve the patrol thread's own build.
        """
        if getattr(self, "_dry_run", True):
            preview = getattr(self, "_patrol_plan_preview", None)
            return preview if isinstance(preview, dict) else {}
        state = self._load_patrol_plan_state()
        pending = state.get("pending")
        return pending if isinstance(pending, dict) else {}

    def _find_downloader_instance(self, kind, source_name=""):
        qb_name, qb, tr_name, tr = self._downloaders()
        if kind == "qB":
            if source_name and source_name != qb_name:
                return None
            return qb
        if kind == "TR":
            if source_name and source_name != tr_name:
                return None
            return tr
        return None

    def _plan_action(self, plan, public_item_id, action):
        if getattr(self, "_dry_run", True) or not self._side_effects_allowed():
            return {"success": False, "message": "试运行或安全保护状态下不能确认待删计划"}
        state = self._load_patrol_plan_state()
        pending = state.get("pending")
        if not isinstance(pending, dict) or pending.get("confirmation") != plan:
            return {"success": False, "message": "待删计划已变化，请刷新页面后重新选择"}
        reverse = {value: key for key, value in pending.get("public_ids", {}).items()}
        internal_id = reverse.get(public_item_id)
        if not internal_id:
            return {"success": False, "message": "待删项目不存在，请刷新页面"}
        current = pending.get("plan", {})
        item = next((row for row in current.get("items", [])
                     if row.get("id") == internal_id), None)
        if not item or action not in item.get("available_actions", []):
            return {"success": False, "message": "所选动作不可用"}
        if item.get("action") == "preserve_shared":
            return {"success": False, "message": "该项目存在共用文件，不能更改为删除文件"}
        item_actions = {row["id"]: row["action"] for row in current.get("items", [])
                        if row.get("selected_by_user")}
        item_actions[internal_id] = action
        # Rebuild input: in-memory cache from the build that
        # produced this plan (exact same snapshot), legacy
        # persisted rows/ownership for plans written by older
        # builds, or a fresh collect after a restart.  Execution
        # revalidates against live state either way.
        cache = getattr(self, "_patrol_plan_input_cache", None)
        if isinstance(cache, dict) \
                and cache.get("confirmation") == pending.get("confirmation"):
            rows, ownership = cache.get("rows", []), cache.get("ownership", {})
        elif isinstance(pending.get("rows"), list) \
                and isinstance(pending.get("ownership"), dict):
            rows, ownership = pending["rows"], pending["ownership"]
        else:
            rows, ownership = self._collect_patrol_plan_input()
        updated = build_plan(rows, ownership,
                             self._patrol_plan_settings(), item_actions=item_actions,
                             manually_confirmed=True, auto=False, now=time.time())
        updated["confirmation"] = self._plan_id(updated)
        pending.pop("rows", None)
        pending.pop("ownership", None)
        pending.update({"plan": updated, "confirmation": updated["confirmation"],
                        "owner_names": self._plan_owner_names(updated, rows),
                        "public_ids": self._plan_public_ids(updated),
                        "updated_at": time.time()})
        self._patrol_plan_input_cache = {
            "confirmation": updated["confirmation"],
            "rows": rows, "ownership": ownership}
        state["pending"] = pending
        if not self._save_patrol_plan_state(state):
            return {"success": False, "message": "待删计划保存失败，执行已暂停"}
        return {"success": True, "data": self._public_patrol_plan(state)}

    def api_patrol_pending(self):
        pending = self._ensure_patrol_plan()
        return {"success": True, "message": "",
                "data": self._public_patrol_plan({"pending": pending})}

    def api_patrol_select_action(self, item_id: str = "", action: str = "",
                                 confirmation: str = ""):
        result = self._plan_action(confirmation, item_id, action)
        # _plan_action 内部结果只有 success+message 或
        # success+data 两键，API 边界补齐三键信封。
        return {"success": bool(result.get("success")),
                "message": result.get("message") or "",
                "data": result.get("data")}

    def api_patrol_reject_plan(self, confirmation: str = ""):
        if getattr(self, "_dry_run", True) or not self._side_effects_allowed():
            return {"success": False, "message": "试运行或安全保护状态下不能修改待删计划",
                    "data": None}
        state = self._load_patrol_plan_state()
        pending = state.get("pending")
        if not isinstance(pending, dict) or pending.get("confirmation") != confirmation:
            return {"success": False, "message": "待删计划已变化，请刷新页面",
                    "data": None}
        # Rejecting the pending plan never clears an inflight /
        # recovery_required marker; that needs the recovery entry.
        state["pending"] = None
        if not self._save_patrol_plan_state(state):
            return {"success": False, "message": "取消待删计划失败", "data": None}
        return {"success": True, "message": "待删计划已取消；没有执行删除",
                "data": None}

    def api_patrol_approve_plan(self, confirmation: str = ""):
        if getattr(self, "_dry_run", True) or not self._side_effects_allowed():
            return {"success": False, "message": "试运行或安全保护状态下不能执行待删计划",
                    "data": None}
        state = self._load_patrol_plan_state()
        pending = state.get("pending")
        if state.get("inflight"):
            return {"success": False, "message": "上一批计划有未完成动作，需要先人工复核",
                    "data": None}
        if not isinstance(pending, dict) or pending.get("confirmation") != confirmation:
            return {"success": False, "message": "待删计划已变化，请刷新页面重新确认",
                    "data": None}
        plan = pending.get("plan", {})
        result = self._execute_patrol_plan(plan, auto=False,
                                           stored_state=state, pending=pending)
        if result.get("success"):
            state = self._load_patrol_plan_state()
            state["pending"] = None
            # Inflight is owned by the executor/recovery path; a
            # recovery_required marker must never be cleared here.
            self._save_patrol_plan_state(state)
        elif result.get("executed") and not result.get("recovery_required"):
            # Partial success: rebuild the queue from current state so the
            # remaining items are what the user sees and re-approves.
            self._run_patrol_cycle(now=time.time())
            self._stage2_refresh_manual_plan(persist=True)
        # _execute_patrol_plan 内部结果带 executed/results 等
        # 额外键（内部调用方与测试依赖），API 边界收进 data，
        # 信封恰好三键。
        return {"success": bool(result.get("success")),
                "message": result.get("message") or "",
                "data": {key: value for key, value in result.items()
                         if key not in ("success", "message")}}

    def _execute_patrol_plan(self, plan, auto=False, stored_state=None, pending=None):
        """Execute a plan item by item.

        Each item is its own transaction: move files to the recycle bin
        (file actions), then remove the torrent task (orphans have no
        task).  A single item failure is recorded and the batch continues;
        already-succeeded items are never rolled back because a later item
        failed.  Only the failing item's own move is rolled back, unless
        task membership is unknown or rollback itself fails — then a
        recovery_required marker is kept for human review and is never
        cleared by this method's tail.
        """
        if (not self._side_effects_allowed() or getattr(self, "_dry_run", True)
                or plan.get("config_valid") is False):
            return {"success": False, "executed": 0,
                    "message": "计划无效或插件当前处于只读保护"}
        if auto and any((item.get("action") != item.get("system_default_action")
                         and not (item.get("action") == "preserve_shared"
                                  and item.get("warning")))
                        or item.get("action") == "permanent_delete"
                        or item.get("action") == "delete_empty_dir"
                        or item.get("category") == "empty_directory"
                        or item.get("source") in ("orphan", "empty_dir")
                        for item in plan.get("items", [])):
            return {"success": False, "executed": 0,
                    "message": "自动执行只允许类别默认动作"}
        self._run_patrol_cycle(now=time.time())
        rows, ownership = self._collect_patrol_plan_input()
        verdict = revalidate_plan(plan, rows, ownership,
                                  settings=self._patrol_plan_settings())
        if verdict.get("abort"):
            return {"success": False, "executed": 0,
                    "aborted": True, "discarded": verdict.get("discarded", []),
                    "message": verdict.get("reason")}
        if stored_state is None:
            stored_state = self._load_patrol_plan_state()
        kept = verdict.get("kept", [])
        results = []
        recovery_items = []
        stored_state["inflight"] = {
            "item_ids": [item.get("id") for item in kept],
            "phase": "executing", "started_at": time.time(),
            "auto": bool(auto), "recovery_items": []}
        if kept and not self._save_patrol_plan_state(stored_state):
            return {"success": False, "executed": 0,
                    "message": "执行意图未能持久化"}
        for item in kept:
            result = self._execute_patrol_item(item, auto=auto)
            recovery = result.pop("recovery_item", None)
            if recovery:
                recovery_items.append(recovery)
            results.append(result)
            # Persist progress so a crash leaves an accurate marker.
            progress_state = self._load_patrol_plan_state()
            progress_state["inflight"] = {
                "item_ids": [entry.get("id") for entry in kept
                             if entry.get("id") not in
                             {done.get("item_id") for done in results}],
                "completed_ids": [done.get("item_id") for done in results],
                "phase": "recovery_required" if recovery_items else "executing",
                "recovery_items": copy.deepcopy(recovery_items),
                "started_at": time.time(), "auto": bool(auto)}
            self._save_patrol_plan_state(progress_state)
        success = bool(kept) and len(results) == len(kept) \
            and all(result.get("success") for result in results)
        history_state = self._load_patrol_plan_state()
        if results:
            history_state["history"] = (history_state.get("history", [])
                                         + copy.deepcopy(results))[-300:]
        if recovery_items:
            history_state["inflight"] = {
                "phase": "recovery_required",
                "item_ids": [entry.get("item_id") for entry in recovery_items],
                "recovery_items": copy.deepcopy(recovery_items),
                "started_at": time.time(), "auto": bool(auto)}
            self._save_patrol_plan_state(history_state)
        else:
            history_state["inflight"] = None
            self._save_patrol_plan_state(history_state)
        self._forget_executed_orphans(results)
        if results:
            message = self._patrol_execution_notice(results)
            done = sum(1 for r in results if r.get("success"))
            self._record_event(
                "patrol", "巡逻已处理",
                (message or f"执行 {done}/{len(results)} 项")[:200])
            self._save_state()
            if message and not auto:
                self._notify("浣熊 · 巡逻处理", message)
        public_results = []
        for result in results:
            public_results.append({key: value for key, value in result.items()
                                   if key not in ("item_id", "torrent_hash", "path",
                                                  "rollback_errors",
                                          "fingerprint_manifest")})
        public_discarded = [{key: value for key, value in item.items()
                             if key not in ("id", "item_id", "torrent_hash", "path")}
                            for item in verdict.get("discarded", [])]
        return {"success": success, "executed": sum(1 for result in results
                                                    if result.get("success")),
                "recovery_required": bool(recovery_items),
                "discarded": public_discarded, "results": public_results,
                "message": "计划执行完成" if success else "计划部分或全部未执行，请检查详情"}

    def _execute_patrol_item(self, item, auto=False):
        """One item transaction; failures are returned, never raised."""
        base = {"item_id": item.get("id"),
                "name": self._display_name(item.get("torrent_name")),
                "category": item.get("category"),
                "action": item.get("action"),
                "selected_action": item.get("selected_action",
                                            item.get("action")),
                "auto": bool(auto), "completed_at": time.time(), "bytes": 0}
        if not self._side_effects_allowed():
            return {**base, "success": False, "task_removed": False,
                    "reason": "插件进入只读或停用状态"}
        if item.get("action") == "delete_empty_dir" \
                or item.get("category") == "empty_directory" \
                or item.get("source") == "empty_dir":
            return self._execute_empty_dir_item(item, base, auto=auto)
        is_orphan = item.get("source") == "orphan"
        file_action = item.get("action") in ("recycle_files", "permanent_delete")
        if is_orphan and not file_action:
            return {**base, "success": False, "task_removed": False,
                    "reason": "孤儿文件只能移入回收桶或永久删除"}
        moved_entry = None
        if file_action:
            prepared = self._prepare_patrol_recycle(item)
            if not prepared.get("success"):
                result = {**base, "success": False, "task_removed": False,
                          "reason": prepared.get("reason", "回收桶事务失败")}
                if prepared.get("rollback_errors"):
                    result["recovery_required"] = True
                    result["rollback_errors"] = prepared["rollback_errors"]
                    result["recovery_item"] = self._recovery_entry(
                        item, prepared.get("manifest", []),
                        "回收桶事务回滚失败")
                return result
            moved_entry = prepared
            base["bytes"] = sum(entry.get("bytes", 0)
                                for entry in moved_entry["manifest"])
        if is_orphan:
            # No downloader task exists; the file transaction is the item.
            result = {**base, "success": True, "task_removed": False,
                      "reason": "孤儿文件已移入回收桶"}
        else:
            result = {**base, **self._remove_patrol_task(item)}
            result.update({key: base[key] for key in
                           ("item_id", "name", "category", "action",
                            "selected_action", "auto", "completed_at",
                            "bytes")})
        if not result.get("success"):
            if moved_entry is not None:
                if result.get("membership_unknown"):
                    # Task may or may not be gone; keep the files in the
                    # bin and require human review instead of guessing.
                    result["recovery_required"] = True
                    result["recovery_item"] = self._recovery_entry(
                        item, moved_entry["manifest"],
                        "下载器任务移除结果无法确认")
                    return result
                rollback_errors = self._rollback_patrol_moves([moved_entry])
                if rollback_errors:
                    result["rollback_errors"] = rollback_errors
                    result["recovery_required"] = True
                    result["recovery_item"] = self._recovery_entry(
                        item, moved_entry["manifest"], "文件回滚失败")
            return result
        if item.get("action") == "permanent_delete" and moved_entry is not None:
            purged = moved_entry["recycle"].purge_manifest(moved_entry["manifest"])
            if not purged.get("success"):
                result["success"] = False
                result["reason"] = "任务已移除，但文件仍在回收桶，需人工复核"
                result["recovery_required"] = True
                result["recovery_item"] = self._recovery_entry(
                    item, moved_entry["manifest"], "永久删除未完成")
                logger.error("浣熊 永久删除后文件仍在回收桶，需人工复核")
        return result

    def _execute_empty_dir_item(self, item, base, auto=False):
        """Q4 empty-directory deletion: manual batches only, rmdir only.

        Re-verified immediately before removal: still a real directory,
        fingerprint unchanged, still empty including hidden entries,
        strictly inside a current scan root, and not a scan/library/
        excluded root itself.  Any single failure is recorded with its
        reason and never interrupts the rest of the batch.
        """
        manifest = [entry for entry in item.get("fingerprint_manifest", [])
                    if isinstance(entry, Mapping)]
        path = str(manifest[0].get("path") or "") if len(manifest) == 1 \
            else ""
        ledger = {"path": path,
                  "fingerprint_manifest": copy.deepcopy(manifest)}

        def fail(reason):
            return {**base, **ledger, "success": False,
                    "task_removed": False, "reason": reason}

        if auto:
            return fail("空目录只能人工确认删除，自动执行已拦截")
        if item.get("action") != "delete_empty_dir" or not path:
            return fail("空目录动作或指纹不完整，未删除")
        if _is_forbidden_path(path):
            return fail("目录位于 /vol3 禁区，拒绝操作")
        roots = self._orphan_scan_roots()
        if not any(_path_within(path, root, include_root=False)
                   for root in roots):
            return fail("目录不在当前扫描根内，或就是扫描根本身，未删除")
        if any(_path_within(path, excluded, include_root=True)
               for excluded in self._orphan_effective_excludes()):
            return fail("目录位于媒体库或排除范围内，未删除")
        try:
            info = os.lstat(path)
        except OSError:
            return fail("目录已不存在或无法确认，未删除")
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return fail("目录已不是真实目录，未删除")
        try:
            with os.scandir(path) as iterator:
                if next(iterator, None) is not None:
                    return fail("目录已非空（含隐藏文件），已跳过")
        except OSError:
            return fail("目录无法读取，未删除")
        fingerprint = manifest[0]
        actual = {
            "dev": int(info.st_dev), "ino": int(info.st_ino),
            "size": int(info.st_size),
            "mtime_ns": int(getattr(
                info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))),
            "nlink": int(info.st_nlink),
        }
        if any(fingerprint.get(field) != actual[field] for field in actual):
            return fail("目录身份已变化，未删除")
        try:
            os.rmdir(path)
        except OSError as exc:
            return fail("删除空目录失败：%s" % type(exc).__name__)
        return {**base, **ledger, "success": True, "task_removed": False,
                "reason": "空目录已删除"}

    @staticmethod
    def _recovery_entry(item, manifest, reason):
        return {"item_id": item.get("id"), "source": item.get("source"),
                "source_name": item.get("source_name") or "",
                "torrent_hash": item.get("torrent_hash"),
                "category": item.get("category"),
                "action": item.get("action"), "reason": reason,
                "manifest": copy.deepcopy(manifest or []),
                "recycled_paths": [entry.get("recycled_path")
                                   for entry in (manifest or [])
                                   if isinstance(entry, Mapping)]}

    def _forget_executed_orphans(self, results):
        done_ids = {result.get("item_id") for result in results
                    if result.get("success")
                    and str(result.get("item_id") or "").startswith(
                        ("orphan:", "empty_dir:"))}
        if not done_ids:
            return
        rows = getattr(self, "_patrol_orphan_rows", []) or []

        def row_id(row):
            return f"{row.get('source')}:{row.get('torrent_hash')}"

        done_paths = {row.get("path") for row in rows
                      if row_id(row) in done_ids}
        self._patrol_orphan_rows = [
            row for row in rows if row_id(row) not in done_ids]
        report = getattr(self, "_patrol_orphan_report", None)
        if isinstance(report, dict):
            if report.get("candidates"):
                report["candidates"] = [
                    candidate for candidate in report["candidates"]
                    if candidate.get("path") not in done_paths]
                report["candidate_count"] = len(report["candidates"])
            if report.get("empty_dirs"):
                report["empty_dirs"] = [
                    item for item in report["empty_dirs"]
                    if item.get("path") not in done_paths]
                report["empty_dir_count"] = len(report["empty_dirs"])

    def _recover_patrol_inflight(self, confirm=False):
        """Resolve an inflight/recovery marker; never clear it blindly.

        Auto recovery (next patrol cycle) only clears entries it can
        confirm: files in the bin + task confirmed gone (transaction
        complete; permanent-delete entries retry the purge), files back
        at their original paths (rollback complete), or task still
        present + files in the bin (rollback is completed here).
        Anything unverifiable keeps the marker.  ``confirm=True`` is the
        explicit human-review entry: the user has checked and confirms
        the transaction is settled.
        """
        state = self._load_patrol_plan_state()
        inflight = state.get("inflight")
        if not isinstance(inflight, dict) or not inflight:
            return {"success": True, "recovered": True,
                    "recovery_required": False, "message": "没有未完成的执行标记"}
        if getattr(self, "_dry_run", True) or not self._side_effects_allowed():
            return {"success": False, "recovered": False,
                    "recovery_required": True,
                    "message": "试运行或只读保护状态下不处理恢复标记"}
        entries = inflight.get("recovery_items")
        entries = entries if isinstance(entries, list) else []
        if confirm:
            state["inflight"] = None
            saved = self._save_patrol_plan_state(state)
            return {"success": bool(saved), "recovered": bool(saved),
                    "recovery_required": not saved,
                    "message": "已按人工确认清除恢复标记" if saved
                    else "恢复标记保存失败"}
        if not entries:
            return {"success": False, "recovered": False,
                    "recovery_required": True,
                    "message": "执行标记缺少事务明细，需人工复核后确认"}
        remaining = []
        for entry in entries:
            if not self._recovery_entry_resolved(entry):
                remaining.append(entry)
        state = self._load_patrol_plan_state()
        if remaining:
            state["inflight"] = {
                "phase": "recovery_required",
                "item_ids": [entry.get("item_id") for entry in remaining],
                "recovery_items": copy.deepcopy(remaining),
                "started_at": inflight.get("started_at", time.time())}
            self._save_patrol_plan_state(state)
            return {"success": False, "recovered": False,
                    "recovery_required": True, "remaining": len(remaining),
                    "message": "仍有事务无法确认完成，恢复标记保留，需人工复核"}
        state["inflight"] = None
        saved = self._save_patrol_plan_state(state)
        return {"success": bool(saved), "recovered": bool(saved),
                "recovery_required": not saved,
                "message": "未完成事务已确认处理完毕" if saved
                else "恢复标记保存失败"}

    def _recovery_entry_resolved(self, entry):
        if not isinstance(entry, Mapping):
            return False
        manifest = [item for item in entry.get("manifest", [])
                    if isinstance(item, Mapping)]
        if not manifest:
            return False
        recycled = [str(item.get("recycled_path") or "") for item in manifest]
        originals = [str(item.get("original_path") or "") for item in manifest]
        recycled_exist = [bool(path) and os.path.lexists(path)
                          for path in recycled]
        originals_exist = [bool(path) and os.path.lexists(path)
                           for path in originals]
        recycle = None
        for path in recycled:
            # 回收桶目录按后缀识别，旧版目录名同样成立。
            parts = path.split(os.sep)
            marker_at = next(
                (index for index, part in enumerate(parts)
                 if part.startswith(".") and part.endswith("-recycle-bin")),
                None)
            if marker_at is not None:
                try:
                    recycle = RecycleBin(
                        os.sep.join(parts[:marker_at]) or os.sep)
                except Exception:
                    recycle = None
                break
        if not any(recycled_exist) and all(originals_exist):
            if recycle is not None:
                recycle._unregister_recycled(recycled)
            return True
        # Task membership: orphan items have no task.
        if entry.get("source") == "orphan":
            task_present = False
        else:
            instance = self._find_downloader_instance(
                entry.get("source"), entry.get("source_name") or "")
            if instance is None:
                return False
            ok, current = self._query_torrents(instance)
            if not ok:
                return False
            task_present = any(self._thash(row) == entry.get("torrent_hash")
                               for row in current)
        if all(recycled_exist):
            if task_present:
                if recycle is None:
                    return False
                return not self._rollback_patrol_moves(
                    [{"recycle": recycle, "manifest": manifest}])
            if entry.get("action") == "permanent_delete":
                if recycle is None:
                    return False
                return bool(recycle.purge_manifest(manifest).get("success"))
            return True
        if not any(recycled_exist) and not any(originals_exist):
            return entry.get("action") == "permanent_delete" \
                and not task_present
        return False

    def api_patrol_recover_inflight(self, confirm: bool = False):
        result = self._recover_patrol_inflight(confirm=bool(confirm))
        return {"success": bool(result.get("success")),
                "message": result.get("message", ""),
                "data": {"recovered": bool(result.get("recovered")),
                         "recovery_required": bool(
                             result.get("recovery_required"))}}

    def _patrol_execution_notice(self, results):
        items = []
        for row in results:
            if not row.get("success"):
                continue
            action = row.get("action")
            destination = {"torrent_only": "任务已移除，文件保留",
                           "preserve_shared": "共用文件已保留，任务已移除",
                           "recycle_files": "文件已移入回收桶",
                           "permanent_delete": "文件已永久删除",
                           "delete_empty_dir": "空目录已删除"}.get(action, "处理完成")
            items.append(f"{self._display_name(row.get('name'))} · {row.get('bytes', 0)} 字节 · {destination}")
        return "\n".join(items)

    def _prepare_patrol_recycle(self, item):
        manifest = item.get("fingerprint_manifest", [])
        if not manifest:
            return {"success": False, "reason": "文件动作没有指纹清单"}
        if any(_is_forbidden_path(fp.get("path")) for fp in manifest
               if isinstance(fp, Mapping)):
            return {"success": False, "reason": "文件位于 /vol3 禁区，拒绝操作"}
        roots = (self._orphan_scan_roots() if item.get("source") == "orphan"
                 else self._configured_patrol_download_roots())
        root = next((candidate for candidate in roots
                     if all(is_within(fp.get("path"), candidate, include_root=False)
                            for fp in manifest)), None)
        if not root:
            return {"success": False, "reason": "文件不在当前 MP 下载目录内"}
        recycle = RecycleBin(root)
        entries = [{"path": fp["path"], "fingerprint": fp}
                   for fp in manifest]
        moved = recycle.move_batch(entries, item.get("category", "unknown"),
                                   now=time.time())
        if not moved.get("success"):
            return {"success": False,
                    "reason": "回收桶事务失败：" + str(moved.get("error") or "未知错误"),
                    "manifest": moved.get("manifest", []),
                    "rollback_errors": moved.get("rollback_errors", [])}
        return {"success": True, "item": item, "recycle": recycle,
                "manifest": moved.get("manifest", []),
                "manifest_file": moved.get("manifest_file")}

    @staticmethod
    def _rollback_patrol_moves(moved):
        errors = []
        for entry in reversed(moved):
            result = entry["recycle"].rollback(entry["manifest"])
            errors.extend(result.get("errors", []))
        return errors

    def _clear_patrol_inflight(self, force=False):
        state = self._load_patrol_plan_state()
        inflight = state.get("inflight")
        if (isinstance(inflight, dict)
                and inflight.get("phase") == "recovery_required"
                and not force):
            logger.warning("浣熊 恢复标记待人工复核，拒绝自动清除")
            return False
        state["inflight"] = None
        return self._save_patrol_plan_state(state)

    def _remove_patrol_task(self, item):
        if item.get("source") == "orphan":
            return {"success": True, "task_removed": False,
                    "reason": "孤儿文件没有下载器任务"}
        kind = item.get("source")
        instance = self._find_downloader_instance(kind, item.get("source_name") or "")
        if instance is None:
            return {"success": False, "reason": "原下载器实例不可用"}
        if not self._side_effects_allowed():
            return {"success": False, "reason": "插件进入只读或停用状态"}
        accepted = self._call_remove(instance, item["torrent_hash"], kind=kind)
        ok, current = self._query_torrents(instance)
        if not ok:
            return {"success": False, "membership_unknown": True,
                    "task_removed": False,
                    "reason": "移除结果无法从下载器确认"}
        exists = any(self._thash(row) == item["torrent_hash"] for row in current)
        if exists:
            return {"success": False, "task_removed": False,
                    "reason": "下载器任务仍存在" if accepted else "下载器未接受移除请求"}
        return {"success": True, "task_removed": True,
                "reason": "已复核下载器任务消失"}

    def _patrol_plan_view(self):
        return self._public_patrol_plan()
