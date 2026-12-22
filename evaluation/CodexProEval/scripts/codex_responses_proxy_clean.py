#!/usr/bin/env python3
"""Protocol-only bridge from complete LiteLLM Responses JSON to Codex SSE.

This bridge deliberately contains no semantic completion policy. Each incoming
Codex request produces exactly one upstream model request. It never inspects
answer wording, retries model content, injects continuation prompts, forces a
tool call, or applies provider-specific agent behavior.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


HOP_HEADERS = {
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--log", required=True, type=Path)
    return parser.parse_args()


def binary_placeholder(value: str) -> str:
    if ";base64," not in value or not value.startswith("data:"):
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"<inline-binary omitted chars={len(value)} sha256={digest}>"


def sanitize(value):
    if isinstance(value, dict):
        return {
            key: "[REDACTED]"
            if key.lower() in {"authorization", "api-key", "x-api-key"}
            else sanitize(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [sanitize(child) for child in value]
    if isinstance(value, str):
        return binary_placeholder(value)
    return value


def web_eval_tools_only(tools):
    """Expose the same browser-only tool surface used by the Claude harness."""
    if not isinstance(tools, list):
        return tools
    allowed = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = str(tool.get("type") or "")
        name = str(tool.get("name") or "")
        if tool_type == "namespace" and name == "mcp__web_eval":
            allowed.append(tool)
        elif tool_type == "function" and (
            name.startswith("mcp__web_eval__") or name.startswith("web_eval_")
        ):
            allowed.append(tool)
    return allowed


def event(event_type: str, sequence: int, **values) -> dict:
    return {"type": event_type, "sequence_number": sequence, **values}


def text_from_item(item: dict) -> str:
    parts = item.get("summary") or item.get("content") or []
    return "".join(
        part["text"]
        for part in parts if isinstance(parts, list)
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    )


def add_structural_message_phases(response: dict) -> dict:
    """Map response structure to Codex phases without reading message content.

    A message accompanying a function call is commentary. A text-only model
    response is final, matching Anthropic's tool_use/end_turn boundary. This is
    deterministic protocol adaptation, not a QA-report or progress classifier.
    """
    normalized = dict(response)
    raw_output = response.get("output") or []
    has_function_call = any(
        isinstance(item, dict) and item.get("type") == "function_call"
        for item in raw_output
    )
    output = []
    for raw_item in raw_output:
        if not isinstance(raw_item, dict):
            output.append(raw_item)
            continue
        item = dict(raw_item)
        if item.get("type") == "message" and not item.get("phase"):
            item["phase"] = "commentary" if has_function_call else "final_answer"
        output.append(item)
    normalized["output"] = output
    return normalized


def render_responses_sse(response: dict) -> bytes:
    response = add_structural_message_phases(response)
    events: list[dict] = []
    sequence = 0

    def add(event_type: str, **values) -> None:
        nonlocal sequence
        events.append(event(event_type, sequence, **values))
        sequence += 1

    created = dict(response)
    created["status"] = "in_progress"
    created["output"] = []
    add("response.created", response=created)
    add("response.in_progress", response=created)

    for output_index, original_item in enumerate(response.get("output") or []):
        if not isinstance(original_item, dict):
            continue
        item = dict(original_item)
        item_type = item.get("type")
        if item_type == "function_call" and str(item.get("name", "")).startswith(
            "mcp__web_eval__"
        ):
            item["namespace"] = "mcp__web_eval"
            item["name"] = str(item["name"])[len("mcp__web_eval__") :]
        if item_type == "reasoning":
            reasoning_text = text_from_item(item)
            item["summary"] = [{"type": "summary_text", "text": reasoning_text}]
            item.pop("content", None)

        added_item = dict(item)
        added_item["status"] = "in_progress"
        if item_type in {"message", "reasoning"}:
            added_item["content"] = []
            added_item.pop("summary", None)
        if item_type == "function_call":
            added_item["arguments"] = ""
        add("response.output_item.added", output_index=output_index, item=added_item)

        if item_type == "reasoning":
            text = text_from_item(item)
            add(
                "response.reasoning_summary_part.added",
                item_id=item.get("id"),
                output_index=output_index,
                summary_index=0,
                part={"type": "summary_text", "text": ""},
            )
            if text:
                add(
                    "response.reasoning_summary_text.delta",
                    item_id=item.get("id"),
                    output_index=output_index,
                    summary_index=0,
                    delta=text,
                )
            add(
                "response.reasoning_summary_text.done",
                item_id=item.get("id"),
                output_index=output_index,
                summary_index=0,
                text=text,
            )
            add(
                "response.reasoning_summary_part.done",
                item_id=item.get("id"),
                output_index=output_index,
                summary_index=0,
                part={"type": "summary_text", "text": text},
            )
        elif item_type == "message":
            text = text_from_item(item)
            empty_part = {"type": "output_text", "annotations": [], "text": ""}
            add(
                "response.content_part.added",
                item_id=item.get("id"),
                output_index=output_index,
                content_index=0,
                part=empty_part,
            )
            if text:
                add(
                    "response.output_text.delta",
                    item_id=item.get("id"),
                    output_index=output_index,
                    content_index=0,
                    delta=text,
                )
            add(
                "response.output_text.done",
                item_id=item.get("id"),
                output_index=output_index,
                content_index=0,
                text=text,
            )
            add(
                "response.content_part.done",
                item_id=item.get("id"),
                output_index=output_index,
                content_index=0,
                part={"type": "output_text", "annotations": [], "text": text},
            )
        elif item_type == "function_call":
            arguments = item.get("arguments") or "{}"
            add(
                "response.function_call_arguments.delta",
                item_id=item.get("id"),
                output_index=output_index,
                delta=arguments,
            )
            add(
                "response.function_call_arguments.done",
                item_id=item.get("id"),
                output_index=output_index,
                arguments=arguments,
            )
        add("response.output_item.done", output_index=output_index, item=item)

    completed = dict(response)
    completed["status"] = "completed"
    add("response.completed", response=completed)
    chunks = [
        f"event: {entry['type']}\ndata: "
        f"{json.dumps(entry, ensure_ascii=False, separators=(',', ':'))}\n\n"
        for entry in events
    ]
    chunks.append("data: [DONE]\n\n")
    return "".join(chunks).encode("utf-8")


def build_handler(upstream: str, log_path: Path):
    parsed = urlsplit(upstream)
    log_lock = threading.Lock()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _format, *_args):
            return

        def do_GET(self):
            self.forward()

        def do_POST(self):
            self.forward()

        def forward(self):
            started = time.monotonic()
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_request = self.rfile.read(length) if length else b""
            request_json = None
            try:
                request_json = json.loads(raw_request) if raw_request else None
            except json.JSONDecodeError:
                pass

            original_stream = bool(
                self.command == "POST"
                and self.path.split("?", 1)[0].endswith("/responses")
                and isinstance(request_json, dict)
                and request_json.get("stream") is True
            )
            forwarded_json = dict(request_json) if isinstance(request_json, dict) else None
            original_tool_count = None
            forwarded_tool_count = None
            if forwarded_json is not None:
                if isinstance(forwarded_json.get("tools"), list):
                    original_tool_count = len(forwarded_json["tools"])
                    forwarded_json["tools"] = web_eval_tools_only(forwarded_json["tools"])
                    forwarded_tool_count = len(forwarded_json["tools"])
                if original_stream:
                    forwarded_json["stream"] = False
                raw_request = json.dumps(forwarded_json).encode("utf-8")

            headers = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in HOP_HEADERS
            }
            headers["Host"] = parsed.netloc
            headers["Content-Length"] = str(len(raw_request))
            if original_stream:
                headers["Accept"] = "application/json"

            connection_type = (
                http.client.HTTPSConnection
                if parsed.scheme == "https"
                else http.client.HTTPConnection
            )
            connection = connection_type(parsed.hostname, parsed.port, timeout=3600)
            try:
                connection.request(
                    self.command, self.path, body=raw_request, headers=headers
                )
                upstream_response = connection.getresponse()
                status = upstream_response.status
                response_headers = dict(upstream_response.getheaders())
                raw_response = upstream_response.read()
            finally:
                connection.close()

            outgoing = raw_response
            outgoing_type = response_headers.get("Content-Type", "application/json")
            if original_stream and 200 <= status < 300:
                try:
                    outgoing = render_responses_sse(json.loads(raw_response))
                    outgoing_type = "text/event-stream; charset=utf-8"
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass

            self.send_response(status)
            self.send_header("Content-Type", outgoing_type)
            self.send_header("Content-Length", str(len(outgoing)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(outgoing)

            try:
                decoded_response = json.loads(raw_response)
            except (json.JSONDecodeError, UnicodeDecodeError):
                decoded_response = raw_response.decode("utf-8", errors="replace")
            record = {
                "timestamp": time.time(),
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                "clean_codex": True,
                "upstream_request_count": 1,
                "semantic_retry_count": 0,
                "request": {
                    "method": self.command,
                    "path": self.path,
                    "headers": sanitize(dict(self.headers)),
                    "json": sanitize(forwarded_json),
                    "upstream_stream": False if original_stream else None,
                    "original_tool_count": original_tool_count,
                    "forwarded_tool_count": forwarded_tool_count,
                },
                "response": {
                    "status": status,
                    "headers": sanitize(response_headers),
                    "json": sanitize(decoded_response),
                    "codex_sse_rebuilt": original_stream and 200 <= status < 300,
                    "message_phase_policy": "tool-call-structure-only",
                },
            }
            with log_lock, log_path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(record, ensure_ascii=False) + "\n")

    return Handler


def main() -> int:
    args = parse_args()
    server = ThreadingHTTPServer(
        (args.host, args.port), build_handler(args.upstream, args.log)
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
