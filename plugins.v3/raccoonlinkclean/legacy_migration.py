# -*- coding: utf-8 -*-
"""旧插件 Raccoon 的配置与状态迁移（v0.1.0 更名为 RaccoonLinkClean）。

本模块是生产代码中唯一引用旧标识的地方：旧插件 ID、旧状态键、
旧关系图 schema 与旧回收桶目录名都只在这里出现，其余模块一律
使用新标识。

存储机制（MoviePilot 宿主 _PluginBase）：插件数据按
(plugin_id, key) 存 plugindata 表，get_data/save_data/del_data
都接受 plugin_id 参数跨插件读写；插件配置按实例 ID 存配置行，
get_config/update_config 同样接受 plugin_id。迁移因此不需要
直连数据库，全部走宿主公开接口。

迁移规则：
- 旧配置存在且新配置为空时整份迁入新配置；新配置已存在时
  不覆盖，旧配置随后清理。
- 每个旧状态键逐个迁移：新键不存在才复制，复制后回读校验，
  校验通过才删旧键；新键已存在时保留新数据、删旧键（覆盖
  「复制完成、删旧键前崩溃」的中断恢复）。
- 任一步失败都保留旧数据并报告 blocked，调用方据此进入
  只读保护，下次加载重试；已迁完的键不会重复迁。
- 旧插件仍在运行时拒绝迁移（双跑防护），旧数据原样保留。
"""
import copy
import inspect
import json
import os

from .common import logger
from .linkage_kernel import GRAPH_SCHEMA
from .state_store import GRAPH_SHARD_KEY, SHARD_KEYS, STATE_KEY, _shard_key

# ---- 旧标识（仅本模块引用） ----
LEGACY_PLUGIN_ID = "Raccoon"
LEGACY_GRAPH_SCHEMA = "raccoon.relationship_graph"
LEGACY_BIN_NAME = ".raccoon-recycle-bin"
NEW_BIN_NAME = ".raccoonlinkclean-recycle-bin"

# 新巡逻状态键与 patrol_mixin.PATROL_STATE_KEY /
# patrol_execution.PLAN_STATE_KEY 保持一致（此处写字面量避免
# 与 patrol_execution 循环导入，测试钉住两处相等）。
NEW_PATROL_STATE_KEY = "raccoonlinkclean_patrol_state_v1"
NEW_PATROL_PLAN_KEY = "raccoonlinkclean_patrol_plan_v1"

# (旧键, 新键)：主账本、关系图分片、三个账本分片、巡逻状态与计划。
LEGACY_DATA_KEYS = (
    ("raccoon_state_v2", STATE_KEY),
    ("raccoon_state_v2_relationship_graph", GRAPH_SHARD_KEY),
) + tuple(
    ("raccoon_state_v2_shard_" + name, _shard_key(name))
    for name in SHARD_KEYS
) + (
    ("raccoon_patrol_state_v1", NEW_PATROL_STATE_KEY),
    ("raccoon_patrol_plan_v1", NEW_PATROL_PLAN_KEY),
)


def _supports_plugin_id(fn):
    """宿主方法是否接受 plugin_id 参数（跨插件读写的前提）。

    MoviePilot 现行 _PluginBase 的 get_data/save_data/del_data/
    get_config/update_config 都带 plugin_id；签名读不到时按
    支持处理，调用失败会走 blocked 路径，不会静默丢数据。
    """
    if not callable(fn):
        return False
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    if "plugin_id" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params.values())


def legacy_plugin_running():
    """旧插件实例是否正在运行（get_state 为真）。

    读不到宿主插件管理器时返回 False：迁移本身逐键校验、
    失败保留旧数据，不依赖本检测保证数据安全；本检测只负责
    在双跑时提前拒绝，避免两边同时写账本。
    """
    try:
        from app.sdk.plugin import PluginManager
        get_existing = getattr(PluginManager, "get_existing_instance", None)
        manager = get_existing() if callable(get_existing) else PluginManager()
        if manager is None:
            return False
        running = getattr(manager, "running_plugins", None) or {}
        instance = running.get(LEGACY_PLUGIN_ID)
        if instance is None:
            return False
        get_state = getattr(instance, "get_state", None)
        return bool(get_state()) if callable(get_state) else True
    except Exception:
        return False


