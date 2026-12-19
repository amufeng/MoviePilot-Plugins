# -*- coding: utf-8 -*-
"""Detached, fail-closed patrol plan construction and revalidation.

This module is pure: inputs are already collected snapshots. It never reads or
writes the filesystem, downloader, MoviePilot state, or executes actions.
"""
import copy
import hashlib
import json
import re
import time
from collections.abc import Mapping
from urllib.parse import urlsplit


ACTIONS = ("torrent_only", "preserve_shared", "recycle_files",
           "permanent_delete", "delete_empty_dir")
_DEFAULT_ACTIONS = frozenset(("torrent_only", "recycle_files"))
_MANUAL_ONLY = frozenset(("partial_missing", "duplicate", "orphan_file",
                          "crossseeding", "empty_directory"))
_READY_ONLY = frozenset(("full_missing", "unregistered", "dead_site",
                          "crossseeding"))
_BLOCKED = frozenset(("down", "tracker_down", "error", "unknown",
                      "account_issue", "paused", "paused_protected",
                      "sweeper_in_progress"))
_FIXED_TAGS = frozenset(("保种", "辅种", "勿删", "keep"))
_FINGERPRINT_FIELDS = ("path", "dev", "ino", "size", "mtime_ns", "nlink")
# Bounded plan size (0.9.124.3): a downloader with thousands of
# duplicate tasks must not produce an unbounded plan that is
# serialized, persisted and rendered whole.  Duplicates are
# manual-only; the plan lists the first cap-many and aggregates
# the rest into one warning.  Handling the listed batch makes the
# next patrol round list the following batch.  Warnings are
# likewise capped with an aggregate marker.
DUPLICATE_ITEM_CAP = 500
WARNING_CAP = 1000


def _cap_warnings(plan):
    warnings = plan.get("warnings") or []
    if len(warnings) > WARNING_CAP:
        hidden = len(warnings) - (WARNING_CAP - 1)
        plan["warnings"] = warnings[:WARNING_CAP - 1] + [{
            "category": "truncated",
            "message": f"另有 {hidden} 条提示未逐条列出（提示总数已达上限）",
        }]
        plan["warnings_truncated"] = hidden
    return plan


class PlanError(ValueError):
    """A malformed plan request cannot be interpreted safely."""


def _text(value):
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return ""
    if isinstance(value, str):
        return value.strip()
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    try:
        return str(value).strip()
    except Exception:
        return ""


def _fold(value):
    return " ".join(_text(value).casefold().split())


def _items(value):
    if isinstance(value, Mapping):
        nested = value.get("items")
        if isinstance(nested, (list, tuple)):
            return list(nested)
        return [value]
    if value is None or isinstance(value, (str, bytes)):
        return []
    try:
        return list(value)
    except (TypeError, ValueError):
        return []


def _source(row):
    return _text(row.get("source") or row.get("downloader_kind") or row.get("kind"))


def _hash(row):
    return _text(row.get("torrent_hash") or row.get("hash"))


def _name(row):
    return _text(row.get("torrent_name") or row.get("name") or "未知种子") or "未知种子"


def _identity(row):
    return f"{_source(row)}:{_hash(row)}"


def _categories(row):
    values = []
    raw = row.get("categories", row.get("category"))
    if isinstance(raw, str):
        values.append(raw)
    elif isinstance(raw, (list, tuple, set, frozenset)):
        values.extend(raw)
    files = row.get("files")
    if isinstance(files, Mapping):
        value = files.get("status", files.get("class"))
        if value and _fold(value) != "normal":
            values.append(value)
    tracker = row.get("tracker")
    if isinstance(tracker, Mapping):
        value = tracker.get("status")
        if value and _fold(value) != "normal":
            values.append(value)
    elif tracker:
        values.append(tracker)
    for key in ("tracker_status", "file_status"):
        if row.get(key):
            values.append(row[key])
    for flag, category in (("dead_site", "dead_site"), ("duplicate", "duplicate"),
                           ("crossseeding", "crossseeding"),
                           ("paused", "paused_protected"),
                           ("account_issue", "account_issue")):
        if row.get(flag) is True:
            values.append(category)
    aliases = {"down": "tracker_down", "paused": "paused_protected",
               "account": "account_issue", "account issue": "account_issue"}
    result = []
    for value in values:
        item = _fold(value).replace(" ", "_")
        item = aliases.get(item, item)
        if item and item not in result:
            result.append(item)
    return result


