# -*- coding: utf-8 -*-
"""
浣熊成人刮削 RaccoonAdult —— MoviePilot V3 插件

架构（2026-12-02 功能收敛版）：
- 下载与做种留在 Download（原始文件名/结构不动，种子校验永远可过）
- 成人整理：按番号归档 + JavDB 刮削（MP 不认成人内容），硬链接入库
- 成人联动删除：成人库或下载目录一侧被删后，延迟删除另一侧孪生
  文件；确认条目文件全不在后清理对应的 TR/qB 种子记录（只删记录
  不删文件），整流按「当前全量文件映射 + 磁盘实况」fail-closed 核验
- 视频删片联动、音乐删歌联动、死种清道夫已于本版下线（v0.9.120
  之前的功能收敛，feng 拍板：聚焦成人刮削主线）
- 全部破坏性动作与下载器写操作受安全总闸控制：插件未启用、
  状态冲突或目录校验未过时一律只读，不改文件、不写下载器。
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

from .adult import ADULT_SUBTITLE_EXTS, ADULT_VIDEO_EXTS
# JavDBError / JavDBNetworkError / JavDBOutcomeKind /
# JavDBRateLimitError 是包的对外面（测试与外部经包命名空间取用），
# 即使本文件内不直接引用也以冗余别名形式显式再导出
# （评审 P2-2 清理时的例外）。
from .javdb import (JavDBError as JavDBError,
                    JavDBNetworkError as JavDBNetworkError,
                    JavDBOutcomeKind as JavDBOutcomeKind,
                    JavDBRateLimitError as JavDBRateLimitError)
from .safety import SafetyError, is_within, parse_identity_key

# 状态常量与提交协议已收口到 state_store.StateStore（评审
# P2-1）；此处再导出，保持包级名称不变（测试经包命名空间取用）。
from .state_store import (STATE_KEY as STATE_KEY,
                          StateStore,
                          _CommitRetry as _CommitRetry)

from .adult_cover_mixin import AdultCoverMixin
from .adult_mixin import AdultMixin
from .adult_scrape_mixin import AdultScrapeMixin
from .linkage_mixin import LinkageMixin
from .mediaprofile import normalize_profile
from .transfer_mixin import TransferMixin
from .ui_mixin import UIMixin
from .common import (MEDIA_EXTS as MEDIA_EXTS,
                     PLOT_RETRY_DELAYS as PLOT_RETRY_DELAYS,
                     _state_digest, _state_value_type_ok)


class RaccoonAdult(UIMixin, TransferMixin, AdultMixin, AdultScrapeMixin,
              AdultCoverMixin, LinkageMixin, _PluginBase):
    plugin_name = "浣熊成人刮削"
    plugin_desc = "成人内容自动刮削入库，支持飞牛、Emby、绿联"
    plugin_icon = "raccoonadult.png"
    plugin_version = "0.1.10"
    plugin_author = "feng & Muse"
    author_url = ""
    plugin_config_prefix = "raccoonadult_"
    plugin_order = 50
    auth_level = 1

    # ---------------- 配置 ----------------
    _enabled = False
    _auto_delete = False
    _auto_poster_retry_mode = "major"
    _notify_enabled = True
    _delete_delay_minutes = 60
    _adult_download_root = ""
    _adult_library_root = ""
    _adult_enabled = False
    _adult_run_once = False
    _adult_javdb_user = ""
    _adult_javdb_password = ""
    _adult_javdb_accounts = []
    _adult_javdb_token = ""
    _adult_tpdb_token = ""
    _adult_extra_domestic_prefixes = frozenset()
    _adult_extra_amateur_prefixes = frozenset()
    _classify_mode = "off"
    _adult_clients = None
    _tpdb_client = None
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

    # ---------------- 运行时 ----------------
    _lock = None
    _state_lock = None
    _state: Dict[str, Any] = {}
    _tick_busy = False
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
        目录都填了的），供目录下拉选择与成人目录解析共用。条目的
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

    @staticmethod
    def _adult_stored_rows(config):
        """Every stored backup-account row, in stored order,
        whatever shape the config holds: a stored list under
        adult_javdb_accounts takes precedence; flat field pairs
        (adult_acc_user_<i> / adult_acc_pass_<i>, i = 0, 1, 2,
        ...) are read until the first missing index. No picking
        and no trimming — this is the raw material the one
        reading rule (_adult_account_rows) picks from, and the
        stock init_plugin's one-time normalization accounts
        for when it folds retired shapes away."""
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
    def _adult_account_rows(config):
        """The stored backup account: at most ONE (user,
        password) row (feng 2026-12-06: the settings form keeps
        exactly one backup slot — the extra rows of the RT44
        multi-row form are retired). This is the ONE row-reading
        rule (review jian-3): the rotation pool builder and the
        settings form both read through it, so what the page
        shows is always what rotates. The backup account is the
        first stored row that names a user; blank rows are
        spare slots a form save persisted, not accounts, and
        any rows stored beyond the first named one are never
        read — init_plugin's one-time normalization folds
        them away so no invisible account can linger."""
        for row in RaccoonAdult._adult_stored_rows(config):
            if row[0]:
                return [row]
        return []

    @staticmethod
    def _adult_accounts_from_config(config):
        """Extra rotation accounts from the saved config: the
        complete rows of _adult_account_rows (blank user or blank
        password rows are page placeholders, not accounts)."""
        accounts = []
        for user, password in RaccoonAdult._adult_account_rows(config):
            user = user.strip()
            if user and password:
                accounts.append({"user": user, "password": password})
        return accounts

    @staticmethod
    def _creator_map_key(value):
        """Normalize a creator name for the learned-account
        cache: whitespace removed, full-width parentheses
        folded to half-width, latin case folded. One
        normalization for both the stored keys and every
        lookup, so the cache matches the way filenames
        actually spell names. (The settings mapping table
        this normalization originally served was deleted with
        the shape-triggered creator route, screening v2 rule
        #13; the learned cache is internal state, written by
        conclusions, never configured.)"""
        text = str(value or "")
        text = text.replace("（", "(").replace("）", ")")
        text = re.sub(r"\s+", "", text)
        return text.casefold()

    @staticmethod
    def _adult_prefix_set_from_config(raw):
        """Parse a settings-appendable classification prefix
        set (screening v2 rule #9): comma/whitespace-separated
        pure prefixes, uppercased; anything that is not a
        2–6 letter token is dropped — the set is matched
        against _code_alpha_prefix's output, which is exactly
        that shape, so a malformed word could never match
        anyway. No patterns, no regex: the appendable surface
        stays a list of words a user can read at a glance."""
        prefixes = set()
        if raw is None:
            return frozenset()
        if isinstance(raw, (list, tuple, set, frozenset)):
            items = [str(item) for item in raw]
        else:
            items = re.split(r"[,，、\s]+", str(raw))
        for item in items:
            token = item.strip().upper()
            if re.fullmatch(r"[A-Z]{2,6}", token):
                prefixes.add(token)
        return frozenset(prefixes)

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
        with self._state_lock:
            self._generation = getattr(self, "_generation", 0) + 1
            self._stopping = False
            self._threads = set()
            self._thread_local = threading.local()
            self._tick_busy = False
            self._adult_ready = False
            self._adult_org_busy = self._adult_det_busy = self._adult_scrape_busy = False
            self._adult_client = None

            config = config or {}
            _stored_rows = self._adult_stored_rows(config)
            if isinstance(config.get("adult_javdb_accounts"), list) \
                    or len(_stored_rows) > 1:
                # 一次性归一（RT44 折叠 + RT45 单备用口径）：
                # 存储里只许剩一种形状、一个备用账号。旧列表形
                # 键 adult_javdb_accounts 在读取规则里优先于平铺
                # 键，不清掉，设置页改的平铺行就永远不生效
                # （审查 P1-4）；RT44 多行表单退役后，索引 ≥1 的
                # 平铺行同理——读取规则只认第一个备用账号，多
                # 出的行留着就是看不见、删不掉、还可能被误读
                # 的残留。归一时把保留的备用账号写回索引 0，
                # 其余账号行一律清除并落盘；被清掉的行里若真
                # 有别的账号，留一行日志点名（feng 2026-12-06
                # 定：备用只留一个，其余移除）。
                _kept = self._adult_account_rows(config)
                _kept_user = _kept[0][0] if _kept else ""
                _dropped = [u for u, _p in _stored_rows
                            if u and u != _kept_user]
                config = dict(config)
                config.pop("adult_javdb_accounts", None)
                _idx = 0
                while (f"adult_acc_user_{_idx}" in config
                       or f"adult_acc_pass_{_idx}" in config):
                    config.pop(f"adult_acc_user_{_idx}", None)
                    config.pop(f"adult_acc_pass_{_idx}", None)
                    _idx += 1
                if _kept:
                    config["adult_acc_user_0"] = _kept[0][0]
                    config["adult_acc_pass_0"] = _kept[0][1]
                if _dropped:
                    logger.info(
                        f"浣熊 备用账号只保留一个（{_kept_user}），"
                        f"其余 {_dropped} 已按单备用口径移除")
                try:
                    self.update_config(config)
                except Exception:
                    pass
            if "emby_library_root" in config:
                # 一次性清理（RT51）：「Emby 看到的成人库路径」
                # 设置项已下线——Emby 前端固定按与插件相同的
                # 路径读成人库，NFO 演员头像不再做路径改写。
                # 存量配置里的这个键留着就是看不见、改不掉的
                # 残留，清掉并落盘；它一直是空值，删除不改变
                # 任何行为。
                config = dict(config)
                config.pop("emby_library_root", None)
                logger.info(
                    "浣熊 已移除退役设置项 emby_library_root"
                    "（Emby 成人库路径固定与插件一致）")
                try:
                    self.update_config(config)
                except Exception:
                    pass
            if "dry_run" in config:
                # 一次性清理（RT53）：「试运行（只报告）」开关
                # 已下线——它从来没有实现过报告产出，开着只是
                # 让全部巡检整体不启动（RT52 定性）。存量配置
                # 里的这个键清掉并落盘；删除后行为等同原开关
                # 关闭，正式运行路径不变。
                config = dict(config)
                config.pop("dry_run", None)
                logger.info(
                    "浣熊 已移除退役设置项 dry_run"
                    "（试运行开关下线，首装安全由启用/成人整理/"
                    "自动删除三道默认关承担）")
                try:
                    self.update_config(config)
                except Exception:
                    pass
            self._enabled = bool(config.get("enabled"))
            self._auto_delete = bool(config.get("auto_delete", False))
            _retry_mode = config.get("auto_poster_retry_mode")
            if _retry_mode not in ("off", "major", "minor"):
                _retry_mode = "major"
            self._auto_poster_retry_mode = _retry_mode
            self._notify_enabled = bool(config.get("notify", True))
            try:
                self._delete_delay_minutes = min(1440, max(1, int(config.get("delete_delay_minutes", 60))))
            except Exception:
                self._delete_delay_minutes = 60
            # 成人目录只来自 MP「设定 - 目录」条目下拉（v0.9.82 起不
            # 手填路径）。旧配置里的视频/音乐目录与联动/清死种开关已
            # 随功能下线，读不读都不再参与任何行为，任其保持原值。
            (self._adult_download_root,
             self._adult_library_root) = self._resolve_adult_roots(config)
            self._adult_enabled = bool(config.get("adult_enabled", False))
            self._adult_run_once = bool(config.get("adult_run_once", False))
            self._adult_javdb_user = str(config.get("adult_javdb_user") or "").strip()
            self._adult_javdb_password = str(config.get("adult_javdb_password") or "")
            self._adult_javdb_accounts = \
                self._adult_accounts_from_config(config)
            # 备用源 ThePornDB 的令牌（可选）：留空 = 备用源关闭，
            # JavDB 主线不受任何影响。
            self._adult_tpdb_token = str(
                config.get("adult_tpdb_token") or "").strip()
            # JavDB token：用户可单独填写并留空账号密码；有账号时
            # 仍优先沿用已有账号轮巡。插件通过账号密码登录拿到的
            # token 也会自动写回（见 _adult_on_javdb_token）。
            # token 失效时客户端清除它；没有密码可用则按失败退避，
            # 不把鉴权失败误当成明确未收录。
            # token 被接口拒掉（过期）时插件会丢掉它、重新登
            # 录拿新的写进来，不会一直显示一个死的 token。
            self._adult_javdb_token = str(
                config.get("adult_javdb_token") or "").strip()
            # 分类前缀补充（筛选层 v2 #9）：国产/素人两个分类
            # 前缀集可在设置里追加纯前缀词，提取本身与前缀无关，
            # 只有分类吃这张表；新厂牌从「改代码发版」降为
            # 「设置里加个词」。创作者映射表已随认形触发删除
            # 干净（v2 #13）——配置里若还残留 adult_creator_map
            # 键，插件不再读取它。
            self._adult_extra_domestic_prefixes = \
                self._adult_prefix_set_from_config(
                    config.get("adult_domestic_prefixes"))
            self._adult_extra_amateur_prefixes = \
                self._adult_prefix_set_from_config(
                    config.get("adult_amateur_prefixes"))
            # 媒体服务器前端（2026-12 Emby 支持）：决定写哪些 sidecar
            # 文件名。NFO 里演员头像一律写插件看到的绝对路径，
            # Emby 部署按同一路径挂载成人库（RT51 起无路径改写）。
            # 前端只许二选一（feng 2026-12-05，RT29）：旧「两者
            # 共用」档已下线，存量配置里若还写着 both，在此一次性
            # 确定性归一到飞牛（该档当年服务的就是飞牛库）并留
            # 一行日志，不崩溃、不保留双写行为。
            _raw_profile = str(config.get("media_profile") or "") \
                .strip().lower()
            self._media_profile = normalize_profile(config.get("media_profile"))
            if _raw_profile == "both":
                logger.info(
                    "浣熊 媒体服务器配置是旧「两者共用」值，已按飞牛"
                    "处理（现支持飞牛、Emby、绿联三选一）")
            # 入库分类（feng 2026-12-18 选定按品类分层）：默认
            # 不分类，存量用户升级行为不变；选按品类后新入库进
            # 品类文件夹，存量由巡检自动迁入。未知值归一不分类。
            _classify_mode = str(config.get("classify_mode") or "") \
                .strip().lower()
            self._classify_mode = _classify_mode \
                if _classify_mode in ("off", "category") else "off"
            self._adult_clients = {}
            self._tpdb_client = None
            self._tpdb_client_token = None
            self._adult_current_user = None
            self._adult_rr_cursor = 0
            self._adult_api_last_by = {}
            self._adult_client = None

            self._path_root_errors = False
            try:
                roots = [self._adult_download_root, self._adult_library_root]
                roots = [os.path.realpath(os.path.abspath(os.path.expanduser(path)))
                         for path in roots if path]
                overlap = any(a == b or is_within(a, b, include_root=False)
                              or is_within(b, a, include_root=False)
                              for index, a in enumerate(roots) for b in roots[index + 1:])
                if overlap:
                    raise SafetyError("成人配置根目录不能相互重叠")
            except Exception as e:
                self._path_root_errors = True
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
                ("pending_approval", []),
                ("delete_history", []), ("event_log", []),
                ("legacy_pending_review", []),
                ("audit", []), ("last_approval_notify", 0),
                ("tail_cleanup_pending", {}), ("records_kept_audit_at", {}),
                ("adult_done", {}), ("adult_failed", {}), ("adult_links", {}),
                ("adult_code_conflicts", {}), ("adult_pending", []),
                ("adult_waiting_config", {}),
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
            if not self._state_conflict and migration_pending:
                if not self._commit_state_snapshot(allow_migration=True):
                    self._state_conflict = True
        _onoff = lambda b: "开" if b else "关"
        logger.info(
            f"浣熊 已加载：{'已停用' if not self._enabled else '正式运行'}，"
            f"成人整理 {_onoff(self._adult_enabled)}，自动删除 {_onoff(self._auto_delete)}，"
            f"删除延迟 {self._delete_delay_minutes} 分钟，"
            f"已整理 {len(self._state.get('adult_done', {}))} 部，"
            f"状态 {'冲突/只读安全模式' if self._state_conflict else '正常'}"
        )
        if self._state.get("legacy_pending_review"):
            self._notify("浣熊 · 有删除没执行成",
                         f"有 {len(self._state['legacy_pending_review'])} 项删除没执行成，"
                         "在插件页的人工复核卡片里处理。")
        if self._enabled:
            self._start_background(self._process_tail_cleanup_pending)
        jobs_allowed = self._enabled and not self._state_conflict
        if jobs_allowed and self._adult_enabled:
            self._start_background(self._adult_bootstrap)
            if self._adult_run_once:
                self._start_background(self._adult_job_entry)
            self._start_background(self._adult_scrape_job_entry)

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
        review = state.get("legacy_pending_review")
        if not isinstance(review, list):
            review = []
            state["legacy_pending_review"] = review
        # Any pre-target state gets its pending queues quarantined
        # for manual review (migration-period conservatism).
        if version < 4:
            for key in ("pending_deletes", "pending_approval", "music_pending", "adult_pending"):
                old = state.get(key, [])
                if isinstance(old, list):
                    for item in old:
                        review.append({"id": uuid.uuid4().hex, "kind": key,
                                       "item": copy.deepcopy(item), "status": "needs_review"})
                state[key] = []

        # 转种功能下线（v0.9.99，feng 拍板）：遗留转种状态一次性丢弃。
        for key in ("pending_transfers", "transfer_ops", "done_transfers",
                    "transfer_blocked", "last_transfer_day",
                    "transfer_last_scan"):
            state.pop(key, None)
        # 暂缓区下线（v0.9.107）：approval_deferred 状态键一次性丢弃。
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

        # 视频/音乐/死种功能下线（schema 5，2026-12 功能收敛）：这
        # 些账本与队列随功能一并退役——视频/音乐配对与待删队列直接
        # 丢弃（两侧文件都留在磁盘上，不动它们；下线前的存量待删
        # 属于已下线功能，交 legacy_pending_review 留档）。种子侧只
        # 保留成人路径依赖的共享队列；洗版/死种专属键全部清掉。
        # adult_* 全部保留，一字不动。
        for key in ("links", "pending_deletes", "sub_paused", "hist_seen",
                    "video_tree_fingerprint", "video_last_full_rebuild",
                    "music_album_map", "music_base_map", "music_pending",
                    "music_rejected", "music_last_detect",
                    "music_tree_fingerprint", "music_last_full_rebuild",
                    "last_sweep", "pending_verify", "verified_ok",
                    "pending_verify_qb", "last_sweep_qb", "sweep_rejected",
                    "sweep_clean"):
            state.pop(key, None)
        # 老分片清单不再有意义（分片布局已随大账本退役）。
        state.pop("_shards", None)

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
            for key in ("adult_pending", "pending_approval"):
                queued = state.get(key, [])
                if isinstance(queued, list):
                    state[key] = [p for p in queued if isinstance(p, dict)
                                  and str(p.get("id") or "") not in interrupted_ids]
            state["inflight_actions"] = {}
        elif not isinstance(inflight, dict):
            state["inflight_actions"] = {}
        # 存量重复待删合并：同一原件只留一项（2026-12-21）。
        for key in ("pending_approval", "adult_pending"):
            queued = state.get(key)
            if isinstance(queued, list):
                state[key] = self._dedupe_queue(queued)
        # 执行记录补记（2026-12-21）：delete_history 上线前的
        # 执行只留在审计流水里，且 approval_executed 曾写在保存
        # 之后未落盘；从审计的 adult_delete 条目补出最近记录，
        # 让用户能在详情页确认删过什么。只补一次（键不存在时）。
        if "delete_history" not in state:
            history = []
            for entry in state.get("audit", []) or []:
                if not isinstance(entry, dict) \
                        or entry.get("action") != "adult_delete":
                    continue
                name = os.path.basename(
                    str(entry.get("target") or "").rstrip("/"))
                freed = 0
                match = re.search(r"（(\d+) 字节）",
                                  str(entry.get("evidence") or ""))
                if match:
                    freed = int(match.group(1))
                history.append({
                    "ts": float(entry.get("ts") or 0),
                    "action": "approved", "names": [name] if name else [],
                    "count": 1, "files": 1, "records": 0,
                    "skipped": 0, "freed_bytes": freed})
            state["delete_history"] = history[-20:]
        if "event_log" not in state:
            labels = {"approved": "待删已执行", "auto": "自动删除",
                      "rejected": "待删已取消"}
            events = []
            for h in state.get("delete_history", []) or []:
                names = h.get("names") or []
                detail = f"《{names[0]}》" if names else ""
                parts = []
                if h.get("files"):
                    parts.append(f"删文件 {h['files']} 个")
                if h.get("records"):
                    parts.append(f"清种子记录 {h['records']} 条")
                if h.get("skipped"):
                    parts.append(f"{h['skipped']} 项转人工复核")
                if h.get("freed_bytes"):
                    parts.append(f"腾出 {h['freed_bytes'] / 1e9:.1f} GB")
                if parts:
                    detail = (detail + " · " if detail else "") \
                        + "，".join(parts)
                events.append({
                    "ts": float(h.get("ts") or 0), "kind": "delete",
                    "label": labels.get(h.get("action"), "待删处置"),
                    "detail": detail})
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
        return (self._task_current()
                and not self._state_conflict and not getattr(self, "_path_root_errors", False)
                and self._enabled)

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        # 鉴权口径（2026-12-20 实证）：MP 宿主对未声明 auth 的
        # 插件 API 默认 API 密钥认证（routes.py:
        # auth_mode = api.pop("auth", "apikey")）；详情页按钮以
        # 登录令牌（bearer）调用，未声明 auth=bear 的页面 POST
        # 端点返回 401，前端把 401 当会话过期直接退出登录。
        # 页面按钮 POST 必须声明 auth=bear；GET 只读端点保留
        # 返回信封必须恰好三键 success/message/data：原生版前端
        # 拦截器校验信封，缺键判 invalid-envelope 报「服务器
        # 返回了无效响应」且吞掉 message（2026-12-21 实证）。
        # 默认 apikey 供 REST 诊断。审计测试 test_api_auth 钉住。
        return [
            {"path": "/relay_status", "endpoint": self.api_status, "methods": ["GET"],
             "summary": "浣熊状态"},
            {"path": "/relay_pending", "endpoint": self.api_pending, "methods": ["GET"],
             "summary": "待删清单（自动删除关闭时）"},
            {"path": "/relay_approve_deletes", "endpoint": self.api_approve_deletes, "methods": ["POST"],
             "auth": "bear", "summary": "批准执行待删清单"},
            {"path": "/relay_reject_deletes", "endpoint": self.api_reject_deletes, "methods": ["POST"],
             "auth": "bear", "summary": "取消待删清单（整批不删除）"},
            {"path": "/relay_review", "endpoint": self.api_review, "methods": ["GET"],
             "summary": "人工复核清单（删除没执行成的条目）"},
            {"path": "/relay_review_requeue", "endpoint": self.api_review_requeue, "methods": ["POST"],
             "auth": "bear", "summary": "人工复核条目重新排队待删"},
            {"path": "/relay_review_clear", "endpoint": self.api_review_clear, "methods": ["POST"],
             "auth": "bear", "summary": "清除人工复核记录（只删记录不删文件）"},
            {"path": "/relay_audit", "endpoint": self.api_audit, "methods": ["GET"],
             "summary": "审计流水（每个动作的依据与结果）"},
            {"path": "/relay_self_check", "endpoint": self.api_self_check, "methods": ["GET"],
             "summary": "自检（部署冒烟：版本、就绪状态、账本规模）"},
        ]

    # RT44：设置页的账号加/删按钮与对应接口已整体删除。MP 的
    # 配置弹窗渲染器（FormRender）根本不接 events，表单里的
    # VBtn 没有任何点击处理，按钮是死的；账号改走纯表单字段
    # （RT45 起备用账号只留一组：改那一组保存即生效、清空
    # 那一组再保存即停用），见 ui_mixin 的 get_form。接口
    # 签名纪律：MP 把端点函数直接注册成 FastAPI
    # 路由，def api_x(self, **kwargs) 会被建成一个必填的 query
    # 参数 kwargs，页面与 REST 的正常调用一律 422——端点只许
    # 无参或显式参数（带参的 POST 走 payload 字典，接页面按钮
    # 以 JSON body 发来的 params）。

    def api_self_check(self):
        """Read-only health report for post-deploy smoke checks
        (优化1, 2026-11-30): version, protection state, subsystem
        readiness and ledger sizes, plus a plain-language problem
        list. Healthy means the state loaded, the plugin is not in
        read-only conflict mode, and the adult subsystem reports
        ready when enabled."""
        state = getattr(self, "_state", {}) or {}
        problems = []
        if getattr(self, "_state_conflict", False):
            problems.append("状态处于只读保护（冲突），删除类操作已暂停")
        if getattr(self, "_path_root_errors", False):
            problems.append("目录配置未通过安全检查")
        if getattr(self, "_adult_enabled", False) \
                and not getattr(self, "_adult_ready", False):
            problems.append("成人整理未就绪")
        conflict_count = len(state.get("adult_code_conflicts", {}))
        if conflict_count:
            problems.append(
                f"发现 {conflict_count} 条目录/视频番号冲突，已阻断自动处理")
        return {"success": True, "message": "", "data": {
            "version": self.plugin_version,
            "enabled": bool(getattr(self, "_enabled", False)),
            "state_conflict": bool(getattr(self, "_state_conflict", False)),
            "state_version": state.get("state_version", 0),
            "adult_ready": bool(getattr(self, "_adult_ready", False)),
            "scrape_configured": bool(self._adult_scrape_configured()),
            "counts": {
                "adult_links": len(state.get("adult_links", {})),
                "adult_done": len(state.get("adult_done", {})),
                "adult_code_conflicts": len(
                    state.get("adult_code_conflicts", {})),
            },
            "healthy": not problems,
            "problems": problems,
        }}

    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []
        return [{
            "id": "RaccoonAdultTick",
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

    def _main_projection(self, shard_digests=None):
        return self._state_store().main_projection()

    def _save_state(self):
        return self._state_store().save()

    def _commit_state_snapshot(self, allow_migration=False):
        return self._state_store().commit_snapshot(allow_migration)

    def _notify(self, title: str, text: str):
        logger.info(f"浣熊通知 [{title}] {text}")
        if not self._notify_enabled:
            return
        try:
            self.post_message(mtype=MessageType.Plugin, title=title, text=text)
        except Exception as e:
            logger.error(f"浣熊 发送通知失败: {e}")

    def _record_event(self, kind, label, detail):
        """统一事件记录（2026-12-21 信息沟通面统一）：每个用户
        可见的状态变化——整理入库、待删产生、批准/取消、执行
        结果、人工复核、未就绪——都经这里入账一条，详情页动态
        区只读这份记录渲染，通知文案与页面同源，不再各写各的、
        只有日志没有界面。只记片名与数字，不记路径/哈希。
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
    # 短作业各自带 @_serialized_state，长 pass（刮削/整理/音乐
    # 重建）改走各自的子系统 pass 锁，状态只在 _save_state 的
    # 提交瞬间短暂持锁。
    def tick(self):
        if not self._enabled or self._stopping or self._tick_busy:
            return
        self._tick_busy = True
        try:
            if self._auto_delete:
                # 自动处理（v0.9.108）：待批准清单里积压的条
                # 目由自动流程接管办掉，只在办完后发简洁汇总。
                self._auto_execute_approvals()
            self._process_tail_cleanup_pending()
            if self._adult_enabled and self._adult_ready:
                # 目录权限标记巡逻自检（每轮，根+品类层几个
                # xattr 读取，廉价）：标记丢失先补齐再整理/删片，
                # 不再静默失败。
                self._adult_trim_acl_guard()
                self._adult_poster_dedupe_guard()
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

