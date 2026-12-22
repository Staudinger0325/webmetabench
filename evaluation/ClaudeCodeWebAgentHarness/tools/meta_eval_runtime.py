#!/usr/bin/env python3
import argparse
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from openai import OpenAI


ROOT = Path(__file__).resolve().parents[1]
RUNS_DIR = Path(
    os.environ.get("WEB_META_EVAL_RUNS_DIR", str(ROOT / "AgentRuns"))
).resolve()
ENV_FILE = ROOT / ".secrets" / "model_api.env"


# The provider ID is a local LiteLLM alias. Direct API requests use the
# vendor-qualified model slug without LiteLLM's routing prefix.
OPENROUTER_PROVIDERS = {
    "openrouter_opus5": {
        "model": "anthropic/claude-opus-5",
        "native_video": False,
        "native_video_strategy": "disabled",
    },
    "openrouter_gemini36_flash": {
        "model": "google/gemini-3.6-flash",
        "native_video": True,
        "native_video_strategy": "openrouter",
        "reasoning_effort": "high",
    },
}
for _route in OPENROUTER_PROVIDERS.values():
    _route.update(
        base_url="https://openrouter.ai/api/v1",
        env="OPENROUTER_API_KEY",
        litellm_model="openrouter/" + _route["model"],
    )

PROVIDERS = {
    "qwen37_plus": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "env": "DASHSCOPE_API_KEY",
        "model": "qwen3.7-plus",
        "native_video": True,
        "native_video_strategy": "dashscope",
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
    },
    "mimo25": {
        "base_url": "https://api.xiaomimimo.com/v1",
        "env": "MIMO_API_KEY",
        "model": "mimo-v2.5",
        "litellm_model": "openai/mimo-v2.5",
        "thinking_type": "enabled",
        "native_video": True,
        "native_video_strategy": "mimo",
        "stable_prompt_cache": True,
    },
    "minimax_m3": {
        "base_url": "https://api.minimaxi.com/v1",
        "env": "MINIMAX_API_KEY",
        "model": "MiniMax-M3",
        "litellm_extra_body": {"reasoning_split": True},
        "native_video": True,
        "native_video_strategy": "minimax",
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
    },
    **OPENROUTER_PROVIDERS,
}

# Supplied by the public manifest, never by a built-in test case.
SAMPLES = {}

def load_env(path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key, value)


def run(cmd, cwd=ROOT, timeout=None):
    result = subprocess.run(
        cmd,
        cwd=cwd,
        timeout=timeout,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.returncode != 0:
        print(result.stdout)
        raise subprocess.CalledProcessError(result.returncode, cmd, output=result.stdout)
    return result


def wait_http(url, timeout=45):
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status < 500:
                    return
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return
            last_error = exc
        except Exception as exc:
            last_error = exc
        time.sleep(0.5)
    raise TimeoutError(f"Server did not become ready at {url}: {last_error}")


def format_cmd(cmd, port):
    return [part.format(port=port) for part in cmd]


def copytree_ignore(dir_path, names):
    ignored = {
        ".git",
        ".next",
        ".svelte-kit",
        ".vite",
        "build",
        "coverage",
        "dist",
        "node_modules",
    }
    return [name for name in names if name in ignored]


def install_frontend_dependencies(work_dir, log_path):
    package_json = work_dir / "package.json"
    if not package_json.exists():
        return
    env = {
        **os.environ,
        "NEXT_TELEMETRY_DISABLED": "1",
        "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1",
        "PUPPETEER_SKIP_DOWNLOAD": "1",
    }
    npm_cache = os.environ.get("WEB_META_EVAL_NPM_CACHE")
    if npm_cache:
        Path(npm_cache).mkdir(parents=True, exist_ok=True)
        env["npm_config_cache"] = npm_cache
    if (work_dir / "pnpm-lock.yaml").exists():
        cmd = ["pnpm", "install", "--no-frozen-lockfile"]
    elif (work_dir / "yarn.lock").exists():
        cmd = ["yarn", "install", "--non-interactive"]
    else:
        cmd = ["npm", "install"]
    with log_path.open("a", encoding="utf-8") as log:
        subprocess.run(
            cmd,
            cwd=work_dir,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
            check=True,
        )


def prepare_container_server_dir(sample_dir, variant, run_root):
    if os.environ.get("WEB_META_EVAL_CONTAINER_INSTALL") != "1":
        return sample_dir
    source_dir = sample_dir.resolve()
    work_dir = run_root / "server_work" / variant
    marker = work_dir / ".web_meta_eval_container_ready"
    if marker.exists():
        return work_dir
    if work_dir.exists():
        shutil.rmtree(work_dir)
    shutil.copytree(source_dir, work_dir, ignore=copytree_ignore)
    install_frontend_dependencies(work_dir, run_root / f"server_prepare_{variant}.log")
    marker.write_text("ready\n", encoding="utf-8")
    return work_dir


def start_server(sample, variant, port, log_path):
    sample_root = sample["path"]
    sample_dir = sample_root if sample.get("single_version_path") else sample_root / variant
    sample_dir = prepare_container_server_dir(sample_dir, variant, log_path.parent)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            raise RuntimeError(
                f"refusing to start {variant} server: port {port} is already "
                "accepting connections; a stale or conflicting server may be running"
            )
    log_handle = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        format_cmd(sample["start"][variant], port),
        cwd=sample_dir,
        env={**os.environ, "SANDBOX_URL": "1", "NEXT_TELEMETRY_DISABLED": "1"},
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        if sample.get("ready_after"):
            time.sleep(float(sample["ready_after"]))
        if proc.poll() is not None:
            raise RuntimeError(f"{variant} server exited early, see {log_path}")
        ready_path = sample.get("ready_path", sample.get("route", "/"))
        wait_http(f"http://127.0.0.1:{port}{ready_path}", timeout=float(sample.get("ready_timeout", 60)))
        # A stale listener can satisfy the HTTP probe while the newly spawned
        # process is still failing its bind. Give that failure time to surface
        # and require the process we launched to remain alive.
        time.sleep(0.25)
        if proc.poll() is not None:
            raise RuntimeError(
                f"{variant} server exited after readiness probe, see {log_path}"
            )
    except Exception:
        stop_process(proc)
        log_handle.close()
        raise
    proc._web_meta_log_handle = log_handle
    return proc


def stop_process(proc):
    if not proc:
        return
    handle = getattr(proc, "_web_meta_log_handle", None)
    try:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, 15)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, 9)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
    finally:
        if handle:
            handle.close()
