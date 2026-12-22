#!/usr/bin/env python3
"""Deploy and evaluate Stage 3 samples with bounded local concurrency."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
DEFAULT_DATASET = ROOT / ".state" / "public_samples.json"
STATIC_SERVER = REPO_ROOT / "tools" / "static_spa_server.py"
RUN_ONE = ROOT / "scripts" / "run_one.py"
STATE_DIR = ROOT / ".state"
SKIP_RERUN_MARKER = ".skip_rerun.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Stage 3 frontend evaluations with automatic local deployment."
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--model")
    parser.add_argument("--reasoning-effort")
    parser.add_argument(
        "--run-group",
        help="Output directory name for this model/configuration; defaults to the model name.",
    )
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--limit", type=int, help="Run at most this many selected samples.")
    parser.add_argument(
        "--sample-id",
        action="append",
        dest="sample_ids",
        help="Run only this sample ID. Repeat to select multiple samples.",
    )
    parser.add_argument(
        "--rerun-completed",
        action="store_true",
        help="Archive and rerun samples that already have a successful result.",
    )
    parser.add_argument(
        "--incorrect-only-manifest",
        type=Path,
        help="Run only sample IDs explicitly marked INCORRECT for --answer-id in this rerun manifest.",
    )
    parser.add_argument("--answer-id", help="Tested-model answer_id used in --incorrect-only-manifest.")
    parser.add_argument(
        "--width",
        type=int,
        help="Override the dataset viewport width for every selected sample.",
    )
    parser.add_argument(
        "--height",
        type=int,
        help="Override the dataset viewport height for every selected sample.",
    )
    parser.add_argument(
        "--initial-wait",
        type=float,
        help="Override the dataset initial browser wait for every selected sample.",
    )
    parser.add_argument(
        "--gpu-mode",
        default=os.environ.get(
            "WEB_EVAL_GPU_MODE", "metal" if sys.platform == "darwin" else "nvidia"
        ),
    )
    return parser.parse_args()


def safe_name(text: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")
    if not value:
        return "run"
    if len(value) <= 180:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{value[:167]}-{digest}"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json_atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def is_successful_run(sample_dir: Path) -> bool:
    # A failed attempt can be intentionally retired without fabricating a final
    # answer.  The original result remains available for scoring as a failure,
    # while ordinary resume runs skip the sample.  --rerun-completed still
    # overrides this marker through the caller's existing control flow.
    if (sample_dir / SKIP_RERUN_MARKER).is_file():
        return True
    result_path = sample_dir / "result.json"
    final_path = sample_dir / "final.txt"
    if not result_path.is_file() or not final_path.is_file() or final_path.stat().st_size == 0:
        return False
    try:
        result = read_json(result_path)
    except (OSError, json.JSONDecodeError):
        return False
    return (
        result.get("return_code") == 0
        and not result.get("timed_out")
        and not result.get("interrupted")
        and bool(result.get("final_output_present"))
    )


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


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def format_start_command(template: list[Any], port: int) -> list[str]:
    return [str(part).replace("{port}", str(port)) for part in template]


def descendant_pids(root_pid: int) -> list[int]:
    """Snapshot this task's descendants, with children ordered before parents."""
    try:
        snapshot = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Cleanup warning: cannot list descendants of PID {root_pid}: {exc}", file=sys.stderr)
        return []
    if snapshot.returncode != 0:
        print(f"Cleanup warning: cannot list descendants of PID {root_pid}.", file=sys.stderr)
        return []
    children: dict[int, list[int]] = {}
    for line in snapshot.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            continue
        pid, parent = map(int, parts)
        children.setdefault(parent, []).append(pid)
    ordered = [root_pid]
    seen = {root_pid}
    for parent in ordered:
        for child in children.get(parent, []):
            if child not in seen and child != os.getpid():
                seen.add(child)
                ordered.append(child)
    return list(reversed(ordered[1:]))


