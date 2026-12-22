#!/usr/bin/env python3
"""Run an isolated 16 FPS independent-frame gold-video ablation.

This runner intentionally does not use or modify the native-video transport in
run_provider_batch.py. It extracts every requested timestamp as an independent
JPEG image, attaches the images in chronological order, and stores results under
a transport-specific run name.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import math
import os
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from tqdm import tqdm

from common import (
    FRAME_SEQUENCE_TRANSPORT,
    HARNESS_ROOT,
    TOOLS_DIR,
    append_jsonl,
    archive_existing,
    ensure_frame_sequence,
    extract_system_prompt,
    intended_conversation,
    is_successful_run,
    load_samples,
    read_json,
    resolve_dataset_root,
    resolve_output_root,
    resolve_stage3_samples,
    safe_name,
    sha256_text,
    strip_inline_binary,
    write_json,
)
from run_provider_batch import (
    PROVIDERS,
    load_secrets,
    parse_openai_native_video_response,
)


SUPPORTED_PROVIDERS = {
    "mimo25": "mimo-v2.5-independent-frames-16fps",
    "minimax_m3": "minimax-m3-independent-frames-16fps",
    "openrouter_gemini36_flash": "gemini-3.6-flash-independent-frames-16fps",
}
TRANSPORT_VERSION = "independent_frames_exact_fps_v1"
_OPENROUTER_REQUEST_GATE = threading.Lock()
_OPENROUTER_NEXT_REQUEST_AT = 0.0


def wait_for_provider_request_slot(provider_name: str) -> None:
    """Stagger large OpenRouter image requests without reducing worker concurrency."""
    if provider_name != "openrouter_gemini36_flash":
        return
    interval = float(os.environ.get("OPENROUTER_GEMINI_START_INTERVAL_SECONDS", "10"))
    if interval <= 0:
        return
    global _OPENROUTER_NEXT_REQUEST_AT
    with _OPENROUTER_REQUEST_GATE:
        delay = max(0.0, _OPENROUTER_NEXT_REQUEST_AT - time.monotonic())
        if delay:
            time.sleep(delay)
        _OPENROUTER_NEXT_REQUEST_AT = time.monotonic() + interval


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=sorted(SUPPORTED_PROVIDERS))
    parser.add_argument("--dataset-root", type=Path)
    parser.add_argument("--samples-json", type=Path)
    parser.add_argument("--system-prompt", type=Path)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--sample-id", action="append")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--fps", type=float, default=16.0)
    parser.add_argument(
        "--max-frames",
        type=int,
        default=4096,
        help="Safety ceiling only; the run fails rather than silently lowering FPS.",
    )
    parser.add_argument(
        "--max-width",
        type=int,
        default=854,
        help="854px gives approximately 854x480 for the 16:9 browser recordings.",
    )
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--rerun-completed", action="store_true")
    return parser.parse_args()


def frame_data_url(path: Path) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def build_payload(
    provider_name: str,
    sample: dict[str, Any],
    system_prompt: str,
    frames: list[Path],
    metadata: dict[str, Any],
    *,
    max_tokens: int,
    segment_index: int = 1,
    segment_count: int = 1,
    frame_offset: int = 0,
) -> dict[str, Any]:
    tool_id = "toolu_" + sha256_text(sample["sample_id"])[:20]
    tool_status = json.dumps(
        {
            "status": "recording completed",
            "duration": sample["recording_arguments"]["duration"],
            "fps": metadata["effective_fps"],
            "native_video_upload": False,
            "fallback_transport": FRAME_SEQUENCE_TRANSPORT,
            "attachment_mode": "one_image_block_per_frame",
            "frame_count": len(frames),
            "segment_index": segment_index,
            "segment_count": segment_count,
            "frame_offset": frame_offset,
            "requested_fps": metadata["requested_fps"],
            "effective_fps": metadata["effective_fps"],
            "max_width": metadata["max_width"],
            "video": "independent JPEG frames attached in chronological order",
        },
        ensure_ascii=False,
    )
    visual_content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "The preceding web_eval_record result is represented by the following "
                f"{len(frames)} independent frames from segment {segment_index}/{segment_count}, "
                f"sampled at {metadata['effective_fps']:g} FPS in chronological order. "
                "Inspect the visible behavior in this segment carefully and report concrete requirement "
                "violations supported by these frames."
            ),
        }
    ]
    visual_content.extend(
        {
            "type": "image_url",
            "image_url": {"url": frame_data_url(frame)},
        }
        for frame in frames
    )
    payload: dict[str, Any] = {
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
                "content": tool_status,
            },
            {"role": "user", "content": visual_content},
        ],
        "max_tokens": max_tokens,
        "stream": False,
    }
    if provider_name == "minimax_m3":
        payload["max_completion_tokens"] = payload.pop("max_tokens")
        payload["thinking"] = {"type": "adaptive"}
        payload["reasoning_split"] = True
    if provider_name == "openrouter_gemini36_flash":
        payload["reasoning"] = {"effort": PROVIDERS[provider_name]["reasoning_effort"]}
    elif reasoning_effort := PROVIDERS[provider_name].get("reasoning_effort"):
        payload["reasoning_effort"] = reasoning_effort
    return payload


def build_minimax_synthesis_payload(
    sample: dict[str, Any],
    system_prompt: str,
    segment_reports: list[dict[str, Any]],
    *,
    max_tokens: int,
) -> dict[str, Any]:
    reports = "\n\n".join(
        f"## Chronological segment {item['segment_index']}/{len(segment_reports)} "
        f"(frames {item['first_frame']}–{item['last_frame']})\n{item['final']}"
        for item in segment_reports
    )
    return {
        "model": PROVIDERS["minimax_m3"]["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": sample["checklist"]},
            {
                "role": "user",
                "content": (
                    "The recording was split into consecutive segments only because the API accepts at "
                    "most 200 independent images per request. Every 16 FPS frame was inspected, with no "
                    "temporal gap. Synthesize the segment observations below into one final black-box QA "
                    "report. Report only violations supported by the observations and do not discuss the "
                    "transport split.\n\n" + reports
                ),
            },
        ],
        "max_completion_tokens": max_tokens,
        "thinking": {"type": "adaptive"},
        "reasoning_split": True,
        "stream": False,
    }


def aggregate_usage(responses: list[dict[str, Any]]) -> dict[str, Any]:
    totals: dict[str, int] = {}
    for response in responses:
        usage = response.get("usage")
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, (int, float)):
                totals[key] = totals.get(key, 0) + int(value)
    return totals


def evaluate_frame_sequence(
    provider_name: str,
    sample: dict[str, Any],
    system_prompt: str,
    frames: list[Path],
    metadata: dict[str, Any],
    *,
    max_tokens: int,
    timeout: int,
) -> tuple[dict[str, Any], str, str, str | None, list[dict[str, Any]]]:
    if provider_name == "minimax_m3" and len(frames) > 200:
        raise RuntimeError(f"MiniMax accepts at most 200 images, got {len(frames)}")
    chunks = [frames]
    responses: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    reasoning_parts: list[str] = []
    stop_reason: str | None = None

    for index, chunk in enumerate(chunks, start=1):
        offset = 0
        response = post_payload(
            provider_name,
            build_payload(
                provider_name,
                sample,
                system_prompt,
                chunk,
                metadata,
                max_tokens=max_tokens,
                segment_index=index,
                segment_count=len(chunks),
                frame_offset=offset,
            ),
            timeout=timeout,
        )
        responses.append(response)
        final, reasoning, stop_reason = parse_openai_native_video_response(response)
        if not final:
            raise RuntimeError(f"Segment {index}/{len(chunks)} returned no final output")
        reports.append(
            {
                "segment_index": index,
                "first_frame": offset + 1,
                "last_frame": offset + len(chunk),
                "frame_count": len(chunk),
                "final": final,
                "reasoning": reasoning,
                "usage": response.get("usage"),
            }
        )
        if reasoning:
            reasoning_parts.append(f"[segment {index}/{len(chunks)}]\n{reasoning}")

    if len(chunks) == 1:
        final_text = reports[0]["final"]
    else:
        synthesis = post_payload(
            provider_name,
            build_minimax_synthesis_payload(
                sample,
                system_prompt,
                reports,
                max_tokens=max_tokens,
            ),
            timeout=timeout,
        )
        responses.append(synthesis)
        final_text, synthesis_reasoning, stop_reason = parse_openai_native_video_response(synthesis)
        if not final_text:
            raise RuntimeError("MiniMax segment synthesis returned no final output")
        if synthesis_reasoning:
            reasoning_parts.append("[segment synthesis]\n" + synthesis_reasoning)

    response_record = {
        "transport": TRANSPORT_VERSION,
        "segment_count": len(chunks),
        "segment_responses": responses[:-1] if len(chunks) > 1 else responses,
        "synthesis_response": responses[-1] if len(chunks) > 1 else None,
        "usage": aggregate_usage(responses),
    }
    return response_record, final_text, "\n\n".join(reasoning_parts), stop_reason, reports


def post_payload(
    provider_name: str,
    payload: dict[str, Any],
    *,
    timeout: int,
) -> dict[str, Any]:
    provider = PROVIDERS[provider_name]
    ca_env = {
        "mimo25": "MIMO_CA_BUNDLE",
        "openrouter_gemini36_flash": "OPENROUTER_CA_BUNDLE",
    }.get(provider_name)
    default_ca: str | bool = (
        "/etc/ssl/certs/ca-certificates.crt"
        if Path("/etc/ssl/certs/ca-certificates.crt").exists()
        else True
    )
    last_error: Exception | None = None
    for attempt in range(1, 5):
        try:
            wait_for_provider_request_slot(provider_name)
            request_timeout: int | tuple[int, int] = timeout
            if provider_name == "openrouter_gemini36_flash":
                request_timeout = (60, min(timeout, 600))
            response = requests.post(
                provider["base_url"].rstrip("/") + "/chat/completions",
                headers={
                    "Authorization": f"Bearer {os.environ[provider['env']]}",
                    "Content-Type": "application/json",
                    **(
                        {"Connection": "close"}
                        if provider_name == "openrouter_gemini36_flash"
                        else {}
                    ),
                },
                json=payload,
                timeout=request_timeout,
                verify=os.environ.get(ca_env, default_ca) if ca_env else default_ca,
            )
            if response.status_code < 400:
                return response.json()
            error = RuntimeError(f"HTTP {response.status_code}: {response.text[:4000]}")
            if response.status_code not in {408, 409, 429, 500, 502, 503, 504}:
                raise error
            last_error = error
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc
        if attempt < 4:
            time.sleep(min(30, 2 ** attempt))
    raise RuntimeError(f"Provider request failed after 4 attempts: {last_error!r}")


def usage_input_tokens(response: dict[str, Any]) -> int | None:
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None
    for key in ("prompt_tokens", "input_tokens"):
        value = usage.get(key)
        if isinstance(value, (int, float)):
            return int(value)
    return None


def completed_with_matching_transport(
    sample_dir: Path,
    *,
    provider_name: str,
    fps: float,
    max_width: int,
) -> bool:
    if not is_successful_run(sample_dir):
        return False
    try:
        config = read_json(sample_dir / "run_config.json")
    except (OSError, json.JSONDecodeError):
        return False
    effective_fps = float(config.get("effective_fps"))
    fps_matches = (
        0 < effective_fps <= float(fps)
        if provider_name == "minimax_m3"
        else effective_fps == float(fps)
    )
    return (
        config.get("provider") == provider_name
        and config.get("visual_transport_version") == TRANSPORT_VERSION
        and float(config.get("requested_fps")) == float(fps)
        and fps_matches
        and int(config.get("max_width")) == int(max_width)
        and int(config.get("frame_count", 0)) > 0
        and (
            provider_name != "minimax_m3"
            or int(config.get("frame_count", 0)) <= 200
            or config.get("sampling_policy") is None
        )
    )


def run_one(
    sample: dict[str, Any],
    *,
    args: argparse.Namespace,
    provider_name: str,
    model_root: Path,
    attempts_root: Path,
    frames_root: Path,
    system_prompt: str,
) -> dict[str, Any]:
    sample_id = sample["sample_id"]
    sample_dir = model_root / safe_name(sample_id)
    started_at = datetime.now().astimezone().isoformat()
    if (
        args.resume
        and not args.rerun_completed
        and completed_with_matching_transport(
            sample_dir,
            provider_name=provider_name,
            fps=args.fps,
            max_width=args.max_width,
        )
    ):
        return {"sample_id": sample_id, "status": "skipped_completed"}

    archived = archive_existing(sample_dir, attempts_root)
    sample_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        duration = float(sample["recording_arguments"]["duration"])
        required_frames = math.ceil(duration * args.fps)
        extraction_max_frames = min(args.max_frames, 200) if provider_name == "minimax_m3" else args.max_frames
        if required_frames > extraction_max_frames and provider_name != "minimax_m3":
            raise RuntimeError(
                f"Exact {args.fps:g} FPS requires about {required_frames} frames for "
                f"{duration:g}s, exceeding --max-frames={extraction_max_frames}; refusing to lower FPS"
            )
        frame_dir = frames_root / f"{safe_name(sample_id)}_{args.fps:g}fps_{args.max_width}w"
        frames, metadata = ensure_frame_sequence(
            sample["video_path"],
            frame_dir,
            args.fps,
            max_frames=extraction_max_frames,
            max_width=args.max_width,
        )
        effective_fps = float(metadata["effective_fps"])
        if provider_name != "minimax_m3" and not math.isclose(
            effective_fps, args.fps, rel_tol=0.0, abs_tol=1e-6
        ):
            raise RuntimeError(
                f"Requested {args.fps:g} FPS but extraction produced {effective_fps:g} FPS"
            )

        conversation = intended_conversation(
            sample,
            system_prompt,
            native_video_upload=False,
            fallback_frames=frames,
            fallback_metadata=metadata,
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
                "native_video_upload": False,
                "visual_transport": FRAME_SEQUENCE_TRANSPORT,
                "visual_transport_version": TRANSPORT_VERSION,
                "attachment_mode": "one_image_block_per_frame",
                "requested_fps": metadata["requested_fps"],
                "effective_fps": metadata["effective_fps"],
                "frame_count": len(frames),
                "provider_image_limit": 200 if provider_name == "minimax_m3" else None,
                "uniformly_capped": provider_name == "minimax_m3" and required_frames > 200,
                "sampling_policy": (
                    "uniform_full_duration_max_200_frames"
                    if provider_name == "minimax_m3"
                    else "exact_requested_fps"
                ),
                "max_width": metadata["max_width"],
                "frame_directory": str(frames[0].parent),
                "archived_attempt": str(archived) if archived else None,
            },
        )

        max_tokens = args.max_tokens or int(PROVIDERS[provider_name].get("max_tokens", 65536))
        response, final_text, reasoning, stop_reason, segment_reports = evaluate_frame_sequence(
            provider_name,
            sample,
            system_prompt,
            frames,
            metadata,
            max_tokens=max_tokens,
            timeout=args.timeout,
        )
        write_json(sample_dir / "provider_response.json", strip_inline_binary(response))
        write_json(sample_dir / "segment_reports.json", segment_reports)
        (sample_dir / "final.txt").write_text(final_text, encoding="utf-8")
        if reasoning:
            (sample_dir / "reasoning.txt").write_text(reasoning, encoding="utf-8")
        trace = [
            {"type": "system", "content": system_prompt},
            {"type": "user", "content": sample["checklist"]},
            {
                "type": "assistant.tool_call",
                "name": "web_eval_record",
                "arguments": sample["recording_arguments"],
            },
            {
                "type": "tool.result",
                "name": "web_eval_record",
                "content": conversation[-1]["content"],
            },
        ]
        if reasoning:
            trace.append({"type": "assistant.reasoning", "content": reasoning})
        trace.append({"type": "assistant.final", "content": final_text})
        append_jsonl(sample_dir / "trace.jsonl", trace)
        result = {
            "sample_id": sample_id,
            "status": "completed" if final_text else "no_final_output",
            "provider": provider_name,
            "model": PROVIDERS[provider_name]["model"],
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 3),
            "usage": response.get("usage"),
            "input_tokens": usage_input_tokens(response),
            "stop_reason": stop_reason,
            "frame_count": len(frames),
            "segment_count": len(segment_reports),
            "effective_fps": effective_fps,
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
            "items": sorted(results, key=lambda item: item.get("sample_id", "")),
        },
    )


def main() -> int:
    args = parse_args()
    if args.concurrency < 1:
        raise SystemExit("--concurrency must be at least 1")
    if args.fps <= 0:
        raise SystemExit("--fps must be positive")
    load_secrets(HARNESS_ROOT / ".secrets" / "model_api.env")
    provider = PROVIDERS[args.provider]
    if not os.environ.get(provider["env"]):
        raise SystemExit(f"Missing {provider['env']}")

    samples = load_samples(
        resolve_dataset_root(args.dataset_root),
        resolve_stage3_samples(args.samples_json),
        args.sample_id,
    )
    if args.limit is not None:
        samples = samples[: max(0, args.limit)]
    system_prompt = extract_system_prompt(
        args.system_prompt or (TOOLS_DIR / "GOLD_VIDEO_MULTIMODAL_EVAL_PROMPT.md")
    )
    output_root = resolve_output_root(args.output_root)
    run_name = SUPPORTED_PROVIDERS[args.provider].replace("16fps", f"{args.fps:g}fps")
    model_root = output_root / run_name
    attempts_root = output_root / "attempts" / run_name
    frames_root = output_root / ".state" / f"frame_sequences_{args.fps:g}fps_{args.max_width}w"
    for path in (model_root, attempts_root, frames_root):
        path.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, Any]] = []
    summary_path = model_root / "batch_summary.json"
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        futures = {
            executor.submit(
                run_one,
                sample,
                args=args,
                provider_name=args.provider,
                model_root=model_root,
                attempts_root=attempts_root,
                frames_root=frames_root,
                system_prompt=system_prompt,
            ): sample["sample_id"]
            for sample in samples
        }
        with tqdm(total=len(futures), desc=run_name, unit="sample") as progress:
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                results.append(result)
                write_summary(summary_path, results, len(samples))
                progress.set_postfix_str(result.get("status", "unknown"))
                progress.update(1)
    write_summary(summary_path, results, len(samples))
    return 1 if any(item.get("status") == "failed" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
