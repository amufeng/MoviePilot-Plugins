# -*- coding: utf-8 -*-
"""Video delete linkage (split from __init__.py, v0.9.70 — pure
code motion).

The pairing ledger maps each organized file's (dev, inode) to its
download-side and library-side paths. A deletion detected on
either side queues the twin for deletion behind the safety gates
(delay, subscription stop, manifest re-checks); when a whole
torrent's files are gone its TR/qB records are cleaned up too.
The pending-deletion approval APIs live here as well.
"""
import copy
import hashlib
import os
import stat
import time
import uuid

from app.db.oper.transferhistory import TransferHistoryOper

from .common import (_serialized_state, _state_digest, logger,
                     register_fingerprint, DELETE_GATE_FAILED)
from .downloaders import tget as _dl_tget
from .releaseinfo import (compare_by_rule_group, parse_release_for_path,
                          release_chips,
                          parse_resolution as _release_parse_resolution)
from .safety import (SafetyError, cleanup_empty_dirs, is_within, parse_identity_key,
                     validate_directory_pair, validate_path,
                     verify_written_file)
from .graph_store import (LEDGER_PATH_FIELDS, LIGHT_LEDGER,
                          GraphStore, synthesize_relation)
from .shared_lifecycle import (QUEUE_KINDS, SharedLifecycleMixin,
                               adopt_legacy_queues, legacy_source_queue,
                               relation_id_for)
from .linkage_planner import plan_operations as _plan_operations


def _observe_path(path):
    """Return a three-state path observation and its lstat result.

    One lstat decides: success is ``present`` (a dangling symlink
    is present, exactly as lexists reported it), a not-found error
    is ``missing``, and any other OSError (permission, I/O) is
    ``unknown`` — never ``missing``, so an unobservable endpoint
    can never be read as deleted. This helper reports facts
    without making any destructive-safety decision.
    """
    try:
        return "present", os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing", None
    except (OSError, TypeError, ValueError):
        return "unknown", None


