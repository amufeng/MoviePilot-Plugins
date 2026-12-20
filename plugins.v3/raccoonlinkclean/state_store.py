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
from .linkage_kernel import _validate_graph_container

STATE_KEY = "raccoonlinkclean_state_v2"
GRAPH_SHARD_KEY = "raccoonlinkclean_state_v2_relationship_graph"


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


# ----------------------------------------------------------------
# Finding 7, second half (v0.9.114): mutation-tracked shard trees.
#
# v0.9.113 removed the deepcopy from the unchanged verdict but
# still paid a full canonical-JSON digest of every shard on every
# commit (~130 ms at production scale, ~420 commits/day) just to
# learn nothing had changed. A call-site dirty flag could not be
# proven complete in the 113 census: 124+ write sites, most of
# them in-place mutations of nested entries through aliases (the
# long-lived self._music_base_map / self._music_album_map,
# links = _state["links"], entry = links.get(k) then
# entry[...] = ..., setdefault chains, entry .pop(...)s). A flag
# set only at the top level misses those and fails OPEN — a real
# change judged unchanged, its write skipped, the ledger lost.
#
# The interception therefore lives in the data structure, not at
# the call sites: at load, each shard tree is wrapped in
# _TrackedDict / _TrackedList nodes sharing one version counter
# per shard. Every in-place mutator bumps the counter; every
# object inserted is wrapped first, so any alias handed out later
# already IS a tracked node. At commit, counter == the value
# recorded for the snapshot last persisted (plus root identity)
# is exact proof of "unchanged": O(1), no serialization, no copy.
# Any doubt — untracked root, root object replaced, counter
# moved — falls back to the v0.9.113 digest path unchanged, and
# every 200 state_versions a forced digest audit cross-checks
# the fast path against the exact digest in production.
#
# The persisted format is untouched: snapshots handed to
# save_data are still plain deep copies (the wrappers'
# __deepcopy__ leaves the tracked world as plain containers),
# so a rollback to the 113 code reads everything back as-is.
# ----------------------------------------------------------------


class _ShardVersion:
    """Mutation counter shared by every node of one shard tree.

    Only ever incremented. Two mutations racing on the counter
    cannot hide a change: a lost increment requires a concurrent
    increment to interleave with, and the landed one still moves
    the counter away from the recorded value."""

    __slots__ = ("n",)

    def __init__(self):
        self.n = 0


_SCALAR_TYPES = (str, int, float, bool, type(None))


def _same_scalar(current, value):
    return type(current) is type(value) \
        and type(current) in _SCALAR_TYPES and current == value


def _node_cell(node):
    if isinstance(node, (_TrackedDict, _TrackedList)):
        return node.__dict__.get("_shard_version")
    return None


def _track_value(value, cell, memo):
    """Return `value` with every dict/list in its tree replaced
    by a tracked node bound to `cell`. Already-tracked nodes of
    the same tree are returned as-is (intra-tree aliasing is
    preserved via `memo`); nodes tracked by another tree are
    re-wrapped so their mutations count here, not there."""
    if isinstance(value, dict):
        if _node_cell(value) is cell:
            return value
        vid = id(value)
        if vid in memo:
            return memo[vid]
        out = _TrackedDict(cell)
        memo[vid] = out
        for k, v in value.items():
            dict.__setitem__(out, k, _track_value(v, cell, memo))
        return out
    if isinstance(value, list):
        if _node_cell(value) is cell:
            return value
        vid = id(value)
        if vid in memo:
            return memo[vid]
        out = _TrackedList(cell)
        memo[vid] = out
        list.extend(out, [_track_value(v, cell, memo) for v in value])
        return out
    return value


