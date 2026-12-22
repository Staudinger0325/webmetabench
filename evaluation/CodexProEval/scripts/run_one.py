#!/usr/bin/env python3
"""Run one isolated Codex black-box frontend evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
STATE_HOME = ROOT / ".state" / "codex-home"
RUNS_ROOT = ROOT / "runs"
DEFAULT_MCP_SERVER = (
    ROOT.parent / "ClaudeCodeWebAgentHarness" / "tools" / "mcp_web_eval_server.mjs"
)
INSTRUCTIONS_FILE = ROOT / "config" / "evaluator_instructions.md"

ENABLED_TOOLS = [
    "web_eval_observe",
    "web_eval_interact",
    "web_eval_record",
    "web_eval_reload",
    "web_eval_playwright_snapshot",
    "web_eval_playwright_locator",
    "web_eval_playwright_drag",
    "web_eval_playwright_viewport",
    "web_eval_downloads",
    "web_eval_download_open",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a fresh Codex session against one deployed frontend."
    )
    parser.add_argument("--url", required=True, help="Deployed page URL exposed to web_eval.")
    parser.add_argument("--prompt-file", required=True, type=Path)
    parser.add_argument("--run-id", help="Output directory name. Defaults to a timestamped slug.")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=RUNS_ROOT,
        help="Parent directory for the per-sample run directory.",
    )
    parser.add_argument("--model", default="gpt-5.6-sol")
    parser.add_argument("--reasoning-effort", default="max")
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=1000)
    parser.add_argument("--initial-wait", type=float, default=4.0)
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--gpu-mode", default="metal")
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--browser-port-base", type=int)
    parser.add_argument("--mcp-server", type=Path, default=DEFAULT_MCP_SERVER)
    parser.add_argument(
        "--keep-inline-binary",
        action="store_true",
        help="Keep Base64 image/video payloads in trace.jsonl.",
    )
    return parser.parse_args()


def slug(text: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")
    if not value:
        return "run"
    if len(value) <= 180:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{value[:167]}-{digest}"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def toml_array(values: list[str]) -> str:
    return "[" + ", ".join(toml_string(value) for value in values) + "]"


def toml_inline_table(values: dict[str, str]) -> str:
    body = ", ".join(f"{key} = {toml_string(value)}" for key, value in values.items())
    return "{ " + body + " }"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def discover_chrome(explicit: Path | None) -> str | None:
    if explicit:
        return str(explicit.expanduser().resolve())
    candidates = [
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        Path("/opt/google/chrome/chrome"),
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    for binary in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(binary)
        if found:
            return found
    return None


def discover_codex() -> str | None:
    explicit = os.environ.get("CODEX_BIN")
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())

    found = shutil.which("codex")
    if found:
        return found

    fixed_candidates = [
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path("/Applications/Codex.app/Contents/Resources/codex"),
    ]
    discovered_candidates: list[Path] = []
    home = Path.home()
    for extensions_root in (
        home / ".vscode" / "extensions",
        home / ".vscode-insiders" / "extensions",
    ):
        if not extensions_root.is_dir():
            continue
        discovered_candidates.extend(
            extensions_root.glob("openai.chatgpt-*/bin/macos-aarch64/codex")
        )
        discovered_candidates.extend(
            extensions_root.glob("openai.chatgpt-*/bin/macos-x86_64/codex")
        )

    valid_candidates = [
        path
        for path in [*fixed_candidates, *discovered_candidates]
        if path.is_file() and os.access(path, os.X_OK)
    ]
    if not valid_candidates:
        return None
    return str(max(valid_candidates, key=lambda path: path.stat().st_mtime).resolve())


def looks_like_base64(value: str) -> bool:
    if len(value) < 8192:
        return False
    sample = value[:8192]
    return all(char.isalnum() or char in "+/=_-\r\n" for char in sample)


def strip_inline_binary(value: Any, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {k: strip_inline_binary(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_inline_binary(item, key) for item in value]
    if not isinstance(value, str):
        return value

    is_data_url = value.startswith(
        ("data:image/", "data:video/", "data:audio/", "data:application/octet-stream")
    )
    is_binary_field = key in {"data", "image_url", "video_url", "audio_url"} and looks_like_base64(
        value
    )
    if not is_data_url and not is_binary_field:
        return value

    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"<inline-binary omitted chars={len(value)} sha256={digest}>"


def config_overrides(
    *,
    model: str,
    reasoning_effort: str,
    instructions_file: Path | None,
    mcp_server: Path,
    mcp_env: dict[str, str],
    clean_codex: bool,
) -> list[str]:
    values = {
        "model": toml_string(model),
        "model_reasoning_effort": toml_string(reasoning_effort),
        "mcp_servers.web_eval.command": toml_string("node"),
        "mcp_servers.web_eval.args": toml_array([str(mcp_server.resolve())]),
        "mcp_servers.web_eval.required": "true",
        "mcp_servers.web_eval.default_tools_approval_mode": toml_string("approve"),
        "mcp_servers.web_eval.startup_timeout_sec": "30",
        "mcp_servers.web_eval.tool_timeout_sec": "3600",
        "mcp_servers.web_eval.enabled_tools": toml_array(ENABLED_TOOLS),
        "mcp_servers.web_eval.env": toml_inline_table(mcp_env),
    }
    if clean_codex:
        values["service_tier"] = toml_string("standard")
        values["features.fast_mode"] = "false"
    if instructions_file is not None:
        values["model_instructions_file"] = toml_string(
            str(instructions_file.resolve())
        )
    provider_base_url = os.environ.get("CODEX_EVAL_PROVIDER_BASE_URL", "").strip()
    if provider_base_url:
        provider_values = {
                "model_provider": toml_string("webmeta"),
                "model_providers.webmeta.name": toml_string("WebMeta provider gateway"),
                "model_providers.webmeta.base_url": toml_string(provider_base_url),
                "model_providers.webmeta.env_key": toml_string("WEB_META_EVAL_PROXY_KEY"),
                "model_providers.webmeta.wire_api": toml_string("responses"),
                "model_providers.webmeta.requires_openai_auth": "false",
                "model_providers.webmeta.supports_websockets": "false",
                "model_providers.webmeta.stream_idle_timeout_ms": "3600000",
        }
        if not clean_codex:
            provider_values.update(
                {
                    "model_providers.webmeta.request_max_retries": "2",
                    "model_providers.webmeta.stream_max_retries": "2",
                }
            )
        values.update(provider_values)
    result: list[str] = []
    for key, value in values.items():
        result.extend(["-c", f"{key}={value}"])
    return result


def terminate_process_group(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def extract_agent_trajectory(run_dir: Path) -> dict[str, Any]:
    trace_path = run_dir / "trace.jsonl"
    trajectory_path = run_dir / "agent_trajectory.jsonl"
    reasoning_path = run_dir / "reasoning_extract.txt"
    trajectory: list[dict[str, Any]] = []
    reasoning: list[str] = []
    mcp_calls = 0
    recording_calls = 0
    agent_messages = 0
    turn_usage: list[dict[str, Any]] = []
    if not trace_path.is_file():
        return {
            "reasoning_items": 0,
            "mcp_tool_calls": 0,
            "recording_calls": 0,
            "agent_messages": 0,
            "turns_with_usage": 0,
        }
    with trace_path.open(encoding="utf-8") as source:
        for raw_line in source:
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            event_type = event.get("type")
            if event_type == "item.completed":
                item = event.get("item") or {}
                item_type = item.get("type")
                if item_type == "reasoning":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        reasoning.append(text.strip())
                    trajectory.append({"type": "reasoning", "item": item})
                elif item_type == "mcp_tool_call":
                    mcp_calls += 1
                    tool = item.get("tool") or item.get("name")
                    if tool == "web_eval_record":
                        recording_calls += 1
                    trajectory.append({"type": "mcp_tool_call", "item": item})
                elif item_type == "agent_message":
                    agent_messages += 1
                    trajectory.append({"type": "agent_message", "item": item})
            elif event_type == "turn.completed":
                usage_value = event.get("usage")
                if isinstance(usage_value, dict):
                    turn_usage.append(usage_value)
                trajectory.append(
                    {"type": "turn.completed", "usage": usage_value or {}}
                )
    with trajectory_path.open("w", encoding="utf-8") as output:
        for event in trajectory:
            output.write(json.dumps(event, ensure_ascii=False) + "\n")
    reasoning_path.write_text(
        "\n\n".join(reasoning) + ("\n" if reasoning else ""), encoding="utf-8"
    )
    return {
        "reasoning_items": len(reasoning),
        "mcp_tool_calls": mcp_calls,
        "recording_calls": recording_calls,
        "agent_messages": agent_messages,
        "turns_with_usage": len(turn_usage),
        "turn_usage": turn_usage,
    }


def main() -> int:
    args = parse_args()
    clean_codex = os.environ.get("CODEX_EVAL_CLEAN_MODE", "0") == "1"
    codex = discover_codex()
    if not codex:
        raise SystemExit(
            "codex executable was not found; set CODEX_BIN or install Codex CLI/VS Code Codex"
        )
    if not STATE_HOME.exists():
        raise SystemExit(f"Missing isolated CODEX_HOME: run {ROOT / 'scripts' / 'setup.sh'} first")

    prompt_path = args.prompt_file.expanduser().resolve()
    mcp_server = args.mcp_server.expanduser().resolve()
    instructions_file = None
    if not clean_codex:
        instructions_file = Path(
            os.environ.get("CODEX_EVAL_INSTRUCTIONS_FILE", str(INSTRUCTIONS_FILE))
        ).expanduser().resolve()
    if not prompt_path.is_file():
        raise SystemExit(f"Prompt file does not exist: {prompt_path}")
    if not mcp_server.is_file():
        raise SystemExit(f"MCP server does not exist: {mcp_server}")
    if instructions_file is not None and not instructions_file.is_file():
        raise SystemExit(f"Instructions file does not exist: {instructions_file}")

    prompt = prompt_path.read_text(encoding="utf-8")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_id = slug(args.run_id or f"{timestamp}_{prompt_path.stem}")
    output_root = args.output_root.expanduser()
    if not output_root.is_absolute():
        output_root = (Path.cwd() / output_root).resolve()
    run_dir = (output_root / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=False)

    workspace = run_dir / "workspace"
    evidence_dir = run_dir / "evidence"
    download_dir = evidence_dir / "downloads"
    workspace.mkdir()
    evidence_dir.mkdir()
    download_dir.mkdir()
    (workspace / ".codex-eval-root").write_text("isolated evaluation root\n", encoding="utf-8")
    (run_dir / "input_prompt.md").write_text(prompt, encoding="utf-8")

    provider_name = os.environ.get("CODEX_EVAL_PROVIDER", "codex_subscription")
    gateway = None
    if provider_name != "codex_subscription":
        from provider_runtime import start_provider_gateway

        gateway = start_provider_gateway(
            provider_name,
            run_dir,
            evidence_dir / "native_video_manifest.json",
        )
        os.environ.update(gateway.codex_env)
        args.model = gateway.model
        args.reasoning_effort = gateway.reasoning_effort

    native_video_upload = bool(gateway and gateway.native_video_upload)

    browser_port = args.browser_port_base or find_free_port()
    mcp_env = {
        "WEB_EVAL_URL": args.url,
        "WEB_EVAL_WIDTH": str(args.width),
        "WEB_EVAL_HEIGHT": str(args.height),
        "WEB_EVAL_WAIT": str(args.initial_wait),
        "WEB_EVAL_RUN_DIR": str(evidence_dir),
        "WEB_EVAL_DOWNLOAD_DIR": str(download_dir),
        "WEB_EVAL_NETWORK_POLICY": os.environ.get(
            "WEB_EVAL_NETWORK_POLICY", "task-isolated"
        ),
        "WEB_EVAL_BROWSER_PORT_BASE": str(browser_port),
        "WEB_EVAL_GPU_MODE": args.gpu_mode,
        "WEB_EVAL_NATIVE_VIDEO_UPLOAD": "1" if native_video_upload else "0",
        "WEB_EVAL_MAX_RECORD_FPS": "30",
    }
    if provider_name == "kimi_k2_6" and not clean_codex:
        mcp_env["WEB_EVAL_SCREENSHOT_PREVIEW_MAX_WIDTH"] = "800"
    if gateway is not None:
        mcp_env["WEB_EVAL_NATIVE_VIDEO_MANIFEST"] = str(gateway.manifest_path)
    for name in (
        "WEB_EVAL_DEFAULT_RECORD_FPS",
        "WEB_EVAL_MAX_RECORDINGS",
        "WEB_EVAL_SHOW_CURSOR",
    ):
        if value := os.environ.get(name):
            mcp_env[name] = value
    chrome = discover_chrome(args.chrome)
    if chrome:
        mcp_env["WEB_EVAL_CHROME"] = chrome

    overrides = config_overrides(
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        instructions_file=instructions_file,
        mcp_server=mcp_server,
        mcp_env=mcp_env,
        clean_codex=clean_codex,
    )
    env = os.environ.copy()
    env["CODEX_HOME"] = str(STATE_HOME.resolve())

    if gateway is not None:
        env.update(gateway.codex_env)

    if gateway is None:
        login = subprocess.run(
            [codex, "login", "status"],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if login.returncode != 0:
            (run_dir / "login_status.log").write_text(
                login.stdout + login.stderr, encoding="utf-8"
            )
            raise SystemExit(
                f"Codex is not logged in under isolated CODEX_HOME: {STATE_HOME}"
            )

    version = subprocess.run(
        [codex, "--version"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    ).stdout.strip()
    run_config = {
        "run_id": run_id,
        "created_at": datetime.now().astimezone().isoformat(),
        "codex_version": version,
        "model": args.model,
        "reasoning_effort": args.reasoning_effort,
        "url": args.url,
        "prompt_source": str(prompt_path),
        "prompt_sha256": sha256_text(prompt),
        "timeout_seconds": args.timeout,
        "viewport": {"width": args.width, "height": args.height},
        "gpu_mode": args.gpu_mode,
        "browser_port_base": browser_port,
        "mcp_server": str(mcp_server),
        "instructions_file": str(instructions_file) if instructions_file else None,
        "clean_codex": clean_codex,
        "enabled_mcp_tools": ENABLED_TOOLS,
        "provider": provider_name,
        "provider_gateway": gateway.metadata if gateway is not None else None,
        "native_video_upload": native_video_upload,
        "inline_binary_in_trace": args.keep_inline_binary,
    }
    write_json(run_dir / "run_config.json", run_config)
    write_json(
        run_dir / "mcp_config.json",
        {"server": "web_eval", "command": "node", "env": mcp_env, "tools": ENABLED_TOOLS},
    )

    prompt_input_cmd = [codex, "debug", "prompt-input", *overrides, prompt]
    prompt_input = subprocess.run(
        prompt_input_cmd,
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    (run_dir / "model_visible_prompt.json").write_text(
        prompt_input.stdout, encoding="utf-8"
    )
    if prompt_input.stderr:
        (run_dir / "prompt_input_stderr.log").write_text(
            prompt_input.stderr, encoding="utf-8"
        )

    final_path = run_dir / "final.txt"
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
    write_json(
        run_dir / "command.json",
        {"argv": command, "cwd": str(workspace), "stdin_sha256": sha256_text(prompt)},
    )

    started = time.monotonic()
    timed_out = False
    interrupted = False
    usage: dict[str, Any] | None = None
    with (run_dir / "trace.jsonl").open("w", encoding="utf-8") as trace_file, (
        run_dir / "stderr.log"
    ).open("w", encoding="utf-8") as stderr_file:
        process = subprocess.Popen(
            command,
            cwd=workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            start_new_session=True,
            bufsize=1,
        )
        assert process.stdin is not None
        assert process.stdout is not None

        previous_handlers: dict[signal.Signals, Any] = {}

        def request_stop(signum: int, _frame: Any) -> None:
            nonlocal interrupted
            interrupted = True
            terminate_process_group(process)

        for handled_signal in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[handled_signal] = signal.getsignal(handled_signal)
            signal.signal(handled_signal, request_stop)

        process.stdin.write(prompt)
        process.stdin.close()

        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while True:
                if interrupted:
                    break
                if time.monotonic() - started > args.timeout:
                    timed_out = True
                    terminate_process_group(process)
                    break
                ready = selector.select(timeout=0.5)
                for key, _ in ready:
                    line = key.fileobj.readline()
                    if not line:
                        selector.unregister(key.fileobj)
                        continue
                    try:
                        event = json.loads(line)
                        if event.get("type") == "turn.completed" and isinstance(
                            event.get("usage"), dict
                        ):
                            usage = event["usage"]
                        stored = event if args.keep_inline_binary else strip_inline_binary(event)
                        trace_file.write(json.dumps(stored, ensure_ascii=False) + "\n")
                    except json.JSONDecodeError:
                        trace_file.write(line)
                    trace_file.flush()
                if process.poll() is not None and not selector.get_map():
                    break
        finally:
            selector.close()
            if process.poll() is None:
                terminate_process_group(process)
            for handled_signal, previous_handler in previous_handlers.items():
                signal.signal(handled_signal, previous_handler)
        return_code = process.returncode

    trajectory = extract_agent_trajectory(run_dir)
    if gateway is not None:
        gateway.close()

    result = {
        **run_config,
        "finished_at": datetime.now().astimezone().isoformat(),
        "duration_seconds": round(time.monotonic() - started, 3),
        "return_code": return_code,
        "timed_out": timed_out,
        "interrupted": interrupted,
        "usage": usage,
        "trajectory": trajectory,
        "final_output_present": final_path.is_file() and final_path.stat().st_size > 0,
        "paths": {
            "trace": str(run_dir / "trace.jsonl"),
            "final": str(final_path),
            "evidence": str(evidence_dir),
            "model_visible_prompt": str(run_dir / "model_visible_prompt.json"),
            "agent_trajectory": str(run_dir / "agent_trajectory.jsonl"),
            "reasoning": str(run_dir / "reasoning_extract.txt"),
        },
    }
    write_json(run_dir / "result.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if interrupted:
        return 130
    return 124 if timed_out else int(return_code or 0)


if __name__ == "__main__":
    sys.exit(main())
