# -*- coding: utf-8 -*-
"""
浣熊 Raccoon —— MoviePilot V3 插件

架构（feng 定版 2026-11-23）：
- 下载与做种留在 Download（原始文件名/结构不动，种子校验永远可过）
- MP 核心以硬链接方式把文件整理进 MediaLib（飞牛索引 MediaLib，看片/删片都在那边）
- 视频整理由 MP 自己做（识别、重命名、硬链接入库），本插件不重复；
  本插件只补 MP 做不了的五件事：
  1) 转种：qB 下载完成 -> 把种子加入 TR（指 Download 原路径）校验做种 -> 移除 qB 任务
  2) 双向删除同步：任一侧文件被删 -> 延迟后同步删除另一侧孪生文件；
     库侧删除且整种文件已清 -> 连带删除 TR/qB 种子记录；删到订阅中的剧 -> 自动停订
  3) 死种清道夫：每日清理 TR/qB 中“数据不存在”的错误种子记录（先校验再清）
  4) 音乐删歌联动：专辑由 MP 整理，插件登记配对管删除同步（基础库镜像只删镜像，永不动原件）
  5) 成人整理：按番号归档 + JavDB 刮削（MP 不认成人内容）
- 全部破坏性动作与下载器写操作受 dry_run 总闸控制：dry_run=True 时只做只读检查与报告，不改文件、不改订阅、不写下载器。
"""
import copy
import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Dict, List, Optional

from apscheduler.triggers.cron import CronTrigger

from app.db.oper.transferhistory import TransferHistoryOper
from app.schemas.types import MessageType, SystemConfigKey
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper

from .adult import ADULT_SUBTITLE_EXTS, ADULT_VIDEO_EXTS, adult_code_of, atomic_write_bytes, atomic_write_text, fallback_meta_from_name, serialize_nfo
from .javdb import (JavDBAuthError, JavDBClient, JavDBError, JavDBNetworkError,
                   JavDBOutcomeKind, JavDBProtocolError, JavDBRateLimitError,
                   pick_actor_avatar)
from .facedetect import detect_faces
from .metadata import (CoverFetchError, MetadataError, ave_bigcover_urls,
                      build_poster, dmm_cid_candidates, dmm_image_url,
                      jacket_acceptable, parse_ave_detail, portrait_acceptable,
                      poster_anchor, safe_fetch_cover)
from .safety import (SafetyError, cleanup_empty_dirs, is_within, parse_identity_key,
                    safe_remove_file, validate_directory_pair, validate_path,
                    verify_written_file)

STATE_KEY = "raccoon_state_v2"


class _CommitRetry(Exception):
    """A state snapshot raced a concurrent mutation; retry the
    commit instead of freezing into conflict mode (review 重-1)."""

# 状态分片（优化2，2026-11-30）：三个大账本单独存 plugindata 行，
# 主状态只留小状态 + 分片清单（_shards: 名称→内容摘要）。生产实测
# 整体状态约 30MB，其中 music_base_map 独占约 25MB——不分片时
# 每次保存都要整包深拷贝并重写 30MB。分片后：保存只写真正变了的
# 分片，没变的大账本零成本；主状态回到 1MB 以内。
SHARD_KEYS = ("music_base_map", "music_album_map", "links")


def _shard_key(name):
    return f"{STATE_KEY}_shard_{name}"


def _digest_or_none(value):
    return _state_digest(value) if isinstance(value, dict) else None

from .adult_cover_mixin import AdultCoverMixin
from .adult_mixin import AdultMixin
from .adult_scrape_mixin import AdultScrapeMixin
from .linkage_mixin import LinkageMixin
from .music_mixin import MusicMixin
from .transfer_mixin import TransferMixin
from .ui_mixin import UIMixin
from .common import (FALLBACK_RETRY_SECONDS, MEDIA_EXTS, PLOT_RETRY_DELAYS,
                     _PREFETCH_UNSET, _is_media, _serialized_state,
                     _state_digest, _state_value_type_ok)