class LinkageMixin(SharedLifecycleMixin):
    @staticmethod
    def _observe_path(path):
        """Expose the three-state observation helper for callers/tests."""
        return _observe_path(path)

    def _source_operation_enabled(self, source_queue):
        if source_queue == "pending_deletes":
            return bool(getattr(self, "_sync_delete_enabled", False))
        if source_queue == "music_pending":
            return bool(getattr(self, "_music_enabled", False)
                        and getattr(self, "_music_ready", False))
        if source_queue == "adult_pending":
            return bool(getattr(self, "_adult_enabled", False)
                        and getattr(self, "_adult_ready", False))
        return False

    def _pending_operation_queue(self, source_queue=None):
        """Compatibility import only; schema 5 has one live queue."""
        return adopt_legacy_queues(self._state)

    def _pending_operation_source(self, item):
        return legacy_source_queue(item)

    def _relationship_store(self):
        store = getattr(self, "_graph_store_obj", None)
        if store is None:
            store = self._graph_store_obj = GraphStore(self)
        # Fail fast on an unreadable durable graph, exactly as the
        # historical eager load did: any caller touching the store
        # learns immediately that linkage is in read-only mode.
        store.graph()
        return store

    def _refresh_relationship_graph(self, *, write=False):
        """Bring the in-memory graph in sync with the ledgers
        (incremental diff, never a full rebuild/merge) and
        optionally persist it when it changed structurally."""
        store = self._relationship_store()
        store.sync_ledgers()
        if write and not store.persist_if_dirty():
            raise RuntimeError(
                "relationship graph could not be persisted safely")
        return store.read_graph()

    def _relationships_for_file(self, identity_key, sync=True):
        """All relations claiming one file identity: durable graph
        edges plus the light-ledger (music_base_map) relation
        synthesized on the fly, since base rows no longer live in
        the graph. Retired tombstones never reappear."""
        store = self._relationship_store()
        if sync:
            store.sync_ledgers()
        relations = store.relations_for_identity(identity_key)
        retired = self._state.get("retired_relationships") or {}
        relations = [relation for relation in relations
                     if relation.get("relationship_id") not in retired]
        entry = (self._state.get(LIGHT_LEDGER) or {}).get(identity_key)
        if isinstance(entry, dict):
            built = synthesize_relation(LIGHT_LEDGER, identity_key, entry)
            if built is not None:
                relation = built[0]
                rid = relation["relationship_id"]
                if rid not in retired and all(
                        existing.get("relationship_id") != rid
                        for existing in relations):
                    relations.append(relation)
        return relations

    def _relation_endpoint_paths(self, store, relation):
        paths = []
        for endpoint_id in relation.get("endpoint_ids", []):
            path = store.endpoint(endpoint_id).get("path")
            if path:
                paths.append(path)
        if not paths:
            fields = LEDGER_PATH_FIELDS.get(relation.get("source_ledger"))
            evidence = relation.get("evidence") or {}
            if fields:
                paths = [evidence.get(field) for field in fields
                         if evidence.get(field)]
        return paths

    def _remove_relationship_from_graph(self, relationship_id, save=True):
        """Retire one relationship: the tombstone in main state is
        the durable safety record (saved immediately); the graph
        edge removal persists at the next structural persist and
        can never revive past the tombstone."""
        if not relationship_id:
            return False
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            return False
        with lock:
            self._state.setdefault("retired_relationships", {})[relationship_id] = time.time()
            if save and not self._save_state():
                self._state_conflict = True
                return False
            try:
                self._relationship_store().remove_relation(relationship_id)
            except Exception as exc:
                # Tombstone is durable; a graph that cannot load
                # right now still cannot revive the relation.
                logger.warning(
                    "浣熊 关系图边移除延后（墓碑已落盘）：%s",
                    type(exc).__name__)
            return True

    def _retire_missing_shared_relation(self, ledger, key, mapping,
                                        source_queue, kind, audit_action,
                                        defer_save=False):
        """Close one missing edge while preserving live siblings."""
        relationships = self._relationships_for_file(key, sync=False)
        current = next((entry for entry in relationships
                        if entry.get("source_ledger") == ledger
                        and entry.get("source_key") == key), None)
        if current is None:
            return False
        siblings = [entry for entry in relationships
                    if entry.get("relationship_id") != current.get("relationship_id")]
        if not siblings:
            return False
        store = self._relationship_store()
        current_endpoints = set(current.get("endpoint_ids", []))
        sibling_states = [
            self._observe_path(path)[0]
            for sibling in siblings
            for endpoint_id, path in zip(
                sibling.get("endpoint_ids", []),
                self._relation_endpoint_paths(store, sibling))
            if endpoint_id not in current_endpoints]
        if "unknown" in sibling_states or "present" not in sibling_states:
            return False

        relationship_id = current.get("relationship_id")
        self._remove_relationship_from_graph(
            relationship_id, save=not defer_save)
        mapping.pop(key, None)
        store = getattr(self, "_graph_store_obj", None)
        if store is not None:
            store.note_entry_removed(ledger, key)
        self._drop_relation_operations(
            relationship_id, source_queue, key, approval_kind=kind)
        self._audit(audit_action, key,
                    f"当前端点已外部删除；仅注销该关系，保留 {len(siblings)} 条兄弟关系")
        return True

    def _remove_pending_operation(self, source_queue, *, key=None, item_id=None):
        """Remove matching entries in the unified or legacy source queue."""
        queue = self._pending_operation_queue(source_queue)
        kept = [item for item in queue
                if not (self._pending_operation_source(item) == source_queue
                        and (key is None or item.get("key") == key)
                        and (item_id is None or item.get("id") == item_id))]
        removed = len(kept) != len(queue)
        queue[:] = kept
        return removed

    def _observed_lanes(self):
        """Configured/ready patrol lanes; callers may narrow them per pass."""
        lanes = set()
        if getattr(self, "_sync_delete_enabled", False):
            lanes.add("video")
        if getattr(self, "_music_enabled", False):
            lanes.add("music")
        if getattr(self, "_adult_enabled", False):
            lanes.add("adult")
        return lanes

    @staticmethod
    def _stat_record(st):
        if st is None:
            return None
        return {"dev": st.st_dev, "ino": st.st_ino, "size": st.st_size,
                "mtime": int(st.st_mtime), "mtime_ns": getattr(st, "st_mtime_ns", None),
                "mode": st.st_mode, "nlink": st.st_nlink}

    @staticmethod
    def _lexical_within(path, root):
        """Component-wise lexical containment (no filesystem
        access). Exact ``is_within`` equivalence for the normal
        case is established by the caller via the directory-chain
        check; anything unusual falls back to ``is_within``."""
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

    @staticmethod
    def _chain_ok(directory, root, cache):
        """True when every existing component of ``directory``
        below the validated ``root`` is a non-symlink and the
        chain is unbroken — the exact condition under which
        ``validate_path`` accepts a path under that root and
        ``is_within`` agrees with lexical containment. Verdicts
        are cached per directory for the whole scan pass, so a
        music tree pays one lstat per directory, not per file."""
        if directory == root:
            return True
        cached = cache.get(directory)
        if cached is not None:
            return cached
        parent = os.path.dirname(directory)
        if parent == directory or not LinkageMixin._lexical_within(
                directory, root) and directory != root:
            cache[directory] = False
            return False
        if not LinkageMixin._chain_ok(parent, root, cache):
            cache[directory] = False
            return False
        try:
            mode = os.lstat(directory).st_mode
        except FileNotFoundError:
            # A missing intermediate directory is not a symlink
            # escape: validate_path continues past ENOENT
            # components, and realpath agrees lexically.
            cache[directory] = True
            return True
        except OSError:
            cache[directory] = False
            return False
        ok = stat.S_ISDIR(mode)
        cache[directory] = ok
        return ok

    def _path_in_root(self, path, root, chain_cache, observed):
        """Exact ``is_within(path, root, include_root=False)``
        verdict, computed lexically when the directory chain is
        symlink-free and the final component is not a symlink;
        any unusual shape falls back to the realpath check."""
        if not path or not root:
            return False
        if not self._lexical_within(path, root):
            return is_within(path, root, include_root=False)
        state, st = observed
        if state == "present" and st is not None and stat.S_ISLNK(st.st_mode):
            return is_within(path, root, include_root=False)
        directory = os.path.dirname(
            os.path.normcase(os.path.abspath(os.path.expanduser(str(path)))))
        if self._chain_ok(directory, root, chain_cache):
            return True
        return is_within(path, root, include_root=False)

    def _path_valid(self, path, root, chain_cache, observed):
        """Exact ``validate_path(path, root, include_root=False)``
        verdict for a validated root, via the cached chain check;
        alias-shaped paths fall back to ``validate_path`` itself."""
        if not path or not root:
            return False
        if not self._lexical_within(path, root):
            try:
                validate_path(path, root, include_root=False)
                return True
            except (SafetyError, OSError, TypeError, ValueError):
                return False
        state, st = observed
        if state == "unknown":
            return False
        if state == "present" and st is not None and stat.S_ISLNK(st.st_mode):
            return False
        directory = os.path.dirname(
            os.path.normcase(os.path.abspath(os.path.expanduser(str(path)))))
        return self._chain_ok(directory, root, chain_cache)

    # Lane -> ledgers scanned, in budget-priority order. Video and
    # adult are small; music carries the 23 万-row base map and is
    # the lane that slices across ticks under a time budget.
    _LANE_LEDGERS = {
        "video": ("links",),
        "adult": ("adult_links",),
        "music": (LIGHT_LEDGER, "music_album_map"),
    }
    _LANE_QUEUES = {"video": "pending_deletes", "music": "music_pending",
                    "adult": "adult_pending"}

    def _collect_shared_facts(self, lanes=None, deadline=None, cursors=None):
        """Observe ledger endpoints for the requested lanes.

        Lane-isolated and sliceable: only the requested lanes'
        ledgers are read (no whole-state deepcopy, no graph
        rebuild), each entry costs two lstats plus cached
        directory-chain verdicts, and full planner facts are
        built only for candidate entries (one side missing, or a
        replaced library generation). With ``deadline`` +
        ``cursors`` a lane scans in slices across ticks; the
        cursor carries the key list, position, accumulated lane
        errors and the directory-chain cache, so an unfinished
        pass resumes instead of restarting — the anti-self-lock
        half of the tick fix. Without them the pass is complete,
        exactly as the historical collector behaved.
        """
        requested = set(self._observed_lanes() if lanes is None else lanes)
        requested.intersection_update({"video", "music", "adult"})
        store = self._relationship_store()
        store.sync_ledgers()
        graph = store.read_graph()

        lane_roots = {"video": [], "music": [], "adult": []}
        lane_errors = {"video": set(), "music": set(), "adult": set()}

        def validated_roots(lane, pairs):
            roots = []
            if not pairs:
                lane_errors[lane].add("no_configured_pair")
            for download, library in pairs:
                try:
                    roots.append(validate_directory_pair(download, library))
                except (SafetyError, OSError, TypeError, ValueError) as exc:
                    lane_errors[lane].add(type(exc).__name__)
            lane_roots[lane] = roots

        if "video" in requested:
            validated_roots("video", self._video_pairs())
        if "music" in requested:
            validated_roots("music", self._music_pairs())
            if not getattr(self, "_music_ready", False):
                lane_errors["music"].add("lane_not_ready")
        if "adult" in requested:
            if not getattr(self, "_adult_ready", False):
                lane_errors["adult"].add("lane_not_ready")
            adult_pair = (getattr(self, "_adult_download_root", ""),
                          getattr(self, "_adult_library_root", ""))
            validated_roots("adult", [adult_pair] if all(adult_pair) else [])

        pending = list(self._state.get("operation_pending") or [])
        approvals = list(self._state.get("pending_approval") or [])
        inflight = self._state.get("inflight_actions") or {}
        activity = {"pending_count": len(pending),
                    "approval_count": len(approvals),
                    "inflight_count": len(inflight)}

        def queue_keys(items):
            keys = set()
            for item in items:
                if isinstance(item, dict):
                    source = item.get("source_queue") or {
                        "file": "pending_deletes", "music": "music_pending",
                        "adult": "adult_pending"}.get(item.get("kind"))
                    keys.add((source, str(item.get("key"))))
            return keys

        pending_keys = queue_keys(pending)
        approval_keys = queue_keys(approvals)
        inflight_keys = set()
        for record in inflight.values():
            if not isinstance(record, dict):
                continue
            candidates = [record.get("item")] + list(record.get("items") or [])
            inflight_keys.update(queue_keys(
                [item for item in candidates if isinstance(item, dict)]))
        retired = self._state.get("retired_relationships") or {}

        facts = []
        observations = []
        lane_cursors = {}
        graph_relations = {}
        graph_endpoints = {}
        graph_current = {}
        relationships_view = {}
        lane_complete = {}

        for lane in ("video", "adult", "music"):
            if lane not in requested:
                continue
            cursor = cursors.get(lane) if cursors is not None else None
            if cursor is None:
                keys = []
                for ledger in self._LANE_LEDGERS[lane]:
                    mapping = self._state.get(ledger) or {}
                    if isinstance(mapping, dict):
                        keys.extend((ledger, str(key)) for key in mapping)
                cursor = {"keys": keys, "index": 0, "errors": set(),
                          "chain_cache": {}}
                if cursors is not None:
                    cursors[lane] = cursor
            lane_cursors[lane] = cursor
            chain_cache = cursor["chain_cache"]
            errors = cursor["errors"]
            keys = cursor["keys"]
            index = cursor["index"]
            processed = 0
            while index < len(keys):
                if deadline is not None and processed >= 256 \
                        and time.time() >= deadline:
                    break
                ledger, key = keys[index]
                index += 1
                processed += 1
                entry = (self._state.get(ledger) or {}).get(key)
                if not isinstance(entry, dict):
                    continue
                observation = self._observe_entry(
                    lane, ledger, key, entry, lane_roots[lane],
                    chain_cache, errors)
                observations.append(observation)
                if observation["candidate"]:
                    fact = self._candidate_fact(
                        store, graph, observation, pending_keys,
                        approval_keys, inflight_keys, retired)
                    observation["fact"] = fact
                    facts.append(fact)
                    relation = fact.get("_relation")
                    if relation is not None:
                        rid = relation["relationship_id"]
                        graph_relations[rid] = relation
                        for endpoint in relation.get("endpoints") or []:
                            graph_endpoints[endpoint["endpoint_id"]] = endpoint
                        relationships_view.setdefault(
                            (ledger, key), []).append(relation)
                    current = store.current_generation(key)
                    if current is not None:
                        graph_current[key] = current
            cursor["index"] = index
            complete = index >= len(keys)
            lane_complete[lane] = complete
            lane_errors[lane].update(errors)
            if complete and cursors is not None:
                cursors.pop(lane, None)

        coverage = {}
        enabled = self._observed_lanes()
        for lane in ("video", "music", "adult"):
            if lane not in enabled:
                status, reason = "not_requested", "lane_disabled"
            elif lane not in requested:
                status, reason = "not_requested", "not_scanned_this_pass"
            elif not lane_complete.get(lane, True):
                status, reason = "partial", "scan_in_progress"
            elif lane_errors[lane]:
                status, reason = "blocked", sorted(lane_errors[lane])
            else:
                status, reason = "covered", "all configured roots and ledger facts observed"
            coverage[lane] = {"status": status, "reason": reason,
                              "root_pairs": len(lane_roots[lane])}
        return {"facts": facts, "observations": observations,
                "relationships": relationships_view,
                "graph": {"relationships": graph_relations,
                          "endpoints": graph_endpoints,
                          "current_generation_by_identity": graph_current},
                "activity": activity, "coverage": coverage,
                "lane_complete": lane_complete,
                "_lane_cursors": lane_cursors,
                "required_lanes": sorted(enabled),
                "captured_at": time.time()}

    # ---- 移动识别（2026-12-22 换目录误判框架修复） ----
    # 文件换目录不是删除：消失判定前先在配对根内找它搬去了哪。
    # 同 inode 找到 = 改名/平移，账本路径直接更新、联动继续；
    # 新 inode 但同名同大小唯一命中（或成人账本 delivered 路径
    # 命中）= 复制式搬移，硬链接身份已断，账本路径更新并标记
    # 人工确认，标记未清前永不自动入队删除。找不到才按真删除
    # 走原判定。索引按根缓存 60 秒，命中后逐项实查文件仍在。
    _MOVE_INDEX_TTL = 60
    _RECYCLE_BIN_NAME = ".raccoonlinkclean-recycle-bin"

    def _move_index(self, root):
        cache = getattr(self, "_move_index_cache", None)
        if cache is None:
            cache = self._move_index_cache = {}
        now = time.time()
        hit = cache.get(root)
        if hit and now - hit[0] < self._MOVE_INDEX_TTL:
            return hit[1]
        by_inode = {}
        by_name_size = {}
        if root and os.path.isdir(root):
            for dp, dn, fn in os.walk(root):
                dn[:] = [d for d in dn if d != self._RECYCLE_BIN_NAME]
                for name in fn:
                    path = os.path.join(dp, name)
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    by_inode[f"{st.st_dev}:{st.st_ino}"] = path
                    by_name_size.setdefault((name, st.st_size), []).append(path)
        index = {"by_inode": by_inode, "by_name_size": by_name_size}
        cache[root] = (now, index)
        return index

    def _adult_peer_ledger(self):
        """RaccoonAdult 的成人账本（只读）：分类迁移只更新它自家
        账本，LinkClean 账本 stale 时以它为 repoint 依据。读不到
        返回空，移动识别退回同名同大小查找。"""
        cache = getattr(self, "_adult_peer_cache", None)
        now = time.time()
        if cache and now - cache[0] < 300:
            return cache[1]
        peer = {}
        try:
            state = self.get_data("raccoonadult_state_v1",
                                  plugin_id="RaccoonAdult")
        except Exception:
            state = None
        if isinstance(state, dict):
            links = state.get("adult_links")
            if isinstance(links, dict):
                peer["links"] = links
            delivered = {}
            done = state.get("adult_done")
            if isinstance(done, dict):
                for record in done.values():
                    if not isinstance(record, dict):
                        continue
                    for path in record.get("delivered") or []:
                        if isinstance(path, str) and path:
                            delivered.setdefault(
                                os.path.basename(path), []).append(path)
            peer["delivered"] = delivered
        self._adult_peer_cache = (now, peer)
        return peer

    def _resolve_moved_counterpart(self, lane, ledger, key, entry,
                                   pair, missing_side):
        """一侧路径缺失时在配对根内找搬移后的文件。

        返回 {"kind": "rename"|"copy", "path": 新路径} 或 None。
        rename = 同 inode；copy = 新 inode 同名同大小唯一命中，
        或成人对端账本同 key / delivered 路径实存命中。"""
        left_field, right_field = LEDGER_PATH_FIELDS[ledger]
        if missing_side == "left":
            field, root = left_field, pair[1]
        else:
            field, root = right_field, pair[0]
        old_path = entry.get(field) or ""
        if not root or self._is_linkage_vol3_path(root):
            # /vol3 禁区不遍历；音乐 lane 的移动识别因此不走全库
            # 查找，靠批量熔断与复活校验兜底（见报告残余风险）。
            return None
        index = self._move_index(root)
        found = index["by_inode"].get(str(key))
        # 同 inode 还须同文件名：根内另一个硬链接（如临时多链）
        # 不是搬移后的配对文件，认错会把账本指到错误路径。
        if (found and found != old_path and os.path.lexists(found)
                and os.path.basename(found) == os.path.basename(old_path)):
            return {"kind": "rename", "path": found}
        # 成人对端账本同 key 路径：分类迁移的权威新位置。
        if lane == "adult" and missing_side == "left":
            peer = self._adult_peer_ledger()
            peer_entry = (peer.get("links") or {}).get(str(key))
            if isinstance(peer_entry, dict):
                peer_path = peer_entry.get("lib") or ""
                if (peer_path and peer_path != old_path
                        and is_within(peer_path, root, include_root=False)
                        and os.path.lexists(peer_path)):
                    try:
                        st = os.stat(peer_path)
                    except OSError:
                        st = None
                    if st is not None and stat.S_ISREG(st.st_mode):
                        kind = ("rename" if f"{st.st_dev}:{st.st_ino}" == str(key)
                                else "copy")
                        return {"kind": kind, "path": peer_path}
            # delivered 路径按文件名+大小核对。
            size = entry.get("fp_size")
            base = os.path.basename(old_path)
            for peer_path in (peer.get("delivered") or {}).get(base, []):
                if peer_path == old_path or not os.path.lexists(peer_path):
                    continue
                if not is_within(peer_path, root, include_root=False):
                    continue
                try:
                    st = os.stat(peer_path)
                except OSError:
                    continue
                if size is None or st.st_size == size:
                    kind = ("rename" if f"{st.st_dev}:{st.st_ino}" == str(key)
                            else "copy")
                    return {"kind": kind, "path": peer_path}
        size = entry.get("fp_size")
        if size is None:
            return None
        base = os.path.basename(old_path)
        candidates = [path for path in
                      index["by_name_size"].get((base, size), [])
                      if path != old_path and os.path.lexists(path)]
        # 同名同大小单独不够：通用文件名（movie.mkv）在别的条目
        # 下同名同大小是常态，误认会把真删除洗成搬移。复制识别
        # 必须父目录同名（番号目录换层级时父名不变）；旧文件
        # 直接在根下时文件名本身即条目名，唯一命中可接受。
        parent = os.path.basename(os.path.dirname(old_path))
        root_name = os.path.basename(os.path.normpath(root))
        if parent and parent != root_name:
            candidates = [path for path in candidates
                          if os.path.basename(os.path.dirname(path)) == parent]
        if len(candidates) == 1:
            return {"kind": "copy", "path": candidates[0]}
        return None

    def _apply_moved_counterpart(self, lane, ledger, key, entry,
                                 missing_side, moved):
        """把账本路径 repoint 到搬移后位置并排队事件。"""
        left_field, right_field = LEDGER_PATH_FIELDS[ledger]
        field = left_field if missing_side == "left" else right_field
        old_path = entry.get(field)
        entry[field] = moved["path"]
        if moved["kind"] == "copy":
            entry["copy_moved_review"] = {
                "from": old_path, "to": moved["path"], "ts": time.time()}
        else:
            entry.pop("copy_moved_review", None)
        store = getattr(self, "_graph_store_obj", None)
        if store is not None:
            try:
                store.note_entry_changed(ledger, key, entry)
            except Exception:
                pass
        events = getattr(self, "_pending_move_events", None)
        if events is None:
            events = self._pending_move_events = []
        events.append((lane, ledger, str(key),
                       entry.get("title") or os.path.basename(moved["path"]),
                       moved["kind"]))
        return moved

    def _flush_move_events(self):
        """把本轮移动识别结果入统一事件记录（聚合一条，避免
        批量迁移刷爆动态区只留 50 条的上限）。调用方负责落盘。"""
        events = getattr(self, "_pending_move_events", None) or []
        if not events:
            return False
        self._pending_move_events = []
        renames = [e for e in events if e[4] == "rename"]
        copies = [e for e in events if e[4] == "copy"]
        if renames:
            self._record_event(
                "link_repointed", "联动账本已更新",
                f"{len(renames)} 份文件换了目录，账本路径已更新，"
                "不按删除处理")
            self._audit("link_repointed", "linkage",
                        f"改名/平移 repoint {len(renames)} 条")
        if copies:
            names = "、".join(str(e[3])[:40] for e in copies[:3])
            self._record_event(
                "link_copy_moved", "库侧已换新文件",
                f"{len(copies)} 份文件是复制式搬移（{names}），"
                "硬链接已断，转人工确认，确认前不联动删除")
            self._audit("link_copy_moved", "linkage",
                        f"复制式搬移转人工确认 {len(copies)} 条")
        return True

    def _observe_entry(self, lane, ledger, key, entry, pairs,
                       chain_cache, errors):
        left_field, right_field = LEDGER_PATH_FIELDS[ledger]
        left_path = entry.get(left_field)
        right_path = entry.get(right_field)
        # Pair membership: lexical match first (the normal shape);
        # alias-shaped entries fall back to the exact realpath
        # verdict, preserving historical eligibility.
        pair = None
        for download, library in pairs:
            if self._lexical_within(left_path, library) and (
                    self._lexical_within(right_path, download)
                    or (lane == "music" and self._lexical_within(
                        right_path, os.path.join(download, "MUSIC")))):
                pair = (download, library)
                break
        if pair is None:
            for download, library in pairs:
                if is_within(left_path or "", library, include_root=False) and (
                        is_within(right_path or "", download, include_root=False)
                        or (lane == "music" and is_within(
                            right_path or "", os.path.join(download, "MUSIC"),
                            include_root=False))):
                    pair = (download, library)
                    break
        observation = {
            "lane": lane, "ledger": ledger, "key": key,
            "source_queue": self._LANE_QUEUES[lane], "entry": entry,
            "left_path": left_path, "right_path": right_path,
            "pair": pair, "eligible": pair is not None,
            "left_state": "unknown", "right_state": "unknown",
            "left_stat": None, "right_stat": None,
            "candidate": False, "fact": None,
        }
        if pair is None:
            errors.add("ledger_pair_unmatched")
            return observation
        left_state, left_st = self._observe_path(left_path or "")
        right_state, right_st = self._observe_path(right_path or "")
        observation["left_state"] = left_state
        observation["right_state"] = right_state
        observation["left_stat"] = self._stat_record(left_st)
        observation["right_stat"] = self._stat_record(right_st)
        observation["_left_observed"] = (left_state, left_st)
        observation["_right_observed"] = (right_state, right_st)
        if "unknown" in (left_state, right_state):
            errors.add("endpoint_unobservable")
            return observation
        # 移动识别先于消失判定：一侧缺失先在配对根内找搬移后
        # 的文件，找到即 repoint 账本、本轮按双侧存在处理，
        # 绝不把换目录当删除入队（2026-12-22 误判根因修复）。
        if (left_state, right_state) in (("missing", "present"),
                                         ("present", "missing")):
            missing_side = "left" if left_state == "missing" else "right"
            moved = self._resolve_moved_counterpart(
                lane, ledger, key, entry, pair, missing_side)
            if moved is not None:
                self._apply_moved_counterpart(
                    lane, ledger, key, entry, missing_side, moved)
                observation["moved"] = moved
                if missing_side == "left":
                    left_path = moved["path"]
                    left_state, left_st = self._observe_path(left_path)
                    observation["left_path"] = left_path
                    observation["left_state"] = left_state
                    observation["left_stat"] = self._stat_record(left_st)
                    observation["_left_observed"] = (left_state, left_st)
                else:
                    right_path = moved["path"]
                    right_state, right_st = self._observe_path(right_path)
                    observation["right_path"] = right_path
                    observation["right_state"] = right_state
                    observation["right_stat"] = self._stat_record(right_st)
                    observation["_right_observed"] = (right_state, right_st)
        states = (left_state, right_state)
        if states in (("missing", "present"), ("present", "missing")):
            observation["candidate"] = True
        elif lane == "video" and states == ("present", "present"):
            left_stat = observation["left_stat"] or {}
            if f"{left_stat.get('dev')}:{left_stat.get('ino')}" != key:
                observation["candidate"] = True
        return observation

    def _candidate_fact(self, store, graph, observation, pending_keys,
                        approval_keys, inflight_keys, retired):
        lane = observation["lane"]
        ledger = observation["ledger"]
        key = observation["key"]
        entry = observation["entry"]
        pair = observation["pair"]
        # The chain cache lives on the cursor; candidate facts are
        # few, so a fresh cache here costs a handful of lstats.
        chain_cache = {}
        if lane == "music":
            left_roots = [pair[1]]
            right_roots = [pair[0], os.path.join(pair[0], "MUSIC")]
        else:
            left_roots = [pair[1]]
            right_roots = [pair[0]]
        queue = observation["source_queue"]
        suppression = []
        if (queue, key) in pending_keys:
            suppression.append("already_pending")
        if (queue, key) in approval_keys:
            suppression.append("pending_approval")
        if (queue, key) in inflight_keys:
            suppression.append("inflight_action")
        if lane in ("music", "adult"):
            rejected = self._state.get(lane + "_rejected") or {}
            if key in rejected and time.time() - float(
                    rejected.get(key, 0) or 0) < 30 * 86400:
                suppression.append("recently_rejected")
        if entry.get("delete_rejected"):
            suppression.append("delete_rejected")
        if entry.get("copy_moved_review"):
            # 复制式搬移后硬链接身份已断：人工确认前永不自动
            # 入队，宁可联动停摆也不误删原件。
            suppression.append("copy_moved_review")
        if lane == "video" and getattr(self, "_dry_run", False) \
                and entry.get("dry_notified"):
            suppression.append("dry_run_already_notified")
        if lane == "video":
            left_missing_reason, right_missing_reason = (
                "媒体库里的文件已删除", "下载目录里的文件已删除")
            left_missing_scene, right_missing_scene = (
                self.SCENE_LIBRARY_DELETED, self.SCENE_DOWNLOAD_DELETED)
        elif lane == "music":
            left_missing_reason, right_missing_reason = (
                "音乐整理目录里的整理份已消失", "音乐做种目录里的原件已消失")
            left_missing_scene, right_missing_scene = (
                self.SCENE_MUSIC_VIEW_DELETED, self.SCENE_MUSIC_SOURCE_DELETED)
        else:
            left_missing_reason, right_missing_reason = (
                "成人库文件已删除", "成人下载原件已删除")
            left_missing_scene, right_missing_scene = (
                self.SCENE_ADULT_LIBRARY_DELETED, self.SCENE_ADULT_DOWNLOAD_DELETED)
        relation = None
        generation_record = None
        if ledger == LIGHT_LEDGER:
            built = synthesize_relation(ledger, key, entry)
            if built is not None and built[0]["relationship_id"] not in retired:
                relation = copy.deepcopy(built[0])
                relation["endpoints"] = copy.deepcopy(built[1])
                generation_record = copy.deepcopy(built[2])
        else:
            rid = relation_id_for(ledger, key, entry)
            stored = store.relation(rid) if rid else None
            if stored is not None and rid not in retired:
                relation = copy.deepcopy(stored)
                relation["endpoints"] = [
                    copy.deepcopy(store.endpoint(endpoint_id))
                    for endpoint_id in stored.get("endpoint_ids", [])]
                generation_record = copy.deepcopy(
                    store.generation_record(stored.get("file_generation_id")))
        generation_id = relation.get("file_generation_id") if relation else None
        fact = {
            "lane": lane, "source_queue": queue, "ledger": ledger, "key": key,
            "entry": copy.deepcopy(entry),
            "left_path": observation["left_path"],
            "right_path": observation["right_path"],
            "left_state": observation["left_state"],
            "right_state": observation["right_state"],
            "left_stat": observation["left_stat"],
            "right_stat": observation["right_stat"],
            "left_path_valid": self._path_valid(
                observation["left_path"], pair[1], chain_cache,
                observation["_left_observed"]),
            "right_path_valid": self._path_valid(
                observation["right_path"], pair[0], chain_cache,
                observation["_right_observed"]),
            "generation_id": generation_id,
            "left_in_scope": any(
                self._path_in_root(observation["left_path"], root,
                                   chain_cache, observation["_left_observed"])
                for root in left_roots),
            "right_in_scope": any(
                self._path_in_root(observation["right_path"], root,
                                   chain_cache, observation["_right_observed"])
                for root in right_roots),
            "eligible": True,
            "eligibility_reason": "",
            "left_missing_reason": left_missing_reason,
            "right_missing_reason": right_missing_reason,
            "left_missing_scene": left_missing_scene,
            "right_missing_scene": right_missing_scene,
            "suppressions": sorted(set(suppression)),
            "relation_refs": [relation] if relation else [],
            "generation_records": ({generation_id: generation_record}
                                   if generation_id and generation_record
                                   else {}),
            "capabilities": {"gate_read_only": True, "plan_only": True,
                             "single_link_required": True},
            "_relation": relation,
        }
        return fact

    def _plan_shared_operations(self, snapshot):
        """The single judgment logic: plan operations from one snapshot."""
        return _plan_operations(snapshot)

    def _validated_pair(self, label, source, destination):
        try:
            pair = validate_directory_pair(source, destination)
        except SafetyError as e:
            errors = getattr(self, "_path_errors", None)
            if errors is None:
                self._path_errors = errors = {}
            reason = str(e)
            if errors.get(label) != reason:
                logger.warning(f"浣熊 {label}路径无效，功能暂停：{reason}")
                errors[label] = reason
            return None
        errors = getattr(self, "_path_errors", {})
        if label in errors:
            logger.info(f"浣熊 {label}路径已通过检查")
            errors.pop(label, None)
        return pair

    @_serialized_state
    def _refresh_links_from_history(self):
        # 通用目录对：全部视频对逐条校验，任一有效即登记；历史行
        # 只按其所属的有效对登记，不属于任何有效对的行跳过。
        video_pairs = [self._validated_pair("视频", dl, lib)
                       for dl, lib in self._video_pairs()]
        video_pairs = [p for p in video_pairs if p]
        if not video_pairs:
            return
        oper = TransferHistoryOper()
        rows = []
        for day in (time.strftime("%Y-%m-%d"),
                    time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))):
            try:
                rows.extend(oper.list_by_date(day) or [])
            except Exception as e:
                logger.error(f"浣熊 读取转移记录失败: {e}")
                return
        seen = set(self._state.get("hist_seen", []))
        changed = False
        for row in rows:
            rid = getattr(row, "id", None)
            if rid is None or rid in seen:
                continue
            try:
                dest = getattr(row, "dest", None)
                src = getattr(row, "src", None)
                mode = str(getattr(row, "mode", "") or "")
                if not dest or not src or mode != "link":
                    continue
                if not any(is_within(dest, lib_r, include_root=False)
                           and is_within(src, dl_r, include_root=False)
                           for dl_r, lib_r in video_pairs):
                    continue
                count = self._register_tree_links(src, dest, getattr(row, "download_hash", None),
                                                  getattr(row, "title", None))
                if count:
                    seen.add(rid)
                    changed = True
                    logger.info(f"浣熊 登记映射: {getattr(row, 'title', None)} -> {count} 条")
            except Exception as e:
                logger.warning(f"浣熊 整理历史暂不可登记，将重试: {type(e).__name__}")
        if time.time() - float(self._state.get("last_link_rebuild", 0)) >= 6 * 3600:
            if self._rebuild_video_links(video_pairs):
                self._state["last_link_rebuild"] = time.time()
                changed = True
        if changed:
            if not self._relationship_store().persist_if_dirty():
                logger.error("浣熊 关系图未能持久化，整理历史登记将重试")
                return
            self._state["hist_seen"] = sorted(seen, key=str)[-2000:]
            self._save_state()

    def _register_tree_links(self, src_root: str, dest_root: str, thash, title):
        """Register files paired by a verified device/inode identity."""
        src_index = {}
        if os.path.isfile(src_root) and not os.path.islink(src_root):
            src_paths = [src_root]
        else:
            src_paths = []
            for base, _dirs, files in os.walk(src_root, followlinks=False):
                src_paths.extend(os.path.join(base, fn) for fn in files)
        for path in src_paths:
            if os.path.islink(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            src_index[(st.st_dev, st.st_ino)] = path

        if os.path.isfile(dest_root) and not os.path.islink(dest_root):
            dest_files = [dest_root]
        else:
            dest_files = []
            for base, _dirs, files in os.walk(dest_root, followlinks=False):
                dest_files.extend(os.path.join(base, fn) for fn in files)
        added = 0
        links = self._state["links"]
        for path in dest_files:
            if os.path.islink(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            src_path = src_index.get((st.st_dev, st.st_ino))
            if not src_path:
                continue
            key = f"{st.st_dev}:{st.st_ino}"
            old = links.get(key)
            if not old or old.get("lib") != path or old.get("dl") != src_path:
                # fp_size/fp_mtime 是配对文件的指纹（第 3 条）：双侧是
                # 同一 inode，库侧 stat 即文件本体；执行闸靠它分辨
                # 「inode 被新世代文件复用」，单靠 inode 分辨不出。
                links[key] = {"lib": path, "dl": src_path,
                              "hash": thash or (old or {}).get("hash"),
                              "title": title or (old or {}).get("title"),
                              "fp_size": st.st_size,
                              "fp_mtime": int(st.st_mtime)}
                added += 1
        if added:
            self._relationship_store().sync_ledgers({"links"})
        return added

    def _video_tree_fingerprint(self, pairs):
        """sha256 over (directory path, mtime_ns) for every directory
        in every video pair's download and library trees — the video
        counterpart of _music_tree_fingerprint（音乐侧 优化3）. Only
        directories are stat'ed. Returns None when any tree cannot
        be walked; the caller then does the full rebuild and stores
        no fingerprint. A change in any pair's tree flips the
        combined fingerprint, so one stored key covers all pairs."""
        digest = hashlib.sha256()
        try:
            for download_root, library_root in pairs:
                for tree in (download_root, library_root):
                    if not os.path.isdir(tree):
                        return None
                    for directory, dirs, _files in os.walk(tree, followlinks=False):
                        dirs.sort()
                        st = os.stat(directory)
                        digest.update(
                            f"{directory}\0{st.st_mtime_ns}\n".encode(
                                "utf-8", "surrogateescape"))
        except OSError:
            return None
        return digest.hexdigest()

    def _rebuild_video_links(self, pairs):
        """Recover current hard-link pairs without discarding missing-side history.

        Incremental fast path（审计 发现9, v0.9.112，与音乐侧同构）:
        when the directory-mtime fingerprint over ALL pairs' trees is
        unchanged, the pairing ledger is still exact and the full
        file walks are skipped. The fingerprint covers every
        directory in all pairs' trees jointly, and every pairing-relevant
        event — file created, deleted, renamed, hardlink added, or
        same-path generation replacement (unlink+create /
        rename-over / temp-link+rename, including the plugin's own
        keep-old swap) — updates the mtime of the directory holding
        the entry, so any such change anywhere flips the fingerprint
        and forces the full rebuild below. The only change invisible
        to directory mtimes is an in-place content rewrite of an
        existing file (same path, same inode): that creates/removes
        no pair, and the full rebuild would not touch such a pair
        either (existing fingerprints are never overwritten), so
        skipping is result-equivalent. Generation/deletion detection
        does not depend on this rebuild at all — _detect_deletions
        lstats every known pair on its own cycle. A full rebuild
        still runs at least once a day as a backstop.
        """
        # The fingerprint is taken BEFORE the walks below, so any
        # change landing during the rebuild makes the stored
        # fingerprint stale and forces a full rebuild next cycle
        # (self-correcting, never the other way round).
        fingerprint = self._video_tree_fingerprint(pairs)
        if (fingerprint
                and fingerprint == self._state.get("video_tree_fingerprint")
                and self._state.get("links")
                and time.time() - float(
                    self._state.get("video_last_full_rebuild", 0) or 0) <= 86400):
            return False
        source_index = {}
        for download_root, _library_root in pairs:
            for base, _dirs, files in os.walk(download_root, followlinks=False):
                for name in files:
                    path = os.path.join(base, name)
                    if os.path.islink(path):
                        continue
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    source_index[(st.st_dev, st.st_ino)] = path
        links = self._state["links"]
        changed = False
        for _download_root, library_root in pairs:
            for base, _dirs, files in os.walk(library_root, followlinks=False):
                for name in files:
                    path = os.path.join(base, name)
                    if os.path.islink(path):
                        continue
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    source = source_index.get((st.st_dev, st.st_ino))
                    if not source:
                        continue
                    key = f"{st.st_dev}:{st.st_ino}"
                    old = links.get(key)
                    if old and old.get("lib") == path and old.get("dl") == source:
                        # 路径没变的旧条目只补缺失的指纹（第 3 条），不
                        # 覆写已有指纹：覆写会把「文件已被换代」的证据
                        # 洗掉，执行闸就永远查不出 inode 复用。键在但
                        # 值为 None（早期条目留下的显式空值）同样算缺失，
                        # 逐项补齐（v0.9.109）。fp_size=0 与 fp_mtime=0
                        # 是合法值（空文件），绝不能当缺失覆盖。
                        if register_fingerprint(old, st):
                            changed = True
                        continue
                    entry = {"lib": path, "dl": source,
                             "hash": (old or {}).get("hash"),
                             "title": (old or {}).get("title")}
                    register_fingerprint(entry, st)
                    links[key] = entry
                    changed = True
        self._state["video_tree_fingerprint"] = fingerprint or ""
        self._state["video_last_full_rebuild"] = time.time()
        self._relationship_store().sync_ledgers({"links"})
        return changed


    # ============================================================
    # 删除同步
    # ============================================================
    def _pause_subscription_if_needed(self, title, evidence=None):
        if not title:
            return
        from app.db.oper.subscribe import SubscribeOper
        try:
            subs = SubscribeOper().list() or []
        except Exception as e:
            logger.error(f"浣熊 读取订阅失败: {e}")
            return
        # 匹配纪律（第三方审查 重-3）：片名与订阅名精确相等优先；
        # 只有没有精确命中时才考虑互为子串的模糊命中。任一档里
        # 命中多部就不自动停——停错订阅用户几周后才发现缺集，
        # 宁可发通知请 feng 手动确认。
        exact, fuzzy = [], []
        for sub in subs:
            name = getattr(sub, "name", None)
            if not name or getattr(sub, "state", None) != "R":
                continue
            if name == title:
                exact.append(sub)
            elif title in name or name in title:
                fuzzy.append(sub)
        candidates = exact or fuzzy
        if not candidates:
            return
        if len(candidates) > 1:
            names = "、".join(
                f"《{getattr(s, 'name', '')}》" for s in candidates)
            self._notify("浣熊 · 停订阅需要你确认",
                         f"《{title}》的文件被删除，但对得上的在订订阅有 "
                         f"{len(candidates)} 个（{names}），分不清是哪一个，"
                         "已先不停，怕停错。请你手动暂停对应的订阅。")
            return
        sub = candidates[0]
        name = getattr(sub, "name", None)
        if not self._side_effects_allowed():
            self._notify("浣熊 · 在订剧集被删",
                         f"《{name}》的文件被删除。正常情况下浣熊会暂停它的订阅，"
                         "但插件现在是试运行或只读保护状态，没有执行，请你手动暂停订阅。")
            return
        try:
            if not self._side_effects_allowed() or not self._save_state():
                return
            self._state.setdefault("inflight_actions", {})[f"subscription:{getattr(sub, 'id', '')}"] = {
                "item": {"kind": "subscription_pause", "title": title,
                         "subscription_id": getattr(sub, "id", None)},
                "started": time.time()}
            if not self._save_state():
                return
            SubscribeOper().update(getattr(sub, "id", None), {"state": "S"})
            self._state["sub_paused"].append(title)
            self._state.setdefault("inflight_actions", {}).pop(
                f"subscription:{getattr(sub, 'id', '')}", None)
            self._audit("subscription_paused", name,
                        f"触发它的被删文件：{evidence}")
            self._notify("浣熊 · 已停订阅",
                         f"检测到《{name}》的文件被删除，已暂停订阅以防 MP 补下。")
            if not self._save_state():
                self._state_conflict = True
        except Exception as e:
            logger.error(f"浣熊 停订阅失败 {name}: {e}")
        return

    def _link_hash_groups(self):
        """按种子 hash 把 links 的键预分组（审计 发现16）。

        删除批次入口算一次，整趟复用：整季删净时上百个文件同
        hash，逐文件全表扫 3900 条 links 是 O(文件数 × 全表)。
        组里只存键不存条目快照——判定一律回活账本按键复核，
        批次内被注销/改指的配对不会被旧快照误判存活。批次内
        links 只删不增（新增配对只来自独立的侦测重建流），
        故分组不会漏掉批次中新出现的同 hash 配对。"""
        groups = {}
        for k, v in self._state.get("links", {}).items():
            h = v.get("hash")
            if h:
                groups.setdefault(h, []).append(k)
        return groups

    def _hash_alive_links(self, thash, exclude_keys):
        """同 hash 是否还有存活配对（dl 文件还在磁盘上）。

        批次内（_delete_batch_link_groups 已由批次入口建好）只
        遍历该 hash 的候选键，逐个回活账本复核：键已注销、条
        目 hash 已变、dl 已消失都不算存活——与逐文件全表扫的
        输入是同一份活账本+同一时刻磁盘，结论逐项一致。非批
        次调用（属性为 None）退回全表扫，单条成本无所谓。"""
        links = self._state.get("links", {})
        groups = getattr(self, "_delete_batch_link_groups", None)
        if groups is None:
            return [v for k, v in links.items()
                    if v.get("hash") == thash and k not in exclude_keys
                    and os.path.exists(v.get("dl") or "")]
        alive = []
        for k in groups.get(thash) or []:
            if k in exclude_keys:
                continue
            v = links.get(k)
            if v is not None and v.get("hash") == thash \
                    and os.path.exists(v.get("dl") or ""):
                alive.append(v)
        return alive

    @staticmethod
    def _torrent_is_stopped(torrent) -> bool:
        """Best-effort stopped check across qB/TR torrent shapes."""
        flag = _dl_tget(torrent, "is_paused", "paused", default=None)
        if isinstance(flag, bool):
            return flag
        state = str(_dl_tget(torrent, "status", "state",
                             default="") or "").lower()
        return state == "stopped" or state.startswith("paused") \
            or state.startswith("stopped")

    def _pause_partially_deleted_torrent(self, thash, title):
        """局部删除后暂停种子（第 1 条，借鉴 MediaSyncDel）。

        同一颗种还有别的文件留在下载目录时，种子若照常运行，
        下载器校验或续传会把刚删掉的文件当未完成重新下回来，
        与删除意图正相反。暂停是整颗种粒度：宁可整颗停住，
        也不让删掉的部分复活。两个下载器都查，谁有这颗种就
        停谁；已是暂停态的不重复打扰。暂停失败只记审计，
        不阻塞删除主流程。"""
        # 批量删除一趟内按 thash 去重（审计 发现4）：整季局部删除
        # 逐文件执行时同一颗种会被反复要求暂停，每次都把两个下载
        # 器的全量清单各拉一遍；第一趟的结果（已暂停/已是暂停态/
        # 两侧都没有这颗种）在一趟内不会变。批量入口（到期执行、
        # 批准执行）在循环前把 _partial_pause_seen 置为集合、循环
        # 后复位（与 _batch_quiet_notify 同模式）；单条调用时该属
        # 性为 None，不去重、每次现查。
        seen = getattr(self, "_partial_pause_seen", None)
        if seen is not None:
            if thash in seen:
                return
            seen.add(thash)
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception as e:
            self._audit("torrent_pause_failed", title,
                        f"获取下载器失败，局部删除后未能暂停种子：{type(e).__name__}")
            return
        paused, failed = [], []
        for label, inst in (("TR", tr_inst), ("qB", qb_inst)):
            if inst is None:
                continue
            ok, torrents = self._query_torrents(inst)
            if not ok:
                failed.append(label)
                continue
            torrent = next((t for t in torrents
                            if self._thash(t) == thash), None)
            if torrent is None or self._torrent_is_stopped(torrent):
                continue
            if self._call_stop(inst, thash, kind=label):
                paused.append(label)
            else:
                failed.append(label)
        if paused:
            self._audit("torrent_paused_partial", title,
                        f"种子只删了一部分文件，已暂停 {'/'.join(paused)} 中的种子记录防回下，"
                        f"hash={str(thash)[:12]}")
            subject = f"《{title}》" if title else "这颗种子"
            self._notify("浣熊 · 种子已暂停",
                         f"{subject}有一部分文件被删，已把 "
                         f"{'/'.join(paused)} 里的这颗种子暂停，"
                         "防止下载器把删掉的文件重新下载回来。"
                         "想继续做种的话，在下载器里手动恢复即可。")
        if failed:
            self._audit("torrent_pause_failed", title,
                        f"局部删除后暂停种子未成功：{'/'.join(failed)}，"
                        f"hash={str(thash)[:12]}")

    def _queue_approval(self, item):
        """Add an item to a versioned approval batch; every change invalidates old approval."""
        item = dict(item)
        item.setdefault("id", uuid.uuid4().hex)
        item["queued"] = time.time()
        if not str(item.get("reason") or "").strip():
            # 待删条目必须带删除原因（v0.9.102 总闸兜底）：各入队
            # 路径源头已写 reason，漏写的在这里按条目自带证据与
            # 账本实据当场补出，保证清单里条条有原因可看。
            item["reason"] = self._approval_reason(item)
        if str(item.get("scene") or "").strip() not in self._KNOWN_SCENES:
            # 场景标签同理（v0.9.103 总闸兜底）：有 reason 必有
            # scene，缺失或不在全集内的一律按实据推导，保证
            # 卡片上条条有标签。
            item["scene"] = self._derive_pending_scene(item)
        self._state["pending_approval"].append(item)
        self._audit("delete_queued", item.get("twin") or item.get("name") or item.get("hash"),
                    item.get("evidence", ""))
        self._record_event(
            "delete", "待删产生",
            f"《{self._approval_item_view(item)['name']}》进待删清单，"
            f"共 {len(self._state['pending_approval'])} 项等你批准")
        self._notify_approval_digest()

    def _approval_digest(self):
        items = self._state.get("pending_approval", [])
        return _state_digest(items) if items else ""

    # Schema 5 uses one operation queue, one gate and one due lifecycle.
    # Category labels remain presentation/provenance only.

    def _purge_stale_approvals(self, kind, key):
        """Drop queued approvals for one (kind, key) and flag that
        the batch changed. This purge once existed as nine
        copy-pasted blocks across the three delete flows, and one
        copy had already drifted (the adult detector forgot the
        reconfirm flag). Returns True when anything was dropped."""
        items = self._state.get("pending_approval", [])
        kept = [p for p in items
                if not (p.get("kind") == kind and p.get("key") == key)]
        if len(kept) == len(items):
            return False
        self._state["pending_approval"] = kept
        self._state["approval_reconfirm_required"] = True
        return True

    _FILE_OPERATION_QUEUES = QUEUE_KINDS

    def dispatch_file_operation(self, operation_type, item, *,
                                source_queue=None, approved=False):
        """Dispatch by operation type, never by ledger or media category."""
        if operation_type not in ("delete-file", "restore-hardlink-version"):
            raise ValueError("unsupported file operation type")
        normalized = self._normalize_shared_operation(item, source_queue)
        if normalized is None:
            return DELETE_GATE_FAILED
        normalized["operation_type"] = operation_type
        result = self._execute_shared_operation(normalized, approved=approved)
        if normalized.get("last_error"):
            item["last_error"] = normalized["last_error"]
        return result

    def _notify_approval_digest(self, force=False):
        """待删清单通知（v0.9.104 改简洁口径）：只报条数、合计
        大小和一句「到插件页处理」；用片名不用路径，绝不出现
        确认码或任何哈希串。合计大小与视图同一套取值（账本
        指纹 fp_size、磁盘兜底，见 _approval_item_size），实在
        取不到就省略大小，不印 0.00 GB 这种假数；GB 保留一位
        小数。通知时机与节流（30 分钟）不变。自动处理模式
        （v0.9.108，auto_delete 开）下不发这条「等你批准」
        摘要——条目会被自动流程办掉，只在办完后发一条简洁
        汇总（_auto_execute_approvals）。"""
        if getattr(self, "_auto_delete", False):
            return
        items = self._state.get("pending_approval", [])
        if not items:
            return
        now = time.time()
        if not force and now - self._state.get("last_approval_notify", 0) < 1800:
            return
        self._state["last_approval_notify"] = now
        total_size = sum(self._approval_item_size(i) for i in items
                         if i.get("kind") != "record")
        if len(items) == 1:
            name = self._approval_item_view(items[0])["name"]
            size_part = (f"（{total_size / 1e9:.1f} GB）"
                         if total_size else "")
            text = f"《{name}》等 1 项在等你批准{size_part}，到插件页处理。"
        else:
            size_part = (f"（共 {total_size / 1e9:.1f} GB）"
                         if total_size else "")
            text = f"{len(items)} 项在等你批准{size_part}，到插件页处理。"
        self._notify("浣熊 · 待删清单", text)
        self._save_state()

    def _begin_action(self, action_id, item):
        if not self._side_effects_allowed():
            return False
        inflight = self._state.setdefault("inflight_actions", {})
        if action_id in inflight:
            return False
        inflight[action_id] = {"item": copy.deepcopy(item), "started": time.time()}
        if not self._save_state():
            inflight.pop(action_id, None)
            return False
        return True

    def _finish_action(self, action_id):
        self._state.setdefault("inflight_actions", {}).pop(action_id, None)
        return self._save_state()

    def _approved_batch_preflight_error(self, items):
        """Refuse approval as a whole if an approved file snapshot is stale.

        Runtime failures after preflight remain per-item; this pass only
        protects the user's batch authorization from changed file topology,
        configured-pair ownership, or recorded fingerprint facts.
        """
        for raw in items:
            if raw.get("operation_type") not in (
                    "delete-file", "restore-hardlink-version"):
                continue
            item = self._normalize_shared_operation(raw)
            if item is None:
                return "批准清单中的文件关系快照已失效"
            if not self._source_operation_enabled(item["source_queue"]):
                return "批准清单中的文件所属目录或联动开关已变化"
            if "generation-replaced" in item["capabilities"]:
                context, reason = self._shared_relation_context(item)
                valid = context is not None
            else:
                valid, reason = self._shared_delete_gate(item)
            if not valid:
                return "批准清单中的文件事实或安全快照已变化：{}".format(reason)
        return ""

    @_serialized_state
    def _execute_approved_deletes(self, batch_id=None, auto=False):
        """Execute the whole approval batch on the one-click
        approval (v0.9.107: no per-item selection any more).
        batch_id is the list fingerprint the approver saw
        (computed when the plugin page was opened); any change
        to the list since then refuses the run. 洗版换代 items
        are decided by the generation verdict (MP 洗版优先级
        逐维比较): 新版胜删旧版走既有路径，旧版胜删新版走
        撤销洗版路径 (_execute_keep_old，含全部复核闸与回滚)。
        One item failing never blocks the rest; failures are
        counted and listed with their reasons. Returns a result
        dict: executed flag plus per-kind counts and failures,
        or a refusal reason for the caller to surface."""
        refused = {"executed": False, "files": 0, "records": 0,
                   "skipped": 0, "failures": []}
        all_items = copy.deepcopy(self._state.get("pending_approval", []))
        items = all_items
        if not items:
            return dict(refused, reason="empty",
                        message="待删清单是空的，没有可执行的项。")
        if not self._side_effects_allowed():
            return dict(refused, reason="blocked",
                        message="插件当前不可执行删除（未启用、试运行或只读保护中）。")
        if self._lifecycle_cycle_blocked():
            return dict(refused, reason="cycle_blocked",
                        message="本轮巡检被安全闸冻结，已停止批准执行。")
        current_batch = self._approval_digest()
        if not batch_id or batch_id != current_batch:
            self._notify("浣熊 · 批准未执行",
                         "待删清单已经变化，刚才那次批准没有执行；请打开插件页重新查看清单。")
            return dict(refused, reason="stale",
                        message="待删清单已经变化，请刷新插件页重新查看后再批准。")
        preflight_error = self._approved_batch_preflight_error(items)
        if preflight_error:
            return dict(refused, reason="stale_relationship",
                        message="待删项的目录配置、关系或指纹在批准后已变化；整批未执行，请刷新清单重新确认。")
        batch_action = "approval:" + current_batch
        inflight = self._state.setdefault("inflight_actions", {})
        if batch_action in inflight:
            return dict(refused, reason="busy",
                        message="这批待删正在执行中，请稍等。")
        # 整批挪进在途记录（执行期间侦测流看不见它们，不会
        # 重复入队）；未处理完的条目最后回到清单。
        self._state["pending_approval"] = []
        inflight[batch_action] = {"items": items, "started": time.time()}
        if not self._save_state():
            self._state["pending_approval"] = all_items
            inflight.pop(batch_action, None)
            return dict(refused, reason="save_failed",
                        message="状态保存失败，本次批准未执行。")
        n_files = n_records = n_skip = 0
        # 自动处理汇总用（v0.9.108）：洗版删旧版/删新版分开
        # 计数、实际腾出的体积（按被删输家的文件大小计）。
        gen_deleted_old = gen_deleted_new = 0
        freed_bytes = 0
        failures = []
        remaining = list(items)
        # 自动整批执行期间压住逐条子通知（如清种子记录），
        # 战果由调用方一条汇总交代；手动一键删除不受影响。
        self._batch_quiet_notify = bool(auto)
        self._partial_pause_seen = set()
        self._delete_batch_link_groups = self._link_hash_groups()
        for index, item in enumerate(items):
            if self._lifecycle_cycle_blocked():
                n_skip += len(items) - index
                for left in items[index:]:
                    failures.append({
                        "name": self._approval_item_view(left)["name"],
                        "reason": "本轮影子计划不一致，已停止执行"})
                break
            if not self._side_effects_allowed():
                n_skip += len(items) - index
                for left in items[index:]:
                    failures.append({
                        "name": self._approval_item_view(left)["name"],
                        "reason": "执行中途插件被停用或进入只读保护，未执行"})
                break
            is_file_operation = item.get("operation_type") in (
                "delete-file", "restore-hardlink-version")
            if is_file_operation:
                item["approved_digest"] = current_batch
                item["approved_at"] = time.time()
            kind = item.get("kind")
            fail_reason = "安全终核未通过或动作未完成"
            try:
                if kind == "record":
                    success = self._remove_one_record(item.get("hash"), item.get("name"),
                                                      source=item.get("source", "TR"))
                    n_records += int(bool(success))
                elif is_file_operation:
                    normalized = self._normalize_shared_operation(item)
                    gen_verdict = None
                    gen_compare = None
                    if normalized is None or not self._source_operation_enabled(
                            normalized["source_queue"]):
                        success = False
                        fail_reason = "待删项来源已失效或当前 lane 已关闭"
                    else:
                        if "generation-replaced" in normalized["capabilities"]:
                            gen_verdict = self._generation_verdict(normalized)
                            normalized["gen_verdict"] = gen_verdict
                            gen_compare = self._generation_compare(normalized) or {}
                            self._audit(
                                "generation_verdict",
                                normalized.get("target") or normalized.get("name"),
                                f"《{normalized.get('title') or ''}》判定保留"
                                f"{'新版' if gen_verdict['winner'] == 'new' else '旧版'}"
                                f"（{gen_verdict['dimension']}）：{gen_verdict['basis']}")
                            if gen_verdict["winner"] == "old":
                                normalized["operation_type"] = "restore-hardlink-version"
                            else:
                                normalized["operation_type"] = "delete-file"
                        ok, fail_reason = self._shared_delete_gate(normalized)
                        if ok:
                            success = self.dispatch_file_operation(
                                normalized["operation_type"], normalized,
                                source_queue=normalized["source_queue"], approved=True)
                            fail_reason = ("安全终核通过并完成" if success else
                                           normalized.get("last_error")
                                           or "动作未完成，已保留审计供人工复核")
                        elif "还在下载" in fail_reason or "正在下载" in fail_reason:
                            fail_reason = "对应的种子还在下载中，已中止（什么都没动）"
                        else:
                            success = False
                    n_files += int(bool(success))
                    if success and normalized is not None:
                        if gen_verdict is None:
                            freed_bytes += self._approval_item_size(item)
                        elif gen_verdict["winner"] == "old":
                            gen_deleted_new += 1
                            freed_bytes += int(gen_compare.get("new_size") or 0)
                        else:
                            gen_deleted_old += 1
                            freed_bytes += int(gen_compare.get("old_size") or 0)
                else:
                    success = False
            except Exception as exc:
                success = False
                fail_reason = f"执行异常（{type(exc).__name__}）"
                self._audit("approved_delete_error", item.get("id"), type(exc).__name__)
            if not success:
                n_skip += 1
                failures.append({
                    "name": self._approval_item_view(item)["name"],
                    "reason": fail_reason})
                self._state.setdefault("legacy_pending_review", []).append({
                    "id": item.get("id") or uuid.uuid4().hex,
                    "kind": "approval_failed", "item": item,
                    "status": "needs_review", "reason": "批准后安全终核未通过或动作未完成"})
                self._audit("approved_delete_skipped", item.get("twin") or item.get("name"),
                            f"一键删除未执行：{fail_reason}；已转人工复核")
            remaining.pop(0)
            self._state.setdefault("inflight_actions", {})[batch_action]["items"] = copy.deepcopy(remaining)
            if not self._save_state():
                break
        else:
            remaining = []
        self._batch_quiet_notify = False
        self._partial_pause_seen = None
        self._delete_batch_link_groups = None
        for item in remaining:
            item.pop("approved_digest", None)
            item.pop("approved_at", None)
            item["reconfirmation"] = uuid.uuid4().hex
        # 未处理完的条目回到清单，保持原始相对顺序。
        keep = {id(i) for i in remaining}
        self._state["pending_approval"] = [i for i in all_items
                                           if id(i) in keep]
        self._state.setdefault("inflight_actions", {}).pop(batch_action, None)
        if self._state.get("pending_approval"):
            self._state["approval_reconfirm_required"] = True
        else:
            self._state.pop("approval_reconfirm_required", None)
        self._audit("approval_executed", "pending_approval",
                    f"files={n_files} records={n_records} skipped={n_skip}")
        # 统一事件记录：执行结果先入账再落盘（旧实现审计写在
        # 保存之后，执行记录根本没落盘，页面无从确认）。
        names = [self._approval_item_view(i)["name"] for i in items[:3]]
        history = self._state.setdefault("delete_history", [])
        history.append({
            "ts": time.time(),
            "action": "auto" if auto else "approved",
            "names": names, "count": len(items),
            "files": n_files, "records": n_records,
            "skipped": n_skip, "freed_bytes": freed_bytes})
        del history[:-20]
        parts = [f"删文件 {n_files} 个", f"清种子记录 {n_records} 条"]
        if n_skip:
            parts.append(f"{n_skip} 项转人工复核")
        if freed_bytes:
            parts.append(f"腾出 {freed_bytes / 1e9:.1f} GB")
        self._record_event(
            "delete", "自动删除" if auto else "待删已执行",
            "，".join(parts))
        self._save_state()
        if not auto:
            notify_text = (f"执行完毕：删除文件 {n_files} 个，"
                           f"清除种子记录 {n_records} 条，"
                           f"跳过并转人工复核 {n_skip} 项。")
            if failures:
                notify_text += "未执行：" + "；".join(
                    f"《{f['name']}》（{f['reason']}）" for f in failures[:5])
                if len(failures) > 5:
                    notify_text += f"；等 {len(failures)} 项"
                notify_text += "。"
            self._notify("浣熊 · 待删清单已执行", notify_text)
        return {"executed": True, "files": n_files,
                "records": n_records, "skipped": n_skip,
                "gen_deleted_old": gen_deleted_old,
                "gen_deleted_new": gen_deleted_new,
                "freed_bytes": freed_bytes,
                "failures": failures}

    def _auto_execute_approvals(self):
        """自动处理模式接管存量待批准清单（v0.9.108）：auto_delete
        开着时，pending_approval 里积压的条目（自动开启前攒下
        的）由插件自己的批准执行路径按同一套规则办掉——指纹
        用清单当前值现算，等于用户点了一键删除。办完只发一
        条简洁汇总（片名口径、不贴路径不贴码，v0.9.104 定）；
        失败条目由执行路径转人工复核留置，不重复尝试。"""
        if not getattr(self, "_auto_delete", False):
            return
        if self._state.get("approval_reconfirm_required"):
            # Migrated/quarantined approvals require one explicit manual
            # confirmation; auto-delete must never bypass that gate.
            return
        items = [item for item in self._state.get("pending_approval", [])
                 if not item.get("reconfirmation_required")]
        if not items or self._dry_run \
                or not self._side_effects_allowed():
            return
        digest = self._approval_digest()
        if not digest:
            return
        result = self._execute_approved_deletes(batch_id=digest,
                                                auto=True)
        if not result.get("executed"):
            return
        done = result["files"] + result["records"]
        detail = []
        if result.get("gen_deleted_old") or result.get("gen_deleted_new"):
            detail.append(f"删旧版 {result['gen_deleted_old']}、"
                          f"删新版 {result['gen_deleted_new']}")
        if result.get("freed_bytes"):
            detail.append(f"腾出 {result['freed_bytes'] / 1e9:.1f} GB")
        if result.get("skipped"):
            detail.append(f"{result['skipped']} 项未执行、已留置待人工复核")
        # feng 2026-12-21 定：自动删除只进页面动态，不发通知
        # （执行事件已由 _execute_approved_deletes 入账）。
        logger.info(f"浣熊 自动处理 {done} 项"
                    + ("：" + "，".join(detail) if detail else ""))

    def _record_manifest_absent(self, inst, thash, source=None, torrents=None):
        """Only the downloader's CURRENT file mapping can prove total absence.

        torrents 是调用方在同一趟 pass 内刚拉到的全量清单快照
        （审计 发现4）：串行区内新鲜度与现拉一致，省去重复拉取；
        不传时仍现拉。承重的终核本体（按当前文件映射逐个核对
        磁盘实况）不变。"""
        if torrents is None:
            ok, torrents = self._query_torrents(inst)
            if not ok:
                return False, False, "下载器种子列表读取失败"
        torrent = next((t for t in torrents if self._thash(t) == thash), None)
        if torrent is None:
            return True, False, "种子记录已不存在"
        status, present, total, _missing = self._current_file_check(
            inst, torrent, strict_size=False, kind=source)
        if status == "unknown" or total <= 0:
            return False, True, "当前文件映射、保存目录或文件访问状态未知"
        if present:
            return False, True, f"仍有 {present}/{total} 个文件存在"
        return True, True, "下载器当前全量文件映射确认均不存在"

    @_serialized_state
    def _remove_one_record(self, thash, name, source="TR", inst=None, torrents=None):
        """Clear one downloader record only after a fresh, fail-closed manifest check.

        inst/torrents 由 _remove_torrent_records 在同一趟 pass 内
        顺手传下（审计 发现4）：省去每条记录重新获取下载器实例、
        重拉全量清单。删后复查仍现拉一遍全量清单（真回读验证，
        承重，保留）。单独调用（批准执行、清道夫）不传参，行为
        与此前一致。"""
        if not self._side_effects_allowed() or not thash:
            return False
        if inst is None:
            try:
                _qn, qb_inst, _tn, tr_inst = self._downloaders()
            except Exception as e:
                logger.error(f"浣熊 获取下载器失败，保留记录 {thash}: {type(e).__name__}")
                return False
            inst = qb_inst if source == "qB" else tr_inst
        if inst is None:
            return False
        safe, exists, reason = self._record_manifest_absent(
            inst, thash, source=source, torrents=torrents)
        if not safe:
            self._audit("records_kept", name, f"{source} 终核阻止清记录：{reason}")
            return False
        if not exists:
            return True
        action_id = f"record:{source}:{thash}"
        if not self._begin_action(action_id, {"kind": "record", "hash": thash,
                                              "name": name, "source": source}):
            return False
        if not self._call_remove(inst, thash, kind=source):
            self._finish_action(action_id)
            return False
        self._state.setdefault("inflight_actions", {}).pop(action_id, None)
        self._state.setdefault("record_pending_review", []).append({
            "id": action_id, "kind": "record_remove_verify", "hash": thash,
            "name": name, "source": source, "status": "verify_required"})
        if not self._save_state():
            return False
        ok, torrents = self._query_torrents(inst)
        if not ok:
            self._audit("record_remove_unverified", name,
                        f"{source} 已请求清记录，但复查读取失败；保留在途核验状态")
            return False
        self._state["record_pending_review"] = [
            item for item in self._state.get("record_pending_review", [])
            if item.get("id") != action_id]
        if thash in {self._thash(t) for t in torrents}:
            logger.error(f"浣熊 清记录后复核仍存在: {source} {name}")
            self._save_state()
            return False
        self._audit("record_removed", name,
                    f"{source} 记录，hash={str(thash)[:12]}，全量清单终核后复查已消失")
        self._save_state()
        return True

    def _cleanup_empty_dirs(self, file_path: str):
        cleanup_empty_dirs(
            file_path, [root for pair in self._video_pairs() for root in pair])

    @_serialized_state
    def _process_tail_cleanup_pending(self):
        pending = self._state.get("tail_cleanup_pending", {})
        adult_pending = self._state.get("adult_tail_cleanup_pending", {})
        # 两个待办字典都空才收工（审查 P0-3）：旧写法只看视频字典，
        # 它为空时函数提前返回，后面的成人尾清永远轮不到处理，
        # 条目被静默饿死、无限期滞留。
        if (not pending and not adult_pending) \
                or not self._side_effects_allowed():
            return
        changed = False
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception as e:
            logger.error(f"浣熊 获取下载器失败，尾清任务保留：{type(e).__name__}")
            return
        if qb_inst is None and tr_inst is None:
            return
        for thash, info in list(pending.items()):
            if not thash:
                continue
            if time.time() < float(info.get("retry_at", 0) or 0):
                continue
            entry = self._state.setdefault("tail_cleanup_pending", {})[thash] = {
                "title": info.get("title"), "queued": info.get("queued", time.time()),
                "source": info.get("source", "file_delete"),
                "entry_path": info.get("entry_path"),
                "attempts": info.get("attempts", 0),
                "retry_at": info.get("retry_at", 0)}
            if info.get("source") == "adult":
                adult_entries = self._state.get("adult_tail_cleanup_pending", {})
                entry_path = info.get("entry_path")
                if entry_path:
                    adult_entries.pop(entry_path, None)
            if not self._remove_torrent_records(thash, info.get("title")):
                # 没清成（记录状态确认不了等）：指数退避，别每轮巡检
                # 都拿全量种子清单重查一遍、再刷一条保留审计。
                entry["attempts"] = min(int(entry.get("attempts", 0)) + 1, 12)
                entry["retry_at"] = time.time() + min(
                    300 * 2 ** (entry["attempts"] - 1), 21600)
            changed = True
        adult_pending = self._state.get("adult_tail_cleanup_pending", {})
        for entry_path, info in list(adult_pending.items()):
            if time.time() < float(info.get("retry_at", 0) or 0):
                continue
            if not os.path.lexists(entry_path):
                hashes = self._adult_entry_hashes(entry_path)
                if hashes is None:
                    info["attempts"] = min(int(info.get("attempts", 0)) + 1, 12)
                    info["retry_at"] = time.time() + min(300 * 2 ** (info["attempts"] - 1), 86400)
                    changed = True
                    continue
                all_done = True
                for thash in hashes:
                    self._state.setdefault("tail_cleanup_pending", {})[thash] = {
                        "title": info.get("entry"), "queued": info.get("queued", time.time()),
                        "source": "adult", "entry_path": entry_path}
                    if self._remove_torrent_records(thash, info.get("entry")):
                        self._state.setdefault("tail_cleanup_pending", {}).pop(thash, None)
                    else:
                        all_done = False
                if all_done:
                    adult_pending.pop(entry_path, None)
                else:
                    info["attempts"] = min(int(info.get("attempts", 0)) + 1, 12)
                    info["retry_at"] = time.time() + min(300 * 2 ** (info["attempts"] - 1), 86400)
                changed = True
        if changed:
            if not self._save_state():
                self._state["tail_cleanup_pending"] = copy.deepcopy(pending)

    def _audit_records_kept(self, thash, title, reason):
        """Audit a records_kept outcome at most once per torrent per
        day. 'Kept' is a standing state, not an event: auditing every
        retry fills the rolling 300-entry audit within minutes and
        pushes real events (deletions, record removals) out of history."""
        now = time.time()
        seen = self._state.setdefault("records_kept_audit_at", {})
        if now - float(seen.get(thash, 0) or 0) < 86400:
            return
        seen[thash] = now
        self._audit("records_kept", title, reason)

    @_serialized_state
    def _remove_torrent_records(self, thash: str, title):
        """Remove only records whose own downloader paths pass a fresh manifest check."""
        if not self._side_effects_allowed() or not thash:
            return
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception as e:
            logger.error(f"浣熊 获取下载器失败，保留联动尾清任务 {thash}: {type(e).__name__}")
            return
        if qb_inst is None and tr_inst is None:
            self._audit_records_kept(thash, title, "qB 与 TR 都不可用，保留尾清待办")
            return False
        # 只配了一个下载器时（审查 P0-3）：下面的循环本来就跳过
        # inst is None 的一侧、并把「全量清单里没有」算作该侧已完成，
        # 所以单下载器只需核验清理已配置的那个即可，与 README
        # 「只用一个也行」的口径一致；旧写法任一为空就整体堵死。
        ok_all = True
        removed = []
        for label, inst in (("TR", tr_inst), ("qB", qb_inst)):
            if inst is None:
                continue
            ok, torrents = self._query_torrents(inst)
            if not ok:
                self._audit_records_kept(thash, title, f"{label} 列表读取失败，未清记录")
                ok_all = False
                continue
            if thash not in {self._thash(t) for t in torrents}:
                # Absence from a successfully read FULL list means
                # this side is already done — the same semantics
                # _record_manifest_absent applies ("种子记录已不存在"
                # is safe/complete). Review 主-2: this branch used to
                # demand presence in BOTH lists, but IYUU's weekly
                # qB->TR transfer removes the qB task once done, so
                # single-sided records could never be cleared and the
                # tail-cleanup pending retried forever.
                continue
            if self._remove_one_record(thash, title, source=label,
                                        inst=inst, torrents=torrents):
                removed.append(label)
            else:
                ok_all = False
        if ok_all:
            pending_cleanup = self._state.get("tail_cleanup_pending", {})
            pending_cleanup.pop(thash, None)
            self._save_state()
        if removed:
            self._audit("records_removed", title,
                        f"已清 {'/'.join(removed)} 记录 hash={thash[:12]}；逐下载器全量清单核验通过")
            # 自动处理整批执行期间（_batch_quiet_notify）不逐
            # 条发这条：整批的战果由结尾一条汇总交代（v0.9.108
            # 「仅提示」口径），审计照常留痕。
            if not getattr(self, "_batch_quiet_notify", False):
                subject = f"《{title}》" if title else "相关"
                self._notify("浣熊 · 种子记录已清",
                             f"{subject}文件已删净，已清除 {'/'.join(removed)} 中的种子记录。")
        return ok_all

    def api_status(self):
        return {"success": True, "message": "", "data": {
            "links": len(self._state.get("links", {})),
            "pending_deletes": len(self._state.get("pending_deletes", [])),
            "pending_approval": len(self._state.get("pending_approval", [])),
            "dry_run": self._dry_run,
            "auto_delete": self._auto_delete,
            "audit_recent": self._state.get("audit", [])[-10:],
        }}

    # ---- 待删清单的展示与批准（v0.9.101 起：插件页一键批准） ----
    # 指纹（_approval_digest）退回后台：页面打开时算好、随按钮
    # 参数带回，接口复核一致才执行；用户不再抄写任何码。

    _APPROVAL_KIND_LABELS = {"file": "视频文件", "music": "音乐文件",
                             "adult": "成人文件", "record": "种子记录"}

    # ---- 待删场景标签全集（v0.9.103） ----
    # 每条待删入队时除了 reason（完整原因文本，进审计与条目
    # 数据）还带一个 scene 短标签，卡片上以徽片紧贴名称显示，
    # 一眼看清这条属于哪种情形。全集以入队路径实据为准：
    # 视频联动检测三情形、音乐检测三情形、成人检测两情形、
    # 清死种一情形，外加推导不明的兜底「联动删除」。
    SCENE_GENERATION_REPLACED = "洗版换代"      # 视频：库侧同路径已换新文件，删下载侧旧文件
    SCENE_LIBRARY_DELETED = "媒体库已删"        # 视频：媒体库侧文件被删，删下载侧孪生文件
    SCENE_DOWNLOAD_DELETED = "下载侧已删"       # 视频：下载侧文件被删，删媒体库侧孪生文件
    SCENE_MUSIC_VIEW_DELETED = "整理份已删"     # 音乐专辑：整理份被删，删做种目录原件
    SCENE_MUSIC_SOURCE_DELETED = "原件已删"     # 音乐做种原件被删，删整理目录整理份
    SCENE_ADULT_LIBRARY_DELETED = "成人库已删"  # 成人：成人库侧被删，删下载目录原件
    SCENE_ADULT_DOWNLOAD_DELETED = "成人原件已删"  # 成人：下载目录原件被删，删成人库整理份
    SCENE_DEAD_SEED = "清死种"                  # 清死种：校验确认文件全不在，只清种子记录
    SCENE_LINKED_DELETE = "联动删除"            # 兜底：联动删除，具体情形见 reason
    _KNOWN_SCENES = frozenset({
        SCENE_GENERATION_REPLACED, SCENE_LIBRARY_DELETED,
        SCENE_DOWNLOAD_DELETED, SCENE_MUSIC_VIEW_DELETED,
        SCENE_MUSIC_SOURCE_DELETED,
        SCENE_ADULT_LIBRARY_DELETED, SCENE_ADULT_DOWNLOAD_DELETED,
        SCENE_DEAD_SEED, SCENE_LINKED_DELETE})

    def _approval_item_size(self, item):
        size = item.get("size") or 0
        if size:
            return int(size)
        if item.get("kind") in ("file", "music", "adult"):
            fp_size = item.get("fp_size")
            if fp_size is not None:
                return int(fp_size)
            if item.get("kind") == "file":
                link = self._state.get("links", {}).get(item.get("key") or "")
                if isinstance(link, dict) and link.get("fp_size") is not None:
                    return int(link["fp_size"])
            twin = item.get("twin")
            if twin:
                try:
                    return int(os.path.getsize(twin))
                except OSError:
                    return 0
        return 0

    # ---- 洗版换代：双行标签对比 + 按判定删输家（v0.9.107） ----
    # 沿革：v0.9.105 做成两行标签对比、逐条可选删哪一版；
    # v0.9.107 feng 改口径：不再要求用户逐条确认——删哪一版
    # 由判定说了算。v0.9.108 起判定与 MP 过滤规则组同源：
    # 运行时读 MP「洗版规则组」选择指向的规则组档位串给新
    # 旧两侧打分（releaseinfo.compare_by_rule_group），读不
    # 到退内置镜像档位表；判定一律现算——存量条目里 v0.9.107
    # 逐维比较器存下的旧判定不再采信。入队时算好存进
    # gen_info，卡片网格只作信息展示并给两行打「保留/将删
    # 除」标记；一键删除与自动删除到期执行都按判定删输家
    # ——新版胜删旧版走既有管线，旧版胜删新版走下面的撤销
    # 洗版执行（媒体库换回旧版文件、删新版下载文件、清新版
    # 种子记录，含全部复核闸与回滚）。标签信息只从文件名
    # 解析，不做任何媒体探测。

    # ---- 洗版判定与 MP 规则组同源（v0.9.108） ----

    def _mp_system_config(self, key_name):
        """读 MP 系统配置（插件与 MP 同进程，走 MP 自己的
        配置层 SystemConfigOper）；读不到返回 None，绝不抛、
        绝不写。"""
        try:
            from app.db.oper.systemconfig import SystemConfigOper
            from app.schemas.types import SystemConfigKey
            key = getattr(SystemConfigKey, key_name, None)
            if key is None:
                return None
            return SystemConfigOper().get(key)
        except Exception:
            return None

    def _mp_rule_groups(self):
        """MP 当前的过滤规则组 [(组名, 档位串)]：走 MP 自己的
        application 层读（与界面同一份数据），读不到返回 []。"""
        try:
            from app.application.filtering import get_rule_groups
            groups = get_rule_groups() or []
        except Exception:
            groups = self._mp_system_config("UserFilterRuleGroups") or []
        out = []
        for group in groups:
            if isinstance(group, dict):
                name = group.get("name")
                rule_string = group.get("rule_string")
            else:
                name = getattr(group, "name", None)
                rule_string = getattr(group, "rule_string", None)
            if name and rule_string:
                out.append((str(name), str(rule_string)))
        return out

    def _effective_rule_group(self):
        """当前生效的洗版判定标准 (组名, 档位串)：MP「洗版
        规则组」选择指向的第一个存在的组；读不到/未配置返
        回 (None, None)，比较器退回内置镜像档位表。结果缓
        存 5 分钟——feng 在 MP 里改了规则组，浣熊随后自动
        跟随，不用改插件。"""
        now = time.time()
        cached = getattr(self, "_rule_group_cache", None)
        if cached and now - cached[0] < 300:
            return cached[1], cached[2]
        name = rule_string = None
        try:
            selected = self._mp_system_config(
                "BestVersionFilterRuleGroups") or []
            groups = dict(self._mp_rule_groups())
            for want in selected:
                if want in groups:
                    name, rule_string = str(want), groups[want]
                    break
        except Exception:
            name = rule_string = None
        self._rule_group_cache = (now, name, rule_string)
        return name, rule_string

    def _verdict_for(self, old_tags, new_tags, old_size, new_size):
        """洗版判定的唯一入口：按当前生效规则组给新旧两侧
        打分（compare_by_rule_group），规则组读不到时用内
        置镜像档位表。"""
        name, rule_string = self._effective_rule_group()
        return compare_by_rule_group(old_tags, new_tags, old_size,
                                     new_size, rule_string,
                                     group_name=name)

    @staticmethod
    def _path_size(path):
        """lstat 取文件大小，取不到返回 None（不编数）。"""
        if not path:
            return None
        try:
            return int(os.lstat(path).st_size) or None
        except OSError:
            return None

    @classmethod
    def _parse_resolution(cls, name):
        """从文件名解析分辨率档位（实现收口在 releaseinfo，
        这里只留同名转发，调用点与测试面不变）。"""
        return _release_parse_resolution(name)

    def _new_generation_link(self, lib, exclude_key):
        """按媒体库路径找新版自己的账本配对：洗版后新文件被
        登记成一条新配对，与旧配对同 lib 路径、key 不同。
        返回 (key, link)，找不到返回 (None, None)。"""
        if not lib:
            return None, None
        for k, v in self._state.get("links", {}).items():
            if k != exclude_key and isinstance(v, dict) \
                    and v.get("lib") == lib:
                return k, v
        return None, None

    def _generation_info(self, key, info, lib, dl):
        """洗版换代入队时把新旧两版的展示信息备好存下：标签
        只从发布名解析——旧版解析下载目录待删文件，新版优先
        解析它在下载目录里的孪生文件（发布名还完整），孪生
        还没登记才退用媒体库文件名（通常只剩分辨率）；大小
        取账本指纹/磁盘实查。new_key 记下媒体库现行文件的
        身份，删新版执行时据此复核「库里的还是入队时那个
        新版」。取不到的留 None/空，展示时省略。"""
        old_tags = parse_release_for_path(dl)
        new_key, new_link = self._new_generation_link(lib, key)
        if new_link and new_link.get("dl"):
            new_tags = parse_release_for_path(new_link["dl"])
            new_size = new_link.get("fp_size") or self._path_size(lib)
        else:
            new_tags = parse_release_for_path(lib)
            new_size = self._path_size(lib)
        if not new_key:
            try:
                st = os.lstat(lib)
                new_key = f"{st.st_dev}:{st.st_ino}"
            except OSError:
                new_key = None
        old_size = info.get("fp_size") or self._path_size(dl)
        return {
            "old_size": old_size,
            "new_size": new_size,
            "old_tags": old_tags,
            "new_tags": new_tags,
            "new_key": new_key,
            # 洗版判定（v0.9.108）：入队这一刻按 MP 规则组
            # 打分比出保留哪一版，判定与依据随条目走；一键
            # 删除与自动删除到期执行都按这个判定删输家（执
            # 行时还会按当时规则组现算，见 _generation_verdict）。
            "verdict": self._verdict_for(
                old_tags, new_tags, old_size, new_size),
        }

    @staticmethod
    def _assess_downgrade(old_rank, new_rank, old_size, new_size):
        """疑似降级判定（保守，宁漏报不误报）：主信号 = 新版
        分辨率档位明确低于旧版；次信号 = 新版体积不到旧版
        一半、且分辨率没有明确更高（同档或未知都算没更高）。
        分辨率双未知且体积不反常不标。返回 (是否疑似, 依据)。
        分辨率只吃文件名解析结果（v0.9.105 起不再有探测来源）。"""
        if old_rank and new_rank and new_rank < old_rank:
            return True, f"新版 {new_rank}p，旧版 {old_rank}p"
        if old_size and new_size and new_size * 2 < old_size:
            if not (old_rank and new_rank and new_rank > old_rank):
                pct = round(new_size / old_size * 100)
                return True, f"新版体积只有旧版的约 {pct}%"
        return False, ""

    def _generation_compare(self, item):
        """洗版换代条目的双行对比数据（视图组装用）：条目自带
        gen_info（入队时备好的，v0.9.105 格式带标签 dict）优先；
        存量条目（旧格式或无 gen_info）在视图层按账本 lib/dl
        路径与新版配对补齐——标签一律按文件名现解析，旧格式
        里存过的探测来源分辨率不再采信。不是洗版换代、或
        新旧两侧什么都取不到时返回 None。"""
        if item.get("kind") != "file":
            return None
        if self._approval_scene(item) != self.SCENE_GENERATION_REPLACED:
            return None
        gen = item.get("gen_info")
        if not isinstance(gen, dict):
            gen = {}
        _replaced, lib, dl = self._file_link_replaced(item)
        link = self._state.get("links", {}).get(item.get("key") or "")
        if not isinstance(link, dict):
            link = {}
        old_size = (gen.get("old_size") or link.get("fp_size")
                    or self._path_size(dl)
                    or self._approval_item_size(item) or None)
        old_tags = gen.get("old_tags")
        if not isinstance(old_tags, dict):
            old_tags = parse_release_for_path(dl or item.get("twin"))
        _new_key, new_link = self._new_generation_link(
            lib, item.get("key"))
        new_tags = gen.get("new_tags")
        if not isinstance(new_tags, dict):
            if new_link and new_link.get("dl"):
                new_tags = parse_release_for_path(new_link["dl"])
            else:
                new_tags = parse_release_for_path(lib)
        new_size = (gen.get("new_size")
                    or (new_link or {}).get("fp_size")
                    or self._path_size(lib))
        old_rank = old_tags.get("resolution")
        new_rank = new_tags.get("resolution")
        old_chips = release_chips(old_tags)
        new_chips = release_chips(new_tags)
        if not any((old_size, new_size, old_chips, new_chips)):
            return None
        suspected, basis = self._assess_downgrade(
            old_rank, new_rank, old_size, new_size)
        # 判定一律按当前规则组现算（v0.9.108）：gen_info 里
        # 存的判定只反映入队那一刻的标准，规则组改了要以现
        # 算为准；v0.9.107 逐维比较器存下的旧判定同样不再
        # 采信。
        verdict = self._verdict_for(old_tags, new_tags,
                                    old_size, new_size)
        return {
            "old_size": old_size, "new_size": new_size,
            "old_res": f"{old_rank}p" if old_rank else None,
            "new_res": f"{new_rank}p" if new_rank else None,
            "old_tags": old_chips, "new_tags": new_chips,
            # 洗版判定（v0.9.107）：保留哪一版 + 赢在哪一维 +
            # 人话依据。卡片据此给两行打「保留/将删除」标记，
            # 执行据此删输家。
            "verdict": verdict,
            # 按类型分列（v0.9.105 对齐展示）：卡片双行是同列
            # 网格，同类标签必须落在同一列，缺的类留空列。
            "old_cols": self._generation_cols(old_tags),
            "new_cols": self._generation_cols(new_tags),
            "suspected_downgrade": suspected,
            "downgrade_basis": basis,
        }

    def _pending_generation_verdict(self, item):
        """待删队列里洗版条目的判定：gen_info 里有标签就按
        当前规则组现算（v0.9.108，不采信入队时存的旧判定）；
        标签全缺时才退回入队时存的判定；再缺就走默认口径
        （无法判定，保留新版、删旧版）。"""
        gen = item.get("gen_info")
        if not isinstance(gen, dict):
            gen = {}
        if isinstance(gen.get("old_tags"), dict) \
                or isinstance(gen.get("new_tags"), dict):
            return self._verdict_for(gen.get("old_tags"),
                                     gen.get("new_tags"),
                                     gen.get("old_size"),
                                     gen.get("new_size"))
        verdict = gen.get("verdict")
        if isinstance(verdict, dict) \
                and verdict.get("winner") in ("new", "old"):
            return verdict
        return self._verdict_for(None, None, None, None)

    def _generation_verdict(self, item):
        """洗版条目的最终判定（执行用）：对比数据能组装就用
        按当前规则组现算的判定；组装不出来（新旧两侧标签与
        体积都取不到）时按默认口径——无法判定，保留新版、
        删旧版，与 MP 已让新版入库的事实一致。"""
        gen = self._generation_compare(item)
        if gen and isinstance(gen.get("verdict"), dict) \
                and gen["verdict"].get("winner") in ("new", "old"):
            return gen["verdict"]
        return self._verdict_for(None, None, None, None)

    @staticmethod
    def _generation_cols(tags):
        """一侧的标签 dict → 按类型分列的结构：列序固定为
        制作组/源/分辨率/编码/特性标记，缺的类为 None/空
        列表，渲染时留空列、上下不错位。字幕不单独成列
        （v0.9.106）：普通字幕标记展示层不出，特效字幕在
        解析层已归入 features、随特性列展示。"""
        if not isinstance(tags, dict):
            tags = {}
        rank = tags.get("resolution")
        return {
            "group": tags.get("group"),
            "source": tags.get("source"),
            "resolution": f"{rank}p" if rank else None,
            "codec": tags.get("codec"),
            "bitrate": tags.get("bitrate"),
            "features": list(tags.get("features") or []),
        }

    # ---- 「删除新版」执行（撤销洗版，v0.9.105） ----

    def _find_path_by_identity(self, root, identity):
        """在目录树里按 (dev, inode) 找文件路径：新版配对还没
        登记时，用它定位新版在下载目录里的孪生文件。"""
        if not root:
            return None
        wanted = tuple(identity)
        for base, _dirs, files in os.walk(root, followlinks=False):
            for name in files:
                path = os.path.join(base, name)
                if os.path.islink(path):
                    continue
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if (st.st_dev, st.st_ino) == wanted:
                    return path
        return None

    def _locate_torrent(self, thash):
        """按哈希在两个下载器里定位种子，返回
        (状态, 下载器名, 实例, 种子)：状态 found/absent/
        unknown——任一已配置下载器读不到列表、或两个下载器
        都没配，都只能报 unknown，调用方按失败即关闭处理。"""
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception:
            return "unknown", None, None, None
        saw_any = False
        for label, inst in (("TR", tr_inst), ("qB", qb_inst)):
            if inst is None:
                continue
            saw_any = True
            ok, torrents = self._query_torrents(inst)
            if not ok:
                return "unknown", None, None, None
            torrent = next((t for t in torrents
                            if self._thash(t) == thash), None)
            if torrent is not None:
                return "found", label, inst, torrent
        if not saw_any:
            return "unknown", None, None, None
        return "absent", None, None, None

    @staticmethod
    def _torrent_content_root(torrent):
        """种子的内容根路径：qB 的 content_path 是现成的全
        路径；没有就用「保存根 + 种子名」拼（TR 的 name 与
        qB 的 name 都是种子内容根名：多文件种子是顶层目录
        名、单文件种子就是文件名本身）。拼不出返回 None。"""
        content = _dl_tget(torrent, "content_path")
        if content:
            return str(content)
        root = _dl_tget(torrent, "save_path", "download_dir", "downloadDir")
        name = _dl_tget(torrent, "name")
        if root and name:
            return os.path.join(str(root), str(name))
        return None

    def _locate_torrent_by_path(self, path):
        """按文件完整路径在两个下载器里精确定位种子，返回
        (状态, [(下载器名, 实例, 种子, 哈希), ...])。
        先用种子列表自带的内容根把候选收窄到内容根盖住该
        路径的少数种子，再逐个取全量文件清单做路径全等
        比对——不用保存目录前缀模糊猜，同一目录里的其他
        种子不会误中。任一已配置下载器读不到列表、或候选
        种子的文件清单读不出来，都报 unknown（失败即关闭）；
        两个下载器都没配也报 unknown。"""
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception:
            return "unknown", []
        target = os.path.normpath(str(path))
        saw_any = False
        matches = []
        for label, inst in (("TR", tr_inst), ("qB", qb_inst)):
            if inst is None:
                continue
            saw_any = True
            ok, torrents = self._query_torrents(inst)
            if not ok:
                return "unknown", []
            for torrent in torrents:
                content = self._torrent_content_root(torrent)
                if not content:
                    continue
                content = os.path.normpath(content)
                if target != content \
                        and not target.startswith(content + os.sep):
                    continue
                try:
                    root, files = self._current_file_map(
                        inst, torrent, kind=label)
                except Exception:
                    return "unknown", []
                if not root:
                    return "unknown", []
                root = os.path.normpath(str(root))
                for rel, _size in files:
                    full = os.path.normpath(
                        os.path.join(root, *str(rel).split("/")))
                    if full == target:
                        matches.append(
                            (label, inst, torrent, self._thash(torrent)))
                        break
        if not saw_any:
            return "unknown", []
        return ("found", matches) if matches else ("absent", [])

    @staticmethod
    def _relink_path(target, source, expected_id, root):
        """把 target 路径换成 source 文件的硬链接：先在同目录
        建临时链接、核验身份，再 rename 覆盖，target 路径
        不出现空窗。成功返回 True。"""
        tmp = os.path.join(
            os.path.dirname(target),
            f".raccoonlinkclean-restore-{uuid.uuid4().hex}")
        try:
            os.link(source, tmp)
            verify_written_file(tmp, root, identity=tuple(expected_id))
            os.replace(tmp, target)
            st = os.lstat(target)
            return (st.st_dev, st.st_ino) == tuple(expected_id)
        except (OSError, SafetyError):
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return False

    @_serialized_state
    def _execute_keep_old(self, item):
        """「删除新版、保留旧版」执行核心（v0.9.105 的撤销洗版
        路径，v0.9.107 起改由洗版判定驱动）：判定说旧版胜时，
        一键删除与自动删除到期执行都走这里。动作：媒体库路径
        换回旧版文件 → 删新版下载文件（若有）→ 新版种子记录
        走既有尾清机器 → 账本恢复旧配对、注销新配对。执行前
        逐项复核，任一不过即中止、什么都不动；换回已做而删
        新版被安全闸拦下时，先回滚换回再回报。条目在待批/待删
        队列里的归属由调用方收尾，这里不碰。通知也由调用方
        按批次统一发。返回 (成功, 人话消息)。"""
        if item.get("operation_type") != "restore-hardlink-version" \
                or "generation-replaced" not in item.get("capabilities", ()):
            return False, "这条不是可核验的洗版换代恢复操作。"
        if not self._side_effects_allowed():
            return False, "插件当前不可执行删除（未启用、试运行或只读保护中）。"
        key = item.get("key")
        link = self._state.get("links", {}).get(key) \
            if isinstance(key, str) else None
        if not isinstance(link, dict) or not link.get("lib_replaced"):
            return False, ("这条配对的账本状态已经变了（不再是洗版换代），"
                           "请刷新插件页重新查看。")
        lib, old_dl = link.get("lib"), link.get("dl")
        title = item.get("title") or link.get("title") or "这部片子"
        # ---- 执行前复核（任一不过即中止，什么都不动） ----
        try:
            old_id = parse_identity_key(key)
        except SafetyError:
            return False, "旧版配对的身份记录无效，已中止。"
        if not lib or not old_dl:
            return False, "配对登记不完整，已中止。"
        pair = self._video_pair_for(lib, old_dl)
        if pair is None:
            return False, "配对不在当前视频目录对内，已中止。"
        download_root, library_root = pair
        try:
            validate_path(old_dl, download_root, include_root=False)
            validate_path(lib, library_root, include_root=False)
            ost = os.lstat(old_dl)
        except (OSError, SafetyError):
            return False, "旧版文件已不存在或无法核验，已中止（什么都没动）。"
        if (ost.st_dev, ost.st_ino) != old_id \
                or not os.path.isfile(old_dl) or os.path.islink(old_dl):
            return False, "旧版文件身份与账本不一致，已中止（什么都没动）。"
        fp_size, fp_mtime = link.get("fp_size"), link.get("fp_mtime")
        if fp_size is not None and ost.st_size != fp_size:
            return False, "旧版文件与登记指纹不一致，已中止（什么都没动）。"
        if fp_mtime is not None and int(ost.st_mtime) != int(fp_mtime):
            return False, "旧版文件与登记指纹不一致，已中止（什么都没动）。"
        if ost.st_nlink != 1:
            return False, ("旧版文件还挂着其他硬链接，状态与入队时不同，"
                           "已中止（什么都没动）。")
        # 媒体库现行文件必须仍是入队时记录的新版：身份对不上
        # 说明库里又换了更新的一版，这次撤销的对象已经变了。
        gen = item.get("gen_info") if isinstance(
            item.get("gen_info"), dict) else {}
        new_link_key, new_link = self._new_generation_link(lib, key)
        recorded_new = gen.get("new_key") or new_link_key
        try:
            lst = os.lstat(lib)
        except OSError:
            return False, "媒体库文件已不存在，状态已变，已中止（什么都没动）。"
        new_id = (lst.st_dev, lst.st_ino)
        if new_id == old_id:
            return False, "媒体库里的已经是旧版文件了，不需要再撤销洗版。"
        if not recorded_new:
            # Stock/anomalous entries without a recorded new-generation
            # identity cannot prove the library file is the version this
            # operation was queued against. Fail closed to manual review
            # instead of adopting whatever file is currently in place.
            return False, ("这条洗版条目没有登记新版身份，无法证明媒体库"
                           "文件就是入队时的新版，已中止并转人工复核"
                           "（什么都没动）。")
        try:
            expected_new = parse_identity_key(recorded_new)
        except SafetyError:
            return False, ("登记的新版身份无效，已中止并转人工复核"
                           "（什么都没动）。")
        if new_id != expected_new:
            return False, ("媒体库文件又换了新的一版，与入队时记录的"
                           "新版不是同一个，已中止（什么都没动）。")
        new_key = f"{new_id[0]}:{new_id[1]}"
        if new_link_key and new_link_key != new_key:
            # 账本里的新版登记对不上当前库文件，不拿它当据。
            new_link, new_link_key = None, None
        # 新版下载孪生：账本登记优先，没有再按 inode 扫下载目录。
        new_dl = None
        if new_link and new_link.get("dl"):
            cand = new_link["dl"]
            try:
                cst = os.lstat(cand)
                if (cst.st_dev, cst.st_ino) == new_id:
                    new_dl = cand
            except OSError:
                pass
        if new_dl is None:
            new_dl = self._find_path_by_identity(download_root, new_id)
        if lst.st_nlink != (2 if new_dl else 1):
            return False, ("新版文件还挂着其他硬链接，状态与入队时不同，"
                           "已中止（什么都没动）。")
        # 新版种子定位（三级，v0.9.109）：配对登记了 hash 就
        # 按 hash 查；没登记 hash 时按新版下载文件的完整路径
        # 去两个下载器的文件清单里精确匹配。hash 在这里只是
        # 定位种子的手段，不是安全要件——安全核验全在文件
        # 层（inode/指纹/nlink，上面已逐项过）。两级都找不
        # 到记录，说明没有任何下载任务能把新版下回来，照常
        # 按文件执行；读不到下载器状态仍按失败即关闭中止。
        new_hash = (new_link or {}).get("hash") or None
        located = []            # [(下载器名, 实例, 种子, hash)]
        locate_mode = None      # hash / path / absent
        if new_hash:
            status, label, inst, torrent = self._locate_torrent(new_hash)
            if status == "unknown":
                return False, ("读不到下载器状态，无法确认新版种子是否"
                               "已下载完，已中止（什么都没动）。")
            locate_mode = "hash"
            if status == "found":
                located = [(label, inst, torrent, new_hash)]
        elif new_dl is not None:
            status, matches = self._locate_torrent_by_path(new_dl)
            if status == "unknown":
                return False, ("读不到下载器状态，无法确认新版种子是否"
                               "已下载完，已中止（什么都没动）。")
            located = matches
            locate_mode = "path" if matches else "absent"
            if matches:
                new_hash = matches[0][3]
                # 按路径精确命中即回填账本：hash 与缺失的指纹
                # 一并补登，这条配对以后不必再走路径定位。
                if new_link is not None:
                    new_link["hash"] = new_hash
                    try:
                        nst2 = os.lstat(new_dl)
                        if new_link.get("fp_size") is None:
                            new_link["fp_size"] = nst2.st_size
                        if new_link.get("fp_mtime") is None:
                            new_link["fp_mtime"] = int(nst2.st_mtime)
                    except OSError:
                        pass
        # 定位到的任一种子还在下载/校验中，都不准动手。
        for _label, _inst, torrent, _h in located:
            if self._is_checking(torrent) \
                    or self._progress100(torrent) < 100.0:
                return False, ("新版对应的种子还在下载中（未完成），"
                               "已中止（什么都没动）。")
        # ---- 执行 ----
        action_id = f"gen-keep-old:{item.get('id')}"
        if not self._begin_action(action_id, {
                "kind": "gen_kept_old", "item": copy.deepcopy(item),
                "lib": lib, "new_key": new_key}):
            return False, "这条正在处理中或状态保存失败，请稍后再试。"
        # ① 媒体库路径换回旧版文件（临时链接 + rename，无空窗）。
        if not self._relink_path(lib, old_dl, old_id, library_root):
            self._finish_action(action_id)
            self._audit("gen_kept_old_failed", lib,
                        "换回旧版链接失败，媒体库没有动")
            return False, "换回旧版文件失败，已中止（媒体库没有动）。"
        # ② 删新版下载文件（若有）；被安全闸拦下就回滚第 ① 步。
        if new_dl is not None:
            try:
                self._linkage_remove_file(
                    new_dl, new_key, [download_root],
                    expected_size=(new_link or {}).get("fp_size"),
                    expected_mtime=(new_link or {}).get("fp_mtime"))
            except SafetyError as exc:
                rolled = self._relink_path(
                    lib, new_dl, new_id, library_root)
                self._finish_action(action_id)
                self._audit(
                    "gen_kept_old_failed", lib,
                    f"删除新版文件被安全闸拦下：{exc}；"
                    + ("已回滚，媒体库仍指向新版"
                       if rolled else "回滚失败，媒体库目前指向旧版"))
                if rolled:
                    return False, ("删除新版文件没通过安全核验，已把媒体库"
                                   "换回新版，状态与操作前一致。")
                return False, ("删除新版文件没通过安全核验；媒体库目前"
                               "指向旧版、新版下载文件还在，请勿重复操作。")
            self._cleanup_empty_dirs(new_dl)
        # 新版种子记录：与删旧版同一套尾清/局部暂停分流。
        # 处理范围 = 按路径定位到的全部记录 + 账本登记的
        # hash（登记了 hash 但记录已不在下载器时，旧口径也照
        # 样排尾清，保持不变）；同一文件被多个任务做种时
        # 逐个按分流处理。无任何记录时什么都不排。
        tail_hashes = []
        for _label, _inst, _torrent, _h in located:
            if _h and _h not in tail_hashes:
                tail_hashes.append(_h)
        if new_hash and new_hash not in tail_hashes:
            tail_hashes.append(new_hash)
        for tail_hash in tail_hashes:
            alive = self._hash_alive_links(tail_hash, {new_link_key})
            if not alive:
                self._state.setdefault(
                    "tail_cleanup_pending", {})[tail_hash] = {
                    "title": title, "queued": time.time(),
                    "source": "gen_kept_old"}
            else:
                self._pause_partially_deleted_torrent(tail_hash, title)
        # ③ 账本收尾：旧配对恢复正常、新配对注销、条目关单。
        link.pop("lib_replaced", None)
        link.pop("nlink_blocked", None)
        link.pop("delete_rejected", None)
        link.pop("dry_notified", None)
        if new_link_key:
            self._state["links"].pop(new_link_key, None)
        self._remove_pending_operation(
            "pending_deletes", key=key)
        if new_link_key:
            self._remove_pending_operation(
                "pending_deletes", key=new_link_key)
        self._finish_action(action_id)
        # 执行后回读验证：三处都对上才算成功。
        verified = True
        try:
            vst = os.lstat(lib)
            verified = (vst.st_dev, vst.st_ino) == old_id
        except OSError:
            verified = False
        if new_dl is not None and os.path.lexists(new_dl):
            verified = False
        current = self._state.get("links", {}).get(key) or {}
        if current.get("lib_replaced"):
            verified = False
        if new_link_key and new_link_key in self._state.get("links", {}):
            verified = False
        if not verified:
            self._audit("gen_kept_old_unverified", lib,
                        "撤销洗版已执行，但回读验证发现状态不一致")
            return False, ("已执行换回与删除，但回读验证发现状态不一致，"
                           "请打开插件页核对（审计里有记录）。")
        # ④ 审计（通知由调用方按批次/自动流统一发）。
        verdict = item.get("gen_verdict") or {}
        self._audit("gen_kept_old", lib,
                    f"按洗版判定保留旧版：《{title}》媒体库换回旧版文件，"
                    "新版已删除"
                    + (f"；判定依据：{verdict.get('basis')}"
                       if verdict.get("basis") else "")
                    + ("；新版配对未登记 hash，已按文件路径定位种子"
                       "并回填账本" if locate_mode == "path" else "")
                    + ("；新版无种子记录，按文件处理"
                       if locate_mode == "absent" else "")
                    + (f"，新版种子记录已排入尾清 hash={str(new_hash)[:12]}"
                       if new_hash else ""))
        self._process_tail_cleanup_pending()
        return True, f"《{title}》已保留旧版，新版已删除。"

    # 视频流旧批准项的 evidence 是这类通用占位句，只说「到点了」、
    # 不说为什么删，展示原因时不算数，须跳过后按实据推导。
    _GENERIC_APPROVAL_EVIDENCE = ("等待时间已到", "延迟到期")

    def _file_link_replaced(self, item):
        """这条视频待删的账本配对是否已洗版换代：账本上的
        lib_replaced 标记优先，标记丢了再按审计流水里
        link_generation_replaced 的 target 与账本 lib 路径对账。
        返回 (是否换代, lib 路径, dl 路径)。"""
        link = self._state.get("links", {}).get(item.get("key") or "")
        if not isinstance(link, dict):
            link = {}
        lib, dl = link.get("lib"), link.get("dl")
        replaced = bool(link.get("lib_replaced"))
        if not replaced and lib:
            replaced = any(
                a.get("action") == "link_generation_replaced"
                and a.get("target") == lib
                for a in self._state.get("audit", []))
        return replaced, lib, dl

    def _derive_pending_reason(self, item):
        """给没有自带原因的待删条目按实据补出原因（存量条目、
        旧版本入队的条目）：视频文件看账本的换代标记与审计流水，
        其余类型给该类型的兜底原因。点名具体文件、不用模糊
        指代；任何情况下都返回非空文本，保证条条有原因可看。"""
        kind = item.get("kind") or ""
        if kind == "file":
            replaced, lib, dl = self._file_link_replaced(item)
            if replaced:
                name = os.path.basename(lib) if lib else "对应文件"
                return (f"洗版换代：媒体库里的「{name}」已经换成新文件，"
                        "下载目录留着的这份是被换下来的旧文件")
            if item.get("origin") == "dl":
                name = os.path.basename(dl) if dl else "对应文件"
                return (f"下载目录里的「{name}」已删除，"
                        "媒体库里的对应文件跟着清掉")
            name = os.path.basename(lib) if lib else "对应文件"
            return (f"媒体库里的「{name}」已删除，"
                    "下载目录里的对应文件跟着清掉")
        if kind == "record":
            source = item.get("source", "TR")
            return (f"清死种：{source} 里这颗种子的文件已经校验确认"
                    "全都不在磁盘上了，只剩这条种子记录")
        if kind == "music":
            return "音乐联动删除：配对的另一侧文件已消失，这份是留下的一侧"
        if kind == "adult":
            return "成人联动删除：配对的另一侧文件已删除，这份是留下的一侧"
        return "联动删除：配对的另一侧文件已不存在，这份是留下的对应文件"

    def _approval_reason(self, item):
        """待删条目的删除原因（展示与入队兜底共用）：入队时写好
        的 reason 优先；其次是条目自带的 evidence（音乐/成人/
        清死种入队时写的就是原因本身）；只剩通用占位句时按
        账本与审计实据推导补出。"""
        reason = str(item.get("reason") or "").strip()
        if reason:
            return reason
        evidence = str(item.get("evidence") or "").strip()
        if evidence and not evidence.startswith(
                self._GENERIC_APPROVAL_EVIDENCE):
            return evidence
        return self._derive_pending_reason(item)

    def _derive_pending_scene(self, item):
        """按实据推导待删条目的场景标签（存量条目、旧版本入队
        的条目）：视频看账本换代标记/审计与 origin；音乐与成人
        都按配对端点关系和 evidence 推导；种子记录恒为清死种。
        推导不出具体情形时给兜底「联动删除」，保证条条有标签。"""
        kind = item.get("kind") or ""
        if kind == "record":
            return self.SCENE_DEAD_SEED
        if kind == "file":
            replaced, _lib, _dl = self._file_link_replaced(item)
            if replaced:
                return self.SCENE_GENERATION_REPLACED
            if item.get("origin") == "lib":
                return self.SCENE_LIBRARY_DELETED
            if item.get("origin") == "dl":
                return self.SCENE_DOWNLOAD_DELETED
            return self.SCENE_LINKED_DELETE
        if kind == "music":
            twin = item.get("twin") or ""
            if twin and twin == (item.get("view") or ""):
                # 待删目标是整理份 → 没了的是做种原件
                return self.SCENE_MUSIC_SOURCE_DELETED
            if twin and twin == (item.get("src") or ""):
                # 待删目标是做种原件 → 没了的是整理份
                return self.SCENE_MUSIC_VIEW_DELETED
            evidence = str(item.get("evidence") or "")
            if "待处理目标为音乐做种目录原件" in evidence:
                return self.SCENE_MUSIC_VIEW_DELETED
            if "待处理目标为音乐整理目录整理份" in evidence:
                return self.SCENE_MUSIC_SOURCE_DELETED
            if "待处理目标为整理目录镜像" in evidence:
                return self.SCENE_MUSIC_SOURCE_DELETED
            return self.SCENE_LINKED_DELETE
        if kind == "adult":
            twin = item.get("twin") or ""
            if twin and twin == (item.get("dl") or ""):
                # 待删目标是下载目录原件 → 没了的是成人库那份
                return self.SCENE_ADULT_LIBRARY_DELETED
            if twin and twin == (item.get("lib") or ""):
                return self.SCENE_ADULT_DOWNLOAD_DELETED
            evidence = str(item.get("evidence") or "")
            if "成人库里这份已经删了" in evidence:
                return self.SCENE_ADULT_LIBRARY_DELETED
            if "成人下载目录里这份已经不在了" in evidence:
                return self.SCENE_ADULT_DOWNLOAD_DELETED
            return self.SCENE_LINKED_DELETE
        return self.SCENE_LINKED_DELETE

    def _approval_scene(self, item):
        """待删条目的场景标签（入队落字段与展示/总闸共用）：
        条目自带且在全集内的 scene 优先，否则按实据推导。"""
        scene = str(item.get("scene") or "").strip()
        if scene in self._KNOWN_SCENES:
            return scene
        return self._derive_pending_scene(item)

    def _approval_item_view(self, item):
        """单个待删条目的展示数据：名称、大小、完整原因与
        场景标签（v0.9.103：卡片上只展示标签徽片，reason
        全文留在条目数据与审计里）。path 字段只给文件名
        （basename），不给完整路径（v0.9.106：卡片上不许
        出现完整路径糊脸，身份靠片名+场景标签认）。"""
        kind = item.get("kind") or ""
        size = self._approval_item_size(item)
        if kind == "record":
            name = item.get("name") or item.get("hash") or ""
            path = f"{item.get('source', 'TR')} 种子记录"
        else:
            name = (item.get("title") or item.get("name")
                    or os.path.basename(item.get("twin") or ""))
            path = os.path.basename(item.get("twin") or "")
        return {
            "id": item.get("id"), "kind": kind,
            "kind_label": self._APPROVAL_KIND_LABELS.get(kind, kind),
            "name": name, "path": path, "size": size,
            "evidence": item.get("evidence", ""),
            "reason": self._approval_reason(item),
            "scene": self._approval_scene(item),
            # 洗版换代才有的新旧参数对比（v0.9.104），其他
            # 场景恒为 None、卡片上不出现对比行。
            "gen": self._generation_compare(item),
        }

    def _approval_view(self):
        """待删清单的展示视图：简介页卡片与读取接口共用。每项给
        出名称、大小、删除原因与场景标签，并汇总条数、
        文件数与总大小；顶层 confirmation 是当前清单指纹（后台
        校验值，不展示给用户抄写，只随批准按钮原样带回）。
        v0.9.107 起清单只有整批一键删除/取消两条路，没有逐条
        暂缓区。"""
        items = self._state.get("pending_approval", [])
        view = [self._approval_item_view(item) for item in items]
        return {"confirmation": self._approval_digest(), "items": view,
                "count": len(view),
                "files": sum(1 for v in view if v["kind"] != "record"),
                "records": sum(1 for v in view if v["kind"] == "record"),
                "total_size": sum(v["size"] for v in view
                                  if v["kind"] != "record")}

    def _api_approval_batch(self):
        return self._approval_view()

    def api_pending(self):
        return {"success": True, "message": "",
                "data": self._api_approval_batch()}

    @staticmethod
    def _approval_batch_id(confirmation, payload):
        """清单校验值的两种到法（RT50）：页面按钮的参数由前端
        以 JSON body 发来（payload 字典）；REST 调用可走 query
        的 confirmation 参数。旧签名 def ...(self, **kwargs) 被
        FastAPI 建成必填 query 参数 kwargs，两种到法都进不来，
        按钮点了必然 422 且前端只往控制台记错、页面毫无反应。"""
        if confirmation:
            return str(confirmation).strip()
        if isinstance(payload, dict):
            return str(payload.get("confirmation")
                       or payload.get("batch_id") or "").strip()
        return ""

    def api_approve_deletes(self, confirmation: str = "",
                            payload: dict = None):
        batch_id = self._approval_batch_id(confirmation, payload)
        if not batch_id:
            return {"success": False,
                    "message": "缺少清单校验值；请刷新插件页后重试。",
                    "data": None}
        result = self._execute_approved_deletes(batch_id=batch_id)
        if not result.get("executed"):
            return {"success": False,
                    "message": result.get("message")
                    or "批准未执行，请刷新插件页重新查看清单。",
                    "data": None}
        message = (f"已执行：删除文件 {result['files']} 个，"
                   f"清除种子记录 {result['records']} 条")
        if result["skipped"]:
            message += f"，跳过并转人工复核 {result['skipped']} 项"
            for failure in result.get("failures", [])[:5]:
                message += f"；《{failure['name']}》未执行：{failure['reason']}"
        return {"success": True, "message": message + "。", "data": None}


    @_serialized_state
    def _do_reject_deletes(self):
        """Abandon the whole approval batch and stamp the items'
        30-day rejection markers （取消按钮的语义，v0.9.107 起
        只有整批一条路）。Returns the number abandoned."""
        items = self._state.get("pending_approval", [])
        self._state["pending_approval"] = []
        if not self._state["pending_approval"]:
            self._state.pop("approval_reconfirm_required", None)
        now = time.time()
        for item in items:
            if item.get("kind") == "file" and item.get("key"):
                link = self._state["links"].get(item["key"])
                if link is not None:
                    link["delete_rejected"] = True
            if item.get("kind") == "record" and item.get("hash"):
                source = item.get("source", "TR")
                self._state.setdefault("sweep_rejected", {})[f"{source}:{item['hash']}"] = now
            if item.get("kind") == "music" and item.get("key"):
                self._state.setdefault("music_rejected", {})[item["key"]] = now
            if item.get("kind") == "adult" and item.get("key"):
                self._state.setdefault("adult_rejected", {})[item["key"]] = now
        self._audit("approval_rejected", "pending_approval", f"用户驳回 {len(items)} 项待删，不执行")
        history = self._state.setdefault("delete_history", [])
        history.append({
            "ts": now, "action": "rejected", "names": [],
            "count": len(items), "files": 0, "records": 0,
            "skipped": 0, "freed_bytes": 0})
        del history[:-20]
        if items:
            self._record_event(
                "delete", "待删已取消",
                f"{len(items)} 项不删，30 天内不再进清单")
        self._save_state()
        return len(items)

    def api_reject_deletes(self, confirmation: str = "",
                           payload: dict = None):
        confirmation = self._approval_batch_id(confirmation, payload)
        if not confirmation:
            return {"success": False,
                    "message": "缺少清单校验值；请刷新插件页后重试。",
                    "data": None}
        count = self._reject_confirmed_batch(confirmation)
        if not count:
            return {"success": False,
                    "message": "待删清单已经变化或为空，请刷新插件页重新查看。",
                    "data": None}
        return {"success": True,
                "message": f"已取消这批 {count} 项，不会删除；"
                           "同类动作 30 天内不会再进待删清单。",
                "data": None}

    @_serialized_state
    def _reject_confirmed_batch(self, confirmation):
        if confirmation != self._approval_digest():
            return 0
        return self._do_reject_deletes()

    def api_audit(self):
        return {"success": True, "message": "",
                "data": self._state.get("audit", [])[-100:]}

