"""Workflow stages told in plain words, with no server imports, so the engine and the server share one describer.

``describe_step`` turns one stage into its label, kind, a sentence on what it does, and what it waits for.
``stage_graph`` keeps each stage's id and what it waits for, which the engine sends on ``run_start``.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SENTENCE_MAX = 240

_COMMENT = re.compile(r"\{#.*?#\}", re.S)
_BLOCK = re.compile(r"\{%.*?%\}", re.S)
_EXPRESSION = re.compile(r"\{\{(.*?)\}\}", re.S)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def _placeholder(expression: str) -> str:
    reference = " ".join(expression.split("|", 1)[0].split())
    return f"⟨{reference}⟩" if reference else ""


def readable(text: Any) -> str:
    """Text with Jinja comments and blocks dropped and every {{ x }} shown as ⟨x⟩, on one line."""
    if not isinstance(text, str):
        return ""
    text = _BLOCK.sub("", _COMMENT.sub("", text))
    text = _EXPRESSION.sub(lambda match: _placeholder(match.group(1)), text)
    return " ".join(text.split())


def first_sentence(text: Any) -> str:
    flat = readable(text)
    sentence = _SENTENCE_END.split(flat, 1)[0]
    return sentence if len(sentence) <= SENTENCE_MAX else sentence[:SENTENCE_MAX - 1].rstrip() + "…"


def _reference(source: Any) -> str:
    flat = readable(source)
    return flat if flat.startswith("⟨") else f"⟨{flat}⟩"


def _kind(stage: dict[str, Any]) -> str:
    if stage.get("role") or stage.get("agent"):
        return "llm"
    if stage.get("tool_call"):
        return "tool"
    if stage.get("gate"):
        return "gate"
    if stage.get("subagent_spec"):
        return "subagent"
    if stage.get("adapter"):
        return "script"
    return "other"


def _what(stage: dict[str, Any], kind: str) -> str:
    if kind == "llm":
        role = stage.get("role") if isinstance(stage.get("role"), dict) else {}
        name = readable(role.get("name")) or readable(stage.get("agent")) or "A model"
        sentence = first_sentence(role.get("description"))
        return f"{name}: {sentence}" if sentence else name
    if kind == "tool":
        tool = stage["tool_call"] if isinstance(stage["tool_call"], dict) else {}
        return f"Calls tool {readable(tool.get('name')) or 'unnamed'}"
    if kind == "gate":
        return "Waits for human approval"
    if kind == "subagent":
        return f"Starts workflow {readable(stage.get('subagent_spec'))}"
    if kind == "script":
        return f"Runs script {readable(stage.get('adapter'))}"
    return "Does nothing yet"


def _label(stage: dict[str, Any], step_id: str) -> str:
    role = stage.get("role")
    if isinstance(role, dict) and readable(role.get("name")):
        return readable(role.get("name"))
    words = re.sub(r"[-_]+", " ", step_id).strip()
    return words[:1].upper() + words[1:] if words else step_id


def _output(stage: dict[str, Any]) -> str:
    if stage.get("output_mode") != "guided_json":
        return "text"
    schema = stage.get("output_schema") if isinstance(stage.get("output_schema"), dict) else {}
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    fields = [str(name) for name in (required or list(properties))]
    return f"structured: {', '.join(fields)}" if fields else "structured"


def _retry(stage: dict[str, Any], step_id: str) -> str | None:
    on_fail = stage.get("on_fail") if isinstance(stage.get("on_fail"), dict) else {}
    loop = on_fail.get("loop") if isinstance(on_fail.get("loop"), dict) else None
    if loop is None:
        return None
    times = loop.get("max", 3)
    target = str(loop.get("stage") or step_id)
    if target == step_id:
        return f"Tries again up to {times} times if it fails"
    return f"If it fails, goes back to {target}, up to {times} times"


def _fingerprint(stage: dict[str, Any]) -> str:
    text = json.dumps(stage, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def describe_step(stage: Any, index: int) -> dict[str, Any]:
    stage = stage if isinstance(stage, dict) else {}
    step_id = str(stage.get("id") or f"step-{index + 1}")
    kind = _kind(stage)
    after = stage.get("depends_on") if isinstance(stage.get("depends_on"), list) else []
    step: dict[str, Any] = {"id": step_id, "label": _label(stage, step_id), "kind": kind,
                            "what": _what(stage, kind), "after": [str(item) for item in after],
                            "output": _output(stage), "fan_out": None, "optional": stage.get("fail_as_value") is True,
                            "retry": _retry(stage, step_id), "fingerprint": _fingerprint(stage)}
    if stage.get("fan_out"):
        step["fan_out"] = (f"for each item in {_reference(stage.get('partition_source'))}, "
                           f"up to {stage['fan_out']} at a time")
    return step


GRAPH_FIELDS = ("id", "after")


def describe_stages(stages: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Each stage described, split into the run's steps and its post-run steps."""
    steps: list[dict[str, Any]] = []
    post_run: list[dict[str, Any]] = []
    for index, stage in enumerate(stages if isinstance(stages, list) else []):
        (post_run if isinstance(stage, dict) and stage.get("post_run") is True else steps).append(
            describe_step(stage, index))
    return steps, post_run


def graph_of(steps: list[dict[str, Any]], post_run: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Described steps cut to GRAPH_FIELDS, so no label, prompt, or description leaves with them."""
    return {"steps": [{field: step.get(field) for field in GRAPH_FIELDS} for step in steps],
            "post_run": [{field: step.get(field) for field in GRAPH_FIELDS} for step in post_run]}


def stage_graph(stages: Any) -> dict[str, list[dict[str, Any]]]:
    """The stages' graph: steps and post-run steps, each with GRAPH_FIELDS."""
    return graph_of(*describe_stages(stages))
