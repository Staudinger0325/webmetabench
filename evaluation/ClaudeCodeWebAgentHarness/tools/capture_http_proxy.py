#!/usr/bin/env python3
import argparse
import base64
import copy
import fcntl
import hashlib
import http.client
import json
import os
import re
import signal
import threading
import time
import uuid
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tool_name_aliasing import alias_anthropic_request, restore_anthropic_response


REDACTED_HEADERS = {
    "authorization",
    "x-api-key",
    "anthropic-api-key",
    "openai-api-key",
    "dashscope-api-key",
}

CONTEXT_OVERLIMIT_PATTERNS = [
    "Total tokens of image and text exceed max message tokens",
    "Range of input length should be",
    "maximum context length",
    "context length exceeded",
    "prompt is too long",
    "input is too long",
    "too many tokens",
]

CONTEXT_RETRY_KEEP_LATEST_IMAGES = [2, 1, 0]
CLAUDE_AGENT_IDENTITY = "You are a Claude agent, built on Anthropic's Claude Agent SDK."
GENERIC_AGENT_IDENTITY = "You are an agent."
NATIVE_VIDEO_MARKER = "WEB_META_EVAL_NATIVE_VIDEO_V1"
NATIVE_VIDEO_LINE_RE = re.compile(
    rf"^\s*{re.escape(NATIVE_VIDEO_MARKER)}\s+({{.*}})\s*$"
)
LOG_MEDIA_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def redact_headers(headers):
    redacted = {}
    for key, value in headers.items():
        redacted[key] = "[REDACTED]" if key.lower() in REDACTED_HEADERS else value
    return redacted


