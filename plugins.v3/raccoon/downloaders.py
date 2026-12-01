# -*- coding: utf-8 -*-
"""Downloader access, collected into one collaborator (review P2-1).

Everything that talks to the qBittorrent / Transmission client
objects lives here: acquiring the instances from MoviePilot's
DownloaderHelper, reading torrent lists, and the per-kind call
dispatch for record remove / start / stop / recheck. The plugin
keeps its historical method names as thin forwards
(``_downloaders``, ``_call_remove``, ``_query_torrents``, ...),
so call sites and behavior are unchanged; the gateway is the
single place that knows the client objects' shapes.

The write gate is NOT owned here: every mutating call still asks
the plugin (``owner._side_effects_allowed()``) first, exactly as
when these bodies lived on the plugin class.
"""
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
    def _stop_qb_record(inst, thash):
        return inst.stop_torrents(ids=[thash])

    @staticmethod
    def _stop_tr_record(inst, thash):
        return inst.stop_torrents(ids=[thash])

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

    def call_stop(self, inst, thash, kind=None) -> bool:
        """暂停一条种子记录，按 kind（"qB"/"TR"）显式分发。
        MP 3.2.9 实测两个客户端类都有 stop_torrents(ids)，
        与 start_torrents 对称（v0.9.100 第 1 条新增）。"""
        if not self._owner._side_effects_allowed():
            return False
        adapter = (self._stop_tr_record if kind == "TR"
                   else self._stop_qb_record)
        try:
            result = adapter(inst, thash)
        except Exception as e:
            logger.error(
                f"浣熊 暂停 {kind or 'qB'} 种子记录失败 {thash}: {e!r}")
            return False
        return self._adapter_result_ok(result)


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
