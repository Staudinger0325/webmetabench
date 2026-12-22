"""Patch provider-specific LiteLLM behavior for web-meta-eval.

LiteLLM's generic OpenAI-compatible transformation strips `cache_control`
fields before forwarding requests. Alibaba Cloud Model Studio's
OpenAI-compatible endpoint accepts Anthropic-style cache_control markers on
text content blocks, so stripping them prevents prompt-cache creation/read.

Some OpenAI-compatible reasoning models return hidden reasoning as
`reasoning_content` instead of Anthropic-style `thinking` blocks. Claude Code
talks to the LiteLLM proxy through Anthropic Messages, so preserve that field by
mapping it to `thinking` / `thinking_delta` when enabled.

This patch is loaded through PYTHONPATH only for the local web-meta-eval
LiteLLM proxy process.
"""

from __future__ import annotations

import base64
import atexit
import json
import os
import re
import urllib.error
import urllib.request
import uuid
from pathlib import Path


CACHE_CONTROL = {"type": "ephemeral"}
MIN_STABLE_USER_TEXT_CHARS = 512
MIN_ROLLING_CACHE_TEXT_CHARS = 128
MAX_ROLLING_CACHE_MARKERS = 4
CACHE_ANCHOR_MARKER = "WEB_META_EVAL_DASHSCOPE_CACHE_ANCHOR_V1"
VOLATILE_SYSTEM_PREFIXES = ("x-anthropic-billing-header:",)
REASONING_ATTRS = ("reasoning_content", "reasoning", "thinking")
REASONING_SUMMARIES = {"auto", "concise", "detailed"}
NATIVE_VIDEO_MARKER = "WEB_META_EVAL_NATIVE_VIDEO_V1"
NATIVE_VIDEO_LINE_RE = re.compile(rf"^\s*{re.escape(NATIVE_VIDEO_MARKER)}\s+({{.*}})\s*$")
NATIVE_VIDEO_STRATEGIES = {
    "openai",
    "openai_compatible",
    "openai_video_url",
    "openrouter",
    "dashscope",
    "bailian",
    "bailian_kimi",
    "ark",
    "volcengine",
    "zai",
    "zhipu",
    "glm",
    "gemini",
    "minimax",
    "moonshot",
    "kimi",
    "mimo",
}
THINKING_TYPES = {"enabled", "disabled", "auto"}
REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
TEAMROUTER_GEMINI_PROTOCOL_KEYS = {
    "system_instruction": "systemInstruction",
    "generation_config": "generationConfig",
    "thinking_config": "thinkingConfig",
    "thinking_level": "thinkingLevel",
    "thinking_budget": "thinkingBudget",
    "include_thoughts": "includeThoughts",
    "max_output_tokens": "maxOutputTokens",
    "candidate_count": "candidateCount",
    "stop_sequences": "stopSequences",
    "top_p": "topP",
    "top_k": "topK",
    "response_mime_type": "responseMimeType",
    "response_schema": "responseSchema",
    "response_json_schema": "responseJsonSchema",
    "presence_penalty": "presencePenalty",
    "frequency_penalty": "frequencyPenalty",
    "media_resolution": "mediaResolution",
    "function_call": "functionCall",
    "function_response": "functionResponse",
    "inline_data": "inlineData",
    "file_data": "fileData",
    "thought_signature": "thoughtSignature",
    "video_metadata": "videoMetadata",
    "mime_type": "mimeType",
    "file_uri": "fileUri",
    "display_name": "displayName",
    "function_declarations": "functionDeclarations",
    "function_calling_config": "functionCallingConfig",
    "allowed_function_names": "allowedFunctionNames",
    "tool_config": "toolConfig",
    "cached_content": "cachedContent",
    "safety_settings": "safetySettings",
    "code_execution": "codeExecution",
    "executable_code": "executableCode",
    "code_execution_result": "codeExecutionResult",
    "google_search": "googleSearch",
    "google_search_retrieval": "googleSearchRetrieval",
    "dynamic_retrieval_config": "dynamicRetrievalConfig",
    "url_context": "urlContext",
    "start_offset": "startOffset",
    "end_offset": "endOffset",
}
TEAMROUTER_GEMINI_OPAQUE_KEYS = {"args", "response", "parameters", "properties"}
_MOONSHOT_UPLOAD_CACHE = {}
_MOONSHOT_UPLOADED_FILES = []


def _moonshot_api_config():
    api_key = os.environ.get("WEB_META_EVAL_NATIVE_VIDEO_API_KEY", "").strip()
    api_base = os.environ.get(
        "WEB_META_EVAL_NATIVE_VIDEO_API_BASE",
        "https://api.moonshot.ai/v1",
    ).rstrip("/")
    if not api_key:
        raise RuntimeError("MOONSHOT_API_KEY is required for Kimi K3 native video upload")
    return api_key, api_base


