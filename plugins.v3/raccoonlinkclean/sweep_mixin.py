# -*- coding: utf-8 -*-
"""文件实况核验与死种清道夫（v0.9.69 自 __init__.py 拆出，
v0.9.123 自 transfer_mixin 改名：转种 qB -> TR 已于 v0.9.99
整块下线，本模块现为文件核验 + 死种清扫 + 下载器网关）。

删除联动与清道夫共用同一套纪律：下载器报告的进度/状态只是
缓存值，文件被移走仍可能报 100%（TR 的僵尸记录就是如此）；
任何结论都必须按当前文件清单逐个核对磁盘实况，核对不清一律
按「未知」保留。清道夫在清除疑似死种记录前先触发完整性校验，
校验完好则豁免。
"""
import os
import re
import time
import uuid

from .common import _serialized_state, logger
from .downloaders import (DownloaderGateway,
                          query_torrents as _dl_query_torrents,
                          tget as _dl_tget, thash as _dl_thash)
from .safety import SafetyError


class SweepMixin:

    @staticmethod
    def _relative_file_name(name):
        # 冒号只拦行首的 Windows 盘符（C:...）：文件名中部的冒号在
        # POSIX 上完全合法（Mission: Impossible 等常见种子名），
        # 一刀切会把整种校验误杀为 unknown（审查 P1-2）。
        if not isinstance(name, str) or not name or "\\" in name \
                or re.match(r"^[A-Za-z]:", name):
            raise SafetyError("文件名不是安全的相对路径")
        parts = name.split("/")
        if any(part in ("", ".", "..") or any(ord(c) < 32 or ord(c) == 127 for c in part)
               for part in parts):
            raise SafetyError("文件名包含绝对路径、空组件或路径跳转")
        return name

    @staticmethod
    def _validate_file_entries(files):
        out, seen = [], set()
        for name, length in files:
            name = SweepMixin._relative_file_name(name)
            key = os.path.normcase(name)
            if key in seen:
                raise SafetyError("文件映射包含重复路径")
            seen.add(key)
            if length is not None:
                if isinstance(length, bool) or int(length) != float(length) or int(length) < 0:
                    raise SafetyError("文件大小无效")
                length = int(length)
            out.append((name, length))
        if not out:
            raise SafetyError("没有可核验的全量文件映射")
        return out

    def _fetch_file_list(self, kind, inst, thash):
        """按下载器类型取当前文件清单（主-13 显式分发）。

        MP 3.2.9 实测：_downloaders() 给的是原始 server 对象，
        qBittorrent 与 Transmission 的 server 都是 get_files(tid)
        单参数签名。接口缺失即点名类型报错，不再多签名轮试——
        签名对不上是集成断裂，应该进日志而不是被吞掉换下一个。
        """
        method = getattr(inst, "get_files", None)
        if not callable(method):
            raise SafetyError(
                f"{kind or '下载器'} 未提供 get_files 文件清单接口")
        return method(thash)

    def _current_file_map(self, inst, torrent, kind=None):
        """Read full CURRENT names, including unselected files, from the task or its API."""
        root = self._tget(torrent, "save_path", "download_dir", "downloadDir")
        raw = self._tget(torrent, "files")
        if callable(raw):
            raw = raw()
        if raw is None:
            raw = self._fetch_file_list(kind, inst, self._thash(torrent))
        if isinstance(raw, tuple) and len(raw) == 2 and raw[0] is not None \
                and not isinstance(raw[0], (str, bytes)) and hasattr(raw[0], "__iter__"):
            # 与 get_torrents 同一约定：第二个元素是错误标志，True/非空文本为失败
            if raw[1]:
                raise SafetyError("文件清单 API 返回错误")
            raw = raw[0]
        if isinstance(raw, dict):
            raw = list(raw.values())
        if raw is None or isinstance(raw, (str, bytes)):
            raise SafetyError("下载器没有提供当前全量文件映射")
        try:
            # 下载器 SDK 的列表类型不一定是 list 本体（如 qbittorrent-api 的
            # TorrentFilesList 继承 UserList），统一转成 list 再判空
            raw = list(raw)
        except TypeError:
            raise SafetyError("下载器没有提供当前全量文件映射")
        if not raw:
            raise SafetyError("下载器没有提供当前全量文件映射")
        files = self._validate_file_entries([
            (self._tget(item, "name", "path", "filename"),
             self._tget(item, "size", "length")) for item in raw])
        count = self._tget(torrent, "file_count", "fileCount", "files_count")
        if count is not None and int(count) != len(files):
            raise SafetyError("当前文件清单不完整")
        return root, files

    def _check_file_map(self, root, files, strict_size=True):
        import stat
        try:
            files = self._validate_file_entries(files)
            if not root or not os.path.isabs(str(root)):
                raise SafetyError("保存根目录无效")
            root = os.path.abspath(str(root))
            if os.path.normcase(os.path.realpath(root)) != os.path.normcase(root):
                raise SafetyError("保存根目录含符号链接或路径别名")
            root_stat = os.lstat(root)
            if not stat.S_ISDIR(root_stat.st_mode) or not os.access(root, os.R_OK | os.X_OK):
                raise SafetyError("保存根目录不存在或不可访问")
            with os.scandir(root) as entries:
                next(entries, None)  # A failed/missing mount is not proof of absent content.
            present, missing = 0, []
            for rel, length in files:
                if strict_size and length is None:
                    raise SafetyError("缺少文件大小")
                current = root
                parts = rel.split("/")
                for index, part in enumerate(parts):
                    current = os.path.join(current, part)
                    try:
                        st = os.lstat(current)
                    except FileNotFoundError:
                        missing.append(rel)
                        break
                    if stat.S_ISLNK(st.st_mode):
                        raise SafetyError("当前文件路径包含符号链接")
                    if index < len(parts) - 1:
                        if not stat.S_ISDIR(st.st_mode) or not os.access(current, os.R_OK | os.X_OK):
                            raise SafetyError("当前文件父目录不可访问")
                    elif not stat.S_ISREG(st.st_mode):
                        raise SafetyError("当前文件不是普通文件")
                    elif not strict_size or st.st_size == length:
                        present += 1
                    else:
                        missing.append(rel)
            after = os.lstat(root)
            if (after.st_dev, after.st_ino) != (root_stat.st_dev, root_stat.st_ino):
                raise SafetyError("核验期间保存根目录发生变化")
            return ("ok" if present == len(files) else "incomplete"), present, len(files), missing[:5]
        except Exception as e:
            logger.warning(f"浣熊 文件清单核验未完成: {e!r}")
            return "unknown", 0, 0, []

    def _check_file_map_both(self, root, files):
        """一次遍历同时产出两组计数（审计 发现3）：严格口径（普通
        文件且大小须符）与宽松口径（只数普通文件存在性）。此前
        _check_sweep_source 对同一颗种子先严格再宽松各走一遍全量
        清单——API 重拉 + 磁盘重走，且两遍来自不同瞬间，大小结论
        与存在结论可能自相矛盾。合并后判定依据取同一快照，反而
        更严。语义与 _check_file_map 逐项对齐：任一文件缺大小时
        严格口径按「缺少文件大小」判 unknown（宽松口径不受影响）；
        路径含符号链接、父目录不可达、根目录在核验期间被替换等
        结构性异常两组同时 unknown（fail-closed 不变）。"""
        import stat
        try:
            files = self._validate_file_entries(files)
            if not root or not os.path.isabs(str(root)):
                raise SafetyError("保存根目录无效")
            root = os.path.abspath(str(root))
            if os.path.normcase(os.path.realpath(root)) != os.path.normcase(root):
                raise SafetyError("保存根目录含符号链接或路径别名")
            root_stat = os.lstat(root)
            if not stat.S_ISDIR(root_stat.st_mode) or not os.access(root, os.R_OK | os.X_OK):
                raise SafetyError("保存根目录不存在或不可访问")
            with os.scandir(root) as entries:
                next(entries, None)  # A failed/missing mount is not proof of absent content.
            strict_present, loose_present = 0, 0
            strict_missing, loose_missing = [], []
            strict_broken = False
            for rel, length in files:
                if length is None:
                    strict_broken = True
                current = root
                exists = False
                size = None
                parts = rel.split("/")
                for index, part in enumerate(parts):
                    current = os.path.join(current, part)
                    try:
                        st = os.lstat(current)
                    except FileNotFoundError:
                        break
                    if stat.S_ISLNK(st.st_mode):
                        raise SafetyError("当前文件路径包含符号链接")
                    if index < len(parts) - 1:
                        if not stat.S_ISDIR(st.st_mode) or not os.access(current, os.R_OK | os.X_OK):
                            raise SafetyError("当前文件父目录不可访问")
                    elif not stat.S_ISREG(st.st_mode):
                        raise SafetyError("当前文件不是普通文件")
                    else:
                        exists = True
                        size = st.st_size
                if exists:
                    loose_present += 1
                    if length is not None and size == length:
                        strict_present += 1
                    else:
                        strict_missing.append(rel)
                else:
                    loose_missing.append(rel)
                    strict_missing.append(rel)
            after = os.lstat(root)
            if (after.st_dev, after.st_ino) != (root_stat.st_dev, root_stat.st_ino):
                raise SafetyError("核验期间保存根目录发生变化")
            total = len(files)
            if strict_broken:
                strict = ("unknown", 0, 0, [])
            else:
                strict = ("ok" if strict_present == total else "incomplete",
                          strict_present, total, strict_missing[:5])
            loose = ("ok" if loose_present == total else "incomplete",
                     loose_present, total, loose_missing[:5])
            return strict, loose
        except Exception as e:
            logger.warning(f"浣熊 文件清单核验未完成: {e!r}")
            return ("unknown", 0, 0, []), ("unknown", 0, 0, [])

    def _current_file_check_both(self, inst, torrent, kind=None):
        """_current_file_check 的双口径版：文件映射只拉一次，
        返回 (严格结果, 宽松结果)，形状同 _current_file_check。"""
        try:
            root, files = self._current_file_map(inst, torrent, kind=kind)
            return self._check_file_map_both(root, files)
        except Exception:
            return ("unknown", 0, 0, []), ("unknown", 0, 0, [])

    def _current_file_check(self, inst, torrent, strict_size=True, kind=None):
        """Return (ok/incomplete/unknown, present, total, missing[:5]) for current names.

        With strict_size=False, only regular-file existence is counted. Missing or
        inaccessible roots, unexposed mappings and ALL access/API errors are unknown.
        """
        try:
            root, files = self._current_file_map(inst, torrent, kind=kind)
            return self._check_file_map(root, files, strict_size=strict_size)
        except Exception:
            return "unknown", 0, 0, []

    @staticmethod
    def _verification_stamp(torrent):
        value = SweepMixin._tget(torrent, "verify_completed_at", "recheck_completed_at",
                             "last_verify_time", "lastVerifyTime", "last_recheck_time")
        try:
            value = value.timestamp() if hasattr(value, "timestamp") else float(value or 0)
            return value if 0 < value < float("inf") else 0
        except (TypeError, ValueError, OverflowError):
            return 0

    def _new_verify_intent(self, torrent):
        return {"ts": time.time(), "baseline": self._verification_stamp(torrent),
                "observed_checking": False, "phase": "intent"}

    def _verification_finished(self, verify, torrent):
        if not isinstance(verify, dict) or verify.get("phase") == "rejected":
            return False
        if self._is_checking(torrent):
            verify["observed_checking"] = True
            return False
        if self._tget(torrent, "status", "state") in (None, ""):
            return False
        # Stale 100% or merely being stopped is NEVER verification evidence.
        # Record which evidence path decided (review 主-6: the settle
        # fallback is a standing path on real platforms, so make its
        # use visible in the persisted verify intent for diagnosis).
        if verify.get("observed_checking"):
            verify["finished_by"] = "observed"
            return True
        stamp = self._verification_stamp(torrent)
        if (stamp > float(verify.get("baseline", 0))
                and stamp >= int(verify.get("ts", time.time()))):
            verify["finished_by"] = "stamp"
            return True
        # 真实平台上 TR/qB 的种子对象不提供校验完成时间戳，stamp 恒为 0，
        # 且小文件校验快于巡检间隔时也观察不到 checking 状态——两条证据
        # 路径都可能永远等不到。兜底：校验由我们发起且已被下载器受理
        # （phase=pending）、已过沉降时间、当前不在排队校验/校验中
        # （_is_checking 已在上方排除），视为校验已经结束。校验的结论
        # 不由这里下：调用方随后按当前文件映射逐个核对磁盘文件终核。
        if (verify.get("phase") == "pending"
                and time.time() - float(verify.get("ts", time.time())) >= 120):
            verify["finished_by"] = "settle"
            return True
        return False

    @staticmethod
    def _is_tr_verified(torrent):
        if SweepMixin._is_checking(torrent) or SweepMixin._progress100(torrent) != 100.0:
            return False
        status = SweepMixin._tget(torrent, "status", "state", default="")
        text = str(status).lower()
        error = SweepMixin._tget(torrent, "error_string", "errorString", "errmsg", default="")
        code = SweepMixin._tget(torrent, "error", default=0)
        if error or code not in (None, 0, "0", "") or not text:
            return False
        if status in (3, 4) or any(word in text for word in
                ("download", "error", "missing", "metadata", "check", "verif")) or text.endswith("dl"):
            return False
        remaining = SweepMixin._tget(torrent, "left_until_done", "leftUntilDone", "amount_left",
                                 "remaining_bytes", "remaining")
        if remaining is not None:
            try:
                return not isinstance(remaining, bool) and float(remaining) == 0
            except (TypeError, ValueError):
                return False
        return SweepMixin._tget(torrent, "is_finished", "isFinished", "is_complete", "complete") is True

    # ============================================================
    # 死种清道夫
    # ============================================================
    # ---- 下载器适配层已收口到 DownloaderGateway（评审 P2-1） ----
    # 本类只留同名转发：调用点与测试面不变，客户端对象的获取与
    # 调用分发只存在于 downloaders.py 一处。

    def _gateway(self):
        gateway = getattr(self, "_dl_gateway", None)
        if gateway is None:
            gateway = self._dl_gateway = DownloaderGateway(self)
        return gateway

    def _call_remove(self, inst, thash, kind=None) -> bool:
        """删一条种子记录（不删文件），按 kind（"qB"/"TR"）显式分发。"""
        return self._gateway().call_remove(inst, thash, kind=kind)

    def _call_start(self, inst, thash, kind=None) -> bool:
        """启动一条种子记录，按 kind（"qB"/"TR"）显式分发。"""
        return self._gateway().call_start(inst, thash, kind=kind)

    def _call_stop(self, inst, thash, kind=None) -> bool:
        """暂停一条种子记录，按 kind（"qB"/"TR"）显式分发。"""
        return self._gateway().call_stop(inst, thash, kind=kind)

    def _recheck(self, name, inst, hashes):
        """True=accepted, False=rejected/unavailable, None=unknown remote outcome."""
        return self._gateway().recheck(name, inst, hashes)

    @staticmethod
    def _is_checking(t) -> bool:
        if SweepMixin._tget(t, "check_pending") or SweepMixin._tget(t, "checking"):
            return True
        st = SweepMixin._tget(t, "status", "state", default="")
        return st in (1, 2) or any(word in str(st).lower() for word in ("check", "verifying"))

    def _register_sweep_verify(self, info, torrent):
        """登记校验意图（不落盘）：由调用方负责在发 recheck 之前
        把意图提交落盘（审计 发现6）。"""
        info["verify"] = self._new_verify_intent(torrent)

    def _issue_sweep_verify(self, name, inst, thash, info):
        """发 recheck 并把受理结果写进 intent 的 phase（不落盘）。"""
        result = self._recheck(name, inst, [thash])
        info["verify"]["phase"] = ("pending" if result is True else
                                      "rejected" if result is False else "unknown")

    def _request_sweep_verify(self, source, name, inst, thash, info, torrent):
        # 单条路径（_check_sweep_source 的存量条目补登记）保持
        # 原语义：意图先落盘、再发 recheck、phase 再落盘。
        self._register_sweep_verify(info, torrent)
        if not self._save_state():
            return False
        self._issue_sweep_verify(name, inst, thash, info)
        return self._save_state()

    def _check_sweep_source(self, source):
        if not self._side_effects_allowed():
            return
        key = "pending_verify_qb" if source == "qB" else "pending_verify"
        pending = self._state.setdefault(key, {})
        if not pending:
            return
        qn, qi, tn, ti = self._downloaders()
        name, inst = (qn, qi) if source == "qB" else (tn, ti)
        ok, torrents = self._query_torrents(inst)
        if not ok:
            return
        current = {self._thash(t): t for t in torrents}
        for thash, info in list(pending.items()):
            torrent = current.get(thash)
            if torrent is None:
                pending.pop(thash, None)
                continue
            if info.get("status") == "needs_review" and \
                    time.time() - float(info.get("review_ts", 0) or 0) < 86400:
                # 人工复核条目降频（第三方审查 重-4）：置 needs_review
                # 后 24 小时内不再全量重验；到期后自动再验一次。
                continue
            verify = info.get("verify")
            if not isinstance(verify, dict):
                # Legacy timestamps do not demonstrate that a recheck ever ran.
                if not self._request_sweep_verify(source, name, inst, thash, info, torrent):
                    return
                continue
            if not self._verification_finished(verify, torrent):
                if time.time() - float(verify.get("ts", time.time())) > 86400:
                    info["status"] = "needs_review"
                    info["review_ts"] = time.time()
                continue
            # 严格/宽松两组计数同出一遍遍历、同一快照（审计 发现3）：
            # 先用严格口径判「校验完成且映射完整」，再用宽松口径判
            # 「文件是否全不在」，两组结论来自同一时刻的磁盘实况。
            (strict_status, _sp, strict_total, _sm), \
                (status, present, total, _missing) = \
                self._current_file_check_both(inst, torrent, kind=source)
            if strict_status == "ok" and strict_total and self._is_tr_verified(torrent):
                self._state.setdefault("verified_ok", {})[f"{source}:{thash}"] = time.time()
                pending.pop(thash, None)
                self._audit("sweep_verified_ok", info.get("name"),
                            f"{source} 已观察到校验完成，当前全量映射完整")
                if not self._save_state():
                    return
                if source == "TR":
                    self._call_start(inst, thash, kind=source)
                continue
            if status == "unknown" or not total or present:
                info["status"] = "needs_review"
                info["review_ts"] = time.time()
                info["reason"] = "当前映射未知或仍有文件，保留记录"
                continue
            # Only completed verification AND all CURRENT names absent may queue removal.
            item = {"id": uuid.uuid4().hex, "kind": "record", "source": source,
                    "hash": thash, "name": info.get("name"),
                    "evidence": f"{source} 已完成校验，磁盘上对应的文件都不在了",
                    "reason": f"清死种：{source} 已完成校验，这颗种子的文件在磁盘上已全都不在了，只剩这条种子记录",
                    "scene": self.SCENE_DEAD_SEED}
            if self._auto_delete:
                if not self._remove_one_record(thash, info.get("name"), source=source):
                    info["status"] = "needs_review"
                    info["review_ts"] = time.time()
                    continue
            elif not any(p.get("kind") == "record" and p.get("source", "TR") == source
                         and p.get("hash") == thash for p in self._state.get("pending_approval", [])):
                self._queue_approval(item)
            pending.pop(thash, None)
        self._save_state()

    @_serialized_state
    def _check_pending_verify(self):
        self._check_sweep_source("TR")

    def _sweep_source(self, source):
        if not self._side_effects_allowed():
            return
        today = time.strftime("%Y-%m-%d")
        day_key = "last_sweep_qb" if source == "qB" else "last_sweep"
        if self._state.get(day_key) == today:
            return
        qn, qi, tn, ti = self._downloaders()
        name, inst = (qn, qi) if source == "qB" else (tn, ti)
        ok, torrents = self._query_torrents(inst)
        if not ok:
            return
        now = time.time()
        pending = self._state.setdefault("pending_verify_qb" if source == "qB" else "pending_verify", {})
        candidates = []
        for torrent in torrents:
            thash = self._thash(torrent)
            if not thash or thash in pending or self._is_checking(torrent):
                continue
            scoped = f"{source}:{thash}"
            if now - self._state.get("verified_ok", {}).get(scoped, 0) < 7 * 86400:
                continue
            if now - self._state.get("sweep_rejected", {}).get(scoped, 0) < 30 * 86400:
                continue
            error = str(self._tget(torrent, "error_string", "errorString", "errmsg", default="") or "").lower()
            state = str(self._tget(torrent, "state", "status", default="") or "").lower()
            if source == "TR":
                suspect = "no data found" in error or "数据不存在" in error or "missing" in error
            else:
                suspect = "error" in state or "missing" in state
                if not suspect and self._progress100(torrent) == 100:
                    # 发现14（feng 2026-12-01 拍板 7 天方案）：无状态
                    # 信号的存在性普查走 sweep_clean 7 天抑制——上次
                    # 普查确认文件在就落戳，戳内跳过普查本身。报错型
                    # 嫌疑在上一行已判、不经此戳，仍每天必查；戳只
                    # 决定「今天要不要普查它」，不进删除依据——真要
                    # 清除仍走 pending_verify 的校验 + 磁盘终核全套。
                    if now - self._state.get("sweep_clean", {}).get(scoped, 0) >= 7 * 86400:
                        status, present, total, _missing = self._current_file_check(inst, torrent, strict_size=False, kind=source)
                        suspect = status == "incomplete" and total > 0 and present == 0
                        if not suspect and present > 0:
                            self._state.setdefault("sweep_clean", {})[scoped] = now
            if suspect:
                candidates.append((thash, torrent))
        # Review 主-7: the day is marked only AFTER every candidate's
        # verify request has been issued. Marking first (the old
        # order) meant one failed request stranded the remaining
        # candidates for the whole day — the mark was already saved.
        # Candidates already issued are in `pending` and are skipped
        # by the `thash in pending` check on any same-day rescan.
        # 批量登记（审计 发现6）：先把本批全部候选的 verify intent
        # 一次性落盘，再统一发 recheck，phase 随轮末与 day_key 一起
        # 提交——N 条候选不再 2N 次全量提交。intent-before-recheck
        # 的崩溃安全语义在批次粒度上保留：意图落盘失败就不发任何
        # recheck、也不标当天已扫；phase 落盘前崩溃时 intent 在、
        # phase 缺失，_verification_finished 走不到 settle 兜底、
        # 最终落 needs_review 保留（fail-closed，不会误删）。
        for thash, torrent in candidates:
            info = {"ts": now, "name": self._tget(torrent, "name", "title", default="?"),
                    "source": source}
            pending[thash] = info
            self._register_sweep_verify(info, torrent)
        if candidates and not self._save_state():
            return
        for thash, torrent in candidates:
            self._issue_sweep_verify(name, inst, thash, pending[thash])
        self._state[day_key] = today
        if not self._save_state():
            return
        if candidates:
            self._record_event(
                "sweep", "清死种校验",
                f"登记 {len(candidates)} 条种子做完整性校验，结果不明确的一律保留")
            self._save_state()
            self._notify(f"浣熊 · 死种清道夫（{source}）",
                         f"已登记 {len(candidates)} 条种子做完整性校验；结果不明确的一律保留，"
                         "校验完成后会再按磁盘上的实际文件核对一遍，才决定清不清。")

    @_serialized_state
    def _sweep_dead(self):
        self._sweep_source("TR")

    # ============================================================
    # 死种清道夫（qB 侧，与 TR 同一套校验前置纪律）
    # ============================================================

    @_serialized_state
    def _sweep_dead_qb(self):
        self._sweep_source("qB")

    @_serialized_state
    def _check_pending_verify_qb(self):
        self._check_sweep_source("qB")

    @staticmethod
    def _query_torrents(instance):
        return _dl_query_torrents(instance)

    @staticmethod
    def _thash(t):
        """种子哈希：DownloaderTorrent 用 hash，TR 原生 Torrent 对象用 hashString"""
        return _dl_thash(t)

    @staticmethod
    def _progress100(t) -> float:
        """进度口径不一（0-1 或 0-100），统一成 0-100；TR 原生对象用 percent_done"""
        p = SweepMixin._tget(t, "progress", "percent_done", default=0) or 0
        try:
            p = float(p)
        except (TypeError, ValueError):
            return 0.0
        return p * 100 if p <= 1.5 else p

    @staticmethod
    def _tget(t, *names, default=None):
        return _dl_tget(t, *names, default=default)