class _TrackedDict(dict):
    """A dict that bumps its shard's version counter on every
    real in-place mutation and wraps inserted values, so the
    whole tree stays tracked however it is reached — through the
    root, a local alias, or a nested entry pulled out with .get().

    Storage is the dict itself (no shadow copy), so reads,
    iteration, equality and JSON serialization behave exactly
    like a plain dict."""

    def __init__(self, _cell=None):
        dict.__init__(self)
        self.__dict__["_shard_version"] = _cell

    # -- plumbing ----------------------------------------------
    def _cell(self):
        return self.__dict__.get("_shard_version")

    def _bump(self):
        cell = self._cell()
        if cell is not None:
            cell.n += 1

    def _wrap(self, value):
        cell = self._cell()
        if cell is None:
            return value
        return _track_value(value, cell, {})

    # -- mutators ----------------------------------------------
    def __setitem__(self, key, value):
        if dict.__contains__(self, key):
            current = dict.__getitem__(self, key)
            if current is value or _same_scalar(current, value):
                return  # no content change; do not dirty the shard
        dict.__setitem__(self, key, self._wrap(value))
        self._bump()

    def __delitem__(self, key):
        dict.__delitem__(self, key)
        self._bump()

    def pop(self, key, *default):
        if dict.__contains__(self, key):
            result = dict.pop(self, key)
            self._bump()
            return result
        if default:
            return default[0]
        return dict.pop(self, key)  # raises KeyError, like dict

    def popitem(self):
        result = dict.popitem(self)
        self._bump()
        return result

    def clear(self):
        if len(self):
            dict.clear(self)
            self._bump()

    def update(self, *args, **kwargs):
        incoming = dict(*args, **kwargs)
        if not incoming:
            return
        for key, value in incoming.items():
            dict.__setitem__(self, key, self._wrap(value))
        self._bump()

    def setdefault(self, key, default=None):
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        dict.__setitem__(self, key, self._wrap(default))
        self._bump()
        return dict.__getitem__(self, key)

    def __ior__(self, other):
        self.update(other)
        return self

    # -- copies leave the tracked world as plain containers ----
    def __deepcopy__(self, memo):
        if id(self) in memo:
            return memo[id(self)]
        out = {}
        memo[id(self)] = out
        for key, value in dict.items(self):
            out[copy.deepcopy(key, memo)] = copy.deepcopy(value, memo)
        return out

    def __copy__(self):
        return dict(self)


class _TrackedList(list):
    """List counterpart of _TrackedDict: bumps
    the shard version on every real in-place mutation and wraps
    inserted values. (No list values exist in today's shards;
    this is defence in depth so a future list field cannot
    silently escape tracking.)"""

    def __init__(self, _cell=None):
        list.__init__(self)
        self.__dict__["_shard_version"] = _cell

    def _cell(self):
        return self.__dict__.get("_shard_version")

    def _bump(self):
        cell = self._cell()
        if cell is not None:
            cell.n += 1

    def _wrap(self, value):
        cell = self._cell()
        if cell is None:
            return value
        return _track_value(value, cell, {})

    def append(self, value):
        list.append(self, self._wrap(value))
        self._bump()

    def extend(self, values):
        wrapped = [self._wrap(v) for v in values]
        if wrapped:
            list.extend(self, wrapped)
            self._bump()

    def insert(self, index, value):
        list.insert(self, index, self._wrap(value))
        self._bump()

    def remove(self, value):
        list.remove(self, value)
        self._bump()

    def pop(self, index=-1):
        result = list.pop(self, index)
        self._bump()
        return result

    def clear(self):
        if len(self):
            list.clear(self)
            self._bump()

    def sort(self, **kwargs):
        if len(self) > 1:
            list.sort(self, **kwargs)
            self._bump()

    def reverse(self):
        if len(self) > 1:
            list.reverse(self)
            self._bump()

    def __setitem__(self, index, value):
        if isinstance(index, slice):
            value = [self._wrap(v) for v in value]
        else:
            value = self._wrap(value)
        list.__setitem__(self, index, value)
        self._bump()

    def __delitem__(self, index):
        list.__delitem__(self, index)
        self._bump()

    def __iadd__(self, values):
        self.extend(values)
        return self

    def __imul__(self, n):
        before = len(self)
        result = list.__imul__(self, n)
        if len(self) != before:
            self._bump()
        return result

    def __deepcopy__(self, memo):
        if id(self) in memo:
            return memo[id(self)]
        out = []
        memo[id(self)] = out
        out.extend(copy.deepcopy(v, memo) for v in list.__iter__(self))
        return out

    def __copy__(self):
        return list(self)


