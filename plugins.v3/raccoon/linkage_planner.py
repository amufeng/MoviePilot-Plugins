# -*- coding: utf-8 -*-
"""Pure linkage planner over one detached filesystem/state snapshot.

This module deliberately has no plugin, state-store, logging, downloader, or
filesystem dependencies. Collection is owned by LinkageMixin; the planner
consumes serialized observations and returns the operations to enqueue.
There is exactly one judgment logic (feng, 2026-12-18): no legacy planner,
no shadow comparison, no execution-engine selector.
"""
import copy
import stat



def _identity_matches(key, observation):
    if not isinstance(key, str) or ":" not in key:
        return False
    observed = observation or {}
    try:
        return (int(key.split(":", 1)[0]) == int(observed.get("dev"))
                and int(key.split(":", 1)[1]) == int(observed.get("ino")))
    except (TypeError, ValueError, OverflowError):
        return False


def _gate_verdict(fact, choice, relation):
    """Evaluate captured gate evidence without performing any reads or writes."""
    gate = {"verdict": "blocked", "code": "unknown", "reason": "事实不足，安全闸关闭"}
    if not fact.get("eligible"):
        gate.update(code="pair_ineligible", reason=fact.get("eligibility_reason") or "配对不属于已验证目录对")
        return gate
    if not relation:
        gate.update(code="relationship_missing", reason="找不到规范化配对关系")
        return gate
    target_side = choice["target_side"]
    counterpart_side = "right" if target_side == "left" else "left"
    target_state = fact.get(target_side + "_state", "unknown")
    counterpart_state = fact.get(counterpart_side + "_state", "unknown")
    if target_state == "unknown" or counterpart_state == "unknown":
        gate.update(code="observation_unknown", reason="文件状态无法核验")
        return gate
    if not fact.get(target_side + "_in_scope") or not fact.get(counterpart_side + "_in_scope"):
        gate.update(code="target_out_of_scope", reason="配对路径不在已配置根目录内")
        return gate
    if not fact.get(target_side + "_path_valid", True) or not fact.get(
            counterpart_side + "_path_valid", True):
        gate.update(code="path_unverifiable", reason="路径包含符号链接或无法安全核验")
        return gate
    replacing = bool(choice.get("generation_replaced") and fact.get("lane") == "video"
                     and counterpart_side == "left")
    if replacing and _identity_matches(fact.get("key"), fact.get(counterpart_side + "_stat")):
        gate.update(code="counterpart_restored", reason="配对的原文件身份已恢复")
        return gate
    if counterpart_state != "missing" and not replacing:
        gate.update(code="counterpart_restored", reason="配对的另一侧已恢复或仍然存在")
        return gate
    if target_state != "present":
        gate.update(code="target_missing", reason="目标文件已不存在")
        return gate
    target_stat = fact.get(target_side + "_stat") or {}
    if not _identity_matches(fact.get("key"), target_stat):
        gate.update(code="identity_mismatch", reason="目标文件身份与登记不一致")
        return gate
    entry = fact.get("entry") or {}
    for field, stat_field in (("fp_size", "size"), ("fp_mtime", "mtime")):
        expected = entry.get(field)
        actual = target_stat.get(stat_field)
        if expected is not None:
            try:
                same = int(expected) == int(actual)
            except (TypeError, ValueError, OverflowError):
                same = False
            if not same:
                gate.update(code="fingerprint_mismatch", reason="目标文件指纹与登记不一致")
                return gate
    try:
        mode = int(target_stat.get("mode"))
    except (TypeError, ValueError, OverflowError):
        mode = 0
    if not stat.S_ISREG(mode):
        gate.update(code="not_regular_file", reason="目标不再是普通文件")
        return gate
    try:
        nlink = int(target_stat.get("nlink"))
    except (TypeError, ValueError, OverflowError):
        nlink = 0
    if nlink != 1:
        gate.update(code="not_single_link", reason="目标文件仍有其他硬链接")
        return gate
    gate.update(verdict="pass", code="ok", reason="快照内的删除安全闸已通过")
    return gate


def _common_suppressions(fact):
    suppressions = list(fact.get("suppressions") or [])
    return sorted(set(str(code) for code in suppressions))


