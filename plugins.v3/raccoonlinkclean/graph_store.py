# -*- coding: utf-8 -*-
"""Incremental relationship-graph maintenance for linkage state.

The ledgers (links / music_album_map / adult_links) are the source
of truth; the durable graph is history and vouching material:
graph-only edges whose ledger entry is gone, torrent memberships,
resource groups, generation selection. The previous design
rebuilt and re-merged the whole graph from all ledgers on every
detect pass and re-persisted it with a full digest guard — at
production scale (23.4 万 ledger rows, a 538MB graph shard) one
tick ran for hours and never finished, starving linkage
detection, the dead-torrent sweep and patrol alike.

This store instead:

- loads the graph once and keeps the live object in memory with
  indexes (by relationship, generation, identity, membership
  path);
- diffs ledgers against cached entry signatures, applying only
  added/changed entries through the same merge rules the full
  merge used (newer observation wins, generation change on ties,
  graph-only edges are never deleted by absence);
- skips a ledger entirely when its mutation-tracked shard
  version has not moved since the last sync;
- persists only on structural change, guarded by the graph
  version counter (see StateStore.save_graph_extension);
- keeps music_base_map out of the graph: those 20.3 万 provenance
  rows are a lightweight index (the ledger itself), judged by
  the same planner/gate with an on-the-fly relation. A base
  relation is vouched into the graph only while an operation
  citing it is in flight, so ledger-absent execution keeps its
  durable evidence exactly as before. Loading a pre-existing
  graph that still contains base relations compacts them away
  (cited / non-present edges retained); compaction is idempotent
  and persists at the next structural persist, so an interrupted
  migration simply re-runs on the next load.
"""
import copy

from .common import logger
from .linkage_kernel import (GRAPH_EXTENSION_KEY, FileObjectGeneration,
                             LegacyLedgerAdapter, _as_optional_int,
                             _identity_parts, _stable_id)

GRAPH_LEDGERS = ("links", "music_album_map", "adult_links")
LIGHT_LEDGER = "music_base_map"
QUEUE_LEDGERS = {"video_pending": "links",
                 "music_pending": "music_album_map",
                 "music_base_pending": "music_base_map",
                 "adult_pending": "adult_links"}
ALL_LEDGERS = ("links", "music_album_map", LIGHT_LEDGER, "adult_links")

# (left_field, right_field) per ledger, matching the fact
# collector's left=library/view, right=download/src convention.
LEDGER_PATH_FIELDS = {
    "links": ("lib", "dl"),
    "music_album_map": ("view", "src"),
    LIGHT_LEDGER: ("view", "src"),
    "adult_links": ("lib", "dl"),
}


def entry_signature(ledger, entry):
    """The merge-relevant fingerprint of one ledger entry.

    The full merge only ever replaced a graph relation when the
    observation sequence increased or the file generation changed
    on a sequence tie; generation derives from identity +
    fp_size/fp_mtime + sequence, and the relationship id from
    ledger + key + path pair. Title/hash/marker edits therefore
    never touched the graph, and this signature captures exactly
    the fields that can."""
    if not isinstance(entry, dict):
        return None
    left_field, right_field = LEDGER_PATH_FIELDS[ledger]
    left = entry.get(left_field)
    right = entry.get(right_field)
    if left_field == "lib":
        if right is None:
            right = entry.get("src")
        if left is None:
            left = entry.get("dst")
    seq = entry.get("observation_seq", 0)
    try:
        seq = int(seq)
    except (TypeError, ValueError, OverflowError):
        seq = 0
    return (left, right, entry.get("fp_size"), entry.get("fp_mtime"), seq)


def _evidence_signature(ledger, evidence):
    if not isinstance(evidence, dict):
        return None
    return entry_signature(ledger, evidence)


# Adapter path specs, download side first:
# (field, side, role) exactly as LegacyLedgerAdapter._PATH_FIELDS.
_PATH_SPECS = {
    "links": (("dl", "download", "source"), ("lib", "library", "organized")),
    "music_album_map": (("src", "download", "source"),
                        ("view", "library", "organized")),
    LIGHT_LEDGER: (("src", "download", "source"),
                   ("view", "library", "organized")),
    "adult_links": (("dl", "download", "source"),
                    ("lib", "library", "organized")),
}