def _tags(row):
    values = []
    for key in ("tags", "labels", "tag"):
        raw = row.get(key)
        if isinstance(raw, str):
            values.extend(re.split(r"[,;，；]", raw))
        elif isinstance(raw, (list, tuple, set, frozenset)):
            values.extend(raw)
    return {_fold(value) for value in values if _fold(value)}


def _extra_tags(value):
    if isinstance(value, str):
        values = re.split(r"[,;，；]", value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = list(value)
    else:
        values = []
    return {_fold(value) for value in values if _fold(value)}


def _protection_reason(row, categories, extra_tags):
    if categories.intersection(("paused", "paused_protected")) or row.get("paused") is True:
        return "paused torrent is protected"
    if "account_issue" in categories or row.get("account_issue") is True:
        return "account/passkey issue is permanently protected"
    tags = _tags(row)
    protected = _FIXED_TAGS | extra_tags
    matched = sorted(tags.intersection(protected))
    if matched:
        return "global protected tag: " + ", ".join(matched)
    return ""


def _tracker_hosts(row):
    values = []
    for key in ("tracker_hostname", "tracker_host", "hostname", "tracker_hosts"):
        raw = row.get(key)
        if isinstance(raw, (list, tuple, set, frozenset)):
            values.extend(raw)
        elif raw:
            values.append(raw)
    trackers = row.get("trackers")
    if isinstance(trackers, Mapping):
        trackers = [trackers]
    if isinstance(trackers, (list, tuple, set, frozenset)):
        values.extend(trackers)
    hosts = set()
    for value in values:
        if isinstance(value, Mapping):
            value = (value.get("hostname") or value.get("host") or value.get("url")
                     or value.get("announce") or value.get("tracker"))
        text = _text(value)
        if not text or any(char.isspace() for char in text):
            continue
        try:
            parsed = urlsplit(text if "://" in text else "//" + text)
            host = parsed.hostname
            _ = parsed.port
        except (TypeError, ValueError):
            continue
        if host:
            hosts.add(host.strip(".").casefold())
    return sorted(hosts)


def _parse_rules(text, with_wait):
    if text is None:
        text = ""
    if not isinstance(text, str):
        return [], [{"line": 0, "message": "规则必须是文本"}]
    rules, errors = [], []
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pattern_text = line
        days = None
        suffix = re.match(r"^(.*?)(?:\s*=\s*(\d+))\s*$", line)
        if with_wait and suffix:
            pattern_text, days_text = suffix.groups()
            pattern_text = pattern_text.strip()
            try:
                days = int(days_text)
                if days < 0 or days > 365:
                    raise ValueError
            except ValueError:
                errors.append({"line": line_no, "message": "等待天数必须是 0 到 365 的整数"})
                continue
        elif not with_wait and suffix:
            # A valid site-wait line is not an exclusion rule.
            continue
        elif "=" in line:
            errors.append({"line": line_no, "message": "规则行尾的等待天数格式无效"})
            continue
        elif with_wait:
            # A wait rule needs an explicit =days suffix; an unsuffixed line
            # is an exclusion rule and continues to use the global wait.
            continue
        elif suffix:
            # A site-wait line is not also an exclusion.
            continue
        try:
            compiled = re.compile(pattern_text, re.IGNORECASE)
        except re.error as exc:
            errors.append({"line": line_no, "message": f"正则无效：{exc}"})
            continue
        rules.append({"line": line_no, "pattern": pattern_text,
                      "compiled": compiled, "days": days})
    return rules, errors


def _fingerprint(raw):
    if not isinstance(raw, Mapping):
        return None
    if isinstance(raw.get("fingerprint"), Mapping):
        data = dict(raw)
        data.update(raw["fingerprint"])
    else:
        data = dict(raw)
    path = data.get("path") or data.get("file_path")
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    out = {"path": path}
    for field in _FINGERPRINT_FIELDS[1:]:
        value = data.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        if field != "mtime_ns" and value < 0:
            return None
        out[field] = value
    return out


def _row_file_path(row):
    for key in ("path", "file_path", "orphan_path"):
        value = row.get(key)
        if isinstance(value, str) and value and "\x00" not in value:
            return value
    candidate = row.get("candidate")
    if isinstance(candidate, Mapping):
        return _row_file_path(candidate)
    return ""


def _manifest(row):
    raw = row.get("fingerprint_manifest", row.get("file_manifest"))
    if raw is None:
        raw = row.get("files")
        if isinstance(raw, Mapping):
            raw = raw.get("fingerprints", raw.get("manifest", raw.get("files", [])))
    if isinstance(raw, Mapping):
        raw = list(raw.values())
    if not isinstance(raw, (list, tuple)) or not raw:
        # Orphan scan rows carry one bare fingerprint plus the file path on
        # the row itself (the scanner fingerprint has no path key).  Join
        # them here so the plan item gets a complete, executable manifest.
        fingerprint = row.get("fingerprint")
        if not isinstance(fingerprint, Mapping):
            candidate = row.get("candidate")
            if isinstance(candidate, Mapping):
                fingerprint = candidate.get("fingerprint")
        path = _row_file_path(row)
        if isinstance(fingerprint, Mapping) and path:
            raw = [dict(fingerprint, path=path)]
        elif isinstance(raw, (list, tuple)):
            return [], row.get("fingerprints_complete", True) is True
        else:
            return [], False
    values, seen = [], set()
    complete = row.get("fingerprints_complete", True) is True
    row_path = _row_file_path(row)
    for entry in raw:
        if isinstance(entry, Mapping) and row_path and not (
                entry.get("path") or entry.get("file_path")):
            # Single-file orphan rows: the path lives on the row, not in
            # the fingerprint.  Only join when unambiguous (one entry, or
            # the entry is the row's own fingerprint).
            if len(raw) == 1:
                entry = dict(entry, path=row_path)
        fp = _fingerprint(entry)
        if fp is None or fp["path"] in seen:
            complete = False
            continue
        seen.add(fp["path"])
        values.append(fp)
    return values, complete


def _owners(value):
    result = []
    values = [value] if isinstance(value, str) else _items(value)
    for item in values:
        if isinstance(item, Mapping):
            text = _text(item.get("owner_id") or item.get("id")
                         or (f"{item.get('source')}:{item.get('torrent_hash')}"
                             if item.get("source") and item.get("torrent_hash") else ""))
        else:
            text = _text(item)
        if text and text not in result:
            result.append(text)
    return result


def _ownership_indexes(ownership):
    if not isinstance(ownership, Mapping):
        ownership = {}
    paths = ownership.get("by_path", ownership.get("path_owners", {}))
    inodes = ownership.get("by_inode", ownership.get("inode_owners", {}))
    if not isinstance(paths, Mapping):
        paths = {}
    if not isinstance(inodes, Mapping):
        inodes = {}
    path_map = {str(key): _owners(value) for key, value in paths.items()}
    inode_map = {str(key): _owners(value) for key, value in inodes.items()}
    digest = ownership.get("digest")
    if not isinstance(digest, str) or not digest:
        # Streaming hash over the sorted topology: building one
        # giant JSON document of every owned path (tens of
        # thousands at production scale) just to hash it was a
        # measurable slice of plan-build time.  The digest is an
        # opaque topology fingerprint; only equality matters, and
        # a plan persisted by an older build simply fails the
        # comparison and aborts safely for rebuild.
        hasher = hashlib.sha256()
        hasher.update(b"complete=1\x00" if ownership.get("complete", False)
                      else b"complete=0\x00")
        for label, mapping in (("by_path", path_map),
                               ("by_inode", inode_map)):
            hasher.update(label.encode("utf-8") + b"\x00")
            for key in sorted(mapping):
                hasher.update(key.encode("utf-8", "surrogatepass"))
                hasher.update(b"\x01")
                for owner in sorted(mapping[key]):
                    hasher.update(owner.encode("utf-8", "surrogatepass"))
                    hasher.update(b"\x02")
                hasher.update(b"\x03")
        digest = hasher.hexdigest()
    return path_map, inode_map, digest


def _shared(row, item_id, manifest, path_map, inode_map):
    owners = set()
    for fp in manifest:
        owners.update(path_map.get(fp["path"], []))
        inode = f"{fp['dev']}:{fp['ino']}"
        owners.update(inode_map.get(inode, []))
        owners.update(inode_map.get(f"{fp['dev']}/{fp['ino']}", []))
        if fp.get("nlink") != 1:
            owners.add("外部硬链接")
    owners.update(_owners(row.get("owners")))
    shared = any(owner != item_id for owner in owners)
    return sorted(owners), shared


def _eligible(row, category, ready_categories, wait_rules, now, global_wait_days):
    cats = set(_categories(row))
    blockers = cats.intersection(_BLOCKED)
    if category in ("full_missing", "partial_missing", "duplicate"):
        # These are independent file/duplicate observations; tracker transport
        # uncertainty does not erase a confirmed file fact or manual review row.
        blockers.difference_update(("down", "tracker_down", "error", "unknown"))
    elif category == "crossseeding":
        blockers.difference_update(("down", "tracker_down", "error", "unknown"))
        if "unregistered" not in cats:
            blockers.add("crossseeding")
    elif category == "unregistered":
        blockers.update(cats.intersection(("normal", "healthy")))
    elif category == "dead_site":
        # A confirmed dead-site candidate necessarily retains the underlying
        # down status; a healthy tracker still vetoes a dead-site promotion.
        blockers.discard("down")
        blockers.discard("tracker_down")
        blockers.update(cats.intersection(("normal", "healthy")))
    if blockers:
        return False, "unknown/down/error/account/paused/sweeper categories are protected"
    if category not in cats:
        return False, "category is absent in the current snapshot"
    if category in _READY_ONLY:
        wait_category = "unregistered" if category == "crossseeding" else category
        ready = False
        value = ready_categories.get(_identity(row)) if isinstance(ready_categories, Mapping) else None
        if isinstance(value, Mapping):
            ready = value.get(wait_category) is True or value.get(category) is True
        elif isinstance(value, (list, tuple, set, frozenset)):
            ready = wait_category in value or category in value
        else:
            wait_ready = row.get("wait_ready")
            if isinstance(wait_ready, Mapping) and (
                    wait_ready.get(wait_category) is True
                    or wait_ready.get(category) is True):
                ready = True
        hosts = _tracker_hosts(row)
        if hosts:
            host_rules = [rule for rule in wait_rules
                          if any(rule["compiled"].search(host) for host in hosts)]
            if wait_category in ("full_missing", "unregistered") and host_rules:
                rule = host_rules[0]
                first_seen = row.get("wait_first_seen", {}).get(wait_category)
                if not isinstance(first_seen, (int, float)):
                    return False, f"site-specific wait on line {rule['line']} lacks first-seen time"
                required_days = (rule["days"] if rule["days"] is not None
                                 else global_wait_days.get(wait_category, 0))
                required = int(required_days) * 86400
                ready = (float(now) - float(first_seen)) >= required
                if not ready:
                    return False, f"site-specific wait on line {rule['line']} is not ready"
        if not ready:
            return False, "category wait is not ready"
    elif category in _MANUAL_ONLY:
        pass
    else:
        return False, "category is not executable"
    return True, ""


def _rule_match(hosts, rules):
    for rule in rules:
        for host in hosts:
            if rule["compiled"].search(host):
                return rule
    return None


def build_plan(rows, ownership, settings=None, *, ready_categories=None,
               item_actions=None, manually_confirmed=False, auto=False, now=None):
    """Build a detached plan. User-selected permanent deletion is manual-only."""
    settings = settings if isinstance(settings, Mapping) else {}
    rows = _items(rows)
    item_actions = item_actions if isinstance(item_actions, Mapping) else {}
    auto_enabled = settings.get("auto_enabled", {})
    action_defaults = settings.get("action_defaults", {})
    extra_tags = _extra_tags(settings.get("extra_protected_tags", ""))
    global_wait_days = settings.get("global_wait_days", {})
    if not isinstance(auto_enabled, Mapping):
        auto_enabled = {}
    if not isinstance(action_defaults, Mapping):
        action_defaults = {}
    if not isinstance(global_wait_days, Mapping):
        global_wait_days = {}
    exclusions, ex_errors = _parse_rules(settings.get("site_exclusions", ""), False)
    waits, wait_errors = _parse_rules(settings.get("site_wait_rules", ""), True)
    config_errors = ex_errors + wait_errors
    path_map, inode_map, ownership_digest = _ownership_indexes(ownership)
    ownership_complete = (isinstance(ownership, Mapping)
                          and ownership.get("complete", False) is True)
    settings_snapshot = {
        "action_defaults": dict(action_defaults),
        "auto_enabled": dict(auto_enabled),
        "site_exclusions": settings.get("site_exclusions", ""),
        "site_wait_rules": settings.get("site_wait_rules", ""),
        "extra_protected_tags": settings.get("extra_protected_tags", ""),
        "global_wait_days": dict(global_wait_days),
    }
    settings_digest = hashlib.sha256(json.dumps(
        settings_snapshot, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), default=str).encode("utf-8")).hexdigest()
    plan = {"version": 1, "created_at": float(now if now is not None else time.time()),
            "ownership_digest": ownership_digest,
            "settings_snapshot": settings_snapshot,
            "settings_digest": settings_digest,
            "config_valid": not config_errors,
            "config_errors": config_errors, "items": [], "warnings": [],
            "impact": {"torrent_count": 0, "file_count": 0, "expected_bytes": 0,
                       "warning_count": len(config_errors)}}
    if config_errors:
        plan["warnings"].extend({"line": item["line"], "message": item["message"]}
                                for item in config_errors)
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            categories = set(_categories(row))
            protected_reason = _protection_reason(row, categories, extra_tags)
            if protected_reason:
                plan["warnings"].append({"item_id": _identity(row),
                                         "category": "protected",
                                         "message": protected_reason})
        _cap_warnings(plan)
        plan["impact"]["warning_count"] = len(plan["warnings"])
        return plan
    duplicate_cap = settings.get("duplicate_item_cap", DUPLICATE_ITEM_CAP)
    if not isinstance(duplicate_cap, int) or isinstance(duplicate_cap, bool) \
            or duplicate_cap < 0:
        duplicate_cap = DUPLICATE_ITEM_CAP
    duplicate_listed = 0
    duplicate_hidden = 0
    seen = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        categories = set(_categories(row))
        source, torrent_hash = _source(row), _hash(row)
        is_empty_dir = ("empty_directory" in categories
                        or source == "empty_dir")
        is_orphan = not is_empty_dir and (
            "orphan_file" in categories or source == "orphan")
        if is_empty_dir and not source:
            source = "empty_dir"
        if is_empty_dir and not torrent_hash:
            empty_path = _row_file_path(row)
            if empty_path:
                torrent_hash = "empty:" + hashlib.sha256(
                    empty_path.encode("utf-8")).hexdigest()[:32]
        if is_orphan and not source:
            source = "orphan"
        if is_orphan and not torrent_hash:
            orphan_path = _row_file_path(row)
            if orphan_path:
                torrent_hash = "orphan:" + hashlib.sha256(
                    orphan_path.encode("utf-8")).hexdigest()[:32]
        if not source or not torrent_hash:
            plan["warnings"].append({"message": "下载器来源或种子标识不完整"})
            continue
        item_id = f"{source}:{torrent_hash}"
        if item_id in seen:
            plan["warnings"].append({"item_id": item_id, "message": "重复候选已忽略"})
            continue
        seen.add(item_id)
        protection = _protection_reason(row, categories, extra_tags)
        if protection:
            plan["warnings"].append({"item_id": item_id, "category": "protected",
                                     "message": protection})
            continue
        category = _text(row.get("category"))
        if is_empty_dir:
            category = "empty_directory"
        elif is_orphan:
            category = "orphan_file"
        elif "duplicate" in categories:
            # Duplicate is manual-only (Q3): a duplicate that is also
            # unregistered/dead must not be relabelled into an auto class.
            category = "duplicate"
        elif "crossseeding" in categories and category not in (
                "partial_missing",):
            # Cross-seeding is manual-only too; keep its own label so the
            # auto gate and the reason text stay truthful.
            category = "crossseeding"
        elif not category or category not in categories:
            # Prefer candidate classes in a deterministic safety-first order.
            category = next((value for value in
                             ("partial_missing", "full_missing", "dead_site",
                              "unregistered", "orphan_file")
                             if value in categories), category)
        blocked = categories.intersection(_BLOCKED)
        if category == "dead_site":
            # A mature dead-site row necessarily still carries the underlying
            # tracker-down observation; that must not veto the dead-site
            # class itself.  Account/paused/sweeper blocks still apply, and
            # _eligible re-checks the healthy-tracker veto.
            blocked.difference_update(("down", "tracker_down"))
        if blocked:
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "message": "受保护/未知类别：" + ", ".join(sorted(blocked))})
            continue
        eligible, reason = _eligible(row, category, ready_categories or {}, waits,
                                     plan["created_at"], global_wait_days)
        if not eligible:
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "message": reason})
            continue
        hosts = _tracker_hosts(row)
        excluded = _rule_match(hosts, exclusions)
        if excluded:
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "line": excluded["line"],
                                     "message": f"站点 {next((h for h in hosts if excluded['compiled'].search(h)), '')} 命中排除规则（第 {excluded['line']} 行）"})
            continue
        if category == "duplicate" and duplicate_listed >= duplicate_cap:
            # Bounded plan: aggregate the remaining duplicates
            # instead of materializing thousands of items (and
            # their manifests) into the persisted plan.
            duplicate_hidden += 1
            continue
        manifest, complete = _manifest(row)
        owners, shared = _shared(row, item_id, manifest, path_map, inode_map)
        row_ownership_incomplete = row.get("ownership_complete") is False
        if not ownership_complete or row_ownership_incomplete:
            if is_orphan or is_empty_dir:
                # An orphan/empty dir has no torrent to fall back to:
                # without complete ownership it does not enter the plan.
                plan["warnings"].append({
                    "item_id": item_id, "category": category,
                    "message": "所有权信息不完整，%s本轮不进入待删计划"
                               % ("空目录" if is_empty_dir else "孤儿文件")})
                continue
            # Only this item is downgraded; the rest of the plan survives.
            shared = True
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "message": "所有权快照不完整，该项文件动作已强制降级为保留文件、只删任务"})
        if is_orphan and shared:
            plan["warnings"].append({
                "item_id": item_id, "category": category,
                "message": "孤儿文件存在共用或硬链接迹象，本轮不进入待删计划"})
            continue
        if is_orphan and (not complete or not manifest):
            plan["warnings"].append({
                "item_id": item_id, "category": category,
                "message": "孤儿文件指纹不完整，本轮不进入待删计划"})
            continue
        if is_empty_dir and (not complete or len(manifest) != 1):
            plan["warnings"].append({
                "item_id": item_id, "category": category,
                "message": "空目录指纹不完整，本轮不进入待删计划"})
            continue
        default_fallback = "recycle_files" if is_orphan else "torrent_only"
        action_default = action_defaults.get(category, default_fallback)
        if is_empty_dir:
            # Q4: the only empty-directory action, manual batches only.
            # It is never a configurable default and never automatic.
            action_default = "delete_empty_dir"
        elif action_default not in _DEFAULT_ACTIONS:
            plan["config_valid"] = False
            plan["config_errors"].append({"line": 0,
                                         "message": f"{category} 默认动作只能是只删任务或回收桶"})
            plan["items"] = []
            return plan
        if is_orphan and action_default == "torrent_only":
            # Explicitly configured torrent_only cannot apply to a file with
            # no torrent; the safe file default is the recycle bin.
            action_default = "recycle_files"
        is_auto = category not in _MANUAL_ONLY and auto_enabled.get(category) is True
        requested = item_actions.get(item_id, action_default)
        if auto:
            requested = action_default
        if requested not in ACTIONS or requested == "preserve_shared" or (
                is_orphan and requested == "torrent_only") or (
                is_empty_dir and requested != "delete_empty_dir") or (
                not is_empty_dir and requested == "delete_empty_dir"):
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "message": "动作无效；已保守改为系统默认动作"})
            requested = action_default
        if auto and not is_auto:
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "message": "空目录只能人工确认处理，永不自动"
                                                if is_empty_dir else
                                                "该类别自动处理已关闭"})
            continue
        if requested == "permanent_delete" and (
                auto or item_id not in item_actions or not manually_confirmed):
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "message": "永久删除只允许人工批次逐项显式选择"})
            requested = action_default
        action = "preserve_shared" if shared and not is_empty_dir else requested
        file_action = action in ("recycle_files", "permanent_delete")
        if file_action and (not complete or not manifest):
            plan["warnings"].append({"item_id": item_id, "category": category,
                                     "message": "文件指纹清单不完整，文件动作降级为只删任务"})
            action = "torrent_only"
            file_action = False
        expected_bytes = sum(item["size"] for item in manifest) if file_action else 0
        if is_empty_dir:
            available_actions = ["delete_empty_dir"]
        elif is_orphan:
            available_actions = ["recycle_files", "permanent_delete"]
        elif shared or not complete:
            available_actions = ["torrent_only"]
        else:
            available_actions = ["torrent_only", "recycle_files",
                                 "permanent_delete"]
        item = {
            "id": item_id,
            "source": source,
            "source_name": _text(row.get("source_name") or row.get("downloader_name")),
            "torrent_hash": torrent_hash,
            "torrent_name": _name(row) if not (is_orphan or is_empty_dir) else (
                _text(row.get("torrent_name") or row.get("name"))
                or _row_file_path(row).replace("\\", "/").rsplit("/", 1)[-1]
                or ("空目录" if is_empty_dir else "孤儿文件")),
            "category": category,
            "reason": _text(row.get("reason")) or f"巡逻分类：{category}",
            "action": action,
            "selected_action": action,
            "available_actions": available_actions,
            "system_default_action": action_default,
            "selected_by_user": item_id in item_actions and not auto,
            "auto": bool(auto and is_auto),
            "confirmation_required": bool(not (auto and is_auto)
                                           or action == "permanent_delete"),
            "owners": owners,
            "fingerprint_manifest": manifest,
            "manifest_complete": complete,
            "expected_bytes": expected_bytes,
            "file_count": len(manifest) if file_action else 0,
            "warning": "共用文件已强制降级为保留文件、只删任务" if shared else "",
        }
        plan["items"].append(item)
        if category == "duplicate":
            duplicate_listed += 1
    if duplicate_hidden:
        plan["truncated"] = {"duplicate": duplicate_hidden}
        plan["warnings"].append({
            "category": "duplicate",
            "message": (f"重复任务本轮计划只列前 {duplicate_listed} 项，"
                        f"另有 {duplicate_hidden} 项未列入；"
                        "处理完本批后下一轮巡逻继续列出")})
    _cap_warnings(plan)
    plan["impact"] = {
        "torrent_count": len(plan["items"]),
        "file_count": sum(item["file_count"] for item in plan["items"]),
        "expected_bytes": sum(item["expected_bytes"] for item in plan["items"]),
        "warning_count": len(plan["warnings"]),
    }
    return plan