def _moonshot_upload_video(path: Path, data: bytes, mime_type: str) -> str:
    stat = path.stat()
    cache_key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _MOONSHOT_UPLOAD_CACHE.get(cache_key)
    if cached:
        return cached

    api_key, api_base = _moonshot_api_config()
    boundary = f"----web-meta-eval-{uuid.uuid4().hex}"
    prefix = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="purpose"\r\n\r\n'
        "video\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
    request = urllib.request.Request(
        f"{api_base}/files",
        data=prefix + data + suffix,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Kimi K3 video upload failed ({exc.code}): {detail}") from exc
    file_id = result.get("id")
    if not isinstance(file_id, str) or not file_id:
        raise RuntimeError("Kimi K3 video upload response did not include a file id")
    _MOONSHOT_UPLOAD_CACHE[cache_key] = file_id
    _MOONSHOT_UPLOADED_FILES.append((api_key, api_base, file_id))
    return file_id


def _cleanup_moonshot_uploads() -> None:
    while _MOONSHOT_UPLOADED_FILES:
        api_key, api_base, file_id = _MOONSHOT_UPLOADED_FILES.pop()
        request = urllib.request.Request(
            f"{api_base}/files/{file_id}",
            headers={"Authorization": f"Bearer {api_key}"},
            method="DELETE",
        )
        try:
            urllib.request.urlopen(request, timeout=30).close()
        except Exception:
            pass


atexit.register(_cleanup_moonshot_uploads)


def _reasoning_capture_enabled() -> bool:
    return os.environ.get("WEB_META_EVAL_ENABLE_REASONING_CAPTURE") == "1"


def _dashscope_prompt_cache_enabled() -> bool:
    return os.environ.get("WEB_META_EVAL_ENABLE_DASHSCOPE_PROMPT_CACHE") == "1"


def _cache_usage_capture_enabled() -> bool:
    return (
        os.environ.get("WEB_META_EVAL_ENABLE_CACHE_USAGE") == "1"
        or _dashscope_prompt_cache_enabled()
    )


def _native_video_upload_enabled() -> bool:
    return os.environ.get("WEB_META_EVAL_NATIVE_VIDEO_UPLOAD") == "1"


def _force_chat_completions_for_anthropic_messages() -> None:
    if (
        os.environ.get(
            "WEB_META_EVAL_FORCE_CHAT_COMPLETIONS_FOR_ANTHROPIC_MESSAGES"
        )
        != "1"
    ):
        return
    try:
        import litellm
    except Exception:
        return
    litellm.use_chat_completions_url_for_anthropic_messages = True


def _native_video_max_bytes() -> int:
    raw = os.environ.get("WEB_META_EVAL_NATIVE_VIDEO_MAX_BYTES", "52428800")
    try:
        return max(0, int(raw))
    except Exception:
        return 52428800


def _configured_thinking_type() -> str | None:
    value = os.environ.get("WEB_META_EVAL_THINKING_TYPE", "").strip().lower()
    return value if value in THINKING_TYPES else None


def _configured_reasoning_effort() -> str | None:
    value = os.environ.get("WEB_META_EVAL_REASONING_EFFORT", "").strip().lower()
    return value if value in REASONING_EFFORTS else None


def _configured_reasoning_summary() -> str | None:
    value = os.environ.get("WEB_META_EVAL_REASONING_SUMMARY", "").strip().lower()
    return value if value in REASONING_SUMMARIES else None


def _teamrouter_gemini_camelcase_enabled() -> bool:
    return os.environ.get("WEB_META_EVAL_TEAMROUTER_GEMINI_CAMELCASE") == "1"


def _camelize_teamrouter_gemini_protocol(value):
    if isinstance(value, list):
        return [_camelize_teamrouter_gemini_protocol(item) for item in value]
    if not isinstance(value, dict):
        return value

    converted = {}
    for key, item in value.items():
        converted_key = TEAMROUTER_GEMINI_PROTOCOL_KEYS.get(key, key)
        if converted_key in TEAMROUTER_GEMINI_OPAQUE_KEYS:
            converted[converted_key] = item
        else:
            converted[converted_key] = _camelize_teamrouter_gemini_protocol(item)
    return converted


def _patch_litellm_teamrouter_gemini_request_keys() -> None:
    if not _teamrouter_gemini_camelcase_enabled():
        return

    try:
        from litellm.llms.vertex_ai.gemini import transformation
    except Exception:
        return

    original = transformation._transform_request_body
    if getattr(original, "_web_meta_eval_teamrouter_gemini_camelcase", False):
        return

    def transform_request_body_with_camelcase(*args, **kwargs):
        request_body = original(*args, **kwargs)
        request_body = _camelize_teamrouter_gemini_protocol(request_body)
        generation_config = request_body.setdefault("generationConfig", {})
        if isinstance(generation_config, dict):
            thinking_config = generation_config.setdefault("thinkingConfig", {})
            if isinstance(thinking_config, dict):
                thinking_config["includeThoughts"] = True
                if "thinkingLevel" not in thinking_config and "thinkingBudget" not in thinking_config:
                    thinking_config["thinkingLevel"] = "HIGH"
        return request_body

    transform_request_body_with_camelcase._web_meta_eval_teamrouter_gemini_camelcase = True
    transformation._transform_request_body = transform_request_body_with_camelcase


def _patch_litellm_teamrouter_gemini_streaming_reasoning() -> None:
    if not _teamrouter_gemini_camelcase_enabled():
        return
    try:
        from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import (
            VertexGeminiConfig,
        )
    except Exception:
        return

    original = VertexGeminiConfig._create_streaming_choice
    if getattr(original, "_web_meta_eval_teamrouter_gemini_reasoning", False):
        return

    def create_streaming_choice_with_reasoning(*args, **kwargs):
        choice = original(*args, **kwargs)
        chat_completion_message = kwargs.get("chat_completion_message")
        if chat_completion_message is None and args:
            chat_completion_message = args[0]
        if not isinstance(chat_completion_message, dict):
            return choice

        delta = getattr(choice, "delta", None)
        if delta is None:
            return choice

        reasoning_content = chat_completion_message.get("reasoning_content")
        if reasoning_content is not None:
            setattr(delta, "reasoning_content", reasoning_content)

        thinking_blocks = chat_completion_message.get("thinking_blocks")
        if thinking_blocks:
            setattr(delta, "thinking_blocks", thinking_blocks)
        return choice

    create_streaming_choice_with_reasoning._web_meta_eval_teamrouter_gemini_reasoning = True
    VertexGeminiConfig._create_streaming_choice = staticmethod(create_streaming_choice_with_reasoning)


def _get_field(value, key, default=None):
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _set_field(value, key, new_value) -> None:
    if isinstance(value, dict):
        value[key] = new_value
    else:
        setattr(value, key, new_value)


def _extract_text_field(value, keys=REASONING_ATTRS) -> str:
    for key in keys:
        text = _get_field(value, key)
        if isinstance(text, str) and text:
            return text
    return ""


def _extract_response_reasoning(response) -> str:
    chunks = []
    choices = _get_field(response, "choices", []) or []
    for choice in choices:
        message = _get_field(choice, "message")
        text = _extract_text_field(message)
        if text:
            chunks.append(text)
    return "".join(chunks)


def _extract_stream_reasoning(response) -> str:
    chunks = []
    choices = _get_field(response, "choices", []) or []
    for choice in choices:
        delta = _get_field(choice, "delta")
        text = _extract_text_field(delta)
        if text:
            chunks.append(text)
    return "".join(chunks)


def _prepend_anthropic_thinking_block(translated, reasoning: str) -> None:
    if not isinstance(reasoning, str) or not reasoning:
        return
    content = _get_field(translated, "content")
    if not isinstance(content, list):
        return
    content.insert(
        0,
        {
            "type": "thinking",
            "thinking": reasoning,
            "signature": "",
        },
    )


def _stream_reasoning_delta(reasoning: str, index: int):
    return {
        "type": "content_block_delta",
        "index": index,
        "delta": {
            "type": "thinking_delta",
            "thinking": reasoning,
        },
    }


def _delta_type(processed_chunk) -> str | None:
    if not isinstance(processed_chunk, dict):
        return None
    if processed_chunk.get("type") != "content_block_delta":
        return None
    delta = processed_chunk.get("delta")
    if not isinstance(delta, dict):
        return None
    return delta.get("type")


def _is_empty_content_delta(processed_chunk) -> bool:
    if not isinstance(processed_chunk, dict):
        return False
    if processed_chunk.get("type") != "content_block_delta":
        return False
    delta = processed_chunk.get("delta")
    if not isinstance(delta, dict):
        return False
    if delta.get("type") == "text_delta":
        return not delta.get("text")
    if delta.get("type") == "thinking_delta":
        return not delta.get("thinking")
    return False


def _block_start_for_processed_chunk(stream_wrapper, processed_chunk):
    delta_type = _delta_type(processed_chunk)
    if delta_type == "thinking_delta":
        return "thinking", {"type": "thinking", "thinking": "", "signature": ""}
    if delta_type == "input_json_delta":
        return "tool_use", stream_wrapper.current_content_block_start
    return "text", {"type": "text", "text": ""}


def _queue_processed_content_chunk(stream_wrapper, processed_chunk, *, force_new_block=False):
    if _is_empty_content_delta(processed_chunk):
        return

    block_type, block_start = _block_start_for_processed_chunk(
        stream_wrapper,
        processed_chunk,
    )
    current_block_type = getattr(
        stream_wrapper,
        "_web_meta_eval_current_content_block_type",
        None,
    )
    current_block_index = getattr(
        stream_wrapper,
        "_web_meta_eval_current_content_block_index",
        None,
    )

    if force_new_block and current_block_type is not None:
        stream_wrapper.chunk_queue.append(
            {
                "type": "content_block_stop",
                "index": current_block_index,
            }
        )
        current_block_type = None
        current_block_index = None
        stream_wrapper._web_meta_eval_current_content_block_type = None
        stream_wrapper._web_meta_eval_current_content_block_index = None

    if current_block_type is None:
        stream_wrapper.sent_content_block_start = True
        stream_wrapper._web_meta_eval_current_content_block_type = block_type
        current_block_index = stream_wrapper.current_content_block_index
        stream_wrapper._web_meta_eval_current_content_block_index = current_block_index
        stream_wrapper.chunk_queue.append(
            {
                "type": "content_block_start",
                "index": current_block_index,
                "content_block": block_start,
            }
        )
    elif current_block_type != block_type:
        stream_wrapper.chunk_queue.append(
            {
                "type": "content_block_stop",
                "index": current_block_index,
            }
        )
        stream_wrapper.current_content_block_index = max(
            stream_wrapper.current_content_block_index,
            current_block_index + 1,
        )
        stream_wrapper._web_meta_eval_current_content_block_type = block_type
        current_block_index = stream_wrapper.current_content_block_index
        stream_wrapper._web_meta_eval_current_content_block_index = current_block_index
        stream_wrapper.chunk_queue.append(
            {
                "type": "content_block_start",
                "index": current_block_index,
                "content_block": block_start,
            }
        )

    if isinstance(processed_chunk, dict):
        processed_chunk["index"] = current_block_index
    stream_wrapper.chunk_queue.append(processed_chunk)


def _queue_content_block_stop_if_open(stream_wrapper) -> None:
    if getattr(stream_wrapper, "_web_meta_eval_current_content_block_type", None) is None:
        return
    stream_wrapper.chunk_queue.append(
        {
            "type": "content_block_stop",
            "index": stream_wrapper._web_meta_eval_current_content_block_index,
        }
    )
    stream_wrapper._web_meta_eval_current_content_block_type = None
    stream_wrapper._web_meta_eval_current_content_block_index = None
    stream_wrapper.sent_content_block_finish = True


def _cache_anchor_text() -> str:
    lines = [
        CACHE_ANCHOR_MARKER,
        (
            "This stable provider prompt-cache anchor is not task evidence. "
            "Ignore it when judging the web pages; it exists only to make the "
            "Bailian/DashScope prompt-cache breakpoint stable across agent turns."
        ),
    ]
    for idx in range(160):
        lines.append(
            "Stable cache anchor line "
            f"{idx:03d}: preserve browser-agent evaluation constraints, "
            "visual evidence discipline, dynamic behavior comparison, and "
            "tool-use consistency without adding sample-specific facts."
        )
    return "\n".join(lines)


def _strip_cache_control(value) -> None:
    if isinstance(value, dict):
        value.pop("cache_control", None)
        for item in value.values():
            _strip_cache_control(item)
    elif isinstance(value, list):
        for item in value:
            _strip_cache_control(item)


def _load_native_video_manifest() -> dict:
    manifest_path = (
        os.environ.get("WEB_META_EVAL_NATIVE_VIDEO_MANIFEST")
        or os.environ.get("WEB_EVAL_NATIVE_VIDEO_MANIFEST")
    )
    if not manifest_path:
        return {}
    path = Path(manifest_path)
    if not path.exists():
        return {}
    entries = {}

    def add_entry(entry):
        if not isinstance(entry, dict):
            return
        artifact_id = entry.get("artifactId")
        if isinstance(artifact_id, str) and artifact_id:
            entries[artifact_id] = entry

    try:
        manifest_text = path.read_text(encoding="utf-8")
        parsed_manifest = json.loads(manifest_text)
        if isinstance(parsed_manifest, list):
            for entry in parsed_manifest:
                add_entry(entry)
        elif isinstance(parsed_manifest, dict):
            if parsed_manifest.get("artifactId"):
                add_entry(parsed_manifest)
            else:
                for entry in parsed_manifest.values():
                    add_entry(entry)
        return entries
    except Exception:
        pass
    try:
        for line in manifest_text.splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            add_entry(entry)
    except Exception:
        return entries
    return entries


def _extract_native_video_payloads(text: str):
    if not isinstance(text, str) or NATIVE_VIDEO_MARKER not in text:
        return text, []

    kept_lines = []
    payloads = []
    for line in text.splitlines():
        match = NATIVE_VIDEO_LINE_RE.match(line)
        if not match:
            kept_lines.append(line)
            continue
        try:
            payload = json.loads(match.group(1))
        except Exception:
            kept_lines.append(line)
            continue
        if payload.get("marker") != NATIVE_VIDEO_MARKER:
            kept_lines.append(line)
            continue
        payloads.append(payload)
    return "\n".join(kept_lines).strip(), payloads


def _native_video_block(payload, manifest):
    artifact_id = payload.get("artifactId")
    manifest_entry = manifest.get(artifact_id, {}) if isinstance(artifact_id, str) else {}
    entry = {**manifest_entry, **payload}
    video_path = entry.get("path")
    if not isinstance(video_path, str) or not video_path:
        return None

    path = Path(video_path)
    try:
        data = path.read_bytes()
    except Exception:
        return None

    max_bytes = _native_video_max_bytes()
    if max_bytes and len(data) > max_bytes:
        return None

    strategy = os.environ.get("WEB_META_EVAL_NATIVE_VIDEO_STRATEGY", "openai_compatible").lower()
    if strategy == "disabled":
        return None
    if strategy not in NATIVE_VIDEO_STRATEGIES:
        strategy = "openai_compatible"

    mime_type = entry.get("mimeType") or "video/mp4"
    if strategy in {"moonshot", "kimi"}:
        file_id = _moonshot_upload_video(path, data, mime_type)
        return {"type": "video_url", "video_url": {"url": f"ms://{file_id}"}}
    data_uri = f"data:{mime_type};base64," + base64.b64encode(data).decode("ascii")
    if strategy == "gemini":
        # LiteLLM 1.93's Gemini converter accepts image_url as the generic
        # image/audio/video media carrier and emits native inlineData using
        # the data URI's actual MIME type. Its video_url branch is absent.
        return {
            "type": "image_url",
            "image_url": {"url": data_uri, "format": mime_type},
        }
    if strategy in {"dashscope", "bailian"}:
        try:
            sampling_fps = float(entry.get("fps", 4))
        except (TypeError, ValueError):
            sampling_fps = 4.0
        sampling_fps = max(0.1, min(10.0, sampling_fps))
        if sampling_fps.is_integer():
            sampling_fps = int(sampling_fps)
        return {
            "type": "video_url",
            "video_url": {"url": data_uri},
            "fps": sampling_fps,
        }
    if strategy in {"bailian_kimi", "mimo"}:
        try:
            sampling_fps = float(entry.get("fps", 4))
        except (TypeError, ValueError):
            sampling_fps = 4.0
        sampling_fps = max(0.1, min(10.0, sampling_fps))
        if sampling_fps.is_integer():
            sampling_fps = int(sampling_fps)
        block = {
            "type": "video_url",
            "video_url": {"url": data_uri},
            "fps": sampling_fps,
        }
        if strategy == "mimo":
            block["media_resolution"] = "default"
        return block
    if strategy in {"zai", "zhipu", "glm"}:
        # Z.AI's OpenAI-compatible video input accepts the Base64 payload as
        # video_url.url without a data-URI prefix.
        return {
            "type": "video_url",
            "video_url": {"url": data_uri.partition(",")[2]},
        }
    return {"type": "video_url", "video_url": {"url": data_uri}}


def _enforce_zai_single_visual_modality(messages) -> bool:
    strategy = os.environ.get(
        "WEB_META_EVAL_NATIVE_VIDEO_STRATEGY",
        "openai_compatible",
    ).lower()
    if strategy not in {"zai", "zhipu", "glm"} or not isinstance(messages, list):
        return False

    has_video = any(
        isinstance(message, dict)
        and isinstance(message.get("content"), list)
        and any(
            isinstance(block, dict) and block.get("type") == "video_url"
            for block in message["content"]
        )
        for message in messages
    )
    if not has_video:
        return False

    conflicting_types = {
        "image_url",
        "input_image",
        "file",
        "file_url",
        "input_file",
    }
    changed = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        filtered = [
            block
            for block in content
            if not (
                isinstance(block, dict)
                and block.get("type") in conflicting_types
            )
        ]
        if len(filtered) == len(content):
            continue
        if not filtered:
            filtered = [{
                "type": "text",
                "text": "[Visual attachment omitted because native video input is present.]",
            }]
        message["content"] = filtered
        changed = True
    return changed


def _inject_native_video_blocks(messages) -> bool:
    if not _native_video_upload_enabled() or not isinstance(messages, list):
        return False

    manifest = _load_native_video_manifest()
    changed = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            kept_text, payloads, _ = _strip_native_video_markers_deep(content)
            if not payloads:
                continue
            new_content = []
            if kept_text:
                new_content.append({"type": "text", "text": kept_text})
            for payload in payloads:
                block = _native_video_block(payload, manifest)
                if block is not None:
                    new_content.append(block)
            message["content"] = new_content
            changed = True
            continue

        if not isinstance(content, list):
            continue

        new_content = []
        message_changed = False
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                new_content.append(block)
                continue
            text = block.get("text")
            kept_text, payloads, _ = _strip_native_video_markers_deep(text)
            if not payloads:
                new_content.append(block)
                continue
            if kept_text:
                kept_block = dict(block)
                kept_block["text"] = kept_text
                new_content.append(kept_block)
            for payload in payloads:
                video_block = _native_video_block(payload, manifest)
                if video_block is not None:
                    new_content.append(video_block)
            message_changed = True
        if message_changed:
            message["content"] = new_content
            changed = True
    _enforce_zai_single_visual_modality(messages)
    if _relocate_tool_visuals(messages):
        changed = True
    return changed


def _relocate_tool_visuals(messages) -> bool:
    """Move visual attachments out of OpenAI ``tool`` messages.

    Mimo and MiniMax consume visual blocks in user messages. Keep the textual
    tool result in its protocol-correct ``tool`` message and expose screenshots
    or recordings in the immediately following user turn.
    """
    if not isinstance(messages, list):
        return False

    visual_types = {"video_url", "video", "image_url", "image"}
    changed = False
    relocated = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") == "user":
            relocated.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list):
            relocated.append(message)
            continue

        video_blocks = [
            block
            for block in content
            if isinstance(block, dict) and block.get("type") in visual_types
        ]
        if not video_blocks:
            relocated.append(message)
            continue

        preserved = dict(message)
        preserved_content = [
            block
            for block in content
            if not (isinstance(block, dict) and block.get("type") in visual_types)
        ]
        if not preserved_content:
            preserved_content = [
                {
                    "type": "text",
                    "text": "[Recorded video attached in the following user message.]",
                }
            ]
        preserved["content"] = preserved_content
        relocated.append(preserved)
        relocated.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "The preceding web evaluation tool result includes this visual evidence. "
                            "Treat it as the visual output returned by that tool call."
                        ),
                    },
                    *video_blocks,
                ],
            }
        )
        changed = True

    if changed:
        messages[:] = relocated
    return changed


