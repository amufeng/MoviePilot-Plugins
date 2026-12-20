# -*- coding: utf-8 -*-
"""Typed, side-effect-free relation-store primitives for linkage state.

This module deliberately knows nothing about plugin instances or the
filesystem. Legacy ledgers are read only; the sole writable integration point
is an explicitly supplied ``links`` shard mapping and its extension key.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union


GRAPH_EXTENSION_KEY = "_relationship_model_v1"
GRAPH_SCHEMA = "raccoonlinkclean.relationship_graph"
GRAPH_SCHEMA_VERSION = 1

IdentityPart = Union[int, str]


def _stable_id(namespace: str, *parts: Any) -> str:
    """Return a deterministic identifier for stable, JSON-shaped inputs."""
    payload = json.dumps(
        [namespace, *parts], sort_keys=True, separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return "{}:{}".format(namespace, hashlib.sha256(payload).hexdigest()[:32])


def _as_optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _as_observation_seq(value: Any) -> int:
    result = _as_optional_int(value)
    return result if result is not None else 0


def _identity_parts(key: Any) -> Optional[Tuple[int, int]]:
    """Parse a strict legacy ``dev:ino`` key like safety.parse_identity_key."""
    if not isinstance(key, str) or key.count(":") != 1:
        return None
    dev_text, ino_text = key.split(":", 1)
    if not (dev_text.isascii() and dev_text.isdigit()) \
            or not (ino_text.isascii() and ino_text.isdigit()):
        return None
    try:
        return int(dev_text), int(ino_text)
    except (ValueError, OverflowError):
        return None


def _identity_key(dev: IdentityPart, ino: IdentityPart) -> str:
    return "{}:{}".format(dev, ino)


@dataclass(frozen=True)
class FileObjectGeneration:
    """One observed generation of a file identity.

    ``generation_id`` includes the identity, fingerprint and observation
    sequence, so an inode reused for a changed fingerprint can be represented
    without replacing the earlier generation. ``current_generation_by_identity``
    in the graph container points to the currently selected generation.
    """

    generation_id: str
    dev: IdentityPart
    ino: IdentityPart
    fp_size: Optional[int] = None
    fp_mtime: Optional[int] = None
    observation_seq: int = 0

    @property
    def identity_key(self) -> str:
        return _identity_key(self.dev, self.ino)

    @classmethod
    def create(
        cls,
        dev: IdentityPart,
        ino: IdentityPart,
        fp_size: Optional[int] = None,
        fp_mtime: Optional[int] = None,
        observation_seq: int = 0,
    ) -> "FileObjectGeneration":
        seq = int(observation_seq)
        generation_id = _stable_id(
            "generation", str(dev), str(ino), fp_size, fp_mtime, seq)
        return cls(generation_id, dev, ino, fp_size, fp_mtime, seq)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generation_id": self.generation_id,
            "dev": self.dev,
            "ino": self.ino,
            "identity_key": self.identity_key,
            "fp_size": self.fp_size,
            "fp_mtime": self.fp_mtime,
            "observation_seq": self.observation_seq,
        }


@dataclass(frozen=True)
class PathEndpoint:
    """A path at one side of a path-pair, independent of file identity.

    The ID is shared when separate hardlink relationships refer to the same
    observed path in one file generation. Side/role remain edge context.
    """

    endpoint_id: str
    path: str
    pair_id: str
    side: str
    role: str
    file_generation_id: Optional[str] = None

    @classmethod
    def create(
        cls, path: str, pair_id: str, side: str, role: str,
        file_generation_id: Optional[str] = None,
    ) -> "PathEndpoint":
        endpoint_id = _stable_id("endpoint", file_generation_id, path)
        return cls(endpoint_id, path, pair_id, side, role, file_generation_id)

    def to_dict(self) -> Dict[str, Any]:
        # Pair and side are relationship context, not endpoint identity.
        return {
            "endpoint_id": self.endpoint_id,
            "path": self.path,
            "file_generation_id": self.file_generation_id,
        }


@dataclass(frozen=True)
class HardlinkRelationship:
    """A hardlink claim with independent identity and ledger provenance."""

    relationship_id: str
    pair_id: str
    endpoints: Tuple[PathEndpoint, ...]
    file_generation_id: Optional[str]
    source_ledger: str
    source_key: str
    evidence: Mapping[str, Any] = field(default_factory=dict)
    ledger_state: str = "present"

    @property
    def endpoint_ids(self) -> Tuple[str, ...]:
        return tuple(endpoint.endpoint_id for endpoint in self.endpoints)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "relationship_id": self.relationship_id,
            "relationship_type": "hardlink",
            "pair_id": self.pair_id,
            "endpoint_ids": list(self.endpoint_ids),
            "endpoint_roles": [
                {"endpoint_id": endpoint.endpoint_id, "pair_id": endpoint.pair_id,
                 "side": endpoint.side, "role": endpoint.role}
                for endpoint in self.endpoints
            ],
            "file_generation_id": self.file_generation_id,
            "source_ledger": self.source_ledger,
            "source_key": self.source_key,
            "evidence": copy.deepcopy(dict(self.evidence)),
            "ledger_state": self.ledger_state,
        }


@dataclass(frozen=True)
class TorrentMembership:
    """A task's membership of a path/endpoint; not a hardlink claim."""

    membership_id: str
    task_namespace: str
    torrent_hash: str
    endpoint_id: Optional[str]
    path: str
    evidence: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        task_namespace: str,
        torrent_hash: str,
        path: str,
        endpoint_id: Optional[str] = None,
        evidence: Optional[Mapping[str, Any]] = None,
    ) -> "TorrentMembership":
        membership_id = _stable_id(
            "membership", task_namespace, torrent_hash, endpoint_id, path)
        return cls(
            membership_id=membership_id,
            task_namespace=task_namespace,
            torrent_hash=torrent_hash,
            endpoint_id=endpoint_id,
            path=path,
            evidence=copy.deepcopy(dict(evidence or {})),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "membership_id": self.membership_id,
            "record_type": "torrent_membership",
            "task_namespace": self.task_namespace,
            "torrent_hash": self.torrent_hash,
            "endpoint_id": self.endpoint_id,
            "path": self.path,
            "evidence": copy.deepcopy(dict(self.evidence)),
        }


