"""Workflow loading and graph helpers.

The bundled JSONs are API-format graphs (what ``/prompt`` accepts), stored
under ``h3turing/data/``. They are field-tested configurations - resist the
urge to "clean them up"; every explicit parameter exists because v3-API nodes
do not apply server-side defaults over /prompt (missing one = HTTP 400).
"""

from __future__ import annotations

import copy
import json
from importlib import resources
from pathlib import Path
from typing import Any

PROMPT_PLACEHOLDER = "__H3_PROMPT__"


def load(name: str | Path) -> dict[str, Any]:
    """Load a bundled workflow or a local JSON file as a deep-copyable API graph.

    ``name`` is either an existing local file path or a bundled data file name
    (with or without .json), e.g. ``"h3_w4a8_t2v_compat_api"``.
    """
    path = Path(name)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    key = str(name)
    if not key.endswith(".json"):
        key += ".json"
    text = resources.files("h3turing").joinpath("data", key).read_text(encoding="utf-8")
    return json.loads(text)


def set_prompt(graph: dict[str, Any], text: str) -> dict[str, Any]:
    """Replace the ``__H3_PROMPT__`` placeholder (in place). Returns the graph."""
    hits = 0
    for node in graph.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if inputs and inputs.get("prompt") == PROMPT_PLACEHOLDER:
            inputs["prompt"] = text
            hits += 1
    if hits == 0:
        raise ValueError(
            f"no {PROMPT_PLACEHOLDER!r} placeholder found - this workflow may already "
            "have a prompt baked in; set node prompt directly instead"
        )
    return graph


def set_seed(graph: dict[str, Any], seed: int) -> dict[str, Any]:
    """Set the noise seed (in place). Returns the graph."""
    for node in graph.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if inputs and "noise_seed" in inputs:
            inputs["noise_seed"] = int(seed)
    return graph


def set_image(graph: dict[str, Any], image_ref: str) -> dict[str, Any]:
    """Inject an uploaded image reference into every ``LoadImage`` node (in place)."""
    ref = (image_ref or "").strip().replace("\\", "/")
    if not ref:
        raise ValueError("image_ref must be a non-empty string")
    hits = 0
    for node in graph.values():
        if not isinstance(node, dict) or node.get("class_type") != "LoadImage":
            continue
        inputs = node.get("inputs")
        if isinstance(inputs, dict) and "image" in inputs:
            inputs["image"] = ref
            hits += 1
    if hits == 0:
        raise ValueError("no LoadImage node found in workflow graph")
    return graph


def set_output_prefix(graph: dict[str, Any], prefix: str) -> dict[str, Any]:
    """Update ``filename_prefix`` on output nodes (in place). Returns the graph."""
    clean = (prefix or "").strip()
    if not clean:
        raise ValueError("prefix must be a non-empty string")
    hits = 0
    for node in graph.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if isinstance(inputs, dict) and "filename_prefix" in inputs:
            inputs["filename_prefix"] = clean
            hits += 1
    if hits == 0:
        raise ValueError("no node with filename_prefix found in workflow graph")
    return graph


def set_video_size(graph: dict[str, Any], width: int | None = None,
                   height: int | None = None, length: int | None = None) -> dict[str, Any]:
    """Update video dimensions/frame count on H3 generation & resize nodes (in place)."""
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        ctype = node.get("class_type", "")
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        if ctype in ("MiniMaxH3ImageToVideo", "ResizeImageMaskNode", "ImageScale"):
            if width is not None and "width" in inputs:
                inputs["width"] = int(width)
            if height is not None and "height" in inputs:
                inputs["height"] = int(height)
            if length is not None and "length" in inputs:
                inputs["length"] = int(length)
    return graph


def inspect_graph(graph: dict[str, Any]) -> dict[str, Any]:
    """Summarize key runtime inputs (images, seeds, prefixes, dimensions) for dry-run verification."""
    images: list[str] = []
    seeds: list[int] = []
    prefixes: list[str] = []
    sizes: list[dict[str, Any]] = []
    for nid, node in graph.items():
        if not isinstance(node, dict):
            continue
        ctype = node.get("class_type", "")
        inputs = node.get("inputs") or {}
        if ctype == "LoadImage" and "image" in inputs:
            images.append(str(inputs["image"]))
        if "noise_seed" in inputs:
            seeds.append(int(inputs["noise_seed"]))
        if "filename_prefix" in inputs:
            prefixes.append(str(inputs["filename_prefix"]))
        if ctype == "MiniMaxH3ImageToVideo":
            sizes.append({
                "node": str(nid),
                "width": inputs.get("width"),
                "height": inputs.get("height"),
                "length": inputs.get("length"),
            })
    return {
        "images": images,
        "seeds": seeds,
        "prefixes": prefixes,
        "sizes": sizes,
    }


def render(graph: dict[str, Any]) -> dict[str, Any]:
    """Deep copy ready for JSON serialization to /prompt."""
    return copy.deepcopy(graph)
