# -*- coding: utf-8 -*-
"""Music delete linkage (split from __init__.py, v0.9.69 — pure
code motion).

Albums are organized by MoviePilot itself; this mixin only keeps
the pairing ledger and syncs deletions: album pairs delete on
both sides, base pairs (the hand-organized MUSIC library) delete
only the library-side mirror — the original is never touched.
"""
import copy
import hashlib
import os
import stat
import time
import uuid

from .common import _pass_serialized, _serialized_state, _state_guard, logger
from .safety import (SafetyError, cleanup_empty_dirs, is_within, parse_identity_key,
                     safe_remove_file, validate_path)


class MusicMixin:
    # ============================================================
    # 音乐整理：做种目录专辑 -> 音乐整理目录（硬链接），与视频同一套安全纪律
    # - 专辑配对（做种目录 <-> 整理目录）：双向同步删除
    # - 基础配对（基础库 MUSIC <-> 整理目录）：只删整理目录一侧，基础库原件永不删
    # ============================================================



    def _music_tree_fingerprint(self, base, root, view):
        """sha256 over (directory path, mtime_ns) for every
        directory in the base/download/library music trees. Only
        directories are stat'ed (~15k in production, vs ~225k
        files for a full rebuild). Returns None when any tree
        cannot be walked; the caller then does the full rebuild
        and stores no fingerprint."""
        digest = hashlib.sha256()
        try:
            for tree in (base, root, view):
                if not tree:
                    digest.update(b"-\n")
                    continue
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

    @_pass_serialized("_music_pass_lock")
    def _music_bootstrap(self, save=True):
        # save=False 是给 _music_detect 用的（审计 发现8）：同一轮
        # pass 内状态只在内存同一字典里演进，中间落盘没有任何其他
        # 读者（其他 pass 读的也是内存 self._state），侦测的 finally
        # 会统一提交一次。独立启动调用点（__init__ 后台线程）用默认
        # save=True 保留自存。崩溃恢复：侦测幂等（pending 按 key 去
        # 重、配对按 inode 重建），推迟落盘丢的只是本轮侦测结论，
        # 下一轮原样重检，不丢已执行删除、不产生重复删除。
        pair = self._validated_pair("音乐", self._music_download_root, self._music_library_root)
        if not pair:
            return
        view, root = pair[1], pair[0]
        try:
            base = self._music_base_root
            if base:
                try:
                    validate_path(base, self._music_download_root, include_root=False)
                except SafetyError:
                    base = ""
                    with _state_guard(self):
                        self._state["music_base_path_invalid"] = True
            base = os.path.realpath(base) if base else ""

            # Incremental fast path (优化3, 2026-11-30): when the
            # directory-mtime fingerprint of the three trees is
            # unchanged, the persisted pairing maps are still exact
            # — every pairing-relevant event (file added, removed,
            # renamed, new hardlink) changes the mtime of the
            # directory holding the entry. Skipping the rebuild
            # avoids three full file walks (~225k stats) on every
            # 15-minute detect cycle. A full rebuild still runs at
            # least once a day as a backstop, and deletion detection
            # below re-checks every known pair against the disk
            # regardless.
            fingerprint = self._music_tree_fingerprint(base, root, view)
            if (fingerprint
                    and fingerprint == self._state.get("music_tree_fingerprint")
                    and (self._state.get("music_album_map")
                         or self._state.get("music_base_map"))
                    and time.time() - float(
                        self._state.get("music_last_full_rebuild", 0) or 0) <= 86400):
                self._music_album_map = self._state.setdefault("music_album_map", {})
                self._music_base_map = self._state.setdefault("music_base_map", {})
                self._music_ready = True
                return

            base_by_inode, source_by_inode = {}, {}
            if base and os.path.isdir(base) and is_within(base, root):
                for directory, _dirs, files in os.walk(base, followlinks=False):
                    for name in files:
                        path = os.path.join(directory, name)
                        if os.path.islink(path):
                            continue
                        try:
                            st = os.stat(path)
                        except OSError:
                            continue
                        base_by_inode[f"{st.st_dev}:{st.st_ino}"] = path
            for name in os.listdir(root):
                source_root = os.path.join(root, name)
                if name == "MUSIC" or not os.path.isdir(source_root):
                    continue
                for directory, _dirs, files in os.walk(source_root, followlinks=False):
                    for filename in files:
                        path = os.path.join(directory, filename)
                        if os.path.islink(path):
                            continue
                        try:
                            st = os.stat(path)
                        except OSError:
                            continue
                        source_by_inode[f"{st.st_dev}:{st.st_ino}"] = path
            album_map = self._state.setdefault("music_album_map", {})
            base_map = self._state.setdefault("music_base_map", {})
            changed_pair_review = False
            for key, pair in list({**base_map, **album_map}.items()):
                view_exists = os.path.lexists(pair.get("view", ""))
                src_exists = os.path.lexists(pair.get("src", ""))
                if not view_exists and not src_exists:
                    base_map.pop(key, None)
                    album_map.pop(key, None)
            for directory, _dirs, files in os.walk(view, followlinks=False):
                for filename in files:
                    path = os.path.join(directory, filename)
                    if os.path.islink(path):
                        continue
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    key = f"{st.st_dev}:{st.st_ino}"
                    if key in base_by_inode:
                        existing = base_map.get(key) or album_map.get(key)
                        if existing and existing.get("view") != path:
                            review = self._state.setdefault("legacy_pending_review", [])
                            marker = ("music_pair_conflict", key, existing.get("view"), path)
                            if not any((item.get("kind"), item.get("key"),
                                        (item.get("item") or {}).get("view"),
                                        (item.get("item") or {}).get("candidate_view")) == marker
                                       for item in review if isinstance(item, dict)):
                                review.append({"id": uuid.uuid4().hex, "kind": "music_pair_conflict",
                                               "key": key,
                                               "item": dict(copy.deepcopy(existing), candidate_view=path),
                                               "status": "needs_review"})
                                changed_pair_review = True
                            continue
                        base_map[key] = {"view": path, "src": base_by_inode[key]}
                        album_map.pop(key, None)
                    elif key in source_by_inode:
                        existing = album_map.get(key) or base_map.get(key)
                        if existing and existing.get("view") != path:
                            review = self._state.setdefault("legacy_pending_review", [])
                            marker = ("music_pair_conflict", key, existing.get("view"), path)
                            if not any((item.get("kind"), item.get("key"),
                                        (item.get("item") or {}).get("view"),
                                        (item.get("item") or {}).get("candidate_view")) == marker
                                       for item in review if isinstance(item, dict)):
                                review.append({"id": uuid.uuid4().hex, "kind": "music_pair_conflict",
                                               "key": key,
                                               "item": dict(copy.deepcopy(existing), candidate_view=path),
                                               "status": "needs_review"})
                                changed_pair_review = True
                            continue
                        album_map[key] = {"view": path, "src": source_by_inode[key]}
                        base_map.pop(key, None)
            if changed_pair_review or self._state.get("music_pair_rebuild_pending"):
                with _state_guard(self):
                    self._state["music_pair_rebuild_pending"] = bool(changed_pair_review)
                if save and not self._save_state():
                    self._music_ready = False
                    return
            self._music_album_map = album_map
            self._music_base_map = base_map
            self._music_ready = True
            # The fingerprint was taken BEFORE the walks above, so
            # any change landing during the rebuild makes the stored
            # fingerprint stale and forces a full rebuild next cycle
            # (self-correcting, never the other way round).
            with _state_guard(self):
                self._state["music_tree_fingerprint"] = fingerprint or ""
                self._state["music_last_full_rebuild"] = time.time()
            if save:
                self._save_state()
            logger.info(f"浣熊 音乐联动就绪：专辑配对 {len(album_map)} 份，基础配对 {len(base_map)} 份")
        except Exception as e:
            logger.error(f"浣熊 音乐联动启动失败: {e}", exc_info=True)

    @_pass_serialized("_music_pass_lock")
    def _music_detect(self):
        if self._music_det_busy or not self._music_ready:
            return
        if not self._validated_pair("音乐", self._music_download_root, self._music_library_root):
            return
        try:
            self._music_bootstrap(save=False)
        except Exception as exc:
            logger.warning(f"浣熊 音乐配对实况刷新失败，保留现有账本: {type(exc).__name__}")
        self._music_det_busy = True
        try:
            pend = self._state.setdefault("music_pending", [])
            now = time.time()
            changed = False
            for kind, pairs in (("album", self._music_album_map), ("base", self._music_base_map)):
                for key, pair in list(pairs.items()):
                    view_ok = os.path.lexists(pair.get("view", ""))
                    source_ok = os.path.lexists(pair.get("src", ""))
                    if view_ok and source_ok:
                        pending = [p for p in pend if p.get("key") == key]
                        if pending:
                            pend[:] = [p for p in pend if p.get("key") != key]
                            changed = True
                        if self._purge_stale_approvals("music", key):
                            changed = True
                        continue
                    if not view_ok and not source_ok:
                        pairs.pop(key, None)
                        pend[:] = [p for p in pend if p.get("key") != key]
                        self._purge_stale_approvals("music", key)
                        changed = True
                        continue
                    if any(p.get("key") == key for p in pend):
                        continue
                    if any(i.get("kind") == "music" and i.get("key") == key
                           for i in self._state.get("pending_approval", [])):
                        continue
                    rejected = self._state.get("music_rejected", {})
                    if key in rejected and now - float(rejected.get(key, 0)) < 30 * 86400:
                        continue
                    if kind == "base":
                        if not source_ok:
                            target, side = pair["view"], "整理目录镜像"
                            gone = "音乐基础库里的原件"
                            scene = self.SCENE_MUSIC_BASE_DELETED
                        elif not view_ok:
                            pairs.pop(key, None)
                            changed = True
                            continue
                        else:
                            continue
                    elif not view_ok:
                        target, side = pair["src"], "音乐做种目录原件"
                        gone = "音乐整理目录里的整理份"
                        scene = self.SCENE_MUSIC_VIEW_DELETED
                    else:
                        target, side = pair["view"], "音乐整理目录整理份"
                        gone = "音乐做种目录里的原件"
                        scene = self.SCENE_MUSIC_SOURCE_DELETED
                    pend.append({"id": uuid.uuid4().hex, "kind": kind, "key": key,
                                 "twin": target, "view": pair["view"], "src": pair["src"],
                                 "detected": now, "due": now + self._delete_delay_minutes * 60,
                                 "evidence": f"{gone}已消失；待处理目标为{side}",
                                 "reason": f"{gone}已消失，联动清掉{side}这份",
                                 "scene": scene})
                    changed = True
            # 本轮提交统一收敛到 finally（审计 发现8）：changed 时
            # 不再单独存一次，music_last_detect 的节流语义不变。
        except Exception as e:
            logger.error(f"浣熊 音乐删除侦测异常: {e}", exc_info=True)
        finally:
            self._music_det_busy = False
            self._state["music_last_detect"] = time.time()
            self._save_state()


    def _music_gates_pass(self, item):
        key = item.get("key")
        kind = item.get("mkind") or item.get("kind")
        pairs = self._music_base_map if kind == "base" else self._music_album_map
        pair = pairs.get(key) if isinstance(key, str) else None
        base_pair = self._music_base_map.get(key) if isinstance(key, str) else None
        if isinstance(base_pair, dict) and base_pair.get("src") == item.get("src"):
            pair = base_pair
            pairs = self._music_base_map
        ledger_stale = False
        if isinstance(pair, dict) and (pair.get("view") != item.get("view")
                or pair.get("src") != item.get("src")):
            # 账本在席但与待删项快照对不上（审计 发现1）：配对在
            # 等待期内被重建/改名整理（同 inode、新路径）就会这样。
            # 账本一致性不是承重墙——硬拒会让待删项永久执行不掉、
            # 自动路径每 5 分钟重试刷一条审计且永不自愈。保留基础
            # 库保护检查（目标落在受保护根内仍拒）后，与下面的账本
            # 缺席分支同路：以待删项自带快照为准，靠磁盘终核兜底
            # （源须已消失、目标 lstat 身份须等于登记 key、须唯一
            # 链接、须在允许根内；kind=base 且目标为基础库原件的
            # 禁删检查在下文对快照同样生效）。
            if self._delete_target_allowed(item.get("twin")) is False:
                return False, "目标位于受保护的音乐基础库"
            if not item.get("view") or not item.get("src"):
                return False, "音乐配对账本与待删项不一致"
            pair = {"view": item.get("view"), "src": item.get("src")}
            ledger_stale = True
        if not isinstance(pair, dict):
            # 账本缺席（侦测按 inode 重建账本后旧条目被注销）不作为
            # 否决理由：以待删项自带的配对记录为准，后面的磁盘实况
            # 核验（源文件须已消失、目标身份须与登记一致、目标须为
            # 唯一链接）负责兜底。
            if not item.get("view") or not item.get("src"):
                if self._delete_target_allowed(item.get("twin")) is False:
                    return False, "目标位于受保护的音乐基础库"
                return False, "音乐配对账本与待删项不一致"
            pair = {"view": item.get("view"), "src": item.get("src")}
        if not self._validated_pair("音乐", self._music_download_root, self._music_library_root):
            return False, "音乐目录配置未通过安全检查"
        twin = item.get("twin")
        if kind == "base" and twin == pair.get("src"):
            return False, "禁止删除音乐基础库原件"
        if twin == pair.get("view"):
            source, root = pair.get("src"), self._music_library_root
        elif twin == pair.get("src") and kind == "album":
            # kind == "base" with twin == src already returned above
            # (基础库原件禁删), so it cannot reach this branch
            # (review 主-10: the old `or kind == "base"` was dead).
            source, root = pair.get("view"), self._music_download_root
        else:
            return False, "待删目标不属于有效音乐配对"
        if not is_within(twin, root, include_root=False) or not source or not is_within(source, self._music_download_root if twin == pair.get("view") else self._music_library_root, include_root=False):
            return False, "音乐待删路径超出允许目录"
        if not self._delete_target_allowed(twin):
            return False, "目标位于受保护的音乐基础库"
        if os.path.lexists(source):
            return False, "配对文件已恢复"
        try:
            parse_identity_key(key)
            validate_path(twin, root, include_root=False)
            other_root = self._music_download_root if twin == pair.get("view") else self._music_library_root
            validate_path(source, other_root, include_root=False)
            st = os.lstat(twin)
            if (st.st_dev, st.st_ino) != parse_identity_key(key):
                return False, "音乐目标文件身份已变化"
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return False, "音乐目标不是唯一普通文件"
        except FileNotFoundError:
            return False, "音乐目标已不存在"
        except (OSError, TypeError, ValueError, SafetyError):
            return False, "音乐目标身份无法核验"
        if ledger_stale:
            self._audit("music_delete_ledger_stale", twin,
                        "音乐配对账本在等待期内已变（重建/改名整理），"
                        "已按待删项快照与磁盘终核放行")
        return True, ""

    def _music_cleanup_dirs(self, file_path):
        cleanup_empty_dirs(file_path, [self._music_library_root, self._music_download_root])

    def _music_retire_obsolete(self, item):
        """Close a pending music sync-delete whose target is gone:
        the deletion already happened by other means, so retire
        the item (pending entry, pair maps, stale approvals) and
        audit the closure once instead of retrying it forever."""
        twin = item.get("twin")
        logger.info(f"浣熊 关闭音乐待删项（目标文件已不存在）: {twin}")
        action_id = item.setdefault("id", uuid.uuid4().hex)
        kind = item.get("mkind") or item.get("kind")
        pair_map = self._music_base_map if kind == "base" or item.get("key") in self._music_base_map else self._music_album_map
        # Review 主-9: mutate in place, never rebind. Bootstrap
        # aliases self._music_base_map to state["music_base_map"]
        # (same object); rebinding a filtered copy left the state
        # dict holding the stale map, and _save_state persisted it.
        for stale_key in [k for k, p in self._music_base_map.items()
                          if p.get("src") == item.get("src")]:
            self._music_base_map.pop(stale_key, None)
        pair_map.pop(item.get("key"), None)
        self._state["music_pending"] = [
            p for p in self._state.get("music_pending", [])
            if p.get("id") != action_id]
        self._purge_stale_approvals("music", item.get("key"))
        self._audit("music_delete_obsolete", twin,
                    "目标文件已不存在，删除目标已达成，待删项关闭")
        self._music_cleanup_dirs(twin)
        return self._save_state()

    def _music_execute_delete(self, item, approved=False):
        if not self._side_effects_allowed():
            return False
        ok, reason = self._music_gates_pass(item)
        if not ok:
            if reason == "音乐目标已不存在":
                return self._music_retire_obsolete(item)
            self._audit("music_delete_cancelled", item.get("twin"), reason)
            return False
        action_id = item.setdefault("id", uuid.uuid4().hex)
        kind = item.get("mkind") or item.get("kind")
        pair_map = self._music_base_map if kind == "base" or item.get("key") in self._music_base_map else self._music_album_map
        # 账本缺席/已变时与 _music_gates_pass 对齐（审查 P0-4、审计
        # 发现1）：闸门已按待删项自带的 view/src 快照放行，执行侧
        # 若仍按账本（缺席时为空、已变时为新路径）取 source，会拿到
        # 空配对或错误的一侧，删除必败、待删项永远执行不掉。
        pair = pair_map.get(item.get("key"))
        if not isinstance(pair, dict) or pair.get("view") != item.get("view") \
                or pair.get("src") != item.get("src"):
            pair = {"view": item.get("view"), "src": item.get("src")}
        source = pair.get("src") if item.get("twin") == pair.get("view") else pair.get("view")
        root = self._music_library_root if item.get("twin") == pair.get("view") else self._music_download_root
        if not self._begin_action(action_id, item):
            return False
        try:
            validate_path(item.get("twin"), root, include_root=False)
            validate_path(source, self._music_download_root if item.get("twin") == pair.get("view") else self._music_library_root, include_root=False)
            if not self._delete_target_allowed(item.get("twin")):
                raise SafetyError("目标位于受保护的音乐基础库")
            size = safe_remove_file(item.get("twin"), item.get("key"), [root],
                                    source_path=source, protected_roots=self._protected_roots())
        except SafetyError as e:
            self._audit("music_delete_cancelled", item.get("twin"), str(e))
            self._finish_action(action_id)
            return False
        self._state.setdefault("inflight_actions", {}).pop(action_id, None)
        # In-place mutation only (review 主-9, see _music_retire_obsolete).
        for stale_key in [k for k, p in self._music_base_map.items()
                          if p.get("src") == item.get("src")]:
            self._music_base_map.pop(stale_key, None)
        pair_map.pop(item.get("key"), None)
        self._state["music_pending"] = [p for p in self._state.get("music_pending", [])
                                         if p.get("id") != action_id]
        self._purge_stale_approvals("music", item.get("key"))
        self._audit("music_delete", item.get("twin"), f"{item.get('evidence', '')}（{size} 字节）")
        self._music_cleanup_dirs(item.get("twin"))
        return self._save_state()

    @_serialized_state
    def _music_execute_pendings(self):
        self._run_due_pendings(
            "music_pending",
            lambda item: dict(item, kind="music", mkind=item.get("kind")),
            self._music_execute_delete)

