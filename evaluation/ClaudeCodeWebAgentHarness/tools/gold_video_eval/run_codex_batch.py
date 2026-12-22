#!/usr/bin/env python3
"""Run the gold-video ablation with GPT-5.6 Sol Max through Codex CLI."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from tqdm import tqdm

from common import (
    FRAME_SEQUENCE_TRANSPORT,
    MODULE_DIR,
    REPO_ROOT,
    TOOLS_DIR,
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


DEFAULT_CODEX_HOME = REPO_ROOT / "CodexProEval" / ".state" / "codex-home"
MCP_SERVER = MODULE_DIR / "mcp_gold_video_replay_server.mjs"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-root", type=Path)
    parser.add_argument("--samples-json", type=Path)
    parser.add_argument("--system-prompt", type=Path)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--codex-home", type=Path, default=DEFAULT_CODEX_HOME)
    parser.add_argument("--codex-bin", type=Path)
    parser.add_argument("--model", default="gpt-5.6-sol")
    parser.add_argument("--reasoning-effort", default="max")
    parser.add_argument("--sample-id", action="append")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--fallback-fps", type=float, default=16.0)
    parser.add_argument("--fallback-max-frames", type=int, default=96)
    parser.add_argument("--fallback-max-width", type=int, default=1280)
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--rerun-completed", action="store_true")
    parser.add_argument("--keep-inline-binary", action="store_true")
    return parser.parse_args()


def discover_codex(explicit: Path | None) -> str:
    if explicit:
        candidate = explicit.expanduser().resolve()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise FileNotFoundError(candidate)
    if value := os.environ.get("CODEX_BIN"):
        candidate = Path(value).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
    if found := shutil.which("codex"):
        return found
    candidates = [
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path("/Applications/Codex.app/Contents/Resources/codex"),
    ]
    for root in (Path.home() / ".vscode" / "extensions", Path.home() / ".vscode-insiders" / "extensions"):
        if root.is_dir():
            candidates.extend(root.glob("openai.chatgpt-*/bin/macos-aarch64/codex"))
            candidates.extend(root.glob("openai.chatgpt-*/bin/macos-x86_64/codex"))
    valid = [path for path in candidates if path.is_file() and os.access(path, os.X_OK)]
    if not valid:
        raise RuntimeError("Codex executable was not found")
    return str(max(valid, key=lambda path: path.stat().st_mtime).resolve())


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def toml_array(values: list[str]) -> str:
    return "[" + ", ".join(toml_string(value) for value in values) + "]"


def toml_inline_table(values: dict[str, str]) -> str:
    return "{ " + ", ".join(f"{key} = {toml_string(value)}" for key, value in values.items()) + " }"


def codex_system_prompt(system_prompt: str) -> str:
    first = (
        "A browser interaction and recording have already been completed through web_eval_record "
        "in the preceding conversation history. The tool call contains the exact timed browser inputs "
        "that were executed, and the tool result contains the resulting page recording. Continue the "
        "evaluation from this completed tool call. Do not request or perform additional browser actions."
    )
    replacement = (
        "A browser interaction and recording have already been completed. The sole web_eval_record "
        "replay tool materializes that completed call without executing new browser actions. Your first "
        "action must be to invoke it exactly once with the prerecorded arguments stated in its tool "
        "description. The result contains the resulting page recording."
    )
    second = (
        "The completed web_eval_record result is the entire evidence set for this evaluation. Your next "
        "response must be the final evaluation. Do not invoke any additional tools, request more evidence, "
        "or propose further testing."
    )
    second_replacement = (
        "After the completed web_eval_record replay result, that result is the entire evidence set for this "
        "evaluation. Your next response must be the final evaluation. Do not invoke any additional tools, "
        "request more evidence, or propose further testing."
    )
    if first not in system_prompt or second not in system_prompt:
        raise ValueError("Gold system prompt changed; Codex replay substitutions need review")
    return system_prompt.replace(first, replacement).replace(second, second_replacement)


def config_overrides(
    model: str,
    effort: str,
    instructions: Path,
    mcp_env: dict[str, str],
) -> list[str]:
    values = {
        "model": toml_string(model),
        "model_reasoning_effort": toml_string(effort),
        "model_instructions_file": toml_string(str(instructions.resolve())),
        "mcp_servers.web_eval.command": toml_string("node"),
        "mcp_servers.web_eval.args": toml_array([str(MCP_SERVER.resolve())]),
        "mcp_servers.web_eval.required": "true",
        "mcp_servers.web_eval.default_tools_approval_mode": toml_string("approve"),
        "mcp_servers.web_eval.startup_timeout_sec": "30",
        "mcp_servers.web_eval.tool_timeout_sec": "3600",
        "mcp_servers.web_eval.enabled_tools": toml_array(["web_eval_record"]),
        "mcp_servers.web_eval.env": toml_inline_table(mcp_env),
    }
    result: list[str] = []
    for key, value in values.items():
        result.extend(["-c", f"{key}={value}"])
    return result


def terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def extract_record_call(trace_path: Path) -> dict[str, Any] | None:
    if not trace_path.is_file():
        return None
    found = None
    for line in trace_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        item = event.get("item")
        if not isinstance(item, dict):
            continue
        if item.get("type") == "mcp_tool_call" and item.get("tool") == "web_eval_record":
            arguments = item.get("arguments")
            if isinstance(arguments, dict):
                found = arguments
    return found


def run_one(
    sample: dict[str, Any],
    *,
    args: argparse.Namespace,
    codex: str,
    codex_home: Path,
    model_root: Path,
    attempts_root: Path,
    frames_root: Path,
    instructions_path: Path,
    system_prompt: str,
) -> dict[str, Any]:
    sample_id = sample["sample_id"]
    sample_dir = model_root / safe_name(sample_id)
    started_at = datetime.now().astimezone().isoformat()
    completed = is_successful_run(sample_dir)
    if completed:
        try:
            completed = read_json(sample_dir / "run_config.json").get("fallback_transport") == FRAME_SEQUENCE_TRANSPORT
        except (OSError, json.JSONDecodeError):
            completed = False
    if args.resume and not args.rerun_completed and completed:
        return {"sample_id": sample_id, "status": "skipped_completed"}
    archived = archive_existing(sample_dir, attempts_root)
    sample_dir.mkdir(parents=True, exist_ok=True)
    workspace = sample_dir / "workspace"
    workspace.mkdir()
    (workspace / ".codex-eval-root").write_text("isolated gold-video evaluation\n", encoding="utf-8")
    final_path = sample_dir / "final.txt"
    trace_path = sample_dir / "trace.jsonl"
    stderr_path = sample_dir / "stderr.log"
    fallback_frames, fallback_metadata = ensure_frame_sequence(
        sample["video_path"],
        frames_root / f"{safe_name(sample_id)}_{args.fallback_fps:g}fps_frames",
        args.fallback_fps,
        max_frames=args.fallback_max_frames,
        max_width=args.fallback_max_width,
    )
    call_log = sample_dir / "replay_call.json"
    mcp_env = {
        "GOLD_REPLAY_SAMPLE_ID": sample_id,
        "GOLD_REPLAY_RECORD_ARGS": json.dumps(sample["recording_arguments"], ensure_ascii=False, separators=(",", ":")),
        "GOLD_REPLAY_FRAME_DIR": str(fallback_frames[0].parent),
        "GOLD_REPLAY_FRAME_METADATA": json.dumps(fallback_metadata, ensure_ascii=False, separators=(",", ":")),
        "GOLD_REPLAY_CALL_LOG": str(call_log),
    }
    overrides = config_overrides(args.model, args.reasoning_effort, instructions_path, mcp_env)
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    started = time.monotonic()
    write_json(
        sample_dir / "run_config.json",
        {
            "sample_id": sample_id,
            "model": args.model,
            "reasoning_effort": args.reasoning_effort,
            "started_at": started_at,
            "system_prompt_sha256": sha256_text(system_prompt),
            "checklist_sha256": sha256_text(sample["checklist"]),
            "video_path": str(sample["video_path"]),
            "video_sha256": sample["video_sha256"],
            "recording_arguments": sample["recording_arguments"],
            "native_video_upload": False,
            "fallback_fps": args.fallback_fps,
            "fallback_transport": FRAME_SEQUENCE_TRANSPORT,
            "fallback_frame_directory": str(fallback_frames[0].parent),
            "fallback_frame_count": len(fallback_frames),
            "fallback_metadata": fallback_metadata,
            "archived_attempt": str(archived) if archived else None,
            "codex_replay_transport": True,
        },
    )
    write_json(
        sample_dir / "model_visible_conversation.json",
        intended_conversation(
            sample,
            system_prompt,
            native_video_upload=False,
            fallback_frames=fallback_frames,
            fallback_metadata=fallback_metadata,
        ),
    )
    (sample_dir / "input_checklist.md").write_text(sample["checklist"], encoding="utf-8")
    command = [
        codex,
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-rules",
        "--skip-git-repo-check",
        "-C",
        str(workspace),
        "-m",
        args.model,
        *overrides,
        "-o",
        str(final_path),
        "-",
    ]
    write_json(sample_dir / "command.json", {"argv": command, "cwd": str(workspace)})
    timed_out = False
    return_code: int | None = None
    usage = None
    try:
        with trace_path.open("w", encoding="utf-8") as trace_handle, stderr_path.open("w", encoding="utf-8") as stderr_handle:
            process = subprocess.Popen(
                command,
                cwd=workspace,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_handle,
                text=True,
                start_new_session=True,
                bufsize=1,
            )
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(sample["checklist"])
            process.stdin.close()
            selector = selectors.DefaultSelector()
            selector.register(process.stdout, selectors.EVENT_READ)
            try:
                while True:
                    if time.monotonic() - started > args.timeout:
                        timed_out = True
                        terminate(process)
                        break
                    ready = selector.select(timeout=0.5)
                    for key, _ in ready:
                        line = key.fileobj.readline()
                        if not line:
                            selector.unregister(key.fileobj)
                            continue
                        try:
                            event = json.loads(line)
                            if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                                usage = event["usage"]
                            stored = event if args.keep_inline_binary else strip_inline_binary(event)
                            trace_handle.write(json.dumps(stored, ensure_ascii=False) + "\n")
                        except json.JSONDecodeError:
                            trace_handle.write(line)
                        trace_handle.flush()
                    if process.poll() is not None and not selector.get_map():
                        break
            finally:
                selector.close()
                if process.poll() is None:
                    terminate(process)
            return_code = process.returncode
        actual_call = extract_record_call(trace_path)
        expected_call = sample["recording_arguments"]
        call_present = actual_call is not None
        call_matches = actual_call == expected_call
        final_present = final_path.is_file() and final_path.stat().st_size > 0
        if timed_out:
            status = "timeout"
        elif return_code != 0:
            status = "failed"
        elif not call_present:
            status = "replay_not_called"
        elif not final_present:
            status = "no_final_output"
        else:
            status = "completed"
        result = {
            "sample_id": sample_id,
            "status": status,
            "model": args.model,
            "reasoning_effort": args.reasoning_effort,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 3),
            "return_code": return_code,
            "timed_out": timed_out,
            "usage": usage,
            "replay_call_present": call_present,
            "replay_arguments_match": call_matches,
            "actual_replay_arguments": actual_call,
            "final_output_present": final_present,
        }
        write_json(sample_dir / "result.json", result)
        return result
    except Exception as exc:
        result = {
            "sample_id": sample_id,
            "status": "failed",
            "model": args.model,
            "reasoning_effort": args.reasoning_effort,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 3),
            "error": repr(exc),
        }
        write_json(sample_dir / "result.json", result)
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
    codex_home = args.codex_home.expanduser().resolve()
    if not (codex_home / "auth.json").is_file():
        raise SystemExit(f"Codex login is missing under {codex_home}")
    codex = discover_codex(args.codex_bin)
    dataset_root = resolve_dataset_root(args.dataset_root)
    samples_json = resolve_stage3_samples(args.samples_json)
    samples = load_samples(dataset_root, samples_json, args.sample_id)
    if args.limit is not None:
        samples = samples[: max(0, args.limit)]
    source_system = extract_system_prompt(args.system_prompt or (TOOLS_DIR / "GOLD_VIDEO_MULTIMODAL_EVAL_PROMPT.md"))
    runtime_system = codex_system_prompt(source_system)
    output_root = resolve_output_root(args.output_root, codex=True)
    run_name = f"{safe_name(args.model)}-{safe_name(args.reasoning_effort)}"
    model_root = output_root / run_name
    attempts_root = output_root / "attempts" / run_name
    state_root = output_root / ".state"
    frames_root = state_root / "frame_sequences"
    for path in (model_root, attempts_root, state_root, frames_root):
        path.mkdir(parents=True, exist_ok=True)
    instructions_path = state_root / "codex_gold_video_instructions.md"
    instructions_path.write_text(runtime_system + "\n", encoding="utf-8")
    summary_path = model_root / "batch_summary.json"
    results: list[dict[str, Any]] = []
    lock = threading.Lock()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        futures = {
            executor.submit(
                run_one,
                sample,
                args=args,
                codex=codex,
                codex_home=codex_home,
                model_root=model_root,
                attempts_root=attempts_root,
                frames_root=frames_root,
                instructions_path=instructions_path,
                system_prompt=source_system,
            ): sample["sample_id"]
            for sample in samples
        }
        with tqdm(total=len(futures), desc=run_name, unit="sample") as progress:
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                with lock:
                    results.append(result)
                    write_summary(summary_path, results, len(samples))
                progress.set_postfix_str(result.get("status", "unknown"))
                progress.update(1)
    write_summary(summary_path, results, len(samples))
    return 1 if any(result.get("status") == "failed" for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