@dataclass(frozen=True)
class ResourceGroup:
    """A typed/title-bearing grouping of endpoints."""

    group_id: str
    resource_type: str
    title: str
    endpoint_ids: Tuple[str, ...]
    evidence: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        resource_type: str,
        title: str,
        endpoint_ids: Tuple[str, ...],
        evidence: Optional[Mapping[str, Any]] = None,
    ) -> "ResourceGroup":
        refs = tuple(sorted(set(endpoint_ids)))
        group_id = _stable_id("resource_group", resource_type, title, refs)
        return cls(
            group_id=group_id,
            resource_type=resource_type,
            title=title,
            endpoint_ids=refs,
            evidence=copy.deepcopy(dict(evidence or {})),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "group_id": self.group_id,
            "resource_type": self.resource_type,
            "title": self.title,
            "endpoint_ids": list(self.endpoint_ids),
            "evidence": copy.deepcopy(dict(self.evidence)),
        }


def empty_graph_container() -> Dict[str, Any]:
    """Return a new, JSON-serializable graph container at the current schema."""
    return {
        "schema": GRAPH_SCHEMA,
        "schema_version": GRAPH_SCHEMA_VERSION,
        "file_generations": {},
        "current_generation_by_identity": {},
        "endpoints": {},
        "relationships": {},
        "torrent_memberships": {},
        "resource_groups": {},
    }


def _validate_graph_container(graph: Mapping[str, Any]) -> None:
    if graph.get("schema") != GRAPH_SCHEMA \
            or graph.get("schema_version") != GRAPH_SCHEMA_VERSION:
        raise ValueError("unsupported relationship graph schema")
    for name in (
        "file_generations", "current_generation_by_identity", "endpoints",
        "relationships", "torrent_memberships", "resource_groups",
    ):
        section = graph.get(name)
        if not isinstance(section, Mapping):
            raise ValueError("relationship graph section {!r} must be a mapping".format(name))
        if name != "current_generation_by_identity" \
                and any(not isinstance(record, Mapping) for record in section.values()):
            raise ValueError("relationship graph section {!r} contains a non-record".format(name))
    for identity, generation_id in graph["current_generation_by_identity"].items():
        if generation_id not in graph["file_generations"]:
            raise ValueError("current generation {!r} for {!r} is missing".format(
                generation_id, identity))
    for relationship in graph["relationships"].values():
        if any(endpoint_id not in graph["endpoints"]
               for endpoint_id in relationship.get("endpoint_ids", [])):
            raise ValueError("relationship refers to a missing endpoint")


