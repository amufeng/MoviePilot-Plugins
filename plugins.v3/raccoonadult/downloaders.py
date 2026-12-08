# -*- coding: utf-8 -*-
"""Downloader record access for the adult cleanup path.

Everything that talks to the qBittorrent / Transmission client
objects lives here: acquiring the instances from MoviePilot's
DownloaderHelper, reading torrent lists, fetching a torrent's
current file mapping, and removing a torrent RECORD (never the
files). The scavenger's start/stop/recheck dispatches went away
with that feature (2026-12 cut) — what remains is exactly what
adult entry cleanup needs.

The write gate is NOT owned here: every mutating call still asks
the plugin (owner._side_effects_allowed()) first.
"""
import os
import re

from .common import logger
from .safety import SafetyError


def tget(t, *names, default=None):
    for n in names:
        try:
            v = t.get(n) if isinstance(t, dict) else getattr(t, n, None)
        except Exception:
            # transmission-rpc 的 Torrent.__getattr__ 对缺失字段抛
            # KeyError 而非 AttributeError，getattr 的默认值兜不住，
            # 必须把任意异常都按「字段不存在」处理
            v = None
        if v is not None:
            return v
    return default


def thash(t):
    """种子哈希：DownloaderTorrent 用 hash，TR 原生 Torrent 对象用 hashString"""
    return tget(t, "hash", "hashString", "hash_string", "info_hash")


def query_torrents(instance):
    if instance is None:
        return False, []
    try:
        result = instance.get_torrents()
        if isinstance(result, tuple):
            # MP 下载器约定：get_torrents 返回 (列表, 错误标志)，
            # False/None/"" 表示成功，True 或非空错误文本表示失败
            if not result or (len(result) > 1 and result[1]):
                logger.error("浣熊 下载器返回错误标志，种子列表不可用")
                return False, []
            result = result[0]
        if result is None or isinstance(result, (str, bytes, dict, bool)):
            return False, []
        torrents = list(result)
        if any(not isinstance(thash(t), str) or not thash(t) for t in torrents):
            return False, []
        return True, torrents
    except Exception as e:
        logger.error(f"浣熊 读取种子列表失败: {e}")
        return False, []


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


def _validate_file_entries(files):
    out, seen = [], set()
    for name, length in files:
        name = _relative_file_name(name)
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


class DownloaderGateway:
    """qB/TR client acquisition and record removal for one plugin
    instance. Stateless apart from the owner reference: the client
    objects themselves are re-acquired per call (shared instances
    are never mutated)."""

    def __init__(self, owner):
        self._owner = owner

    def downloaders(self):
        """Return services without mutating shared downloader instances."""
        from app.sdk.services import DownloaderHelper
        qb_name = tr_name = None
        qb_inst = tr_inst = None
        try:
            helper = DownloaderHelper()
            for name, cfg in (helper.get_configs() or {}).items():
                ctype = str(tget(cfg, "type", default="") or "").lower()
                svc = helper.get_service(name=name)
                if not svc:
                    continue
                if "transmission" in ctype and tr_inst is None:
                    tr_name, tr_inst = name, svc.instance
                elif "qbittorrent" in ctype and qb_inst is None:
                    qb_name, qb_inst = name, svc.instance
        except Exception as e:
            logger.error(f"浣熊 获取下载器失败: {e}")
        return qb_name, qb_inst, tr_name, tr_inst

    @staticmethod
    def _remove_qb_record(inst, torrent_hash):
        # MP 3.2.9 实测：两个客户端类的 delete_torrents(delete_file,
        # ids) 签名一致。按类型显式分发，接口缺失或报错点名类型进
        # 日志，不吞错换签名。
        return inst.delete_torrents(delete_file=False, ids=[torrent_hash])

    @staticmethod
    def _remove_tr_record(inst, torrent_hash):
        return inst.delete_torrents(delete_file=False, ids=[torrent_hash])

    @staticmethod
    def _adapter_result_ok(result) -> bool:
        return not (result is False or
                    (isinstance(result, dict) and result.get("success") is False))

    def call_remove(self, inst, torrent_hash, kind=None) -> bool:
        """删一条种子记录（不删文件），按 kind（"qB"/"TR"）显式分发。"""
        if not self._owner._side_effects_allowed():
            return False
        adapter = (self._remove_tr_record if kind == "TR"
                   else self._remove_qb_record)
        try:
            result = adapter(inst, torrent_hash)
        except Exception as e:
            logger.error(
                f"浣熊 删除 {kind or 'qB'} 种子记录失败 {torrent_hash}: {e!r}")
            return False
        return self._adapter_result_ok(result)

    # ---- 当前文件映射（终核用，只读） ----

    def fetch_file_list(self, kind, inst, torrent_hash):
        """按下载器类型取当前文件清单（显式分发）。

        MP 3.2.9 实测：qBittorrent 与 Transmission 的 server 都是
        get_files(tid) 单参数签名。接口缺失即点名类型报错，不多
        签名轮试——签名对不上是集成断裂，应该进日志而不是被吞掉。
        """
        method = getattr(inst, "get_files", None)
        if not callable(method):
            raise SafetyError(
                f"{kind or '下载器'} 未提供 get_files 文件清单接口")
        return method(torrent_hash)

    def current_file_map(self, torrent, kind=None, inst=None):
        """Read full CURRENT names, including unselected files, from
        the task or its API. Returns (root, files) where files is a
        validated [(relname, length-or-None)] list; any gap raises
        SafetyError so the caller can treat the verdict as unknown."""
        root = tget(torrent, "save_path", "download_dir", "downloadDir")
        raw = tget(torrent, "files")
        if callable(raw):
            raw = raw()
        if raw is None:
            raw = self.fetch_file_list(kind, inst, thash(torrent))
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
        files = _validate_file_entries([
            (tget(item, "name", "path", "filename"),
             tget(item, "size", "length")) for item in raw])
        count = tget(torrent, "file_count", "fileCount", "files_count")
        if count is not None and int(count) != len(files):
            raise SafetyError("当前文件清单不完整")
        return root, files

    def check_file_map(self, root, files, strict_size=True):
        """按下载器报告的全量文件映射逐个核对磁盘实况（宽松口径：
        只数普通文件存在性）。下载器报的进度只是缓存值，文件被移走
        仍可能报 100%（TR 的僵尸记录就是如此）；核对不清一律按
        「未知」保留，确认全不存在才放行清记录。"""
        import stat
        try:
            files = _validate_file_entries(files)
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
            for rel, _length in files:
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
                    else:
                        present += 1
            after = os.lstat(root)
            if (after.st_dev, after.st_ino) != (root_stat.st_dev, root_stat.st_ino):
                raise SafetyError("核验期间保存根目录发生变化")
            return ("ok" if present == len(files) else "incomplete"), present, len(files), missing[:5]
        except Exception as e:
            logger.warning(f"浣熊 文件清单核验未完成: {e!r}")
            return "unknown", 0, 0, []