def _volcengine_responses_video_block(payload, manifest):
    block = _native_video_block(payload, manifest)
    if not isinstance(block, dict) or block.get("type") != "video_url":
        return None
    video_url = block.get("video_url")
    if isinstance(video_url, dict):
        video_url = video_url.get("url")
    if not isinstance(video_url, str) or not video_url:
        return None
    return {
        "type": "input_video",
        "video_url": video_url,
    }


def _strip_native_video_markers_deep(value):
    """Remove native-video markers from a Responses item and return payloads."""
    if isinstance(value, str):
        kept, payloads = _extract_native_video_payloads(value)
        if payloads:
            return kept, payloads, True
        if NATIVE_VIDEO_MARKER not in value:
            return value, [], False
        # Function-call outputs may serialize their content blocks as JSON,
        # optionally behind Codex's ``Wall time`` / ``Output`` wrapper.
        prefix = ""
        candidate = value
        separator = "\nOutput:\n"
        if separator in value:
            wrapper, candidate = value.split(separator, 1)
            prefix = wrapper + separator
        try:
            nested = json.loads(candidate)
        except Exception:
            return value, [], False
        cleaned, payloads, changed = _strip_native_video_markers_deep(nested)
        if not changed:
            return value, [], False
        return (
            prefix + json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")),
            payloads,
            True,
        )

    if isinstance(value, list):
        cleaned = []
        payloads = []
        changed = False
        for item in value:
            new_item, item_payloads, item_changed = (
                _strip_native_video_markers_deep(item)
            )
            cleaned.append(new_item)
            payloads.extend(item_payloads)
            changed = changed or item_changed
        return cleaned, payloads, changed

    if isinstance(value, dict):
        cleaned = {}
        payloads = []
        changed = False
        for key, item in value.items():
            new_item, item_payloads, item_changed = (
                _strip_native_video_markers_deep(item)
            )
            cleaned[key] = new_item
            payloads.extend(item_payloads)
            changed = changed or item_changed
        return cleaned, payloads, changed

    return value, [], False


