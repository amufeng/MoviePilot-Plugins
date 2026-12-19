# -*- coding: utf-8 -*-
"""Music delete linkage (split from __init__.py, v0.9.69 — pure
code motion).

Albums are organized by MoviePilot itself; this mixin only keeps
the pairing ledger and syncs deletions: every music pair —
album pairs and base pairs (the hand-organized MUSIC library
against the organized directory) alike — is an ordinary
bidirectional pair: whichever side disappears, the twin on the
other side follows.
"""
import copy
import hashlib
import os
import time
import uuid

from .common import (_pass_serialized, _state_guard, logger,
                     register_fingerprint)
from .safety import is_within


class MusicMixin:
    # ============================================================
    # 音乐整理：做种目录专辑 -> 音乐整理目录（硬链接），与视频同一套安全纪律
    # - 专辑配对（做种目录 <-> 整理目录）：双向同步删除
    # - 基础配对（基础库 MUSIC <-> 整理目录）：普通双向配对，任一侧缺失都删另一侧
    # ============================================================



    def _music_tree_fingerprint(self, triples):
        """sha256 over (directory path, mtime_ns) for every
        directory in every music pair's base/download/library
        trees. Only directories are stat'ed (~15k in production,
        vs ~225k files for a full rebuild). Returns None when any
        tree cannot be walked; the caller then does the full
        rebuild and stores no fingerprint. A change in any pair's
        tree flips the combined fingerprint, so one stored key
        covers all pairs. `triples` is a list of
        (base, download, library) per pair; a pair whose base
        failed validation contributes an empty base."""
        digest = hashlib.sha256()
        try:
            for base, root, view in triples:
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
        # The scanner only registers observations. A shared detector owns
        # missing/restored/retired relationships and all pending operations.
        # save=False batches this scanner's observations with the tick commit.
        # 通用目录对：全部音乐对逐条校验，任一有效即启动；每条
        # 对的 MUSIC 子目录只是下载树的一部分，随下载树一起遍历，
        # 不再单独校验（MUSIC 基础库保护已退役，见 UNIFY-DESIGN §M）。
        music_pairs = [self._validated_pair("音乐", dl, lib)
                       for dl, lib in self._music_pairs()]
        music_pairs = [p for p in music_pairs if p]
        if not music_pairs:
            return
        try:
            triples = []
            for download, library in music_pairs:
                base = os.path.join(download, "MUSIC")
                base = os.path.realpath(base) if base else ""
                triples.append((base, download, library))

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
            fingerprint = self._music_tree_fingerprint(triples)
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
            for base, root, _view in triples:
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
            # Backfill missing evidence on known path pairs even when an
            # unrelated endpoint is currently absent. This scanner is
            # non-destructive; shared lifecycle owns retirement decisions.
            for ledger_map in (album_map, base_map):
                for key, pair in list(ledger_map.items()):
                    if not isinstance(pair, dict):
                        continue
                    for side in (pair.get("view"), pair.get("src")):
                        if not side:
                            continue
                        try:
                            st = os.stat(side)
                        except OSError:
                            continue
                        if register_fingerprint(pair, st):
                            changed_pair_review = True
                        break
            for _base, _root, view in triples:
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
                            # fp_size/fp_mtime 是配对文件的指纹：双侧是
                            # 同一 inode，整理侧 stat 即文件本体，一份
                            # 指纹覆盖双侧。已有条目只补缺失的指纹，不
                            # 覆写：覆写会把「文件已被换代」的证据洗掉，
                            # 执行闸就永远查不出 inode 复用（同视频）。
                            # 缺失只认缺键或 None：fp_size=0 与
                            # fp_mtime=0 是合法值（空文件），绝不能当缺失覆盖。
                            entry = {"view": path, "src": base_by_inode[key]}
                            if existing:
                                entry["fp_size"] = existing.get("fp_size")
                                entry["fp_mtime"] = existing.get("fp_mtime")
                            register_fingerprint(entry, st)
                            base_map[key] = entry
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
                            # 指纹同上：双侧同一 inode，一份指纹覆盖
                            # 双侧；已有条目只补缺失、不覆写（同视频）。
                            # 缺失只认缺键或 None，fp_size=0 是合法值。
                            entry = {"view": path, "src": source_by_inode[key]}
                            if existing:
                                entry["fp_size"] = existing.get("fp_size")
                                entry["fp_mtime"] = existing.get("fp_mtime")
                            register_fingerprint(entry, st)
                            album_map[key] = entry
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