def read_graph_container(
    links_shard: Mapping[str, Any],
    extension_key: str = GRAPH_EXTENSION_KEY,
) -> Optional[Dict[str, Any]]:
    """Return a detached, validated graph stored in a links shard, if present."""
    value = links_shard.get(extension_key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("relationship graph must be a mapping")
    graph = copy.deepcopy(dict(value))
    _validate_graph_container(graph)
    return graph


def write_graph_container(
    links_shard: MutableMapping[str, Any],
    graph: Mapping[str, Any],
    extension_key: str = GRAPH_EXTENSION_KEY,
) -> None:
    """Store only the graph extension, leaving legacy link entries untouched."""
    _validate_graph_container(graph)
    links_shard[extension_key] = copy.deepcopy(dict(graph))


class RelationshipStore:
    """A tiny adapter over a caller-owned ``links`` shard mapping."""

    def __init__(
        self,
        links_shard: MutableMapping[str, Any],
        extension_key: str = GRAPH_EXTENSION_KEY,
    ) -> None:
        if not isinstance(links_shard, MutableMapping):
            raise TypeError("links_shard must be a mutable mapping")
        self._links_shard = links_shard
        self._extension_key = extension_key

    def read_graph(self) -> Dict[str, Any]:
        graph = read_graph_container(self._links_shard, self._extension_key)
        return graph if graph is not None else empty_graph_container()

    def write_graph(self, graph: Mapping[str, Any]) -> Dict[str, Any]:
        _validate_graph_container(graph)
        self._links_shard[self._extension_key] = copy.deepcopy(dict(graph))
        return copy.deepcopy(dict(graph))

    def put_torrent_membership(self, membership: TorrentMembership) -> str:
        graph = self.read_graph()
        graph["torrent_memberships"][membership.membership_id] = membership.to_dict()
        self.write_graph(graph)
        return membership.membership_id

    def put_resource_group(self, group: ResourceGroup) -> str:
        graph = self.read_graph()
        graph["resource_groups"][group.group_id] = group.to_dict()
        self.write_graph(graph)
        return group.group_id

    def merge_legacy_material(self, adapter: "LegacyLedgerAdapter") -> Dict[str, Any]:
        """Merge a detached legacy view without replacing graph-only records.

        Relationship observations update an existing edge only when their
        observation sequence is strictly newer. Generation selection follows
        the same rule, so stale/unknown observations cannot roll back facts.
        """
        graph = self.read_graph()
        incoming = adapter.to_graph()
        for section in ("file_generations", "endpoints"):
            graph[section].update(incoming[section])

        for relation_id, relation in incoming["relationships"].items():
            current = graph["relationships"].get(relation_id)
            incoming_seq = _as_observation_seq(
                relation.get("evidence", {}).get("observation_seq"))
            current_seq = _as_observation_seq(
                current.get("evidence", {}).get("observation_seq")) \
                if isinstance(current, Mapping) else -1
            current_generation_id = current.get("file_generation_id") \
                if isinstance(current, Mapping) else None
            incoming_generation_id = relation.get("file_generation_id")
            if (current is None or incoming_seq > current_seq
                    or (incoming_seq == current_seq
                        and current_generation_id != incoming_generation_id)):
                # Prefer a newer explicit observation, then a changed
                # fingerprint generation on sequence ties. Existing graph-only
                # edges remain unless their exact ledger edge was observed now.
                graph["relationships"][relation_id] = relation

        for identity, generation_id in incoming[
                "current_generation_by_identity"].items():
            candidate = graph["file_generations"].get(generation_id)
            current_id = graph["current_generation_by_identity"].get(identity)
            current = graph["file_generations"].get(current_id) \
                if current_id is not None else None
            candidate_seq = _as_observation_seq(candidate.get("observation_seq")) \
                if isinstance(candidate, Mapping) else -1
            current_seq = _as_observation_seq(current.get("observation_seq")) \
                if isinstance(current, Mapping) else -1
            if current_id is None or candidate_seq > current_seq \
                    or (candidate_seq == current_seq
                        and (current or {}).get("generation_id") != generation_id):
                graph["current_generation_by_identity"][identity] = generation_id

        self.write_graph(graph)
        return copy.deepcopy(graph)

    def relationships_for_generation(self, generation_id: str) -> List[Dict[str, Any]]:
        graph = self.read_graph()
        return [copy.deepcopy(relation) for relation in graph["relationships"].values()
                if relation.get("file_generation_id") == generation_id]

    def relationships_for_identity(self, identity_key: str) -> List[Dict[str, Any]]:
        graph = self.read_graph()
        generation_ids = {
            generation_id for generation_id, generation
            in graph["file_generations"].items()
            if generation.get("identity_key") == identity_key
        }
        return [copy.deepcopy(relation) for relation in graph["relationships"].values()
                if relation.get("file_generation_id") in generation_ids]

    def relationships_for_endpoint(self, endpoint_id: str) -> List[Dict[str, Any]]:
        graph = self.read_graph()
        return [copy.deepcopy(relation) for relation in graph["relationships"].values()
                if endpoint_id in relation.get("endpoint_ids", [])]

    def mark_missing_ledger_snapshot(
        self, relationship_id: str, snapshot: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Record snapshot-backed evidence without pretending the ledger exists."""
        graph = self.read_graph()
        current = graph["relationships"].get(relationship_id)
        seq = _as_observation_seq(snapshot.get("evidence", {}).get("observation_seq"))
        if current is not None and _as_observation_seq(
                current.get("evidence", {}).get("observation_seq")) > seq:
            return copy.deepcopy(current)
        relation = copy.deepcopy(dict(snapshot))
        relation["relationship_id"] = relationship_id
        relation["ledger_state"] = "missing_snapshot"
        relation.setdefault("relationship_type", "hardlink")
        relation.setdefault("evidence", {})
        generation = relation.pop("file_generation", None)
        endpoint_records = relation.pop("endpoint_records", [])
        generation_id = relation.get("file_generation_id")
        if generation_id and isinstance(generation, Mapping):
            graph["file_generations"].setdefault(generation_id, copy.deepcopy(dict(generation)))
            identity = generation.get("identity_key")
            if identity and identity not in graph["current_generation_by_identity"]:
                graph["current_generation_by_identity"][identity] = generation_id
        for endpoint in endpoint_records:
            if isinstance(endpoint, Mapping) and endpoint.get("endpoint_id"):
                graph["endpoints"].setdefault(
                    endpoint["endpoint_id"], copy.deepcopy(dict(endpoint)))
        graph["relationships"][relationship_id] = relation
        self.write_graph(graph)
        return copy.deepcopy(relation)


class LegacyLedgerAdapter:
    """Read legacy ledgers as deterministic normalized hardlink views.

    Pass the state mapping (or a mapping containing any subset of the four
    ledger names). The adapter never mutates that mapping. Relationship IDs
    include ledger provenance and the legacy key; endpoint IDs are based on
    the actual path pair, not the inode key, so repeated identities cannot
    overwrite distinct pairs.
    """

    LEDGER_NAMES = (
        "links", "music_album_map", "music_base_map", "adult_links",
    )

    _PATH_FIELDS = {
        "links": (("dl", "download", "source"), ("lib", "library", "organized")),
        "music_album_map": (("src", "download", "source"), ("view", "library", "organized")),
        # A base-map entry is provenance only; it confers no protected status.
        "music_base_map": (("src", "download", "source"), ("view", "library", "organized")),
        "adult_links": (("dl", "download", "source"), ("lib", "library", "organized")),
    }

    def __init__(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            raise TypeError("state must be a mapping")
        self._state = state

    @staticmethod
    def _path_value(entry: Mapping[str, Any], field_name: str) -> Optional[str]:
        value = entry.get(field_name)
        if value is None and field_name == "dl":
            value = entry.get("src")
        if value is None and field_name == "lib":
            value = entry.get("dst")
        if value is None or value == "":
            return None
        return str(value)

    def iter_relationships(self) -> Iterator[HardlinkRelationship]:
        for ledger_name in self.LEDGER_NAMES:
            ledger = self._state.get(ledger_name)
            if not isinstance(ledger, Mapping):
                continue
            fields = self._PATH_FIELDS[ledger_name]
            for legacy_key, raw_entry in sorted(
                ledger.items(), key=lambda item: str(item[0])
            ):
                if not isinstance(raw_entry, Mapping):
                    continue
                paths = [self._path_value(raw_entry, fields[0][0]),
                         self._path_value(raw_entry, fields[1][0])]
                if not all(paths):
                    continue
                source_key = str(legacy_key)
                evidence = copy.deepcopy(dict(raw_entry))
                identity = _identity_parts(legacy_key)
                generation_id: Optional[str] = None
                if identity is not None:
                    generation = FileObjectGeneration.create(
                        identity[0], identity[1],
                        fp_size=_as_optional_int(raw_entry.get("fp_size")),
                        fp_mtime=_as_optional_int(raw_entry.get("fp_mtime")),
                        observation_seq=_as_observation_seq(
                            raw_entry.get("observation_seq", 0)),
                    )
                    generation_id = generation.generation_id

                endpoint_specs = (
                    (paths[0], fields[0][1], fields[0][2]),
                    (paths[1], fields[1][1], fields[1][2]),
                )
                pair_id = _stable_id("pair", endpoint_specs)
                endpoints = tuple(
                    PathEndpoint(
                        _stable_id("endpoint", generation_id, path), path,
                        pair_id, side, role, generation_id)
                    for path, side, role in endpoint_specs
                )

                relationship_id = _stable_id(
                    "relationship", "hardlink", ledger_name, source_key, pair_id)
                yield HardlinkRelationship(
                    relationship_id=relationship_id,
                    pair_id=pair_id,
                    endpoints=endpoints,
                    file_generation_id=generation_id,
                    source_ledger=ledger_name,
                    source_key=source_key,
                    evidence=evidence,
                )

    def relationships(self) -> List[HardlinkRelationship]:
        return list(self.iter_relationships())

    def to_graph(self) -> Dict[str, Any]:
        graph = empty_graph_container()
        generations: Dict[str, FileObjectGeneration] = {}
        endpoints_by_generation: Dict[str, set] = {}
        for relationship in self.iter_relationships():
            graph["relationships"][relationship.relationship_id] = relationship.to_dict()
            for endpoint in relationship.endpoints:
                graph["endpoints"].setdefault(endpoint.endpoint_id, endpoint.to_dict())
                if relationship.file_generation_id is not None:
                    endpoints_by_generation.setdefault(
                        relationship.file_generation_id, set()).add(endpoint.endpoint_id)
            if relationship.file_generation_id is None:
                continue

            identity = _identity_parts(relationship.source_key)
            if identity is None:
                continue
            evidence = relationship.evidence
            generation = FileObjectGeneration.create(
                identity[0], identity[1],
                fp_size=_as_optional_int(evidence.get("fp_size")),
                fp_mtime=_as_optional_int(evidence.get("fp_mtime")),
                observation_seq=_as_observation_seq(
                    evidence.get("observation_seq", 0)),
            )
            generations[generation.generation_id] = generation

        for generation_id, generation in sorted(generations.items()):
            generation_record = generation.to_dict()
            generation_record["endpoint_ids"] = sorted(
                endpoints_by_generation.get(generation_id, set()))
            graph["file_generations"][generation_id] = generation_record
            identity = generation.identity_key
            current = graph["current_generation_by_identity"].get(identity)
            if current is None:
                graph["current_generation_by_identity"][identity] = generation_id
                continue
            current_generation = generations[current]
            if (generation.observation_seq > current_generation.observation_seq
                    or (generation.observation_seq == current_generation.observation_seq
                        and generation_id < current)):
                graph["current_generation_by_identity"][identity] = generation_id
        return graph


def read_graph(
    links_shard: Mapping[str, Any],
    extension_key: str = GRAPH_EXTENSION_KEY,
) -> Optional[Dict[str, Any]]:
    """Convenience alias for reading the graph extension as a detached dict."""
    return read_graph_container(links_shard, extension_key)


def write_graph(
    links_shard: MutableMapping[str, Any],
    graph: Mapping[str, Any],
    extension_key: str = GRAPH_EXTENSION_KEY,
) -> None:
    """Convenience alias for writing the graph extension on a links shard."""
    write_graph_container(links_shard, graph, extension_key)