def _rewrite_graph_schema(value):
    """把迁入值里旧关系图 schema 标识换成新标识（深拷贝后改）。

    关系图可能位于独立分片行，也可能嵌在 links 分片或主账本
    的扩展键里，统一递归替换精确匹配的字符串值。
    """
    if isinstance(value, dict):
        return {key: _rewrite_graph_schema(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_graph_schema(item) for item in value]
    if value == LEGACY_GRAPH_SCHEMA:
        return GRAPH_SCHEMA
    return value


def _migrate_config(owner, current_config, result):
    """迁移旧插件配置；返回生效配置（未迁时返回 current_config）。"""
    get_config = getattr(owner, "get_config", None)
    update_config = getattr(owner, "update_config", None)
    if not (_supports_plugin_id(get_config)
            and _supports_plugin_id(update_config)):
        # 宿主没有跨插件配置接口（或测试替身未提供）：无法读旧
        # 配置，按无旧配置处理并留痕，不阻断启动。
        result["config_skipped"] = True
        return current_config
    legacy_config = get_config(plugin_id=LEGACY_PLUGIN_ID)
    if not isinstance(legacy_config, dict) or not legacy_config:
        return current_config
    effective = current_config
    if not current_config:
        migrated = copy.deepcopy(legacy_config)
        if update_config(migrated) is False:
            raise RuntimeError("新配置写入被宿主拒绝")
        readback = get_config()
        if readback != migrated:
            raise RuntimeError("新配置回读校验不一致")
        effective = migrated
        result["config_migrated"] = True
    else:
        result["config_kept_new"] = True
    # 新配置已确立（迁入或原有）后清理旧配置，避免旧插件被
    # 重新启用时带着旧设置与新插件双跑。
    if update_config({}, plugin_id=LEGACY_PLUGIN_ID) is False:
        raise RuntimeError("旧配置清理被宿主拒绝")
    result["config_legacy_cleared"] = True
    return effective


def _migrate_data(owner, result):
    """逐键迁移旧状态行；任一键失败抛错，已迁键保持完成。"""
    get_data = getattr(owner, "get_data", None)
    save_data = getattr(owner, "save_data", None)
    del_data = getattr(owner, "del_data", None)
    if not (_supports_plugin_id(get_data)
            and _supports_plugin_id(save_data)
            and _supports_plugin_id(del_data)):
        result["data_skipped"] = True
        return
    for legacy_key, new_key in LEGACY_DATA_KEYS:
        legacy_value = get_data(legacy_key, plugin_id=LEGACY_PLUGIN_ID)
        if legacy_value is None:
            continue
        existing = get_data(new_key)
        if existing is None:
            migrated = _rewrite_graph_schema(copy.deepcopy(legacy_value))
            save_data(new_key, migrated)
            if get_data(new_key) != migrated:
                raise RuntimeError("状态键 %s 回读校验不一致" % new_key)
            result["migrated_keys"].append(new_key)
        else:
            # 新键已有数据（迁移中断后重跑，或新插件已运行）：
            # 保留新数据，只清旧键。
            result["kept_new_keys"].append(new_key)
        del_data(legacy_key, plugin_id=LEGACY_PLUGIN_ID)
        result["cleared_legacy_keys"].append(legacy_key)


def migrate_legacy(owner, current_config):
    """执行旧配置与旧状态迁移，返回结果字典。

    result["config"] 为生效配置；result["blocked"] 为真时调用方
    必须进入只读保护（双跑或迁移失败），不得执行破坏性动作。
    """
    result = {
        "config": current_config,
        "blocked": False,
        "double_run": False,
        "config_migrated": False,
        "config_kept_new": False,
        "config_legacy_cleared": False,
        "config_skipped": False,
        "data_skipped": False,
        "migrated_keys": [],
        "kept_new_keys": [],
        "cleared_legacy_keys": [],
        "error": "",
    }
    if legacy_plugin_running():
        result["blocked"] = True
        result["double_run"] = True
        logger.warning(
            "浣熊 检测到旧版插件仍在运行，已暂停新版并跳过迁移；"
            "请先停用旧版插件，再重新加载新版")
        return result
    try:
        result["config"] = _migrate_config(owner, current_config, result)
        _migrate_data(owner, result)
    except Exception as exc:
        result["blocked"] = True
        result["error"] = type(exc).__name__
        logger.error(
            "浣熊 旧版配置/状态迁移未完成，旧数据已保留，"
            "插件进入只读保护，下次加载自动重试：%s",
            type(exc).__name__, exc_info=True)
        return result
    if result["config_migrated"] or result["migrated_keys"]:
        logger.info(
            "浣熊 已从旧版插件迁移配置与状态：配置 %s，状态键 %d 个",
            "已迁入" if result["config_migrated"] else "无",
            len(result["migrated_keys"]))
    return result


def migrate_legacy_recycle_bins(roots):
    """把各根目录下的旧回收桶目录改名为新目录名。

    新目录不存在时整目录改名；两者都存在时逐项合并（同名
    不覆盖，冲突项加后缀保留），合并后删除空的旧目录。
    manifest 里的 recycled_path 同步改写。任一根目录失败只
    记录错误并保留旧目录，孤儿扫描仍排除旧目录名，文件
    不会被误判为孤儿。返回错误列表（空表示全部完成）。
    """
    errors = []
    for root in roots or []:
        if not root:
            continue
        legacy_bin = os.path.join(root, LEGACY_BIN_NAME)
        new_bin = os.path.join(root, NEW_BIN_NAME)
        try:
            if not os.path.isdir(legacy_bin) or os.path.islink(legacy_bin):
                continue
            if not os.path.lexists(new_bin):
                os.rename(legacy_bin, new_bin)
            else:
                _merge_bin(legacy_bin, new_bin)
                if os.path.isdir(legacy_bin) and not os.listdir(legacy_bin):
                    os.rmdir(legacy_bin)
            _rewrite_manifest_paths(new_bin)
        except Exception as exc:
            errors.append("%s: %s" % (root, type(exc).__name__))
            logger.warning(
                "浣熊 旧回收桶目录迁移失败，已保留原目录：%s（%s）",
                root, type(exc).__name__)
    return errors


def _merge_bin(legacy_bin, new_bin):
    """把旧回收桶内容逐项并入新回收桶，同名不覆盖。"""
    for name in sorted(os.listdir(legacy_bin)):
        source = os.path.join(legacy_bin, name)
        target = os.path.join(new_bin, name)
        if not os.path.lexists(target):
            os.rename(source, target)
        elif os.path.isdir(source) and os.path.isdir(target) \
                and not os.path.islink(source) \
                and not os.path.islink(target):
            _merge_bin(source, target)
            if not os.listdir(source):
                os.rmdir(source)
        else:
            suffix = 1
            while os.path.lexists("%s.legacy-%d" % (target, suffix)):
                suffix += 1
            os.rename(source, "%s.legacy-%d" % (target, suffix))


def _rewrite_manifest_paths(bin_root):
    """改写回收桶 manifest 中记录的旧目录路径。"""
    manifest_dir = os.path.join(bin_root, ".manifests")
    if not os.path.isdir(manifest_dir):
        return
    for name in sorted(os.listdir(manifest_dir)):
        path = os.path.join(manifest_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            continue
        rewritten = _rewrite_bin_path(payload)
        if rewritten != payload:
            tmp_path = path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(rewritten, handle, ensure_ascii=False)
            os.replace(tmp_path, path)


def _rewrite_bin_path(value):
    if isinstance(value, dict):
        return {key: _rewrite_bin_path(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_bin_path(item) for item in value]
    if isinstance(value, str) and LEGACY_BIN_NAME in value.split(os.sep):
        parts = [NEW_BIN_NAME if part == LEGACY_BIN_NAME else part
                 for part in value.split(os.sep)]
        return os.sep.join(parts)
    return value