def _inject_volcengine_responses_native_video(translated) -> bool:
    if not _native_video_upload_enabled() or not isinstance(translated, dict):
        return False
    input_items = translated.get("input")
    if not isinstance(input_items, list):
        return False

    manifest = _load_native_video_manifest()
    rewritten = []
    changed = False
    for item in input_items:
        cleaned_item, payloads, item_changed = _strip_native_video_markers_deep(item)
        rewritten.append(cleaned_item)
        changed = changed or item_changed
        video_blocks = []
        for payload in payloads:
            block = _volcengine_responses_video_block(payload, manifest)
            if block is not None:
                video_blocks.append(block)
        if video_blocks:
            rewritten.append({
                "type": "message",
                "role": "user",
                "content": video_blocks,
            })

    if changed:
        translated["input"] = rewritten
    return changed


def _limit_image_blocks(messages) -> bool:
    try:
        limit = int(os.environ.get("WEB_META_EVAL_MAX_IMAGE_BLOCKS", "0"))
    except ValueError:
        return False
    if limit <= 0 or not isinstance(messages, list):
        return False

    image_blocks = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for index, block in enumerate(content):
            if isinstance(block, dict) and block.get("type") in {
                "image",
                "image_url",
            }:
                image_blocks.append((content, index))

    remove_count = max(0, len(image_blocks) - limit)
    if remove_count == 0:
        return False
    removals = {}
    for content, index in image_blocks[:remove_count]:
        removals.setdefault(id(content), (content, set()))[1].add(index)
    for content, indexes in removals.values():
        content[:] = [
            block for index, block in enumerate(content) if index not in indexes
        ]
    return True


def _normalize_mimo_reasoning_messages(messages) -> bool:
    if (
        os.environ.get("WEB_META_EVAL_NATIVE_VIDEO_STRATEGY") != "mimo"
        or not isinstance(messages, list)
    ):
        return False

    changed = False
    normalized_messages = []
    pending_visual_blocks = []

    def flush_visual_blocks() -> None:
        nonlocal changed
        if not pending_visual_blocks:
            return
        normalized_messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Visual evidence returned by the preceding browser tool call(s).",
                    },
                    *pending_visual_blocks,
                ],
            }
        )
        pending_visual_blocks.clear()
        changed = True

    for message in messages:
        if not isinstance(message, dict):
            flush_visual_blocks()
            normalized_messages.append(message)
            continue

        role = message.get("role")
        if role == "tool" and isinstance(message.get("content"), list):
            text_parts = []
            for block in message["content"]:
                if isinstance(block, str):
                    text_parts.append(block)
                elif isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str) and text:
                        text_parts.append(text)
                elif isinstance(block, dict) and block.get("type") in {
                    "image_url",
                    "video_url",
                    "input_video",
                }:
                    pending_visual_blocks.append(block)
            message["content"] = "\n".join(text_parts) or (
                "Visual evidence is attached in the following user message."
            )
            normalized_messages.append(message)
            changed = True
            continue

        flush_visual_blocks()
        if role == "assistant":
            thinking_blocks = message.pop("thinking_blocks", None)
            reasoning_parts = []
            if isinstance(thinking_blocks, list):
                for block in thinking_blocks:
                    thinking = _get_field(block, "thinking")
                    if isinstance(thinking, str) and thinking:
                        reasoning_parts.append(thinking)
            if reasoning_parts:
                message["reasoning_content"] = "".join(reasoning_parts)
            if message.get("content") is None:
                message["content"] = ""
            changed = changed or thinking_blocks is not None
        normalized_messages.append(message)

    flush_visual_blocks()
    if changed:
        messages[:] = normalized_messages
    return changed


