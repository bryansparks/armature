"""A workflow told in plain words, for people who don't read YAML.

``describe_workflow`` turns a workflow body into a title, its inputs, and one
sentence per step. ``diff_summaries`` compares two of those. Both are pure and
deterministic, so the same body always reads the same way.
"""
from __future__ import annotations

from typing import Any

from armature.server import defs
from armature.spec.describe import describe_stages, readable

STEP_FIELDS = ("label", "kind", "what", "after", "fan_out", "output", "optional", "retry")
WORKFLOW_FIELDS = ("title", "description", "inputs")


def _inputs(data: dict[str, Any]) -> list[dict[str, Any]]:
    contracts = data.get("contracts") if isinstance(data.get("contracts"), dict) else {}
    listed = contracts.get("inputs") if isinstance(contracts.get("inputs"), list) else []
    inputs = []
    for item in listed:
        if isinstance(item, str):
            inputs.append({"name": item})
        elif isinstance(item, dict) and item.get("name"):
            entry: dict[str, Any] = {"name": str(item["name"])}
            if isinstance(item.get("required"), bool):
                entry["required"] = item["required"]
            inputs.append(entry)
    return inputs


def describe_workflow(body: Any) -> dict[str, Any]:
    """The title, inputs, steps, and post-run steps of a workflow body, or an error when it is not a workflow."""
    data = body if isinstance(body, dict) else defs._quiet_load(body if isinstance(body, str) else None)
    if not isinstance(data, dict):
        return {"title": None, "description": "", "inputs": [], "steps": [], "post_run": [],
                "error": "The YAML could not be read as a workflow."}
    steps, post_run = describe_stages(data.get("stages"))
    return {"title": readable(data.get("name")) or None, "description": readable(data.get("description")),
            "inputs": _inputs(data), "steps": steps, "post_run": post_run, "error": None}


def _all_steps(summary: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {step["id"]: step for step in [*summary.get("steps", []), *summary.get("post_run", [])]}


def _same_apart_from_id(first: dict[str, Any], second: dict[str, Any]) -> bool:
    return all(first.get(field) == second.get(field) for field in STEP_FIELDS if field != "label")


def diff_summaries(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Steps added, removed, changed (with the fields that differ), and renamed, from two describe_workflow results."""
    before, after = _all_steps(old), _all_steps(new)
    added = [step_id for step_id in after if step_id not in before]
    removed = [step_id for step_id in before if step_id not in after]
    renamed = []
    for old_id in list(removed):
        match = next((new_id for new_id in added if _same_apart_from_id(before[old_id], after[new_id])), None)
        if match is not None:
            renamed.append({"from": old_id, "to": match})
            removed.remove(old_id)
            added.remove(match)
    changed = []
    for step_id in after:
        if step_id not in before:
            continue
        fields = [field for field in STEP_FIELDS if before[step_id].get(field) != after[step_id].get(field)]
        if not fields and before[step_id].get("fingerprint") != after[step_id].get("fingerprint"):
            fields = ["details"]
        if fields:
            changed.append({"id": step_id, "fields": fields})
    return {"added": added, "removed": removed, "changed": changed, "renamed": renamed,
            "workflow": [field for field in WORKFLOW_FIELDS if old.get(field) != new.get(field)]}