def _operation(fact, choice, relation):
    gate = _gate_verdict(fact, choice, relation)
    suppressions = _common_suppressions(fact)
    action = "enqueue" if gate["verdict"] == "pass" and not suppressions else "blocked"
    if choice.get("generation_replaced"):
        reason, scene = choice["reason"], choice["scene"]
    else:
        # A media lane changes provenance/presentation, not the semantic plan.
        # Keep the plan itself label-neutral; the detector materializes the
        # lane-specific reason and scene only after selecting this operation.
        reason, scene = "配对关系中的一个端点已缺失", "联动删除"
    relationship_facts = (copy.deepcopy(relation)
                          if isinstance(relation, dict) else None)
    if relationship_facts is not None:
        relationship_facts.pop("endpoints", None)
    return {
        "operation_type": "delete-file",
        "lane": fact["lane"],
        "source_queue": fact["source_queue"],
        "ledger": fact["ledger"],
        "source_ledger": (relation or {}).get("source_ledger", fact.get("ledger")),
        "relationship_id": (relation or {}).get("relationship_id"),
        "relationship_key": fact["key"],
        "operation_id": ((relation or {}).get("relationship_id")
                         or f'{fact["ledger"]}:{fact["key"]}'),
        "target": choice["target"],

        "counterpart": choice["counterpart"],
        "origin": choice["origin"],
        "reason": reason,
        "scene": scene,
        "action": action,
        "action_blockers": suppressions,
        "gate": gate,
        "facts": {
            "entry": copy.deepcopy(fact.get("entry")),
            "left_path": fact.get("left_path"),
            "right_path": fact.get("right_path"),
            "left_state": fact.get("left_state"),
            "right_state": fact.get("right_state"),
            "left_stat": copy.deepcopy(fact.get("left_stat")),
            "right_stat": copy.deepcopy(fact.get("right_stat")),
            "left_in_scope": bool(fact.get("left_in_scope")),
            "right_in_scope": bool(fact.get("right_in_scope")),
            "relationship_id": (relation or {}).get("relationship_id"),
            "relationship": relationship_facts,
            "source_ledger": (relation or {}).get("source_ledger", fact.get("ledger")),
            "generation_id": (relation or {}).get("file_generation_id"),
            "generation": copy.deepcopy((fact.get("generation_records") or {}).get(
                (relation or {}).get("file_generation_id"))),
            "fingerprint": {"fp_size": (fact.get("entry") or {}).get("fp_size"),
                            "fp_mtime": (fact.get("entry") or {}).get("fp_mtime")},
            "capabilities": copy.deepcopy(fact.get("capabilities") or {}),
            "generation_replaced": bool(choice.get("generation_replaced")),
        },
    }


def _choice(snapshot, fact, relation):
    """Interpret normalized graph edges and endpoint records independently."""
    if not relation or not fact.get("eligible"):
        return None
    lane = fact.get("lane")
    endpoint_records = snapshot.get("graph", {}).get("endpoints", {})
    endpoints = relation.get("endpoints") or [
        endpoint_records.get(endpoint_id, {})
        for endpoint_id in relation.get("endpoint_ids", ())]
    paths = {str(item.get("path")) for item in endpoints if isinstance(item, dict)}
    # A graph edge only qualifies if its endpoint pair is exactly represented
    # in this captured fact; stale/path-drifted edges are not candidates.
    if paths != {str(fact.get("left_path")), str(fact.get("right_path"))}:
        return None
    left = fact.get("left_state", "unknown")
    right = fact.get("right_state", "unknown")
    if left == "unknown" or right == "unknown":
        return None
    # The graph generation must remain the selected generation. A stale edge
    # whose identity points at another selected generation is not actionable.
    generation = relation.get("file_generation_id")
    generation_by_identity = snapshot.get("graph", {}).get(
        "current_generation_by_identity", {})
    identity = fact.get("key")
    current = generation_by_identity.get(identity)
    if current is not None and generation is not None and current != generation:
        return None
    replaced = (lane == "video" and left == right == "present"
                and not _identity_matches(identity, fact.get("left_stat")))
    if left == right == "present" and not replaced:
        return None
    if left == right == "missing":
        return None
    if replaced:
        target_side, origin = "right", "lib"
    elif left == "missing" and right == "present":
        target_side, origin = "right", "lib"
    elif right == "missing" and left == "present":
        target_side, origin = "left", "dl"
    else:
        return None
    if lane == "video" and replaced:
        reason, scene = "媒体库路径已被新身份替换", "generation-replaced"
    elif target_side == "right":
        reason = fact.get("left_missing_reason", "整理侧端点已缺失")
        scene = fact.get("left_missing_scene", "left-deleted")
    else:
        reason = fact.get("right_missing_reason", "下载/原件侧端点已缺失")
        scene = fact.get("right_missing_scene", "right-deleted")
    return {"target_side": target_side,
            "target": fact.get(target_side + "_path"),
            "counterpart": fact.get(("right" if target_side == "left" else "left") + "_path"),
            "origin": origin, "generation_replaced": replaced,
            "reason": reason, "scene": scene}


def plan_operations(snapshot):
    """Graph-first planner over relationships and generations."""
    fact_index = {(fact.get("ledger"), fact.get("key")): fact
                  for fact in snapshot.get("facts", ()) if fact.get("ledger")}
    graph_relations = snapshot.get("graph", {}).get("relationships", {})
    plans = []
    for relation in graph_relations.values():
        if not isinstance(relation, dict):
            continue
        ledger = relation.get("source_ledger")
        key = relation.get("source_key")
        marker = (ledger, str(key))
        fact = fact_index.get(marker)
        if fact is None:
            continue
        choice = _choice(snapshot, fact, relation)
        if choice is not None:
            plans.append(_operation(fact, choice, relation))
    return sorted(plans, key=_plan_sort_key)


def _plan_sort_key(plan):
    return (plan.get("operation_type", ""), plan.get("target") or "",
            plan.get("source_queue", ""), str(plan.get("relationship_key", "")),
            str(plan.get("relationship_id") or plan.get("operation_id") or ""))