def revalidate_plan(plan, current_rows, current_ownership, settings=None):
    """Abort only on ownership topology change; prune stale items independently."""
    if not isinstance(plan, Mapping):
        return {"abort": True, "reason": "计划格式无效", "kept": [], "discarded": []}
    if settings is None:
        settings = plan.get("settings_snapshot", {})
    settings = settings if isinstance(settings, Mapping) else {}
    current_settings = {
        "action_defaults": dict(settings.get("action_defaults", {}) or {}),
        "auto_enabled": dict(settings.get("auto_enabled", {}) or {}),
        "site_exclusions": settings.get("site_exclusions", ""),
        "site_wait_rules": settings.get("site_wait_rules", ""),
        "extra_protected_tags": settings.get("extra_protected_tags", ""),
        "global_wait_days": dict(settings.get("global_wait_days", {}) or {}),
    }
    current_settings_digest = hashlib.sha256(json.dumps(
        current_settings, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), default=str).encode("utf-8")).hexdigest()
    if current_settings_digest != plan.get("settings_digest"):
        return {"abort": False, "reason": "", "kept": [],
                "discarded": [{"id": item.get("id"),
                               "reason": "清理设置发生变化，请重新生成计划"}
                              for item in plan.get("items", [])
                              if isinstance(item, Mapping)]}
    exclusions, exclusion_errors = _parse_rules(current_settings["site_exclusions"], False)
    waits, wait_errors = _parse_rules(current_settings["site_wait_rules"], True)
    if exclusion_errors or wait_errors:
        return {"abort": False, "reason": "", "kept": [],
                "discarded": [{"id": item.get("id"),
                               "reason": "站点规则无效，计划已 fail-closed"}
                              for item in plan.get("items", [])
                              if isinstance(item, Mapping)]}
    extra_tags = _extra_tags(current_settings["extra_protected_tags"])
    _, _, digest = _ownership_indexes(current_ownership)
    if digest != plan.get("ownership_digest"):
        return {"abort": True, "reason": "所有权结构已变化，整批中止",
                "kept": [], "discarded": [
                    {"id": item.get("id"), "reason": "所有权结构已变化"}
                    for item in plan.get("items", []) if isinstance(item, Mapping)]}
    rows = [row for row in _items(current_rows) if isinstance(row, Mapping)]
    by_id = {}
    for row in rows:
        source, torrent_hash = _source(row), _hash(row)
        if ("empty_directory" in _categories(row) or source == "empty_dir"):
            source = source or "empty_dir"
            if not torrent_hash and _row_file_path(row):
                torrent_hash = "empty:" + hashlib.sha256(
                    _row_file_path(row).encode("utf-8")).hexdigest()[:32]
        elif ("orphan_file" in _categories(row) or source == "orphan"):
            source = source or "orphan"
            if not torrent_hash and _row_file_path(row):
                torrent_hash = "orphan:" + hashlib.sha256(
                    _row_file_path(row).encode("utf-8")).hexdigest()[:32]
        by_id.setdefault(f"{source}:{torrent_hash}", []).append(row)
    kept, discarded = [], []
    for item in plan.get("items", []):
        item_id = _text(item.get("id")) if isinstance(item, Mapping) else ""
        matches = by_id.get(item_id, [])
        reason = ""
        if len(matches) != 1:
            reason = "当前种子缺失或标识重复"
        else:
            row = matches[0]
            categories = set(_categories(row))
            protection = _protection_reason(row, categories, extra_tags)
            if protection:
                reason = protection
            elif item.get("category") not in categories:
                reason = "巡逻类别已恢复或发生变化"
            elif "duplicate" in categories and item.get("category") != "duplicate":
                reason = "已变为重复任务，仅人工处理，请重新生成计划"
            elif "crossseeding" in categories and item.get("category") not in (
                    "crossseeding", "duplicate", "orphan_file",
                    "empty_directory"):
                reason = "已变为辅种共用情形，仅人工处理，请重新生成计划"
            elif _rule_match(_tracker_hosts(row), exclusions):
                rule = _rule_match(_tracker_hosts(row), exclusions)
                reason = f"站点命中排除规则（第 {rule['line']} 行）"
            else:
                eligible, eligible_reason = _eligible(
                    row, item.get("category"), {}, waits, time.time(),
                    current_settings["global_wait_days"])
                if not eligible:
                    reason = eligible_reason
                expected_source_name = _text(item.get("source_name"))
                current_source_name = _text(row.get("source_name") or row.get("downloader_name"))
                if not reason and expected_source_name and \
                        expected_source_name != current_source_name:
                    reason = "下载器实例名称已变化"
                fresh, complete = _manifest(row)
                file_action = item.get("action") in (
                    "recycle_files", "permanent_delete")
                if not reason and file_action and (
                        row.get("ownership_complete") is False
                        or not (isinstance(current_ownership, Mapping)
                                and current_ownership.get("complete") is True)):
                    reason = "当前所有权信息不完整，文件动作已取消"
                # A downgraded torrent-only item (incomplete ownership at
                # plan time) stays executable: removing the task touches no
                # file.  Items planned with a complete manifest, and every
                # file action, still require exact fresh fingerprints.
                strict_manifest = file_action or \
                    item.get("manifest_complete") is True
                if not reason and strict_manifest and (
                        not complete or row.get("files_readable") is False):
                    reason = "当前完整文件清单不可确认"
                by_path = {entry["path"]: entry for entry in fresh}
                planned_paths = {entry.get("path") for entry in item.get(
                    "fingerprint_manifest", []) if isinstance(entry, Mapping)}
                fresh_paths = set(by_path)
                if not reason and strict_manifest and planned_paths != fresh_paths:
                    reason = "当前完整文件清单路径集合已变化"
                if not reason:
                    for expected in item.get("fingerprint_manifest", []):
                        if not isinstance(expected, Mapping):
                            continue
                        current = by_path.get(expected.get("path"))
                        if current is None:
                            if strict_manifest:
                                reason = "文件身份或指纹已变化"
                                break
                            continue
                        if any(current[field] != expected.get(field)
                               for field in _FINGERPRINT_FIELDS):
                            reason = "文件身份或指纹已变化"
                            break
        if reason:
            discarded.append({"id": item_id, "reason": reason})
        else:
            kept_item = copy.deepcopy(dict(item))
            kept_item.setdefault("selected_action", kept_item.get("action"))
            kept.append(kept_item)
    return {"abort": False, "reason": "", "kept": kept, "discarded": discarded}
