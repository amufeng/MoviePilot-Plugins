# -*- coding: utf-8 -*-
"""Media-neutral relationship lifecycle and legacy operation normalization.

Old labels identify ledger provenance and scanner membership, never a
media-specific gate, executor or due queue.
"""
import copy
import os
import stat
import time
import uuid
from collections.abc import Mapping

from .common import DELETE_GATE_FAILED, _serialized_state, logger
from .patrol_recycle import RecycleBin, RecycleError
from .safety import (SafetyError, cleanup_empty_dirs, is_within,
                     parse_identity_key, safe_remove_file, validate_directory_pair,
                     validate_path, verify_delete_target)
from .graph_store import (ALL_LEDGERS, LIGHT_LEDGER,
                          relation_id_for, synthesize_relation)


LEDGER_FIELDS = {
    "links": ("dl", "lib"),
    "music_album_map": ("src", "view"),
    "music_base_map": ("src", "view"),
    "adult_links": ("dl", "lib"),
}
LEDGER_QUEUES = {
    "links": "pending_deletes",
    "music_album_map": "music_pending",
    "music_base_map": "music_pending",
    "adult_links": "adult_pending",
}
QUEUE_LEDGER = {"pending_deletes": "links", "music_pending": "music_album_map",
                "adult_pending": "adult_links"}
QUEUE_KINDS = {"pending_deletes": "file", "music_pending": "music",
               "adult_pending": "adult"}
QUEUE_LANES = {"pending_deletes": "video", "music_pending": "music",
               "adult_pending": "adult"}


def relation_paths(ledger, entry):
    fields = LEDGER_FIELDS.get(ledger)
    if fields is None or not isinstance(entry, Mapping):
        return None, None
    return entry.get(fields[0]), entry.get(fields[1])




def legacy_source_queue(item, fallback=None):
    """Read historical provenance only at the compatibility boundary."""
    for value in (item.get("source_queue"), fallback, item.get("source")):
        if value in QUEUE_LEDGER:
            return value
    ledger = item.get("source_ledger")
    if ledger in LEDGER_QUEUES:
        return LEDGER_QUEUES[ledger]
    kind = item.get("kind") or item.get("legacy_kind") or item.get("mkind")
    if kind in ("music", "album", "base"):
        return "music_pending"
    if kind == "adult":
        return "adult_pending"
    if kind in ("file", "video") or item.get("origin") in ("lib", "dl"):
        return "pending_deletes"
    return None


def normalize_legacy_operation(raw, state, source_queue=None):
    """Normalize a snapshot; never manufacture a missing relationship.

    An old event may omit paths. Only its current matching ledger can supply
    them. With no ledger and no full snapshot, all media fail closed alike.
    """
    if not isinstance(raw, Mapping):
        return None
    item = copy.deepcopy(dict(raw))
    queue = legacy_source_queue(item, source_queue)
    ledger = item.get("source_ledger")
    key = item.get("key")
    if not isinstance(key, str) or queue not in QUEUE_LEDGER:
        return None
    if ledger not in LEDGER_FIELDS:
        ledger = QUEUE_LEDGER[queue]
        if queue == "music_pending":
            matches = []
            for candidate in ("music_album_map", "music_base_map"):
                current = state.get(candidate, {}).get(key)
                if isinstance(current, Mapping):
                    first, second = relation_paths(candidate, current)
                    if (not item.get("src") or item.get("src") == first) and (
                            not item.get("view") or item.get("view") == second):
                        matches.append(candidate)
            if len(matches) > 1:
                return None
            if matches:
                ledger = matches[0]
    current = state.get(ledger, {}).get(key)
    current = current if isinstance(current, Mapping) else {}
    first_field, second_field = LEDGER_FIELDS[ledger]
    first = item.get("download_path") or item.get(first_field) or current.get(first_field)
    second = item.get("library_path") or item.get(second_field) or current.get(second_field)
    target = item.get("target") or item.get("twin")
    if not first or not second or target not in (first, second):
        return None
    counterpart = first if target == second else second
    if item.get("counterpart") not in (None, counterpart):
        return None
    snapshot = item.get("fingerprint_snapshot")
    if not isinstance(snapshot, Mapping):
        snapshot = {"identity_key": item.get("identity_key") or key,
                    "fp_size": item.get("fp_size"), "fp_mtime": item.get("fp_mtime")}
        for field in ("fp_size", "fp_mtime"):
            if snapshot[field] is None:
                snapshot[field] = current.get(field)
    capabilities = item.get("capabilities")
    if isinstance(capabilities, Mapping):
        capabilities = [name for name, enabled in capabilities.items() if enabled]
    if not isinstance(capabilities, (list, tuple, set)):
        capabilities = []
        # Legacy effect registration, not safety policy. All categories have
        # the same delete capability and the same snapshot/gate requirements.
        if ledger == "links":
            capabilities += ["torrent-followup", "subscription-followup"]
        elif ledger == "adult_links":
            capabilities.append("adult-tail-cleanup")
        if current.get("lib_replaced") or item.get("gen_info"):
            capabilities.append("generation-replaced")
    item.update({"operation_type": item.get("operation_type") or "delete-file",
                 "source_queue": queue, "source_ledger": ledger,
                 "identity_key": item.get("identity_key") or key,
                 "download_path": first, "library_path": second,
                 "target": target, "twin": target, "counterpart": counterpart,
                 "fingerprint_snapshot": copy.deepcopy(dict(snapshot)),
                 "capabilities": sorted(set(capabilities))})
    for field in ("fp_size", "fp_mtime"):
        item[field] = snapshot.get(field)
    item.setdefault("relationship_id", relation_id_for(
        ledger, key, {first_field: first, second_field: second}))
    item.setdefault(first_field, first)
    item.setdefault(second_field, second)
    item.setdefault("kind", QUEUE_KINDS[queue])
    return item


def adopt_legacy_queues(state):
    """One-time compatibility import; only operation_pending remains live."""
    pending = state.setdefault("operation_pending", [])
    seen = {item.get("id") for item in pending if isinstance(item, Mapping) and item.get("id")}
    for queue in QUEUE_LEDGER:
        old = state.pop(queue, [])
        if not isinstance(old, list):
            continue
        for raw in old:
            item = normalize_legacy_operation(raw, state, queue)
            if item is None:
                state.setdefault("legacy_pending_review", []).append({
                    "kind": "invalid_operation_snapshot", "item": copy.deepcopy(raw),
                    "status": "needs_review"})
            elif not item.get("id") or item.get("id") not in seen:
                pending.append(item)
                if item.get("id"):
                    seen.add(item["id"])
    return pending