def terminate_group(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return

    def send(signum: int) -> None:
        descendants = descendant_pids(process.pid)
        try:
            pgid = os.getpgid(process.pid)
            # Never signal the batch's own group or assume PID always equals PGID.
            if pgid == process.pid and pgid != os.getpgrp():
                try:
                    os.killpg(pgid, signum)
                    return
                except PermissionError:
                    print(
                        f"Cleanup: group signal denied for PID {process.pid}; "
                        "falling back to individual task processes.",
                        file=sys.stderr,
                    )
        except ProcessLookupError:
            pass
        except OSError as exc:
            print(f"Cleanup warning: group signal for PID {process.pid}: {exc}", file=sys.stderr)

        for pid in descendants:
            try:
                os.kill(pid, signum)
            except ProcessLookupError:
                pass
            except OSError as exc:
                print(f"Cleanup warning: cannot signal child PID {pid}: {exc}", file=sys.stderr)
        try:
            # Popen checks/reaps its child before signaling, reducing PID-reuse risk.
            process.send_signal(signum)
        except ProcessLookupError:
            pass
        except OSError as exc:
            print(f"Cleanup warning: cannot signal task PID {process.pid}: {exc}", file=sys.stderr)

    send(signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        send(signal.SIGKILL)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            print(
                f"Cleanup warning: PID {process.pid} is still running after termination attempts.",
                file=sys.stderr,
            )


def wait_for_page(url: str, process: subprocess.Popen[Any], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    last_error = "server did not respond"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"static server exited with code {process.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if 200 <= response.status < 500:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(exc)
        time.sleep(0.25)
    raise RuntimeError(f"static page was not ready after {timeout:.0f}s: {last_error}")


class ActiveProcesses:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processes: set[subprocess.Popen[Any]] = set()

    def add(self, process: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._processes.add(process)

    def discard(self, process: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._processes.discard(process)

    def terminate_all(self) -> None:
        with self._lock:
            processes = list(self._processes)
        for process in processes:
            try:
                terminate_group(process)
            except OSError as exc:
                print(f"Cleanup warning for PID {process.pid}: {exc}", file=sys.stderr)


def load_samples(dataset_path: Path, selected_ids: list[str] | None) -> list[dict[str, Any]]:
    payload = read_json(dataset_path)
    items = payload.get("items") or payload.get("samples")
    if not isinstance(items, list):
        raise ValueError("dataset must contain an items or samples array")

    seen: set[str] = set()
    selected: list[dict[str, Any]] = []
    requested = set(selected_ids or [])
    for source_item in items:
        item = dict(source_item)
        if "sample_id" not in item and isinstance(item.get("sample_name"), str):
            item["sample_id"] = item["sample_name"]
        if "defect_static_dir" not in item and isinstance(item.get("path"), str):
            item["defect_static_dir"] = item["path"]
        if "prompt" not in item and isinstance(item.get("prompt_override"), str):
            item["prompt"] = item["prompt_override"]
        if "url_path" not in item and isinstance(item.get("route"), str):
            item["url_path"] = item["route"]
        sample_id = item.get("sample_id")
        if not isinstance(sample_id, str) or not sample_id:
            raise ValueError("every dataset item must contain a non-empty sample_id")
        if sample_id in seen:
            raise ValueError(f"duplicate sample_id: {sample_id}")
        seen.add(sample_id)
        if requested and sample_id not in requested:
            continue
        selected.append(item)

    missing = requested - seen
    if missing:
        raise ValueError("unknown sample IDs: " + ", ".join(sorted(missing)))
    return selected


def run_sample(
    item: dict[str, Any],
    *,
    args: argparse.Namespace,
    model_root: Path,
    prompts_root: Path,
    logs_root: Path,
    attempts_root: Path,
    active: ActiveProcesses,
    stop_event: threading.Event,
) -> dict[str, Any]:
    sample_id = str(item["sample_id"])
    run_name = safe_name(sample_id)
    sample_dir = model_root / run_name
    started_at = datetime.now().astimezone().isoformat()

    if is_successful_run(sample_dir) and not args.rerun_completed:
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "skipped_completed",
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }
    if stop_event.is_set():
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "cancelled",
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }

    archived = archive_existing(sample_dir, attempts_root)
    static_dir_value = item.get("defect_static_dir")
    prompt = item.get("prompt")
    if not isinstance(static_dir_value, str) or not static_dir_value:
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "invalid_sample",
            "error": "missing defect_static_dir",
            "archived_attempt": str(archived) if archived else None,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }
    if not isinstance(prompt, str) or not prompt.strip():
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "invalid_sample",
            "error": "missing prompt",
            "archived_attempt": str(archived) if archived else None,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }

    static_dir = Path(static_dir_value).expanduser()
    if not static_dir.is_dir():
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "missing_static_dir",
            "error": str(static_dir),
            "archived_attempt": str(archived) if archived else None,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }

    # Exported Stage 3 datasets point at an isolated host root whose sole
    # `defect` entry resolves to the actual static artifact. Direct static-dir
    # datasets remain supported without this wrapper.
    wrapped_defect_dir = static_dir / "defect"
    if wrapped_defect_dir.is_dir():
        static_dir = wrapped_defect_dir.resolve()
    else:
        static_dir = static_dir.resolve()
    if not (static_dir / "index.html").is_file():
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "invalid_static_root",
            "error": f"static root has no index.html: {static_dir}",
            "archived_attempt": str(archived) if archived else None,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }

    width = args.width if args.width is not None else int(item.get("width", 1440))
    height = args.height if args.height is not None else int(item.get("height", 1000))
    initial_wait = (
        args.initial_wait
        if args.initial_wait is not None
        else float(item.get("wait", 4.0))
    )

    prompts_root.mkdir(parents=True, exist_ok=True)
    logs_root.mkdir(parents=True, exist_ok=True)
    prompt_path = prompts_root / f"{run_name}.md"
    prompt_path.write_text(prompt, encoding="utf-8")
    server_log_path = logs_root / f"{run_name}.server.log"
    runner_log_path = logs_root / f"{run_name}.runner.log"

    port = find_free_port()
    url_path = item.get("url_path", "/")
    if not isinstance(url_path, str) or not url_path:
        url_path = "/"
    if not url_path.startswith("/"):
        url_path = f"/{url_path}"
    url_query = item.get("url_query")
    if isinstance(url_query, str) and url_query.strip():
        separator = "&" if "?" in url_path else "?"
        url_path = f"{url_path}{separator}{url_query.strip().lstrip('?')}"
    url = f"http://127.0.0.1:{port}{url_path}"
    ready_path = item.get("ready_path", url_path)
    if not isinstance(ready_path, str) or not ready_path:
        ready_path = url_path
    if not ready_path.startswith("/"):
        ready_path = f"/{ready_path}"
    ready_url = f"http://127.0.0.1:{port}{ready_path}"

    start_config = item.get("start")
    start_template = (
        start_config.get("defect") if isinstance(start_config, dict) else None
    )
    if isinstance(start_template, list) and start_template:
        server_command = format_start_command(start_template, port)
    else:
        server_command = [
            sys.executable,
            str(STATIC_SERVER),
            "--root",
            str(static_dir),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ]
    server: subprocess.Popen[Any] | None = None
    runner: subprocess.Popen[Any] | None = None
    try:
        with server_log_path.open("w", encoding="utf-8") as server_log:
            server = subprocess.Popen(
                server_command,
                cwd=static_dir,
                env={
                    **os.environ,
                    "SANDBOX_URL": "1",
                    "NEXT_TELEMETRY_DISABLED": "1",
                },
                stdout=server_log,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            active.add(server)
            if item.get("ready_after") is not None:
                time.sleep(float(item["ready_after"]))
            wait_for_page(
                ready_url,
                server,
                timeout=float(item.get("ready_timeout", 30)),
            )

            command = [
                sys.executable,
                str(RUN_ONE),
                "--url",
                url,
                "--prompt-file",
                str(prompt_path),
                "--run-id",
                sample_id,
                "--output-root",
                str(model_root),
                "--model",
                args.model,
                "--reasoning-effort",
                args.reasoning_effort,
                "--timeout",
                str(args.timeout),
                "--width",
                str(width),
                "--height",
                str(height),
                "--initial-wait",
                str(initial_wait),
                "--gpu-mode",
                args.gpu_mode,
            ]
            with runner_log_path.open("w", encoding="utf-8") as runner_log:
                runner = subprocess.Popen(
                    command,
                    cwd=ROOT,
                    stdout=runner_log,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                )
                active.add(runner)
                while runner.poll() is None:
                    if stop_event.wait(0.5):
                        terminate_group(runner)
                        break

        result_path = sample_dir / "result.json"
        result = read_json(result_path) if result_path.is_file() else {}
        successful = is_successful_run(sample_dir)
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "completed" if successful else "failed",
            "return_code": runner.returncode if runner else None,
            "timed_out": result.get("timed_out"),
            "interrupted": result.get("interrupted"),
            "usage": result.get("usage"),
            "url": url,
            "archived_attempt": str(archived) if archived else None,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }
    except Exception as exc:
        return {
            "sample_id": sample_id,
            "run_name": run_name,
            "status": "deployment_or_runner_error",
            "error": f"{type(exc).__name__}: {exc}",
            "archived_attempt": str(archived) if archived else None,
            "started_at": started_at,
            "finished_at": datetime.now().astimezone().isoformat(),
        }
    finally:
        if runner is not None:
            active.discard(runner)
            if runner.poll() is None:
                terminate_group(runner)
        if server is not None:
            active.discard(server)
            terminate_group(server)


