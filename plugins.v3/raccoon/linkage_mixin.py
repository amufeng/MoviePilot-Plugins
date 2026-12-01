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
import os
import time
import uuid

from app.db.oper.transferhistory import TransferHistoryOper

from .common import _serialized_state, _state_digest, logger
from .downloaders import tget as _dl_tget
from .safety import (SafetyError, cleanup_empty_dirs, is_within, parse_identity_key,
                     safe_remove_file, validate_directory_pair, validate_path)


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

    def _rebuild_video_links(self, download_root, library_root):
        """Recover current hard-link pairs without discarding missing-side history."""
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
                    # 洗掉，执行闸就永远查不出 inode 复用。
                    if "fp_size" not in old or "fp_mtime" not in old:
                        old["fp_size"] = st.st_size
                        old["fp_mtime"] = int(st.st_mtime)
                        changed = True
                    continue
                links[key] = {"lib": path, "dl": source,
                              "hash": (old or {}).get("hash"),
                              "title": (old or {}).get("title"),
                              "fp_size": st.st_size,
                              "fp_mtime": int(st.st_mtime)}
                changed = True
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
            event = {
                "id": uuid.uuid4().hex, "twin": twin, "origin": origin,
                "hash": info.get("hash"), "title": info.get("title"), "key": key,
                "due": now + self._delete_delay_minutes * 60,
                "detected": now, "dry_run_at_queue": self._dry_run,
            }
            pendings.append(event)
            info["dry_notified"] = True
            changed = True
            gone_side = "媒体库" if origin == "lib" else "下载目录"
            twin_side = "下载目录" if origin == "lib" else "媒体库"
            act = "（试运行，仅报告）" if self._dry_run else ""
            self._notify("浣熊 · 检测到删除",
                         f"{gone_side}里的这个文件被删了：{lib if origin == 'lib' else dl}\n"
                         f"{act}{self._delete_delay_minutes} 分钟后，{twin_side}里的对应文件会进入待删处理：{twin}"
                         + (f"\n所属：{info.get('title')}" if info.get("title") else ""))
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
                         f"检测到《{name}》的文件被删除，已暂停订阅以防 MP 补下。\n"
                         f"触发文件：{evidence}")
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
            alive = [v for k2, v in self._state["links"].items()
                     if v.get("hash") == thash and k2 not in queued_keys
                     and os.path.exists(v.get("dl") or "")]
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
            self._notify("浣熊 · 种子已暂停",
                         f"《{title or thash}》只删了其中一部分文件，已把 "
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
    # 共享批准批次（pending_approval + 确认码）、以及下面的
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
        items = self._state.get("pending_approval", [])
        if not items:
            return
        now = time.time()
        if not force and now - self._state.get("last_approval_notify", 0) < 1800:
            return
        self._state["last_approval_notify"] = now
        files = [i for i in items if i.get("kind") == "file"]
        records = [i for i in items if i.get("kind") == "record"]
        total_size = sum(i.get("size", 0) for i in files)
        lines = []
        for i in items[:8]:
            if i.get("kind") == "file":
                lines.append(f"文件：{i.get('twin')}")
            elif i.get("kind") == "music":
                lines.append(f"音乐文件：{i.get('twin')}")
            elif i.get("kind") == "adult":
                lines.append(f"成人文件：{i.get('twin')}")
            else:
                lines.append(f"种子记录：{i.get('name')}")
        more = f"\n……另有 {len(items) - 8} 项" if len(items) > 8 else ""
        self._notify("浣熊 · 待删清单（等你确认）",
                     f"自动删除已关闭，以下 {len(items)} 项删除在等你批准"
                     f"（文件 {len(files)} 个共 {total_size / 1e9:.2f} GB，种子记录 {len(records)} 条）：\n"
                     + "\n".join(lines) + more
                     + f"\n确认码：{self._approval_digest()}\n确认后才会执行删除。")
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
                    "evidence": item.get("last_error") or "等待时间已到，删除前检查已通过；等你用确认码批准"}
                self._queue_approval(approval)
                changed = True
                continue
            if self._do_delete_twin(item):
                changed = True
            else:
                item["due"] = now + 300
                item["last_error"] = "安全终核或状态保存失败；5 分钟后复查"
                remain.append(item)
                changed = True
        self._state["pending_deletes"] = remain
        if changed and not self._save_state():
            self._state["pending_deletes"] = copy.deepcopy(pendings)

    @_serialized_state
    def _execute_approved_deletes(self, batch_id=None, trusted_config=False):
        items = copy.deepcopy(self._state.get("pending_approval", []))
        if not items or not self._side_effects_allowed():
            return False
        current_batch = self._approval_digest()
        if not batch_id or batch_id != current_batch:
            self._notify("浣熊 · 批准未执行", "确认码不对，或待删清单已经变化，请重新查看清单和确认码。")
            return False
        batch_action = "approval:" + current_batch
        inflight = self._state.setdefault("inflight_actions", {})
        if batch_action in inflight:
            return False
        self._state["pending_approval"] = []
        inflight[batch_action] = {"items": items, "started": time.time()}
        if not self._save_state():
            self._state["pending_approval"] = items
            inflight.pop(batch_action, None)
            return False
        n_files = n_records = n_skip = 0
        remaining = list(items)
        for index, item in enumerate(items):
            if not self._side_effects_allowed():
                n_skip += len(items) - index
                break
            if item.get("kind") in ("file", "music", "adult"):
                item["approved_digest"] = current_batch
                item["approved_at"] = time.time()
            kind = item.get("kind")
            try:
                if kind == "adult":
                    success = self._adult_execute_delete(item, approved=True)
                    n_files += int(bool(success))
                elif kind == "music":
                    success = self._music_execute_delete(item, approved=True)
                    n_files += int(bool(success))
                elif kind == "record":
                    success = self._remove_one_record(item.get("hash"), item.get("name"),
                                                      source=item.get("source", "TR"))
                    n_records += int(bool(success))
                elif kind == "file":
                    success = self._do_delete_twin(item)
                    n_files += int(bool(success))
                else:
                    success = False
            except Exception as exc:
                success = False
                self._audit("approved_delete_error", item.get("id"), type(exc).__name__)
            if not success:
                n_skip += 1
                self._state.setdefault("legacy_pending_review", []).append({
                    "id": item.get("id") or uuid.uuid4().hex,
                    "kind": "approval_failed", "item": item,
                    "status": "needs_review", "reason": "批准后安全终核未通过或动作未完成"})
                self._audit("approved_delete_skipped", item.get("twin") or item.get("name"),
                            "安全终核未通过；旧批准不可复用，需要重新检测/确认")
            remaining.pop(0)
            self._state.setdefault("inflight_actions", {})[batch_action]["items"] = copy.deepcopy(remaining)
            if not self._save_state():
                break
        else:
            remaining = []
        for item in remaining:
            item.pop("approved_digest", None)
            item.pop("approved_at", None)
            item["reconfirmation"] = uuid.uuid4().hex
        self._state["pending_approval"] = remaining
        self._state.setdefault("inflight_actions", {}).pop(batch_action, None)
        if self._state.get("pending_approval"):
            self._state["approval_reconfirm_required"] = True
        else:
            self._state.pop("approval_reconfirm_required", None)
        self._save_state()
        self._audit("approval_executed", "pending_approval",
                    f"files={n_files} records={n_records} skipped={n_skip}")
        self._notify("浣熊 · 待删清单已执行",
                     f"按确认码执行完毕：删除文件 {n_files} 个，清除种子记录 {n_records} 条，"
                     f"跳过并转人工复核 {n_skip} 项。")
        return True

    def _record_manifest_absent(self, inst, thash, source=None):
        """Only the downloader's CURRENT file mapping can prove total absence."""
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
    def _remove_one_record(self, thash, name, source="TR"):
        """Clear one downloader record only after a fresh, fail-closed manifest check."""
        if not self._side_effects_allowed() or not thash:
            return False
        try:
            _qn, qb_inst, _tn, tr_inst = self._downloaders()
        except Exception as e:
            logger.error(f"浣熊 获取下载器失败，保留记录 {thash}: {type(e).__name__}")
            return False
        inst = qb_inst if source == "qB" else tr_inst
        if inst is None:
            return False
        safe, exists, reason = self._record_manifest_absent(inst, thash, source=source)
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
            if self._remove_one_record(thash, title, source=label):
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
            self._notify("浣熊 · 种子记录已清",
                         f"《{title or thash}》文件已删净，已清除 {'/'.join(removed)} 中的种子记录。")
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

    def _api_approval_batch(self):
        items = copy.deepcopy(self._state.get("pending_approval", []))
        return {"confirmation": self._approval_digest(), "items": items}

    def api_pending(self, **kwargs):
        return {"success": True, "data": self._api_approval_batch()}

    def api_approve_deletes(self, **kwargs):
        batch_id = str(kwargs.get("confirmation") or kwargs.get("batch_id") or "")
        if not batch_id:
            return {"success": False, "message": "缺少清单确认码；请先查看待删清单并提交确认码。"}
        self._start_background(self._execute_approved_deletes, batch_id)
        return {"success": True, "message": "确认码已提交，正在重新核验待删清单。"}


    @_serialized_state
    def _do_reject_deletes(self):
        items = self._state.get("pending_approval", [])
        self._state["pending_approval"] = []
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
        confirmation = str(kwargs.get("confirmation") or kwargs.get("batch_id") or "")
        if not confirmation or confirmation != self._approval_digest():
            return {"success": False, "message": "驳回需要当前待删清单确认码。"}
        self._start_background(self._reject_confirmed_batch, confirmation)
        return {"success": True, "message": "确认码已提交，正在驳回当前清单。"}

    @_serialized_state
    def _reject_confirmed_batch(self, confirmation):
        if confirmation != self._approval_digest():
            return 0
        return self._do_reject_deletes()

    def _approval_job_entry(self, approve: bool, confirmation=""):
        """待删清单批准/驳回的一次性触发（配置开关，一次性开关的套路，
        不依赖插件 HTTP 接口）。执行后自动复位开关。"""
        try:
            if approve:
                self._execute_approved_deletes(batch_id=str(confirmation or "").strip())
            else:
                self._reject_confirmed_batch(str(confirmation or "").strip())
        finally:
            key = "approve_deletes_once" if approve else "reject_deletes_once"
            if approve:
                self._approve_once = False
            else:
                self._reject_once = False
            try:
                cfg = self.get_config() or {}
                cfg[key] = False
                self.update_config(cfg)
            except Exception as e:
                logger.error(f"浣熊 复位 {key} 失败: {e}")

    def api_audit(self, **kwargs):
        return {"success": True, "data": self._state.get("audit", [])[-100:]}