def _path_value(entry, field_name):
    value = entry.get(field_name)
    if value is None and field_name == "dl":
        value = entry.get("src")
    if value is None and field_name == "lib":
        value = entry.get("dst")
    if value is None or value == "":
        return None
    return str(value)


def synthesize_relation(ledger, key, entry):
    """Build the graph-shaped relation dict for one ledger entry
    without touching the durable graph (light-ledger path and
    sibling checks). Returns (relation, endpoints, generation)
    or None when the entry has no complete path pair.

    Constructed directly with the adapter's exact id formulas;
    routing one entry through LegacyLedgerAdapter cost a sorted
    scan, dataclass construction and two deepcopies per call,
    which at production scale dominated the retire loop."""
    if not isinstance(entry, dict) or ledger not in _PATH_SPECS:
        return None
    specs = _PATH_SPECS[ledger]
    paths = [_path_value(entry, specs[0][0]),
             _path_value(entry, specs[1][0])]
    if not all(paths):
        return None
    identity = _identity_parts(key)
    generation = None
    generation_id = None
    if identity is not None:
        generation_obj = FileObjectGeneration.create(
            identity[0], identity[1],
            fp_size=_as_optional_int(entry.get("fp_size")),
            fp_mtime=_as_optional_int(entry.get("fp_mtime")),
            observation_seq=entry_signature(ledger, entry)[4])
        generation_id = generation_obj.generation_id
        generation = generation_obj.to_dict()
    endpoint_specs = ((paths[0], specs[0][1], specs[0][2]),
                      (paths[1], specs[1][1], specs[1][2]))
    pair_id = _stable_id("pair", endpoint_specs)
    endpoints = []
    endpoint_roles = []
    for path, side, role in endpoint_specs:
        endpoint_id = _stable_id("endpoint", generation_id, path)
        endpoints.append({"endpoint_id": endpoint_id, "path": path,
                          "file_generation_id": generation_id})
        endpoint_roles.append({"endpoint_id": endpoint_id,
                               "pair_id": pair_id, "side": side,
                               "role": role})
    relationship_id = _stable_id(
        "relationship", "hardlink", ledger, str(key), pair_id)
    relation = {
        "relationship_id": relationship_id,
        "relationship_type": "hardlink",
        "pair_id": pair_id,
        "endpoint_ids": [endpoint["endpoint_id"] for endpoint in endpoints],
        "endpoint_roles": endpoint_roles,
        "file_generation_id": generation_id,
        "source_ledger": ledger,
        "source_key": str(key),
        "evidence": copy.deepcopy(dict(entry)),
        "ledger_state": "present",
    }
    if generation is not None:
        generation["endpoint_ids"] = sorted(
            endpoint["endpoint_id"] for endpoint in endpoints)
    return relation, endpoints, generation


def relation_id_for(ledger, key, entry):
    """Relationship id only: two stable-id hashes, no relation
    construction or evidence deepcopy."""
    if not isinstance(entry, dict) or ledger not in _PATH_SPECS:
        return None
    specs = _PATH_SPECS[ledger]
    paths = [_path_value(entry, specs[0][0]),
             _path_value(entry, specs[1][0])]
    if not all(paths):
        return None
    endpoint_specs = ((paths[0], specs[0][1], specs[0][2]),
                      (paths[1], specs[1][1], specs[1][2]))
    pair_id = _stable_id("pair", endpoint_specs)
    return _stable_id("relationship", "hardlink", ledger, str(key), pair_id)