def _apply_provider_reasoning_controls(translated) -> None:
    if not isinstance(translated, dict):
        return
    thinking_type = _configured_thinking_type()
    reasoning_effort = _configured_reasoning_effort()
    reasoning_summary = _configured_reasoning_summary()
    reasoning_split = os.environ.get("WEB_META_EVAL_REASONING_SPLIT") == "1"
    if (
        not thinking_type
        and not reasoning_effort
        and not reasoning_summary
        and not reasoning_split
    ):
        return

    extra_body = translated.setdefault("extra_body", {})
    if not isinstance(extra_body, dict):
        extra_body = {}
        translated["extra_body"] = extra_body

    if thinking_type:
        translated["thinking"] = {"type": thinking_type}
        extra_body["thinking"] = {"type": thinking_type}
    if reasoning_effort:
        translated["reasoning_effort"] = reasoning_effort
        extra_body["reasoning_effort"] = reasoning_effort
    if reasoning_summary:
        reasoning = {"summary": reasoning_summary}
        if reasoning_effort:
            reasoning["effort"] = reasoning_effort
        translated["reasoning"] = dict(reasoning)
        extra_body["reasoning"] = dict(reasoning)
    if reasoning_split:
        translated["reasoning_split"] = True
        extra_body["reasoning_split"] = True

    if reasoning_split or _cache_usage_capture_enabled():
        stream_options = translated.setdefault("stream_options", {})
        if not isinstance(stream_options, dict):
            stream_options = {}
            translated["stream_options"] = stream_options
        stream_options["include_usage"] = True


def _system_content_has_anchor(content) -> bool:
    if isinstance(content, str):
        return CACHE_ANCHOR_MARKER in content
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            text = block.get("text")
            if isinstance(text, str) and CACHE_ANCHOR_MARKER in text:
                return True
    return False


def _is_volatile_system_text(text: str) -> bool:
    stripped = text.strip()
    return any(stripped.startswith(prefix) for prefix in VOLATILE_SYSTEM_PREFIXES)


def _remove_volatile_system_blocks(messages) -> bool:
    if not isinstance(messages, list):
        return False

    changed = False
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            lines = content.splitlines()
            kept = [line for line in lines if not _is_volatile_system_text(line)]
            if kept != lines:
                message["content"] = "\n".join(kept)
                changed = True
            continue
        if not isinstance(content, list):
            continue

        kept = []
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and _is_volatile_system_text(block["text"])
            ):
                changed = True
                continue
            kept.append(block)
        if len(kept) != len(content):
            message["content"] = kept
    return changed


def _remove_cache_anchor_messages(messages) -> bool:
    if not isinstance(messages, list):
        return False

    kept = []
    changed = False
    for message in messages:
        if (
            isinstance(message, dict)
            and message.get("role") == "system"
            and _system_content_has_anchor(message.get("content"))
        ):
            changed = True
            continue
        kept.append(message)

    if changed:
        messages[:] = kept
    return changed


def _ensure_system_cache_anchor(messages) -> bool:
    if not isinstance(messages, list):
        return False

    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        if _system_content_has_anchor(message.get("content")):
            return False

    anchor_block = {
        "type": "text",
        "text": _cache_anchor_text(),
        "cache_control": dict(CACHE_CONTROL),
    }
    # Claude Code includes a volatile billing/header block in the system message.
    # Keep the provider cache anchor in its own leading message so that the
    # cached prefix does not include later changing system blocks.
    messages.insert(0, {"role": "system", "content": [anchor_block]})
    return True


def _ensure_rolling_cache_breakpoints(messages) -> bool:
    if not isinstance(messages, list):
        return False

    markers_added = 0
    for message_index in range(len(messages) - 1, -1, -1):
        if markers_added >= MAX_ROLLING_CACHE_MARKERS:
            break
        message = messages[message_index]
        if not isinstance(message, dict):
            continue
        content = message.get("content")

        if isinstance(content, str):
            if len(content) < MIN_ROLLING_CACHE_TEXT_CHARS:
                continue
            message["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": dict(CACHE_CONTROL),
                }
            ]
            markers_added += 1
            continue

        if not isinstance(content, list):
            continue

        for block_index in range(len(content) - 1, -1, -1):
            block = content[block_index]
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if not isinstance(text, str) or len(text) < MIN_ROLLING_CACHE_TEXT_CHARS:
                continue
            block["cache_control"] = dict(CACHE_CONTROL)
            markers_added += 1
            break

    return markers_added > 0


def _patch_litellm_openai_cache_control() -> None:
    if not _dashscope_prompt_cache_enabled():
        return

    try:
        from litellm.llms.openai.chat.gpt_transformation import OpenAIGPTConfig
    except Exception:
        return

    original = OpenAIGPTConfig.remove_cache_control_flag_from_messages_and_tools
    if getattr(original, "_web_meta_eval_dashscope_cache_patch", False):
        return

    def preserve_qwen_cache_control(self, model, messages, tools=None):
        if isinstance(model, str) and model.startswith(
            ("qwen", "openai/qwen", "dashscope/qwen")
        ):
            return messages, tools
        return original(self, model, messages, tools)

    preserve_qwen_cache_control._web_meta_eval_dashscope_cache_patch = True
    OpenAIGPTConfig.remove_cache_control_flag_from_messages_and_tools = (
        preserve_qwen_cache_control
    )


def _ensure_stable_user_cache_breakpoint(messages) -> bool:
    if not isinstance(messages, list):
        return False

    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            if len(content) < MIN_STABLE_USER_TEXT_CHARS:
                continue
            message["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": dict(CACHE_CONTROL),
                }
            ]
            return True
        if not isinstance(content, list):
            continue

        best_block = None
        best_len = 0
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            if len(text) > best_len:
                best_block = block
                best_len = len(text)

        if best_block is None or best_len < MIN_STABLE_USER_TEXT_CHARS:
            continue
        best_block.setdefault("cache_control", dict(CACHE_CONTROL))
        return True

    return False


def _patch_litellm_anthropic_request_cache_breakpoint() -> None:
    if not (
        _dashscope_prompt_cache_enabled()
        or _native_video_upload_enabled()
        or _reasoning_capture_enabled()
    ):
        return

    try:
        from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
            LiteLLMAnthropicMessagesAdapter,
        )
    except Exception:
        return

    original = LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai
    if getattr(original, "_web_meta_eval_dashscope_cache_patch", False):
        return

    def translate_with_stable_cache_breakpoint(self, anthropic_message_request):
        translated = original(self, anthropic_message_request)
        request_body = translated
        if (
            isinstance(translated, tuple)
            and translated
            and isinstance(translated[0], dict)
        ):
            request_body = translated[0]
        if isinstance(request_body, dict):
            messages = request_body.get("messages")
            if _dashscope_prompt_cache_enabled():
                _strip_cache_control(messages)
                _remove_volatile_system_blocks(messages)
                _remove_cache_anchor_messages(messages)
                _ensure_rolling_cache_breakpoints(messages)
            _inject_native_video_blocks(messages)
            _normalize_mimo_reasoning_messages(messages)
            model_name = str(request_body.get("model") or "").lower()
            configured_model_name = os.environ.get(
                "WEB_META_EVAL_PROVIDER_MODEL",
                "",
            ).strip().lower()
            if (
                _reasoning_capture_enabled()
                and "gpt" not in model_name
                and "gpt" not in configured_model_name
                and "mimo" not in model_name
                and "mimo" not in configured_model_name
            ):
                request_body.setdefault("enable_thinking", True)
            _apply_provider_reasoning_controls(request_body)
            _limit_image_blocks(messages)
        return translated

    translate_with_stable_cache_breakpoint._web_meta_eval_dashscope_cache_patch = True
    LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai = (
        translate_with_stable_cache_breakpoint
    )


