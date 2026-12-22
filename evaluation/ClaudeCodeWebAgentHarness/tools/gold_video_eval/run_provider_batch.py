#!/usr/bin/env python3
"""Evaluate prerecorded gold videos through existing remote provider routes."""

from __future__ import annotations

import argparse
import secrets
import base64
import concurrent.futures
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
import urllib3
from tqdm import tqdm

from common import (
    HARNESS_ROOT,
    FRAME_SEQUENCE_TRANSPORT,
    MODULE_DIR,
    TOOLS_DIR,
    append_jsonl,
    archive_existing,
    ensure_frame_sequence,
    extract_system_prompt,
    image_block,
    intended_conversation,
    is_successful_run,
    load_samples,
    native_video_manifest_entry,
    native_video_marker,
    read_json,
    resolve_dataset_root,
    resolve_output_root,
    resolve_stage3_samples,
    safe_name,
    sha256_text,
    strip_inline_binary,
    tool_result_status,
    write_json,
)

PROVIDERS = {
    "mimo25": {
        "base_url": "https://api.xiaomimimo.com/v1",
        "env": "MIMO_API_KEY",
        "model": "mimo-v2.5",
        "litellm_model": "openai/mimo-v2.5",
        "thinking_type": "enabled",
        "native_video": True,
        "native_video_strategy": "mimo",
        "stable_prompt_cache": True,
        "max_tokens": 65536,
    },
    "doubao_seed_2_1_pro": {
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "env": "ARK_API_KEY",
        "model": os.environ.get(
            "WEB_META_SEED_2_1_PRO_MODEL",
            "doubao-seed-2-1-pro-260628",
        ),
        "thinking_type": "enabled",
        "reasoning_effort": "high",
        "native_video": True,
        "native_video_strategy": "volcengine",
        "max_tokens": 65536,
    },
    "qwen37_plus": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "env": "DASHSCOPE_API_KEY",
        "model": "qwen3.7-plus",
        "native_video": True,
        "native_video_strategy": "dashscope",
        "max_tokens": 65536,
    },
    "bailian_kimi_k2_6": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "env": "DASHSCOPE_API_KEY",
        "model": "kimi-k2.6",
        "litellm_extra_body": {
            "enable_thinking": True,
            "preserve_thinking": True,
        },
        "native_video": True,
        "native_video_strategy": "bailian_kimi",
        "max_tokens": 65536,
    },
    "minimax_m3": {
        "base_url": "https://api.minimaxi.com/v1",
        "env": "MINIMAX_API_KEY",
        "model": "MiniMax-M3",
        "litellm_extra_body": {"reasoning_split": True},
        "native_video": True,
        "native_video_strategy": "minimax",
        "max_tokens": 65536,
    },
    "teamrouter_opus5": {
        "base_url": "https://api.teamorouter.com/v1",
        "litellm_base_url": "https://api.teamorouter.com",
        "env": "TEAMOROUTER_API_KEY",
        "model": "claude-opus-5",
        "litellm_model": "anthropic/claude-opus-5",
        "max_tokens": 65536,
    },
    "teamrouter_gemini36_flash": {
        "base_url": "https://api.teamorouter.com/v1",
        "litellm_base_url": "https://api.teamorouter.com/v1",
        "env": "TEAMOROUTER_API_KEY",
        "model": "gemini-3.6-flash",
        "litellm_model": "openai/gemini-3.6-flash",
        "native_video": True,
        "native_video_strategy": "gemini",
        "reasoning_effort": "high",
        "max_tokens": 65536,
    },
}


PROVIDER_SETTINGS = {
    "mimo25": {
        "run_name": "mimo-v2.5",
        "native_video": True,
        "native_video_strategy": "mimo",
    },
    "doubao_seed_2_1_pro": {
        "run_name": "seed-2.1-pro",
        "native_video": True,
        "native_video_strategy": "volcengine",
    },
    "qwen37_plus": {
        "run_name": "qwen-3.7-plus",
        "native_video": True,
        "native_video_strategy": "dashscope",
    },
    "bailian_kimi_k2_6": {
        "run_name": "kimi-k2.6",
        "native_video": True,
        "native_video_strategy": "bailian_kimi",
    },
    "minimax_m3": {
        "run_name": "minimax-m3",
        "native_video": True,
        "native_video_strategy": "minimax",
    },
    "teamrouter_opus5": {
        "run_name": "opus-5",
        "native_video": False,
        "native_video_strategy": "disabled",
    },
    "teamrouter_gemini36_flash": {
        "run_name": "gemini-3.6-flash",
        "native_video": True,
        "native_video_strategy": "gemini",
    },
}
MASTER_KEY = "sk-" + secrets.token_hex(32)
VISUAL_TRANSPORT_VALIDATION_VERSION = "token_accounting_retry_v1"
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=sorted(PROVIDER_SETTINGS))
    parser.add_argument("--dataset-root", type=Path)
    parser.add_argument("--samples-json", type=Path)
    parser.add_argument("--system-prompt", type=Path)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--sample-id", action="append")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--fallback-fps", type=float, default=16.0)
    parser.add_argument("--fallback-max-frames", type=int, default=96)
    parser.add_argument("--fallback-max-width", type=int, default=1280)
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--rerun-completed", action="store_true")
    return parser.parse_args()


