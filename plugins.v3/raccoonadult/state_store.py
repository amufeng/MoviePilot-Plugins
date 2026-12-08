# -*- coding: utf-8 -*-
"""Plugin state persistence, collected into one collaborator
(review P2-1).

Single-row commit protocol: snapshot under the state lock,
external-modification guard against the persisted digest, retry on
a concurrent mutation, freeze into read-only conflict mode when the
store is unsafe to overwrite. The sharded layout for the removed
video/music ledgers (music_base_map / music_album_map / links,
25MB+ at production scale) went away with those features in the
2026-12 feature cut; the adult ledgers are small enough to live in
the one main row, so no shards remain.

The state dict and the persisted-digest mirror stay on the plugin
instance (owner._state, owner._persisted_digest): every subsystem
reads/writes them through the plugin, and the store operates on
those same attributes — this class owns the ALGORITHM, not the data.
"""
import copy
import time

from .common import _state_digest, logger

STATE_KEY = "raccoonadult_state_v1"

class _CommitRetry(Exception):
    """A state snapshot raced a concurrent mutation; retry the
    commit instead of freezing into conflict mode (review 重-1)."""


class StateStore:
    """Load / commit for one plugin instance's state. All host I/O
    goes through the owner's get_data/save_data; all guards read
    the owner's flags."""

    def __init__(self, owner):
        self._owner = owner

    def merge_shards(self, raw):
        """Load helper kept for the historical call site: the old
        sharded layout stored the big ledgers in separate rows and a
        manifest in the main row. Those ledgers are gone with their
        features, so all that is left to do is drop the manifest so
        it does not linger in the state forever."""
        if isinstance(raw, dict):
            raw = dict(raw)
            raw.pop("_shards", None)
        return raw

    def main_projection(self):
        """The main-row snapshot for the current in-memory state."""
        return copy.deepcopy(self._owner._state)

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
        with lock:
            old_version = int(owner._state.get("state_version", 0))
            old_digest = owner._persisted_digest
            try:
                persisted = owner.get_data(STATE_KEY)
                if _state_digest(persisted) != old_digest:
                    owner._state_conflict = True
                    logger.error("浣熊 检测到状态被外部修改，拒绝覆盖并暂停破坏性操作")
                    return False
                # Snapshot under the lock: a mutation racing the
                # deepcopy raises RuntimeError and takes the retry
                # path below — it can never pair this commit's
                # digest with different content.
                snapshot = copy.deepcopy(owner._state)
                if _state_digest(snapshot) == old_digest:
                    return True
                owner._state["state_version"] = old_version + 1
                snapshot["state_version"] = old_version + 1
                owner.save_data(STATE_KEY, snapshot)
                owner._persisted_digest = _state_digest(snapshot)
                return True
            except RuntimeError:
                # 快照进行中字典被并发改动（重-1 的配套）：
                # 还原版本号后交给外层重试，不算冲突。
                owner._state["state_version"] = old_version
                raise _CommitRetry()
            except Exception as e:
                owner._state["state_version"] = old_version
                owner._state_conflict = True
                logger.error(f"浣熊 保存状态失败，暂停破坏性操作: {e}")
                return False
