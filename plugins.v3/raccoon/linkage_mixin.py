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
import time
import uuid

from app.db.oper.transferhistory import TransferHistoryOper

from .common import _serialized_state, _state_digest, logger
from .downloaders import tget as _dl_tget
from .releaseinfo import (compare_by_rule_group, parse_release_for_path,
                          release_chips,
                          parse_resolution as _release_parse_resolution)
from .safety import (SafetyError, cleanup_empty_dirs, is_within, parse_identity_key,
                     safe_remove_file, validate_directory_pair, validate_path,
                     verify_written_file)


class LinkageMixin:
    # ============================================================
    # 映射登记：转移记录 -> (dev,inode) 双侧路径
    # ============================================================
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
        pair = self._validated_pair("视频", self._download_root, self._library_root)
        if not pair:
            return
        download_root, library_root = pair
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
                if not is_within(dest, library_root) or not is_within(src, download_root):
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
            if self._rebuild_video_links(download_root, library_root):
                self._state["last_link_rebuild"] = time.time()
                changed = True
        if changed:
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
        return added

    def _video_tree_fingerprint(self, download_root, library_root):
        """sha256 over (directory path, mtime_ns) for every directory
        in the download and library trees — the video counterpart of
        _music_tree_fingerprint（音乐侧 优化3）. Only directories are
        stat'ed. Returns None when any tree cannot be walked; the
        caller then does the full rebuild and stores no fingerprint."""
        digest = hashlib.sha256()
        try:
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

    def _rebuild_video_links(self, download_root, library_root):
        """Recover current hard-link pairs without discarding missing-side history.

        Incremental fast path（审计 发现9, v0.9.112，与音乐侧同构）:
        when the directory-mtime fingerprint over BOTH trees is
        unchanged, the pairing ledger is still exact and the two
        full file walks are skipped. The fingerprint covers every
        directory in both trees jointly, and every pairing-relevant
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
        fingerprint = self._video_tree_fingerprint(download_root, library_root)
        if (fingerprint
                and fingerprint == self._state.get("video_tree_fingerprint")
                and self._state.get("links")
                and time.time() - float(
                    self._state.get("video_last_full_rebuild", 0) or 0) <= 86400):
            return False
        source_index = {}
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
                    # 值为空（早期条目留下的显式空值）同样算缺失，
                    # 逐项补齐（v0.9.109）。
                    if not old.get("fp_size") or not old.get("fp_mtime"):
                        if not old.get("fp_size"):
                            old["fp_size"] = st.st_size
                        if not old.get("fp_mtime"):
                            old["fp_mtime"] = int(st.st_mtime)
                        changed = True
                    continue
                links[key] = {"lib": path, "dl": source,
                              "hash": (old or {}).get("hash"),
                              "title": (old or {}).get("title"),
                              "fp_size": st.st_size,
                              "fp_mtime": int(st.st_mtime)}
                changed = True
        self._state["video_tree_fingerprint"] = fingerprint or ""
        self._state["video_last_full_rebuild"] = time.time()
        return changed


    # ============================================================
    # 删除同步
    # ============================================================
    @_serialized_state
    def _detect_deletions(self):
        if not self._validated_pair("视频", self._download_root, self._library_root):
            return
        links = self._state["links"]
        pendings = self._state["pending_deletes"]
        changed = False
        now = time.time()
        for key, info in list(links.items()):
            lib, dl = info.get("lib"), info.get("dl")
            lib_ok = bool(lib) and os.path.exists(lib)
            dl_ok = bool(dl) and os.path.exists(dl)
            if lib_ok:
                # 身份新鲜度核验（第 2 条）：洗版把库文件换成新文件
                # 时路径还在、inode 已变，只看路径存在会把旧配对判
                # 活，旧下载文件从此永生滞留。身份不符按库侧缺失
                # 处理（下载侧走既有单侧缺失管线），并给条目打上
                # lib_replaced 标记，安全门据此按身份而非路径存在
                # 判断「另一侧恢复」。lstat 失败本轮跳过核验，不误判。
                try:
                    lst = os.lstat(lib)
                    if f"{lst.st_dev}:{lst.st_ino}" != key:
                        lib_ok = False
                        if not info.get("lib_replaced"):
                            info["lib_replaced"] = True
                            changed = True
                            self._audit(
                                "link_generation_replaced", lib,
                                "媒体库同路径已是新文件（洗版换代），旧配对按库侧缺失处理")
                except OSError:
                    pass
            if lib_ok and dl_ok:
                info.pop("dry_notified", None)
                if info.pop("lib_replaced", None):
                    changed = True
                if info.pop("nlink_blocked", None):
                    # 配对已恢复正常：清掉一次性的跳过标记，否则这对
                    # 日后真被硬链接数拦下时会静默跳过、不再留日志。
                    changed = True
                stale = [p for p in pendings if p.get("key") == key]
                if stale:
                    pendings[:] = [p for p in pendings if p.get("key") != key]
                    self._audit("sync_delete_cancelled", lib, "配对文件已恢复，撤销旧待删事件")
                    changed = True
                if self._purge_stale_approvals("file", key):
                    self._audit("approval_invalidated", lib, "配对文件复活，旧批准失效")
                    changed = True
                continue
            if not lib_ok and not dl_ok:
                links.pop(key, None)
                pendings[:] = [p for p in pendings if p.get("key") != key]
                self._purge_stale_approvals("file", key)
                changed = True
                continue
            origin = "lib" if not lib_ok else "dl"
            twin = dl if origin == "lib" else lib
            try:
                if twin and os.path.exists(twin) and os.lstat(twin).st_nlink != 1:
                    if not info.get("nlink_blocked"):
                        info["nlink_blocked"] = True
                        changed = True
                        logger.info(f"浣熊 跳过疑似过期登记（仍有其他硬链接）: {twin}")
                    continue
            except OSError:
                continue
            if any(p.get("key") == key for p in pendings):
                continue
            if info.get("delete_rejected"):
                continue
            if any(p.get("kind") == "file" and p.get("key") == key
                   for p in self._state.get("pending_approval", [])):
                continue
            if self._dry_run and info.get("dry_notified"):
                continue
            # 入队即写删除原因（v0.9.102）：批准的人要能逐条看清
            # 为什么删，不能等到展示时才临时拼。换代与单侧删除
            # 原因不同，分别点名具体文件。
            if info.get("lib_replaced"):
                scene = self.SCENE_GENERATION_REPLACED
                reason = (f"洗版换代：媒体库里的「{os.path.basename(lib or '')}」"
                          "已经换成新文件，下载目录留着的这份是被换下来的旧文件")
            elif origin == "lib":
                scene = self.SCENE_LIBRARY_DELETED
                reason = (f"媒体库里的「{os.path.basename(lib or '')}」已删除，"
                          "下载目录里的对应文件跟着清掉")
            else:
                scene = self.SCENE_DOWNLOAD_DELETED
                reason = (f"下载目录里的「{os.path.basename(dl or '')}」已删除，"
                          "媒体库里的对应文件跟着清掉")
            event = {
                "id": uuid.uuid4().hex, "twin": twin, "origin": origin,
                "hash": info.get("hash"), "title": info.get("title"), "key": key,
                "due": now + self._delete_delay_minutes * 60,
                "detected": now, "dry_run_at_queue": self._dry_run,
                "reason": reason, "scene": scene,
            }
            if scene == self.SCENE_GENERATION_REPLACED:
                # 洗版换代的新旧参数在入队这一刻备好存下
                # （v0.9.105）：两版的发布名标签（制作组/源/
                # 分辨率/编码/码率/字幕）只从文件名解析，
                # 大小取账本指纹/磁盘；视图渲染不做任何解析
                # 之外的重活，更没有任何媒体探测。
                event["gen_info"] = self._generation_info(key, info, lib, dl)
            pendings.append(event)
            info["dry_notified"] = True
            changed = True
            gone_side = "媒体库" if origin == "lib" else "下载目录"
            twin_side = "下载目录" if origin == "lib" else "媒体库"
            act = "（试运行，仅报告）" if self._dry_run else ""
            # 通知口径（v0.9.104）：用片名说事，不塞原始路径；
            # 路径细节留给审计与日志。
            subject = (f"《{info.get('title')}》" if info.get("title")
                       else "有文件")
            self._notify("浣熊 · 检测到删除",
                         f"{gone_side}里的{subject}被删了。"
                         f"{act}{self._delete_delay_minutes} 分钟后，"
                         f"{twin_side}里的对应文件会进入待删处理。")
            if origin == "lib":
                self._pause_subscription_if_needed(info.get("title"), evidence=lib)
        if changed:
            self._save_state()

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

    def _delete_gates_pass(self, p):
        """Fail closed unless both sides and the recorded identity still match."""
        key = p.get("key")
        link = self._state.get("links", {}).get(key) if isinstance(key, str) else None
        if not isinstance(link, dict):
            return False, "找不到有效的配对登记"
        if p.get("origin") == "lib":
            source, expected_twin = link.get("lib"), link.get("dl")
            source_root, twin_root = self._library_root, self._download_root
        elif p.get("origin") == "dl":
            source, expected_twin = link.get("dl"), link.get("lib")
            source_root, twin_root = self._download_root, self._library_root
        else:
            return False, "删除来源无效"
        twin = p.get("twin")
        if not source or not expected_twin or twin != expected_twin:
            return False, "待删路径与配对登记不一致"
        if not is_within(source, source_root, include_root=False) or not is_within(twin, twin_root, include_root=False):
            return False, "配对路径不在已配置根目录内"
        if not self._delete_target_allowed(twin):
            return False, "目标位于受保护的音乐基础库"
        if os.path.lexists(source):
            replaced = (p.get("origin") == "lib" and link.get("lib_replaced"))
            if not replaced:
                return False, f"配对的另一侧已恢复或仍然存在：{source}"
            # 换代条目（第 2 条）：源路径被新世代文件占用是预期
            # 状态，「恢复」只认身份——身份与登记一致才是原文件
            # 真回来了；身份不同则放行，目标侧另有身份+指纹核验。
            try:
                expected_key = parse_identity_key(key)
                sst = os.lstat(source)
            except (OSError, SafetyError):
                return False, "文件身份或目标状态无法核验"
            if (sst.st_dev, sst.st_ino) == expected_key:
                return False, f"配对的另一侧已恢复或仍然存在：{source}"
        try:
            parse_identity_key(key)
            validate_path(twin, twin_root, include_root=False)
            validate_path(source, source_root, include_root=False)
            expected = parse_identity_key(key)
            st = os.lstat(twin)
        except FileNotFoundError:
            return False, "目标文件已不存在"
        except (OSError, TypeError, ValueError, SafetyError):
            return False, "文件身份或目标状态无法核验"
        if len(expected) != 2 or (st.st_dev, st.st_ino) != expected:
            return False, "目标文件身份与登记不一致"
        # 指纹复核（第 3 条）：inode 身份对得上也可能是新世代文件
        # 复用了同一 inode（原文件删后新文件恰落到同一 inode）；
        # 登记时的大小/修改时间几乎不可能与新文件全同，据此分辨。
        # 旧账本缺指纹字段的条目放行，重建会自然补齐，不误拦存量。
        fp_size, fp_mtime = link.get("fp_size"), link.get("fp_mtime")
        if fp_size is not None and fp_mtime is not None:
            if st.st_size != fp_size or int(st.st_mtime) != int(fp_mtime):
                return False, "目标文件与登记指纹不一致，疑似已被新文件复用"
        if not os.path.isfile(twin) or os.path.islink(twin):
            return False, "目标不再是普通文件"
        if st.st_nlink != 1:
            return False, "目标文件仍有其他硬链接"
        return True, ""

    def _do_delete_twin(self, p):
        """最终校验并隔离删除配对文件；失败时绝不消费待办。"""
        if not self._side_effects_allowed():
            return False
        ok, reason = self._delete_gates_pass(p)
        if not ok:
            action = ("sync_delete_obsolete" if "已不存在" in reason
                      else "sync_delete_cancelled")
            self._audit(action, p.get("twin"), reason)
            if "指纹" in reason:
                self._retire_stale_link(p)
            return False
        action_id = p.setdefault("id", uuid.uuid4().hex)
        action_record = {"item": copy.deepcopy(p), "started": time.time(), "phase": "unlink_in_progress"}
        inflight = self._state.setdefault("inflight_actions", {})
        inflight[action_id] = action_record
        if not self._save_state():
            inflight.pop(action_id, None)
            return False
        twin = p.get("twin")
        link = self._state.get("links", {}).get(p.get("key"), {})
        source = link.get("lib") if p.get("origin") == "lib" else link.get("dl")
        root = self._library_root if p.get("origin") == "dl" else self._download_root
        # 换代条目（第 2 条）：库侧路径上是新世代文件，safe_remove_file
        # 按「路径存在即另一侧恢复」判断会误拦；身份已在安全门按
        # 登记核验过，这里不再传 source_path。
        source_arg = None if (p.get("origin") == "lib"
                              and link.get("lib_replaced")) else source
        try:
            size = safe_remove_file(twin, p.get("key"), [root], source_path=source_arg,
                                    protected_roots=self._protected_roots(),
                                    expected_size=link.get("fp_size"),
                                    expected_mtime=link.get("fp_mtime"))
        except SafetyError as e:
            logger.warning(f"浣熊 安全闸阻止删除 {twin}: {e}")
            self._audit("sync_delete_cancelled", twin, str(e))
            if "指纹" in str(e):
                self._retire_stale_link(p)
            self._finish_action(action_id)
            return False
        self._state.setdefault("inflight_actions", {}).pop(action_id, None)
        self._state.setdefault("tail_cleanup_pending", {})
        thash = p.get("hash")
        if thash:
            # 同批已排队的待删不算「存活」：整季一次删净时逐集
            # 执行，后面的集还躺在待删队列里等删，不能因为它们
            # 此刻还在磁盘上就误判局部删除、去暂停一颗马上要清
            # 记录的种；分流判错了也有尾清的全量清单终核兜底。
            queued_keys = {q.get("key")
                           for q in self._state.get("pending_deletes", [])}
            alive = self._hash_alive_links(thash, queued_keys)
            if not alive:
                self._state["tail_cleanup_pending"][thash] = {
                    "title": p.get("title"), "queued": time.time(), "source": "file_delete"}
            else:
                # 局部删除（第 1 条）：同种还有文件留在下载目录，
                # 种子照常运行会把刚删的文件当未完成重新下回来，
                # 先整颗暂停；暂停失败只记审计，不阻塞删除主流程。
                self._pause_partially_deleted_torrent(thash, p.get("title"))
        self._state["links"].pop(p.get("key"), None)
        if not self._save_state():
            return False
        self._cleanup_empty_dirs(twin)
        self._process_tail_cleanup_pending()
        return True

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

    def _retire_stale_link(self, p):
        """注销指纹已失效的配对（第 3 条）：inode 被新世代文件复用
        后，旧配对永远过不了指纹复核，留着只会每轮重复排队再取消；
        注销后新文件由重建按新身份重新登记。"""
        key = p.get("key")
        if not key:
            return
        self._state.get("links", {}).pop(key, None)
        self._purge_stale_approvals("file", key)
        self._audit("link_fingerprint_stale", p.get("twin"),
                    "配对指纹失效，已注销旧登记，新文件将按新身份重新登记")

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
        self._notify_approval_digest()

    def _approval_digest(self):
        items = self._state.get("pending_approval", [])
        return _state_digest(items) if items else ""

    # ---- 删除管线：三条流共用一套待删生命周期（审查 般-5） ----
    # 视频 / 音乐 / 成人三条联动删除流共用：各自的待删队列
    # （pending_deletes / music_pending / adult_pending）、上面的
    # 共享批准批次（pending_approval + 清单指纹）、以及下面的
    # _purge_stale_approvals 与 _run_due_pendings。三条流的
    # 「删除前终核」刻意不同、不强行统一：
    # - 视频 _delete_gates_pass：账本配对必须在册，缺席即否决；
    # - 音乐 _music_gates_pass / 成人 _adult_gates_pass：账本缺席
    #   时以待删项自带的配对快照为准，靠磁盘实况核验兜底（整理
    #   重做会先注销旧配对，账本缺席是正常时序）；音乐另有基础
    #   库原件禁删。三者的源文件复活检查、身份（dev+inode）
    #   核验、唯一链接检查口径一致。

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

    def _run_due_pendings(self, state_key, approval_of, execute):
        """The shared due-pending loop of the music and adult
        flows: wait out the due time, hand the item to the shared
        approval batch while auto-delete is off, otherwise execute;
        a failed execution retries in 5 minutes. The video flow
        keeps its own loop (_execute_pending_deletes) — its gates
        run inside the loop because its approval items are built
        from gate evidence."""
        pend = self._state.get(state_key, [])
        if not pend or self._dry_run or not self._side_effects_allowed():
            return
        now = time.time()
        remain = []
        for item in list(pend):
            if now < float(item.get("due", 0) or 0):
                remain.append(item)
                continue
            if not self._auto_delete:
                self._queue_approval(approval_of(item))
                continue
            if not execute(item):
                item["due"] = now + 300
                remain.append(item)
        self._state[state_key] = remain
        self._save_state()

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

    @_serialized_state
    def _execute_pending_deletes(self):
        pendings = self._state["pending_deletes"]
        if not pendings or self._dry_run or not self._side_effects_allowed():
            return
        now = time.time()
        remain = []
        changed = False
        self._partial_pause_seen = set()
        self._delete_batch_link_groups = self._link_hash_groups()
        for item in list(pendings):
            if now < float(item.get("due", 0) or 0):
                remain.append(item)
                continue
            ok, reason = self._delete_gates_pass(item)
            if not ok:
                action = ("sync_delete_obsolete" if "已不存在" in reason
                          else "sync_delete_cancelled")
                self._audit(action, item.get("twin"), reason)
                if "指纹" in reason:
                    self._retire_stale_link(item)
                changed = True
                continue
            if not self._auto_delete:
                approval = {
                    "id": uuid.uuid4().hex, "kind": "file",
                    "twin": item.get("twin"), "origin": item.get("origin"),
                    "hash": item.get("hash"), "title": item.get("title"),
                    "key": item.get("key"), "event_id": item.get("id"),
                    "detected": item.get("detected"),
                    "reason": item.get("reason"),
                    "scene": item.get("scene"),
                    "gen_info": item.get("gen_info"),
                    "evidence": item.get("last_error") or "等待时间已到，删除前检查已通过；等你在插件页批准"}
                self._queue_approval(approval)
                changed = True
                continue
            if self._is_generation_pending(item):
                # 洗版换代（v0.9.107）：自动删除到期也按判定删
                # 输家，不再无条件删旧版。旧版胜 → 撤销洗版；
                # 失败按既有口径 5 分钟后复查。
                verdict = self._pending_generation_verdict(item)
                item["gen_verdict"] = verdict
                self._audit(
                    "generation_verdict", item.get("twin"),
                    f"《{item.get('title') or ''}》自动删除判定保留"
                    f"{'新版' if verdict['winner'] == 'new' else '旧版'}"
                    f"（{verdict['dimension']}）：{verdict['basis']}")
                if verdict["winner"] == "old":
                    exec_item = dict(item)
                    exec_item.setdefault("kind", "file")
                    ok, why = self._execute_keep_old(exec_item)
                    if ok:
                        changed = True
                        self._notify(
                            "浣熊 · 洗版自动判定",
                            f"《{item.get('title') or ''}》已保留旧版："
                            f"{verdict['basis']}。新版已删除。")
                    else:
                        item["due"] = now + 300
                        item["last_error"] = f"撤销洗版未完成：{why}；5 分钟后复查"
                        remain.append(item)
                        changed = True
                    continue
            if self._do_delete_twin(item):
                changed = True
            else:
                item["due"] = now + 300
                item["last_error"] = "安全终核或状态保存失败；5 分钟后复查"
                remain.append(item)
                changed = True
        self._partial_pause_seen = None
        self._delete_batch_link_groups = None
        self._state["pending_deletes"] = remain
        if changed and not self._save_state():
            self._state["pending_deletes"] = copy.deepcopy(pendings)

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
        current_batch = self._approval_digest()
        if not batch_id or batch_id != current_batch:
            self._notify("浣熊 · 批准未执行",
                         "待删清单已经变化，刚才那次批准没有执行；请打开插件页重新查看清单。")
            return dict(refused, reason="stale",
                        message="待删清单已经变化，请刷新插件页重新查看后再批准。")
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
            if not self._side_effects_allowed():
                n_skip += len(items) - index
                for left in items[index:]:
                    failures.append({
                        "name": self._approval_item_view(left)["name"],
                        "reason": "执行中途插件被停用或进入只读保护，未执行"})
                break
            if item.get("kind") in ("file", "music", "adult"):
                item["approved_digest"] = current_batch
                item["approved_at"] = time.time()
            kind = item.get("kind")
            fail_reason = "安全终核未通过或动作未完成"
            try:
                if kind == "adult":
                    success = self._adult_execute_delete(item, approved=True)
                    n_files += int(bool(success))
                    if success:
                        freed_bytes += self._approval_item_size(item)
                elif kind == "music":
                    success = self._music_execute_delete(item, approved=True)
                    n_files += int(bool(success))
                    if success:
                        freed_bytes += self._approval_item_size(item)
                elif kind == "record":
                    success = self._remove_one_record(item.get("hash"), item.get("name"),
                                                      source=item.get("source", "TR"))
                    n_records += int(bool(success))
                elif kind == "file" \
                        and self._approval_scene(item) \
                        == self.SCENE_GENERATION_REPLACED:
                    # 洗版换代：按判定删输家。判定与依据写进
                    # 条目数据与审计，卡片上「将删除/保留」标
                    # 记就是这个判定。
                    verdict = self._generation_verdict(item)
                    item["gen_verdict"] = verdict
                    self._audit(
                        "generation_verdict",
                        item.get("twin") or item.get("name"),
                        f"《{item.get('title') or ''}》判定保留"
                        f"{'新版' if verdict['winner'] == 'new' else '旧版'}"
                        f"（{verdict['dimension']}）：{verdict['basis']}")
                    gen_cmp = self._generation_compare(item) or {}
                    if verdict["winner"] == "old":
                        success, fail_reason = \
                            self._execute_keep_old(item)
                        if success:
                            gen_deleted_new += 1
                            freed_bytes += int(
                                gen_cmp.get("new_size") or 0)
                    else:
                        success = self._do_delete_twin(item)
                        if success:
                            gen_deleted_old += 1
                            freed_bytes += int(
                                gen_cmp.get("old_size") or 0)
                    n_files += int(bool(success))
                elif kind == "file":
                    success = self._do_delete_twin(item)
                    n_files += int(bool(success))
                    if success:
                        freed_bytes += self._approval_item_size(item)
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
        self._save_state()
        self._audit("approval_executed", "pending_approval",
                    f"files={n_files} records={n_records} skipped={n_skip}")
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
        items = self._state.get("pending_approval", [])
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
        text = f"已自动处理 {done} 项"
        if detail:
            text += "：" + "，".join(detail)
        self._notify("浣熊 · 自动处理", text + "。")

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
        cleanup_empty_dirs(file_path, [self._library_root, self._download_root])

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

    def api_status(self, **kwargs):
        return {"success": True, "data": {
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
    SCENE_MUSIC_SOURCE_DELETED = "原件已删"     # 音乐专辑：做种原件被删，删整理目录整理份
    SCENE_MUSIC_BASE_DELETED = "基础库已删"     # 音乐基础：基础库原件被删，只删整理目录镜像
    SCENE_ADULT_LIBRARY_DELETED = "成人库已删"  # 成人：成人库侧被删，删下载目录原件
    SCENE_ADULT_DOWNLOAD_DELETED = "成人原件已删"  # 成人：下载目录原件被删，删成人库整理份
    SCENE_DEAD_SEED = "清死种"                  # 清死种：校验确认文件全不在，只清种子记录
    SCENE_LINKED_DELETE = "联动删除"            # 兜底：联动删除，具体情形见 reason
    _KNOWN_SCENES = frozenset({
        SCENE_GENERATION_REPLACED, SCENE_LIBRARY_DELETED,
        SCENE_DOWNLOAD_DELETED, SCENE_MUSIC_VIEW_DELETED,
        SCENE_MUSIC_SOURCE_DELETED, SCENE_MUSIC_BASE_DELETED,
        SCENE_ADULT_LIBRARY_DELETED, SCENE_ADULT_DOWNLOAD_DELETED,
        SCENE_DEAD_SEED, SCENE_LINKED_DELETE})

    def _approval_item_size(self, item):
        size = item.get("size") or 0
        if size:
            return int(size)
        if item.get("kind") == "file":
            link = self._state.get("links", {}).get(item.get("key") or "")
            if isinstance(link, dict) and link.get("fp_size"):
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

    def _is_generation_pending(self, item):
        """待删队列（pending_deletes）里的这条是不是洗版换代：
        入队时 scene 已写明，再按账本 lib_replaced 标记复核
        （标记已清说明换代状态变了，不再按洗版处理）。"""
        if item.get("scene") != self.SCENE_GENERATION_REPLACED:
            return False
        link = self._state.get("links", {}).get(item.get("key") or "")
        return isinstance(link, dict) and bool(link.get("lib_replaced"))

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
            f".raccoon-restore-{uuid.uuid4().hex}")
        try:
            os.link(source, tmp)
            verify_written_file(tmp, root, identity=tuple(expected_id))
            os.rename(tmp, target)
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
        if item.get("kind") != "file" \
                or self._approval_scene(item) != self.SCENE_GENERATION_REPLACED:
            return False, "这条不是洗版换代条目，没有「删除新版」可选。"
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
        if not is_within(lib, self._library_root, include_root=False) \
                or not is_within(old_dl, self._download_root,
                                 include_root=False):
            return False, "配对路径不在已配置根目录内，已中止。"
        if not self._delete_target_allowed(old_dl):
            return False, "旧版文件位于受保护的音乐基础库，已中止。"
        try:
            validate_path(old_dl, self._download_root, include_root=False)
            validate_path(lib, self._library_root, include_root=False)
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
        if recorded_new:
            try:
                expected_new = parse_identity_key(recorded_new)
            except SafetyError:
                expected_new = None
            if expected_new is not None and new_id != expected_new:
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
            new_dl = self._find_path_by_identity(self._download_root, new_id)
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
                        if not new_link.get("fp_size"):
                            new_link["fp_size"] = nst2.st_size
                        if not new_link.get("fp_mtime"):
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
        if not self._relink_path(lib, old_dl, old_id, self._library_root):
            self._finish_action(action_id)
            self._audit("gen_kept_old_failed", lib,
                        "换回旧版链接失败，媒体库没有动")
            return False, "换回旧版文件失败，已中止（媒体库没有动）。"
        # ② 删新版下载文件（若有）；被安全闸拦下就回滚第 ① 步。
        if new_dl is not None:
            try:
                safe_remove_file(
                    new_dl, new_key, [self._download_root],
                    expected_size=(new_link or {}).get("fp_size"),
                    expected_mtime=(new_link or {}).get("fp_mtime"))
            except SafetyError as exc:
                rolled = self._relink_path(
                    lib, new_dl, new_id, self._library_root)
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
        self._state["pending_deletes"] = [
            p for p in self._state.get("pending_deletes", [])
            if p.get("key") not in (key, new_link_key)]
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
        的条目）：视频看账本换代标记/审计与 origin；音乐看
        mkind 与 twin 落在哪一侧（推不出再看 evidence 里的
        目标侧措辞）；成人看 twin 落在哪一侧（再看 evidence
        措辞）；种子记录恒为清死种。推导不出具体情形时给
        兜底「联动删除」，保证条条有标签。"""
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
            if (item.get("mkind") or "") == "base":
                return self.SCENE_MUSIC_BASE_DELETED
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
                return self.SCENE_MUSIC_BASE_DELETED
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

    def api_pending(self, **kwargs):
        return {"success": True, "data": self._api_approval_batch()}

    def api_approve_deletes(self, **kwargs):
        batch_id = str(kwargs.get("confirmation")
                       or kwargs.get("batch_id") or "").strip()
        if not batch_id:
            return {"success": False,
                    "message": "缺少清单校验值；请刷新插件页后重试。"}
        result = self._execute_approved_deletes(batch_id=batch_id)
        if not result.get("executed"):
            return {"success": False,
                    "message": result.get("message")
                    or "批准未执行，请刷新插件页重新查看清单。"}
        message = (f"已执行：删除文件 {result['files']} 个，"
                   f"清除种子记录 {result['records']} 条")
        if result["skipped"]:
            message += f"，跳过并转人工复核 {result['skipped']} 项"
            for failure in result.get("failures", [])[:5]:
                message += f"；《{failure['name']}》未执行：{failure['reason']}"
        return {"success": True, "message": message + "。"}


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
        self._save_state()
        return len(items)

    def api_reject_deletes(self, **kwargs):
        confirmation = str(kwargs.get("confirmation")
                           or kwargs.get("batch_id") or "").strip()
        if not confirmation:
            return {"success": False,
                    "message": "缺少清单校验值；请刷新插件页后重试。"}
        count = self._reject_confirmed_batch(confirmation)
        if not count:
            return {"success": False,
                    "message": "待删清单已经变化或为空，请刷新插件页重新查看。"}
        return {"success": True,
                "message": f"已取消这批 {count} 项，不会删除；"
                           "同类动作 30 天内不会再进待删清单。"}

    @_serialized_state
    def _reject_confirmed_batch(self, confirmation):
        if confirmation != self._approval_digest():
            return 0
        return self._do_reject_deletes()

    def api_audit(self, **kwargs):
        return {"success": True, "data": self._state.get("audit", [])[-100:]}