def _patch_litellm_anthropic_to_responses_volcengine() -> None:
    if os.environ.get("WEB_META_EVAL_NATIVE_VIDEO_STRATEGY") != "volcengine":
        return

    try:
        from litellm.llms.anthropic.experimental_pass_through.responses_adapters.transformation import (
            LiteLLMAnthropicToResponsesAPIAdapter,
        )
    except Exception:
        return

    original = LiteLLMAnthropicToResponsesAPIAdapter.translate_request
    if getattr(original, "_web_meta_eval_volcengine_patch", False):
        return

    def translate_request_without_user(self, anthropic_request):
        translated = original(self, anthropic_request)
        if isinstance(translated, dict):
            # Volcengine's Responses API rejects the optional OpenAI `user`
            # tracking field populated from Anthropic metadata.user_id.
            translated.pop("user", None)
            input_items = translated.get("input")
            if isinstance(input_items, list):
                for item in input_items:
                    if not isinstance(item, dict):
                        continue
                    # Ark requires response-output items to retain their
                    # completion status when a stateless conversation replays
                    # them as the next request's input. LiteLLM currently drops
                    # that field while translating Anthropic assistant history.
                    if item.get("type") == "function_call":
                        item.setdefault("status", "completed")
                    elif (
                        item.get("type") == "message"
                        and item.get("role") == "assistant"
                    ):
                        item.setdefault("status", "completed")
            _inject_volcengine_responses_native_video(translated)
        return translated

    translate_request_without_user._web_meta_eval_volcengine_patch = True
    LiteLLMAnthropicToResponsesAPIAdapter.translate_request = (
        translate_request_without_user
    )


def _patch_litellm_anthropic_message_native_video() -> None:
    if not _native_video_upload_enabled():
        return

    try:
        from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
            LiteLLMAnthropicMessagesAdapter,
        )
    except Exception:
        return

    original = LiteLLMAnthropicMessagesAdapter.translate_anthropic_messages_to_openai
    if getattr(original, "_web_meta_eval_native_video_patch", False):
        return

    def translate_messages_with_native_video(self, messages, model=None):
        translated = original(self, messages, model)
        _inject_native_video_blocks(translated)
        _limit_image_blocks(translated)
        return translated

    translate_messages_with_native_video._web_meta_eval_native_video_patch = True
    LiteLLMAnthropicMessagesAdapter.translate_anthropic_messages_to_openai = (
        translate_messages_with_native_video
    )


def _usage_int(usage, public_name: str, private_name: str) -> int | None:
    value = getattr(usage, public_name, None)
    if value is None:
        value = getattr(usage, private_name, None)
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return None


def _cached_tokens_from_usage(usage) -> int | None:
    details = getattr(usage, "prompt_tokens_details", None)
    if details is None:
        return None
    if isinstance(details, dict):
        value = details.get("cached_tokens")
    else:
        value = getattr(details, "cached_tokens", None)
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return None


def _prompt_details_int(usage, key: str) -> int | None:
    details = getattr(usage, "prompt_tokens_details", None)
    if details is None:
        return None
    if isinstance(details, dict):
        value = details.get(key)
    else:
        value = getattr(details, key, None)
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return None


def _prompt_details_cache_creation(usage) -> int | None:
    value = _prompt_details_int(usage, "cache_creation_input_tokens")
    if value is not None:
        return value
    details = getattr(usage, "prompt_tokens_details", None)
    if details is None:
        return None
    if isinstance(details, dict):
        cache_creation = details.get("cache_creation")
    else:
        cache_creation = getattr(details, "cache_creation", None)
    if not isinstance(cache_creation, dict):
        return None
    value = cache_creation.get("ephemeral_5m_input_tokens")
    if value is None:
        return None
    try:
        return int(value)
    except Exception:
        return None