class GraphStore:
    """Incremental graph owner bound to one plugin instance.

    The graph object itself lives in
    ``plugin._relationship_graph_cache[GRAPH_EXTENSION_KEY]``
    (the historical holder, also injected directly by tests);
    this store detects holder replacement by object identity and
    rebuilds its indexes/signatures whenever the holder changes.
    """

    def __init__(self, plugin):
        self._plugin = plugin
        self._graph_id = None
        self._dirty = False
        self._signatures = {}       # ledger -> {key: signature}
        self._synced_shard_versions = {}
        self._rel_by_generation = {}   # generation_id -> {rid: relation}
        self._rel_by_identity = {}     # identity_key -> {rid: relation}
        self._membership_by_path = {}  # path -> [membership]

    # ----------------------------------------------------------
    # graph access / load / migration
    # ----------------------------------------------------------
    def _holder_graph(self):
        cache = getattr(self._plugin, "_relationship_graph_cache", None)
        if isinstance(cache, dict):
            graph = cache.get(GRAPH_EXTENSION_KEY)
            if isinstance(graph, dict):
                return graph
        return None

    def graph(self):
        """Return the live graph, loading or building it once.

        Raises RuntimeError (and freezes the plugin into conflict
        mode) when the durable row cannot be read or the initial
        graph cannot be persisted — the historical fail-closed
        boundary."""
        plugin = self._plugin
        if getattr(plugin, "_state_conflict", False):
            raise RuntimeError("plugin state is in read-only conflict mode")
        graph = self._holder_graph()
        if graph is not None:
            if id(graph) != self._graph_id:
                self._adopt(graph)
            return graph
        store = plugin._state_store()
        try:
            graph = store.get_graph_extension()
        except Exception as exc:
            plugin._state_conflict = True
            logger.error("浣熊 读取关系图失败，暂停联动删除：%s",
                         type(exc).__name__)
            raise RuntimeError(
                "relationship graph could not be loaded safely") from exc
        if getattr(plugin, "_state_conflict", False):
            raise RuntimeError("relationship graph could not be loaded safely")
        if graph is None:
            graph = LegacyLedgerAdapter(
                {name: plugin._state.get(name) or {}
                 for name in GRAPH_LEDGERS}).to_graph()
            plugin._relationship_graph_cache = {GRAPH_EXTENSION_KEY: graph}
            self._adopt(graph)
            self._dirty = True
            if not self.persist_if_dirty():
                raise RuntimeError(
                    "initial relationship graph could not be persisted safely")
            return graph
        plugin._relationship_graph_cache = {GRAPH_EXTENSION_KEY: graph}
        self._adopt(graph)
        self._compact_light_relations()
        return graph

    def read_graph(self):
        return self.graph()

    def _adopt(self, graph):
        self._graph_id = id(graph)
        self._dirty = False
        self._signatures = {}
        self._synced_shard_versions = {}
        self._tombstone_scan_pending = True
        self._rebuild_indexes(graph)

    def _rebuild_indexes(self, graph):
        generations = graph.get("file_generations", {})
        by_generation = {}
        by_identity = {}
        identity_by_rid = {}
        for rid, relation in graph.get("relationships", {}).items():
            if not isinstance(relation, dict):
                continue
            generation_id = relation.get("file_generation_id")
            if generation_id:
                by_generation.setdefault(generation_id, {})[rid] = relation
                generation = generations.get(generation_id) or {}
                identity = generation.get("identity_key")
                if identity:
                    by_identity.setdefault(identity, {})[rid] = relation
                    identity_by_rid[rid] = identity
        membership_by_path = {}
        for membership in graph.get("torrent_memberships", {}).values():
            if isinstance(membership, dict) and membership.get("path"):
                membership_by_path.setdefault(
                    membership["path"], []).append(membership)
        self._rel_by_generation = by_generation
        self._rel_by_identity = by_identity
        self._identity_by_rid = identity_by_rid
        self._membership_by_path = membership_by_path

    def _index_relation(self, graph, relation):
        rid = relation.get("relationship_id")
        generation_id = relation.get("file_generation_id")
        if not rid or not generation_id:
            return
        self._rel_by_generation.setdefault(generation_id, {})[rid] = relation
        generation = graph.get("file_generations", {}).get(generation_id) or {}
        identity = generation.get("identity_key")
        if identity:
            self._rel_by_identity.setdefault(identity, {})[rid] = relation
            self._identity_by_rid[rid] = identity

    def _unindex_relation(self, relation):
        rid = relation.get("relationship_id")
        generation_id = relation.get("file_generation_id")
        if generation_id:
            bucket = self._rel_by_generation.get(generation_id)
            if bucket is not None:
                bucket.pop(rid, None)
        identity = self._identity_by_rid.pop(rid, None)
        if identity:
            bucket = self._rel_by_identity.get(identity)
            if bucket is not None:
                bucket.pop(rid, None)

    def _cited_relationship_ids(self):
        state = self._plugin._state
        cited = set()
        for key in ("operation_pending", "pending_approval"):
            for item in state.get(key) or []:
                if isinstance(item, dict) and item.get("relationship_id"):
                    cited.add(item["relationship_id"])
        for record in (state.get("inflight_actions") or {}).values():
            if not isinstance(record, dict):
                continue
            candidates = [record.get("item")] + list(record.get("items") or [])
            for item in candidates:
                if isinstance(item, dict) and item.get("relationship_id"):
                    cited.add(item["relationship_id"])
        return cited

    def _compact_light_relations(self):
        """Migration: drop music_base_map relations from a graph
        written before the light-ledger split, retaining edges an
        in-flight operation cites and non-present history edges.
        Idempotent; persists at the next structural persist."""
        graph = self._holder_graph()
        relationships = graph.get("relationships", {})
        cited = self._cited_relationship_ids()
        dropped = [rid for rid, relation in relationships.items()
                   if isinstance(relation, dict)
                   and relation.get("source_ledger") == LIGHT_LEDGER
                   and rid not in cited
                   and relation.get("ledger_state", "present") == "present"]
        if not dropped:
            return
        for rid in dropped:
            relationships.pop(rid, None)
        # Prune endpoints/generations only the dropped edges used.
        used_endpoints = set()
        used_generations = set()
        for relation in relationships.values():
            if not isinstance(relation, dict):
                continue
            used_endpoints.update(relation.get("endpoint_ids") or [])
            if relation.get("file_generation_id"):
                used_generations.add(relation["file_generation_id"])
        for membership in graph.get("torrent_memberships", {}).values():
            if isinstance(membership, dict) and membership.get("endpoint_id"):
                used_endpoints.add(membership["endpoint_id"])
        for group in graph.get("resource_groups", {}).values():
            if isinstance(group, dict):
                used_endpoints.update(group.get("endpoint_ids") or [])
        endpoints = graph.get("endpoints", {})
        for endpoint_id in [eid for eid in endpoints
                            if eid not in used_endpoints]:
            endpoints.pop(endpoint_id, None)
        generations = graph.get("file_generations", {})
        current = graph.get("current_generation_by_identity", {})
        used_generations.update(
            gid for gid in current.values() if gid in generations
            and gid in used_generations)
        for generation_id in [gid for gid in generations
                              if gid not in used_generations]:
            generations.pop(generation_id, None)
        for generation in generations.values():
            if isinstance(generation, dict) \
                    and isinstance(generation.get("endpoint_ids"), list):
                generation["endpoint_ids"] = [
                    eid for eid in generation["endpoint_ids"]
                    if eid in endpoints]
        # Current-generation pointers to pruned generations are
        # recomputed from the surviving generations of that
        # identity (newest observation, then smallest id — the
        # adapter's selection rule); identities with no surviving
        # generation lose the pointer.
        by_identity = {}
        for generation_id, generation in generations.items():
            if isinstance(generation, dict) and generation.get("identity_key"):
                by_identity.setdefault(
                    generation["identity_key"], []).append(generation)
        for identity in list(current):
            if current[identity] in generations:
                continue
            candidates = by_identity.get(identity) or []
            if not candidates:
                current.pop(identity, None)
                continue
            candidates.sort(key=lambda g: (
                -int(g.get("observation_seq") or 0), g["generation_id"]))
            current[identity] = candidates[0]["generation_id"]
        self._rebuild_indexes(graph)
        self._dirty = True
        logger.info(
            "浣熊 关系图迁移：移除 %d 条音乐基础配对关系（轻量索引化），"
            "图内保留 %d 条关系", len(dropped), len(relationships))

    # ----------------------------------------------------------
    # incremental ledger sync
    # ----------------------------------------------------------
    def _shard_version(self, ledger):
        plugin = self._plugin
        cells = getattr(plugin, "_shard_cells", {}) or {}
        cell = cells.get(ledger)
        live = plugin._state.get(ledger)
        node_cell = getattr(live, "__dict__", {}).get("_shard_version") \
            if isinstance(live, dict) else None
        if cell is not None and node_cell is cell:
            return cell.n
        return None

    def note_entry_removed(self, ledger, key):
        """A retire path popped this ledger entry and already
        removed the graph edge + tombstone itself; keep the
        signature cache and synced version current so the next
        sync does not rescan the whole ledger for one pop."""
        if ledger in self._signatures:
            self._signatures[ledger].pop(key, None)
            version = self._shard_version(ledger)
            if version is not None:
                self._synced_shard_versions[ledger] = version

    def note_entry_changed(self, ledger, key, entry):
        """An in-place ledger edit (marker pop, replacement flag)
        that does not change relationship identity; refresh the
        signature so sync does not rescan the ledger for it."""
        if ledger in self._signatures and isinstance(entry, dict):
            self._signatures[ledger][key] = entry_signature(ledger, entry)
            version = self._shard_version(ledger)
            if version is not None:
                self._synced_shard_versions[ledger] = version

    def sync_ledgers(self, ledgers=None, force_tombstones=False):
        """Apply ledger additions/changes to the graph; return
        True when the graph changed structurally.

        Absence never deletes a graph edge (durable history and
        ledger-absent vouching depend on it); retired tombstones
        always win."""
        graph = self.graph()
        plugin = self._plugin
        wanted = [name for name in GRAPH_LEDGERS
                  if ledgers is None or name in ledgers]
        changed = False
        for ledger in wanted:
            version = self._shard_version(ledger)
            if version is not None \
                    and self._synced_shard_versions.get(ledger) == version \
                    and ledger in self._signatures:
                continue
            mapping = plugin._state.get(ledger) or {}
            if not isinstance(mapping, dict):
                mapping = {}
            signatures = self._signatures.get(ledger)
            if signatures is None:
                signatures = self._initial_signatures(graph, ledger)
                self._signatures[ledger] = signatures
            for key, entry in mapping.items():
                key = str(key)
                signature = entry_signature(ledger, entry)
                if signatures.get(key) == signature:
                    continue
                signatures[key] = signature
                if signature is None or not signature[0] or not signature[1]:
                    continue
                if self._merge_entry(graph, ledger, key, entry):
                    changed = True
            for key in [k for k in signatures if k not in mapping]:
                signatures.pop(key, None)
            if version is not None:
                self._synced_shard_versions[ledger] = version
        if force_tombstones or self._tombstone_scan_pending:
            # Tombstones added by retire paths already popped
            # their graph edge; only load-time / external
            # tombstones need this scan, never every sync.
            retired = plugin._state.get("retired_relationships") or {}
            relationships = graph.get("relationships", {})
            for rid in [rid for rid in retired if rid in relationships]:
                self._unindex_relation(relationships.pop(rid))
                changed = True
            self._tombstone_scan_pending = False
        if changed:
            self._dirty = True
        return changed

    def _initial_signatures(self, graph, ledger):
        """Seed the signature cache from graph evidence so the
        first sync after load only merges entries that actually
        diverged from the durable graph."""
        signatures = {}
        for relation in graph.get("relationships", {}).values():
            if not isinstance(relation, dict) \
                    or relation.get("source_ledger") != ledger:
                continue
            key = relation.get("source_key")
            if key is None:
                continue
            signature = _evidence_signature(ledger, relation.get("evidence"))
            if signature is not None:
                signatures[str(key)] = signature
        return signatures

    def _merge_entry(self, graph, ledger, key, entry):
        """Merge one ledger entry with the full merge's rules."""
        built = synthesize_relation(ledger, key, entry)
        if built is None:
            return False
        relation, endpoints, generation = built
        relationships = graph.setdefault("relationships", {})
        rid = relation["relationship_id"]
        current = relationships.get(rid)
        incoming_seq = entry_signature(ledger, entry)[4]
        current_seq = -1
        if isinstance(current, dict):
            evidence = current.get("evidence") or {}
            try:
                current_seq = int(evidence.get("observation_seq", 0))
            except (TypeError, ValueError, OverflowError):
                current_seq = 0
        changed = False
        graph_endpoints = graph.setdefault("endpoints", {})
        for endpoint in endpoints:
            if graph_endpoints.get(endpoint["endpoint_id"]) != endpoint:
                graph_endpoints[endpoint["endpoint_id"]] = endpoint
                changed = True
        if generation is not None:
            generations = graph.setdefault("file_generations", {})
            existing = generations.get(generation["generation_id"])
            if existing is None:
                generations[generation["generation_id"]] = generation
                changed = True
            else:
                merged_ids = sorted(set(existing.get("endpoint_ids") or [])
                                    | set(generation["endpoint_ids"]))
                if merged_ids != (existing.get("endpoint_ids") or []):
                    existing["endpoint_ids"] = merged_ids
                    changed = True
            identity = generation["identity_key"]
            current_map = graph.setdefault(
                "current_generation_by_identity", {})
            current_id = current_map.get(identity)
            current_generation = generations.get(current_id) \
                if current_id else None
            candidate_seq = generation.get("observation_seq") or 0
            existing_seq = (current_generation.get("observation_seq") or 0) \
                if isinstance(current_generation, dict) else -1
            if current_id is None or candidate_seq > existing_seq or (
                    candidate_seq == existing_seq
                    and current_id != generation["generation_id"]):
                if current_map.get(identity) != generation["generation_id"]:
                    current_map[identity] = generation["generation_id"]
                    changed = True
        if current is None or incoming_seq > current_seq or (
                incoming_seq == current_seq
                and current.get("file_generation_id")
                != relation.get("file_generation_id")):
            if current is not None:
                self._unindex_relation(current)
            relationships[rid] = relation
            self._index_relation(graph, relation)
            changed = True
        return changed

    # ----------------------------------------------------------
    # queries / mutations used by lifecycle code
    # ----------------------------------------------------------
    def relation(self, relationship_id):
        if not relationship_id:
            return None
        return self.graph().get("relationships", {}).get(relationship_id)

    def relations_for_identity(self, identity_key):
        self.graph()
        return list(self._rel_by_identity.get(identity_key, {}).values())

    def relations_for_generation(self, generation_id):
        if not generation_id:
            return []
        self.graph()
        return list(self._rel_by_generation.get(generation_id, {}).values())

    def memberships_for_path(self, path):
        self.graph()
        return list(self._membership_by_path.get(path, []))

    def current_generation(self, identity_key):
        return self.graph().get(
            "current_generation_by_identity", {}).get(identity_key)

    def endpoint(self, endpoint_id):
        return self.graph().get("endpoints", {}).get(endpoint_id) or {}

    def generation_record(self, generation_id):
        if not generation_id:
            return None
        return self.graph().get("file_generations", {}).get(generation_id)

    def remove_relation(self, relationship_id):
        graph = self.graph()
        relation = graph.get("relationships", {}).pop(relationship_id, None)
        if relation is None:
            return False
        self._unindex_relation(relation)
        self._dirty = True
        return True

    def vouch_relation(self, ledger, key, entry):
        """Durably vouch one light-ledger relation while an
        operation citing it is in flight."""
        graph = self.graph()
        built = synthesize_relation(ledger, key, entry)
        if built is None:
            return None
        relation, endpoints, generation = built
        rid = relation["relationship_id"]
        if rid in graph.get("relationships", {}):
            return rid
        graph_endpoints = graph.setdefault("endpoints", {})
        for endpoint in endpoints:
            graph_endpoints.setdefault(endpoint["endpoint_id"], endpoint)
        if generation is not None:
            generations = graph.setdefault("file_generations", {})
            existing = generations.get(generation["generation_id"])
            if existing is None:
                generations[generation["generation_id"]] = generation
            else:
                existing["endpoint_ids"] = sorted(
                    set(existing.get("endpoint_ids") or [])
                    | set(generation["endpoint_ids"]))
            current_map = graph.setdefault(
                "current_generation_by_identity", {})
            current_map.setdefault(
                generation["identity_key"], generation["generation_id"])
        graph.setdefault("relationships", {})[rid] = relation
        self._index_relation(graph, relation)
        self._dirty = True
        return rid

    @property
    def dirty(self):
        return self._dirty

    def persist_if_dirty(self):
        if not self._dirty:
            return True
        graph = self.graph()
        try:
            saved = self._plugin._state_store().save_graph_extension(graph)
        except Exception as exc:
            self._plugin._state_conflict = True
            logger.error("浣熊 保存关系图状态失败，暂停破坏性操作: %s",
                         type(exc).__name__)
            return False
        if not saved:
            return False
        self._dirty = False
        return True