class Raccoon(UIMixin, TransferMixin, AdultMixin, AdultScrapeMixin,
              AdultCoverMixin, MusicMixin, LinkageMixin, _PluginBase):
    plugin_name = "浣熊"
    plugin_desc = "qBit 转移TR 做种、删片删歌腾空间、清死种、成人刮削入库，一手包办。适配飞牛影视。"
    plugin_icon = "raccoon.png"
    plugin_version = "0.9.96"
    plugin_author = "feng & Muse"
    author_url = ""
    plugin_config_prefix = "raccoon_"
    plugin_order = 50
    auth_level = 1

    # ---------------- 配置 ----------------
    _enabled = False
    _dry_run = True
    _auto_delete = False
    _notify_enabled = True
    _transfer_enabled = True
    _sync_delete_enabled = True
    _sweep_enabled = True
    _delete_delay_minutes = 60
    _transfer_mode = "now"
    _transfer_run_once = False
    _video_directory_pick = ""
    _music_directory_pick = ""
    _download_root = ""
    _library_root = ""
    _music_download_root = ""
    _music_library_root = ""
    _music_base_root = ""
    _adult_download_root = ""
    _adult_library_root = ""
    _adult_enabled = False
    _adult_run_once = False
    _adult_javdb_user = ""
    _adult_javdb_password = ""
    _adult_javdb_accounts = []
    _adult_clients = None
    _adult_current_user = None
    _adult_rr_cursor = 0
    _adult_api_last_by = None
    _adult_scrape_busy = False
    _adult_ready = False
    _adult_org_busy = False
    _adult_det_busy = False
    _adult_client = None
    _ADULT_VIDEO_EXTS = ADULT_VIDEO_EXTS
    _ADULT_SUBTITLE_EXTS = ADULT_SUBTITLE_EXTS
    _music_enabled = False
    _bt_backup = "/BT_backup"

    # ---------------- 运行时 ----------------
    _lock = None
    _state_lock = None
    _state: Dict[str, Any] = {}
    _tick_busy = False
    _music_ready = False
    _music_org_busy = False
    _music_det_busy = False
    _music_album_map: Dict[str, Any] = {}
    _music_base_map: Dict[str, Any] = {}
    _state_conflict = False
    _persisted_digest = None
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

    def _mp_directory_roots(self):
        """从 MP 的「设定 - 目录」解析视频/音乐目录。

        用户在设置页「目录」组选了条目就用选的；没选走自动：
        音乐取媒体类型为「音乐」的那条，视频取其余带下载/媒体
        库路径的第一条。读不到时返回 {}，由 init_plugin 回退
        到旧配置值。
        """
        entries = self._mp_directory_entries()
        if not entries:
            return {}
        music_auto = None
        video_auto = None
        for entry in entries:
            if entry["media_type"] == "音乐":
                music_auto = (entry["download_path"], entry["library_path"])
            elif video_auto is None:
                video_auto = (entry["download_path"], entry["library_path"])

        out = {}
        video = (self._resolve_directory_pick(
            getattr(self, "_video_directory_pick", "")) or video_auto)
        music = (self._resolve_directory_pick(
            getattr(self, "_music_directory_pick", "")) or music_auto)
        if video:
            out["video"] = video
        if music:
            out["music"] = music
        return out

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
        nothing is picked — adult organizing then stays off
        until a directory is chosen."""
        pair = self._resolve_directory_pick(
            str(config.get("adult_directory") or "").strip())
        return pair or ("", "")

    def _linkage_missing_kinds(self, n_links_live=0, n_albums_live=0):
        """视频/音乐联动依赖 MP 本身的整理配置：MP 按「目录」设置把
        下载目录的文件整理进媒体库、形成配对，联动才有对象。对应
        种类的整理目录没配、且账上还没有任何实存配对时判为缺配置，
        供简介页状态行提醒用户（feng 2026-11-30 指示）。"""
        roots = self._mp_directory_roots()
        missing = []
        if (self._sync_delete_enabled and "video" not in roots
                and not n_links_live):
            missing.append("视频")
        if (getattr(self, "_music_enabled", False)
                and "music" not in roots and not n_albums_live):
            missing.append("音乐")
        return missing

    @staticmethod
    def _adult_account_rows(config):
        """The stored extra-account rows, exactly as saved: one
        (user, password) pair per row, blanks included. This is
        the ONE row-reading rule (review jian-3): the rotation
        pool builder and the settings form both read through it,
        so what the page shows is always what rotates. A stored
        list under adult_javdb_accounts takes precedence; flat
        field pairs (adult_acc_user_<i> / adult_acc_pass_<i>,
        i = 0, 1, 2, ...) are read until the first missing index."""
        raw = config.get("adult_javdb_accounts")
        if isinstance(raw, list):
            return [(str(item.get("user") or ""),
                     str(item.get("password") or ""))
                    for item in raw if isinstance(item, dict)]
        rows = []
        index = 0
        while index <= 50:
            user = config.get(f"adult_acc_user_{index}")
            if user is None:
                break
            rows.append((str(user),
                         str(config.get(f"adult_acc_pass_{index}") or "")))
            index += 1
        return rows

    @staticmethod
    def _adult_accounts_from_config(config):
        """Extra rotation accounts from the saved config: the
        complete rows of _adult_account_rows (blank user or blank
        password rows are page placeholders, not accounts)."""
        accounts = []
        for user, password in Raccoon._adult_account_rows(config):
            user = user.strip()
            if user and password:
                accounts.append({"user": user, "password": password})
        return accounts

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
        self._adult_pass_lock = \
            getattr(self, "_adult_pass_lock", None) or threading.RLock()
        self._music_pass_lock = \
            getattr(self, "_music_pass_lock", None) or threading.RLock()
        with self._state_lock:
            self._generation = getattr(self, "_generation", 0) + 1
            self._stopping = False
            self._threads = set()
            self._thread_local = threading.local()
            self._tick_busy = False
            self._music_ready = False
            self._adult_ready = False
            self._music_org_busy = self._music_det_busy = False
            self._adult_org_busy = self._adult_det_busy = self._adult_scrape_busy = False
            self._adult_client = None

            config = config or {}
            self._enabled = bool(config.get("enabled"))
            self._dry_run = bool(config.get("dry_run", True))
            self._auto_delete = bool(config.get("auto_delete", False))
            self._notify_enabled = bool(config.get("notify", True))
            self._transfer_enabled = bool(config.get("transfer_enabled", True))
            self._sync_delete_enabled = bool(config.get("sync_delete_enabled", True))
            self._sweep_enabled = bool(config.get("sweep_enabled", True))
            try:
                self._delete_delay_minutes = min(1440, max(1, int(config.get("delete_delay_minutes", 60))))
            except Exception:
                self._delete_delay_minutes = 60
            _tm = str(config.get("transfer_mode") or "now")
            self._transfer_mode = _tm if _tm in ("now", "daily", "weekly") else "now"
            # qB 的 BT_backup 目录可配（审查 P1-3）：默认 /BT_backup
            # 是作者本机布局，其他部署 qB 的种子目录不在这里时，
            # 在设置页改成实际路径；留空回默认。
            self._bt_backup = str(
                config.get("bt_backup_path") or "").strip() or "/BT_backup"
            self._transfer_run_once = bool(config.get("transfer_run_once", False))
            self._approve_once = bool(config.get("approve_deletes_once", False))
            self._approve_confirmation = str(config.get("approve_confirmation") or "").strip()
            self._reject_once = bool(config.get("reject_deletes_once", False))
            self._reject_confirmation = str(config.get("reject_confirmation") or "").strip()

            # 视频/音乐目录来自 MP「设定 - 目录」：设置页「目录」组
            # 选了条目用选的，没选走自动匹配；MP 读不到时回退旧配置
            # 值。音乐基础库固定为音乐下载目录下的 MUSIC 子目录。
            self._video_directory_pick = str(config.get("video_directory") or "").strip()
            self._music_directory_pick = str(config.get("music_directory") or "").strip()
            mp_dirs = self._mp_directory_roots()
            self._download_root, self._library_root = mp_dirs.get("video", (
                str(config.get("download_root") or "").strip(),
                str(config.get("library_root") or "").strip()))
            self._music_download_root, self._music_library_root = mp_dirs.get("music", (
                str(config.get("music_download_root") or "").strip(),
                str(config.get("music_library_root") or "").strip()))
            self._music_base_root = (os.path.join(self._music_download_root, "MUSIC")
                                     if self._music_download_root else "")
            logger.info(
                "浣熊 目录来源：%s；视频 %s → %s；音乐 %s → %s；音乐基础库 %s",
                "MP 设定-目录" if mp_dirs else "插件旧配置（MP 目录未读到）",
                self._download_root, self._library_root,
                self._music_download_root, self._music_library_root,
                self._music_base_root)
            self._music_enabled = bool(config.get("music_enabled", False))
            (self._adult_download_root,
             self._adult_library_root) = self._resolve_adult_roots(config)
            self._adult_enabled = bool(config.get("adult_enabled", False))
            self._adult_run_once = bool(config.get("adult_run_once", False))
            self._adult_javdb_user = str(config.get("adult_javdb_user") or "").strip()
            self._adult_javdb_password = str(config.get("adult_javdb_password") or "")
            self._adult_javdb_accounts = \
                self._adult_accounts_from_config(config)
            self._adult_clients = {}
            self._adult_current_user = None
            self._adult_rr_cursor = 0
            self._adult_api_last_by = {}
            self._adult_client = None

            self._path_root_errors = False
            self._protected_music_root = ""
            try:
                roots = [self._download_root, self._library_root,
                         self._music_download_root, self._music_library_root,
                         self._adult_download_root, self._adult_library_root]
                roots = [os.path.realpath(os.path.abspath(os.path.expanduser(path)))
                         for path in roots if path]
                overlap = any(a == b or is_within(a, b, include_root=False)
                              or is_within(b, a, include_root=False)
                              for index, a in enumerate(roots) for b in roots[index + 1:])
                if overlap:
                    raise SafetyError("视频、音乐、成人配置根目录不能相互重叠")
                raw_base = os.path.expanduser(self._music_base_root) if self._music_base_root else ""
                raw_music = os.path.expanduser(self._music_download_root) if self._music_download_root else ""
                if raw_base and (not os.path.isabs(raw_base) or not os.path.isabs(raw_music)):
                    raise SafetyError("音乐基础库和音乐下载目录必须使用绝对路径")
                if raw_base and os.path.normcase(os.path.realpath(raw_base)) != os.path.normcase(os.path.abspath(raw_base)):
                    raise SafetyError("音乐基础库目录不能经过符号链接或路径别名")
                base = os.path.realpath(os.path.abspath(raw_base)) if raw_base else ""
                music_root = os.path.realpath(os.path.abspath(raw_music)) if raw_music else ""
                if base:
                    if not music_root or not is_within(base, music_root, include_root=False):
                        raise SafetyError("音乐基础库必须位于音乐下载目录内且不能等于其根目录")
                    self._protected_music_root = base
            except Exception as e:
                self._path_root_errors = True
                self._protected_music_root = ""
                logger.error(f"浣熊 配置目录边界校验失败，暂停破坏性动作: {type(e).__name__}")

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
                ("links", {}), ("pending_deletes", []), ("pending_transfers", {}),
                ("transfer_ops", {}), ("done_transfers", {}), ("sub_paused", []),
                ("last_sweep", ""), ("hist_seen", []), ("pending_verify", {}),
                ("verified_ok", {}), ("pending_verify_qb", {}), ("last_sweep_qb", ""),
                ("transfer_blocked", {}), ("pending_approval", []), ("legacy_pending_review", []),
                ("audit", []), ("last_approval_notify", 0), ("sweep_rejected", {}),
                ("last_transfer_day", ""), ("music_pending", []), ("music_rejected", {}),
                ("tail_cleanup_pending", {}), ("records_kept_audit_at", {}),
                ("music_last_detect", 0), ("music_album_map", {}), ("music_base_map", {}),
                ("music_tree_fingerprint", ""), ("music_last_full_rebuild", 0),
                ("adult_done", {}), ("adult_failed", {}), ("adult_links", {}), ("adult_pending", []),
                ("adult_rejected", {}), ("adult_tail_cleanup_pending", {}),
                ("adult_recent", []), ("adult_last_organize", 0),
                ("adult_last_detect", 0), ("adult_scrape_failed", {}), ("adult_last_scrape", 0),
                ("adult_scrape_global_retry_at", 0),
                ("record_pending_review", []), ("inflight_actions", {}), ("state_version", 0),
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
            # Compare the persisted main row against the main-row
            # projection of the migrated in-memory state: equal
            # means nothing to write (steady sharded layout), any
            # difference — defaults filled, migration applied, or a
            # legacy unsharded blob — needs one commit.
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
            f"转种 {_onoff(self._transfer_enabled)}，删片联动 {_onoff(self._sync_delete_enabled)}，"
            f"清死种 {_onoff(self._sweep_enabled)}，自动删除 {_onoff(self._auto_delete)}，"
            f"删除延迟 {self._delete_delay_minutes} 分钟，映射 {len(self._state.get('links', {}))} 条，"
            f"音乐联动 {_onoff(self._music_enabled)}，成人整理 {_onoff(self._adult_enabled)}，"
            f"状态 {'冲突/只读安全模式' if self._state_conflict else '正常'}"
        )
        if self._state.get("legacy_pending_review"):
            self._notify("浣熊 · 旧待办需复核",
                         f"升级后隔离了 {len(self._state['legacy_pending_review'])} 条旧删除/审批待办；"
                         "它们不会自动执行，请检查后重新确认。")
        if self._enabled and not self._dry_run:
            self._start_background(self._process_tail_cleanup_pending)
        jobs_allowed = self._enabled and not self._dry_run and not self._state_conflict
        if jobs_allowed and self._transfer_enabled and self._transfer_run_once:
            self._start_background(self._transfer_job_entry)
        if jobs_allowed and self._approve_once:
            self._start_background(self._approval_job_entry, True, self._approve_confirmation)
        if jobs_allowed and self._reject_once:
            self._start_background(self._approval_job_entry, False, self._reject_confirmation)
        if jobs_allowed and self._music_enabled:
            self._start_background(self._music_bootstrap)
        if jobs_allowed and self._adult_enabled:
            self._start_background(self._adult_bootstrap)
        if jobs_allowed and self._adult_enabled and self._adult_run_once:
            self._start_background(self._adult_job_entry)
        if jobs_allowed and self._adult_enabled:
            self._start_background(self._adult_scrape_job_entry)

    def _migrate_state(self, state):
        version = state.get("schema_version", 0)
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = -1
        target_version = 4
        if version < 0 or version > target_version:
            raise SafetyError("状态版本无效或来自更高版本，不能降级迁移")
        state.pop("adult_api_token", None)
        review = state.get("legacy_pending_review")
        if not isinstance(review, list):
            review = []
            state["legacy_pending_review"] = review
        # Any pre-target state gets its pending queues quarantined
        # for manual review (migration-period conservatism). The old
        # condition `version < 3 or version >= 3 and version <
        # target_version` was just this, spelled redundantly
        # (review 主-8).
        if version < target_version:
            for key in ("pending_deletes", "pending_approval", "music_pending", "adult_pending"):
                old = state.get(key, [])
                if isinstance(old, list):
                    for item in old:
                        if not isinstance(item, dict):
                            review.append({"id": uuid.uuid4().hex, "kind": key,
                                           "item": copy.deepcopy(item), "status": "needs_review"})
                            continue
                        review.append({"id": uuid.uuid4().hex, "kind": key,
                                       "item": copy.deepcopy(item), "status": "needs_review"})
                state[key] = []

        transfers = state.get("transfer_ops")
        if not isinstance(transfers, dict):
            transfers = {}
            state["transfer_ops"] = transfers
        old_pending = state.get("pending_transfers", {})
        if isinstance(old_pending, dict):
            for thash, item in list(old_pending.items()):
                if thash not in transfers and isinstance(item, dict):
                    transfers[thash] = {**copy.deepcopy(item), "phase": "tr_checking",
                                        "legacy": True}
            state["pending_transfers"] = copy.deepcopy(transfers)
        blocked = state.get("transfer_blocked", {})
        if isinstance(blocked, dict):
            for thash, item in blocked.items():
                if isinstance(item, dict):
                    item.setdefault("reason", "legacy_blocked")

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
            state["schema_version"] = 4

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
            for key in ("pending_deletes", "adult_pending", "music_pending", "pending_approval"):
                queued = state.get(key, [])
                if isinstance(queued, list):
                    state[key] = [p for p in queued if isinstance(p, dict)
                                  and str(p.get("id") or "") not in interrupted_ids]
            state["inflight_actions"] = {}
        elif not isinstance(inflight, dict):
            state["inflight_actions"] = {}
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

    def _protected_roots(self):
        base = getattr(self, "_protected_music_root", "") or getattr(self, "_music_base_root", "")
        return [base] if base else []

    def _delete_target_allowed(self, path):
        return not any(is_within(path, root) for root in self._protected_roots())

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/relay_status", "endpoint": self.api_status, "methods": ["GET"],
             "summary": "浣熊状态"},
            {"path": "/relay_pending", "endpoint": self.api_pending, "methods": ["GET"],
             "summary": "待删清单（自动删除关闭时）"},
            {"path": "/relay_approve_deletes", "endpoint": self.api_approve_deletes, "methods": ["POST"],
             "summary": "批准执行待删清单"},
            {"path": "/relay_reject_deletes", "endpoint": self.api_reject_deletes, "methods": ["POST"],
             "summary": "驳回待删清单（不删除）"},
            {"path": "/relay_audit", "endpoint": self.api_audit, "methods": ["GET"],
             "summary": "审计流水（每个动作的依据与结果）"},
            {"path": "/relay_self_check", "endpoint": self.api_self_check, "methods": ["GET"],
             "summary": "自检（部署冒烟：版本、就绪状态、账本规模）"},
            {"path": "/account_add", "endpoint": self.api_account_add, "methods": ["POST"],
             "summary": "轮巡账号加一行（设置页加号按钮）"},
            {"path": "/account_remove", "endpoint": self.api_account_remove, "methods": ["POST"],
             "summary": "轮巡账号删一行（设置页删除按钮）"},
        ]

    def _adult_rewrite_account_rows(self, config):
        """Persist config after an account-row change and apply
        it to the live instance: the pool is re-read from the
        rows and every cached JavDB client is dropped, so the
        next scrape rebuilds clients from the new account set."""
        self.update_config(config)
        self._adult_javdb_accounts = \
            self._adult_accounts_from_config(config)
        self._adult_clients = {}
        self._adult_client = None
        self._adult_current_user = None

    def _adult_store_account_rows(self, config, rows):
        """Write rotation rows back as flat keys ONLY and persist
        (review P1-4). _adult_account_rows prefers a stored
        adult_javdb_accounts list over the flat keys, so a config
        still carrying that legacy key (pre-v0.9.86 shape) made
        the add/remove buttons write flat keys nobody ever read
        back — the row change silently vanished. Normalizing
        through _adult_account_rows on the way in and dropping
        the legacy key on the way out keeps exactly one shape:
        what the buttons write is what the pool reads."""
        config.pop("adult_javdb_accounts", None)
        index = 0
        while f"adult_acc_user_{index}" in config:
            if index >= len(rows):
                config.pop(f"adult_acc_user_{index}", None)
                config.pop(f"adult_acc_pass_{index}", None)
            index += 1
        for pos, (user, password) in enumerate(rows):
            config[f"adult_acc_user_{pos}"] = user
            config[f"adult_acc_pass_{pos}"] = password
        self._adult_rewrite_account_rows(config)

    def api_account_add(self, **kwargs):
        """Settings-page ＋ button: append one blank extra-account
        row to the saved config. The settings form renders one
        row per adult_acc_user_<i> key, so the new row appears
        when the settings page is reopened."""
        config = dict(self.get_config() or {})
        rows = list(self._adult_account_rows(config))
        if len(rows) > 50:
            return {"success": False, "message": "账号行数已达上限"}
        rows.append(("", ""))
        self._adult_store_account_rows(config, rows)
        return {"success": True,
                "message": "已添加一行空白账号，重新打开设置即可填写"}

    def api_account_remove(self, **kwargs):
        """Settings-page delete button for one extra-account row:
        remove that row from the saved config and renumber the
        rows after it."""
        try:
            index = int(kwargs.get("index"))
        except (TypeError, ValueError):
            return {"success": False, "message": "行号无效"}
        config = dict(self.get_config() or {})
        rows = list(self._adult_account_rows(config))
        if index < 0 or index >= len(rows):
            return {"success": False, "message": "行号超出范围"}
        rows.pop(index)
        self._adult_store_account_rows(config, rows)
        return {"success": True, "message": "已删除该行账号"}

    def api_self_check(self, **kwargs):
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
            problems.append("成人整理未就绪")
        # qB 种子备份目录可读性（审查 P1-3）：转种要去这个目录
        # 取 .torrent 文件，目录不可读时转种会静默跳过。只在
        # init_plugin 已把配置落到实例上时才判问题——裸实例
        # （单元测试）没有配置可校验。
        bt_backup = str(getattr(self, "_bt_backup", "") or "/BT_backup")
        try:
            bt_readable = os.path.isdir(bt_backup) \
                and os.access(bt_backup, os.R_OK)
        except Exception:
            bt_readable = False
        if getattr(self, "_transfer_enabled", False) and not bt_readable \
                and "_bt_backup" in vars(self):
            problems.append("qB 种子备份目录不可读，转种取不到种子文件")
        return {"success": True, "data": {
            "version": self.plugin_version,
            "enabled": bool(getattr(self, "_enabled", False)),
            "dry_run": bool(getattr(self, "_dry_run", False)),
            "state_conflict": bool(getattr(self, "_state_conflict", False)),
            "state_version": state.get("state_version", 0),
            "music_ready": bool(getattr(self, "_music_ready", False)),
            "adult_ready": bool(getattr(self, "_adult_ready", False)),
            "scrape_configured": bool(self._adult_scrape_configured()),
            "bt_backup_path": bt_backup,
            "bt_backup_readable": bool(bt_readable),
            "counts": {
                "links": len(state.get("links", {})),
                "music_album": len(state.get("music_album_map", {})),
                "music_base": len(state.get("music_base_map", {})),
                "adult_links": len(state.get("adult_links", {})),
                "adult_done": len(state.get("adult_done", {})),
            },
            "healthy": not problems,
            "problems": problems,
        }}

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        return [{
            "id": "RaccoonTick",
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
    def _merge_state_shards(self, raw):
        """Load helper for the sharded layout: fold the ledger rows
        back into the in-memory state and record each shard row's
        persisted digest in self._persisted_shard_digests.

        Legacy blobs (no _shards manifest) carry the ledgers inline;
        they are returned as-is and the first commit migrates them.
        A shard whose digest differs from the manifest means the
        previous commit was torn (shards written, main not): the
        shard row is a complete self-consistent value and the disk
        checks arbitrate the ledgers anyway, so it wins and we log
        it instead of freezing into conflict mode.
        """
        self._persisted_shard_digests = {}
        if not isinstance(raw, dict):
            return raw
        manifest = raw.get("_shards")
        if not isinstance(manifest, dict):
            return raw
        merged = dict(raw)
        for name in SHARD_KEYS:
            stored = None
            try:
                stored = self.get_data(_shard_key(name))
            except Exception:
                stored = None
            if isinstance(stored, dict):
                actual = _state_digest(stored)
                if actual != manifest.get(name):
                    logger.warning(
                        f"浣熊 状态分片 {name} 与主状态清单不一致"
                        "（上次保存未完整落盘），以分片内容为准继续")
                merged[name] = stored
                self._persisted_shard_digests[name] = actual
            else:
                self._persisted_shard_digests[name] = None
        return merged

    def _main_projection(self, shard_digests=None):
        """The main-row snapshot for the current in-memory state:
        everything except the sharded ledgers, plus the manifest.
        During a commit the manifest digests come from the caller
        (computed from the shard snapshots themselves, review
        P0-1); standalone callers get live-state digests."""
        projection = {key: copy.deepcopy(value)
                      for key, value in self._state.items()
                      if key not in SHARD_KEYS}
        if shard_digests is None:
            shard_digests = {
                name: _digest_or_none(self._state.get(name))
                for name in SHARD_KEYS}
        projection["_shards"] = dict(shard_digests)
        return projection

    def _save_state(self):
        return self._commit_state_snapshot(allow_migration=False)

    def _commit_state_snapshot(self, allow_migration=False):
        # 长 pass 移出状态锁后（重-1），提交偶尔会撞上某个字典
        # 正在被改的瞬间——那是短暂竞态，重试几次即可，不该
        # 直接冻进冲突模式。
        for _attempt in range(3):
            try:
                return self._commit_state_once(allow_migration)
            except _CommitRetry:
                time.sleep(0.05)
        self._state_conflict = True
        logger.error("浣熊 保存状态连续遇到并发修改，暂停破坏性操作")
        return False

    def _commit_state_once(self, allow_migration=False):
        lock = getattr(self, "_state_lock", None)
        if lock is None or self._state_conflict:
            return False
        if not allow_migration and (not self._task_current() or not self._enabled):
            return False
        if self._dry_run and not allow_migration:
            return True
        with lock:
            old_version = int(self._state.get("state_version", 0))
            old_persisted_digest = self._persisted_digest
            old_shard_digests = dict(
                getattr(self, "_persisted_shard_digests", {}) or {})
            try:
                persisted = self.get_data(STATE_KEY)
                if _state_digest(persisted) != old_persisted_digest:
                    self._state_conflict = True
                    logger.error("浣熊 检测到状态被外部修改，拒绝覆盖并暂停破坏性操作")
                    return False
                # Shards first, main last: a crash between them is
                # the torn-commit case the loader accepts. A shard
                # is only rewritten when its content changed; before
                # overwriting one, verify the row still holds what
                # we last persisted (external-modification guard).
                # Snapshot BEFORE digest (review P0-1): each shard
                # is deep-copied first and the digest is taken from
                # the copy itself, never from the live dict. The old
                # order (digest the live dict, then deepcopy) let a
                # lock-free pass mutate a shard between the two
                # steps, pairing a digest with different content —
                # the next commit then mistook its own write for an
                # external modification and froze into conflict
                # mode. Deepcopy, digest and writes all happen
                # under the state lock here, so a recorded digest
                # always describes the exact value persisted; a
                # mutation racing the deepcopy either lands inside
                # the snapshot or stays in memory for the next
                # commit — never in between.
                shard_snaps = {}
                shard_writes = {}
                for name in SHARD_KEYS:
                    snap = copy.deepcopy(self._state.get(name))
                    snap_digest = _digest_or_none(snap)
                    shard_snaps[name] = snap_digest
                    if snap_digest == old_shard_digests.get(name):
                        continue
                    stored_digest = _digest_or_none(
                        self.get_data(_shard_key(name)))
                    if stored_digest != old_shard_digests.get(name):
                        self._state_conflict = True
                        logger.error(
                            f"浣熊 检测到状态分片 {name} 被外部修改，"
                            "拒绝覆盖并暂停破坏性操作")
                        return False
                    shard_writes[name] = (snap, snap_digest)
                for name, (snap, _digest) in shard_writes.items():
                    self.save_data(_shard_key(name), snap)
                self._state["state_version"] = old_version + 1
                snapshot = self._main_projection(shard_digests=shard_snaps)
                self.save_data(STATE_KEY, snapshot)
                self._persisted_digest = _state_digest(snapshot)
                self._persisted_shard_digests = dict(shard_snaps)
                return True
            except RuntimeError:
                # 快照/摘要进行中字典被并发改动（重-1 的配套）：
                # 还原版本与摘要后交给外层重试，不算冲突。
                self._state["state_version"] = old_version
                self._persisted_digest = old_persisted_digest
                self._persisted_shard_digests = old_shard_digests
                raise _CommitRetry()
            except Exception as e:
                self._state["state_version"] = old_version
                self._persisted_digest = old_persisted_digest
                self._persisted_shard_digests = old_shard_digests
                self._state_conflict = True
                logger.error(f"浣熊 保存状态失败，暂停破坏性操作: {e}")
                return False

    def _notify(self, title: str, text: str):
        logger.info(f"浣熊通知 [{title}] {text}")
        if not self._notify_enabled:
            return
        try:
            self.post_message(mtype=MessageType.Plugin, title=title, text=text)
        except Exception as e:
            logger.error(f"浣熊 发送通知失败: {e}")

    def _audit(self, action: str, target, evidence: str):
        """审计流水：每个关键动作记下「做了什么 / 对谁 / 依据什么」，滚动保留最近 300 条。
        所有交接点有据可查——任何删除、转种、停订都能事后按这条流水对账。"""
        try:
            log = self._state.setdefault("audit", [])
            log.append({"ts": time.time(), "action": action,
                        "target": str(target)[:120], "evidence": str(evidence)[:300]})
            del log[:-300]
        except Exception:
            pass

    def _downloaders(self):
        """Return services without mutating shared downloader instances."""
        from app.sdk.services import DownloaderHelper
        qb_name = tr_name = None
        qb_inst = tr_inst = None
        try:
            helper = DownloaderHelper()
            for name, cfg in (helper.get_configs() or {}).items():
                ctype = str(self._tget(cfg, "type", default="") or "").lower()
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


    # ============================================================
    # 巡检主循环（每 2 分钟）
    # ============================================================
    # tick 本身不再整段持有状态锁（第三方审查 重-1）：它调用的
    # 短作业各自带 @_serialized_state，长 pass（刮削/整理/音乐
    # 重建）改走各自的子系统 pass 锁，状态只在 _save_state 的
    # 提交瞬间短暂持锁。
    def tick(self):
        if not self._enabled or self._stopping or self._tick_busy:
            return
        self._tick_busy = True
        try:
            self._refresh_links_from_history()
            if self._sync_delete_enabled:
                self._detect_deletions()
                self._execute_pending_deletes()
            if self._transfer_enabled:
                if self._transfer_due():
                    self._state["last_transfer_day"] = time.strftime("%Y-%m-%d")
                    self._save_state()
                    self._scan_transfers()
                self._check_pending_transfers()
                self._recheck_blocked_transfers()
            self._process_tail_cleanup_pending()
            if self._sweep_enabled:
                self._check_pending_verify()
                self._sweep_dead()
                self._check_pending_verify_qb()
                self._sweep_dead_qb()
            if self._music_enabled and self._music_ready:
                _now = time.time()
                if _now - float(self._state.get("music_last_detect", 0)) >= 900:
                    self._start_background(self._music_detect)
                self._music_execute_pendings()
            if self._adult_enabled and self._adult_ready:
                _now = time.time()
                if _now - float(self._state.get("adult_last_organize", 0)) >= 600:
                    self._start_background(self._adult_organize_pass)
                if _now - float(self._state.get("adult_last_detect", 0)) >= 900:
                    self._start_background(self._adult_detect)
                self._adult_execute_pendings()
                if _now - float(self._state.get("adult_last_scrape", 0)) >= 900:
                    self._start_background(self._adult_scrape_pass)
        except Exception as e:
            logger.error(f"浣熊 巡检异常: {e}", exc_info=True)
        finally:
            self._tick_busy = False