def format_progress(done: int, total: int, width: int = 32) -> str:
    """Return a compact dependency-free terminal progress bar."""
    total = max(total, 1)
    ratio = min(max(done / total, 0.0), 1.0)
    filled = round(width * ratio)
    bar = "=" * filled + ">" + "." * max(width - filled - 1, 0)
    if done >= total:
        bar = "=" * width
    return f"[{bar}] {done}/{total} ({ratio * 100:5.1f}%)"


def main() -> int:
    args = parse_args()
    provider_name = os.environ.get("CODEX_EVAL_PROVIDER", "").strip()
    if provider_name and provider_name != "codex_subscription":
        from provider_runtime import PROVIDERS, canonical_provider

        provider_spec = PROVIDERS[canonical_provider(provider_name)]
        if not args.model:
            args.model = provider_spec.backend_id
        if not args.reasoning_effort:
            args.reasoning_effort = provider_spec.reasoning_effort
    else:
        args.model = args.model or "gpt-5.6-sol"
        args.reasoning_effort = args.reasoning_effort or "max"
    if args.concurrency < 1:
        raise SystemExit("--concurrency must be at least 1")
    if bool(args.incorrect_only_manifest) != bool(args.answer_id):
        raise SystemExit("--incorrect-only-manifest and --answer-id must be used together")
    dataset_path = args.dataset.expanduser().resolve()
    samples = load_samples(dataset_path, args.sample_ids)
    if args.incorrect_only_manifest:
        manifest = json.loads(
            args.incorrect_only_manifest.expanduser().resolve().read_text(encoding="utf-8")
        )
        models = manifest.get("models", {})
        if args.answer_id not in models:
            available = ", ".join(sorted(models)) or "<none>"
            raise SystemExit(
                f"answer_id {args.answer_id!r} is absent from rerun manifest; available: {available}"
            )
        incorrect_ids = set(models[args.answer_id].get("incorrect_sample_ids", []))
        available_ids = {str(item["sample_id"]) for item in samples}
        samples = [item for item in samples if str(item["sample_id"]) in incorrect_ids]
        unavailable = sorted(incorrect_ids - available_ids)
        args.rerun_completed = True
        print(
            f"Incorrect-only selection: answer_id={args.answer_id} selected={len(samples)} "
            f"unavailable={len(unavailable)} manifest={args.incorrect_only_manifest}",
            flush=True,
        )
        if unavailable:
            print("Unavailable incorrect sample IDs: " + ", ".join(unavailable), file=sys.stderr)
    if args.limit is not None:
        if args.limit < 0:
            raise SystemExit("--limit must be non-negative")
        samples = samples[: args.limit]

    model_name = safe_name(args.run_group or args.model)
    model_root = ROOT / "runs" / model_name
    prompts_root = STATE_DIR / "batch_prompts" / model_name
    logs_root = STATE_DIR / "batch_logs" / model_name
    attempts_root = model_root / "_attempts"
    summary_path = model_root / "batch_summary.json"
    model_root.mkdir(parents=True, exist_ok=True)

    stop_event = threading.Event()
    active = ActiveProcesses()
    results: dict[str, dict[str, Any]] = {}
    summary_lock = threading.Lock()
    batch_started = datetime.now().astimezone().isoformat()

    def persist_summary() -> None:
        with summary_lock:
            values = list(results.values())
            counts: dict[str, int] = {}
            for result in values:
                status = str(result.get("status", "unknown"))
                counts[status] = counts.get(status, 0) + 1
            write_json_atomic(
                summary_path,
                {
                    "dataset": str(dataset_path),
                    "model": args.model,
                    "reasoning_effort": args.reasoning_effort,
                    "run_group": model_name,
                    "concurrency": args.concurrency,
                    "selected_samples": len(samples),
                    "started_at": batch_started,
                    "updated_at": datetime.now().astimezone().isoformat(),
                    "status_counts": counts,
                    "results": values,
                },
            )

    print(
        f"Model={args.model} effort={args.reasoning_effort} "
        f"samples={len(samples)} concurrency={args.concurrency} "
        f"output={model_root}",
        flush=True,
    )
    completed_count = 0
    interrupted = False
    futures: dict[Future[dict[str, Any]], str] = {}
    executor = ThreadPoolExecutor(max_workers=args.concurrency)
    try:
        for item in samples:
            future = executor.submit(
                run_sample,
                item,
                args=args,
                model_root=model_root,
                prompts_root=prompts_root,
                logs_root=logs_root,
                attempts_root=attempts_root,
                active=active,
                stop_event=stop_event,
            )
            futures[future] = str(item["sample_id"])

        for future in as_completed(futures):
            sample_id = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = {
                    "sample_id": sample_id,
                    "status": "worker_error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "finished_at": datetime.now().astimezone().isoformat(),
                }
            results[sample_id] = result
            completed_count += 1
            persist_summary()
            print(
                f"{format_progress(completed_count, len(samples))} "
                f"{result['status']}: {sample_id}",
                flush=True,
            )
    except KeyboardInterrupt:
        interrupted = True
        print("\nStopping active evaluations; completed samples remain resumable.", file=sys.stderr)
        stop_event.set()
        active.terminate_all()
        for future in futures:
            future.cancel()
    finally:
        stop_event.set()
        active.terminate_all()
        executor.shutdown(wait=True, cancel_futures=True)
        persist_summary()

    if interrupted:
        return 130

    failed_statuses = {
        "failed",
        "deployment_or_runner_error",
        "invalid_sample",
        "missing_static_dir",
        "worker_error",
    }
    return 1 if any(result.get("status") in failed_statuses for result in results.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