def _patch_litellm_anthropic_usage_translation() -> None:
    enable_cache_usage = _cache_usage_capture_enabled()
    enable_reasoning_capture = _reasoning_capture_enabled()
    if not enable_cache_usage and not enable_reasoning_capture:
        return

    try:
        from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
            LiteLLMAnthropicMessagesAdapter,
        )
        from litellm.llms.anthropic.experimental_pass_through.adapters.streaming_iterator import (
            AnthropicStreamWrapper,
        )
    except Exception:
        return

    original = LiteLLMAnthropicMessagesAdapter.translate_openai_response_to_anthropic
    original_stream = (
        LiteLLMAnthropicMessagesAdapter.translate_streaming_openai_response_to_anthropic
    )
    if getattr(original, "_web_meta_eval_dashscope_cache_patch", False):
        original = None
    if getattr(original_stream, "_web_meta_eval_dashscope_cache_patch", False):
        original_stream = None
    if original is None and original_stream is None:
        return

    def add_cache_usage(anthropic_usage, usage) -> None:
        cache_creation = _usage_int(
            usage, "cache_creation_input_tokens", "_cache_creation_input_tokens"
        )
        nested_cache_creation = _prompt_details_cache_creation(usage)
        if nested_cache_creation is not None and (
            cache_creation is None or cache_creation == 0
        ):
            cache_creation = nested_cache_creation
        cache_read = _usage_int(
            usage, "cache_read_input_tokens", "_cache_read_input_tokens"
        )
        nested_cache_read = _cached_tokens_from_usage(usage)
        if nested_cache_read is not None and (cache_read is None or cache_read == 0):
            cache_read = nested_cache_read

        if cache_creation is not None:
            anthropic_usage["cache_creation_input_tokens"] = cache_creation
        if cache_read is not None:
            anthropic_usage["cache_read_input_tokens"] = cache_read

        # OpenAI-compatible usage reports prompt_tokens as the total prompt,
        # including cached tokens. Anthropic usage reports input_tokens,
        # cache_creation_input_tokens, and cache_read_input_tokens as disjoint
        # buckets. Convert the total instead of counting cached input twice.
        prompt_tokens = _usage_int(usage, "prompt_tokens", "_prompt_tokens")
        if prompt_tokens is not None:
            anthropic_usage["input_tokens"] = max(
                0,
                prompt_tokens
                - max(0, cache_creation or 0)
                - max(0, cache_read or 0),
            )

    if original is not None:

        def translate_with_cache_usage(self, response, *args, **kwargs):
            translated = original(self, response, *args, **kwargs)
            if enable_reasoning_capture:
                _prepend_anthropic_thinking_block(
                    translated,
                    _extract_response_reasoning(response),
                )
            usage = getattr(response, "usage", None)
            if usage is None or not enable_cache_usage:
                return translated

            anthropic_usage = translated.setdefault("usage", {})
            add_cache_usage(anthropic_usage, usage)
            return translated

        translate_with_cache_usage._web_meta_eval_dashscope_cache_patch = True
        LiteLLMAnthropicMessagesAdapter.translate_openai_response_to_anthropic = (
            translate_with_cache_usage
        )

    if original_stream is not None:

        def translate_streaming_with_cache_usage(
            self,
            response,
            current_content_block_index,
            *args,
            **kwargs,
        ):
            if enable_reasoning_capture:
                reasoning = _extract_stream_reasoning(response)
                if reasoning:
                    return _stream_reasoning_delta(
                        reasoning,
                        current_content_block_index,
                    )
            translated = original_stream(
                self,
                response,
                current_content_block_index,
                *args,
                **kwargs,
            )
            usage = getattr(response, "usage", None)
            if usage is None and hasattr(response, "_hidden_params"):
                usage = response._hidden_params.get("usage")
            if enable_cache_usage and usage is not None and isinstance(translated, dict):
                anthropic_usage = translated.setdefault("usage", {})
                add_cache_usage(anthropic_usage, usage)
            return translated

        translate_streaming_with_cache_usage._web_meta_eval_dashscope_cache_patch = True
        LiteLLMAnthropicMessagesAdapter.translate_streaming_openai_response_to_anthropic = (
            translate_streaming_with_cache_usage
        )

    original_anext = AnthropicStreamWrapper.__anext__
    if getattr(original_anext, "_web_meta_eval_dashscope_cache_patch", False):
        return

    async def anext_with_cache_usage(self):  # noqa: PLR0915
        import traceback
        import uuid
        from litellm import verbose_logger
        from litellm.types.llms.anthropic import UsageDelta
        from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
            LiteLLMAnthropicMessagesAdapter,
        )

        try:
            if self.chunk_queue:
                return self.chunk_queue.popleft()

            if self.sent_first_chunk is False:
                self.sent_first_chunk = True
                self.chunk_queue.append(
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg_{}".format(uuid.uuid4()),
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                            "model": self.model,
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": UsageDelta(input_tokens=0, output_tokens=0),
                        },
                    }
                )
                return self.chunk_queue.popleft()

            async for chunk in self.completion_stream:
                if chunk == "None" or chunk is None:
                    raise Exception

                should_start_new_block = self._should_start_new_content_block(chunk)
                if should_start_new_block:
                    self._increment_content_block_index()

                processed_chunk = LiteLLMAnthropicMessagesAdapter().translate_streaming_openai_response_to_anthropic(
                    response=chunk,
                    current_content_block_index=self.current_content_block_index,
                )

                if (
                    self.holding_stop_reason_chunk is not None
                    and getattr(chunk, "usage", None) is not None
                ):
                    merged_chunk = self.holding_stop_reason_chunk.copy()
                    if "delta" not in merged_chunk:
                        merged_chunk["delta"] = {}

                    merged_usage = {
                        "input_tokens": chunk.usage.prompt_tokens or 0,
                        "output_tokens": chunk.usage.completion_tokens or 0,
                    }
                    add_cache_usage(merged_usage, chunk.usage)
                    merged_chunk["usage"] = merged_usage

                    self.chunk_queue.append(merged_chunk)
                    self.holding_stop_reason_chunk = None
                    return self.chunk_queue.popleft()

                if (
                    processed_chunk["type"] == "message_delta"
                    and self.sent_content_block_finish is False
                ):
                    had_open_block = (
                        getattr(
                            self,
                            "_web_meta_eval_current_content_block_type",
                            None,
                        )
                        is not None
                    )
                    _queue_content_block_stop_if_open(self)
                    if (
                        had_open_block
                        and processed_chunk.get("delta", {}).get("stop_reason")
                        is not None
                    ):
                        self.holding_stop_reason_chunk = processed_chunk
                    else:
                        self.chunk_queue.append(processed_chunk)
                    if self.chunk_queue:
                        return self.chunk_queue.popleft()
                    continue
                elif self.holding_chunk is not None:
                    self.chunk_queue.append(self.holding_chunk)
                    self.chunk_queue.append(processed_chunk)
                    self.holding_chunk = None
                    return self.chunk_queue.popleft()
                else:
                    _queue_processed_content_chunk(
                        self,
                        processed_chunk,
                        force_new_block=should_start_new_block,
                    )
                    if self.chunk_queue:
                        return self.chunk_queue.popleft()
                    continue

            if self.holding_stop_reason_chunk is not None:
                self.chunk_queue.append(self.holding_stop_reason_chunk)
                self.holding_stop_reason_chunk = None

            if self.holding_chunk is not None:
                self.chunk_queue.append(self.holding_chunk)
                self.holding_chunk = None

            if not self.sent_last_message:
                self.sent_last_message = True
                self.chunk_queue.append({"type": "message_stop"})

            if self.chunk_queue:
                return self.chunk_queue.popleft()

            raise StopIteration

        except StopIteration:
            if self.chunk_queue:
                return self.chunk_queue.popleft()
            if self.holding_stop_reason_chunk is not None:
                return self.holding_stop_reason_chunk
            if not self.sent_last_message:
                self.sent_last_message = True
                return {"type": "message_stop"}
            raise StopAsyncIteration
        except Exception as exc:
            verbose_logger.error(
                "Anthropic Adapter - {}\n{}".format(exc, traceback.format_exc())
            )
            raise StopAsyncIteration

    anext_with_cache_usage._web_meta_eval_dashscope_cache_patch = True
    AnthropicStreamWrapper.__anext__ = anext_with_cache_usage


_force_chat_completions_for_anthropic_messages()
_patch_litellm_teamrouter_gemini_request_keys()
_patch_litellm_teamrouter_gemini_streaming_reasoning()
_patch_litellm_openai_cache_control()
_patch_litellm_anthropic_message_native_video()
_patch_litellm_anthropic_request_cache_breakpoint()
_patch_litellm_anthropic_to_responses_volcengine()
_patch_litellm_anthropic_usage_translation()


