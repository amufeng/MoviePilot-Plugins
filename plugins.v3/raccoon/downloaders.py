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


# ---------------------------------------------------------------------------
# Patrol field/method shapes (real MP API shapes are not yet NAS-verified;
# probe every plausible alias and let callers warn when none is present
# instead of silently classifying as unknown forever).

#: Torrent-level progress aliases.  Values may be a 0-1 fraction
#: (qB ``progress``, TR ``percentDone``) or a 0-100 percentage.
PROGRESS_FIELDS = (
    "percentDone", "percent_done", "progress", "completion",
    "percent_complete", "percentComplete", "complete_percent",
    "downloaded_percent", "download_progress", "progress_percent",
)
#: Remaining-bytes aliases (qB ``amount_left``, TR ``leftUntilDone``);
#: combined with a total-size alias they also prove completeness.
LEFT_FIELDS = ("amount_left", "amountLeft", "leftUntilDone", "left_until_done")
TOTAL_SIZE_FIELDS = (
    "sizeWhenDone", "size_when_done", "total_size", "totalSize", "size",
)
#: Torrent added-time aliases (qB ``added_on``, TR ``addedDate``).
ADDED_FIELDS = (
    "added_on", "addedDate", "added_at", "date_added", "dateAdded",
    "added_time", "addedTime", "add_time", "created_at", "createdAt",
)
#: Boolean paused/stopped flag aliases.
PAUSED_BOOL_FIELDS = (
    "is_paused", "paused", "isPaused", "is_stopped", "stopped", "isStopped",
)
#: Per-file wanted aliases (TR fileStats ``wanted``, qB uses ``priority``).
WANTED_FIELDS = ("wanted", "is_wanted", "isWanted", "selected", "isSelected")
PRIORITY_FIELDS = ("priority", "file_priority", "filePriority")

#: Downloader method candidates, batch first then single-torrent.  Only
#: ``get_files`` is NAS-verified (MP 3.2.9, see sweep_mixin); the batch and
#: tracker names are probes until the NAS read-only field check confirms
#: which of them the real MP server objects actually expose.
FILES_BATCH_METHODS = ("get_files_batch", "get_torrent_files_batch",
                       "batch_get_files")
FILES_ITEM_METHODS = ("get_files", "get_torrent_files", "get_file_list",
                      "torrent_files")
TRACKERS_BATCH_METHODS = ("get_trackers_batch", "get_torrent_trackers_batch",
                          "batch_get_trackers")
TRACKERS_ITEM_METHODS = ("get_trackers", "get_torrent_trackers",
                         "torrent_trackers")
TRACKER_STATS_BATCH_METHODS = ("get_tracker_stats_batch",
                               "get_torrent_tracker_stats_batch",
                               "get_trackers_batch")
TRACKER_STATS_ITEM_METHODS = ("get_tracker_stats", "get_torrent_tracker_stats",
                              "get_trackers", "tracker_stats")


def find_method(instance, names):
    """Return ``(name, bound_method)`` for the first callable alias."""
    for name in names or ():
        try:
            method = getattr(instance, name, None)
        except Exception:
            continue
        if callable(method):
            return name, method
    return None, None


def _progress_fraction(name, value):
    """Normalize one progress value to a 0-1 fraction, or ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip().rstrip("%").strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    if number < 0:
        return None
    # ``percent*`` fields above 1 are percentages; a bare ``progress`` /
    # ``completion`` above 1 is likewise a percentage (MP shapes vary).
    if number > 1:
        if number > 100:
            return None
        number = number / 100.0
    return min(1.0, number)


def torrent_progress(t):
    """Return ``(fraction_or_None, present, conflict)`` for a torrent.

    Every present alias must agree after normalization; conflicting or
    unparsable values yield ``fraction=None`` with ``present=True`` so the
    caller can warn and fail safe instead of guessing completeness.
    """
    fractions = []
    present = False
    for name in PROGRESS_FIELDS:
        value = tget(t, name)
        if value is None:
            continue
        present = True
        fraction = _progress_fraction(name, value)
        if fraction is None:
            return None, True, True
        fractions.append(fraction)
    if not fractions:
        # Remaining/total bytes can still prove (in)completeness.
        left = tget(t, *LEFT_FIELDS)
        total = tget(t, *TOTAL_SIZE_FIELDS)
        if isinstance(left, (int, float)) and not isinstance(left, bool) \
                and isinstance(total, (int, float)) \
                and not isinstance(total, bool) and float(total) > 0 \
                and float(left) >= 0:
            present = True
            fractions.append(min(1.0, max(0.0, 1.0 - float(left) / float(total))))
    if not fractions:
        return None, present, False
    if any(abs(item - fractions[0]) > 0.001 for item in fractions[1:]):
        return None, True, True
    return fractions[0], True, False


def torrent_added_at(t):
    """Raw added-time value from the first present alias, else ``None``."""
    return tget(t, *ADDED_FIELDS)


def torrent_paused_flag(t):
    """``True``/``False`` from boolean paused aliases, else ``None``.

    Any explicit true wins; an explicit false never overrides a paused
    status shape (callers OR the two), so a stale flag cannot unprotect
    a paused torrent.
    """
    seen_false = False
    for name in PAUSED_BOOL_FIELDS:
        value = tget(t, name)
        if value is None:
            continue
        if isinstance(value, bool):
            if value:
                return True
            seen_false = True
        elif isinstance(value, int) and value in (0, 1):
            if value:
                return True
            seen_false = True
        elif isinstance(value, str) and value.strip().casefold() in (
                "true", "yes", "false", "no"):
            if value.strip().casefold() in ("true", "yes"):
                return True
            seen_false = True
    return False if seen_false else None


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
