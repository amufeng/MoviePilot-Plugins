# -*- coding: utf-8 -*-
"""
浣熊联动清理 —— MoviePilot V3 插件

架构（feng 定版 2026-11-23，v0.9.123 刮削下线）：
- 下载与做种留在 Download（原始文件名/结构不动，种子校验永远可过）
- MP 核心以硬链接方式把文件整理进 MediaLib（飞牛索引 MediaLib，看片/删片都在那边）
- 视频整理由 MP 自己做（识别、重命名、硬链接入库），本插件不重复；
  本插件只补 MP 做不了的两件事（转种已于 v0.9.99 下线，交 IYUU
  等成熟工具承担）：
  1) 双向删除同步：任一侧文件被删 -> 延迟后同步删除另一侧孪生文件；
     库侧删除且整种文件已清 -> 连带删除 TR/qB 种子记录；删到订阅中的剧 -> 自动停订；
     音乐删歌联动同理：专辑由 MP 整理，插件登记配对管删除同步；
     成人库删片联动删除同理
  2) 死种清道夫：每日清理 TR/qB 中“数据不存在”的错误种子记录（先校验再清）
- dry_run=True 时不执行下载器变更、文件变更、待删入队或删除；唯一允许的状态写入是独立的巡逻观察账本，用于保存分类、等待期与死站计时，其余插件状态仍由 StateStore 的 dry-run 闸门禁止写入。
- v0.1.0 由旧版插件更名为 RaccoonLinkClean：首次加载时
  legacy_migration 自动迁移旧配置与旧状态（不受 dry_run
  限制，迁移只动插件自身数据）；旧版仍在运行或迁移失败时
  进入只读保护，不执行破坏性动作。
"""
import copy
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List

from apscheduler.triggers.cron import CronTrigger

from app.schemas.types import MessageType, SystemConfigKey
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .safety import SafetyError, is_within, parse_identity_key

# 状态常量与提交协议已收口到 state_store.StateStore（评审
# P2-1）；此处再导出，保持包级名称不变（测试经包命名空间取用）。
from .state_store import (STATE_KEY as STATE_KEY,
                          GRAPH_SHARD_KEY as GRAPH_SHARD_KEY,
                          SHARD_KEYS as SHARD_KEYS,
                          StateStore,
                          _CommitRetry as _CommitRetry,
                          _TrackedDict as _TrackedDict,
                          _TrackedList as _TrackedList,
                          _digest_or_none as _digest_or_none,
                          _shard_key as _shard_key,
                          _track_value as _track_value)

from .adult_linkage_mixin import AdultLinkageMixin
from .linkage_mixin import LinkageMixin
from .music_mixin import MusicMixin
from .sweep_mixin import SweepMixin
from .patrol_mixin import PatrolMixin
from .patrol_execution import PatrolExecutionMixin
from .ui_mixin import UIMixin
from .common import (ADULT_VIDEO_EXTS as ADULT_VIDEO_EXTS,
                     MEDIA_EXTS as MEDIA_EXTS,
                     _state_digest, _state_guard, _state_value_type_ok)
from . import legacy_migration