def _patch_litellm_responses_chat_bridge():
    """Apply provider fixes when Codex enters LiteLLM through /v1/responses."""
    if os.environ.get("WEB_META_EVAL_FORCE_RESPONSES_TO_CHAT") == "1":
        try:
            from litellm.utils import ProviderConfigManager

            config_name = "get_provider_responses_api_config"
            original_config = getattr(ProviderConfigManager, config_name)
            if not getattr(
                original_config, "_web_meta_eval_force_chat_patch", False
            ):

                def force_chat_config(*args, **kwargs):
                    if os.environ.get("WEB_META_EVAL_FORCE_RESPONSES_TO_CHAT") == "1":
                        return None
                    return original_config(*args, **kwargs)

                force_chat_config._web_meta_eval_force_chat_patch = True
                setattr(ProviderConfigManager, config_name, staticmethod(force_chat_config))
        except Exception:
            pass
    try:
        from litellm.responses.litellm_completion_transformation.transformation import (
            LiteLLMCompletionResponsesConfig,
        )
    except Exception:
        return

    transform_name = "transform_responses_api_request_to_chat_completion_request"
    original_transform = getattr(LiteLLMCompletionResponsesConfig, transform_name, None)
    if original_transform is not None and not getattr(
        original_transform, "_web_meta_eval_responses_bridge_patch", False
    ):

        def transform_with_provider_fixes(*args, **kwargs):
            responses_request = kwargs.get("responses_api_request")
            if responses_request is None and len(args) >= 3:
                responses_request = args[2]
            if isinstance(responses_request, dict):
                responses_input = kwargs.get("input")
                if responses_input is None and len(args) >= 2:
                    responses_input = args[1]
                if responses_input is None:
                    responses_input = responses_request.get("input")
                normalized_input = []
                for input_item in responses_input or []:
                    if not isinstance(input_item, dict):
                        normalized_input.append(input_item)
                        continue
                    item_type = input_item.get("type")
                    if item_type == "reasoning":
                        summary_text = "\n".join(
                            part.get("text", "")
                            for part in input_item.get("summary") or []
                            if isinstance(part, dict) and part.get("text")
                        ).strip()
                        if summary_text:
                            normalized_input.append(
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [
                                        {
                                            "type": "output_text",
                                            "text": summary_text,
                                        }
                                    ],
                                }
                            )
                        continue
                    if item_type == "function_call":
                        normalized_call = dict(input_item)
                        namespace = normalized_call.pop("namespace", None)
                        tool_name = normalized_call.get("name") or "unknown_tool"
                        if namespace:
                            tool_name = f"{namespace}__{tool_name}"
                            normalized_call["name"] = tool_name
                        normalized_input.append(normalized_call)
                        continue
                    if item_type == "function_call_output":
                        # Preserve the real tool-result item. LiteLLM converts
                        # it to a Chat ``tool`` message paired with the retained
                        # function_call above; visual blocks are relocated to
                        # the immediately following user message afterward.
                        normalized_input.append(input_item)
                        continue
                    normalized_input.append(input_item)
                responses_request["input"] = normalized_input
                if "input" in kwargs:
                    kwargs["input"] = normalized_input
                elif len(args) >= 2:
                    mutable_args = list(args)
                    mutable_args[1] = normalized_input
                    args = tuple(mutable_args)
                expanded_tools = []
                for namespace in responses_request.get("tools") or []:
                    if not isinstance(namespace, dict):
                        continue
                    if (
                        namespace.get("type") != "namespace"
                        or namespace.get("name") != "mcp__web_eval"
                    ):
                        continue
                    prefix = namespace["name"]
                    for child in namespace.get("tools") or []:
                        if not isinstance(child, dict) or child.get("type") != "function":
                            continue
                        expanded = dict(child)
                        expanded["name"] = f"{prefix}__{child.get('name', '')}"
                        expanded_tools.append(expanded)
                responses_request["tools"] = expanded_tools
                if not responses_request.get("tool_choice"):
                    responses_request["tool_choice"] = "auto"
            translated = original_transform(*args, **kwargs)
            if not isinstance(translated, dict):
                return translated
            messages = translated.get("messages")
            if isinstance(messages, list):
                for message in messages:
                    if not isinstance(message, dict) or not isinstance(
                        message.get("content"), list
                    ):
                        continue
                    for part in message["content"]:
                        if isinstance(part, dict) and part.get("type") in {
                            "input_text",
                            "output_text",
                        }:
                            part["type"] = "text"
                if os.environ.get("WEB_META_EVAL_STABLE_PROMPT_CACHE") == "1":
                    _strip_cache_control(messages)
                    _remove_volatile_system_blocks(messages)
                    _remove_cache_anchor_messages(messages)
                    _ensure_rolling_cache_breakpoints(messages)
                _inject_native_video_blocks(messages)
                _normalize_mimo_reasoning_messages(messages)
                _limit_image_blocks(messages)
            _apply_provider_reasoning_controls(translated)
            audit_path = os.environ.get("WEB_META_EVAL_TRANSFORM_AUDIT", "").strip()
            if audit_path:
                try:
                    import hashlib
                    import time

                    counts = {
                        "video_url": 0,
                        "video_data_uri": 0,
                        "native_video_blocks": 0,
                        "image_url": 0,
                        "image_data_uri": 0,
                        "cache_control": 0,
                    }

                    def scan(value):
                        if isinstance(value, dict):
                            block_type = value.get("type")
                            media = value.get(block_type) if block_type in {
                                "video_url",
                                "image_url",
                            } else None
                            media_url = (
                                media.get("url")
                                if isinstance(media, dict)
                                else media
                            )
                            media_format = (
                                media.get("format")
                                if isinstance(media, dict)
                                else None
                            )
                            if block_type == "video_url" or (
                                block_type == "image_url"
                                and (
                                    isinstance(media_url, str)
                                    and media_url.startswith("data:video/")
                                    or isinstance(media_format, str)
                                    and media_format.startswith("video/")
                                )
                            ):
                                counts["native_video_blocks"] += 1
                            for key, child in value.items():
                                if key == "cache_control":
                                    counts["cache_control"] += 1
                                if key in {"video_url", "image_url"}:
                                    counts[key] += 1
                                    candidate = (
                                        child.get("url")
                                        if isinstance(child, dict)
                                        else child
                                    )
                                    if isinstance(candidate, str) and candidate.startswith("data:"):
                                        counts[f"{key.split('_')[0]}_data_uri"] += 1
                                scan(child)
                        elif isinstance(value, list):
                            for child in value:
                                scan(child)

                    scan(translated.get("messages") or [])
                    record = {
                        "timestamp": time.time(),
                        "model": translated.get("model"),
                        "message_count": len(translated.get("messages") or []),
                        "tool_count": len(translated.get("tools") or []),
                        "tool_names": [
                            tool.get("function", {}).get("name")
                            for tool in translated.get("tools") or []
                            if isinstance(tool, dict)
                        ],
                        "reasoning_effort": translated.get("reasoning_effort"),
                        "enable_thinking": translated.get("enable_thinking"),
                        "counts": counts,
                        "messages_sha256": hashlib.sha256(
                            json.dumps(
                                translated.get("messages") or [],
                                sort_keys=True,
                                default=str,
                            ).encode("utf-8")
                        ).hexdigest(),
                    }
                    with open(audit_path, "a", encoding="utf-8") as output:
                        output.write(json.dumps(record, ensure_ascii=False) + "\n")
                except Exception:
                    pass
            return translated

        transform_with_provider_fixes._web_meta_eval_responses_bridge_patch = True
        setattr(
            LiteLLMCompletionResponsesConfig,
            transform_name,
            staticmethod(transform_with_provider_fixes),
        )

    usage_name = "_transform_chat_completion_usage_to_responses_usage"
    original_usage = getattr(LiteLLMCompletionResponsesConfig, usage_name, None)
    if original_usage is None or getattr(
        original_usage, "_web_meta_eval_responses_usage_patch", False
    ):
        return

    def usage_with_cache_details(*args, **kwargs):
        translated = original_usage(*args, **kwargs)
        response_or_usage = (
            kwargs.get("chat_completion_response")
            if "chat_completion_response" in kwargs
            else (args[0] if args else None)
        )
        usage = getattr(response_or_usage, "usage", None) or response_or_usage
        cached_tokens = _cached_tokens_from_usage(usage)
        reasoning_tokens = None
        details = (
            usage.get("completion_tokens_details")
            if isinstance(usage, dict)
            else getattr(usage, "completion_tokens_details", None)
        )
        if isinstance(details, dict):
            reasoning_tokens = details.get("reasoning_tokens")
        elif details is not None:
            reasoning_tokens = getattr(details, "reasoning_tokens", None)

        def update_details(field, key, value):
            if not isinstance(value, int) or value <= 0:
                return
            current = getattr(translated, field, None)
            if current is None:
                try:
                    module = __import__(type(translated).__module__, fromlist=["*"])
                    class_name = (
                        "InputTokensDetails"
                        if field == "input_tokens_details"
                        else "OutputTokensDetails"
                    )
                    detail_type = getattr(module, class_name)
                    current = detail_type(**{key: value})
                    setattr(translated, field, current)
                    return
                except Exception:
                    try:
                        setattr(translated, field, {key: value})
                        return
                    except Exception:
                        return
            if isinstance(current, dict):
                current[key] = value
            else:
                try:
                    setattr(current, key, value)
                except Exception:
                    pass

        update_details("input_tokens_details", "cached_tokens", cached_tokens)
        update_details("output_tokens_details", "reasoning_tokens", reasoning_tokens)
        return translated

    usage_with_cache_details._web_meta_eval_responses_usage_patch = True
    setattr(
        LiteLLMCompletionResponsesConfig,
        usage_name,
        staticmethod(usage_with_cache_details),
    )


_patch_litellm_responses_chat_bridge()
