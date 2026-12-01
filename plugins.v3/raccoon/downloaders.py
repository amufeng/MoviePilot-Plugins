# -*- coding: utf-8 -*-
"""Downloader access, collected into one collaborator (review P2-1).

Everything that talks to the qBittorrent / Transmission client
objects lives here: acquiring the instances from MoviePilot's
DownloaderHelper, reading torrent lists, and the per-kind call
dispatch for record remove / start / add / recheck. The plugin
keeps its historical method names as thin forwards
(``_downloaders``, ``_call_remove``, ``_query_torrents``, ...),
so call sites and behavior are unchanged; the gateway is the
single place that knows the client objects' shapes.

The write gate is NOT owned here: every mutating call still asks
the plugin (``owner._side_effects_allowed()``) first, exactly as
when these bodies lived on the plugin class.
"""
from pathlib import Path

from .common import logger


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


_TRACKER_SCHEMES = ("http://", "https://", "udp://")


def filter_tracker_urls(urls):
    """Keep only real announce URLs from a client tracker list.

    qB's tracker list also carries pseudo entries for DHT / PeX /
    LSD whose "url" is a literal label such as ``** [DHT] **``;
    those must never be written into a .torrent file or another
    client. Returns the deduplicated real URLs in original order.
    """
    out = []
    for url in urls or []:
        if not isinstance(url, str):
            continue
        url = url.strip()
        if url and url.lower().startswith(_TRACKER_SCHEMES) and url not in out:
            out.append(url)
    return out


class DownloaderGateway:
    """qB/TR client acquisition and call dispatch for one plugin
    instance. Stateless apart from the owner reference: the
    client objects themselves are re-acquired per call, exactly
    as before (shared instances are never mutated)."""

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

    # ---- 下载器适配层（主-13：按类型显式分发，不再多签名轮试） ----
    # MP 3.2.9 实测：downloaders() 给的是原始 server 对象
    # （qbittorrent.py / transmission.py 的客户端类），两者的
    # delete_torrents(delete_file, ids) 与 start_torrents(ids)
    # 签名一致。某个类型日后改签名时只动它自己的适配函数；
    # 接口缺失或报错都点名类型进日志，不吞错换签名。
    @staticmethod
    def _remove_qb_record(inst, thash):
        return inst.delete_torrents(delete_file=False, ids=[thash])

    @staticmethod
    def _remove_tr_record(inst, thash):
        return inst.delete_torrents(delete_file=False, ids=[thash])

    @staticmethod
    def _start_qb_record(inst, thash):
        return inst.start_torrents(ids=[thash])

    @staticmethod
    def _start_tr_record(inst, thash):
        return inst.start_torrents(ids=[thash])

    @staticmethod
    def _adapter_result_ok(result) -> bool:
        return not (result is False or
                    (isinstance(result, dict) and result.get("success") is False))

    def call_remove(self, inst, thash, kind=None) -> bool:
        """删一条种子记录（不删文件），按 kind（"qB"/"TR"）显式分发。"""
        if not self._owner._side_effects_allowed():
            return False
        adapter = (self._remove_tr_record if kind == "TR"
                   else self._remove_qb_record)
        try:
            result = adapter(inst, thash)
        except Exception as e:
            logger.error(
                f"浣熊 删除 {kind or 'qB'} 种子记录失败 {thash}: {e!r}")
            return False
        return self._adapter_result_ok(result)

    def call_start(self, inst, thash, kind=None) -> bool:
        """启动一条种子记录，按 kind（"qB"/"TR"）显式分发。"""
        if not self._owner._side_effects_allowed():
            return False
        adapter = (self._start_tr_record if kind == "TR"
                   else self._start_qb_record)
        try:
            result = adapter(inst, thash)
        except Exception as e:
            logger.error(
                f"浣熊 启动 {kind or 'qB'} 种子记录失败 {thash}: {e!r}")
            return False
        return self._adapter_result_ok(result)

    def add_torrent_checked(self, inst, content: bytes, save_path: str):
        if not self._owner._side_effects_allowed():
            raise RuntimeError("下载器写操作已暂停")
        if callable(getattr(inst, "download", None)):
            result = inst.download(content=content, download_dir=Path(save_path), cookie="")
        elif callable(getattr(inst, "add_torrent", None)):
            result = inst.add_torrent(content=content, download_dir=save_path)
        else:
            raise RuntimeError("Transmission 添加接口不可用")
        if result is False or (isinstance(result, dict) and result.get("success") is False):
            raise RuntimeError("Transmission 拒绝添加种子")
        return result

    # ---- 种子服务器（tracker）地址读取 ----
    # 根因（v0.9.98 实机查证）：qB 5.x 写在 BT_backup 里的 .torrent
    # 文件顶层只有 comment/created by/creation date/info，没有
    # announce——服务器地址只活在 qB 会话与 fastresume 里。MP 两个
    # 下载器模块都提供 get_trackers（qbittorrent.py /
    # transmission.py 同名同义），这里收口调用；只读不写——
    # 地址在转种加 TR 前注入种子字节，不事后改客户端里的种子。
    def _tracker_server(self, name, inst):
        """Resolve an object exposing get_trackers: the instance
        itself first (MP hands out the raw server objects), then
        the recheck-capable server, then the module's
        get_instance fallback."""
        if inst is None:
            return None

        def _exposes(obj):
            return obj is not None and \
                callable(getattr(obj, "get_trackers", None))

        if _exposes(inst):
            return inst
        server = self.downloader_server(name, inst)
        if server is not inst and _exposes(server):
            return server
        try:
            srv = inst.get_instance(name)
        except Exception:
            srv = None
        if srv is not inst and _exposes(srv):
            return srv
        return None

    def get_torrent_trackers(self, name, inst, thash):
        """Real announce URLs for one torrent from the client
        session, pseudo entries (DHT/PeX/LSD labels) filtered out.

        Returns a list (possibly empty) when the session answered,
        or None when the interface is unavailable or the call
        failed — callers must read None as "unknown", never as
        "this torrent has no trackers".
        """
        server = self._tracker_server(name, inst)
        getter = getattr(server, "get_trackers", None) if server is not None else None
        if not callable(getter):
            return None
        try:
            urls = getter(thash)
        except Exception as e:
            logger.error(f"浣熊 读取种子服务器地址失败 {thash}: {e!r}")
            return None
        if urls is None or not isinstance(urls, (list, tuple)):
            return None
        return filter_tracker_urls(urls)

    def downloader_server(self, name, inst):
        """拿到带 recheck_torrents 的 server 对象（qB/TR 通用），失败返回 None。
        实测 DownloaderHelper 给的 instance 本身就是 server 对象；
        拿到的是模块对象时经 get_instance(name) 取 server。"""
        if inst is None:
            return None
        if hasattr(inst, "recheck_torrents"):
            return inst
        try:
            srv = inst.get_instance(name)
            return srv if srv is not None and hasattr(srv, "recheck_torrents") else None
        except Exception as e:
            logger.error(f"浣熊 获取下载器 server 失败: {e}")
            return None

    def recheck(self, name, inst, hashes):
        """True=accepted, False=rejected/unavailable, None=unknown remote outcome."""
        if not hashes or not self._owner._side_effects_allowed():
            return False
        server = self.downloader_server(name, inst)
        if server is None or not self._owner._side_effects_allowed():
            return False
        try:
            result = server.recheck_torrents(ids=list(hashes))
            if result is None:
                return None
            return not (result is False or isinstance(result, dict) and result.get("success") is False)
        except Exception as e:
            logger.error(f"浣熊 触发校验结果未知: {type(e).__name__}")
            return None
