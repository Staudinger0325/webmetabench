#!/usr/bin/env python3
"""Capture Codex traffic and normalize complete LiteLLM Responses into SSE."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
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
        result = {}
        for key, child in value.items():
            if key.lower() in {"authorization", "api-key", "x-api-key"}:
                result[key] = "[REDACTED]"
            else:
                result[key] = sanitize(child)
        return result
    if isinstance(value, list):
        return [sanitize(child) for child in value]
    if isinstance(value, str):
        return binary_placeholder(value)
    return value


def web_eval_tools_only(tools):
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


def append_kimi_tool_retry_instruction(request: dict) -> None:
    input_items = list(request.get("input") or [])
    input_items.append(
        {
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": (
                        "Continue the black-box evaluation by calling one of the "
                        "available web_eval tools now. Do not return a standalone "
                        "progress update."
                    ),
                }
            ],
        }
    )
    request["input"] = input_items


def event(event_type: str, sequence: int, **values) -> dict:
    return {"type": event_type, "sequence_number": sequence, **values}


def text_from_item(item: dict) -> str:
    parts = item.get("summary") or item.get("content") or []
    texts = []
    for part in parts if isinstance(parts, list) else []:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"])
    return "".join(texts)


FINAL_REQUIREMENT_RE = re.compile(r"(?im)^\s*(?:#{1,6}\s*)?(?:[-*]\s*)?R\d+\b")
FINAL_EVIDENCE_RE = re.compile(
    r"(?i)\b(unmet|violation|defect|observed|evidence|confidence|pass(?:ed)?|fail(?:ed)?)\b"
)
FINAL_NO_FINDING_RE = re.compile(
    r"(?i)\b(no (?:checklist )?(?:requirement|requirements|violation|violations|defect|defects)"
    r"(?: (?:is|are|was|were))? (?:demonstrably )?(?:unmet|found|observed|substantiated)|"
    r"no unmet requirements|could not be fully exercised)\b"
)


def looks_like_final_qa_report(text: str) -> bool:
    """Distinguish the requested QA report from provider progress commentary."""
    normalized = text.strip()
    if len(normalized) < 40:
        return False
    if FINAL_REQUIREMENT_RE.search(normalized) and FINAL_EVIDENCE_RE.search(normalized):
        return True
    return bool(FINAL_NO_FINDING_RE.search(normalized))


def add_codex_message_phases(response: dict) -> dict:
    """Restore Codex commentary/final phases lost by Chat Completions providers."""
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
            text = text_from_item(item)
            if has_function_call and not text.strip():
                continue
            item["phase"] = (
                "commentary"
                if has_function_call or not looks_like_final_qa_report(text)
                else "final_answer"
            )
        output.append(item)
    normalized["output"] = output
    return normalized


def is_empty_model_response(status: int, raw_response: bytes) -> bool:
    """Detect successful responses with no visible text and no tool call."""
    if not 200 <= status < 300:
        return False
    try:
        response = json.loads(raw_response)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return False
    if not isinstance(response, dict):
        return False
    output = response.get("output")
    if not isinstance(output, list):
        return False
    for item in output:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "function_call":
            return False
        if text_from_item(item).strip():
            return False
    return True


def is_progress_without_tool(status: int, raw_response: bytes) -> bool:
    """Detect a commentary-only response that violates the Codex turn protocol."""
    if not 200 <= status < 300:
        return False
    try:
        response = json.loads(raw_response)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return False
    if not isinstance(response, dict):
        return False
    output = response.get("output")
    if not isinstance(output, list):
        return False
    if any(
        isinstance(item, dict) and item.get("type") == "function_call"
        for item in output
    ):
        return False
    text = "\n".join(
        text_from_item(item)
        for item in output
        if isinstance(item, dict)
    ).strip()
    return bool(text) and not looks_like_final_qa_report(text)


def render_responses_sse(response: dict) -> bytes:
    response = add_codex_message_phases(response)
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
            item["summary"] = [
                {"type": "summary_text", "text": reasoning_text}
            ]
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
            part = {"type": "summary_text", "text": ""}
            add(
                "response.reasoning_summary_part.added",
                item_id=item.get("id"),
                output_index=output_index,
                summary_index=0,
                part=part,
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
            part = {"type": "output_text", "annotations": [], "text": ""}
            add(
                "response.content_part.added",
                item_id=item.get("id"),
                output_index=output_index,
                content_index=0,
                part=part,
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
    chunks = [f"event: {entry['type']}\ndata: {json.dumps(entry, ensure_ascii=False, separators=(',', ':'))}\n\n" for entry in events]
    chunks.append("data: [DONE]\n\n")
    return "".join(chunks).encode("utf-8")


def build_handler(upstream: str, log_path: Path):
    parsed = urlsplit(upstream)
    kimi_compat = os.environ.get("CODEX_EVAL_PROVIDER", "").strip() == "kimi_k2_6"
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
            kimi_tool_choice_normalized = False
            if forwarded_json is not None:
                if isinstance(forwarded_json.get("tools"), list):
                    original_tool_count = len(forwarded_json["tools"])
                    forwarded_json["tools"] = web_eval_tools_only(
                        forwarded_json["tools"]
                    )
                    forwarded_tool_count = len(forwarded_json["tools"])
                if kimi_compat:
                    tool_choice = forwarded_json.get("tool_choice")
                    if tool_choice not in (None, "auto", "none"):
                        forwarded_json["tool_choice"] = "auto"
                        kimi_tool_choice_normalized = True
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
                http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
            )

            def send_upstream(body: bytes):
                request_headers = dict(headers)
                request_headers["Content-Length"] = str(len(body))
                connection = connection_type(parsed.hostname, parsed.port, timeout=3600)
                try:
                    connection.request(self.command, self.path, body=body, headers=request_headers)
                    upstream_response = connection.getresponse()
                    return (
                        upstream_response.status,
                        dict(upstream_response.getheaders()),
                        upstream_response.read(),
                    )
                finally:
                    connection.close()

            status, response_headers, raw_response = send_upstream(raw_request)
            rate_limit_retries = 0
            while kimi_compat and status == 429 and rate_limit_retries < 6:
                retry_after = next(
                    (
                        value
                        for key, value in response_headers.items()
                        if key.lower() == "retry-after"
                    ),
                    None,
                )
                try:
                    delay = max(1.0, float(retry_after))
                except (TypeError, ValueError):
                    delay = min(300.0, 15.0 * (2**rate_limit_retries))
                delay += float(threading.get_ident() % 7)
                rate_limit_retries += 1
                time.sleep(delay)
                status, response_headers, raw_response = send_upstream(raw_request)
            empty_response_retries = 0
            while (
                empty_response_retries < 2
                and is_empty_model_response(status, raw_response)
            ):
                empty_response_retries += 1
                time.sleep(0.25 * empty_response_retries)
                status, response_headers, raw_response = send_upstream(raw_request)

            required_tool_retry = False
            final_text_retry = False
            if forwarded_json is not None and (
                is_empty_model_response(status, raw_response)
                or is_progress_without_tool(status, raw_response)
            ):
                required_request = dict(forwarded_json)
                if kimi_compat:
                    required_request["tool_choice"] = "auto"
                    append_kimi_tool_retry_instruction(required_request)
                else:
                    required_request["tool_choice"] = "required"
                required_body = json.dumps(required_request).encode("utf-8")
                required_tool_retry = True
                status, response_headers, raw_response = send_upstream(required_body)
                while (
                    empty_response_retries < 4
                    and is_empty_model_response(status, raw_response)
                ):
                    empty_response_retries += 1
                    time.sleep(0.25 * empty_response_retries)
                    status, response_headers, raw_response = send_upstream(
                        required_body
                    )

            if forwarded_json is not None and is_empty_model_response(
                status, raw_response
            ):
                final_request = dict(forwarded_json)
                final_request["tools"] = []
                final_request["tool_choice"] = "none"
                final_body = json.dumps(final_request).encode("utf-8")
                final_text_retry = True
                status, response_headers, raw_response = send_upstream(final_body)
                if (
                    is_empty_model_response(status, raw_response)
                    or is_progress_without_tool(status, raw_response)
                ):
                    final_request = dict(final_request)
                    final_input = list(final_request.get("input") or [])
                    final_input.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": (
                                        "Using the evidence already collected, return the "
                                        "requested final QA report now. Do not call tools."
                                    ),
                                }
                            ],
                        }
                    )
                    final_request["input"] = final_input
                    final_body = json.dumps(final_request).encode("utf-8")
                    status, response_headers, raw_response = send_upstream(final_body)

            outgoing = raw_response
            outgoing_type = response_headers.get("Content-Type", "application/json")
            if original_stream and 200 <= status < 300:
                try:
                    complete_response = json.loads(raw_response)
                    outgoing = render_responses_sse(complete_response)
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
                "request": {
                    "method": self.command,
                    "path": self.path,
                    "headers": sanitize(dict(self.headers)),
                    "json": sanitize(forwarded_json),
                    "upstream_stream": False if original_stream else None,
                    "original_tool_count": original_tool_count,
                    "forwarded_tool_count": forwarded_tool_count,
                    "kimi_tool_choice_normalized": kimi_tool_choice_normalized,
                },
                "response": {
                    "status": status,
                    "headers": sanitize(response_headers),
                    "json": sanitize(decoded_response),
                    "codex_sse_rebuilt": original_stream and 200 <= status < 300,
                    "rate_limit_retries": rate_limit_retries,
                    "empty_response_retries": empty_response_retries,
                    "required_tool_retry": required_tool_retry,
                    "final_text_retry": final_text_retry,
                },
            }
            with log_lock, log_path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(record, ensure_ascii=False) + "\n")

    return Handler


def main() -> None:
    args = parse_args()
    server = ThreadingHTTPServer(
        (args.host, args.port), build_handler(args.upstream, args.log)
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