def load_secrets(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_http(url: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {MASTER_KEY}"})
            with urllib.request.urlopen(request, timeout=3) as response:
                if response.status < 500:
                    return
        except Exception as exc:  # pragma: no cover - reported after timeout
            last_error = exc
        time.sleep(0.5)
    raise RuntimeError(f"LiteLLM proxy did not become ready: {last_error!r}")


def stop_process(process: subprocess.Popen[str] | None) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def provider_config(provider_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    provider = dict(PROVIDERS[provider_name])
    settings = dict(PROVIDER_SETTINGS[provider_name])
    return provider, settings


def write_litellm_config(path: Path, provider_name: str, provider: dict[str, Any]) -> None:
    model = provider.get("litellm_model") or f"openai/{provider['model']}"
    api_base = provider.get("litellm_base_url") or provider.get("base_url")
    params: dict[str, Any] = {
        "model": model,
        "api_key": f"os.environ/{provider['env']}",
    }
    if api_base:
        params["api_base"] = api_base
    if provider.get("litellm_extra_body"):
        params["extra_body"] = provider["litellm_extra_body"]
    write_json(
        path,
        {
            "model_list": [{"model_name": provider_name, "litellm_params": params}],
            "litellm_settings": {"drop_params": True, "set_verbose": False},
            "general_settings": {"master_key": MASTER_KEY},
        },
    )


def start_proxy(
    provider_name: str,
    provider: dict[str, Any],
    settings: dict[str, Any],
    state_dir: Path,
    native_manifest: Path,
) -> tuple[subprocess.Popen[str], int]:
    env = os.environ.copy()
    patch_dir = TOOLS_DIR / "litellm_dashscope_cache_patch"
    env["PYTHONPATH"] = str(patch_dir) + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
    env["WEB_META_EVAL_PROVIDER_MODEL"] = str(provider["model"])
    env["WEB_META_EVAL_ENABLE_REASONING_CAPTURE"] = "1"
    env["WEB_META_EVAL_ENABLE_CACHE_USAGE"] = "1"
    env["WEB_META_EVAL_NATIVE_VIDEO_UPLOAD"] = "1" if settings["native_video"] else "0"
    env["WEB_META_EVAL_NATIVE_VIDEO_STRATEGY"] = settings["native_video_strategy"]
    env["WEB_META_EVAL_NATIVE_VIDEO_MANIFEST"] = str(native_manifest)
    if settings["native_video"] and settings["native_video_strategy"] in {
        "dashscope",
        "bailian_kimi",
        "minimax",
        "gemini",
    }:
        env["LITELLM_USE_CHAT_COMPLETIONS_URL_FOR_ANTHROPIC_MESSAGES"] = "True"
        env["WEB_META_EVAL_FORCE_CHAT_COMPLETIONS"] = "1"
        env["LITELLM_ROUTE_ALL_CHAT_COMPLETIONS_TO_RESPONSES"] = "false"
    if provider.get("stable_prompt_cache"):
        env["WEB_META_EVAL_ENABLE_DASHSCOPE_PROMPT_CACHE"] = "1"
    if provider.get("thinking_type"):
        env["WEB_META_EVAL_THINKING_TYPE"] = str(provider["thinking_type"])
    if provider.get("reasoning_effort"):
        env["WEB_META_EVAL_REASONING_EFFORT"] = str(provider["reasoning_effort"])
    if provider.get("reasoning_summary"):
        env["WEB_META_EVAL_REASONING_SUMMARY"] = str(provider["reasoning_summary"])
    env.pop("DEBUG", None)
    env.pop("LITELLM_DEBUG", None)
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"

    config_path = state_dir / "litellm_config.json"
    log_path = state_dir / "litellm.log"
    write_litellm_config(config_path, provider_name, provider)
    state_dir.mkdir(parents=True, exist_ok=True)
    binary = env.get("WEB_META_EVAL_LITELLM_BIN")
    if not binary:
        bundled = Path("/opt/web-meta-eval/venv/bin/litellm")
        binary = str(bundled) if bundled.is_file() else "litellm"
    port = find_free_port()
    log_handle = log_path.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [
            binary,
            "--config",
            str(config_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--telemetry",
            "False",
        ],
        cwd=HARNESS_ROOT,
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    process._gold_video_log_handle = log_handle  # type: ignore[attr-defined]
    try:
        wait_http(f"http://127.0.0.1:{port}/health/liveliness", timeout=60.0)
    except Exception:
        stop_process(process)
        log_handle.close()
        raise
    return process, port


def post_json(url: str, payload: dict[str, Any], timeout: int) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {MASTER_KEY}",
            "x-api-key": MASTER_KEY,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {body[:4000]}") from exc


def build_openai_native_video_payload(
    provider_name: str,
    sample: dict[str, Any],
    system_prompt: str,
    *,
    max_tokens: int,
) -> dict[str, Any]:
    tool_id = "toolu_" + sha256_text(sample["sample_id"])[:20]
    video_data = base64.b64encode(sample["video_path"].read_bytes()).decode("ascii")
    payload = {
        "model": PROVIDERS[provider_name]["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": sample["checklist"]},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": tool_id,
                        "type": "function",
                        "function": {
                            "name": "web_eval_record",
                            "arguments": json.dumps(
                                sample["recording_arguments"],
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": tool_id,
                "content": tool_result_status(sample, native=True),
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "The preceding web_eval_record tool result includes this recorded browser "
                            "video. Treat it as the visual output returned by that tool call."
                        ),
                    },
                    {
                        "type": "video_url",
                        "video_url": {"url": "data:video/mp4;base64," + video_data},
                        "media_resolution": "default",
                    },
                ],
            },
        ],
        "max_tokens": max_tokens,
        "stream": False,
    }
    if provider_name == "doubao_seed_2_1_pro":
        payload["thinking"] = {"type": "enabled"}
    if provider_name == "minimax_m3":
        video_block = payload["messages"][-1]["content"][-1]
        video_block.pop("media_resolution", None)
        payload["max_completion_tokens"] = payload.pop("max_tokens")
        payload["thinking"] = {"type": "adaptive"}
        payload["reasoning_split"] = True
    if reasoning_effort := PROVIDERS[provider_name].get("reasoning_effort"):
        payload["reasoning_effort"] = reasoning_effort
    return payload


def fallback_visual_input_tokens(response: dict[str, Any]) -> int:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return 0
    total = 0
    for key in (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    ):
        value = usage.get(key)
        if isinstance(value, (int, float)):
            total += int(value)
    return total


def fallback_visual_transport_is_suspect(
    response: dict[str, Any],
    frame_count: int,
) -> tuple[bool, int, int]:
    effective_tokens = fallback_visual_input_tokens(response)
    minimum_tokens = max(500, frame_count * 100)
    return effective_tokens < minimum_tokens, effective_tokens, minimum_tokens


def post_openai_native_video_direct(
    provider_name: str,
    sample: dict[str, Any],
    system_prompt: str,
    *,
    max_tokens: int,
    timeout: int,
) -> dict[str, Any]:
    provider = PROVIDERS[provider_name]
    ca_env = {
        "mimo25": "MIMO_CA_BUNDLE",
        "doubao_seed_2_1_pro": "ARK_CA_BUNDLE",
        "teamrouter_gemini36_flash": "TEAMOROUTER_CA_BUNDLE",
    }.get(provider_name)
    default_ca: str | bool = (
        "/etc/ssl/certs/ca-certificates.crt"
        if Path("/etc/ssl/certs/ca-certificates.crt").exists()
        else True
    )
    response = requests.post(
        provider["base_url"].rstrip("/") + "/chat/completions",
        headers={
            "Authorization": f"Bearer {os.environ[provider['env']]}",
            "Content-Type": "application/json",
        },
        json=build_openai_native_video_payload(
            provider_name,
            sample,
            system_prompt,
            max_tokens=max_tokens,
        ),
        timeout=timeout,
        verify=os.environ.get(ca_env, default_ca) if ca_env else default_ca,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:4000]}")
    return response.json()


