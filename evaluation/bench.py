#!/usr/bin/env python3
"""Public launcher. The original harnesses, not this CLI, perform inference."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from bridge import (CLAUDE, CODEX, HERE, OUTPUTS, REPLAY, REPO, browser_manifest,
                    dump, identifier, load, samples, video_manifest)

GPT = ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna")
# Public name -> original Claude provider, Codex provider, Codex --model, replay folder
MODELS = {
    "qwen": ("qwen37_plus", "qwen_3_7_plus", "qwen3.7-plus", "qwen-3.7-plus"),
    "kimi": ("bailian_kimi_k2_6", "kimi_k2_6", "kimi-k2.6", "kimi-k2.6"),
    "mimo": ("mimo25", "mimo_v2_5", "mimo-v2.5", "mimo-v2.5"),
    "minimax": ("minimax_m3", "minimax_m3", "MiniMax-M3", "minimax-m3"),
    "gemini": ("openrouter_gemini36_flash", "gemini_3_6_flash", "google/gemini-3.6-flash", "gemini-3.6-flash"),
    "seed": ("doubao_seed_2_1_pro", "seed_2_1_pro", "doubao-seed-2-1-pro-260628", "seed-2.1-pro"),
    "opus": ("openrouter_opus5", None, None, "opus-5"),
}


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return n


def run(a, out):
    rows = samples(a.task, a.sample_id, a.limit)
    ids = [r["sample_id"] for r in rows]
    gpt = a.model in GPT
    video = a.task.startswith("gold-video")
    frames = a.task == "gold-video-16fps"
    if frames and a.model not in {"gemini", "mimo", "minimax"}:
        raise ValueError("The independent 16 fps experiment is for gemini, mimo and minimax only")
    if not gpt and a.effort:
        raise ValueError("--effort is only an override for GPT; provider defaults are preserved")
    if video and a.harness:
        raise ValueError("Replay is not a live browser harness experiment")
    if gpt and a.harness not in (None, "codex"):
        raise ValueError("Use GPT with the subscription Codex runner")
    if not gpt and a.harness == "codex":
        raise ValueError("Choose codex-clean or codex-enhanced explicitly for a third-party provider")
    if not gpt and a.harness in ("codex-clean", "codex-enhanced") and not MODELS[a.model][1]:
        raise ValueError(f"No Codex gateway for {a.model}")
    harness = ("codex-replay" if gpt else "provider-replay") if video else (
        a.harness or ("codex" if gpt else "claude-code"))
    provider, proxy, model, folder = (None, None, a.model, None) if gpt else MODELS[a.model]
    env = os.environ.copy()
    if provider and provider.startswith("openrouter_") and not env.get("OPENROUTER_API_KEY", "").strip():
        raise ValueError(f"Set OPENROUTER_API_KEY to run {a.model}")
    for key in ("CODEX_EVAL_PROVIDER", "CODEX_EVAL_CLEAN_MODE", "CODEX_EVAL_PROVIDER_BASE_URL",
                "CODEX_EVAL_INSTRUCTIONS_FILE", "WEB_META_EVAL_MCP_SERVER"):
        env.pop(key, None)
    gpu = None if video else a.gpu_mode or ("metal" if sys.platform == "darwin" else "nvidia")
    effort = (a.effort or "max") if gpt else None
    if not video and gpu == "nvidia":
        display = env.setdefault("WEB_EVAL_NVIDIA_DISPLAY", ":99")
        env.update(DISPLAY=display, __NV_PRIME_RENDER_OFFLOAD="1", __GLX_VENDOR_LIBRARY_NAME="nvidia")
    if not video and not env.get("WEB_EVAL_CHROME") and Path("/opt/google/chrome/chrome").is_file():
        env["WEB_EVAL_CHROME"] = "/opt/google/chrome/chrome"
    if harness == "claude-code":
        if not (sys.platform.startswith("linux") and os.geteuid() == 0):
            raise RuntimeError("Use the Linux runner image for task UID and Landlock isolation")
        env.update(WEB_META_EVAL_FS_ISOLATION="1", WEB_META_EVAL_CLAUDE_USER="webmeta-agent",
                   WEB_META_EVAL_RUNS_DIR=str(out / "runs"),
                   WEB_META_EVAL_TASK_TMP_ROOT=str(out / "task-tmp"),
                   CLAUDE_CODE_BIN=env.get("CLAUDE_CODE_BIN") or shutil.which("claude") or "")
        if not env["CLAUDE_CODE_BIN"]:
            raise RuntimeError("Install Claude Code explicitly; no automatic CLI update")
        results = out / "runs" / provider
    elif video:
        folder = f"{model}-{effort}" if gpt else folder
        if frames:
            folder += "-independent-frames-16fps"
        results = out / "runs" / folder
    else:
        results = CODEX / "runs" / a.name

    source = (a.videos if video else a.projects).expanduser().resolve()
    config = dict(name=a.name, task=a.task, harness=harness, model=a.model, effort=effort,
                  provider=provider, gpu_mode=gpu, ids=ids, source=str(source),
                  results=str(results.relative_to(HERE)),
                  prompt_hashes={r["sample_id"]: hashlib.sha256(r["prompt"].encode()).hexdigest()
                                 for r in rows})
    path = out / "run.json"
    if path.exists() and load(path) != config:
        raise ValueError("This run name already denotes another configuration or selection; use a new --name")
    if not path.exists() and results.exists():
        raise ValueError("Existing result directory without a matching public run; use a new --name")

    work = out / "input"
    parallel = ["--concurrency", str(a.concurrency)]
    if video:
        root, prompts = video_manifest(rows, source, work)
        script = ("run_codex_batch.py" if gpt else
                  "run_provider_16fps_frames_batch.py" if frames else "run_provider_batch.py")
        cmd = [sys.executable, REPLAY / script, "--dataset-root", root, "--samples-json", prompts,
               "--output-root", out / "runs", *parallel]
        cmd += ["--model", model, "--reasoning-effort", effort] if gpt else ["--provider", provider]
    elif harness == "claude-code":
        manifest = browser_manifest(rows, source, work, hosted=True)
        cmd = [sys.executable, CLAUDE / "tools/run_claude_code_meta_eval.py",
               "--samples-file", manifest, "--samples", *ids, "--providers", provider,
               "--run-prefix", a.name, "--gpu-mode", gpu, "--capture-api-io",
               "--timeout", "3600", "--context-retry-max", "3", "--native-video-upload",
               "--resume", *parallel]
    else:
        # The provider scripts used the host template on Linux. Subscription
        # jobs and multi-defect Codex jobs use the native SPA runner defaults.
        manifest = browser_manifest(rows, source, work, hosted=not gpt and a.task == "single")
        if not gpt:
            env.update(CODEX_EVAL_PROVIDER=proxy,
                       CODEX_EVAL_CLEAN_MODE="1" if harness == "codex-clean" else "0")
            if gpu == "nvidia":
                subprocess.run(["bash", CLAUDE / "scripts/ensure_nvidia_xorg.sh"], env=env, check=True)
        cmd = [sys.executable, CODEX / "scripts/run_batch.py", "--dataset", manifest,
               "--model", model, "--reasoning-effort", effort or "high",
               "--run-group", a.name, "--gpu-mode", gpu, *parallel]
    dump(path, config)
    print(f"{a.task} | {harness} | {a.model} | {len(rows)} samples | {results}", flush=True)
    return subprocess.call(cmd, cwd=HERE, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    launch = sub.add_parser("run")
    launch.add_argument("--task", choices=["single", "multi", "gold-video", "gold-video-16fps"], required=True)
    launch.add_argument("--model", choices=[*GPT, *MODELS], required=True)
    launch.add_argument("--harness", choices=["claude-code", "codex", "codex-clean", "codex-enhanced"])
    launch.add_argument("--effort", choices=["max", "xhigh", "high", "medium", "low"])
    launch.add_argument("--sample-id", action="append")
    launch.add_argument("--limit", type=positive)
    launch.add_argument("--projects", type=Path, default=REPO / "projects")
    launch.add_argument("--videos", type=Path, default=REPO / "downloads/gold_videos")
    launch.add_argument("--gpu-mode", choices=["default", "metal", "nvidia", "swiftshader", "disabled"])
    judge = sub.add_parser("judge")
    judge.add_argument("--provider", default="qwen37_flash")
    judge.add_argument("--count-missing", action="store_true",
                       help="Count missing final answers as misses; never impute Judge errors.")
    for p in (launch, judge):
        p.add_argument("--name", required=True, type=identifier)
        p.add_argument("--concurrency", type=positive, default=1 if p is launch else 16)
    a = parser.parse_args()
    out = OUTPUTS / a.name
    if a.action == "judge" and not (out / "run.json").exists():
        parser.error(f"No local evaluation record under {out}")
    out.mkdir(parents=True, exist_ok=True)
    with (out / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("This run is already active")
        if a.action == "run":
            return run(a, out)
        from scoring import score
        return score(a, out)


if __name__ == "__main__":
    raise SystemExit(main())
