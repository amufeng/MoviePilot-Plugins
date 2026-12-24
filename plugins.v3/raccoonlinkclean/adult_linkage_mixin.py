# -*- coding: utf-8 -*-
"""Adult linkage deletion: when one side of an adult
(download, library) hardlink pair is deleted, the twin
follows, with the same safety gates as video/music
linkage (identity check, single-link check, directory
bounds, approval delay). No scraping, no organizing,
no NFO or cover writing: adult intake now belongs to RaccoonAdult.
"""
import os
import time
from .common import _state_guard, logger, register_fingerprint
from .safety import SafetyError, is_within, validate_path


class AdultLinkageMixin:

    def _adult_bootstrap(self):
        """Register adult pairs. Tree walks run WITHOUT the state
        lock (this now runs on a background thread from tick);
        only the ledger application below takes it briefly."""
        if not self._validated_pair("成人", self._adult_download_root, self._adult_library_root):
            return
        try:
            lib_root = self._adult_library_root
            dl_root = self._adult_download_root
            lib_by_inode = {}
            if lib_root and os.path.isdir(lib_root):
                for dp, _dn, fn in os.walk(lib_root):
                    for f in fn:
                        p = os.path.join(dp, f)
                        try:
                            st = os.stat(p)
                        except OSError:
                            continue
                        lib_by_inode[f"{st.st_dev}:{st.st_ino}"] = p
            candidates = []
            if dl_root and os.path.isdir(dl_root):
                for dp, _dn, fn in os.walk(dl_root):
                    for f in fn:
                        p = os.path.join(dp, f)
                        try:
                            st = os.stat(p)
                        except OSError:
                            continue
                        key = f"{st.st_dev}:{st.st_ino}"
                        if key in lib_by_inode:
                            candidates.append((key, p, st))
            with _state_guard(self):
                links = self._state.setdefault("adult_links", {})
                changed = False
                for key, p, st in candidates:
                    if key in links:
                        # 与视频链对齐：已登记条目同 inode 换了
                        # 路径（改名/平移）必须更新账本，旧实现
                        # 直接 continue 丢弃新路径，账本永久 stale，
                        # 侦测把旧路径缺失误判为删除（2026-12-22）。
                        entry = links[key]
                        new_lib = lib_by_inode[key]
                        if entry.get("lib") != new_lib or entry.get("dl") != p:
                            entry["lib"] = new_lib
                            entry["dl"] = p
                            entry.pop("copy_moved_review", None)
                            changed = True
                            events = getattr(
                                self, "_pending_move_events", None)
                            if events is None:
                                events = self._pending_move_events = []
                            events.append(("adult", "adult_links", key,
                                           entry.get("title") or key,
                                           "rename"))
                        continue
                    rel = os.path.relpath(p, dl_root)
                    # fp_size/fp_mtime 是配对文件的指纹：双侧是
                    # 同一 inode，下载侧 stat 即文件本体；执行闸靠它分辨
                    # 「inode 被新世代文件复用」，单靠 inode 分辨不出。
                    # 新条目登记：register_fingerprint 写新指纹。
                    entry = {"lib": lib_by_inode[key], "dl": p,
                             "title": rel.split(os.sep)[0]}
                    register_fingerprint(entry, st)
                    links[key] = entry
                    changed = True
                for key in list(links.keys()):
                    lk = links[key]
                    # The scanner records evidence only; the shared detector owns
                    # missing-edge retirement and preserves unknown observations.
                    lib_state, _ = self._observe_path(lk.get("lib", ""))
                    dl_state, _ = self._observe_path(lk.get("dl", ""))
                    if "unknown" in (lib_state, dl_state):
                        continue
                    # 存量条目补缺失的指纹，不覆写已有指纹：覆写会把
                    # 「文件已被换代」的证据洗掉，执行闸就永远查不出
                    # inode 复用。任一侧还在就能 stat，双侧同一 inode，
                    # 指纹相同。缺失只认缺键或 None：fp_size=0 与
                    # fp_mtime=0 是合法值（空文件），绝不能当缺失覆盖。
                    if lk.get("fp_size") is None or lk.get("fp_mtime") is None:
                        for side in (lk.get("lib"), lk.get("dl")):
                            if not side or not os.path.lexists(side):
                                continue
                            try:
                                st = os.stat(side)
                            except OSError:
                                continue
                            if register_fingerprint(lk, st):
                                changed = True
                            break
                # 复制式搬移（分类迁移复制+删旧）：同 inode 索引
                # 找不到，靠对端账本/同名同大小识别，repoint 并
                # 标记人工确认。79+17 条 stale 注册靠这条在部署
                # 后首轮 bootstrap 修正，抑制到期不再入队。
                for key in list(links.keys()):
                    entry = links[key]
                    lib_state, _ = self._observe_path(entry.get("lib", ""))
                    dl_state, _ = self._observe_path(entry.get("dl", ""))
                    if lib_state != "missing" or dl_state != "present":
                        continue
                    moved = self._resolve_moved_counterpart(
                        "adult", "adult_links", key, entry,
                        (dl_root, lib_root), "left")
                    if moved is not None:
                        self._apply_moved_counterpart(
                            "adult", "adult_links", key, entry,
                            "left", moved)
                        changed = True
                if changed:
                    self._flush_move_events()
                    self._save_state()
                count = len(links)
            self._adult_ready = True
            logger.info(f"浣熊 成人模块就绪：配对 {count} 份")
        except Exception as e:
            logger.error(f"浣熊 成人模块启动失败: {e}", exc_info=True)

    def _adult_pair_for(self, lib, dl):
        """The adult pair a ledger entry belongs to (lib under the
        current adult library root and dl under the current adult
        download root); None when the entry belongs to no current
        adult pair (e.g. adult_directory was re-picked). Mirrors
        _video_pair_for: a pair change must not deregister the old
        pair's entries — they wait for their pair to come back."""
        if (lib and dl and self._adult_library_root and self._adult_download_root
                and is_within(lib, self._adult_library_root, include_root=False)
                and is_within(dl, self._adult_download_root, include_root=False)):
            return (self._adult_download_root, self._adult_library_root)
        return None






    def _adult_records_cleanup(self, dl_file):
        """Persist adult entry cleanup before querying downloader-specific records."""
        try:
            root = os.path.abspath(os.path.expanduser(self._adult_download_root))
            rel = os.path.relpath(os.path.abspath(dl_file), root)
            entry = rel.split(os.sep)[0]
            entry_path = os.path.join(root, entry)
            validate_path(entry_path, root, include_root=False)
            if os.path.isdir(entry_path):
                for directory, dirs, files in os.walk(entry_path, followlinks=False):
                    dirs[:] = [name for name in dirs
                               if not os.path.islink(os.path.join(directory, name))]
                    if files:
                        return True
            elif os.path.lexists(entry_path):
                return True
        except (OSError, SafetyError, ValueError) as exc:
            logger.error(f"浣熊 成人记录清理路径无法确认，保留尾清任务: {type(exc).__name__}")
            if 'entry_path' in locals():
                self._state.setdefault("adult_tail_cleanup_pending", {})[entry_path] = {
                    "entry": entry, "entry_path": entry_path, "queued": time.time(),
                    "attempts": 0, "retry_at": 0}
            return False
        pending = self._state.setdefault("adult_tail_cleanup_pending", {})
        pending[entry_path] = {"entry": entry, "entry_path": entry_path,
                               "queued": time.time(), "attempts": 0}
        if not self._save_state():
            return False
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception as exc:
            logger.error(f"浣熊 获取成人下载器失败，成人尾清任务保留：{type(exc).__name__}")
            return False
        if qb_inst is None and tr_inst is None:
            return False
        if not self._save_state():
            return False
        hashes = self._adult_entry_hashes(entry_path)
        if hashes is None:
            return False
        all_done = True
        for thash in hashes:
            tail = self._state.setdefault("tail_cleanup_pending", {})
            tail[thash] = {"title": entry, "queued": time.time(), "source": "adult",
                           "entry_path": entry_path}
            if not self._remove_torrent_records(thash, entry):
                all_done = False
        if all_done:
            pending.pop(entry_path, None)
            self._save_state()
            return True
        pending[entry_path]["attempts"] += 1
        pending[entry_path]["retry_at"] = time.time() + min(
            300 * (2 ** min(pending[entry_path]["attempts"], 8)), 86400)
        self._save_state()
        return all_done

    def _adult_entry_hashes(self, entry_path):
        """Return hashes, or None when downloader identity/path discovery failed."""
        hashes = []
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
            if qb_inst is None and tr_inst is None:
                return None
            for inst in (qb_inst, tr_inst):
                if inst is None:
                    continue
                read_ok, torrents = self._query_torrents(inst)
                if not read_ok:
                    logger.warning("浣熊 成人记录清理查询失败，保留尾清待办")
                    return None
                for t in torrents:
                    paths = set()
                    for field in ("content_path", "save_path", "path", "download_dir"):
                        value = self._tget(t, field)
                        if value:
                            paths.add(os.path.normcase(os.path.realpath(os.path.abspath(str(value)))))
                    name = self._tget(t, "name")
                    directory = self._tget(t, "download_dir")
                    if directory and name:
                        paths.add(os.path.normcase(os.path.realpath(os.path.abspath(
                            os.path.join(str(directory), str(name))))))
                    base = os.path.normcase(os.path.realpath(os.path.abspath(entry_path)))
                    if any(path == base or is_within(path, base) for path in paths):
                        thash = self._thash(t)
                        if thash and thash not in hashes:
                            hashes.append(thash)
        except Exception as e:
            logger.error(f"浣熊 成人种子查找异常: {e}", exc_info=True)
            return None
        return hashes