class RaccoonLinkClean(UIMixin, PatrolExecutionMixin, PatrolMixin, SweepMixin, AdultLinkageMixin, MusicMixin, LinkageMixin, _PluginBase):
    plugin_name = "浣熊联动清理"
    plugin_desc = "删片联动清理原件与种子记录，巡逻判定死种与孤儿文件，待删清单确认后执行。"
    plugin_icon = "raccoonlinkclean.png"
    plugin_version = "0.1.1"
    plugin_author = "feng & Muse"
    author_url = ""
    plugin_config_prefix = "raccoonlinkclean_"
    plugin_order = 50
    auth_level = 1

    # ---------------- 配置 ----------------
    _enabled = False
    _dry_run = True
    _auto_delete = False
    _notify_enabled = True
    _sync_delete_enabled = True
    _sweep_enabled = True
    _linkage_recycle_enabled = False
    _delete_delay_minutes = 60
    # 批量消失熔断阈值（默认开）：单轮同 lane 入队上限、占账本
    # 比例上限、同父目录同时消失上限、执行侧单 tick 上限。
    _linkage_burst_max_per_lane = 20
    _linkage_burst_ratio = 0.10
    _linkage_burst_max_per_parent = 5
    _linkage_execute_max_per_tick = 20
    _download_root = ""
    _library_root = ""
    _music_download_root = ""
    _music_library_root = ""
    _adult_download_root = ""
    _adult_library_root = ""
    _adult_enabled = False
    _adult_ready = False
    _adult_det_busy = False
    _adult_directory_pick = ""
    _legacy_video_pair = None
    _legacy_music_pair = None
    _ADULT_VIDEO_EXTS = ADULT_VIDEO_EXTS
    _music_enabled = False

    # ---------------- 运行时 ----------------
    _lock = None
    _state_lock = None
    _state: Dict[str, Any] = {}
    _tick_busy = False
    _music_ready = False
    _music_det_busy = False
    _music_album_map: Dict[str, Any] = {}
    _music_base_map: Dict[str, Any] = {}
    _state_conflict = False
    _persisted_digest = None
    _shard_cells: Dict[str, Any] = {}
    _persisted_shard_versions: Dict[str, Any] = {}
    _generation = 0
    _stopping = False

    # ============================================================
    # 生命周期
    # ============================================================
    def _mp_directory_entries(self):
        """MP「设定 - 目录」里路径齐全的条目（下载目录与媒体库
        目录都填了的），供目录下拉选择与自动匹配共用。条目的
        唯一键取条目名，没起名时用下载目录路径。"""
        try:
            raw = self.systemconfig.get(SystemConfigKey.Directories) or []
        except Exception:
            return []
        entries = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            dl = str(item.get("download_path") or "").strip().rstrip("/")
            lib = str(item.get("library_path") or "").strip().rstrip("/")
            if not dl or not lib:
                continue
            name = str(item.get("name") or "").strip()
            entries.append({
                "key": name or dl,
                "name": name,
                "media_type": str(item.get("media_type") or "").strip(),
                "download_path": dl,
                "library_path": lib,
            })
        return entries

    def _directory_pairs(self):
        """All MP directory entries, classified by kind: media_type
        "音乐" -> music; the entry key picked as adult_directory ->
        adult; everything else -> video. The adult pick is the only
        way to mark an entry adult, since MP media_type does not
        mark it. Returns a list of dicts (key/name/kind/
        download_path/library_path). A custom directory the user
        adds in MP shows up here automatically and is managed
        under its kind."""
        entries = self._mp_directory_entries()
        adult_pick = getattr(self, "_adult_directory_pick", "")
        pairs = []
        for entry in entries:
            if adult_pick and entry["key"] == adult_pick:
                kind = "adult"
            elif entry["media_type"] == "音乐":
                kind = "music"
            else:
                kind = "video"
            pairs.append({**entry, "kind": kind})
        return pairs

    def _video_pairs(self):
        """Video-kind (download, library) pairs from every MP
        directory entry. The legacy plugin config pair and the
        instance roots are used ONLY when MP returns no directory
        entries at all: if MP returns entries but none of them is
        video, the answer is [] — stale legacy paths must not be
        managed once MP has directories of its own."""
        pairs = [(e["download_path"], e["library_path"])
                 for e in self._directory_pairs() if e["kind"] == "video"]
        if pairs:
            return pairs
        if self._mp_directory_entries():
            return []
        legacy = getattr(self, "_legacy_video_pair", None)
        if legacy and legacy[0] and legacy[1]:
            return [tuple(legacy)]
        if getattr(self, "_download_root", "") and getattr(self, "_library_root", ""):
            return [(self._download_root, self._library_root)]
        return []

    def _music_pairs(self):
        """Music-kind pairs, same shape as _video_pairs; legacy
        fallback is (music_download_root, music_library_root),
        again only when MP returns no directory entries at all."""
        pairs = [(e["download_path"], e["library_path"])
                 for e in self._directory_pairs() if e["kind"] == "music"]
        if pairs:
            return pairs
        if self._mp_directory_entries():
            return []
        legacy = getattr(self, "_legacy_music_pair", None)
        if legacy and legacy[0] and legacy[1]:
            return [tuple(legacy)]
        if getattr(self, "_music_download_root", "") and getattr(self, "_music_library_root", ""):
            return [(self._music_download_root, self._music_library_root)]
        return []

    def _adult_pair(self):
        """The designated adult pair (or None): the MP entry picked
        by adult_directory; the pick is the only way to mark an
        entry adult, since MP media_type does not mark it."""
        for e in self._directory_pairs():
            if e["kind"] == "adult":
                return (e["download_path"], e["library_path"])
        return None

    def _video_pair_for(self, lib, dl):
        """The video pair a ledger entry belongs to (lib under the
        pair's library root and dl under its download root); None
        when the entry belongs to no current video pair (e.g. its
        directories were removed from MP)."""
        for download, library in self._video_pairs():
            if (lib and dl and is_within(lib, library, include_root=False)
                    and is_within(dl, download, include_root=False)):
                return (download, library)
        return None

    def _music_pair_for(self, view, src):
        """The music pair a ledger entry belongs to (view under the
        pair's library root and src under its download root); None
        when it belongs to no current music pair. MUSIC is just a
        subdirectory of the download root, so no extra branch is
        needed for it (MUSIC protection retired, UNIFY-DESIGN §M4-5)."""
        for download, library in self._music_pairs():
            if (view and src and is_within(view, library, include_root=False)
                    and is_within(src, download, include_root=False)):
                return (download, library)
        return None

    def _resolve_directory_pick(self, pick):
        """Resolve a directory dropdown pick (an MP directory
        entry's key) to its (download, library) pair; None when
        the pick is empty or the entry no longer exists."""
        if not pick:
            return None
        for entry in self._mp_directory_entries():
            if entry["key"] == pick:
                return (entry["download_path"], entry["library_path"])
        return None

    def _resolve_adult_roots(self, config):
        """Adult roots come only from the directory dropdown
        (v0.9.82, feng: the manual path inputs are removed):
        the picked MP directory entry's pair, or empty when
        nothing is picked — adult linkage deletion then stays off
        until a directory is chosen."""
        pair = self._resolve_directory_pick(
            str(config.get("adult_directory") or "").strip())
        return pair or ("", "")

    def _linkage_missing_kinds(self, n_links_live=0, n_albums_live=0):
        """视频/音乐/成人联动依赖 MP 本身的整理配置：MP 按「目录」设置把
        下载目录的文件整理进媒体库、形成配对，联动才有对象。对应
        种类的整理目录没配、且账上还没有任何实存配对时判为缺配置，
        供简介页状态行提醒用户（feng 2026-11-30 指示）。"""
        missing = []
        if (self._sync_delete_enabled and not self._video_pairs()
                and not n_links_live):
            missing.append("视频")
        if (getattr(self, "_music_enabled", False)
                and not self._music_pairs() and not n_albums_live):
            missing.append("音乐")
        if (getattr(self, "_adult_enabled", False)
                and not self._adult_pair()):
            missing.append("成人")
        return missing

    def init_plugin(self, config: dict = None):
        old_lock = getattr(self, "_state_lock", None)
        if old_lock is not None:
            self.stop_service()
        self._state_lock = old_lock or threading.RLock()
        self._lock = self._state_lock
        # 子系统 pass 锁在初始化时预建（审查 P0-1）：_pass_serialized
        # 的懒建原本是 check-then-act，两个线程同轮首次触发可能
        # 各建一把、各持一把，「串行」落空。重初始化时沿用旧锁，
        # 与 _state_lock 同规矩。
        self._music_pass_lock = \
            getattr(self, "_music_pass_lock", None) or threading.RLock()
        with self._state_lock:
            self._generation = getattr(self, "_generation", 0) + 1
            self._stopping = False
            self._threads = set()
            self._thread_local = threading.local()
            self._tick_busy = False
            self._patrol_state_loaded = False
            self._patrol_state_value = None
            self._patrol_state_persisted_digest = None
            self._patrol_state_conflict = False
            self._patrol_plan_state_loaded = False
            self._patrol_plan_state_value = None
            self._patrol_plan_state_persisted_digest = None
            self._patrol_plan_state_conflict = False
            self._patrol_cycle_lock = threading.Lock()
            self._patrol_cycle_last_started = 0
            self._music_ready = False
            self._adult_ready = False
            self._music_det_busy = False
            self._adult_det_busy = False

            # 旧版插件迁移（v0.1.0 更名）：先把旧配置与旧状态
            # 迁入新标识再解析配置，设置与账本原样延续。旧版
            # 仍在运行或迁移失败时 blocked，插件进入只读保护，
            # 不执行任何破坏性动作，下次加载自动重试。
            _legacy = legacy_migration.migrate_legacy(self, config or {})
            self._legacy_blocked = bool(_legacy.get("blocked"))
            self._legacy_double_run = bool(_legacy.get("double_run"))
            config = _legacy.get("config") or {}
            self._enabled = bool(config.get("enabled"))
            self._dry_run = bool(config.get("dry_run", True))
            self._auto_delete = bool(config.get("auto_delete", False))
            self._notify_enabled = bool(config.get("notify", True))
            self._sync_delete_enabled = bool(config.get("sync_delete_enabled", True))
            self._sweep_enabled = bool(config.get("sweep_enabled", True))
            # 联动删除走回收桶默认关：关时保持删片即释放空间的
            # 既有行为，用户显式开启后联动文件删除才先移回收桶。
            self._linkage_recycle_enabled = bool(
                config.get("linkage_recycle_enabled", False))
            self._patrol_auto = {
                "full_missing": bool(config.get("patrol_auto_full_missing", False)),
                "unregistered": bool(config.get("patrol_auto_unregistered", False)),
                "dead_site": bool(config.get("patrol_auto_dead_site", False)),
                "partial_missing": False,
                "duplicate": False,
            }
            self._patrol_action_defaults = {}
            for _category in ("full_missing", "partial_missing", "unregistered",
                              "dead_site", "duplicate"):
                _action = str(config.get(f"patrol_action_{_category}") or "torrent_only")
                self._patrol_action_defaults[_category] = (
                    _action if _action in ("torrent_only", "recycle_files")
                    else "torrent_only")
            self._patrol_site_rules = str(config.get("patrol_site_rules") or "")
            self._patrol_orphan_extra_roots = str(
                config.get("patrol_orphan_extra_roots") or "")
            # 孤儿扫描总开关默认关：打开前不遍历任何下载目录，
            # 由用户确认扫描范围后再开启。排除清单每行一条，
            # 供扫描时作为 ignore_patterns 传入。
            self._patrol_orphan_scan_enabled = bool(
                config.get("patrol_orphan_scan_enabled", False))
            self._patrol_orphan_scan_excludes = str(
                config.get("patrol_orphan_scan_excludes") or "")
            try:
                self._patrol_orphan_grace_minutes = min(
                    10080, max(0, int(config.get("patrol_orphan_grace_minutes", 60))))
            except (TypeError, ValueError):
                self._patrol_orphan_grace_minutes = 60
            try:
                self._patrol_orphan_max_candidates = min(
                    100000, max(1, int(config.get("patrol_orphan_max_candidates", 1000))))
            except (TypeError, ValueError):
                self._patrol_orphan_max_candidates = 1000
            self._patrol_extra_protected_tags = str(
                config.get("patrol_extra_protected_tags") or "")
            try:
                self._patrol_wait_unregistered_days = min(
                    365, max(0, int(config.get("patrol_wait_unregistered_days", 2))))
            except (TypeError, ValueError):
                self._patrol_wait_unregistered_days = 2
            try:
                self._patrol_wait_full_missing_days = min(
                    365, max(0, int(config.get("patrol_wait_full_missing_days", 1))))
            except (TypeError, ValueError):
                self._patrol_wait_full_missing_days = 1
            try:
                self._patrol_recycle_retention_days = min(
                    365, max(1, int(config.get("patrol_recycle_retention_days", 7))))
            except (TypeError, ValueError):
                self._patrol_recycle_retention_days = 7
            try:
                self._delete_delay_minutes = min(1440, max(1, int(config.get("delete_delay_minutes", 60))))
            except Exception:
                self._delete_delay_minutes = 60
            def _burst_int(name, default, lo, hi):
                try:
                    return min(hi, max(lo, int(config.get(name, default))))
                except (TypeError, ValueError):
                    return default
            self._linkage_burst_max_per_lane = _burst_int(
                "linkage_burst_max_per_lane", 20, 1, 10000)
            self._linkage_burst_max_per_parent = _burst_int(
                "linkage_burst_max_per_parent", 5, 1, 10000)
            self._linkage_execute_max_per_tick = _burst_int(
                "linkage_execute_max_per_tick", 20, 1, 10000)
            try:
                self._linkage_burst_ratio = min(
                    1.0, max(0.01, float(config.get(
                        "linkage_burst_ratio_percent", 10)) / 100.0))
            except (TypeError, ValueError):
                self._linkage_burst_ratio = 0.10
            # 一次性清理（v0.9.123 手术）：刮削下线，存量配置里
            # 的 JavDB 账号/密码与刮削开关是看不见、改不掉的残留，
            # 清掉并落盘；删除不改变任何行为（这些键已不再读取）。
            # 旧账号键按现存键枚举（正则匹配全部 adult_acc_*_N），
            # 不按序号顺序扫描：序号中间一旦缺号，顺序扫描会在缺
            # 号处停下，后面序号的旧账号就永远清不掉。
            _scrape_keys = ["video_directory", "music_directory",
                            "adult_run_once", "adult_javdb_user",
                            "adult_javdb_password", "adult_javdb_accounts",
                            "adult_javdb_api_url", "adult_javdb_api_token"]
            _acc_re = re.compile(r"^adult_acc_(?:user|pass)_\d+$")
            _scrape_keys.extend(sorted(k for k in config if _acc_re.match(k)))
            _present = [k for k in _scrape_keys if k in config]
            if _present:
                config = dict(config)
                for key in _scrape_keys:
                    config.pop(key, None)
                _removed = "、".join(sorted(_present))
                if hasattr(self, "update_config"):
                    # 先落盘，落盘成功才记“已移除”；落盘失败必须
                    # 看得见（警告 + 异常链），不能静默 pass，否则
                    # 存储里的旧凭据还在，却以为已经清掉了。
                    try:
                        _persisted = self.update_config(config)
                    except Exception:
                        logger.warning(
                            "浣熊 退役设置项落盘失败，旧凭据可能仍在存储中：%s",
                            _removed, exc_info=True)
                    else:
                        if _persisted is False:
                            logger.warning(
                                "浣熊 退役设置项落盘被拒绝，旧凭据可能仍在存储中：%s",
                                _removed)
                        else:
                            logger.info("浣熊 已移除退役设置项（刮削下线）：%s",
                                        _removed)
                else:
                    # 测试 harness 的 FakePluginBase 没有
                    # update_config：无持久化可做，跳过落盘。
                    logger.info("浣熊 已移除退役设置项（刮削下线）：%s",
                                _removed)
            # 目录来自 MP「设定 - 目录」的全部条目，按通用目录对
            # 管理：媒体类型「音乐」归音乐，adult_directory 选的
            # 那条归成人，其余归视频；用户新增自定义目录自动纳入。
            # MP 读不到时回退旧配置值。音乐基础库固定为每条音乐
            # 下载目录下的 MUSIC 子目录。先把单对根目录清掉，免得
            # _video_pairs/_music_pairs 的实例根回退捡到上一轮的
            # 旧值。
            self._legacy_video_pair = (
                str(config.get("download_root") or "").strip(),
                str(config.get("library_root") or "").strip())
            self._legacy_music_pair = (
                str(config.get("music_download_root") or "").strip(),
                str(config.get("music_library_root") or "").strip())
            if not (self._legacy_video_pair[0] and self._legacy_video_pair[1]):
                self._legacy_video_pair = None
            if not (self._legacy_music_pair[0] and self._legacy_music_pair[1]):
                self._legacy_music_pair = None
            self._adult_directory_pick = str(config.get("adult_directory") or "").strip()
            self._download_root = self._library_root = ""
            self._music_download_root = self._music_library_root = ""
            video_pairs = self._video_pairs()
            music_pairs = self._music_pairs()
            self._download_root, self._library_root = video_pairs[0] if video_pairs else ("", "")
            self._music_download_root, self._music_library_root = music_pairs[0] if music_pairs else ("", "")
            logger.info(
                "浣熊 目录来源：%s；视频 %d 对（%s → %s）；音乐 %d 对（%s → %s）",
                "MP 设定-目录" if self._mp_directory_entries() else "插件旧配置（MP 目录未读到）",
                len(video_pairs), self._download_root, self._library_root,
                len(music_pairs), self._music_download_root, self._music_library_root)
            self._music_enabled = bool(config.get("music_enabled", False))
            (self._adult_download_root,
             self._adult_library_root) = self._resolve_adult_roots(config)
            self._adult_enabled = bool(config.get("adult_enabled", False))

            self._path_root_errors = False
            try:
                roots = [path for pair in video_pairs + music_pairs for path in pair]
                roots += [self._adult_download_root, self._adult_library_root]
                roots = [os.path.realpath(os.path.abspath(os.path.expanduser(path)))
                         for path in roots if path]
                overlap = any(a == b or is_within(a, b, include_root=False)
                              or is_within(b, a, include_root=False)
                              for index, a in enumerate(roots) for b in roots[index + 1:])
                if overlap:
                    raise SafetyError("视频、音乐、成人配置根目录不能相互重叠")
                # MUSIC 目录不再单独校验：它是音乐下载目录下的普通
                # 子目录（MUSIC 基础库保护已退役，见 UNIFY-DESIGN
                # §M3-5）；目录对本身的校验在 _validated_pair 里做。
            except Exception as e:
                self._path_root_errors = True
                logger.error(f"浣熊 配置目录边界校验失败，暂停破坏性动作: {type(e).__name__}")

            self._relationship_graph_cache = None
            self._relationship_graph_loaded = False
            self._relationship_graph_value = None
            self._persisted_graph_version = None
            self._graph_store_obj = None
            self._detect_cursors = {}
            self._lane_bootstrap_running = set()
            self._lane_bootstrap_done = set()
            self._lane_bootstrap_last_started = {}
            raw_state = None
            self._persisted_shard_digests = {}
            try:
                raw_state = self.get_data(STATE_KEY)
                self._state_conflict = not (raw_state is None or isinstance(raw_state, dict))
                self._persisted_digest = _state_digest(raw_state)
                merged = self._merge_state_shards(raw_state)
                self._state = copy.deepcopy(merged) if isinstance(merged, dict) else {}
            except Exception as e:
                logger.error(f"浣熊 读取状态失败，已进入只读安全模式: {e}")
                self._persisted_digest = None
                self._persisted_shard_digests = {}
                self._state = {}
                self._state_conflict = True

            if raw_state is None or isinstance(raw_state, dict):
                try:
                    self._migrate_state(self._state)
                except Exception as e:
                    self._state = copy.deepcopy(raw_state) if isinstance(raw_state, dict) else {}
                    self._state_conflict = True
                    logger.error(f"浣熊 状态格式或版本无法安全迁移，保持只读: {type(e).__name__}")
            quarantine = self._state.get("state_quarantine", {})
            if not isinstance(quarantine, dict):
                self._state["state_quarantine"] = {"original": copy.deepcopy(quarantine)}
                self._state_conflict = True
            defaults = (
                ("links", {}), ("operation_pending", []), ("pending_approval", []),
                ("sub_paused", []),
                ("last_sweep", ""), ("hist_seen", []), ("pending_verify", {}),
                ("verified_ok", {}), ("pending_verify_qb", {}), ("last_sweep_qb", ""),
                ("legacy_pending_review", []), ("retired_relationships", {}),
                ("audit", []), ("event_log", []), ("delete_history", []),
                ("last_approval_notify", 0), ("sweep_rejected", {}),
                ("sweep_clean", {}),
                ("music_rejected", {}),
                ("tail_cleanup_pending", {}), ("records_kept_audit_at", {}),
                ("video_last_detect", 0),
                ("music_last_detect", 0), ("music_album_map", {}), ("music_base_map", {}),
                ("music_tree_fingerprint", ""), ("music_last_full_rebuild", 0),
                ("video_tree_fingerprint", ""), ("video_last_full_rebuild", 0),
                ("adult_links", {}),
                ("adult_rejected", {}), ("adult_tail_cleanup_pending", {}),
                ("adult_last_detect", 0),
                ("record_pending_review", []), ("inflight_actions", {}), ("state_version", 0),
                ("linkage_frozen_lanes", {}),
            )
            for key, default in defaults:
                if isinstance(raw_state, dict) and key in raw_state and not _state_value_type_ok(raw_state[key], default):
                    self._state.setdefault("state_quarantine", {})[key] = copy.deepcopy(raw_state[key])
                    self._state_conflict = True
                if key not in self._state:
                    self._state[key] = copy.deepcopy(default)
                    continue
                value = self._state[key]
                if not _state_value_type_ok(value, default):
                    self._state.setdefault("state_quarantine", {})[key] = copy.deepcopy(value)
                    self._state_conflict = True
                    self._state[key] = copy.deepcopy(default)
            # 分片变更追踪（审计 发现7 第二步，v0.9.114）：加载、
            # 迁移与默认值填充全部完成后，把三大分片整树包装成
            # 可观察容器（state_store.track_shards）；此后各子系统
            # 经别名对账本的任何就地改写都会递增分片版本号，保存
            # 时未变分片靠版本号 O(1) 确证，不再每次全量算摘要。
            self._track_state_shards()
            # Compare the persisted main row against the main-row
            # projection of the migrated in-memory state: equal
            # means nothing to write (steady sharded layout), any
            # difference — defaults filled, migration applied, or a
            # legacy unsharded blob — needs one commit.
            if getattr(self, "_legacy_blocked", False):
                # 迁移未完成时绝不落盘新状态：空账本一旦写下，
                # 下次迁移会把旧账本当作已被新数据取代而清理。
                self._state_conflict = True
            migration_pending = (not isinstance(raw_state, dict)
                                 or _state_digest(raw_state) != _state_digest(self._main_projection()))
            if self._dry_run and migration_pending:
                # 只在真有账本升级被跳过时才通知（第三方审查 般-2）。
                self._notify("浣熊 · 试运行（只读）",
                             "插件升级账本格式需要写一次数据，试运行下已跳过。关闭试运行并重新启动后才会升级。")
            if not self._state_conflict and migration_pending and not self._dry_run:
                if not self._commit_state_snapshot(allow_migration=True):
                    self._state_conflict = True
        _onoff = lambda b: "开" if b else "关"
        logger.info(
            f"浣熊 已加载：{'已停用' if not self._enabled else ('试运行（只读）' if self._dry_run else '正式运行')}，"
            f"删片联动 {_onoff(self._sync_delete_enabled)}，"
            f"清死种 {_onoff(self._sweep_enabled)}，自动删除 {_onoff(self._auto_delete)}，"
            f"删除延迟 {self._delete_delay_minutes} 分钟，映射 {len(self._state.get('links', {}))} 条，"
            f"音乐联动 {_onoff(self._music_enabled)}，成人联动删除 {_onoff(self._adult_enabled)}，"
            f"状态 {'冲突/只读安全模式' if self._state_conflict else '正常'}"
        )
        if self._state.get("legacy_pending_review"):
            self._notify("浣熊 · 旧待办需复核",
                         f"升级后隔离了 {len(self._state['legacy_pending_review'])} 条旧删除/审批待办；"
                         "它们不会自动执行，请检查后重新确认。")
        if getattr(self, "_legacy_double_run", False):
            self._notify("浣熊 · 旧版插件仍在运行",
                         "新版已暂停且未迁移旧设置与账本。请先停用旧版"
                         "「浣熊联动清理」，再重新加载新版，设置与账本"
                         "会自动迁移。")
        elif getattr(self, "_legacy_blocked", False):
            self._notify("浣熊 · 旧版数据迁移未完成",
                         "旧设置与账本已保留，新版处于只读保护，"
                         "不会执行删除。下次加载会自动重试迁移。")
        if self._enabled and not self._dry_run \
                and not getattr(self, "_legacy_blocked", False):
            # 旧回收桶目录改名（仅正式运行时动文件系统；试运行
            # 下旧目录名仍被孤儿扫描排除，不会误判）。
            try:
                _bin_roots = list(self._orphan_scan_roots())
                for _root in self._linkage_recycle_roots():
                    if _root not in _bin_roots:
                        _bin_roots.append(_root)
                legacy_migration.migrate_legacy_recycle_bins(_bin_roots)
            except Exception:
                logger.warning("浣熊 旧回收桶目录迁移检查失败，已跳过",
                               exc_info=True)
            self._start_background(self._process_tail_cleanup_pending)
        jobs_allowed = self._enabled and not self._dry_run and not self._state_conflict
        # Init bootstraps go through the lane wrapper so the
        # done marker is recorded and tick does not respawn the
        # same tree walk before the lane's first detect.
        if jobs_allowed and self._music_enabled:
            self._lane_bootstrap_running.add("music")
            self._lane_bootstrap_last_started["music"] = time.time()
            self._start_background(
                self._lane_bootstrap_wrapper, "music",
                lambda: self._music_bootstrap(), "_music_ready")
        if jobs_allowed and self._adult_enabled:
            self._lane_bootstrap_running.add("adult")
            self._lane_bootstrap_last_started["adult"] = time.time()
            self._start_background(
                self._lane_bootstrap_wrapper, "adult",
                self._adult_bootstrap, "_adult_ready")

    def _migrate_state(self, state):
        version = state.get("schema_version", 0)
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = -1
        target_version = 5
        if version < 0 or version > target_version:
            raise SafetyError("状态版本无效或来自更高版本，不能降级迁移")
        state.pop("adult_api_token", None)
        # 刮削下线（v0.9.123 手术）：刮削状态键一次性丢弃——
        # 成人刮削与整理已全部移除，存量刮削账本（已刮削/失败/
        # 最近记录/重试时间/AVE 识别）不再有任何读者，直接清掉，
        # 不迁移、不复核。成人联动删除的账本键（adult_links、
        # adult_pending、adult_rejected、adult_tail_cleanup_pending、
        # adult_last_detect）一字不动。
        for key in ("adult_done", "adult_failed", "adult_recent",
                    "adult_last_organize", "adult_scrape_failed",
                    "adult_last_scrape", "adult_scrape_global_retry_at",
                    "adult_scrape_cooldowns", "adult_scrape_last_title_by",
                    "adult_scrape_last_title_at", "adult_scrape_consec_by",
                    "adult_scrape_consec_fail", "adult_ave_pro",
                    "adult_api_hosts", "adult_api_host", "adult_api_host_ts"):
            state.pop(key, None)
        state.setdefault("operation_pending", [])
        review = state.get("legacy_pending_review")
        if not isinstance(review, list):
            review = []
            state["legacy_pending_review"] = review
        # Schema 5 unifies only the executable pending queue. Older-than-v4
        # queues remain quarantined; schema-4 queues are copied to the new
        # rollback-interpretable format with their source preserved.
        if version < 4:
            for key in ("pending_deletes", "pending_approval", "music_pending", "adult_pending"):
                old = state.get(key, [])
                if isinstance(old, list):
                    for item in old:
                        quarantined = {"id": uuid.uuid4().hex, "kind": key,
                                       "item": copy.deepcopy(item), "status": "needs_review"}
                        if key == "pending_approval":
                            quarantined["reconfirmation_required"] = True
                            state["approval_reconfirm_required"] = True
                        review.append(quarantined)
                state[key] = []
        elif version == 4:
            operation_pending = state.get("operation_pending", [])
            if not isinstance(operation_pending, list):
                operation_pending = []
            for key in ("pending_deletes", "music_pending", "adult_pending"):
                old = state.get(key, [])
                if not isinstance(old, list):
                    review.append({"id": uuid.uuid4().hex,
                                   "kind": "malformed_" + key,
                                   "item": copy.deepcopy(old),
                                   "status": "needs_review"})
                    continue
                for item in old:
                    if not isinstance(item, dict):
                        review.append({"id": uuid.uuid4().hex, "kind": key,
                                       "item": copy.deepcopy(item),
                                       "status": "needs_review"})
                        continue
                    migrated = copy.deepcopy(item)
                    legacy_kind = migrated.get("kind")
                    migrated.update({
                        "operation_type": "delete-file",
                        "source": key,
                        "source_queue": key,
                        "legacy_kind": legacy_kind,
                        # Legacy-queue items never become directly
                        # executable: they re-enter manual approval first,
                        # even when auto-delete is on.
                        "reconfirmation_required": True,
                    })
                    operation_pending.append(migrated)
            state["operation_pending"] = operation_pending

            approvals = state.get("pending_approval", [])
            if isinstance(approvals, list):
                for item in approvals:
                    review.append({
                        "id": uuid.uuid4().hex,
                        "kind": "pending_approval",
                        "item": copy.deepcopy(item),
                        "status": "needs_review",
                        "reconfirmation_required": True,
                    })
            elif approvals:
                review.append({"id": uuid.uuid4().hex,
                               "kind": "pending_approval",
                               "item": copy.deepcopy(approvals),
                               "status": "needs_review",
                               "reconfirmation_required": True})

        # Remove legacy queue names after either conservative quarantine or
        # the schema-4 conversion. Their items are now readable by schema 5.
        for key in ("pending_deletes", "music_pending", "adult_pending"):
            state.pop(key, None)
        if version < 5:
            # Legacy approvals were quarantined above and require explicit
            # reconfirmation. Schema-5 approvals are already canonical live
            # state and must survive a restart unchanged.
            state.pop("pending_approval", None)
        if version == 4 and (state.get("legacy_pending_review")
                             or any(isinstance(item, dict)
                                    and item.get("reconfirmation_required")
                                    for item in state.get("operation_pending", []))):
            state["approval_reconfirm_required"] = True

        # 转种功能下线（v0.9.99，feng 拍板：转种交 IYUU 等成熟
        # 工具）：遗留转种状态一次性丢弃——存量待定转种直接放弃，
        # 不迁移、不加种（种子本就还在 qB，IYUU 的周一流程会接
        # 管）；账本类键（links/music/adult）一字不动。在途动作
        # 里转种留下的 transfer_remove:* 条目一并清掉，不进人工
        # 复核队列。
        for key in ("pending_transfers", "transfer_ops", "done_transfers",
                    "transfer_blocked", "last_transfer_day",
                    "transfer_last_scan"):
            state.pop(key, None)
        # 暂缓区下线（v0.9.107，feng 拍板：待删清单回退到整批
        # 一键删除/取消，不再逐条确认）：approval_deferred 状态
        # 键一次性丢弃——下线时生产暂缓区为 0 条，无条目可丢；
        # 万一旧状态里有残留，也随本版直接清掉，不迁移。
        state.pop("approval_deferred", None)
        inflight_pre = state.get("inflight_actions")
        if isinstance(inflight_pre, dict):
            for action_id in [k for k in inflight_pre
                              if str(k).startswith("transfer_remove:")]:
                inflight_pre.pop(action_id, None)

        if version < 4:
            for key in ("music_album_map", "music_base_map", "adult_links"):
                mapping = state.get(key, {})
                if not isinstance(mapping, dict):
                    continue
                retained = {}
                for identity, pair in mapping.items():
                    if not isinstance(pair, dict):
                        review.append({"id": uuid.uuid4().hex, "kind": f"{key}_pair",
                                       "key": str(identity), "item": copy.deepcopy(pair),
                                       "status": "needs_review"})
                        continue
                    if key == "adult_links":
                        first, second = pair.get("lib"), pair.get("dl")
                    else:
                        first, second = pair.get("view"), pair.get("src")
                    try:
                        parse_identity_key(identity)
                        if not first or not second:
                            raise SafetyError("缺少配对路径")
                        live = [path for path in (first, second) if os.path.lexists(path)]
                        if len(live) == 2:
                            a, b = (os.lstat(path) for path in live)
                            if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                                raise SafetyError("配对两侧身份不一致")
                    except Exception as exc:
                        review.append({"id": uuid.uuid4().hex, "kind": f"{key}_pair",
                                       "key": str(identity), "item": copy.deepcopy(pair),
                                       "status": "needs_review", "reason": str(exc)[:120]})
                        continue
                    retained[identity] = pair
                state[key] = retained
            state["schema_version"] = 5

        if isinstance(state.get("adult_tail_cleanup_pending"), dict):
            state.setdefault("tail_cleanup_pending", {})
            for entry_path, info in state["adult_tail_cleanup_pending"].items():
                if isinstance(info, dict):
                    info.setdefault("entry_path", entry_path)
        inflight = state.get("inflight_actions")
        if isinstance(inflight, dict) and inflight:
            interrupted_ids = set()
            for action_id, action in inflight.items():
                if not isinstance(action, dict):
                    review.append({"id": uuid.uuid4().hex, "kind": "interrupted_action",
                                   "item": copy.deepcopy(action), "status": "needs_review"})
                    continue
                batch_items = action.get("items")
                items = batch_items if isinstance(batch_items, list) else [action.get("item", {})]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if item.get("id"):
                        interrupted_ids.add(str(item["id"]))
                    review.append({"id": uuid.uuid4().hex, "kind": "interrupted_action",
                                   "item": copy.deepcopy(item), "status": "needs_review",
                                   "action_id": str(action_id)[:120]})
            for key in ("operation_pending",):
                queued = state.get(key, [])
                if isinstance(queued, list):
                    state[key] = [p for p in queued if isinstance(p, dict)
                                  and str(p.get("id") or "") not in interrupted_ids]
            state["inflight_actions"] = {}
        elif not isinstance(inflight, dict):
            state["inflight_actions"] = {}
        # Single judgment logic (feng, 2026-12-18): the execution-engine
        # selector and all shadow-dual-run state are gone for good. Strip
        # any residue from older state so nothing can resurrect them.
        for key in ("linkage_execution_engine", "shadow_acceptance",
                    "shadow_acceptance_version", "shadow_covered_lanes",
                    "shadow_cycle_started_at", "shadow_lane_covered_at",
                    "shadow_lane_started_at", "shadow_last_compare_at",
                    "shadow_last_diff", "shadow_last_plan_digest",
                    "shadow_last_status", "shadow_mismatch",
                    "shadow_plan_mismatch", "shadow_required_lanes",
                    "shadow_zero_cycle_complete", "shadow_zero_since"):
            state.pop(key, None)
        # 统一事件记录补记（2026-12-21 信息沟通面统一，与
        # RaccoonAdult 同模型）：event_log 上线前的执行只留在
        # 审计流水里，且 approval_executed 曾写在保存之后未
        # 落盘；从审计补出最近的批准执行/取消记录，让用户能
        # 在详情页确认删过什么。只补一次（键不存在时）。
        if "delete_history" not in state:
            history = []
            for entry in state.get("audit", []) or []:
                if not isinstance(entry, dict):
                    continue
                evidence = str(entry.get("evidence") or "")
                if entry.get("action") == "approval_executed":
                    nums = dict(re.findall(r"(files|records|skipped)=(\d+)", evidence))
                    history.append({
                        "ts": float(entry.get("ts") or 0),
                        "action": "approved", "names": [],
                        "count": int(nums.get("files", 0)) + int(nums.get("records", 0)),
                        "files": int(nums.get("files", 0)),
                        "records": int(nums.get("records", 0)),
                        "skipped": int(nums.get("skipped", 0)),
                        "freed_bytes": 0})
                elif entry.get("action") == "approval_rejected":
                    match = re.search(r"(\d+) 项", evidence)
                    history.append({
                        "ts": float(entry.get("ts") or 0),
                        "action": "rejected", "names": [],
                        "count": int(match.group(1)) if match else 0,
                        "files": 0, "records": 0, "skipped": 0,
                        "freed_bytes": 0})
            state["delete_history"] = history[-20:]
        if "event_log" not in state:
            labels = {"approved": "待删已执行", "auto": "自动删除",
                      "rejected": "待删已取消"}
            events = []
            for h in state.get("delete_history", []) or []:
                parts = []
                if h.get("files"):
                    parts.append(f"删文件 {h['files']} 个")
                if h.get("records"):
                    parts.append(f"清种子记录 {h['records']} 条")
                if h.get("skipped"):
                    parts.append(f"{h['skipped']} 项转人工复核")
                if h.get("action") == "rejected" and h.get("count"):
                    parts.append(f"{h['count']} 项不删，30 天内不再进清单")
                if h.get("freed_bytes"):
                    parts.append(f"腾出 {h['freed_bytes'] / 1e9:.1f} GB")
                events.append({
                    "ts": float(h.get("ts") or 0), "kind": "delete",
                    "label": labels.get(h.get("action"), "待删处置"),
                    "detail": "，".join(parts)})
            state["event_log"] = events[-50:]
        state["schema_version"] = target_version


    def _start_background(self, target, *args):
        generation = self._generation
        thread = threading.Thread(target=self._background_entry,
                                  args=(generation, target, args), daemon=True)
        self._threads.add(thread)
        thread.start()
        return thread

    def _background_entry(self, generation, target, args):
        self._thread_local.generation = generation
        try:
            if self._task_current():
                target(*args)
        finally:
            self._threads.discard(threading.current_thread())

    def _task_current(self):
        generation = getattr(getattr(self, "_thread_local", None), "generation",
                             getattr(self, "_generation", 0))
        return not getattr(self, "_stopping", False) and generation == getattr(self, "_generation", 0)

    def _side_effects_allowed(self):
        return (self._task_current() and not self._dry_run
                and not self._state_conflict and not getattr(self, "_path_root_errors", False)
                and self._enabled)

    # MUSIC 基础库保护已退役（feng 2026-12-08 定，UNIFY-DESIGN §M）：
    # _protected_roots / _delete_target_allowed 已随保护一并删除，
    # 不再有任何受保护根；safe_remove_file 的 protected_roots 参数
    # 本身是通用机制，保留在 safety.py 里，调用点不再传它。

    def get_state(self) -> bool:
        # 双跑或旧数据迁移未完成时报告未启用，宿主据此不注册
        # 事件与定时服务，新版不与旧版同时工作。
        return bool(self._enabled
                    and not getattr(self, "_legacy_blocked", False))

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def api_linkage_unfreeze(self, confirm: bool = False):
        """人工确认后恢复批量消失熔断冻结的联动通道。"""
        frozen = self._state.get("linkage_frozen_lanes") or {}
        if not frozen:
            return {"success": True, "message": "联动通道未处于熔断状态",
                    "data": {"frozen": []}}
        if not confirm:
            return {"success": False,
                    "message": "请先核对目录搬移情况，再确认恢复联动",
                    "data": {"frozen": sorted(frozen)}}
        lanes = sorted(frozen)
        self._state["linkage_frozen_lanes"] = {}
        self._record_event("linkage_unfrozen", "联动已恢复",
                           "人工确认后恢复联动删除侦测")
        self._audit("linkage_unfrozen", "linkage",
                    f"人工恢复熔断通道：{'、'.join(lanes)}")
        self._save_state()
        return {"success": True, "message": "联动已恢复",
                "data": {"frozen": []}}

    def get_api(self) -> List[Dict[str, Any]]:
        # MP 插件 API 未声明 auth 时宿主默认 API 密钥认证；
        # 详情页按钮以登录令牌（bearer）调用，页面 POST 端点
        # 必须显式声明 auth=bear，否则 401 并触发前端退出登录
        # （2026-12-20 一键删除必现退出根因）。GET 只读端点
        # 保留默认 apikey，供 REST 诊断调用。
        # 返回信封必须恰好三键 success/message/data：原生版前端
        # 拦截器校验信封，缺键或多键判 invalid-envelope 报「服务
        # 器返回了无效响应」且吞掉 message（2026-12-21 实证）。
        # 审计测试 test_api_auth 钉住全部端点。
        return [
            {"path": "/relay_status", "endpoint": self.api_status, "methods": ["GET"],
             "summary": "浣熊状态"},
            {"path": "/relay_pending", "endpoint": self.api_pending, "methods": ["GET"],
             "summary": "待删清单（自动删除关闭时）"},
            {"path": "/relay_approve_deletes", "endpoint": self.api_approve_deletes, "methods": ["POST"], "auth": "bear",
             "summary": "批准执行待删清单"},
            {"path": "/relay_reject_deletes", "endpoint": self.api_reject_deletes, "methods": ["POST"], "auth": "bear",
             "summary": "取消待删清单（整批不删除）"},
            {"path": "/relay_audit", "endpoint": self.api_audit, "methods": ["GET"],
             "summary": "审计流水（每个动作的依据与结果）"},
            {"path": "/relay_self_check", "endpoint": self.api_self_check, "methods": ["GET"],
             "summary": "自检（部署冒烟：版本、就绪状态、账本规模）"},
            {"path": "/relay_patrol_report", "endpoint": self.api_patrol_report, "methods": ["GET"],
             "summary": "查看巡逻分类报告"},
            {"path": "/relay_patrol_pending", "endpoint": self.api_patrol_pending, "methods": ["GET"],
             "summary": "查看巡逻待删计划"},
            {"path": "/relay_patrol_select_action", "endpoint": self.api_patrol_select_action, "methods": ["POST"], "auth": "bear",
             "summary": "选择巡逻项目动作"},
            {"path": "/relay_patrol_approve", "endpoint": self.api_patrol_approve_plan, "methods": ["POST"], "auth": "bear",
             "summary": "确认执行巡逻计划"},
            {"path": "/relay_patrol_reject", "endpoint": self.api_patrol_reject_plan, "methods": ["POST"], "auth": "bear",
             "summary": "取消巡逻待删计划"},
            {"path": "/relay_patrol_orphans", "endpoint": self.api_patrol_orphans, "methods": ["GET"],
             "summary": "查看孤儿文件与空目录扫描"},
            {"path": "/relay_patrol_recover_inflight", "endpoint": self.api_patrol_recover_inflight, "methods": ["POST"], "auth": "bear",
             "summary": "人工复核恢复巡逻执行标记"},
            {"path": "/relay_linkage_unfreeze", "endpoint": self.api_linkage_unfreeze, "methods": ["POST"], "auth": "bear",
             "summary": "人工确认后恢复熔断的联动通道"},
        ]

    # RT50（v0.9.122）：设置页的账号加/删按钮与对应接口已整体
    # 删除。MP 的配置弹窗渲染器（FormRender）根本不接 events，
    # 表单里的 VBtn 没有任何点击处理，按钮是死的；账号改走纯
    # 表单字段（常备空白行，见 ui_mixin 的 get_form）。接口签名
    # 纪律：MP 把端点函数直接注册成 FastAPI 路由，def
    # api_x(self, **kwargs) 会被建成一个必填的 query 参数
    # kwargs，页面与 REST 的正常调用一律 422——端点只许无参
    # 或显式参数（带参的 POST 走 payload 字典，接页面按钮以
    # JSON body 发来的 params）。

    def api_self_check(self):
        """Read-only health report for post-deploy smoke checks
        (优化1, 2026-11-30): version, protection state, subsystem
        readiness and ledger sizes, plus a plain-language problem
        list. Healthy means the state loaded, the plugin is not in
        read-only conflict mode, and every enabled subsystem
        reports ready."""
        state = getattr(self, "_state", {}) or {}
        problems = []
        if getattr(self, "_state_conflict", False):
            problems.append("状态处于只读保护（冲突），删除类操作已暂停")
        if getattr(self, "_path_root_errors", False):
            problems.append("目录配置未通过安全检查")
        if getattr(self, "_music_enabled", False) \
                and not getattr(self, "_music_ready", False):
            problems.append("音乐联动未就绪")
        if getattr(self, "_adult_enabled", False) \
                and not getattr(self, "_adult_ready", False):
            problems.append("成人联动删除未就绪")
        return {"success": True, "message": "", "data": {
            "version": self.plugin_version,
            "enabled": bool(getattr(self, "_enabled", False)),
            "dry_run": bool(getattr(self, "_dry_run", False)),
            "state_conflict": bool(getattr(self, "_state_conflict", False)),
            "state_version": state.get("state_version", 0),
            "shard_commit_stats": state.get("shard_commit_stats", {}),
            "shard_tracking": self._shard_tracking_report(),
            "music_ready": bool(getattr(self, "_music_ready", False)),
            "adult_ready": bool(getattr(self, "_adult_ready", False)),
            "counts": {
                "links": len(state.get("links", {})),
                "music_album": len(state.get("music_album_map", {})),
                "music_base": len(state.get("music_base_map", {})),
                "adult_links": len(state.get("adult_links", {})),
            },
            "healthy": not problems,
            "problems": problems,
        }}

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled or getattr(self, "_legacy_blocked", False):
            return []
        return [{
            "id": "RaccoonLinkCleanTick",
            "name": "浣熊巡检",
            "trigger": CronTrigger.from_crontab("*/2 * * * *"),
            "func": self.tick,
            "kwargs": {},
        }]


    def stop_service(self):
        lock = getattr(self, "_state_lock", None)
        if lock is None:
            self._stopping = True
            self._generation = getattr(self, "_generation", 0) + 1
            return
        with lock:
            self._stopping = True
            self._generation += 1
            threads = list(getattr(self, "_threads", set()))
        for thread in threads:
            if thread is threading.current_thread():
                continue
            thread.join(timeout=2)

    # ============================================================
    # 工具
    # ============================================================
    # 状态存取已收口到 StateStore（评审 P2-1）：本类只留同名
    # 转发，状态格式、提交协议与调用点全部不变。
    def _state_store(self):
        store = getattr(self, "_state_store_obj", None)
        if store is None:
            store = self._state_store_obj = StateStore(self)
        return store

    def _merge_state_shards(self, raw):
        return self._state_store().merge_shards(raw)

    def _track_state_shards(self):
        return self._state_store().track_shards()

    def _shard_tracking_report(self):
        """Per-shard mutation-tracking status for the self check
        (finding 7, v0.9.114): a shard on the O(1) fast path has
        tracked=True and version == persisted_version between
        commits."""
        cells = getattr(self, "_shard_cells", {}) or {}
        versions = getattr(self, "_persisted_shard_versions", {}) or {}
        report = {}
        for name in SHARD_KEYS:
            cell = cells.get(name)
            report[name] = {
                "tracked": cell is not None,
                "version": cell.n if cell is not None else None,
                "persisted_version": versions.get(name),
            }
        return report

    def _main_projection(self, shard_digests=None):
        return self._state_store().main_projection(
            shard_digests=shard_digests)

    def _save_state(self):
        return self._state_store().save()

    def _commit_state_snapshot(self, allow_migration=False):
        return self._state_store().commit_snapshot(allow_migration)

    # 通知拼接上限：逐项拼接的长清单只发前若干行并注明总数，
    # 完整内容在插件详情页查看，避免一条通知刷屏。
    _NOTIFY_MAX_LINES = 20
    _NOTIFY_MAX_CHARS = 2000

    @classmethod
    def _notify_text(cls, text):
        text = str(text or "")
        lines = text.splitlines()
        if (len(lines) <= cls._NOTIFY_MAX_LINES
                and len(text) <= cls._NOTIFY_MAX_CHARS):
            return text
        kept = lines[:cls._NOTIFY_MAX_LINES]
        body = "\n".join(kept)
        if len(body) > cls._NOTIFY_MAX_CHARS:
            body = body[:cls._NOTIFY_MAX_CHARS].rstrip()
        return (f"{body}\n（共 {len(lines)} 行，其余已省略，"
                "请打开插件详情查看完整内容）")

    def _notify(self, title: str, text: str):
        text = self._notify_text(text)
        logger.info(f"浣熊通知 [{title}] {text}")
        if not self._notify_enabled:
            return
        try:
            self.post_message(mtype=MessageType.Plugin, title=title, text=text)
        except Exception as e:
            logger.error(f"浣熊 发送通知失败: {e}")

    def _record_event(self, kind, label, detail):
        """统一事件记录（2026-12-21 信息沟通面统一，与
        RaccoonAdult 同模型）：每个用户可见的状态变化——待删
        产生、批准/取消、执行结果、巡逻判定与处理、清死种、
        人工复核——都经这里入账一条，详情页动态区只读这份
        记录渲染，通知文案与页面同源，不再各写各的、只有
        日志没有界面。只记片名与数字，不记路径/哈希。
        调用方负责随后 _save_state 落盘。"""
        try:
            log = self._state.setdefault("event_log", [])
            now = time.time()
            if log and log[-1].get("label") == label \
                    and log[-1].get("detail") == detail \
                    and now - float(log[-1].get("ts") or 0) < 60:
                return
            log.append({"ts": now, "kind": kind, "label": label,
                        "detail": str(detail)[:200]})
            del log[:-50]
        except Exception:
            pass

    def _audit(self, action: str, target, evidence: str):
        """审计流水：每个关键动作记下「做了什么 / 对谁 / 依据什么」，滚动保留最近 300 条。
        所有交接点有据可查——任何删除、停订都能事后按这条流水对账。"""
        try:
            log = self._state.setdefault("audit", [])
            log.append({"ts": time.time(), "action": action,
                        "target": str(target)[:120], "evidence": str(evidence)[:300]})
            del log[:-300]
        except Exception:
            pass

    def _downloaders(self):
        """Return services without mutating shared downloader instances."""
        return self._gateway().downloaders()


    # ============================================================
    # 巡检主循环（每 2 分钟）
    # ============================================================
    # tick 本身不再整段持有状态锁（第三方审查 重-1）：它调用的
    # 短作业各自带 @_serialized_state，长 pass（音乐重建）改走
    # 各自的子系统 pass 锁，状态只在 _save_state 的提交瞬间短暂持锁。
    # Detect slice budget per tick: collection yields after this
    # many seconds and resumes from its cursor next tick, so no
    # lane can monopolize the 2-minute cycle (or starve patrol,
    # due operations and the sweep, which now run first).
    _DETECT_BUDGET_SECONDS = 20
    # Minimum spacing between bootstrap tree walks per lane:
    # a lane whose bootstrap finished but whose detect has
    # not run yet must never respawn the walk every tick.
    _LANE_BOOTSTRAP_MIN_INTERVAL_SECONDS = 300

    def _lane_bootstrap_wrapper(self, lane, target, ready_attr):
        try:
            target()
        except Exception:
            logger.error("浣熊 %s 联动启动失败", lane, exc_info=True)
        finally:
            running = getattr(self, "_lane_bootstrap_running", None)
            if running is not None:
                running.discard(lane)
            if getattr(self, ready_attr, False):
                done = getattr(self, "_lane_bootstrap_done", None)
                if done is not None:
                    done.add(lane)
            else:
                # Bootstrap failed: stamp the lane so the retry
                # waits a full interval instead of respawning a
                # tree walk every tick.
                with _state_guard(self):
                    self._state[lane + "_last_detect"] = time.time()

    def tick(self):
        if not self._enabled or self._stopping or self._tick_busy:
            return
        self._tick_busy = True
        try:
            # Patrol first: it runs on its own thread and must
            # never wait behind linkage detection again.
            self._schedule_patrol_if_due()
            self._refresh_links_from_history()
            # Due operations, approvals, tail cleanup and the
            # daily sweep run before detection: none of them may
            # be starved by a long detect pass.
            self._run_shared_due_operations()
            if self._auto_delete:
                # 自动处理（v0.9.108）：待批准清单里积压的条
                # 目由自动流程接管办掉，只在办完后发简洁汇总。
                self._auto_execute_approvals()
            if self._state.get("torrent_membership_pending"):
                self._retry_torrent_membership_pending()
            self._process_tail_cleanup_pending()
            if self._sweep_enabled:
                self._check_pending_verify()
                self._sweep_dead()
                self._check_pending_verify_qb()
                self._sweep_dead_qb()
            now = time.time()
            cursors = getattr(self, "_detect_cursors", None)
            if cursors is None:
                cursors = self._detect_cursors = {}
            running = getattr(self, "_lane_bootstrap_running", None)
            if running is None:
                running = self._lane_bootstrap_running = set()
            done = getattr(self, "_lane_bootstrap_done", None)
            if done is None:
                done = self._lane_bootstrap_done = set()
            bootstrap_started = getattr(
                self, "_lane_bootstrap_last_started", None)
            if bootstrap_started is None:
                bootstrap_started = self._lane_bootstrap_last_started = {}
            lanes = set()
            if self._sync_delete_enabled and (
                    "video" in cursors
                    or now - float(self._state.get("video_last_detect", 0) or 0) >= 120):
                lanes.add("video")
            for lane, enabled_flag, ready_attr, bootstrap in (
                    ("music", self._music_enabled, "_music_ready",
                     lambda: self._music_bootstrap(save=False)),
                    ("adult", self._adult_enabled, "_adult_ready",
                     self._adult_bootstrap)):
                if not enabled_flag:
                    continue
                if lane in cursors:
                    lanes.add(lane)
                    continue
                if now - float(self._state.get(lane + "_last_detect", 0) or 0) < 900:
                    continue
                if lane in done and getattr(self, ready_attr, False):
                    lanes.add(lane)
                elif lane not in running and now - float(
                        bootstrap_started.get(lane, 0) or 0) \
                        >= self._LANE_BOOTSTRAP_MIN_INTERVAL_SECONDS:
                    # Tree walks (music rebuild, adult scan) run in
                    # the background; detection for the lane starts
                    # on a later tick once bootstrap reports ready.
                    running.add(lane)
                    bootstrap_started[lane] = now
                    self._start_background(
                        self._lane_bootstrap_wrapper, lane, bootstrap,
                        ready_attr)
            if lanes:
                self._detect_shared_operations(
                    lanes=lanes,
                    budget_seconds=self._DETECT_BUDGET_SECONDS)
                # Clear the bootstrap-done marker only for lanes
                # whose detect actually ran this tick and finished
                # (no cursor left).  The former sweep discarded
                # every lane not in cursors, so an unrelated
                # lane's detect erased a just-finished bootstrap
                # marker before that lane was ever scheduled —
                # adult detect starved while its bootstrap tree
                # walk respawned every tick.
                for lane in lanes:
                    if lane not in cursors:
                        done.discard(lane)
        except Exception as e:
            logger.error(f"浣熊 巡检异常: {e}", exc_info=True)
        finally:
            self._tick_busy = False