class SharedLifecycleMixin:
    """One detector, delete gate, operation executor and due queue lifecycle."""

    def _lifecycle_cycle_blocked(self):
        return bool(getattr(self, "_linkage_cycle_blocked", False))

    @staticmethod
    def _is_linkage_vol3_path(path):
        """True when path is /vol3 or below it (lexically, or via a
        symlink alias). The lexical check runs first so a plain
        /vol3 path is refused without touching that tree at all;
        realpath only resolves aliases outside it."""
        if not path:
            return False
        try:
            lexical = os.path.normcase(os.path.abspath(
                os.path.expanduser(str(path))))
        except (OSError, TypeError, ValueError):
            return False
        if lexical == "/vol3" or lexical.startswith("/vol3" + os.sep):
            return True
        try:
            resolved = os.path.normcase(os.path.realpath(lexical))
        except (OSError, TypeError, ValueError):
            return False
        return resolved == "/vol3" or resolved.startswith(
            "/vol3" + os.sep)

    def _linkage_remove_file(self, path, expected_key, allowed_roots,
                             source_path=None, expected_size=None,
                             expected_mtime=None):
        """Remove one linkage twin, optionally via the recycle bin.

        Switch off (default): exactly the historical
        ``safe_remove_file`` behaviour — delete now, space freed
        now. Switch on: the same safety gates run first (allowed
        roots, symlink components, counterpart resurrection,
        dev:ino identity, size/mtime fingerprint, single-link),
        then the file is moved into the recycle bin under the MP
        directory root that contains it (category ``linkage``,
        manifest-registered like patrol moves). A failed move
        raises SafetyError and leaves the file in place; it never
        degrades into a direct unlink. /vol3 files are the one
        exception: creating a bin there is forbidden, so they keep
        the direct-delete path and the fact is logged. Dry-run /
        read-only state refuses before anything is touched, on
        both paths. Returns the file size, like safe_remove_file.
        """
        if getattr(self, "_dry_run", True) \
                or not self._side_effects_allowed():
            raise SafetyError("试运行或只读保护状态下不执行联动删除")
        if not getattr(self, "_linkage_recycle_enabled", False):
            return safe_remove_file(
                path, expected_key, allowed_roots,
                source_path=source_path, expected_size=expected_size,
                expected_mtime=expected_mtime)
        if self._is_linkage_vol3_path(path) or any(
                self._is_linkage_vol3_path(root)
                for root in (allowed_roots or []) if root):
            # /vol3 禁区：不在那里建回收桶目录，也不扫描遍历；
            # 联动删除本身是既有功能，保持原直接删除路径并记录。
            logger.warning(
                "浣熊 联动删除回收桶已开启，但目标位于 /vol3 禁区，"
                "不移入回收桶、保持直接删除：%s", path)
            return safe_remove_file(
                path, expected_key, allowed_roots,
                source_path=source_path, expected_size=expected_size,
                expected_mtime=expected_mtime)
        target = os.path.normcase(os.path.abspath(
            os.path.expanduser(str(path or ""))))
        roots = [os.path.normcase(os.path.abspath(
            os.path.expanduser(str(root))))
            for root in (allowed_roots or []) if root]
        valid_roots = [root for root in roots
                       if is_within(target, root, include_root=False)]
        if not target or not valid_roots:
            raise SafetyError("目标文件不在允许的目录范围内")
        expected = parse_identity_key(expected_key)
        # Deepest containing root, same choice as safe_remove_file:
        # that root is the MP directory root the bin lives under.
        root = max(valid_roots,
                   key=lambda r: len(os.path.normpath(r).split(os.sep)))
        target = validate_path(target, root, include_root=False)
        if source_path and os.path.lexists(source_path):
            raise SafetyError("配对的另一侧已恢复或仍然存在")
        try:
            info = os.lstat(target)
        except OSError as exc:
            raise SafetyError("目标文件不存在或无法读取") from exc
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise SafetyError("目标不再是普通文件")
        if (info.st_dev, info.st_ino) != expected:
            raise SafetyError("目标文件身份与登记不一致")
        if expected_size is not None and info.st_size != expected_size:
            raise SafetyError("目标文件大小与登记指纹不一致，疑似已被新文件复用")
        if expected_mtime is not None \
                and int(info.st_mtime) != int(expected_mtime):
            raise SafetyError("目标文件修改时间与登记指纹不一致，疑似已被新文件复用")
        if info.st_nlink != 1:
            raise SafetyError("目标文件仍有其他硬链接")
        fingerprint = {
            "dev": int(info.st_dev), "ino": int(info.st_ino),
            "size": int(info.st_size),
            "mtime_ns": int(getattr(info, "st_mtime_ns",
                                    int(info.st_mtime * 1_000_000_000))),
            "nlink": int(info.st_nlink)}
        try:
            recycle = RecycleBin(root)
            moved = recycle.move_batch(
                [{"path": target, "fingerprint": fingerprint}],
                "linkage", now=time.time())
        except (RecycleError, OSError) as exc:
            raise SafetyError(
                "联动删除移入回收桶失败，文件保留原处：%s" % exc) from exc
        if not moved.get("success"):
            # Never fall back to unlink: the user asked for the bin,
            # so a failed move is a failed deletion, file retained.
            raise SafetyError(
                "联动删除移入回收桶失败，文件保留原处：%s"
                % (moved.get("error") or "未知错误"))
        manifest = moved.get("manifest") or []
        if source_path and os.path.lexists(source_path):
            # Counterpart resurrected during the move: roll the file
            # back to its original path instead of completing a
            # deletion whose premise just vanished.
            rollback = recycle.rollback(manifest)
            if not rollback.get("success"):
                raise SafetyError(
                    "删除期间配对的另一侧已恢复，且回收桶回滚失败，"
                    "文件保留在回收桶中需人工恢复")
            raise SafetyError("删除期间配对的另一侧已恢复")
        if os.path.lexists(target):
            raise SafetyError("移入回收桶后目标路径仍存在，拒绝确认删除")
        return int(info.st_size)

    def _shared_pair_for(self, download_path, library_path):
        # Classification chooses scanner membership only. The safety contract
        # is the same validated directory pair for every operation.
        pairs = list(self._video_pairs()) + list(self._music_pairs())
        adult = (getattr(self, "_adult_download_root", ""),
                 getattr(self, "_adult_library_root", ""))
        if all(adult):
            pairs.append(adult)
        for download, library in pairs:
            if (is_within(download_path or "", download, include_root=False)
                    and is_within(library_path or "", library, include_root=False)):
                try:
                    return validate_directory_pair(download, library)
                except (OSError, SafetyError, TypeError, ValueError):
                    continue
        return None

    def _normalize_shared_operation(self, item, source_queue=None):
        return normalize_legacy_operation(item, self._state, source_queue)

    def _shared_relation_context(self, raw):
        item = self._normalize_shared_operation(raw)
        if item is None:
            return None, "待删项缺少完整关系快照"
        key, ledger = item["key"], item["source_ledger"]
        snapshot = item["fingerprint_snapshot"]
        if item.get("identity_key") != key or snapshot.get("identity_key", key) != key:
            return None, "关系身份快照与待删项不一致"
        try:
            parse_identity_key(key)
        except SafetyError:
            return None, "文件身份记录无效"
        rid = item.get("relationship_id")
        if not rid or rid in self._state.get("retired_relationships", {}):
            return None, "关系已注销或关系快照无效"
        expected_id = relation_id_for(ledger, key, {
            LEDGER_FIELDS[ledger][0]: item["download_path"],
            LEDGER_FIELDS[ledger][1]: item["library_path"]})
        if rid != expected_id:
            return None, "关系路径快照与登记身份不一致"
        current = self._state.get(ledger, {}).get(key)
        store = self._relationship_store()
        store.sync_ledgers()
        relation = store.relation(rid)
        if relation is None and isinstance(current, Mapping):
            # Light-ledger relations live outside the graph while
            # no operation cites them; the current ledger entry
            # itself is the registration. Ledger absence still
            # requires a durable vouched edge (below), never a
            # relation manufactured from the pending item.
            built = synthesize_relation(ledger, key, dict(current))
            if built is not None and built[0]["relationship_id"] == rid:
                relation = built[0]
        if not isinstance(relation, Mapping):
            return None, "找不到有效的配对关系登记"
        if relation.get("ledger_state") in ("retired", "changed"):
            return None, "关系已注销或已变更"
        evidence = current if isinstance(current, Mapping) else relation.get("evidence") or {}
        if relation_paths(ledger, evidence) != (item["download_path"], item["library_path"]):
            return None, "配对账本与待删项路径快照不一致"
        if not isinstance(current, Mapping):
            # Absence is one relation state, not a video/music policy. It is
            # usable only when a prior graph edge still vouches for the full
            # pending snapshot. Never re-add an edge from this pending item.
            if not isinstance(raw.get("fingerprint_snapshot"), Mapping) \
                    or not raw.get("relationship_id"):
                return None, "账本缺席且没有可核验的关系快照"
        for field in ("fp_size", "fp_mtime"):
            recorded = evidence.get(field)
            captured = snapshot.get(field)
            if recorded is not None and captured is not None and recorded != captured:
                return None, "配对账本与待删项指纹快照不一致"
            if not isinstance(current, Mapping) and recorded != captured:
                return None, "账本缺席时的关系指纹快照不完整"
            item[field] = recorded if recorded is not None else captured
        pair = self._shared_pair_for(item["download_path"], item["library_path"])
        if pair is None:
            return None, "配对不在当前有效目录对内"
        item["target_root"], item["counterpart_root"] = (
            (pair[0], pair[1]) if item["target"] == item["download_path"]
            else (pair[1], pair[0]))
        item["pair_roots"] = pair
        item["relationship"] = relation
        return item, ""

    def _shared_gate_context(self, raw):
        item, reason = self._shared_relation_context(raw)
        if item is None:
            return None, reason
        counterpart_state, counterpart_stat = self._observe_path(item["counterpart"])
        target_state, _ = self._observe_path(item["target"])
        if "unknown" in (counterpart_state, target_state):
            return None, "文件观察状态未知，不能证明缺失"
        check_counterpart = True
        if "generation-replaced" in item["capabilities"]:
            if item["target"] != item["download_path"]:
                return None, "换代操作目标与快照不一致"
            if counterpart_state == "present":
                observed = (counterpart_stat.st_dev, counterpart_stat.st_ino)
                if observed == parse_identity_key(item["key"]):
                    return None, "配对的另一侧已恢复或仍然存在"
                new_key = (item.get("gen_info") or {}).get("new_key")
                if not new_key:
                    return None, "洗版条目没有登记新版身份，无法核验媒体库文件，转人工复核"
                if observed != parse_identity_key(new_key):
                    return None, "媒体库文件又换了新的一版，与入队时记录的新版不是同一个"
                check_counterpart = False
        elif counterpart_state != "missing":
            return None, "配对的另一侧已恢复或仍然存在"
        if check_counterpart and counterpart_state == "missing":
            # 复活校验升级（入队/到期/批准/执行四时点共用本闸）：
            # 对端旧路径缺失不等于已删除，先在配对根内找搬移后
            # 的文件（同 inode 或同名同大小/对端账本命中），找到
            # 即 repoint 并拒绝删除。复制式搬移标记未清同样拒绝。
            live_entry = self._state.get(item["source_ledger"], {}).get(item["key"])
            if isinstance(live_entry, Mapping) and live_entry.get("copy_moved_review"):
                return None, "库侧已换新文件，人工确认前不联动删除"
            lane = QUEUE_LANES.get(item["source_queue"], "video")
            missing_side = ("left" if item["counterpart"] == item["library_path"]
                            else "right")
            entry_for_resolve = dict(live_entry) if isinstance(
                live_entry, Mapping) else {
                    "lib": item["library_path"], "dl": item["download_path"],
                    "view": item["library_path"], "src": item["download_path"],
                    "fp_size": item.get("fp_size")}
            moved = self._resolve_moved_counterpart(
                lane, item["source_ledger"], item["key"],
                entry_for_resolve, item["pair_roots"], missing_side)
            if moved is not None:
                if isinstance(live_entry, dict):
                    self._apply_moved_counterpart(
                        lane, item["source_ledger"], item["key"],
                        live_entry, missing_side, moved)
                    self._flush_move_events()
                    self._save_state()
                return None, "配对文件只是换了目录，已更新账本，不删除"
        generation_id = item["relationship"].get("file_generation_id")
        store = self._relationship_store()
        siblings = [edge for edge in store.relations_for_generation(generation_id)
                    if edge.get("relationship_id") != item["relationship_id"]
                    and edge.get("ledger_state") not in ("retired", "changed")]
        if not siblings and generation_id:
            # Light-ledger (and any not-yet-vouched) relations are
            # not in the graph index: a same-identity ledger entry
            # whose generation matches is a sibling all the same.
            for other_ledger in ALL_LEDGERS:
                entry = (self._state.get(other_ledger) or {}).get(item["key"])
                if not isinstance(entry, Mapping):
                    continue
                built = synthesize_relation(
                    other_ledger, item["key"], dict(entry))
                if built is None:
                    continue
                edge = built[0]
                if edge["relationship_id"] != item["relationship_id"] \
                        and edge.get("file_generation_id") == generation_id:
                    siblings.append(edge)
                    break
        if siblings:
            return None, "仍有兄弟关系引用该文件对象，禁止级联物理删除"
        ok, code = verify_delete_target(
            item["target"], item["key"], item["target_root"],
            item["counterpart"], item["counterpart_root"],
            fp_size=item.get("fp_size"), fp_mtime=item.get("fp_mtime"),
            check_counterpart=check_counterpart)
        if not ok:
            messages = {"target_missing": "目标文件已不存在",
                        "target_out_of_scope": "配对路径不在已配置根目录内",
                        "counterpart_restored": "配对的另一侧已恢复或仍然存在",
                        "identity_unverifiable": "文件身份或目标状态无法核验",
                        "identity_mismatch": "目标文件身份与登记不一致",
                        "fingerprint_mismatch": "目标文件与登记指纹不一致",
                        "not_regular_file": "目标不再是普通文件",
                        "not_single_link": "目标文件仍有其他硬链接"}
            return None, messages.get(code, code)
        item["check_counterpart"] = check_counterpart
        return item, ""

    def _shared_delete_gate(self, item):
        context, reason = self._shared_gate_context(item)
        return context is not None, reason

    def _drop_relation_operations(self, relationship_id, source_queue=None, key=None,
                                  approval_kind=None):
        deferred = getattr(self, "_deferred_drops", None)
        if deferred is not None:
            # Detect loop: record and filter both queues once at
            # the end instead of rescanning them per retirement.
            deferred.add((relationship_id, source_queue, key,
                          approval_kind))
            return True
        pending = self._pending_operation_queue()

        def matches(item, approval=False):
            if item.get("relationship_id"):
                return item.get("relationship_id") == relationship_id
            if item.get("key") != key:
                return False
            if approval and approval_kind is not None:
                return item.get("kind") == approval_kind
            return (source_queue is not None
                    and legacy_source_queue(item) == source_queue)

        dropped = False
        if any(matches(item) for item in pending):
            pending[:] = [item for item in pending if not matches(item)]
            dropped = True
        approvals = self._state.get("pending_approval", [])
        if any(matches(item, approval=True) for item in approvals):
            self._state["pending_approval"] = [
                item for item in approvals if not matches(item, approval=True)]
            self._state["approval_reconfirm_required"] = True
            dropped = True
        return dropped

    def _retire_shared_operation_relation(self, item, action, reason,
                                          defer_save=False):
        normalized = self._normalize_shared_operation(item)
        if normalized is None:
            return False
        return self._retire_relation_direct(
            normalized["source_ledger"], normalized["key"],
            normalized["relationship_id"], normalized["source_queue"],
            normalized["target"], action, reason, defer_save=defer_save)

    def _retire_relation_direct(self, ledger, key, rid, source_queue,
                                target, action, reason, defer_save=False):
        current = self._state.get(ledger, {}).get(key)
        if isinstance(current, Mapping) and relation_id_for(ledger, key, current) == rid:
            self._state[ledger].pop(key, None)
            store = getattr(self, "_graph_store_obj", None)
            if store is not None:
                store.note_entry_removed(ledger, key)
        self._remove_relationship_from_graph(rid, save=not defer_save)
        self._drop_relation_operations(rid, source_queue, key)
        self._audit(action, target, reason)
        return True

    @staticmethod
    def _presentation_for_shared_fact(fact, plan):
        if (plan.get("facts") or {}).get("generation_replaced"):
            return plan.get("reason"), plan.get("scene")
        if fact.get("left_state") == "missing":
            return fact.get("left_missing_reason"), fact.get("left_missing_scene")
        return fact.get("right_missing_reason"), fact.get("right_missing_scene")

    @_serialized_state
    def _apply_deferred_drops(self):
        deferred = getattr(self, "_deferred_drops", None)
        self._deferred_drops = None
        if not deferred:
            return False
        rids = {rid for rid, _q, _k, _a in deferred if rid}
        pending_pairs = {(q, k) for _r, q, k, _a in deferred
                         if q is not None and k is not None}
        approval_kinds = {(a, k) for _r, _q, k, a in deferred
                          if a is not None and k is not None}
        # Approval matching uses kind when the caller gave one,
        # queue otherwise (matches() semantics); keep them apart.
        approval_pairs = {(q, k) for _r, q, k, a in deferred
                          if a is None and q is not None and k is not None}
        removed = False
        pending = self._pending_operation_queue()
        kept = []
        for item in pending:
            if item.get("relationship_id"):
                if item["relationship_id"] in rids:
                    removed = True
                    continue
            elif (legacy_source_queue(item), item.get("key")) \
                    in pending_pairs:
                removed = True
                continue
            kept.append(item)
        if len(kept) != len(pending):
            pending[:] = kept
        approvals = self._state.get("pending_approval", [])
        kept = []
        for item in approvals:
            if item.get("relationship_id"):
                if item["relationship_id"] in rids:
                    removed = True
                    continue
            elif (item.get("kind"), item.get("key")) in approval_kinds \
                    or (legacy_source_queue(item), item.get("key")) \
                    in approval_pairs:
                removed = True
                continue
            kept.append(item)
        if len(kept) != len(approvals):
            self._state["pending_approval"] = kept
            self._state["approval_reconfirm_required"] = True
            removed = True
        if removed:
            # 配对复活取消待删/待批：不写审计（流水噪音，见
            # test_delete_workflow 注释），但必须进统一事件
            # 记录，否则用户只看到清单项静默消失（2026-12-21
            # 信息沟通面统一口径）。
            self._record_event(
                "pending_cancelled", "待删已取消",
                "配对文件已恢复，对应待删项已取消，不删除")
        return removed

    def _detect_shared_operations(self, lanes=None, snapshot=None,
                                  budget_seconds=None):
        """One detect pass (or one budgeted slice of it).

        Lane passes stamp ``*_last_detect`` when they START, not
        when they finish: a pass that cannot finish inside one
        tick continues from its cursor next tick instead of every
        lane staying due forever and re-running the full scan
        from scratch — the self-lock that froze detection. With
        ``budget_seconds`` (the tick path) collection slices
        under a deadline; direct calls without a budget run the
        complete pass synchronously, bootstraps included, exactly
        as before. The graph persists once, only when it changed
        structurally, before any operation is emitted; a persist
        failure still blocks emission fail-closed.
        """
        if self._lifecycle_cycle_blocked():
            return []
        enabled = {lane for queue, lane in QUEUE_LANES.items()
                   if self._source_operation_enabled(queue)}
        requested = enabled if lanes is None else set(lanes) & enabled
        if not requested:
            return []
        cursors = getattr(self, "_detect_cursors", None)
        if cursors is None:
            cursors = self._detect_cursors = {}
        starting = [lane for lane in requested if lane not in cursors]
        if snapshot is None:
            if budget_seconds is None:
                if "music" in starting:
                    self._music_bootstrap(save=False)
                if "adult" in starting:
                    self._adult_bootstrap()
            slice_start = time.time()
            deadline = (slice_start + budget_seconds / 2
                        if budget_seconds is not None else None)
            loop_deadline = (slice_start + budget_seconds
                             if budget_seconds is not None else None)
            try:
                snapshot = self._collect_shared_facts(
                    lanes=requested, deadline=deadline, cursors=cursors)
            except RuntimeError as exc:
                self._state_conflict = True
                self._audit("relationship_graph_unavailable", "linkage",
                            f"关系图未能安全持久化，本轮不创建待删操作：{type(exc).__name__}")
                return []
        if snapshot is not None and budget_seconds is not None \
                and "loop_deadline" not in locals():
            loop_deadline = time.time() + budget_seconds
        elif budget_seconds is None:
            loop_deadline = None
        changed = False
        self._deferred_drops = set()
        for lane in starting:
            self._state[lane + "_last_detect"] = time.time()
            if lane in ("music", "adult"):
                # Historical commit shape: music/adult stamps were
                # persisted by the detect commit; the video stamp
                # rides along with the next save instead of forcing
                # one on an otherwise unchanged pass.
                changed = True
        plans = self._plan_shared_operations(snapshot)
        store = self._relationship_store()
        pending = self._pending_operation_queue()
        approvals = self._state.get("pending_approval", [])
        # Operation indexes: present/restored bookkeeping must be
        # O(1) per entry, never a queue rebuild per fact.
        pending_by_queue_key = set()
        pending_rids = set()
        for item in pending:
            if isinstance(item, dict):
                pending_by_queue_key.add(
                    (legacy_source_queue(item), str(item.get("key"))))
                if item.get("relationship_id"):
                    pending_rids.add(item["relationship_id"])
        approval_by_kind_key = set()
        approval_rids = set()
        for item in approvals:
            if isinstance(item, dict):
                approval_by_kind_key.add(
                    (item.get("kind"), str(item.get("key"))))
                if item.get("relationship_id"):
                    approval_rids.add(item["relationship_id"])
        unresolved_rids = {rid for rid in pending_rids | approval_rids
                           if store.relation(rid) is None}
        facts = {(fact.get("ledger"), str(fact.get("key"))): fact
                 for fact in snapshot.get("facts", ())
                 if fact.get("lane") in requested}
        observations = snapshot.get("observations")
        if observations is None:
            observations = [{
                "lane": fact.get("lane"), "ledger": fact.get("ledger"),
                "key": str(fact.get("key")),
                "source_queue": fact.get("source_queue"),
                "eligible": fact.get("eligible"),
                "left_state": fact.get("left_state"),
                "right_state": fact.get("right_state"),
                "left_stat": fact.get("left_stat"),
                "right_stat": fact.get("right_stat"),
                "left_path": fact.get("left_path"),
                "right_path": fact.get("right_path"),
                "fact": fact,
            } for fact in snapshot.get("facts", ())]
        processed_keys = set() if loop_deadline is not None else None
        copy_review_cleared = 0
        unprocessed = {}
        loop_count = 0
        for obs_index, observation in enumerate(observations):
            if observation.get("lane") not in requested:
                continue
            loop_count += 1
            if loop_deadline is not None and loop_count % 256 == 0 \
                    and time.time() >= loop_deadline:
                # Slice budget spent: rewind lane cursors over the
                # unprocessed tail so the next tick resumes there
                # instead of skipping or restarting the pass.
                remaining = observations[obs_index:]
                for tail in remaining:
                    if tail.get("lane") in requested:
                        unprocessed[tail["lane"]] = \
                            unprocessed.get(tail["lane"], 0) + 1
                break
            if processed_keys is not None:
                processed_keys.add(
                    (observation.get("ledger"),
                     str(observation.get("key"))))
            fact = observation.get("fact")
            ledger, key = observation.get("ledger"), str(observation.get("key"))
            if fact is not None:
                eligible = fact.get("eligible")
                states = (fact.get("left_state"), fact.get("right_state"))
                left_stat = fact.get("left_stat") or {}
                right_stat = fact.get("right_stat") or {}
                left_path, right_path = fact.get("left_path"), fact.get("right_path")
            else:
                eligible = observation.get("eligible")
                states = (observation.get("left_state"),
                          observation.get("right_state"))
                left_stat = observation.get("left_stat") or {}
                right_stat = observation.get("right_stat") or {}
                left_path = observation.get("left_path")
                right_path = observation.get("right_path")
            if not eligible or "unknown" in states:
                continue
            entry = self._state.get(ledger, {}).get(key)
            if not isinstance(entry, Mapping):
                continue
            source_queue = observation.get("source_queue")
            if observation.get("moved"):
                # 换目录不是删除：已有待删/待批按 key 撤销（关系
                # id 已随路径变化，不能只按旧 rid 匹配）。
                pending_before = len(pending)
                pending[:] = [item for item in pending
                              if not (legacy_source_queue(item) == source_queue
                                      and str(item.get("key")) == key)]
                approvals_before = len(approvals)
                approvals[:] = [item for item in approvals
                                if not (item.get("kind") == QUEUE_KINDS.get(source_queue)
                                        and str(item.get("key")) == key)]
                if len(pending) != pending_before or len(approvals) != approvals_before:
                    self._state["approval_reconfirm_required"] = True
                    self._record_event(
                        "pending_cancelled", "待删已取消",
                        "文件只是换了目录，对应待删项已取消，不删除")
                changed = True
            if states == ("present", "present"):
                identities_match = all(
                    f"{observed.get('dev')}:{observed.get('ino')}" == key
                    for observed in (left_stat, right_stat))
                if not identities_match:
                    continue
                # 双侧都在且 inode 与账本键一致 = 硬链接身份已
                # 恢复：复制式搬移的人工确认标记随之清除，联动
                # 自动恢复，不再靠停机改状态（2026-12-22 恢复
                # 80 条硬链接后标记只能手工清）。路径没变也清，
                # 这正是原地恢复硬链接的形态。
                markers = [marker for marker in
                           ("lib_replaced", "nlink_blocked", "dry_notified",
                            "copy_moved_review")
                           if marker in entry]
                indexed = (
                    (source_queue, key) in pending_by_queue_key
                    or (QUEUE_KINDS.get(source_queue), key)
                    in approval_by_kind_key)
                if indexed:
                    # 双侧恢复（含换目录后 bootstrap 已 repoint）：
                    # 待删项的关系 id 是旧路径算的，按 queue+key
                    # 撤销，不能只按新 rid 匹配。
                    pending[:] = [item for item in pending
                                  if not (legacy_source_queue(item) == source_queue
                                          and str(item.get("key")) == key)]
                    approvals[:] = [item for item in approvals
                                    if not (item.get("kind") == QUEUE_KINDS.get(source_queue)
                                            and str(item.get("key")) == key)]
                    self._state["approval_reconfirm_required"] = True
                    self._record_event(
                        "pending_cancelled", "待删已取消",
                        "配对文件已恢复，对应待删项已取消，不删除")
                    changed = True
                elif unresolved_rids:
                    rid = relation_id_for(ledger, key, entry)
                    if rid in unresolved_rids:
                        if self._drop_relation_operations(
                                rid, source_queue, key):
                            changed = True
                for marker in markers:
                    entry.pop(marker, None)
                    changed = True
                    if marker == "copy_moved_review":
                        copy_review_cleared += 1
                if markers:
                    store = getattr(self, "_graph_store_obj", None)
                    if store is not None:
                        store.note_entry_changed(ledger, key, entry)
            elif "missing" in states:
                if self._retire_missing_shared_relation(
                        ledger, key, self._state[ledger], source_queue,
                        QUEUE_KINDS[source_queue], "link_relationship_retired",
                        defer_save=True):
                    changed = True
                elif states == ("missing", "missing"):
                    rid = relation_id_for(ledger, key, entry)
                    changed |= self._retire_relation_direct(
                        ledger, key, rid, source_queue, right_path,
                        "delete_file_obsolete",
                        "双侧端点已确认缺失，仅注销关系", defer_save=True)
        if copy_review_cleared:
            self._record_event(
                "link_copy_review_cleared", "联动已恢复",
                f"{copy_review_cleared} 份文件硬链接已恢复，"
                "人工确认标记已清除，联动删除恢复正常")
            self._audit("link_copy_review_cleared", "linkage",
                        f"硬链接恢复自动清标记 {copy_review_cleared} 条")
        if unprocessed:
            lane_cursors = snapshot.get("_lane_cursors") or {}
            for lane, count in unprocessed.items():
                cursor = lane_cursors.get(lane)
                if cursor is not None:
                    cursor["index"] = max(0, cursor["index"] - count)
                    cursors[lane] = cursor
            plans = [plan for plan in plans
                     if (plan.get("ledger"),
                         str(plan.get("relationship_key")))
                     in processed_keys]
        changed |= self._apply_deferred_drops()
        # Vouch light-ledger relations cited by enqueue plans so
        # ledger-absent execution keeps durable evidence, then
        # persist the graph once if anything structural changed.
        for plan in plans:
            if plan.get("lane") in requested \
                    and plan.get("action") == "enqueue" \
                    and plan.get("ledger") == LIGHT_LEDGER:
                key = str(plan.get("relationship_key"))
                entry = self._state.get(LIGHT_LEDGER, {}).get(key)
                if isinstance(entry, Mapping):
                    store.vouch_relation(LIGHT_LEDGER, key, dict(entry))
        try:
            if not store.persist_if_dirty():
                raise RuntimeError("relationship graph durable write failed")
        except Exception as exc:
            self._state_conflict = True
            self._audit("relationship_graph_unavailable", "linkage",
                        f"关系图未能安全持久化，本轮不创建待删操作：{type(exc).__name__}")
            return []
        # 指纹/身份变化发生在入队前时，计划被 gate 挡下（blocked）。
        # 若直接丢弃，关系永久静默卡死：用户删了库侧、原件永远
        # 留着且无任何提示（2026-12-21 测试树对齐时实证）。与
        # 入队后变化的到期处置对齐：注销关系 + 审计 + 事件记录，
        # 文件保留不删。not_single_link 等可恢复状态不在此列，
        # 等条件恢复后正常入队。
        for plan in plans:
            if plan.get("lane") not in requested or plan.get("action") != "blocked":
                continue
            if (plan.get("gate") or {}).get("code") not in (
                    "fingerprint_mismatch", "identity_mismatch"):
                continue
            ledger, key = plan.get("ledger"), str(plan.get("relationship_key"))
            entry = self._state.get(ledger, {}).get(key)
            if not isinstance(entry, Mapping):
                continue
            rid = relation_id_for(ledger, key, entry)
            if rid in self._state.get("retired_relationships", {}):
                continue
            title = entry.get("title") or key
            self._retire_relation_direct(
                ledger, key, rid, plan.get("source_queue"), plan.get("target"),
                "link_fingerprint_stale",
                "侦测时目标文件指纹与登记不一致，注销联动关系，文件保留不删",
                defer_save=True)
            self._record_event(
                "link_retired", "联动关系已注销",
                f"《{title}》文件已变化，不再联动删除，文件保留")
            changed = True
        if self._flush_move_events():
            changed = True
        # blocked 不再静默丢弃：每条关系每个阻断原因记一次事件
        # （指纹/身份注销已在上面单独处理）。用户必须看得见
        # 「为什么没删」，否则 stale 账本永远无人察觉。
        for plan in plans:
            if plan.get("lane") not in requested or plan.get("action") != "blocked":
                continue
            gate_code = (plan.get("gate") or {}).get("code")
            if gate_code in ("fingerprint_mismatch", "identity_mismatch"):
                continue
            ledger, key = plan.get("ledger"), str(plan.get("relationship_key"))
            entry = self._state.get(ledger, {}).get(key)
            if not isinstance(entry, Mapping):
                continue
            blockers = plan.get("action_blockers") or []
            notice_code = gate_code if gate_code != "ok" else ",".join(blockers)
            if not notice_code or notice_code in (
                    "already_pending", "pending_approval", "inflight_action",
                    "recently_rejected", "dry_run_already_notified"):
                continue
            if entry.get("_blocked_notice_code") == notice_code:
                continue
            entry["_blocked_notice_code"] = notice_code
            title = entry.get("title") or key
            reason = (plan.get("gate") or {}).get("reason") or notice_code
            if "copy_moved_review" in blockers:
                reason = "库侧已换新文件，人工确认前不联动删除"
            self._record_event(
                "link_blocked", "联动删除已暂停",
                f"《{title}》{reason}，文件保留不删")
            self._audit("link_blocked", plan.get("target"), reason)
            changed = True
        # 批量消失熔断：单轮同 lane 入队过多/占比过高/同父目录
        # 集中消失，几乎必然是整目录搬移或挂载异常而非真删除。
        # 冻结该 lane 入队并通知，人工确认后在详情页恢复，
        # 不自动恢复。阈值可配置、默认开。
        frozen = self._state.setdefault("linkage_frozen_lanes", {})
        if not isinstance(frozen, dict):
            frozen = self._state["linkage_frozen_lanes"] = {}
        enqueue_plans = [plan for plan in plans
                         if plan.get("lane") in requested
                         and plan.get("action") == "enqueue"]
        burst_max = int(getattr(self, "_linkage_burst_max_per_lane", 20) or 20)
        burst_ratio = float(getattr(self, "_linkage_burst_ratio", 0.10) or 0.10)
        burst_parent_max = int(getattr(
            self, "_linkage_burst_max_per_parent", 5) or 5)
        frozen_lanes_now = set()
        for lane in sorted({plan["lane"] for plan in enqueue_plans}):
            lane_plans = [plan for plan in enqueue_plans
                          if plan["lane"] == lane]
            if lane in frozen:
                frozen_lanes_now.add(lane)
                continue
            ledger_total = sum(
                len(self._state.get(ledger) or {})
                for ledger in self._LANE_LEDGERS.get(lane, ()))
            parent_counts = {}
            for plan in lane_plans:
                parent = os.path.dirname(plan.get("counterpart") or "")
                parent_counts[parent] = parent_counts.get(parent, 0) + 1
            max_parent = max(parent_counts.values(), default=0)
            trigger = None
            if len(lane_plans) > burst_max:
                trigger = f"单轮入队 {len(lane_plans)} 项，超过上限 {burst_max} 项"
            elif len(lane_plans) > burst_parent_max and ledger_total \
                    and len(lane_plans) / ledger_total > burst_ratio:
                trigger = (f"单轮入队 {len(lane_plans)} 项，占账本 "
                           f"{len(lane_plans) / ledger_total:.0%}，"
                           f"超过 {burst_ratio:.0%}")
            elif max_parent > burst_parent_max:
                trigger = f"同一目录下 {max_parent} 项同时消失"
            if trigger:
                # 熔断记录必须带触发清单：只记原因和数量时，用户
                # 在详情页无从核对是哪一批文件消失（2026-12-22
                # 成人通道熔断 13 项，名单只能事后翻状态存档）。
                # 清单只存标题与文件名，不存完整路径；最多存
                # 100 项，超出部分由 count 体现总数。
                frozen_items = []
                for plan in lane_plans[:100]:
                    entry = self._state.get(plan.get("ledger"), {}).get(
                        str(plan.get("relationship_key")))
                    title = ""
                    if isinstance(entry, Mapping):
                        title = str(entry.get("title") or "")
                    missing_name = os.path.basename(
                        plan.get("counterpart") or "")
                    frozen_items.append({
                        "title": title or missing_name,
                        "file": missing_name,
                    })
                frozen[lane] = {"ts": time.time(), "reason": trigger,
                                "count": len(lane_plans),
                                "items": frozen_items}
                frozen_lanes_now.add(lane)
                lane_label = {"video": "视频", "music": "音乐",
                              "adult": "成人"}.get(lane, lane)
                self._record_event(
                    "linkage_frozen", "联动删除已熔断",
                    f"{lane_label}联动{trigger}，疑似整目录搬移，"
                    "已冻结入队，核对后在详情页恢复")
                self._audit("linkage_frozen", lane, trigger)
                self._notify(
                    "浣熊 · 联动删除已熔断",
                    f"{lane_label}联动{trigger}，疑似整目录搬移而非"
                    "真删除，已冻结入队不删任何文件。请核对目录后"
                    "在插件详情页点「恢复联动」。")
                changed = True
        if frozen_lanes_now:
            plans = [plan for plan in plans
                     if not (plan.get("action") == "enqueue"
                             and plan.get("lane") in frozen_lanes_now)]
        emitted = []
        known_rids = pending_rids | approval_rids
        for plan in plans:
            if plan.get("lane") not in requested or plan.get("action") != "enqueue":
                continue
            ledger, key = plan.get("ledger"), str(plan.get("relationship_key"))
            fact = facts.get((ledger, key))
            if fact is None or not isinstance(self._state.get(ledger, {}).get(key), Mapping):
                continue
            entry = fact.get("entry") or {}
            rid = relation_id_for(ledger, key, entry)
            if rid in self._state.get("retired_relationships", {}):
                continue
            if rid in known_rids:
                continue
            now = time.time()
            capabilities = ["torrent-followup"]
            if entry.get("title"):
                capabilities.append("subscription-followup")
            if ledger == "adult_links":
                capabilities.append("adult-tail-cleanup")
            replaced = bool((plan.get("facts") or {}).get("generation_replaced"))
            if replaced:
                capabilities.append("generation-replaced")
                live = self._state[ledger][key]
                live["lib_replaced"] = True
                store = getattr(self, "_graph_store_obj", None)
                if store is not None:
                    store.note_entry_changed(ledger, key, live)
            presentation_reason, presentation_scene = self._presentation_for_shared_fact(
                fact, plan)
            operation = dict(copy.deepcopy(entry),
                id=uuid.uuid4().hex, operation_type="delete-file", relationship_id=rid,
                source_ledger=ledger, source_queue=plan["source_queue"],
                source=plan["lane"], kind=QUEUE_KINDS[plan["source_queue"]], key=key,
                identity_key=key, download_path=fact["right_path"], library_path=fact["left_path"],
                target=plan["target"], twin=plan["target"], counterpart=plan["counterpart"],
                origin=plan.get("origin"), detected=now,
                due=now + self._delete_delay_minutes * 60,
                dry_run_at_queue=bool(getattr(self, "_dry_run", False)),
                fingerprint_snapshot={"identity_key": key, "fp_size": entry.get("fp_size"),
                                      "fp_mtime": entry.get("fp_mtime")},
                reason=presentation_reason,
                scene=(self.SCENE_GENERATION_REPLACED if replaced else presentation_scene),
                capabilities=capabilities)
            if replaced:
                operation["gen_info"] = self._generation_info(
                    key, entry, fact["left_path"], fact["right_path"])
            pending.append(operation)
            known_rids.add(rid)
            emitted.append(operation)
            changed = True
            if "subscription-followup" in capabilities and plan.get("origin") == "lib":
                self._pause_subscription_if_needed(entry.get("title"), evidence=plan["counterpart"])
            self._notify("浣熊 · 检测到删除", f"发现关系端点缺失，{self._delete_delay_minutes} 分钟后复核对应文件。")
        if changed:
            self._save_state()
        return emitted

    def _execute_shared_operation(self, raw, approved=False):
        if self._lifecycle_cycle_blocked() or not self._side_effects_allowed():
            return False
        item = self._normalize_shared_operation(raw)
        if item is None:
            self._audit("delete_file_cancelled", raw.get("twin"), "缺少可核验的关系快照")
            return DELETE_GATE_FAILED
        if not self._source_operation_enabled(item["source_queue"]):
            return False
        context, reason = self._shared_gate_context(item)
        if context is None:
            self._audit("delete_file_cancelled", item["target"], reason)
            if "目标文件已不存在" in reason:
                self._retire_shared_operation_relation(item, "delete_file_obsolete", reason)
                return self._save_state()
            if "指纹" in reason:
                self._retire_shared_operation_relation(item, "link_fingerprint_stale", reason)
                self._save_state()
            return DELETE_GATE_FAILED
        if item.get("operation_type") == "restore-hardlink-version":
            success, why = self._execute_keep_old(item)
            item["last_error"] = why
            raw["last_error"] = why
            return bool(success)
        action_id = item.setdefault("id", uuid.uuid4().hex)
        if not self._begin_action(action_id, item):
            return False
        try:
            # Re-evaluate after the intent is durably committed. Zero is a
            # legal final fingerprint and must be passed unchanged to unlink.
            final, reason = self._shared_gate_context(item)
            if final is None:
                self._audit("delete_file_cancelled", item["target"], reason)
                self._finish_action(action_id)
                return DELETE_GATE_FAILED
            # Generation-specific wrappers may also retire a relationship;
            # commit the durable edge/tombstone before invoking the unlinker.
            self._refresh_relationship_graph(write=True)
            if not self._save_state():
                self._finish_action(action_id)
                return False
            size = self._linkage_remove_file(
                final["target"], final["key"], [final["target_root"]],
                source_path=final["counterpart"] if final["check_counterpart"] else None,
                expected_size=final.get("fp_size"), expected_mtime=final.get("fp_mtime"))
        except SafetyError as exc:
            self._audit("delete_file_cancelled", item["target"], str(exc))
            self._finish_action(action_id)
            if "指纹" in str(exc):
                self._retire_shared_operation_relation(item, "link_fingerprint_stale", str(exc))
                self._save_state()
            return DELETE_GATE_FAILED
        except OSError as exc:
            self._audit("delete_file_failed", item["target"], type(exc).__name__)
            self._finish_action(action_id)
            return False
        if self._observe_path(item["target"])[0] != "missing":
            self._audit("delete_file_unverified", item["target"], "执行后不能确认目标缺失")
            return False
        self._state.setdefault("inflight_actions", {}).pop(action_id, None)
        self._retire_shared_operation_relation(
            item, "delete_file", f"{item.get('reason') or ''}（{size} 字节）")
        cleanup_empty_dirs(item["target"], list(final["pair_roots"]))
        if "torrent-followup" in item["capabilities"]:
            self._shared_torrent_followup(item)
        if "adult-tail-cleanup" in item["capabilities"]:
            tail_ok = self._adult_records_cleanup(item["download_path"])
            if not tail_ok and os.path.dirname(item["download_path"]) not in self._state.get("adult_tail_cleanup_pending", {}):
                return False
        return self._save_state()

    def _queue_torrent_membership_retry(self, item):
        path = item.get("download_path")
        if not path:
            return
        pending = self._state.setdefault("torrent_membership_pending", {})
        previous = pending.get(path) if isinstance(pending.get(path), Mapping) else {}
        attempts = min(int(previous.get("attempts", 0) or 0) + 1, 12)
        now = time.time()
        pending[path] = {
            "title": item.get("title"), "hash": item.get("hash"),
            "source_queue": item.get("source_queue") or "pending_deletes",
            "queued": previous.get("queued", now), "attempts": attempts,
            "retry_at": now + min(300 * (2 ** (attempts - 1)), 21600),
            "item": {"download_path": path, "title": item.get("title"),
                     "hash": item.get("hash"),
                     "capabilities": ["torrent-followup"]},
        }

    def _retry_torrent_membership_pending(self):
        """Retry downloader membership checks once a previously unknown API recovers."""
        if (self._lifecycle_cycle_blocked() or getattr(self, "_dry_run", False)
                or not self._side_effects_allowed()):
            return
        pending = self._state.get("torrent_membership_pending", {})
        if not isinstance(pending, Mapping):
            return
        now = time.time()
        for path, info in list(pending.items()):
            if now < float((info or {}).get("retry_at", 0) or 0):
                continue
            raw = (info or {}).get("item")
            if not isinstance(raw, Mapping):
                raw = {"download_path": path, "title": (info or {}).get("title"),
                       "hash": (info or {}).get("hash"),
                       "capabilities": ["torrent-followup"]}
            else:
                raw = dict(raw)
            self._shared_torrent_followup(raw)

    def _shared_torrent_followup(self, item):
        # Discover ALL tasks containing this exact path. A task's current
        # full manifest, not ledger hash/progress, decides partial pause versus tail cleanup.
        status, matches = self._locate_torrent_by_path(item["download_path"])
        hashes = {match[3] for match in matches if match[3]}
        if item.get("hash"):
            hashes.add(item["hash"])
        store = self._relationship_store()
        store.sync_ledgers()
        for membership in store.memberships_for_path(item["download_path"]):
            if membership.get("torrent_hash"):
                hashes.add(membership["torrent_hash"])

        try:
            _qn, qb, _tn, tr = self._downloaders()
        except Exception:
            self._queue_torrent_membership_retry(item)
            if item.get("hash"):
                self._audit_records_kept(
                    item["hash"], item.get("title"),
                    "下载器不可用，保留任务记录并等待重试")
            return

        membership_unknown = status == "unknown"
        for thash in hashes:
            found_any = False
            all_absent = True
            partial = False
            task_unknown = status == "unknown"
            for label, inst in (("TR", tr), ("qB", qb)):
                if inst is None:
                    continue
                ok, torrents = self._query_torrents(inst)
                if not ok:
                    membership_unknown = True
                    task_unknown = True
                    all_absent = False
                    self._audit_records_kept(thash, item.get("title"),
                                             f"{label} 列表读取失败，未判断尾清")
                    continue
                torrent = next((candidate for candidate in torrents
                                if self._thash(candidate) == thash), None)
                if torrent is None:
                    continue
                found_any = True
                state, present, total, _missing = self._current_file_check(
                    inst, torrent, strict_size=False, kind=label)
                if state == "unknown" or total <= 0:
                    membership_unknown = True
                    task_unknown = True
                    all_absent = False
                    self._audit_records_kept(thash, item.get("title"),
                                             "当前完整文件清单或文件状态未知")
                    continue
                # Only actual current presence counts. Queued or approved
                # future deletes are not evidence that this task is empty.
                if present:
                    partial = True
                    all_absent = False

            if not found_any:
                continue
            if partial:
                self._state.setdefault("tail_cleanup_pending", {}).pop(thash, None)
                self._pause_partially_deleted_torrent(thash, item.get("title"))
            elif all_absent and not task_unknown:
                self._state.setdefault("tail_cleanup_pending", {})[thash] = {
                    "title": item.get("title"), "queued": time.time(),
                    "source": "file_delete"}
            elif task_unknown:
                membership_unknown = True
                self._state.setdefault("tail_cleanup_pending", {}).pop(thash, None)
            else:
                self._state.setdefault("tail_cleanup_pending", {}).pop(thash, None)

        if membership_unknown:
            self._queue_torrent_membership_retry(item)
            if item.get("hash"):
                self._audit_records_kept(
                    item["hash"], item.get("title"),
                    "下载器或种子文件清单读取失败，保留任务记录并等待重试")
        else:
            self._state.setdefault("torrent_membership_pending", {}).pop(
                item["download_path"], None)
        if hashes:
            self._save_state()
            self._process_tail_cleanup_pending()

    def _approval_for_file_operation(self, item, source_queue=None):
        approval = self._normalize_shared_operation(item, source_queue)
        if approval is None:
            raise ValueError("invalid operation snapshot")
        approval["event_id"] = item.get("id")
        approval["id"] = uuid.uuid4().hex
        return approval

    @_serialized_state
    def _run_shared_due_operations(self):
        if self._lifecycle_cycle_blocked():
            return
        pending = self._pending_operation_queue()
        if not pending or getattr(self, "_dry_run", False) or not self._side_effects_allowed():
            return
        now = time.time()
        original = copy.deepcopy(pending)
        remaining = []
        changed = False
        self._partial_pause_seen = set()
        # 执行侧单 tick 上限（熔断第二道）：到期项再多也分轮
        # 处理，每轮都有机会被人工叫停。人工批准整批不受此限。
        execute_cap = int(getattr(
            self, "_linkage_execute_max_per_tick", 20) or 20)
        executed_this_tick = 0
        try:
            for raw in list(pending):
                item = self._normalize_shared_operation(raw)
                if item is None or item.get("operation_type") not in ("delete-file", "restore-hardlink-version"):
                    remaining.append(raw)
                    continue
                if not self._source_operation_enabled(item["source_queue"]) or now < float(item.get("due", 0) or 0):
                    remaining.append(raw)
                    continue
                if executed_this_tick >= execute_cap:
                    remaining.append(raw)
                    continue
                executed_this_tick += 1
                ok, reason = self._shared_delete_gate(item)
                if not ok:
                    self._audit("delete_file_cancelled", item["target"], reason)
                    if "指纹" in reason or "已不存在" in reason:
                        self._retire_shared_operation_relation(item, "delete_file_obsolete", reason)
                    changed = True
                    continue
                if (not getattr(self, "_auto_delete", False)
                        or item.get("reconfirmation_required")):
                    # Migrated legacy-queue items must pass one explicit
                    # manual approval even when auto-delete is on.
                    approval = self._approval_for_file_operation(item)
                    if item.get("reconfirmation_required"):
                        approval["reconfirmation_required"] = True
                    self._queue_approval(approval)
                    changed = True
                    continue
                if "generation-replaced" in item["capabilities"]:
                    verdict = self._pending_generation_verdict(item)
                    item["gen_verdict"] = verdict
                    if verdict.get("winner") == "old":
                        item["operation_type"] = "restore-hardlink-version"
                try:
                    result = self.dispatch_file_operation(item["operation_type"], item)
                except Exception as exc:
                    self._audit("operation_dispatch_failed", item.get("id"), type(exc).__name__)
                    result = False
                changed = True
                if result is DELETE_GATE_FAILED:
                    continue
                if not result:
                    item["due"] = now + 300
                    item["last_error"] = item.get("last_error") or "瞬时执行或状态保存失败；5 分钟后复查"
                    remaining.append(item)
        finally:
            self._partial_pause_seen = None
        self._state["operation_pending"] = remaining
        if changed and not self._save_state():
            self._state["operation_pending"] = original
