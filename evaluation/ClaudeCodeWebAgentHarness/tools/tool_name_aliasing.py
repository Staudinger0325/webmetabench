#!/usr/bin/env python3
"""Deterministic Anthropic tool-name aliases for Gemini-compatible backends."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any


_INVALID_TOOL_NAME = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_TOOL_NAME_LENGTH = 64


def _base_alias(name: str) -> str:
    parts = name.split("__")
    candidate = parts[-1] if len(parts) >= 3 and parts[0] == "mcp" else name
    candidate = _INVALID_TOOL_NAME.sub("_", candidate).strip("_")
    if not candidate:
        candidate = "tool"
    if candidate[0].isdigit():
        candidate = f"tool_{candidate}"
    return candidate[:_MAX_TOOL_NAME_LENGTH]


def _unique_alias(name: str, used: set[str]) -> str:
    candidate = _base_alias(name)
    if candidate not in used:
        return candidate

    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    suffix = f"_{digest}"
    candidate = f"{candidate[: _MAX_TOOL_NAME_LENGTH - len(suffix)]}{suffix}"
    counter = 2
    while candidate in used:
        suffix = f"_{digest}_{counter}"
        base = _base_alias(name)
        candidate = f"{base[: _MAX_TOOL_NAME_LENGTH - len(suffix)]}{suffix}"
        counter += 1
    return candidate


def _replace_tool_use_names(value: Any, mapping: dict[str, str]) -> None:
    if isinstance(value, list):
        for item in value:
            _replace_tool_use_names(item, mapping)
        return
    if not isinstance(value, dict):
        return

    if value.get("type") == "tool_use":
        name = value.get("name")
        if isinstance(name, str) and name in mapping:
            value["name"] = mapping[name]

    for child in value.values():
        _replace_tool_use_names(child, mapping)


def alias_anthropic_request(
    body: bytes,
) -> tuple[bytes, dict[str, str], dict[str, str]]:
    """Alias declared tools and matching historical tool_use blocks."""
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return body, {}, {}

    tools = payload.get("tools")
    if not isinstance(tools, list):
        return body, {}, {}

    canonical_to_alias: dict[str, str] = {}
    used: set[str] = set()
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            continue
        alias = _unique_alias(name, used)
        used.add(alias)
        canonical_to_alias[name] = alias

    if not canonical_to_alias:
        return body, {}, {}

    transformed = copy.deepcopy(payload)
    for tool in transformed["tools"]:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if isinstance(name, str) and name in canonical_to_alias:
            tool["name"] = canonical_to_alias[name]

    _replace_tool_use_names(transformed.get("messages", []), canonical_to_alias)
    encoded = json.dumps(
        transformed, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    alias_to_canonical = {
        alias: canonical for canonical, alias in canonical_to_alias.items()
    }
    return encoded, canonical_to_alias, alias_to_canonical


def _restore_tool_use_names(value: Any, mapping: dict[str, str]) -> bool:
    changed = False
    if isinstance(value, list):
        for item in value:
            changed = _restore_tool_use_names(item, mapping) or changed
        return changed
    if not isinstance(value, dict):
        return False

    if value.get("type") == "tool_use":
        name = value.get("name")
        if isinstance(name, str) and name in mapping:
            value["name"] = mapping[name]
            changed = True

    for child in value.values():
        changed = _restore_tool_use_names(child, mapping) or changed
    return changed


def restore_anthropic_response(
    body: bytes, alias_to_canonical: dict[str, str]
) -> tuple[bytes, bool]:
    """Restore exact aliases in Anthropic JSON or SSE response bodies."""
    if not alias_to_canonical:
        return body, False

    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body, False

    if text.lstrip().startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return body, False
        changed = _restore_tool_use_names(payload, alias_to_canonical)
        if not changed:
            return body, False
        return (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            ),
            True,
        )

    changed = False
    output: list[str] = []
    for line in text.splitlines(keepends=True):
        raw_line = line.rstrip("\r\n")
        newline = line[len(raw_line) :]
        if not raw_line.startswith("data:"):
            output.append(line)
            continue

        prefix, data = raw_line.split(":", 1)
        leading = data[: len(data) - len(data.lstrip())]
        content = data.lstrip()
        if not content or content == "[DONE]":
            output.append(line)
            continue
        try:
            event = json.loads(content)
        except json.JSONDecodeError:
            output.append(line)
            continue
        event_changed = _restore_tool_use_names(event, alias_to_canonical)
        if event_changed:
            changed = True
            encoded = json.dumps(
                event, ensure_ascii=False, separators=(",", ":")
            )
            output.append(f"{prefix}:{leading}{encoded}{newline}")
        else:
            output.append(line)

    if not changed:
        return body, False
    return "".join(output).encode("utf-8"), True