def parse_openai_native_video_response(
    response: dict[str, Any],
) -> tuple[str, str, str | None]:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return "", "", None
    choice = choices[0]
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    final_text = message.get("content") if isinstance(message.get("content"), str) else ""
    reasoning = message.get("reasoning_content")
    if not isinstance(reasoning, str):
        reasoning = ""
    stop_reason = choice.get("finish_reason")
    return final_text.strip(), reasoning.strip(), str(stop_reason) if stop_reason is not None else None


def build_payload(
    provider_name: str,
    sample: dict[str, Any],
    system_prompt: str,
    settings: dict[str, Any],
    *,
    max_tokens: int,
    fallback_frames: list[Path] | None,
    fallback_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    tool_id = "toolu_" + sha256_text(sample["sample_id"])[:20]
    system = [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}]
    checklist = {
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": sample["checklist"],
                "cache_control": {"type": "ephemeral"},
            }
        ],
    }
    assistant_call = {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": tool_id,
                "name": "web_eval_record",
                "input": sample["recording_arguments"],
            }
        ],
    }
    status_text = tool_result_status(sample, native=settings["native_video"])
    separate_video_marker = None
    if settings["native_video"]:
        entry = native_video_manifest_entry(sample)
        if settings["native_video_strategy"] in {"mimo", "bailian_kimi"}:
            result_content: str | list[dict[str, Any]] = status_text
            separate_video_marker = native_video_marker(entry)
        else:
            result_content = status_text + "\n" + native_video_marker(entry)
    else:
        if not fallback_frames or fallback_metadata is None:
            raise RuntimeError("Independent frames are required for a non-native-video provider")
        result_content = status_text + "\n" + json.dumps(
            {
                "fallback_transport": FRAME_SEQUENCE_TRANSPORT,
                "frame_count": len(fallback_frames),
                "requested_fps": fallback_metadata["requested_fps"],
                "effective_fps": fallback_metadata["effective_fps"],
                "max_width": fallback_metadata["max_width"],
            },
            ensure_ascii=False,
        )
    tool_result = {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": tool_id,
                "content": result_content,
            }
        ],
    }
    if not settings["native_video"]:
        tool_result["content"].extend(image_block(frame) for frame in fallback_frames)
    elif separate_video_marker:
        tool_result["content"].append(
            {
                "type": "text",
                "text": (
                    "The preceding web_eval_record tool result includes this recorded browser video. "
                    "Treat it as the visual output returned by that tool call.\n"
                    + separate_video_marker
                ),
            }
        )
    return {
        "model": provider_name,
        "system": system,
        "messages": [checklist, assistant_call, tool_result],
        "max_tokens": max_tokens,
        "stream": False,
    }


