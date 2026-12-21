# -*- coding: utf-8 -*-
"""Adult delete linkage and the shared delete-pending lifecycle
(2026-12 feature cut: the video pairing / generation-replacement /
music flows were removed with their features; what remains is the
shared approval batch, inflight-action bookkeeping and the
fail-closed downloader record cleanup that the adult flow uses).

The adult pairing ledger (adult_links in the state) maps each
organized file's (dev, inode) to its download-side and
library-side paths. A deletion detected on either side queues the
twin for deletion behind the safety gates (delay, snapshot
re-checks); when an entry's files are all gone its TR/qB records
are cleaned up too — only after the downloader's CURRENT file
mapping is checked against the disk, and only the record is
removed, never a file. The pending-deletion approval APIs live here
as well.
"""
import copy
import os
import time
import uuid

from .common import _serialized_state, _state_digest, logger
from .safety import SafetyError, is_within, validate_directory_pair


class LinkageMixin:
    # ---- 飞牛回收站识别 ----
    # 飞牛删除把库侧文件移进回收站（.@#local/trash 镜像原路径），
    # 硬链接数不降到 1，安全终核按设计拒绝删原件。终核/卡片/
    # 通知要把这个原因说清，用户才知道先清回收站。

    @staticmethod
    def _trash_mirror_candidates(path):
        """回收站里与 path 对应的镜像位置：飞牛把删掉的文件按
        相对用户目录的原路径放进 .@#local/trash，逐层祖先都试。"""
        if not path:
            return []
        path = os.path.abspath(str(path))
        candidates = []
        ancestor = os.path.dirname(path)
        while True:
            rel = os.path.relpath(path, ancestor)
            candidates.append(os.path.join(
                ancestor, ".@#local", "trash", rel))
            parent = os.path.dirname(ancestor)
            if parent == ancestor:
                break
            ancestor = parent
        return candidates

    def _other_link_in_trash(self, twin, source=None):
        """目标还有别的硬链接、且其中一份在飞牛回收站里。"""
        if not twin:
            return False
        try:
            st = os.lstat(twin)
        except OSError:
            return False
        if st.st_nlink <= 1:
            return False
        seen = {os.path.abspath(str(twin))}
        for base in (twin, source):
            for candidate in self._trash_mirror_candidates(base):
                if candidate in seen:
                    continue
                seen.add(candidate)
                try:
                    cst = os.lstat(candidate)
                except OSError:
                    continue
                if (cst.st_dev, cst.st_ino) == (st.st_dev, st.st_ino):
                    return True
        return False

    def _trash_warning_for_item(self, item):
        """待删项的目标被回收站里的另一份挡住时的人话原因，
        没挡住返回空串。"""
        if not isinstance(item, dict) or item.get("kind") != "adult":
            return ""
        twin = item.get("twin")
        source = item.get("lib") if twin == item.get("dl") else item.get("dl")
        if not self._other_link_in_trash(twin, source):
            return ""
        label = "原件" if twin == item.get("dl") else "整理份"
        return f"{label}还有一份在飞牛回收站，先清回收站再删除"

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

    # ---- 待删清单：入队、指纹与批量失效 ----

    @staticmethod
    def _queue_identity(item):
        if not isinstance(item, dict):
            return None
        if item.get("key"):
            return (item.get("kind"), item.get("key"))
        if item.get("twin"):
            return (item.get("kind"), item.get("twin"))
        return None

    @classmethod
    def _dedupe_queue(cls, items):
        seen, kept = set(), []
        for item in items or []:
            ident = cls._queue_identity(item)
            if ident is not None:
                if ident in seen:
                    continue
                seen.add(ident)
            kept.append(item)
        return kept

    def _queue_approval(self, item):
        """Add an item to a versioned approval batch; every change invalidates old approval.

        同一原件（kind+key，或无 key 时 kind+twin 路径）只保留
        一项：侦测重排与人工复核重新排队叠加时不再重复入队
        （2026-12-21 待删清单同片两项）。"""
        ident = self._queue_identity(item)
        if ident is not None and any(
                self._queue_identity(p) == ident
                for p in self._state.get("pending_approval", [])):
            return False
        item = dict(item)
        item.setdefault("id", uuid.uuid4().hex)
        item["queued"] = time.time()
        if not str(item.get("reason") or "").strip():
            # 待删条目必须带删除原因（v0.9.102 总闸兜底）：入队
            # 路径源头已写 reason，漏写的按条目自带证据当场补出，
            # 保证清单里条条有原因可看。
            item["reason"] = self._approval_reason(item)
        if str(item.get("scene") or "").strip() not in self._KNOWN_SCENES:
            # 场景标签同理（v0.9.103 总闸兜底）：有 reason 必有
            # scene，缺失或不在全集内的一律按实据推导。
            item["scene"] = self._derive_pending_scene(item)
        self._state["pending_approval"].append(item)
        self._audit("delete_queued", item.get("twin") or item.get("name") or item.get("hash"),
                    item.get("evidence", ""))
        self._record_event(
            "delete", "待删产生",
            f"《{self._approval_item_view(item)['name']}》"
            f" · {item.get('scene', '')}，等你批准")
        self._notify_approval_digest()
        return True

    def _record_delete_history(self, action, items, files=0,
                               records=0, skipped=0, freed_bytes=0):
        """待删清单每次处置（手动批准/取消/自动）落一条持久
        记录，详情页动态区展示。只记片名与数字，不记路径/哈希。
        调用方负责随后 _save_state 落盘（2026-12-21 教训：审计
        写在保存之后，执行记录没落盘、页面无从确认）。"""
        names = []
        for item in items or []:
            try:
                name = self._approval_item_view(item)["name"]
            except Exception:
                name = str(item.get("name") or "")
            if name and name not in names:
                names.append(name)
        history = self._state.setdefault("delete_history", [])
        history.append({
            "ts": time.time(), "action": action,
            "names": names[:5], "count": len(items or []),
            "files": int(files), "records": int(records),
            "skipped": int(skipped),
            "freed_bytes": int(freed_bytes or 0)})
        del history[:-20]
        label = {"approved": "待删已执行", "auto": "自动删除",
                 "rejected": "待删已取消"}.get(action, "待删处置")
        detail = f"《{names[0]}》" if names else ""
        if len(names) > 1 or len(items or []) > 1:
            detail += f" 等 {len(items or [])} 项"
        parts = []
        if files:
            parts.append(f"删文件 {files} 个")
        if records:
            parts.append(f"清种子记录 {records} 条")
        if skipped:
            parts.append(f"{skipped} 项转人工复核")
        if freed_bytes:
            parts.append(f"腾出 {freed_bytes / 1e9:.1f} GB")
        if action == "rejected":
            parts.append("整批不删")
        if parts:
            detail = (detail + " · " if detail else "") + "，".join(parts)
        self._record_event("delete", label, detail)
        return detail

    def _approval_digest(self):
        items = self._state.get("pending_approval", [])
        return _state_digest(items) if items else ""

    def _purge_stale_approvals(self, kind, key):
        """Drop queued approvals for one (kind, key) and flag that
        the batch changed."""
        items = self._state.get("pending_approval", [])
        kept = [p for p in items
                if not (p.get("kind") == kind and p.get("key") == key)]
        if len(kept) == len(items):
            return False
        self._state["pending_approval"] = kept
        self._state["approval_reconfirm_required"] = True
        return True

    def _run_due_pendings(self, state_key, approval_of, execute):
        """The shared due-pending loop of the adult flow: wait out
        the due time, hand the item to the shared approval batch
        while auto-delete is off, otherwise execute; a failed
        execution retries in 5 minutes."""
        pend = self._state.get(state_key, [])
        if not pend or not self._side_effects_allowed():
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
            if execute(item):
                self._record_event(
                    "delete", "自动删除",
                    f"《{self._approval_item_view(item)['name']}》"
                    " · 联动原件已删")
            else:
                self._record_event(
                    "delete", "删除未执行",
                    f"《{self._approval_item_view(item)['name']}》"
                    " · 安全终核未通过，5 分钟后重试")
                item["due"] = now + 300
                remain.append(item)
        self._state[state_key] = remain
        self._save_state()

    def _notify_approval_digest(self, force=False):
        """待删清单通知（v0.9.104 简洁口径）：只报条数、合计大小
        和一句「到插件页处理」；用片名不用路径，绝不出现确认码
        或任何哈希串。通知时机与节流（30 分钟）不变。自动处理
        模式下不发这条「等你批准」摘要——条目会被自动流程办掉，
        只在办完后发一条简洁汇总（_auto_execute_approvals）。"""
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
            warning = self._trash_warning_for_item(items[0])
            if warning:
                text += warning + "。"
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
    def _execute_approved_deletes(self, batch_id=None, auto=False):
        """Execute the whole approval batch on the one-click
        approval (v0.9.107: no per-item selection any more).
        batch_id is the list fingerprint the approver saw
        (computed when the plugin page was opened); any change
        to the list since then refuses the run. One item failing
        never blocks the rest; failures are counted and listed
        with their reasons. Returns a result dict: executed flag
        plus per-kind counts and failures, or a refusal reason
        for the caller to surface."""
        refused = {"executed": False, "files": 0, "records": 0,
                   "skipped": 0, "failures": []}
        all_items = copy.deepcopy(self._state.get("pending_approval", []))
        items = all_items
        if not items:
            return dict(refused, reason="empty",
                        message="待删清单是空的，没有可执行的项。")
        if not self._side_effects_allowed():
            return dict(refused, reason="blocked",
                        message="插件当前不可执行删除（未启用或只读保护中）。")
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
        freed_bytes = 0
        failures = []
        remaining = list(items)
        # 自动整批执行期间压住逐条子通知（如清种子记录），
        # 战果由调用方一条汇总交代；手动一键删除不受影响。
        self._batch_quiet_notify = bool(auto)
        for index, item in enumerate(items):
            if not self._side_effects_allowed():
                n_skip += len(items) - index
                for left in items[index:]:
                    failures.append({
                        "name": self._approval_item_view(left)["name"],
                        "reason": "执行中途插件被停用或进入只读保护，未执行"})
                break
            if item.get("kind") in ("adult", "record"):
                item["approved_digest"] = current_batch
                item["approved_at"] = time.time()
            kind = item.get("kind")
            fail_reason = "安全终核未通过或动作未完成"
            self._last_delete_fail_reason = ""
            try:
                if kind == "adult":
                    success = self._adult_execute_delete(item, approved=True)
                    n_files += int(bool(success))
                    if success:
                        freed_bytes += self._approval_item_size(item)
                elif kind == "record":
                    success = self._remove_one_record(item.get("hash"), item.get("name"),
                                                      source=item.get("source", "TR"))
                    n_records += int(bool(success))
                else:
                    success = False
            except Exception as exc:
                success = False
                fail_reason = f"执行异常（{type(exc).__name__}）"
                self._audit("approved_delete_error", item.get("id"), type(exc).__name__)
            if not success:
                n_skip += 1
                specific = str(getattr(
                    self, "_last_delete_fail_reason", "") or "").strip()
                if specific:
                    fail_reason = specific
                failures.append({
                    "name": self._approval_item_view(item)["name"],
                    "reason": fail_reason})
                self._state.setdefault("legacy_pending_review", []).append({
                    "id": item.get("id") or uuid.uuid4().hex,
                    "kind": "approval_failed", "item": item,
                    "status": "needs_review", "reason": fail_reason,
                    "failed_at": time.time()})
                self._audit("approved_delete_skipped", item.get("twin") or item.get("name"),
                            f"一键删除未执行：{fail_reason}；已转人工复核")
            remaining.pop(0)
            self._state.setdefault("inflight_actions", {})[batch_action]["items"] = copy.deepcopy(remaining)
            if not self._save_state():
                break
        else:
            remaining = []
        self._batch_quiet_notify = False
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
        self._record_delete_history(
            "auto" if auto else "approved", items,
            files=n_files, records=n_records, skipped=n_skip,
            freed_bytes=freed_bytes)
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
                "freed_bytes": freed_bytes,
                "failures": failures}

    def _auto_execute_approvals(self):
        """自动处理模式接管存量待批准清单（v0.9.108）：auto_delete
        开着时，pending_approval 里积压的条目由插件自己的批准执行
        路径按同一套规则办掉——指纹用清单当前值现算，等于用户点了
        一键删除。办完只发一条简洁汇总；失败条目由执行路径转人工
        复核留置，不重复尝试。"""
        if not getattr(self, "_auto_delete", False):
            return
        items = self._state.get("pending_approval", [])
        if not items or not self._side_effects_allowed():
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
        if result.get("freed_bytes"):
            detail.append(f"腾出 {result['freed_bytes'] / 1e9:.1f} GB")
        if result.get("skipped"):
            detail.append(f"{result['skipped']} 项未执行、已留置待人工复核")
            failures = result.get("failures") or []
            if failures:
                detail.append(
                    f"《{failures[0]['name']}》{failures[0]['reason']}")
        text = f"已自动处理 {done} 项"
        if detail:
            text += "：" + "，".join(detail)
        self._notify("浣熊 · 自动处理", text + "。")

    # ---- 种子记录清理：只按当前全量文件映射终核，fail-closed ----

    def _record_manifest_absent(self, inst, thash, source=None, torrents=None):
        """Only the downloader's CURRENT file mapping can prove total absence.

        torrents 是调用方在同一趟 pass 内刚拉到的全量清单快照；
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

        删后仍现拉一遍全量清单真回读验证（承重，保留）。"""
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

    def _audit_records_kept(self, thash, title, reason):
        """Audit a records_kept outcome at most once per torrent per
        day. 'Kept' is a standing state, not an event: auditing every
        retry fills the rolling 300-entry audit within minutes and
        pushes real events out of history."""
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
        # 只配了一个下载器时：循环本来就跳过 inst is None 的一侧、
        # 并把「全量清单里没有」算作该侧已完成，与 README 口径一致。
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
                # this side is already done — same semantics
                # _record_manifest_absent applies.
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
            # 只有不是自动整批执行时才发这条：整批的战果由结尾
            # 一条汇总交代，审计照常留痕。
            if not getattr(self, "_batch_quiet_notify", False):
                subject = f"《{title}》" if title else "相关"
                self._notify("浣熊 · 种子记录已清",
                             f"{subject}文件已删净，已清除 {'/'.join(removed)} 中的种子记录。")
        return ok_all

    @_serialized_state
    def _process_tail_cleanup_pending(self):
        """Retry loop for record-cleanup work left behind by adult
        deletions (the entry's files are gone but the downloader
        record could not be verified/removed yet). Exponential
        backoff per entry; the manifest check itself stays
        fail-closed in _remove_one_record."""
        adult_pending = self._state.get("adult_tail_cleanup_pending", {})
        pending = self._state.get("tail_cleanup_pending", {})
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
                "source": info.get("source", "adult"),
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

    def api_status(self):
        return {"success": True, "message": "", "data": {
            "pending_approval": len(self._state.get("pending_approval", [])),
            "auto_delete": self._auto_delete,
            "audit_recent": self._state.get("audit", [])[-10:],
        }}

    # ---- 待删清单的展示与批准（v0.9.101 起：插件页一键批准） ----
    # 指纹（_approval_digest）退回后台：页面打开时算好、随按钮
    # 参数带回，接口复核一致才执行；用户不再抄写任何码。

    _APPROVAL_KIND_LABELS = {"adult": "成人文件", "record": "种子记录"}

    # ---- 待删场景标签全集（v0.9.103） ----
    # 每条待删入队时除了 reason（完整原因文本，进审计与条目
    # 数据）还带一个 scene 短标签，卡片上以徽片紧贴名称显示。
    SCENE_ADULT_LIBRARY_DELETED = "成人库已删"  # 成人：成人库侧被删，删下载目录原件
    SCENE_ADULT_DOWNLOAD_DELETED = "成人原件已删"  # 成人：下载目录原件被删，删成人库整理份
    SCENE_LINKED_DELETE = "联动删除"        # 兜底：联动删除，具体情形见 reason
    _KNOWN_SCENES = frozenset({
        SCENE_ADULT_LIBRARY_DELETED, SCENE_ADULT_DOWNLOAD_DELETED,
        SCENE_LINKED_DELETE})

    def _approval_item_size(self, item):
        size = item.get("size") or 0
        if size:
            return int(size)
        twin = item.get("twin")
        if twin:
            try:
                return int(os.path.getsize(twin))
            except OSError:
                return 0
        return 0

    def _derive_pending_reason(self, item):
        """给没有自带原因的待删条目按实据补出原因（存量条目、
        旧版本入队的条目）。点名具体文件、不用模糊指代；任何
        情况下都返回非空文本，保证条条有原因可看。"""
        kind = item.get("kind") or ""
        if kind == "record":
            source = item.get("source", "TR")
            return (f"清种子记录：{source} 里这颗种子的文件已经核验确认"
                    "全都不在磁盘上了，只剩这条种子记录")
        if kind == "adult":
            return "成人联动删除：配对的另一侧文件已删除，这份是留下的一侧"
        return "联动删除：配对的另一侧文件已不存在，这份是留下的对应文件"

    def _approval_reason(self, item):
        """待删条目的删除原因（展示与入队兜底共用）：入队时写好
        的 reason 优先；其次是条目自带的 evidence（成人入队时写
        的就是原因本身）。"""
        reason = str(item.get("reason") or "").strip()
        if reason:
            return reason
        evidence = str(item.get("evidence") or "").strip()
        if evidence:
            return evidence
        return self._derive_pending_reason(item)

    def _derive_pending_scene(self, item):
        """按实据推导待删条目的场景标签（存量条目、旧版本入队
        的条目）：成人看 twin 落在哪一侧（再看 evidence 措辞）；
        种子记录恒为清种子记录。推导不出具体情形时给兜底
        「联动删除」，保证条条有标签。"""
        kind = item.get("kind") or ""
        if kind == "record":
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

    def _approval_scene(self, item):
        """待删条目的场景标签（入队落字段与展示/总闸共用）：
        条目自带且在全集内的 scene 优先，否则按实据推导。"""
        scene = str(item.get("scene") or "").strip()
        if scene in self._KNOWN_SCENES:
            return scene
        return self._derive_pending_scene(item)

    def _approval_item_view(self, item):
        """单个待删条目的展示数据：名称、大小、完整原因与
        场景标签。path 字段只给文件名（basename），不给完整
        路径（v0.9.106：卡片上不许出现完整路径糊脸）。"""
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
            "warning": self._trash_warning_for_item(item),
        }

    def _approval_view(self):
        """待删清单的展示视图：简介页卡片与读取接口共用。每项给
        出名称、大小、删除原因与场景标签，并汇总条数、文件数
        与总大小；顶层 confirmation 是当前清单指纹（后台校验值，
        不展示给用户抄写，只随批准按钮原样带回）。"""
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            items = copy.deepcopy(self._state.get("pending_approval", []))
        else:
            with lock:
                items = copy.deepcopy(
                    self._state.get("pending_approval", []))
        view = [self._approval_item_view(item) for item in items]
        confirmation = _state_digest(items) if items else ""
        return {"confirmation": confirmation, "items": view,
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
        """清单校验值的两种到法（RT44）：页面按钮的参数由前端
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
                    "message": "缺少清单校验值；请刷新插件页后重试。", "data": None}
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
        30-day rejection markers （取消按钮的语义）。Returns the
        number abandoned."""
        items = copy.deepcopy(self._state.get("pending_approval", []))
        rejected_existed = "adult_rejected" in self._state
        rejected = copy.deepcopy(self._state.get("adult_rejected", {}))
        reconfirm_existed = "approval_reconfirm_required" in self._state
        reconfirm = self._state.get("approval_reconfirm_required")
        audit_existed = "audit" in self._state
        audit = copy.deepcopy(self._state.get("audit", []))
        history_existed = "delete_history" in self._state
        history = copy.deepcopy(self._state.get("delete_history", []))
        self._state["pending_approval"] = []
        self._state.pop("approval_reconfirm_required", None)
        now = time.time()
        for item in items:
            if item.get("kind") == "adult" and item.get("key"):
                self._state.setdefault("adult_rejected", {})[item["key"]] = now
        self._audit("approval_rejected", "pending_approval", f"用户驳回 {len(items)} 项待删，不执行")
        if items:
            self._record_delete_history("rejected", items)
        if not self._save_state():
            self._state["pending_approval"] = items
            if rejected_existed:
                self._state["adult_rejected"] = rejected
            else:
                self._state.pop("adult_rejected", None)
            if reconfirm_existed:
                self._state["approval_reconfirm_required"] = reconfirm
            if audit_existed:
                self._state["audit"] = audit
            else:
                self._state.pop("audit", None)
            if history_existed:
                self._state["delete_history"] = history
            else:
                self._state.pop("delete_history", None)
            return 0
        return len(items)

    def api_reject_deletes(self, confirmation: str = "",
                           payload: dict = None):
        confirmation = self._approval_batch_id(confirmation, payload)
        if not confirmation:
            return {"success": False,
                    "message": "缺少清单校验值；请刷新插件页后重试。", "data": None}
        count = self._reject_confirmed_batch(confirmation)
        if not count:
            return {"success": False,
                    "message": "待删清单已变化、为空或取消未能保存，请刷新插件页重试。", "data": None}
        return {"success": True,
                "message": f"已取消这批 {count} 项，不会删除；"
                           "同类动作 30 天内不会再进待删清单。",
                "data": None}

    @_serialized_state
    def _reject_confirmed_batch(self, confirmation):
        if confirmation != self._approval_digest():
            return 0
        return self._do_reject_deletes()

    # ---- 人工复核区：删除没执行成的条目，详情页可见可处理 ----

    def _review_item_view(self, entry):
        item = entry.get("item") if isinstance(entry, dict) else None
        if not isinstance(item, dict):
            item = {}
        lib_dir = os.path.basename(
            os.path.dirname(item.get("lib") or ""))
        name = (item.get("title") or item.get("name")
                or (lib_dir if lib_dir not in ("", ".", "/") else "")
                or os.path.basename(item.get("twin") or "")
                or os.path.basename(item.get("lib") or "")
                or os.path.basename(item.get("dl") or "")
                or entry.get("name") or "未命名条目")
        warning = self._trash_warning_for_item(item)
        reason = str(entry.get("reason") or "").strip()
        if warning:
            reason = warning
        elif not reason:
            reason = ("删除没有执行成，等你确认怎么处理"
                      if entry.get("kind") == "approval_failed"
                      else "升级时隔离的旧待办，不会自动执行")
        stamp = (entry.get("failed_at") or item.get("queued")
                 or item.get("detected") or entry.get("queued") or 0)
        try:
            stamp = float(stamp)
        except (TypeError, ValueError):
            stamp = 0
        when = (time.strftime("%m-%d %H:%M", time.localtime(stamp))
                if stamp else "")
        return {
            "id": entry.get("id"), "name": name, "reason": reason,
            "warning": warning, "when": when, "failed_at": stamp,
            "size": self._approval_item_size(item),
            "can_requeue": item.get("kind") in ("adult", "record"),
        }

    def _review_view(self):
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            entries = copy.deepcopy(
                self._state.get("legacy_pending_review", []))
        else:
            with lock:
                entries = copy.deepcopy(
                    self._state.get("legacy_pending_review", []))
        view = [self._review_item_view(e) for e in entries
                if isinstance(e, dict)]
        return {"items": view, "count": len(view)}

    def api_review(self):
        return {"success": True, "message": "", "data": self._review_view()}

    @staticmethod
    def _review_id_from(review_id, payload):
        if review_id:
            return str(review_id).strip()
        if isinstance(payload, dict):
            return str(payload.get("review_id") or "").strip()
        return ""

    @_serialized_state
    def _review_requeue(self, review_id):
        """复核条目重新排队进待删清单：走既有批准流程，执行时
        安全终核照常把关，不绕过。"""
        entries = self._state.get("legacy_pending_review", [])
        entry = next((e for e in entries
                      if isinstance(e, dict)
                      and str(e.get("id")) == review_id), None)
        if entry is None:
            return False, "这条复核记录已经不在了，请刷新插件页。"
        item = entry.get("item")
        if not isinstance(item, dict) \
                or item.get("kind") not in ("adult", "record"):
            return False, "这条旧待办不能重新排队，只能清除记录。"
        pending = self._state.get("pending_approval", [])
        duplicate = any(
            p.get("kind") == item.get("kind")
            and item.get("key") and p.get("key") == item.get("key")
            for p in pending if isinstance(p, dict))
        snapshot_review = copy.deepcopy(entries)
        snapshot_pending = copy.deepcopy(pending)
        self._state["legacy_pending_review"] = [
            e for e in entries if e is not entry]
        if duplicate:
            if not self._save_state():
                self._state["legacy_pending_review"] = snapshot_review
                return False, "状态保存失败，请稍后重试。"
            return True, "这项已经在待删清单里了，复核记录已清掉。"
        queued = copy.deepcopy(item)
        queued.pop("approved_digest", None)
        queued.pop("approved_at", None)
        queued["id"] = uuid.uuid4().hex
        queued["reconfirmation"] = uuid.uuid4().hex
        self._queue_approval(queued)
        self._audit("review_requeued",
                    queued.get("twin") or queued.get("name"),
                    "人工复核后重新排队待删")
        self._record_event(
            "review", "复核重新排队",
            f"《{self._review_item_view(entry)['name']}》"
            " · 已回到待删清单，等你批准")
        if not self._save_state():
            self._state["legacy_pending_review"] = snapshot_review
            self._state["pending_approval"] = snapshot_pending
            return False, "状态保存失败，请稍后重试。"
        name = self._review_item_view(entry)["name"]
        return True, f"《{name}》已重新排队，到待删清单里批准删除。"

    def api_review_requeue(self, review_id: str = "",
                           payload: dict = None):
        rid = self._review_id_from(review_id, payload)
        if not rid:
            return {"success": False,
                    "message": "缺少复核记录标识，请刷新插件页后重试。", "data": None}
        ok, message = self._review_requeue(rid)
        return {"success": ok, "message": message, "data": None}

    @_serialized_state
    def _review_clear(self, review_id):
        """清除复核记录：只删记录不删文件。两步确认——第一次
        点只提示，120 秒内再点一次才真清。成人条目清掉后
        30 天内不再进待删清单，与取消待删同一口径。"""
        entries = self._state.get("legacy_pending_review", [])
        entry = next((e for e in entries
                      if isinstance(e, dict)
                      and str(e.get("id")) == review_id), None)
        if entry is None:
            return False, "这条复核记录已经不在了，请刷新插件页。"
        armed = getattr(self, "_review_clear_armed", None)
        if armed is None:
            armed = self._review_clear_armed = {}
        now = time.time()
        if now - float(armed.get(review_id, 0) or 0) > 120:
            armed[review_id] = now
            name = self._review_item_view(entry)["name"]
            return False, (f"再点一次「清除记录」确认清掉《{name}》的"
                           "复核记录。只删记录，不删文件；"
                           "清掉后 30 天内不会再进待删清单。")
        armed.pop(review_id, None)
        snapshot_review = copy.deepcopy(entries)
        rejected_existed = "adult_rejected" in self._state
        snapshot_rejected = copy.deepcopy(
            self._state.get("adult_rejected", {}))
        self._state["legacy_pending_review"] = [
            e for e in entries if e is not entry]
        item = entry.get("item") if isinstance(entry.get("item"), dict) else {}
        if item.get("kind") == "adult" and item.get("key"):
            self._state.setdefault("adult_rejected", {})[item["key"]] = now
        self._audit("review_cleared",
                    item.get("twin") or item.get("name"),
                    "用户清除人工复核记录，不删文件")
        self._record_event(
            "review", "复核记录已清",
            f"《{self._review_item_view(entry)['name']}》"
            " · 只清记录，文件没有动")
        if not self._save_state():
            self._state["legacy_pending_review"] = snapshot_review
            if rejected_existed:
                self._state["adult_rejected"] = snapshot_rejected
            else:
                self._state.pop("adult_rejected", None)
            return False, "状态保存失败，请稍后重试。"
        name = self._review_item_view(entry)["name"]
        return True, f"《{name}》的复核记录已清掉，文件没有动。"

    def api_review_clear(self, review_id: str = "",
                         payload: dict = None):
        rid = self._review_id_from(review_id, payload)
        if not rid:
            return {"success": False,
                    "message": "缺少复核记录标识，请刷新插件页后重试。", "data": None}
        ok, message = self._review_clear(rid)
        return {"success": ok, "message": message, "data": None}

    def api_audit(self):
        return {"success": True, "message": "",
                "data": self._state.get("audit", [])[-100:]}