class StateStore:
    """Load / projection / commit for one plugin instance's
    sharded state. All host I/O goes through the owner's
    get_data/save_data; all guards read the owner's flags."""

    def __init__(self, owner):
        self._owner = owner

    def get_graph_extension(self):
        """Load the durable relationship graph once and return the
        live in-memory object (no detached copy: at production
        scale the graph is tens of MB and every deepcopy/serialize
        round-trip costs seconds; the plugin owns this object and
        mutates it incrementally). Returns None when no graph row
        exists yet. A read failure or a corrupt row freezes the
        plugin into read-only conflict mode, exactly as before."""
        owner = self._owner
        if getattr(owner, "_relationship_graph_loaded", False):
            return getattr(owner, "_relationship_graph_value", None)
        try:
            value = owner.get_data(GRAPH_SHARD_KEY)
        except Exception as exc:
            owner._state_conflict = True
            logger.error("浣熊 读取关系图状态失败，暂停破坏性操作: %s", exc)
            raise
        owner._relationship_graph_loaded = True
        if value is None:
            owner._relationship_graph_value = None
            owner._persisted_graph_version = None
            return None
        if not isinstance(value, dict):
            owner._state_conflict = True
            raise ValueError("relationship graph row must be a mapping")
        try:
            _validate_graph_container(value)
        except Exception:
            owner._state_conflict = True
            logger.error("浣熊 关系图状态损坏，暂停破坏性操作", exc_info=True)
            raise
        owner._relationship_graph_value = value
        owner._persisted_graph_version = value.get("graph_version", 0)
        return value

    def save_graph_extension(self, graph):
        """Persist the relationship graph with a version counter.

        The external-modification guard is the monotonic
        ``graph_version`` inside the container, not a full
        canonical-JSON digest: digesting (and re-reading) a
        tens-of-MB graph on every save was one of the costs that
        made a single tick run for hours. The plugin is the sole
        writer of this row; the main-state digest guard still
        catches a second live instance, and a graph-only external
        edit is overwritten by the in-memory graph on the next
        structural persist — it can lose history, never create an
        unsafe deletion (the delete gate re-verifies ledger and
        disk facts). Callers persist only on structural change,
        so steady-state ticks do no graph I/O at all."""
        _validate_graph_container(graph)
        owner = self._owner
        if getattr(owner, "_dry_run", False):
            return True
        lock = getattr(owner, "_state_lock", None)
        if lock is None or owner._state_conflict:
            return False
        with lock:
            try:
                version = int(graph.get("graph_version", 0) or 0) + 1
            except (TypeError, ValueError):
                version = 1
            graph["graph_version"] = version
            try:
                owner.save_data(GRAPH_SHARD_KEY, graph)
            except Exception as exc:
                owner._state_conflict = True
                logger.error("浣熊 保存关系图状态失败，暂停破坏性操作: %s", exc)
                return False
            owner._persisted_graph_version = version
            owner._relationship_graph_value = graph
            owner._relationship_graph_loaded = True
        return True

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

    def track_shards(self):
        """Wrap the freshly loaded shard trees in mutation-tracking
        containers (finding 7, v0.9.114) and reset the persisted
        version bookkeeping to "unknown" (-1 per shard).

        Called once per load, after migration and default fills:
        from then on the shard roots in owner._state are tracked
        objects, and every alias the subsystems keep (the music
        maps, local `links` bindings, entries pulled out with
        .get()) is a tracked node, so the commit can prove
        "unchanged" from the version counter alone.

        The -1 start is deliberate: whatever init did to the
        in-memory state, the first commit takes the exact digest
        path once per shard and records the version of the
        snapshot it verified — the fast path only ever trusts
        versions a commit itself recorded."""
        owner = self._owner
        cells = {}
        versions = {}
        for name in SHARD_KEYS:
            value = owner._state.get(name)
            if isinstance(value, dict):
                cell = _ShardVersion()
                owner._state[name] = _track_value(value, cell, {})
                cells[name] = cell
                versions[name] = -1
        owner._shard_cells = cells
        owner._persisted_shard_versions = versions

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
            old_versions = dict(
                getattr(owner, "_persisted_shard_versions", {}) or {})
            had_stats = "shard_commit_stats" in owner._state
            old_stats = owner._state.get("shard_commit_stats")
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
                # Snapshot BEFORE digest (review P0-1): a shard
                # that is going to be WRITTEN is deep-copied first
                # and its recorded digest is taken from the copy
                # itself, never from the live dict. The old order
                # (digest the live dict, then deepcopy) let a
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
                #
                # Finding 7 (v0.9.113): the P0-1 order above made
                # EVERY commit pay a full deepcopy + digest of all
                # three ledgers just to learn they had not changed
                # (measured ~460 ms of a ~480 ms steady-state save
                # at production scale). The unchanged verdict does
                # not need the copy: a SHA256 over the canonical
                # JSON of the whole live value is exact evidence,
                # not a sample or a proxy signal. If the live
                # digest equals the persisted digest, the bytes we
                # would persist are exactly the bytes already
                # persisted, so the copy — which existed purely to
                # be digested — is skipped. A mutation racing the
                # live serialization either raises RuntimeError
                # (same _CommitRetry path as a deepcopy race) or
                # yields a digest mismatch and falls through to
                # the copy-based path below; it can only ever look
                # "unchanged" if the serialized bytes are exactly
                # the persisted content, in which case the racing
                # mutation is by definition absent from this
                # snapshot and stays in memory for the next commit
                # — the very semantics P0-1 established. Anything
                # that is not an exact digest match (including a
                # non-dict shard, whose digest is None) takes the
                # full old path, external-modification guard
                # included, unchanged.
                #
                # Finding 7, second half (v0.9.114): the digest
                # itself is now the fallback, not the fast path.
                # Shard trees wrapped at load (track_shards) carry
                # a shared mutation counter; counter + root
                # identity unchanged since the commit that last
                # persisted the shard is exact proof of
                # "unchanged" and skips the digest too — O(1).
                # The version recorded after a write is read
                # BEFORE the digest/copy of that write, so it
                # describes the snapshot actually persisted: a
                # mutation racing the snapshot either lands inside
                # it (its bump then makes the recorded version
                # stale, forcing one exact pass next commit) or
                # stays outside it (same effect) — never silently
                # lost, exactly the P0-1 contract. Every 200
                # state_versions the digest path is forced for all
                # shards as an audit: if a counter ever claimed
                # "unchanged" while the exact digest disagrees,
                # the digest verdict wins and the disagreement is
                # logged as an error.
                cells = getattr(owner, "_shard_cells", {}) or {}
                new_versions = dict(old_versions)
                force_digest = old_version % 200 == 0
                shard_snaps = {}
                shard_writes = {}
                shard_changed = {}
                for name in SHARD_KEYS:
                    live = owner._state.get(name)
                    cell = cells.get(name)
                    tracked = cell is not None \
                        and _node_cell(live) is cell
                    recorded = old_versions.get(name, -1)
                    if tracked and not force_digest and recorded >= 0 \
                            and cell.n == recorded:
                        shard_snaps[name] = old_shard_digests.get(name)
                        shard_changed[name] = False
                        continue
                    v_read = cell.n if tracked else None
                    live_digest = _digest_or_none(live)
                    if tracked and force_digest and recorded >= 0 \
                            and cell.n == recorded \
                            and live_digest is not None \
                            and live_digest != old_shard_digests.get(name):
                        logger.error(
                            f"浣熊 状态分片 {name} 版本计数与摘要不一致"
                            "（计数审计），已按摘要结论处理")
                    if live_digest is not None \
                            and live_digest == old_shard_digests.get(name):
                        shard_snaps[name] = live_digest
                        shard_changed[name] = False
                        if v_read is not None:
                            new_versions[name] = v_read
                        continue
                    snap = copy.deepcopy(live)
                    snap_digest = _digest_or_none(snap)
                    shard_snaps[name] = snap_digest
                    if snap_digest == old_shard_digests.get(name):
                        shard_changed[name] = False
                        if v_read is not None:
                            new_versions[name] = v_read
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
                    shard_changed[name] = True
                    if v_read is not None:
                        new_versions[name] = v_read
                for name, (snap, _digest) in shard_writes.items():
                    owner.save_data(_shard_key(name), snap)
                # Per-shard changed/unchanged tallies for every
                # commit that reaches the write phase (finding 7:
                # the skip above must stay auditable after deploy).
                # Persisted in the main row via the projection
                # below; rolled back with the rest of the commit
                # bookkeeping if the commit fails from here on.
                new_stats = {}
                for name in SHARD_KEYS:
                    prev = {}
                    if isinstance(old_stats, dict):
                        prev = old_stats.get(name) or {}
                    entry = {
                        "changed": int(prev.get("changed", 0) or 0),
                        "unchanged": int(prev.get("unchanged", 0) or 0),
                    }
                    entry["changed" if shard_changed.get(name)
                          else "unchanged"] += 1
                    new_stats[name] = entry
                owner._state["shard_commit_stats"] = new_stats
                owner._state["state_version"] = old_version + 1
                snapshot = self.main_projection(shard_digests=shard_snaps)
                owner.save_data(STATE_KEY, snapshot)
                owner._persisted_digest = _state_digest(snapshot)
                owner._persisted_shard_digests = dict(shard_snaps)
                owner._persisted_shard_versions = new_versions
                return True
            except RuntimeError:
                # 快照/摘要进行中字典被并发改动（重-1 的配套）：
                # 还原版本与摘要后交给外层重试，不算冲突。
                owner._state["state_version"] = old_version
                if had_stats:
                    owner._state["shard_commit_stats"] = old_stats
                else:
                    owner._state.pop("shard_commit_stats", None)
                owner._persisted_digest = old_persisted_digest
                owner._persisted_shard_digests = old_shard_digests
                owner._persisted_shard_versions = old_versions
                raise _CommitRetry()
            except Exception as e:
                owner._state["state_version"] = old_version
                if had_stats:
                    owner._state["shard_commit_stats"] = old_stats
                else:
                    owner._state.pop("shard_commit_stats", None)
                owner._persisted_digest = old_persisted_digest
                owner._persisted_shard_digests = old_shard_digests
                owner._persisted_shard_versions = old_versions
                owner._state_conflict = True
                logger.error(f"浣熊 保存状态失败，暂停破坏性操作: {e}")
                return False
