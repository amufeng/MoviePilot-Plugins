# -*- coding: utf-8 -*-
"""Plugin state persistence, collected into one collaborator
(review P2-1).

The sharded state layout, the persisted-digest bookkeeping and
the commit protocol (snapshot-then-digest under the state lock,
external-modification guards, torn-commit tolerance on load)
live here. The plugin keeps its historical method names as thin
forwards (``_save_state``, ``_commit_state_snapshot``,
``_merge_state_shards``, ``_main_projection``), so call sites and
the on-disk format are unchanged.

The state dict itself and the persisted-digest mirrors stay on
the plugin instance (``owner._state``,
``owner._persisted_digest``, ``owner._persisted_shard_digests``):
every subsystem reads/writes them through the plugin, and the
store operates on those same attributes — this class owns the
ALGORITHMS, not the data.
"""
import copy
import time

from .common import _state_digest, logger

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


class StateStore:
    """Load / projection / commit for one plugin instance's
    sharded state. All host I/O goes through the owner's
    get_data/save_data; all guards read the owner's flags."""

    def __init__(self, owner):
        self._owner = owner

    def merge_shards(self, raw):
        """Load helper for the sharded layout: fold the ledger rows
        back into the in-memory state and record each shard row's
        persisted digest in owner._persisted_shard_digests.

        Legacy blobs (no _shards manifest) carry the ledgers inline;
        they are returned as-is and the first commit migrates them.
        A shard whose digest differs from the manifest means the
        previous commit was torn (shards written, main not): the
        shard row is a complete self-consistent value and the disk
        checks arbitrate the ledgers anyway, so it wins and we log
        it instead of freezing into conflict mode.
        """
        owner = self._owner
        owner._persisted_shard_digests = {}
        if not isinstance(raw, dict):
            return raw
        manifest = raw.get("_shards")
        if not isinstance(manifest, dict):
            return raw
        merged = dict(raw)
        for name in SHARD_KEYS:
            stored = None
            try:
                stored = owner.get_data(_shard_key(name))
            except Exception:
                stored = None
            if isinstance(stored, dict):
                actual = _state_digest(stored)
                if actual != manifest.get(name):
                    logger.warning(
                        f"浣熊 状态分片 {name} 与主状态清单不一致"
                        "（上次保存未完整落盘），以分片内容为准继续")
                merged[name] = stored
                owner._persisted_shard_digests[name] = actual
            else:
                owner._persisted_shard_digests[name] = None
        return merged

    def main_projection(self, shard_digests=None):
        """The main-row snapshot for the current in-memory state:
        everything except the sharded ledgers, plus the manifest.
        During a commit the manifest digests come from the caller
        (computed from the shard snapshots themselves, review
        P0-1); standalone callers get live-state digests."""
        owner = self._owner
        projection = {key: copy.deepcopy(value)
                      for key, value in owner._state.items()
                      if key not in SHARD_KEYS}
        if shard_digests is None:
            shard_digests = {
                name: _digest_or_none(owner._state.get(name))
                for name in SHARD_KEYS}
        projection["_shards"] = dict(shard_digests)
        return projection

    def save(self):
        return self.commit_snapshot(allow_migration=False)

    def commit_snapshot(self, allow_migration=False):
        # 长 pass 移出状态锁后（重-1），提交偶尔会撞上某个字典
        # 正在被改的瞬间——那是短暂竞态，重试几次即可，不该
        # 直接冻进冲突模式。
        owner = self._owner
        for _attempt in range(3):
            try:
                return self.commit_once(allow_migration)
            except _CommitRetry:
                time.sleep(0.05)
        owner._state_conflict = True
        logger.error("浣熊 保存状态连续遇到并发修改，暂停破坏性操作")
        return False

    def commit_once(self, allow_migration=False):
        owner = self._owner
        lock = getattr(owner, "_state_lock", None)
        if lock is None or owner._state_conflict:
            return False
        if not allow_migration and (not owner._task_current() or not owner._enabled):
            return False
        if owner._dry_run and not allow_migration:
            return True
        with lock:
            old_version = int(owner._state.get("state_version", 0))
            old_persisted_digest = owner._persisted_digest
            old_shard_digests = dict(
                getattr(owner, "_persisted_shard_digests", {}) or {})
            try:
                persisted = owner.get_data(STATE_KEY)
                if _state_digest(persisted) != old_persisted_digest:
                    owner._state_conflict = True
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
                    snap = copy.deepcopy(owner._state.get(name))
                    snap_digest = _digest_or_none(snap)
                    shard_snaps[name] = snap_digest
                    if snap_digest == old_shard_digests.get(name):
                        continue
                    stored_digest = _digest_or_none(
                        owner.get_data(_shard_key(name)))
                    if stored_digest != old_shard_digests.get(name):
                        owner._state_conflict = True
                        logger.error(
                            f"浣熊 检测到状态分片 {name} 被外部修改，"
                            "拒绝覆盖并暂停破坏性操作")
                        return False
                    shard_writes[name] = (snap, snap_digest)
                for name, (snap, _digest) in shard_writes.items():
                    owner.save_data(_shard_key(name), snap)
                owner._state["state_version"] = old_version + 1
                snapshot = self.main_projection(shard_digests=shard_snaps)
                owner.save_data(STATE_KEY, snapshot)
                owner._persisted_digest = _state_digest(snapshot)
                owner._persisted_shard_digests = dict(shard_snaps)
                return True
            except RuntimeError:
                # 快照/摘要进行中字典被并发改动（重-1 的配套）：
                # 还原版本与摘要后交给外层重试，不算冲突。
                owner._state["state_version"] = old_version
                owner._persisted_digest = old_persisted_digest
                owner._persisted_shard_digests = old_shard_digests
                raise _CommitRetry()
            except Exception as e:
                owner._state["state_version"] = old_version
                owner._persisted_digest = old_persisted_digest
                owner._persisted_shard_digests = old_shard_digests
                owner._state_conflict = True
                logger.error(f"浣熊 保存状态失败，暂停破坏性操作: {e}")
                return False
