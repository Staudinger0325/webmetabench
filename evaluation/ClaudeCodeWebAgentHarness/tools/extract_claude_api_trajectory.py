#!/usr/bin/env python3
"""Extract readable reasoning, tool calls, and text from captured Anthropic SSE."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def iter_sse_events(body: str):
    for line in body.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            continue


def parse_round(body: str):
    blocks: dict[int, dict] = {}
    order: list[int] = []
    for event in iter_sse_events(body):
        index = event.get("index")
        event_type = event.get("type")
        if event_type == "content_block_start" and isinstance(index, int):
            content = event.get("content_block") or {}
            block = {
                "type": content.get("type", "unknown"),
                "name": content.get("name"),
                "id": content.get("id"),
                "text": content.get("thinking") or content.get("text") or "",
                "input": content.get("input") or {},
                "partial_json": "",
            }
            blocks[index] = block
            order.append(index)
        elif event_type == "content_block_delta" and isinstance(index, int):
            block = blocks.setdefault(index, {"type": "unknown", "text": "", "partial_json": ""})
            delta = event.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "thinking_delta":
                block["type"] = "thinking"
                block["text"] = block.get("text", "") + (delta.get("thinking") or "")
            elif delta_type == "text_delta":
                block["type"] = "text"
                block["text"] = block.get("text", "") + (delta.get("text") or "")
            elif delta_type == "input_json_delta":
                block["type"] = "tool_use"
                block["partial_json"] = block.get("partial_json", "") + (delta.get("partial_json") or "")
    result = []
    for index in order:
        block = blocks[index]
        if block.get("type") == "tool_use" and block.get("partial_json"):
            try:
                block["input"] = json.loads(block["partial_json"])
            except json.JSONDecodeError:
                block["input"] = block["partial_json"]
        result.append(block)
    return result


def extract(input_path: Path, output_path: Path):
    rounds = []
    with input_path.open(encoding="utf-8", errors="replace") as handle:
        for record_line in handle:
            try:
                record = json.loads(record_line)
            except json.JSONDecodeError:
                continue
            request = record.get("request") or {}
            if request.get("method") != "POST" or not str(request.get("path", "")).startswith("/v1/messages"):
                continue
            response = record.get("response") or {}
            rounds.append({
                "status": response.get("status"),
                "blocks": parse_round(response.get("body") or ""),
            })

    lines = [f"source: {input_path}", f"api_rounds: {len(rounds)}", ""]
    for number, item in enumerate(rounds, 1):
        lines.extend([f"ROUND {number}", f"http_status: {item['status']}"])
        if not item["blocks"]:
            lines.append("(no assistant content blocks captured)")
        for block in item["blocks"]:
            block_type = block.get("type")
            if block_type == "thinking":
                lines.extend(["thinking:", block.get("text", "").strip()])
            elif block_type == "tool_use":
                lines.extend([
                    "tool:",
                    str(block.get("name") or "unknown"),
                    "input:",
                    json.dumps(block.get("input"), ensure_ascii=False, indent=2),
                ])
            elif block_type == "text":
                lines.extend(["assistant:", block.get("text", "").strip()])
        lines.append("")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return len(rounds)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rounds = extract(args.input, args.output)
    print(json.dumps({"output": str(args.output), "api_rounds": rounds}))


if __name__ == "__main__":
    main()