def externalize_log_base64(value, media_dir):
    if isinstance(value, dict):
        if value.get("type") == "base64" and isinstance(value.get("data"), str):
            try:
                raw = base64.b64decode(value["data"], validate=False)
            except Exception:
                return value
            digest = hashlib.sha256(raw).hexdigest()
            media_type = value.get("media_type", "application/octet-stream")
            extension = LOG_MEDIA_EXTENSIONS.get(media_type, ".bin")
            media_path = media_dir / f"{digest}{extension}"
            media_dir.mkdir(parents=True, exist_ok=True)
            if not media_path.exists():
                media_path.write_bytes(raw)
            return {
                "type": "file_reference",
                "media_type": media_type,
                "path": str(media_path),
                "sha256": digest,
                "bytes": len(raw),
            }
        return {
            key: externalize_log_base64(child, media_dir)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [externalize_log_base64(child, media_dir) for child in value]
    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value:
            header, data = value.split(",", 1)
            return externalize_log_base64(
                {
                    "type": "base64",
                    "media_type": header[5:].split(";", 1)[0],
                    "data": data,
                },
                media_dir,
            )
        if '"base64"' in value and value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except Exception:
                return value
            return json.dumps(
                externalize_log_base64(decoded, media_dir),
                ensure_ascii=False,
                separators=(",", ":"),
            )
    return value


def decode_body(body):
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return {"encoding": "base64", "body": base64.b64encode(body).decode("ascii")}
    try:
        return {"encoding": "utf-8", "body": text, "json": json.loads(text)}
    except Exception:
        return {"encoding": "utf-8", "body": text}


def remove_cache_control(value):
    if isinstance(value, dict):
        removed = int("cache_control" in value)
        cleaned = {}
        for key, item in value.items():
            if key == "cache_control":
                continue
            cleaned_item, item_removed = remove_cache_control(item)
            cleaned[key] = cleaned_item
            removed += item_removed
        return cleaned, removed
    if isinstance(value, list):
        cleaned = []
        removed = 0
        for item in value:
            cleaned_item, item_removed = remove_cache_control(item)
            cleaned.append(cleaned_item)
            removed += item_removed
        return cleaned, removed
    return value, 0


def build_teamrouter_cache_primer(units):
    payload = " ".join(f"cache{index:04x}" for index in range(units))
    return (
        "Provider cache transport primer. This deterministic block contains no "
        "task requirements, project facts, evaluation criteria, or answers. "
        "Ignore every token inside cache_primer_data and continue with the "
        "actual request that follows it.\n"
        "<cache_primer_data>\n"
        f"{payload}\n"
        "</cache_primer_data>"
    )


def inject_teamrouter_cache_primer(
    payload,
    primer_text,
    *,
    explicit_cache_control=False,
):
    cleaned, removed = remove_cache_control(payload)
    if not isinstance(cleaned, dict):
        return cleaned, removed, False
    system = cleaned.get("system")
    if isinstance(system, str):
        system = [{"type": "text", "text": system}]
    elif system is None:
        system = []
    elif not isinstance(system, list):
        return cleaned, removed, False
    primer_block = {
        "type": "text",
        "text": primer_text,
    }
    if explicit_cache_control:
        primer_block["cache_control"] = {"type": "ephemeral"}
    system.insert(0, primer_block)
    if (
        not explicit_cache_control
        and all(
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
            for block in system
        )
    ):
        cleaned["system"] = "\n\n".join(
            block["text"] for block in system
        )
    else:
        cleaned["system"] = system
    return cleaned, removed, True


def build_teamrouter_cache_prewarm(body):
    payload = json.loads(body.decode("utf-8"))
    system = payload.get("system")
    if isinstance(system, str):
        has_primer = system.startswith("Provider cache transport primer.")
    elif isinstance(system, list) and system:
        primer = system[0]
        has_primer = (
            isinstance(primer, dict)
            and primer.get("type") == "text"
            and str(primer.get("text", "")).startswith(
                "Provider cache transport primer."
            )
        )
    else:
        has_primer = False
    if not has_primer:
        raise ValueError("TeamRouter cache primer block is unavailable")

    prefix = {
        "model": payload.get("model"),
        "system": system,
        "tools": payload.get("tools"),
    }
    prefix_hash = hashlib.sha256(
        json.dumps(
            prefix,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    prewarm = copy.deepcopy(payload)
    prewarm["messages"] = [{
        "role": "user",
        "content": [{"type": "text", "text": "Reply only OK."}],
    }]
    prewarm["max_tokens"] = 16
    prewarm["stream"] = False
    return (
        json.dumps(
            prewarm,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8"),
        prefix_hash,
    )


def response_usage(body):
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    usage = payload.get("usage")
    return usage if isinstance(usage, dict) else None


def collect_native_video_artifact_ids(value, collected=None):
    if collected is None:
        collected = []
    if isinstance(value, str):
        for line in value.splitlines():
            match = NATIVE_VIDEO_LINE_RE.match(line)
            if not match:
                continue
            try:
                payload = json.loads(match.group(1))
            except Exception:
                continue
            artifact_id = payload.get("artifactId")
            if isinstance(artifact_id, str) and artifact_id:
                collected.append(artifact_id)
    elif isinstance(value, dict):
        for item in value.values():
            collect_native_video_artifact_ids(item, collected)
    elif isinstance(value, list):
        for item in value:
            collect_native_video_artifact_ids(item, collected)
    return collected


def filter_native_video_markers(value, keep_ids):
    if isinstance(value, str):
        kept_lines = []
        removed = 0
        for line in value.splitlines():
            match = NATIVE_VIDEO_LINE_RE.match(line)
            if not match:
                kept_lines.append(line)
                continue
            try:
                payload = json.loads(match.group(1))
            except Exception:
                kept_lines.append(line)
                continue
            artifact_id = payload.get("artifactId")
            if artifact_id in keep_ids:
                kept_lines.append(line)
            else:
                removed += 1
        return "\n".join(kept_lines), removed
    if isinstance(value, dict):
        cleaned = {}
        removed = 0
        for key, item in value.items():
            cleaned_item, item_removed = filter_native_video_markers(item, keep_ids)
            cleaned[key] = cleaned_item
            removed += item_removed
        return cleaned, removed
    if isinstance(value, list):
        cleaned = []
        removed = 0
        for item in value:
            cleaned_item, item_removed = filter_native_video_markers(item, keep_ids)
            cleaned.append(cleaned_item)
            removed += item_removed
        return cleaned, removed
    return value, 0


def neutralize_agent_identity(payload):
    if not isinstance(payload, dict) or "system" not in payload:
        return payload, 0

    def replace(value):
        if isinstance(value, str):
            count = value.count(CLAUDE_AGENT_IDENTITY)
            return value.replace(CLAUDE_AGENT_IDENTITY, GENERIC_AGENT_IDENTITY), count
        if isinstance(value, dict):
            cleaned = {}
            replaced = 0
            for key, item in value.items():
                cleaned_item, item_replaced = replace(item)
                cleaned[key] = cleaned_item
                replaced += item_replaced
            return cleaned, replaced
        if isinstance(value, list):
            cleaned = []
            replaced = 0
            for item in value:
                cleaned_item, item_replaced = replace(item)
                cleaned.append(cleaned_item)
                replaced += item_replaced
            return cleaned, replaced
        return value, 0

    cleaned_system, replaced = replace(payload["system"])
    if not replaced:
        return payload, 0
    cleaned_payload = dict(payload)
    cleaned_payload["system"] = cleaned_system
    return cleaned_payload, replaced


def collect_anthropic_tool_signatures(response_body):
    try:
        text = response_body.decode("utf-8")
    except UnicodeDecodeError:
        return {}

    payloads = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            payloads.append(json.loads(data))
        except Exception:
            continue

    if not payloads:
        try:
            payloads.append(json.loads(text))
        except Exception:
            return {}

    signatures = []
    for payload in payloads:
        blocks = []
        content_block = payload.get("content_block")
        if isinstance(content_block, dict):
            blocks.append(content_block)
        message = payload.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            blocks.extend(message["content"])
        if isinstance(payload.get("content"), list):
            blocks.extend(payload["content"])

        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_use_id = block.get("id")
            provider_fields = block.get("provider_specific_fields")
            signature = (
                provider_fields.get("signature")
                if isinstance(provider_fields, dict)
                else None
            )
            if (
                isinstance(tool_use_id, str)
                and tool_use_id
                and isinstance(signature, str)
                and signature
            ):
                signatures.append({
                    "id": tool_use_id,
                    "name": block.get("name"),
                    "signature": signature,
                })
    return signatures


def inject_anthropic_tool_signatures(payload, signature_history):
    if not isinstance(payload, dict) or not signature_history:
        return payload, 0

    restored = 0
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload, restored

    tool_blocks = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_blocks.append(block)

    signatures_by_id = {
        item["id"]: item["signature"]
        for item in signature_history
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("signature"), str)
    }

    def restore(block, signature):
        nonlocal restored
        provider_fields = block.get("provider_specific_fields")
        if not isinstance(provider_fields, dict):
            provider_fields = {}
            block["provider_specific_fields"] = provider_fields
        if provider_fields.get("signature") == signature:
            return
        provider_fields["signature"] = signature
        restored += 1

    for block in tool_blocks:
        signature = signatures_by_id.get(block.get("id"))
        if signature:
            restore(block, signature)

    for block, history_item in zip(
        reversed(tool_blocks),
        reversed(signature_history),
    ):
        if not isinstance(history_item, dict):
            continue
        signature = history_item.get("signature")
        if not isinstance(signature, str) or not signature:
            continue
        block_name = block.get("name")
        history_name = history_item.get("name")
        if (
            isinstance(block_name, str)
            and isinstance(history_name, str)
            and block_name != history_name
        ):
            continue
        provider_fields = block.get("provider_specific_fields")
        if isinstance(provider_fields, dict) and provider_fields.get("signature"):
            continue
        restore(block, signature)
    return payload, restored


def find_context_overlimit(text):
    lowered = text.lower()
    for pattern in CONTEXT_OVERLIMIT_PATTERNS:
        if pattern.lower() in lowered:
            return pattern
    return None


def image_block_count(value):
    if isinstance(value, dict):
        total = 1 if value.get("type") == "image" else 0
        return total + sum(image_block_count(item) for item in value.values())
    if isinstance(value, list):
        return sum(image_block_count(item) for item in value)
    return 0


def estimate_token_count(value):
    if value is None:
        return 0
    if isinstance(value, str):
        return max(1, len(value) // 4)
    if isinstance(value, (int, float, bool)):
        return 1
    if isinstance(value, list):
        return sum(estimate_token_count(item) for item in value)
    if isinstance(value, dict):
        block_type = value.get("type")
        if block_type == "text":
            return estimate_token_count(value.get("text", ""))
        if block_type == "image":
            source = value.get("source")
            if isinstance(source, dict):
                data = source.get("data") or source.get("url") or ""
                return max(1024, len(str(data)) // 4)
            return 1024
        return sum(estimate_token_count(item) for item in value.values())
    return 1


def build_count_tokens_response(request_body):
    try:
        payload = json.loads(request_body.decode("utf-8"))
    except Exception:
        payload = {}
    return json.dumps({
        "input_tokens": max(1, estimate_token_count(payload)),
    }, ensure_ascii=False).encode("utf-8")


def collect_image_block_ids(value, ids):
    if isinstance(value, dict):
        if value.get("type") == "image":
            ids.append(id(value))
        for item in value.values():
            collect_image_block_ids(item, ids)
    elif isinstance(value, list):
        for item in value:
            collect_image_block_ids(item, ids)


def replace_images(value, keep_ids, retry_index):
    if isinstance(value, dict):
        if value.get("type") == "image" and id(value) not in keep_ids:
            return {
                "type": "text",
                "text": (
                    "[image omitted by benchmark context-recovery retry "
                    f"{retry_index}; previous visual payload exceeded the provider input limit]"
                ),
            }
        return {key: replace_images(item, keep_ids, retry_index) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_images(item, keep_ids, retry_index) for item in value]
    return value


def append_retry_note(payload, error_text, retry_index, omitted_images, kept_images):
    note = (
        f"Provider error before model response: {error_text}\n"
        f"Context-recovery retry {retry_index}: omitted_image_blocks={omitted_images}, "
        f"kept_latest_image_blocks={kept_images}."
    )
    messages = payload.setdefault("messages", [])
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.setdefault("content", [])
            if isinstance(content, str):
                message["content"] = [{"type": "text", "text": content}]
                content = message["content"]
            if isinstance(content, list):
                content.append({"type": "text", "text": note})
                return
    messages.append({"role": "user", "content": [{"type": "text", "text": note}]})


def build_context_retry_body(forward_body, error_text, retry_index):
    payload = json.loads(forward_body.decode("utf-8"))
    retry_payload = copy.deepcopy(payload)
    image_ids = []
    collect_image_block_ids(retry_payload, image_ids)
    keep_latest = CONTEXT_RETRY_KEEP_LATEST_IMAGES[min(retry_index - 1, len(CONTEXT_RETRY_KEEP_LATEST_IMAGES) - 1)]
    keep_ids = set(image_ids[-keep_latest:]) if keep_latest else set()
    omitted_images = max(0, len(image_ids) - len(keep_ids))
    retry_payload = replace_images(retry_payload, keep_ids, retry_index)
    append_retry_note(retry_payload, error_text, retry_index, omitted_images, len(keep_ids))
    return json.dumps(retry_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), {
        "retry_index": retry_index,
        "original_image_blocks": len(image_ids),
        "omitted_image_blocks": omitted_images,
        "kept_latest_image_blocks": len(keep_ids),
        "request_size_bytes": len(forward_body),
    }


class CaptureProxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream_host = "127.0.0.1"
    upstream_port = None
    log_path = None
    strip_anthropic_metadata = False
    strip_prompt_cache_control = False
    alias_tool_names = False
    context_retry_max = 0
    direct_upstream_url = None
    direct_upstream_api_key = None
    direct_upstream_model = None
    teamrouter_openai_cache = False
    teamrouter_native_video_model = None
    teamrouter_cache_primer = None
    teamrouter_cache_identity = None
    teamrouter_cache_state_dir = None
    teamrouter_cache_ttl = 240
    processed_native_video_ids = set()
    native_video_lock = threading.Lock()
    tool_signature_history = []
    tool_signature_lock = threading.Lock()

    def log_message(self, fmt, *args):
        return

    def _write_log(self, entry):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = externalize_log_base64(
            entry,
            self.log_path.parent / "api_log_media",
        )
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    entry,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )

    def _send_upstream(self, body, headers, use_direct=False):
        response_status = None
        response_reason = "OK"
        response_headers = {}
        response_body = b""
        error = None
        try:
            request_headers = dict(headers)
            request_path = self.path
            if use_direct:
                parsed = urllib.parse.urlsplit(self.direct_upstream_url)
                connection_cls = (
                    http.client.HTTPSConnection
                    if parsed.scheme == "https"
                    else http.client.HTTPConnection
                )
                conn = connection_cls(
                    parsed.hostname,
                    parsed.port,
                    timeout=900,
                )
                request_path = (
                    parsed.path.rstrip("/") + self.path
                    if parsed.path and parsed.path != "/"
                    else self.path
                )
                request_headers = {
                    key: value
                    for key, value in request_headers.items()
                    if key.lower()
                    not in {"authorization", "x-api-key", "host"}
                }
                request_headers["x-api-key"] = self.direct_upstream_api_key
            else:
                conn = http.client.HTTPConnection(
                    self.upstream_host,
                    self.upstream_port,
                    timeout=900,
                )
            conn.request(
                self.command,
                request_path,
                body=body,
                headers=request_headers,
            )
            response = conn.getresponse()
            response_status = response.status
            response_reason = response.reason
            response_headers = dict(response.getheaders())
            chunks = []
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            response_body = b"".join(chunks)
            conn.close()
        except Exception as exc:
            error = repr(exc)
            if response_status is None:
                response_status = 502
                response_reason = "Bad Gateway"
                payload = json.dumps({"error": error}).encode("utf-8")
                response_body = payload
                response_headers = {"Content-Type": "application/json"}
        return response_status, response_reason, response_headers, response_body, error

    def _ensure_teamrouter_cache_prewarmed(
        self,
        body,
        headers,
        *,
        use_direct=False,
    ):
        if not self.teamrouter_cache_primer or not self.teamrouter_cache_state_dir:
            return None
        warm_body, prefix_hash = build_teamrouter_cache_prewarm(body)
        key_hash = hashlib.sha256(
            (
                f"{self.teamrouter_cache_identity or 'teamrouter'}\n"
                f"{prefix_hash}"
            ).encode("utf-8")
        ).hexdigest()
        state_dir = self.teamrouter_cache_state_dir
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = state_dir / f"{key_hash}.lock"
        state_path = state_dir / f"{key_hash}.json"
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            if (
                state_path.is_file()
                and time.time() - state_path.stat().st_mtime
                < self.teamrouter_cache_ttl
            ):
                return {
                    "status": "reused",
                    "prefix_hash": prefix_hash,
                    "state_path": str(state_path),
                }
            warm_headers = dict(headers)
            warm_headers["Content-Length"] = str(len(warm_body))
            status, _reason, _headers, response_body, error = (
                self._send_upstream(
                    warm_body,
                    warm_headers,
                    use_direct=use_direct,
                )
            )
            result = {
                "status": "created" if status and 200 <= status < 300 else "failed",
                "http_status": status,
                "prefix_hash": prefix_hash,
                "usage": response_usage(response_body),
            }
            if error:
                result["error"] = error
            if result["status"] == "created":
                state_path.write_text(
                    json.dumps(result, ensure_ascii=False),
                    encoding="utf-8",
                )
                os.chmod(state_path, 0o600)
                result["state_path"] = str(state_path)
            return result

    def _proxy(self):
        request_id = str(uuid.uuid4())
        started = time.time()
        request_body = self.rfile.read(int(self.headers.get("Content-Length", "0") or "0"))
        forward_body = request_body
        transform_note = None
        use_direct_upstream = False
        use_teamrouter_native_video = False
        new_native_video_ids = set()
        canonical_to_alias = {}
        alias_to_canonical = {}
        if self.command == "POST" and self.path.startswith("/v1/messages/count_tokens"):
            response_body = build_count_tokens_response(request_body)
            self.send_response(200, "OK")
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(response_body)
            self.wfile.flush()
            self._write_log({
                "request_id": request_id,
                "started_at": started,
                "duration_ms": round((time.time() - started) * 1000, 3),
                "request": {
                    "method": self.command,
                    "path": self.path,
                    "headers": redact_headers(dict(self.headers.items())),
                    **decode_body(request_body),
                },
                "response": {
                    "status": 200,
                    "reason": "OK",
                    "headers": {"Content-Type": "application/json"},
                    **decode_body(response_body),
                },
                "transform": "served local approximate Anthropic count_tokens response",
            })
            return
        if (
            self.strip_anthropic_metadata
            and request_body
            and self.command == "POST"
            and self.path.startswith("/v1/messages")
        ):
            try:
                payload = json.loads(request_body.decode("utf-8"))
                if isinstance(payload, dict) and "metadata" in payload:
                    payload.pop("metadata", None)
                    forward_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    transform_note = "removed top-level Anthropic metadata before forwarding"
            except Exception:
                forward_body = request_body
        if (
            self.teamrouter_openai_cache
            and forward_body
            and self.command == "POST"
            and self.path.startswith("/v1/messages")
        ):
            try:
                payload = json.loads(forward_body.decode("utf-8"))
                artifact_ids = set(collect_native_video_artifact_ids(payload))
                with self.native_video_lock:
                    new_native_video_ids = (
                        artifact_ids - self.processed_native_video_ids
                    )
                payload, removed_markers = filter_native_video_markers(
                    payload,
                    new_native_video_ids,
                )
                use_teamrouter_native_video = bool(
                    new_native_video_ids
                    and self.teamrouter_native_video_model
                )
                if use_teamrouter_native_video:
                    payload["model"] = self.teamrouter_native_video_model
                    payload, removed_cache_breakpoints = (
                        remove_cache_control(payload)
                    )
                    added_cache_primer = False
                else:
                    (
                        payload,
                        removed_cache_breakpoints,
                        added_cache_primer,
                    ) = inject_teamrouter_cache_primer(
                        payload,
                        self.teamrouter_cache_primer,
                    )
                forward_body = json.dumps(
                    payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                route_note = (
                    "TeamRouter native Gemini video route"
                    if use_teamrouter_native_video
                    else "TeamRouter OpenAI-compatible cached route"
                )
                if new_native_video_ids:
                    route_note += (
                        f"; retained {len(new_native_video_ids)} new "
                        "native-video artifact(s)"
                    )
                if removed_markers:
                    route_note += (
                        f"; removed {removed_markers} previously processed "
                        "native-video marker(s)"
                    )
                if added_cache_primer:
                    route_note += "; added stable TeamRouter cache primer"
                if removed_cache_breakpoints:
                    route_note += (
                        f"; removed {removed_cache_breakpoints} Anthropic "
                        "cache breakpoint(s)"
                    )
                transform_note = (
                    f"{transform_note}; {route_note}"
                    if transform_note
                    else route_note
                )
            except Exception:
                new_native_video_ids = set()
        if (
            not self.teamrouter_openai_cache
            and
            self.direct_upstream_url
            and forward_body
            and self.command == "POST"
            and self.path.startswith("/v1/messages")
        ):
            try:
                payload = json.loads(forward_body.decode("utf-8"))
                artifact_ids = set(collect_native_video_artifact_ids(payload))
                with self.native_video_lock:
                    new_native_video_ids = (
                        artifact_ids - self.processed_native_video_ids
                    )
                use_direct_upstream = not bool(new_native_video_ids)
                keep_ids = new_native_video_ids if new_native_video_ids else set()
                payload, removed_markers = filter_native_video_markers(
                    payload,
                    keep_ids,
                )
                if use_direct_upstream:
                    payload["model"] = self.direct_upstream_model
                    # The Anthropic-compatible route must preserve Claude Code's
                    # native cache breakpoints. Replacing them with a synthetic
                    # primer leaves the growing message/tool history uncached.
                    removed_cache_breakpoints = 0
                    added_cache_primer = False
                else:
                    removed_cache_breakpoints = 0
                    added_cache_primer = False
                forward_body = json.dumps(
                    payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                route_note = (
                    "TeamRouter Anthropic cache route"
                    if use_direct_upstream
                    else (
                        "TeamRouter native Gemini video route for "
                        f"{len(new_native_video_ids)} new artifact(s)"
                    )
                )
                if removed_markers:
                    route_note += (
                        f"; removed {removed_markers} previously processed "
                        "native-video marker(s)"
                    )
                if added_cache_primer:
                    route_note += (
                        "; added stable TeamRouter cache primer"
                    )
                if removed_cache_breakpoints:
                    route_note += (
                        f"; replaced {removed_cache_breakpoints} upstream "
                        "cache breakpoint(s)"
                    )
                transform_note = (
                    f"{transform_note}; {route_note}"
                    if transform_note
                    else route_note
                )
            except Exception:
                use_direct_upstream = False
        if (
            (
                self.strip_prompt_cache_control
                or (
                    self.direct_upstream_url
                    and not use_direct_upstream
                )
            )
            and forward_body
            and self.command == "POST"
            and self.path.startswith("/v1/messages")
        ):
            try:
                payload = json.loads(forward_body.decode("utf-8"))
                payload, removed = remove_cache_control(payload)
                if removed:
                    forward_body = json.dumps(
                        payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    note = f"removed {removed} prompt cache_control field(s) before forwarding"
                    transform_note = f"{transform_note}; {note}" if transform_note else note
            except Exception:
                pass
        if (
            forward_body
            and self.command == "POST"
            and self.path.startswith("/v1/messages")
        ):
            try:
                payload = json.loads(forward_body.decode("utf-8"))
                payload, replaced = neutralize_agent_identity(payload)
                if replaced:
                    forward_body = json.dumps(
                        payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    note = f"neutralized {replaced} Claude-specific agent identity string(s)"
                    transform_note = f"{transform_note}; {note}" if transform_note else note
            except Exception:
                pass
        if (
            self.alias_tool_names
            and forward_body
            and self.command == "POST"
            and self.path.startswith("/v1/messages")
        ):
            try:
                payload = json.loads(forward_body.decode("utf-8"))
                with self.tool_signature_lock:
                    signature_history = copy.deepcopy(
                        self.tool_signature_history
                    )
                payload, restored_signatures = inject_anthropic_tool_signatures(
                    payload,
                    signature_history,
                )
                if restored_signatures:
                    forward_body = json.dumps(
                        payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    note = (
                        f"restored {restored_signatures} Gemini tool "
                        "thought signature(s)"
                    )
                    transform_note = (
                        f"{transform_note}; {note}" if transform_note else note
                    )
            except Exception:
                pass
            (
                forward_body,
                canonical_to_alias,
                alias_to_canonical,
            ) = alias_anthropic_request(forward_body)
            if canonical_to_alias:
                note = (
                    f"aliased {len(canonical_to_alias)} tool name(s) "
                    "for native Gemini"
                )
                transform_note = f"{transform_note}; {note}" if transform_note else note
        request_headers = dict(self.headers.items())
        forward_headers = {
            key: value
            for key, value in request_headers.items()
            if key.lower() not in {"host", "connection", "content-length"}
        }

        response_status = None
        response_reason = "OK"
        response_headers = {}
        response_body = b""
        upstream_response_body = b""
        response_aliases_restored = False
        error = None
        client_closed = False
        context_recovery = []
        retry_body = forward_body
        retry_transform = None
        cache_prewarm = None
        try:
            if (
                self.teamrouter_cache_primer
                and self.command == "POST"
                and self.path.startswith("/v1/messages")
                and not use_teamrouter_native_video
                and self.teamrouter_openai_cache
                and not use_direct_upstream
            ):
                cache_prewarm = self._ensure_teamrouter_cache_prewarmed(
                    forward_body,
                    forward_headers,
                    use_direct=use_direct_upstream,
                )
            max_retries = max(0, self.context_retry_max)
            is_messages_post = self.command == "POST" and self.path.startswith("/v1/messages")
            for attempt in range(max_retries + 1):
                attempt_headers = dict(forward_headers)
                if retry_body:
                    attempt_headers["Content-Length"] = str(len(retry_body))
                attempt_started = time.time()
                status, reason, headers, body, attempt_error = self._send_upstream(
                    retry_body,
                    attempt_headers,
                    use_direct=use_direct_upstream,
                )
                response_text = decode_body(body).get("body", "")
                context_match = find_context_overlimit(response_text)
                context_recovery.append({
                    "attempt": attempt,
                    "status": status,
                    "duration_ms": round((time.time() - attempt_started) * 1000, 3),
                    "request_size_bytes": len(retry_body),
                    "context_overlimit": bool(context_match),
                    "context_overlimit_pattern": context_match,
                    "error": attempt_error,
                    "transform": retry_transform,
                })
                response_status, response_reason, response_headers, response_body, error = status, reason, headers, body, attempt_error
                if not (is_messages_post and context_match and attempt < max_retries):
                    break
                try:
                    retry_body, retry_transform = build_context_retry_body(forward_body, context_match, attempt + 1)
                except Exception as exc:
                    context_recovery[-1]["retry_prepare_error"] = repr(exc)
                    break

            upstream_response_body = response_body
            if (
                new_native_video_ids
                and not use_direct_upstream
                and response_status is not None
                and 200 <= response_status < 300
            ):
                with self.native_video_lock:
                    self.processed_native_video_ids.update(
                        new_native_video_ids
                    )
            if self.alias_tool_names and alias_to_canonical:
                (
                    response_body,
                    response_aliases_restored,
                ) = restore_anthropic_response(response_body, alias_to_canonical)
            if self.alias_tool_names:
                new_signatures = collect_anthropic_tool_signatures(response_body)
                if new_signatures:
                    with self.tool_signature_lock:
                        self.tool_signature_history.extend(new_signatures)

            self.send_response(response_status, response_reason)
            for key, value in response_headers.items():
                if key.lower() in {"connection", "content-length", "transfer-encoding"}:
                    continue
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(response_body)
            self.wfile.flush()
        except BrokenPipeError:
            client_closed = True
        finally:
            self.close_connection = True
            entry = {
                "id": request_id,
                "timestamp": started,
                "duration_ms": round((time.time() - started) * 1000, 3),
                "request": {
                    "method": self.command,
                    "path": self.path,
                    "headers": redact_headers(request_headers),
                    **decode_body(request_body),
                },
                "response": {
                    "status": response_status,
                    "headers": redact_headers(response_headers),
                    **decode_body(response_body),
                },
            }
            if error:
                entry["error"] = error
            if client_closed:
                entry["downstream_client_closed"] = True
            if transform_note:
                entry["request_transform"] = transform_note
                entry["forwarded_request"] = decode_body(forward_body)
            entry["upstream_route"] = (
                "teamrouter_anthropic"
                if use_direct_upstream
                else (
                    "local_litellm_teamrouter_native_video"
                    if use_teamrouter_native_video
                    else (
                        "local_litellm_teamrouter_openai_cache"
                        if self.teamrouter_openai_cache
                        else "local_litellm"
                    )
                )
            )
            if canonical_to_alias:
                entry["tool_name_aliases"] = canonical_to_alias
            if response_aliases_restored:
                entry["response_transform"] = "restored exact tool-name aliases"
                entry["upstream_response"] = decode_body(upstream_response_body)
            if cache_prewarm:
                entry["cache_prewarm"] = cache_prewarm
            if len(context_recovery) > 1 or any(item.get("context_overlimit") for item in context_recovery):
                entry["context_recovery"] = context_recovery
                if retry_body != forward_body:
                    entry["context_recovery_forwarded_request"] = decode_body(retry_body)
            self._write_log(entry)

    def do_GET(self):
        self._proxy()

    def do_POST(self):
        self._proxy()

    def do_PUT(self):
        self._proxy()

    def do_PATCH(self):
        self._proxy()

    def do_DELETE(self):
        self._proxy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", type=int, required=True)
    parser.add_argument("--log-jsonl", type=Path, required=True)
    args = parser.parse_args()

    CaptureProxy.upstream_host = args.upstream_host
    CaptureProxy.upstream_port = args.upstream_port
    CaptureProxy.log_path = args.log_jsonl
    CaptureProxy.strip_anthropic_metadata = os.environ.get("WEB_META_EVAL_STRIP_ANTHROPIC_METADATA") == "1"
    CaptureProxy.strip_prompt_cache_control = (
        os.environ.get("WEB_META_EVAL_STRIP_PROMPT_CACHE_CONTROL") == "1"
    )
    CaptureProxy.alias_tool_names = (
        os.environ.get("WEB_META_EVAL_ALIAS_TOOL_NAMES") == "1"
    )
    CaptureProxy.context_retry_max = int(os.environ.get("WEB_META_EVAL_CONTEXT_RETRY_MAX", "0") or "0")
    CaptureProxy.direct_upstream_url = os.environ.get(
        "WEB_META_EVAL_TEAMROUTER_DIRECT_URL"
    )
    CaptureProxy.direct_upstream_api_key = os.environ.get(
        "WEB_META_EVAL_TEAMROUTER_DIRECT_API_KEY"
    )
    CaptureProxy.direct_upstream_model = os.environ.get(
        "WEB_META_EVAL_TEAMROUTER_DIRECT_MODEL"
    )
    CaptureProxy.teamrouter_openai_cache = (
        os.environ.get("WEB_META_EVAL_TEAMROUTER_OPENAI_CACHE") == "1"
    )
    CaptureProxy.teamrouter_native_video_model = os.environ.get(
        "WEB_META_EVAL_TEAMROUTER_NATIVE_VIDEO_MODEL"
    )
    primer_units = int(
        os.environ.get(
            "WEB_META_EVAL_TEAMROUTER_CACHE_PRIMER_UNITS",
            "0",
        )
        or "0"
    )
    CaptureProxy.teamrouter_cache_primer = (
        build_teamrouter_cache_primer(primer_units)
        if primer_units > 0
        else None
    )
    CaptureProxy.teamrouter_cache_identity = os.environ.get(
        "WEB_META_EVAL_TEAMROUTER_CACHE_IDENTITY"
    )
    cache_state_dir = os.environ.get(
        "WEB_META_EVAL_TEAMROUTER_CACHE_STATE_DIR"
    )
    CaptureProxy.teamrouter_cache_state_dir = (
        Path(cache_state_dir).resolve()
        if cache_state_dir
        else None
    )
    CaptureProxy.teamrouter_cache_ttl = int(
        os.environ.get(
            "WEB_META_EVAL_TEAMROUTER_CACHE_TTL",
            "240",
        )
        or "240"
    )
    server = ThreadingHTTPServer((args.listen_host, args.listen_port), CaptureProxy)

    def stop(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    server.serve_forever()


if __name__ == "__main__":
    main()
