# -*- coding: utf-8 -*-
"""qBittorrent -> Transmission transfer, verification and the
dead-seed scavenger (split from __init__.py, v0.9.69 — pure code
motion).

A torrent moves only when qB reports it complete AND every file
verifies on disk; TR's own percentDone is never trusted (zombie
records report 100% with their files gone). The scavenger rechecks
before clearing any suspected dead record.
"""
import os
import re
import time
import uuid
from pathlib import Path
from typing import Optional

from app.db.oper.transferhistory import TransferHistoryOper

from .common import _serialized_state, logger
from .downloaders import (DownloaderGateway, filter_tracker_urls,
                          query_torrents as _dl_query_torrents,
                          tget as _dl_tget, thash as _dl_thash)
from .safety import SafetyError


class TransferMixin:
    def _organized_info(self, thash: str):
        try:
            rows = TransferHistoryOper().list_by_hash(thash) or []
        except Exception as e:
            logger.warning(f"浣熊 查整理记录异常 {thash[:8]}: {type(e).__name__} {e}")
            return None
        for row in rows:
            if str(getattr(row, "mode", "") or "") == "link":
                return {"src": getattr(row, "src", None), "title": getattr(row, "title", None)}
        if rows:
            logger.info(f"浣熊 整理记录无 link 模式 {thash[:8]}: "
                        f"{[(getattr(r, 'mode', None), getattr(r, 'status', None)) for r in rows[:3]]}")
        return None

    def _find_torrent_file(self, thash: str) -> Optional[str]:
        try:
            for fn in os.listdir(self._bt_backup):
                if fn.lower() == f"{thash}.torrent".lower():
                    return os.path.join(self._bt_backup, fn)
        except OSError:
            pass
        return None

    # ---------- 转种前数据完整性校验（v0.1.18） ----------
    # 教训（2026-11-24《仙逆》）：qB 的进度是缓存值、从不复检，文件被移走仍报 100%；
    # 转种前必须按种子清单逐个核对磁盘文件（存在且大小一致），不过关绝不往 TR 里加。
    @staticmethod
    def _bdecode(data: bytes, i: int = 0, depth: int = 0):
        # Depth and length guards (review P1-7): a crafted .torrent
        # can nest lists/dicts thousands of levels deep and blow
        # the recursion limit, or declare a negative string length
        # and slice the parser out of sync. Both fail as ValueError,
        # the same failure shape as the parser's other malformed
        # input (int()/index() errors), so callers see no new
        # exception type.
        if depth > 64:
            raise ValueError("bdecode nesting too deep")
        c = data[i:i + 1]
        if c == b"i":
            j = data.index(b"e", i)
            return int(data[i + 1:j]), j + 1
        if c == b"l":
            out, i = [], i + 1
            while data[i:i + 1] != b"e":
                v, i = TransferMixin._bdecode(data, i, depth + 1)
                out.append(v)
            return out, i + 1
        if c == b"d":
            out, i = {}, i + 1
            while data[i:i + 1] != b"e":
                k, i = TransferMixin._bdecode(data, i, depth + 1)
                v, i = TransferMixin._bdecode(data, i, depth + 1)
                out[k] = v
            return out, i + 1
        j = data.index(b":", i)
        n = int(data[i:j])
        if n < 0:
            raise ValueError("bdecode negative string length")
        return data[j + 1:j + 1 + n], j + 1 + n

    @staticmethod
    def _bencode(value):
        if isinstance(value, bool):
            raise TypeError("bencode does not accept bool")
        if isinstance(value, int):
            return b"i" + str(value).encode("ascii") + b"e"
        if isinstance(value, str):
            value = value.encode("utf-8")
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value)
            return str(len(value)).encode("ascii") + b":" + value
        if isinstance(value, (list, tuple)):
            return b"l" + b"".join(
                TransferMixin._bencode(item) for item in value) + b"e"
        if isinstance(value, dict):
            items = []
            for key in sorted(value, key=lambda k: k if isinstance(k, bytes)
                              else str(k).encode("utf-8")):
                kbytes = key if isinstance(key, bytes) else str(key).encode("utf-8")
                items.append(TransferMixin._bencode(kbytes))
                items.append(TransferMixin._bencode(value[key]))
            return b"d" + b"".join(items) + b"e"
        raise TypeError(f"bencode unsupported type {type(value).__name__}")

    # ---------- 转种补服务器地址（v0.9.98 根因修复） ----------
    # 实机查证（2026-12-01）：qB 5.x 的 BT_backup .torrent 顶层
    # 只有 comment/created by/creation date/info， announce 一个
    # 都没有（现存 35 颗颗颗如此，含站点工具制作的种子）；服务器
    # 地址只活在 qB 会话与同目录 .fastresume 里。照文件原样转种
    # 必然丢地址，TR 里的私有种子又不能走 DHT，于是永远 0 连接。
    @staticmethod
    def _torrent_file_trackers(content):
        """种子字节里自带的服务器地址（announce + announce-list
        摊平去重）；字节根本不像种子字典时返回 None（与「解析
        成功但一个地址都没有」的 [] 严格区分）。"""
        try:
            root, _end = TransferMixin._bdecode(content)
        except Exception:
            return None
        if not isinstance(root, dict):
            return None
        urls = []

        def _add(raw):
            if isinstance(raw, bytes) and raw:
                text = raw.decode("utf-8", "replace")
                if text not in urls:
                    urls.append(text)

        _add(root.get(b"announce"))
        tiers = root.get(b"announce-list")
        if isinstance(tiers, list):
            for tier in tiers:
                if isinstance(tier, list):
                    for raw in tier:
                        _add(raw)
                else:
                    _add(tier)
        return urls

    def _fastresume_trackers(self, thash):
        """同目录 <hash>.fastresume 里的服务器地址（第二来源）。

        qB 会话取不到地址时兜底：fastresume 与 .torrent 同在
        BT_backup 目录，trackers 字段是分层列表（层内为 URL
        列表），按层序摊平去重。文件缺失、解析失败、无该字段
        或全为空都视为无来源，返回 []。"""
        try:
            path = None
            for fn in os.listdir(self._bt_backup):
                if fn.lower() == f"{thash}.fastresume".lower():
                    path = os.path.join(self._bt_backup, fn)
                    break
            if not path:
                return []
            root, _end = TransferMixin._bdecode(Path(path).read_bytes())
        except Exception:
            return []
        if not isinstance(root, dict):
            return []
        tiers = root.get(b"trackers")
        urls = []

        def _add(raw):
            if isinstance(raw, bytes) and raw:
                text = raw.decode("utf-8", "replace")
                if text not in urls:
                    urls.append(text)

        if isinstance(tiers, list):
            for tier in tiers:
                if isinstance(tier, list):
                    for raw in tier:
                        _add(raw)
                else:
                    _add(tier)
        return filter_tracker_urls(urls)

    @staticmethod
    def _inject_trackers(content, urls):
        """把 announce/announce-list 注入种子字节顶层。

        逐条复制原有顶层条目的原始字节、新条目按 bencode 键序
        插入——info 字典的字节一字不动，种子哈希不变。原文件
        已带任一 announce 键、或字节不合规时原样返回。
        """
        if not urls:
            return content
        try:
            if not isinstance(content, (bytes, bytearray)) \
                    or not content.startswith(b"d"):
                return content
            content = bytes(content)
            entries = []
            i = 1
            while i < len(content) and content[i:i + 1] != b"e":
                start = i
                key, i = TransferMixin._bdecode(content, i)
                if not isinstance(key, bytes):
                    return content
                _value, i = TransferMixin._bdecode(content, i)
                entries.append((key, content[start:i]))
            if content[i:] != b"e":
                return content
        except Exception:
            return content
        keys = {key for key, _span in entries}
        if b"announce" in keys or b"announce-list" in keys:
            return content
        fresh = [
            (b"announce", TransferMixin._bencode(b"announce")
             + TransferMixin._bencode(urls[0])),
            (b"announce-list", TransferMixin._bencode(b"announce-list")
             + TransferMixin._bencode([[url] for url in urls])),
        ]
        merged = sorted(entries + fresh, key=lambda item: item[0])
        return b"d" + b"".join(span for _key, span in merged) + b"e"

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
            name = TransferMixin._relative_file_name(name)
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

    @staticmethod
    def _torrent_files(content: bytes):
        """Parse and validate original torrent names; never use them to prove deletion safety."""
        try:
            meta, end = TransferMixin._bdecode(content)
            if end != len(content):
                return None
            info = meta[b"info"]
            name = info[b"name"].decode("utf-8")
            TransferMixin._relative_file_name(name)
            if "/" in name:
                return None
            if b"files" in info:
                files = []
                for item in info[b"files"]:
                    parts = [part.decode("utf-8") for part in item[b"path"]]
                    if not parts or any("/" in part for part in parts):
                        return None
                    files.append((name + "/" + "/".join(parts), item[b"length"]))
            else:
                files = [(name, info[b"length"])]
            return TransferMixin._validate_file_entries(files)
        except Exception:
            return None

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

    def _transfer_precheck(self, inst, torrent, content):
        """TR adds original names, so a renamed/flattened qB layout cannot be handed off."""
        try:
            # 预检按定义只看 qB 一侧的当前布局。
            root, current = self._current_file_map(inst, torrent, kind="qB")
            original = self._torrent_files(content)
            if original is None or sorted(current) != sorted(original):
                logger.error(f"浣熊 转种预检清单不一致：当前 {current!r}，原始 {original!r}")
                return "unknown", 0, 0, ["qB 当前文件映射与 TR 原始布局不一致"]
            return self._check_file_map(root, current, strict_size=True)
        except Exception as e:
            logger.error(f"浣熊 转种预检失败: {e!r}")
            return "unknown", 0, 0, []

    def _block_transfer(self, thash, title, present, total, missing, reason):
        self._state["transfer_blocked"][thash] = {
            "ts": time.time(), "last_check": time.time(), "title": title,
            "present": present, "total": total, "missing": missing, "reason": reason}
        self._audit("transfer_blocked", title,
                    f"种子文件实况 {present}/{total} 完整，reason={reason}，hash={thash[:12]}")

    def _prepare_transfer_content(self, qb_name, qb_inst, thash, content,
                                  title=None):
        """转种加 TR 前的最后一道加工（主流程防线，v0.9.98）：
        种子文件自带服务器地址就原样用；不带时依次从 qB 会话、
        同目录 .fastresume 取回地址注入字节再转。三个来源全空
        则返回 None——调用方本轮不转这颗、留待下轮（学 IYUU
        的失败政策，feng 2026-12-01 拍板）：绝不让无地址的
        私有种子进 TR，进去就是 0 连接的死种。"""
        existing = self._torrent_file_trackers(content)
        if existing is None:
            return content
        if existing:
            return content
        urls = self._get_torrent_trackers(qb_name, qb_inst, thash)
        source = "qB 会话"
        if not urls:
            urls = self._fastresume_trackers(thash)
            source = "fastresume"
        if urls:
            injected = self._inject_trackers(content, urls)
            if injected != content and self._torrent_file_trackers(injected):
                logger.info(
                    f"浣熊 转种补服务器地址 {title or thash[:12]}："
                    f"种子文件无 announce，已从{source}补入 {len(urls)} 个")
                self._audit("transfer_tracker_injected", title or thash,
                            f"种子文件无 announce，从{source}补入 "
                            f"{len(urls)} 个服务器地址，hash={thash[:12]}")
                return injected
            logger.warning(
                f"浣熊 转种 {title or thash[:12]}：已从{source}取到 "
                f"{len(urls)} 个服务器地址但注入种子字节失败，"
                f"按无来源处理，hash={thash[:12]}")
        logger.warning(
            f"浣熊 转种 {title or thash[:12]}：种子文件无服务器地址，"
            f"qB 会话与 .fastresume 都取不到，本轮不转、留待下轮，"
            f"hash={thash[:12]}")
        self._audit("transfer_tracker_missing", title or thash,
                    f"种子文件无 announce，qB 会话与 .fastresume 均无"
                    f"可用服务器地址，本轮不转，hash={thash[:12]}")
        return None

    @_serialized_state
    def _scan_transfers(self):
        if not self._enabled or self._state_conflict or not self._task_current():
            return None
        _qn, qb_inst, _tn, tr_inst = self._downloaders()
        if qb_inst is None or tr_inst is None:
            return None
        qb_ok, qb_list = self._query_torrents(qb_inst)
        tr_ok, tr_list = self._query_torrents(tr_inst)
        if not qb_ok or not tr_ok:
            logger.error("浣熊 转种扫描无法确认下载器实况，暂停本轮")
            return None
        tr_hashes = {h for h in (self._thash(t) for t in tr_list) if h}
        if self._dry_run and getattr(self, "_dry_notified_transfers", None):
            self._dry_notified_transfers &= {
                h for h in (self._thash(t) for t in qb_list) if h}
        pendings = self._state["pending_transfers"]
        done = self._state["done_transfers"]
        blocked = self._state["transfer_blocked"]
        transfer_ops = self._state.setdefault("transfer_ops", {})
        changed = False
        skip = {"in_tr": 0, "pending": 0, "low_prog": 0, "no_file": 0,
                "blocked": 0, "no_tracker": 0}
        started = blocked_now = 0
        started_titles = []
        for torrent in qb_list:
            thash = self._tget(torrent, "hash")
            if not thash:
                continue
            existing_op = transfer_ops.get(thash)
            if existing_op or thash in pendings:
                skip["pending"] += 1
                continue
            if thash in blocked:
                skip["blocked"] += 1
                continue
            if thash in tr_hashes:
                skip["in_tr"] += 1
                continue
            progress = self._progress100(torrent)
            via_disk = False
            if progress < 99.9:
                state = str(self._tget(torrent, "state") or "").lower()
                if "paus" in state or "stop" in state:
                    via_disk = True
                else:
                    skip["low_prog"] += 1
                    continue
            save_path = self._tget(torrent, "save_path", "download_dir")
            tfile = self._find_torrent_file(thash)
            if not save_path or not tfile:
                skip["no_file"] += 1
                continue
            title = self._organized_info(thash) or {}
            title = title.get("title") or self._tget(torrent, "name", "title", default="?")
            if self._dry_run:
                # 试运行通知按种子去重（第三方审查 般-1）：now 模式
                # 每 2 分钟一轮扫描，同一批种子只通知一次；种子从
                # qB 消失后自动移出已通知集，再次出现会重新通知。
                notified = getattr(self, "_dry_notified_transfers", None)
                if notified is None:
                    notified = self._dry_notified_transfers = set()
                if thash not in notified:
                    notified.add(thash)
                    self._notify("浣熊 · 转种（试运行）",
                                 f"本应把《{title}》从 qB 转种到 TR（路径 {save_path}）；现在是试运行，没有真的转。")
                started += 1
                continue
            try:
                content = Path(tfile).read_bytes()
                status, present, total, missing = self._transfer_precheck(qb_inst, torrent, content)
                if status != "ok" or total <= 0:
                    if status == "incomplete" and via_disk:
                        skip["low_prog"] += 1
                        continue
                    self._block_transfer(thash, title, present, total, missing,
                                         "precheck" if status == "incomplete" else "unknown_manifest")
                    changed = True
                    blocked_now += 1
                    self._audit("transfer_blocked", title,
                                f"预检状态 {status} {present}/{total}；阻断转种")
                    continue
                if not self._side_effects_allowed():
                    continue
                content = self._prepare_transfer_content(
                    _qn, qb_inst, thash, content, title)
                if content is None:
                    # 三个来源都没有服务器地址：本轮不转，不建
                    # 待定账、不计已转，留在 qB 下轮扫描重试。
                    skip["no_tracker"] += 1
                    continue
                intent = {"phase": "tr_add_intent", "ts": time.time(),
                          "title": title, "save_path": save_path,
                          "torrent_file": tfile, "manifest_ok": True,
                          "add_attempts": 1, "add_requested_at": time.time(),
                          "retry_at": time.time() + 300, "add_absent_reads": 0}
                if not self._side_effects_allowed():
                    continue
                transfer_ops[thash] = intent
                pendings[thash] = intent
                changed = True
                if not self._save_state():
                    transfer_ops.pop(thash, None)
                    pendings.pop(thash, None)
                    continue
                add_result = self._tr_add(tr_inst, content, save_path)
                # Re-query TR before committing the add phase. An exception may
                # mean the remote call succeeded; actual state, not exception text, wins.
                tr_after_ok, tr_after = self._query_torrents(tr_inst)
                if not tr_after_ok:
                    intent["phase"] = "tr_add_unknown"
                    intent["last_error"] = "添加结果待实况对账"
                    self._save_state()
                    continue
                if thash not in {self._thash(t) for t in tr_after}:
                    intent["phase"] = "tr_add_unknown"
                    intent["last_error"] = "TR 中尚未发现该 hash；等待有界实况对账"
                    self._save_state()
                    continue
                intent["phase"] = "tr_checking"
                intent["tr_add_result"] = str(add_result)[:120]
                intent["ts"] = time.time()
                self._audit("transfer_started", title,
                            f"预检全部文件完整 {present}/{total}；TR 已实况确认，hash={thash[:12]}")
                self._save_state()
                started += 1
                started_titles.append(title)
            except Exception as e:
                logger.warning(f"浣熊 转种结果待对账 {title}: {type(e).__name__}")
                intent = transfer_ops.get(thash)
                if intent:
                    intent["phase"] = "tr_add_unknown"
                    intent["last_error"] = type(e).__name__
                self._save_state()
        for title in started_titles[:3]:
            self._notify("浣熊 · 转种开始", f"《{title}》已确认在 TR 里存在，等 TR 完整校验通过后，再移除 qB 里的记录。")
        if len(started_titles) > 3:
            self._notify("浣熊 · 转种开始", f"本轮已开始把 {len(started_titles)} 个种子从 qB 转到 TR，都在等 TR 校验和 qB 复核。")
        self._state["transfer_last_scan"] = time.time()
        self._save_state()
        return {"started": started, "blocked_now": blocked_now,
                "skip": skip, "qb": len(qb_list)}

    @staticmethod
    def _verification_stamp(torrent):
        value = TransferMixin._tget(torrent, "verify_completed_at", "recheck_completed_at",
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

    def _retry_transfer_add(self, thash, op, qb_inst, qb_torrent, tr_inst):
        """Bound ambiguous adds by settling time, separated absence reads and attempts."""
        now = time.time()
        if "add_attempts" not in op:
            op.update(add_attempts=1, add_requested_at=now, retry_at=now + 300,
                      add_absent_reads=0, phase="tr_add_unknown")
        if now - float(op.get("add_last_absent_at", 0)) >= 60:
            op["add_absent_reads"] = int(op.get("add_absent_reads", 0)) + 1
            op["add_last_absent_at"] = now
        if now < float(op.get("retry_at", now + 300)) or op.get("add_absent_reads", 0) < 2:
            return
        if int(op.get("add_attempts", 0)) >= 3:
            op["phase"] = "needs_review"
            op["last_error"] = "TR 添加在有界等待/重试后仍未确认"
            return
        if qb_torrent is None:
            op["phase"] = "needs_review"
            return
        tfile = op.get("torrent_file") or self._find_torrent_file(thash)
        if not tfile:
            return
        try:
            content = Path(tfile).read_bytes()
            status, _present, total, _missing = self._transfer_precheck(qb_inst, qb_torrent, content)
        except Exception:
            return
        if status != "ok" or not total or not self._side_effects_allowed():
            return
        attempts_before = int(op.get("add_attempts", 0))
        op.update(phase="tr_add_intent", ts=now, add_requested_at=now,
                  add_attempts=attempts_before + 1, add_absent_reads=0,
                  retry_at=now + 300 * int(op.get("add_attempts", 1)),
                  save_path=self._tget(qb_torrent, "save_path", "download_dir"))
        if not self._save_state():
            return
        content = self._prepare_transfer_content(
            None, qb_inst, thash, content, op.get("title"))
        if content is None:
            # 三个来源都没有服务器地址：保持待定，不消耗加种
            # 重试次数、不转 needs_review，留待后续轮次再试。
            op["phase"] = "tr_add_unknown"
            op["add_attempts"] = attempts_before
            op["retry_at"] = now + 300
            op["last_error"] = "无可用服务器地址，本轮未重试加种"
            self._save_state()
            return
        try:
            self._tr_add(tr_inst, content, op["save_path"])
        except Exception as exc:
            op["last_error"] = type(exc).__name__
        op["phase"] = "tr_add_unknown"
        self._save_state()

    @_serialized_state
    def _check_pending_transfers(self):
        if not self._side_effects_allowed():
            return
        ops = self._state.setdefault("transfer_ops", {})
        pendings = self._state["pending_transfers"]
        for thash, legacy in list(pendings.items()):
            if thash not in ops:
                ops[thash] = {**legacy, "phase": "tr_checking", "legacy": True}
        if not ops:
            return
        _qn, qb_inst, tr_name, tr_inst = self._downloaders()
        qb_ok, qb_list = self._query_torrents(qb_inst)
        tr_ok, tr_list = self._query_torrents(tr_inst)
        if not qb_ok or not tr_ok:
            return
        qb_map = {self._thash(t): t for t in qb_list if self._thash(t)}
        tr_map = {self._thash(t): t for t in tr_list if self._thash(t)}
        for thash, op in list(ops.items()):
            if not isinstance(op, dict) or op.get("phase") == "needs_review":
                continue
            pendings[thash] = op
            phase = op.get("phase")
            tr_torrent, qb_torrent = tr_map.get(thash), qb_map.get(thash)
            if tr_torrent is None:
                if phase in ("tr_add_intent", "tr_add_unknown", "tr_add_retry", "reconcile"):
                    self._retry_transfer_add(thash, op, qb_inst, qb_torrent, tr_inst)
                continue
            if phase in ("tr_add_intent", "tr_add_unknown", "tr_add_retry", "reconcile"):
                op["phase"] = "tr_checking"
            verify = op.get("verify")
            if not isinstance(verify, dict):
                op["verify"] = self._new_verify_intent(tr_torrent)
                op["phase"] = "tr_verify_intent"
                if not self._save_state():
                    return
                result = self._recheck(tr_name, tr_inst, [thash])
                op["verify"]["phase"] = ("pending" if result is True else
                                           "rejected" if result is False else "unknown")
                self._save_state()
                continue
            if not self._verification_finished(verify, tr_torrent):
                if time.time() - float(verify.get("ts", time.time())) > 86400:
                    op["phase"] = "needs_review"
                continue
            if not self._is_tr_verified(tr_torrent):
                continue
            status, _present, total, _missing = self._current_file_check(tr_inst, tr_torrent, kind="TR")
            if status != "ok" or not total:
                continue
            op["phase"] = "qb_remove_intent"
            if not self._save_state():
                return
            if qb_torrent is not None:
                if not self._call_remove(qb_inst, thash, kind="qB"):
                    continue
                qb_after_ok, qb_after = self._query_torrents(qb_inst)
                if not qb_after_ok or thash in {self._thash(t) for t in qb_after}:
                    continue
            self._state.setdefault("inflight_actions", {}).pop(f"transfer_remove:{thash}", None)
            ops.pop(thash, None)
            pendings.pop(thash, None)
            self._state["done_transfers"][thash] = {
                "ts": time.time(), "title": op.get("title"), "verified": True,
                "qb_absent_confirmed": True}
            self._audit("transfer_done", op.get("title"),
                        f"TR 校验完成且全量完整；qB 已实况消失，hash={thash[:12]}")
        self._save_state()

    @staticmethod
    def _is_tr_verified(torrent):
        if TransferMixin._is_checking(torrent) or TransferMixin._progress100(torrent) != 100.0:
            return False
        status = TransferMixin._tget(torrent, "status", "state", default="")
        text = str(status).lower()
        error = TransferMixin._tget(torrent, "error_string", "errorString", "errmsg", default="")
        code = TransferMixin._tget(torrent, "error", default=0)
        if error or code not in (None, 0, "0", "") or not text:
            return False
        if status in (3, 4) or any(word in text for word in
                ("download", "error", "missing", "metadata", "check", "verif")) or text.endswith("dl"):
            return False
        remaining = TransferMixin._tget(torrent, "left_until_done", "leftUntilDone", "amount_left",
                                 "remaining_bytes", "remaining")
        if remaining is not None:
            try:
                return not isinstance(remaining, bool) and float(remaining) == 0
            except (TypeError, ValueError):
                return False
        return TransferMixin._tget(torrent, "is_finished", "isFinished", "is_complete", "complete") is True

    @_serialized_state
    def _recheck_blocked_transfers(self):
        """Release repaired layouts, never overwriting an existing operation/unknown intent."""
        blocked = self._state.get("transfer_blocked", {})
        if not blocked or not self._side_effects_allowed():
            return
        _qn, qb_inst, _tn, tr_inst = self._downloaders()
        qb_ok, qb_list = self._query_torrents(qb_inst)
        tr_ok, tr_list = self._query_torrents(tr_inst)
        if not qb_ok or not tr_ok:
            return
        ops = self._state.setdefault("transfer_ops", {})
        pendings = self._state["pending_transfers"]
        qb_map = {self._thash(t): t for t in qb_list}
        tr_hashes = {self._thash(t) for t in tr_list}
        changed = False
        for thash, info in list(blocked.items()):
            if thash in ops or thash in pendings:
                continue
            if time.time() - float(info.get("last_check", 0)) < 86400:
                continue
            info["last_check"] = time.time()
            changed = True
            torrent = qb_map.get(thash)
            if torrent is None:
                blocked.pop(thash, None)
                continue
            tfile = self._find_torrent_file(thash)
            if not tfile:
                continue
            try:
                status, _present, total, _missing = self._transfer_precheck(
                    qb_inst, torrent, Path(tfile).read_bytes())
            except Exception:
                continue
            if status != "ok" or not total:
                continue
            op = {"phase": "reconcile" if thash in tr_hashes else "tr_add_retry",
                  "ts": time.time(), "title": info.get("title"),
                  "save_path": self._tget(torrent, "save_path", "download_dir"),
                  "torrent_file": tfile, "add_attempts": 0, "add_absent_reads": 0,
                  "retry_at": time.time() + 300}
            ops[thash] = pendings[thash] = op
            blocked.pop(thash, None)
        if changed:
            self._save_state()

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

    def _tr_add(self, inst, content: bytes, save_path: str):
        return self._add_torrent_checked(inst, content, save_path)

    def _add_torrent_checked(self, inst, content: bytes, save_path: str):
        return self._gateway().add_torrent_checked(inst, content, save_path)

    def _get_torrent_trackers(self, name, inst, thash):
        """qB/TR 会话里某个种子的真实服务器地址；接口不可用
        或失败返回 None（未知），会话明确回答但无真实地址时
        返回空列表。"""
        return self._gateway().get_torrent_trackers(name, inst, thash)

    def _downloader_server(self, name, inst):
        return self._gateway().downloader_server(name, inst)

    def _recheck(self, name, inst, hashes):
        """True=accepted, False=rejected/unavailable, None=unknown remote outcome."""
        return self._gateway().recheck(name, inst, hashes)

    @staticmethod
    def _is_checking(t) -> bool:
        if TransferMixin._tget(t, "check_pending") or TransferMixin._tget(t, "checking"):
            return True
        st = TransferMixin._tget(t, "status", "state", default="")
        return st in (1, 2) or any(word in str(st).lower() for word in ("check", "verifying"))

    def _request_sweep_verify(self, source, name, inst, thash, info, torrent):
        info["verify"] = self._new_verify_intent(torrent)
        if not self._save_state():
            return False
        result = self._recheck(name, inst, [thash])
        info["verify"]["phase"] = ("pending" if result is True else
                                      "rejected" if result is False else "unknown")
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
                # 后 24 小时内不再全量重验，与转种侧 needs_review 的
                # 收口语义对齐；到期后自动再验一次。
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
            status, present, total, _missing = self._current_file_check(inst, torrent, kind=source)
            if status == "ok" and total and self._is_tr_verified(torrent):
                self._state.setdefault("verified_ok", {})[f"{source}:{thash}"] = time.time()
                pending.pop(thash, None)
                self._audit("sweep_verified_ok", info.get("name"),
                            f"{source} 已观察到校验完成，当前全量映射完整")
                if not self._save_state():
                    return
                if source == "TR":
                    self._call_start(inst, thash, kind=source)
                continue
            status, present, total, _missing = self._current_file_check(
                inst, torrent, strict_size=False, kind=source)
            if status == "unknown" or not total or present:
                info["status"] = "needs_review"
                info["review_ts"] = time.time()
                info["reason"] = "当前映射未知或仍有文件，保留记录"
                continue
            # Only completed verification AND all CURRENT names absent may queue removal.
            item = {"id": uuid.uuid4().hex, "kind": "record", "source": source,
                    "hash": thash, "name": info.get("name"),
                    "evidence": f"{source} 已完成校验，磁盘上对应的文件都不在了"}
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
                    status, present, total, _missing = self._current_file_check(inst, torrent, strict_size=False, kind=source)
                    suspect = status == "incomplete" and total > 0 and present == 0
            if suspect:
                candidates.append((thash, torrent))
        # Review 主-7: the day is marked only AFTER every candidate's
        # verify request has been issued. Marking first (the old
        # order) meant one failed request stranded the remaining
        # candidates for the whole day — the mark was already saved.
        # Candidates already issued are in `pending` and are skipped
        # by the `thash in pending` check on any same-day rescan.
        for thash, torrent in candidates:
            info = {"ts": now, "name": self._tget(torrent, "name", "title", default="?"),
                    "source": source}
            pending[thash] = info
            if not self._request_sweep_verify(source, name, inst, thash, info, torrent):
                return
        self._state[day_key] = today
        if not self._save_state():
            return
        if candidates:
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
    def _fmt_skip(skip) -> str:
        """跳过计数的人话版：只列非零项，全零显示「无」。"""
        labels = {"in_tr": "已在 TR", "pending": "正在转种", "low_prog": "还没下完",
                  "no_file": "找不到种子文件", "blocked": "文件不全拦下"}
        parts = [f"{labels.get(k, k)} {v} 个" for k, v in skip.items() if v]
        return "、".join(parts) if parts else "无"

    @staticmethod
    def _fmt_titles(titles, limit=5) -> str:
        """标题列表的人话版：同名合并计数（《成年人》×2），保序，最多列 limit 个。"""
        counts, order = {}, []
        for t in titles:
            if t not in counts:
                counts[t] = 0
                order.append(t)
            counts[t] += 1
        parts = [f"《{t}》" + (f"×{counts[t]}" if counts[t] > 1 else "")
                 for t in order[:limit]]
        return "、".join(parts)

    def _transfer_due(self) -> bool:
        """转种扫描的周期闸门：now=每轮都扫；daily=每天第一轮扫一次；
        weekly=每周一扫一次。已开始的转种监控不受闸门影响（在 tick 里独立跑）。"""
        if self._transfer_mode == "now":
            return True
        today = time.strftime("%Y-%m-%d")
        if self._state.get("last_transfer_day") == today:
            return False
        if self._transfer_mode == "daily":
            return True
        return time.localtime().tm_wday == 0  # weekly: 周一

    def _transfer_job_entry(self):
        """Run a manual scan without bypassing dry-run or task-generation guards."""
        try:
            logger.info("浣熊 立即转种一次：开始执行")
            if not self._side_effects_allowed():
                res = None
            else:
                res = self._scan_transfers()
            if res is None:
                self._notify("浣熊 · 立即转种结果",
                             "没有执行转种：插件现在是试运行或只读保护状态，或者读不到 qB、TR 的当前状态。")
            elif not res["started"]:
                detail = self._fmt_skip(res["skip"])
                if res.get("blocked_now"):
                    detail += f"；这次新拦下 {res['blocked_now']} 个（文件不全或清单未知）"
                self._notify("浣熊 · 立即转种结果",
                             f"手动转种已执行：qB 里共 {res['qb']} 个种子，"
                             f"这次没有符合条件的新种子。跳过原因：{detail}。")
        finally:
            if self._transfer_run_once:
                self._transfer_run_once = False
                try:
                    cfg = self.get_config() or {}
                    cfg["transfer_run_once"] = False
                    self.update_config(cfg)
                except Exception as e:
                    logger.error(f"浣熊 复位 transfer_run_once 失败: {e}")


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
        p = TransferMixin._tget(t, "progress", "percent_done", default=0) or 0
        try:
            p = float(p)
        except (TypeError, ValueError):
            return 0.0
        return p * 100 if p <= 1.5 else p

    @staticmethod
    def _tget(t, *names, default=None):
        return _dl_tget(t, *names, default=default)