def parse_response(response: dict[str, Any]) -> tuple[str, str]:
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    content = response.get("content")
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text" and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
            if block_type in {"thinking", "reasoning"}:
                value = block.get("thinking") or block.get("text") or block.get("reasoning")
                if isinstance(value, str):
                    reasoning_parts.append(value)
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = response.get(key)
        if isinstance(value, str):
            reasoning_parts.append(value)
    return "\n".join(text_parts).strip(), "\n".join(reasoning_parts).strip()


def run_one(
    sample: dict[str, Any],
    *,
    args: argparse.Namespace,
    provider_name: str,
    settings: dict[str, Any],
    proxy_port: int,
    model_root: Path,
    attempts_root: Path,
    frames_root: Path,
    system_prompt: str,
) -> dict[str, Any]:
    sample_id = sample["sample_id"]
    sample_dir = model_root / safe_name(sample_id)
    started_at = datetime.now().astimezone().isoformat()
    completed = is_successful_run(sample_dir)
    if completed:
        try:
            previous_config = read_json(sample_dir / "run_config.json")
            completed = (
                previous_config.get("native_video_upload")
                == settings["native_video"]
            )
            if completed and not settings["native_video"]:
                completed = (
                    previous_config.get("fallback_transport")
                    == FRAME_SEQUENCE_TRANSPORT
                )
            if completed and provider_name == "teamrouter_opus5":
                completed = (
                    previous_config.get("visual_transport_validation")
                    == VISUAL_TRANSPORT_VALIDATION_VERSION
                )
        except (OSError, json.JSONDecodeError):
            completed = False
    if args.resume and not args.rerun_completed and completed:
        return {"sample_id": sample_id, "status": "skipped_completed"}
    archived = archive_existing(sample_dir, attempts_root)
    sample_dir.mkdir(parents=True, exist_ok=True)
    fallback_frames: list[Path] | None = None
    fallback_metadata: dict[str, Any] | None = None
    started = time.monotonic()
    try:
        if not settings["native_video"]:
            fallback_frames, fallback_metadata = ensure_frame_sequence(
                sample["video_path"],
                frames_root / f"{safe_name(sample_id)}_{args.fallback_fps:g}fps_frames",
                args.fallback_fps,
                max_frames=args.fallback_max_frames,
                max_width=args.fallback_max_width,
            )
        conversation = intended_conversation(
            sample,
            system_prompt,
            native_video_upload=settings["native_video"],
            fallback_frames=fallback_frames,
            fallback_metadata=fallback_metadata,
        )
        write_json(sample_dir / "model_visible_conversation.json", conversation)
        write_json(
            sample_dir / "run_config.json",
            {
                "sample_id": sample_id,
                "provider": provider_name,
                "model": PROVIDERS[provider_name]["model"],
                "started_at": started_at,
                "system_prompt_sha256": sha256_text(system_prompt),
                "checklist_sha256": sha256_text(sample["checklist"]),
                "video_path": str(sample["video_path"]),
                "video_sha256": sample["video_sha256"],
                "recording_arguments": sample["recording_arguments"],
                "native_video_upload": settings["native_video"],
                "native_video_strategy": settings["native_video_strategy"],
                "fallback_transport": FRAME_SEQUENCE_TRANSPORT if fallback_frames else None,
                "fallback_frame_directory": str(fallback_frames[0].parent) if fallback_frames else None,
                "fallback_frame_count": len(fallback_frames) if fallback_frames else None,
                "fallback_metadata": fallback_metadata,
                "visual_transport_validation": (
                    VISUAL_TRANSPORT_VALIDATION_VERSION
                    if provider_name == "teamrouter_opus5"
                    else None
                ),
                "archived_attempt": str(archived) if archived else None,
            },
        )
        max_tokens = args.max_tokens or int(PROVIDERS[provider_name].get("max_tokens", 8192))
        transport_attempts: list[dict[str, Any]] = []
        if provider_name in {
            "mimo25",
            "doubao_seed_2_1_pro",
            "minimax_m3",
            "teamrouter_gemini36_flash",
        }:
            response = post_openai_native_video_direct(
                provider_name,
                sample,
                system_prompt,
                max_tokens=max_tokens,
                timeout=args.timeout,
            )
            final_text, reasoning, stop_reason = parse_openai_native_video_response(response)
        else:
            payload = build_payload(
                provider_name,
                sample,
                system_prompt,
                settings,
                max_tokens=max_tokens,
                fallback_frames=fallback_frames,
                fallback_metadata=fallback_metadata,
            )
            for transport_attempt in range(1, 5):
                response = post_json(
                    f"http://127.0.0.1:{proxy_port}/v1/messages",
                    payload,
                    args.timeout,
                )
                final_text, reasoning = parse_response(response)
                stop_reason = response.get("stop_reason")
                suspect = False
                effective_tokens = None
                minimum_tokens = None
                if provider_name == "teamrouter_opus5" and fallback_frames:
                    suspect, effective_tokens, minimum_tokens = (
                        fallback_visual_transport_is_suspect(
                            response,
                            len(fallback_frames),
                        )
                    )
                transport_attempts.append(
                    {
                        "attempt": transport_attempt,
                        "suspect": suspect,
                        "effective_input_tokens": effective_tokens,
                        "minimum_input_tokens": minimum_tokens,
                        "usage": response.get("usage"),
                    }
                )
                if not suspect:
                    break
            if transport_attempts:
                write_json(sample_dir / "visual_transport_attempts.json", transport_attempts)
            if transport_attempts[-1]["suspect"]:
                raise RuntimeError(
                    "Visual transport remained incomplete after 4 attempts: "
                    f"{transport_attempts[-1]}"
                )
        write_json(sample_dir / "provider_response.json", strip_inline_binary(response))
        (sample_dir / "final.txt").write_text(final_text, encoding="utf-8")
        if reasoning:
            (sample_dir / "reasoning.txt").write_text(reasoning, encoding="utf-8")
        trace = [
            {"type": "system", "content": system_prompt},
            {"type": "user", "content": sample["checklist"]},
            {"type": "assistant.tool_call", "name": "web_eval_record", "arguments": sample["recording_arguments"]},
            {"type": "tool.result", "name": "web_eval_record", "content": conversation[-1]["content"]},
        ]
        if reasoning:
            trace.append({"type": "assistant.reasoning", "content": reasoning})
        trace.append({"type": "assistant.final", "content": final_text})
        append_jsonl(sample_dir / "trace.jsonl", trace)
        status = "completed" if final_text else "no_final_output"
        result = {
            "sample_id": sample_id,
            "status": status,
            "provider": provider_name,
            "model": PROVIDERS[provider_name]["model"],
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 3),
            "usage": response.get("usage"),
            "stop_reason": stop_reason,
            "final_output_present": bool(final_text),
            "reasoning_present": bool(reasoning),
        }
        write_json(sample_dir / "result.json", result)
        return result
    except Exception as exc:
        result = {
            "sample_id": sample_id,
            "status": "failed",
            "provider": provider_name,
            "model": PROVIDERS[provider_name]["model"],
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 3),
            "error": repr(exc),
        }
        write_json(sample_dir / "result.json", result)
        (sample_dir / "error.txt").write_text(repr(exc), encoding="utf-8")
        return result


