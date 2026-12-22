#!/usr/bin/env python3
"""Shared dataset, transcript, and artifact helpers for gold-video evaluation."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any


MODULE_DIR = Path(__file__).resolve().parent
TOOLS_DIR = MODULE_DIR.parent
HARNESS_ROOT = TOOLS_DIR.parent
REPO_ROOT = HARNESS_ROOT.parent
DEFAULT_SYSTEM_PROMPT = TOOLS_DIR / "GOLD_VIDEO_MULTIMODAL_EVAL_PROMPT.md"
NATIVE_VIDEO_MARKER = "WEB_META_EVAL_NATIVE_VIDEO_V1"
FRAME_SEQUENCE_TRANSPORT = "independent_frames_v2"

ACTION_ALIASES = {
    "pointer_move": "move",
    "mouse_move": "move",
    "mouse_down": "mouseDown",
    "mouse_up": "mouseUp",
    "key_down": "keyDown",
    "key_up": "keyUp",
    "insert_text": "insertText",
    "click_text": "clickText",
    "wheel": "scroll",
}
VALID_ACTIONS = {
    "click",
    "move",
    "mouseDown",
    "mouseUp",
    "keyDown",
    "keyUp",
    "insertText",
    "scroll",
    "clickText",
    "wait",
}


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def append_jsonl(path: Path, values: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for value in values:
            handle.write(json.dumps(value, ensure_ascii=False) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def safe_name(value: str, limit: int = 220) -> str:
    result = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._") or "sample"
    if len(result) <= limit:
        return result
    digest = sha256_text(result)[:12]
    return f"{result[: limit - 13]}-{digest}"


def resolve_dataset_root(explicit: Path | None = None) -> Path:
    if explicit:
        result = explicit.expanduser().resolve()
        if result.is_dir():
            return result
        raise FileNotFoundError(f"GoldVideoDataset does not exist: {result}")
    env_value = os.environ.get("GOLD_VIDEO_DATASET_ROOT")
    candidates = [
        Path(env_value).expanduser() if env_value else None,
        REPO_ROOT / "GoldVideoDataset",
        REPO_ROOT / "dataset" / "GoldVideoDataset",
        REPO_ROOT.parent / "dataset" / "GoldVideoDataset",
    ]
    for candidate in candidates:
        if candidate and candidate.is_dir():
            return candidate.resolve()
    raise FileNotFoundError("GoldVideoDataset was not found; use --dataset-root")


def resolve_stage3_samples(explicit: Path | None = None) -> Path:
    if explicit:
        result = explicit.expanduser().resolve()
        if result.is_file():
            return result
        raise FileNotFoundError(f"Stage 3 sample file does not exist: {result}")
    env_value = os.environ.get("STAGE3_EVAL_SAMPLES")
    candidates = [
        Path(env_value).expanduser() if env_value else None,
        REPO_ROOT / "DatasetDefectBuilds" / "data" / "stage3_eval_samples.json",
        REPO_ROOT / "dataset" / "DatasetDefectBuilds" / "data" / "stage3_eval_samples.json",
        REPO_ROOT.parent / "dataset" / "DatasetDefectBuilds" / "data" / "stage3_eval_samples.json",
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError("stage3_eval_samples.json was not found; use --samples-json")


def resolve_output_root(explicit: Path | None = None, *, codex: bool = False) -> Path:
    if explicit:
        return explicit.expanduser().resolve()
    env_value = os.environ.get("GOLD_VIDEO_EVAL_RUNS_DIR")
    if env_value:
        return Path(env_value).expanduser().resolve()
    if codex and (REPO_ROOT / "CodexProEval").is_dir():
        return (REPO_ROOT / "CodexProEval" / "runs" / "gold_video_eval").resolve()
    return (REPO_ROOT / "runs" / "gold_video_eval").resolve()


def extract_system_prompt(path: Path = DEFAULT_SYSTEM_PROMPT) -> str:
    raw = path.read_text(encoding="utf-8")
    match = re.search(r"```text\s*\n(.*?)\n```", raw, flags=re.DOTALL)
    if not match:
        raise ValueError(f"No fenced text system prompt found in {path}")
    return match.group(1).strip()


def extract_checklist(prompt: str) -> str:
    marker = "Acceptance checklist:"
    if marker not in prompt:
        raise ValueError("Stage 3 prompt does not contain 'Acceptance checklist:'")
    checklist = prompt.split(marker, 1)[1].strip()
    if not checklist:
        raise ValueError("Stage 3 checklist is empty")
    return checklist


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean_number(value: float | None, digits: int = 6) -> int | float | None:
    if value is None:
        return None
    rounded = round(value, digits)
    if rounded.is_integer():
        return int(rounded)
    return rounded


def _event_time(event: dict[str, Any]) -> float | None:
    value = _number(event.get("at"))
    if value is not None:
        return value
    value = _number(event.get("at_ms"))
    return value / 1000.0 if value is not None else None


def _normalized_coordinate(value: Any, extent: float) -> int | float | None:
    number = _number(value)
    if number is None:
        return None
    if 0 <= number <= 1:
        return _clean_number(number)
    if extent <= 0:
        return _clean_number(number)
    return _clean_number(max(0.0, min(1.0, number / extent)))


def _coordinates(event: dict[str, Any], width: float, height: float) -> tuple[Any, Any]:
    coordinates = event.get("coordinates")
    if isinstance(coordinates, dict):
        x_value, y_value = coordinates.get("x"), coordinates.get("y")
    else:
        x_value, y_value = event.get("x"), event.get("y")
    return (
        _normalized_coordinate(x_value, width),
        _normalized_coordinate(y_value, height),
    )


def _canonical_event(
    event: dict[str, Any],
    *,
    width: float,
    height: float,
) -> list[dict[str, Any]]:
    raw_action = event.get("action") or event.get("event")
    if not isinstance(raw_action, str):
        return []
    action = ACTION_ALIASES.get(raw_action, raw_action)
    if action not in VALID_ACTIONS:
        return []

    at = _event_time(event)
    result: dict[str, Any] = {"action": action}
    if at is not None:
        result["at"] = _clean_number(at)

    if action in {"move", "click", "mouseDown", "mouseUp"}:
        x_value, y_value = _coordinates(event, width, height)
        if x_value is not None:
            result["x"] = x_value
        if y_value is not None:
            result["y"] = y_value
    if action == "scroll":
        for key in ("dx", "dy"):
            value = _number(event.get(key))
            if value is not None:
                result[key] = _clean_number(value)
    if action in {"keyDown", "keyUp"} and isinstance(event.get("code"), str):
        result["code"] = event["code"]
    if action in {"insertText", "clickText"} and isinstance(event.get("text"), str):
        result["text"] = event["text"]
    if action == "wait":
        seconds = _number(event.get("seconds"))
        if seconds is not None:
            result["seconds"] = _clean_number(max(0.0, seconds))

    movement_from = event.get("from")
    movement_to = event.get("to")
    duration_ms = _number(event.get("duration_ms"))
    if action == "move" and isinstance(movement_from, dict) and isinstance(movement_to, dict):
        end_time = at
        start_time = None if end_time is None or duration_ms is None else max(0.0, end_time - duration_ms / 1000.0)
        start = {
            "action": "move",
            "x": _normalized_coordinate(movement_from.get("x"), width),
            "y": _normalized_coordinate(movement_from.get("y"), height),
        }
        end = {
            "action": "move",
            "x": _normalized_coordinate(movement_to.get("x"), width),
            "y": _normalized_coordinate(movement_to.get("y"), height),
        }
        if start_time is not None:
            start["at"] = _clean_number(start_time)
        if end_time is not None:
            end["at"] = _clean_number(end_time)
        return [
            {key: value for key, value in start.items() if value is not None},
            {key: value for key, value in end.items() if value is not None},
        ]
    return [result]


def sanitize_recording_arguments(
    recording: dict[str, Any],
    manifest_item: dict[str, Any],
) -> dict[str, Any]:
    arguments = recording.get("recording_arguments")
    if not isinstance(arguments, dict):
        raise ValueError(f"Missing recording_arguments for {manifest_item.get('sample_id')}")
    probe = manifest_item.get("video_probe") if isinstance(manifest_item.get("video_probe"), dict) else {}
    viewport = arguments.get("viewport") if isinstance(arguments.get("viewport"), dict) else {}
    width = _number(viewport.get("width")) or _number(probe.get("width")) or 1280.0
    height = _number(viewport.get("height")) or _number(probe.get("height")) or 720.0
    duration = _number(arguments.get("duration")) or _number(probe.get("duration")) or 0.0
    fps = _number(arguments.get("fps")) or _number(probe.get("fps")) or 30.0

    events: list[dict[str, Any]] = []
    raw_events = arguments.get("events")
    if isinstance(raw_events, list):
        for raw_event in raw_events:
            if isinstance(raw_event, dict):
                events.extend(_canonical_event(raw_event, width=width, height=height))

    timed = [event for event in events if isinstance(event.get("at"), (int, float))]
    untimed = [event for event in events if not isinstance(event.get("at"), (int, float))]
    if timed and not untimed:
        events = sorted(timed, key=lambda event: float(event["at"]))

    return {
        "duration": _clean_number(max(0.0, duration)),
        "fps": _clean_number(max(0.1, fps)),
        "events": events,
    }


def load_samples(
    dataset_root: Path,
    samples_json: Path,
    selected_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    manifest = read_json(dataset_root / "manifest.json")
    stage3 = read_json(samples_json)
    manifest_items = manifest.get("items")
    stage3_items = stage3.get("items")
    if not isinstance(manifest_items, list) or not isinstance(stage3_items, list):
        raise ValueError("Both manifests must contain an items array")
    stage3_by_id = {item.get("sample_id"): item for item in stage3_items if isinstance(item, dict)}
    requested = set(selected_ids or [])
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for manifest_item in manifest_items:
        if not isinstance(manifest_item, dict):
            continue
        sample_id = manifest_item.get("sample_id")
        if not isinstance(sample_id, str) or not sample_id:
            raise ValueError("Gold video manifest item has no sample_id")
        if sample_id in seen:
            raise ValueError(f"Duplicate sample_id: {sample_id}")
        seen.add(sample_id)
        if requested and sample_id not in requested:
            continue
        stage_item = stage3_by_id.get(sample_id)
        if not isinstance(stage_item, dict):
            raise ValueError(f"No Stage 3 checklist for {sample_id}")
        video_path = dataset_root / "videos" / f"{sample_id}.mp4"
        recording_path = dataset_root / "trajectories" / f"{sample_id}.recording.json"
        if not video_path.is_file():
            raise FileNotFoundError(video_path)
        if not recording_path.is_file():
            raise FileNotFoundError(recording_path)
        recording = read_json(recording_path)
        prompt = stage_item.get("prompt")
        if not isinstance(prompt, str):
            raise ValueError(f"No Stage 3 prompt for {sample_id}")
        result.append(
            {
                "sample_id": sample_id,
                "project_id": manifest_item.get("project_id"),
                "category": manifest_item.get("category"),
                "checklist": extract_checklist(prompt),
                "video_path": video_path.resolve(),
                "video_sha256": manifest_item.get("video_sha256") or sha256_file(video_path),
                "video_probe": manifest_item.get("video_probe") or {},
                "recording_path": recording_path.resolve(),
                "recording_arguments": sanitize_recording_arguments(recording, manifest_item),
                "recording_artifact_id": manifest_item.get("recording_artifact_id"),
            }
        )
    missing = requested - seen
    if missing:
        raise ValueError("Unknown sample IDs: " + ", ".join(sorted(missing)))
    return result


def native_video_manifest_entry(sample: dict[str, Any]) -> dict[str, Any]:
    artifact_id = "gold_" + sha256_text(sample["sample_id"])[:20]
    fps = sample["recording_arguments"].get("fps", 30)
    return {
        "marker": NATIVE_VIDEO_MARKER,
        "artifactId": artifact_id,
        "path": str(sample["video_path"]),
        "mimeType": "video/mp4",
        "fps": fps,
        "sha256": sample["video_sha256"],
    }


def native_video_marker(entry: dict[str, Any]) -> str:
    payload = {
        "marker": NATIVE_VIDEO_MARKER,
        "artifactId": entry["artifactId"],
        "path": entry["path"],
        "mimeType": entry["mimeType"],
        "fps": entry["fps"],
    }
    return f"{NATIVE_VIDEO_MARKER} {json.dumps(payload, ensure_ascii=False)}"


def _video_duration(video_path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe is required for frame-based video fallback")
    completed = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    duration = float(completed.stdout.strip())
    if duration <= 0:
        raise RuntimeError(f"Invalid video duration for {video_path}: {duration}")
    return duration


def ensure_frame_sequence(
    video_path: Path,
    output_dir: Path,
    fps: float = 16.0,
    *,
    max_frames: int = 96,
    max_width: int = 1280,
) -> tuple[list[Path], dict[str, Any]]:
    if fps <= 0:
        raise ValueError("Frame fallback fps must be positive")
    if max_frames < 1:
        raise ValueError("Frame fallback max_frames must be at least 1")
    if max_width < 64:
        raise ValueError("Frame fallback max_width must be at least 64")

    source_sha256 = sha256_file(video_path)
    manifest_path = output_dir / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = read_json(manifest_path)
            frames = sorted(output_dir.glob("frame-*.jpg"))
            cache_matches = (
                manifest.get("transport") == FRAME_SEQUENCE_TRANSPORT
                and manifest.get("source_video_sha256") == source_sha256
                and float(manifest.get("requested_fps")) == float(fps)
                and int(manifest.get("max_frames")) == max_frames
                and int(manifest.get("max_width")) == max_width
                and int(manifest.get("frame_count")) == len(frames)
                and bool(frames)
                and all(frame.stat().st_size > 0 for frame in frames)
            )
            if cache_matches:
                return frames, manifest
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for frame-based video fallback")
    duration = _video_duration(video_path)
    effective_fps = min(float(fps), max_frames / duration)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="gold-video-frames-", dir=output_dir.parent))
    try:
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(video_path),
                "-vf",
                f"fps={effective_fps:.8f},scale='min({max_width},iw)':-2:flags=lanczos",
                "-frames:v",
                str(max_frames),
                "-q:v",
                "3",
                str(temp_dir / "frame-%04d.jpg"),
            ],
            check=True,
        )
        frames = sorted(temp_dir.glob("frame-*.jpg"))
        if not frames:
            raise RuntimeError(f"No fallback frames were extracted from {video_path}")
        manifest = {
            "transport": FRAME_SEQUENCE_TRANSPORT,
            "attachment_mode": "one_image_block_per_frame",
            "source_video": str(video_path),
            "source_video_sha256": source_sha256,
            "duration": duration,
            "requested_fps": float(fps),
            "effective_fps": effective_fps,
            "max_frames": max_frames,
            "max_width": max_width,
            "frame_count": len(frames),
            "frame_pattern": "frame-%04d.jpg",
        }
        write_json(temp_dir / "manifest.json", manifest)
        if output_dir.exists():
            shutil.rmtree(output_dir)
        temp_dir.replace(output_dir)
        return sorted(output_dir.glob("frame-*.jpg")), manifest
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def image_block(path: Path) -> dict[str, Any]:
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": base64.b64encode(path.read_bytes()).decode("ascii"),
        },
    }


def tool_result_status(sample: dict[str, Any], *, native: bool) -> str:
    arguments = sample["recording_arguments"]
    return json.dumps(
        {
            "status": "recording completed",
            "duration": arguments["duration"],
            "fps": arguments["fps"],
            "native_video_upload": native,
            "video": "attached",
        },
        ensure_ascii=False,
    )


def intended_conversation(
    sample: dict[str, Any],
    system_prompt: str,
    *,
    native_video_upload: bool,
    fallback_frames: list[Path] | None = None,
    fallback_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    tool_id = "toolu_" + sha256_text(sample["sample_id"])[:20]
    attachment: dict[str, Any] = {
        "type": "native_video" if native_video_upload else "frame_sequence",
        "source_video": str(sample["video_path"]),
        "source_video_sha256": sample["video_sha256"],
    }
    if fallback_frames:
        attachment.update(
            {
                "transport": FRAME_SEQUENCE_TRANSPORT,
                "frame_directory": str(fallback_frames[0].parent),
                "frame_count": len(fallback_frames),
            }
        )
        if fallback_metadata:
            attachment.update(
                {
                    "requested_fps": fallback_metadata.get("requested_fps"),
                    "effective_fps": fallback_metadata.get("effective_fps"),
                    "max_width": fallback_metadata.get("max_width"),
                }
            )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": sample["checklist"]},
        {
            "role": "assistant",
            "tool_call": {
                "id": tool_id,
                "name": "web_eval_record",
                "arguments": sample["recording_arguments"],
            },
        },
        {
            "role": "tool",
            "tool_call_id": tool_id,
            "name": "web_eval_record",
            "content": {
                "status": "recording completed",
                "duration": sample["recording_arguments"]["duration"],
                "fps": sample["recording_arguments"]["fps"],
                "native_video_upload": native_video_upload,
                "attachment": attachment,
            },
        },
    ]


def looks_like_base64(value: str) -> bool:
    if len(value) < 8192:
        return False
    sample = value[:8192]
    return all(char.isalnum() or char in "+/=_-\r\n" for char in sample)


def strip_inline_binary(value: Any, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {name: strip_inline_binary(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [strip_inline_binary(item, key) for item in value]
    if not isinstance(value, str):
        return value
    is_data_url = value.startswith(("data:image/", "data:video/", "data:audio/"))
    is_binary = key in {"data", "image_url", "video_url"} and looks_like_base64(value)
    if not is_data_url and not is_binary:
        return value
    return f"<inline-binary omitted chars={len(value)} sha256={sha256_text(value)}>"


def is_successful_run(sample_dir: Path) -> bool:
    result_path = sample_dir / "result.json"
    final_path = sample_dir / "final.txt"
    if not result_path.is_file() or not final_path.is_file() or final_path.stat().st_size == 0:
        return False
    try:
        result = read_json(result_path)
    except (OSError, json.JSONDecodeError):
        return False
    return result.get("status") == "completed"


def archive_existing(sample_dir: Path, attempts_root: Path) -> Path | None:
    if not sample_dir.exists():
        return None
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    destination = attempts_root / f"{sample_dir.name}__{timestamp}"
    suffix = 1
    while destination.exists():
        destination = attempts_root / f"{sample_dir.name}__{timestamp}_{suffix}"
        suffix += 1
    attempts_root.mkdir(parents=True, exist_ok=True)
    sample_dir.replace(destination)
    return destination