def write_summary(path: Path, results: list[dict[str, Any]], selected: int) -> None:
    counts = Counter(result.get("status", "unknown") for result in results)
    write_json(
        path,
        {
            "updated_at": datetime.now().astimezone().isoformat(),
            "selected": selected,
            "processed": len(results),
            "status_counts": dict(sorted(counts.items())),
            "items": sorted(results, key=lambda value: value.get("sample_id", "")),
        },
    )


def main() -> int:
    args = parse_args()
    if args.concurrency < 1:
        raise SystemExit("--concurrency must be at least 1")
    load_secrets(HARNESS_ROOT / ".secrets" / "model_api.env")
    provider, settings = provider_config(args.provider)
    if not os.environ.get(provider["env"]):
        raise SystemExit(f"Missing {provider['env']}")
    dataset_root = resolve_dataset_root(args.dataset_root)
    samples_json = resolve_stage3_samples(args.samples_json)
    samples = load_samples(dataset_root, samples_json, args.sample_id)
    if args.limit is not None:
        samples = samples[: max(0, args.limit)]
    system_prompt = extract_system_prompt(args.system_prompt or (TOOLS_DIR / "GOLD_VIDEO_MULTIMODAL_EVAL_PROMPT.md"))
    output_root = resolve_output_root(args.output_root)
    model_root = output_root / settings["run_name"]
    attempts_root = output_root / "attempts" / settings["run_name"]
    state_root = output_root / ".state" / settings["run_name"]
    frames_root = output_root / ".state" / "frame_sequences"
    for path in (model_root, attempts_root, state_root, frames_root):
        path.mkdir(parents=True, exist_ok=True)

    native_manifest = state_root / "native_video_manifest.jsonl"
    native_manifest.write_text(
        "".join(
            json.dumps(native_video_manifest_entry(sample), ensure_ascii=False) + "\n"
            for sample in samples
        ),
        encoding="utf-8",
    )
    process: subprocess.Popen[str] | None = None
    results: list[dict[str, Any]] = []
    summary_path = model_root / "batch_summary.json"
    lock = threading.Lock()
    try:
        proxy_port = 0
        if args.provider not in {
            "mimo25",
            "doubao_seed_2_1_pro",
            "teamrouter_gemini36_flash",
        }:
            process, proxy_port = start_proxy(args.provider, provider, settings, state_root, native_manifest)
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            futures = {
                executor.submit(
                    run_one,
                    sample,
                    args=args,
                    provider_name=args.provider,
                    settings=settings,
                    proxy_port=proxy_port,
                    model_root=model_root,
                    attempts_root=attempts_root,
                    frames_root=frames_root,
                    system_prompt=system_prompt,
                ): sample["sample_id"]
                for sample in samples
            }
            with tqdm(total=len(futures), desc=settings["run_name"], unit="sample") as progress:
                for future in concurrent.futures.as_completed(futures):
                    result = future.result()
                    with lock:
                        results.append(result)
                        write_summary(summary_path, results, len(samples))
                    progress.set_postfix_str(result.get("status", "unknown"))
                    progress.update(1)
    finally:
        stop_process(process)
        if process is not None:
            handle = getattr(process, "_gold_video_log_handle", None)
            if handle:
                handle.close()
    write_summary(summary_path, results, len(samples))
    return 1 if any(result.get("status") == "failed" for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
