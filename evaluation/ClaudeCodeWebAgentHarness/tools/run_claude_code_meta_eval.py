#!/usr/bin/env python3
import argparse
import secrets
import copy
import concurrent.futures
import hashlib
import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from tqdm import tqdm

from extract_claude_api_trajectory import extract as extract_api_trajectory
from meta_eval_runtime import (
    ENV_FILE,
    PROVIDERS,
    RUNS_DIR,
    SAMPLES,
    load_env,
    start_server,
    stop_process,
)


ROOT = Path(__file__).resolve().parents[1]
MCP_SERVER = Path(
    os.environ.get(
        "WEB_META_EVAL_MCP_SERVER",
        str(ROOT / "tools" / "mcp_web_eval_server.mjs"),
    )
).resolve()
CAPTURE_PROXY = ROOT / "tools" / "capture_http_proxy.py"
LITELLM_PROVIDER_PATCH = ROOT / "tools" / "litellm_dashscope_cache_patch"
AGENT_RUNTIME = Path(
    os.environ.get("WEB_META_EVAL_AGENT_RUNTIME", "/opt/web-meta-eval/agent-runtime")
).resolve()
LANDLOCK_EXEC = os.environ.get(
    "WEB_META_EVAL_LANDLOCK_EXEC",
    "/usr/local/bin/webmeta-landlock-exec",
)
TASK_TMP_ROOT = os.environ.get("WEB_META_EVAL_TASK_TMP_ROOT")
SHORT_TMP_ROOT = os.environ.get("WEB_META_EVAL_SHORT_TMP_ROOT")

CLAUDE_CODE_PACKAGE = os.environ.get("CLAUDE_CODE_PACKAGE", "@anthropic-ai/claude-code@latest")
CLAUDE_CODE_BIN = os.environ.get("CLAUDE_CODE_BIN")
LOCAL_GATEWAY_KEY = "sk-" + secrets.token_hex(32)
CLAUDE_CODE_TOOL_NAMES = [
    "mcp__web_eval__web_eval_observe",
    "mcp__web_eval__web_eval_interact",
    "mcp__web_eval__web_eval_record",
    "mcp__web_eval__web_eval_reload",
    "mcp__web_eval__web_eval_playwright_snapshot",
    "mcp__web_eval__web_eval_playwright_locator",
    "mcp__web_eval__web_eval_playwright_drag",
    "mcp__web_eval__web_eval_playwright_viewport",
    "mcp__web_eval__web_eval_downloads",
    "mcp__web_eval__web_eval_download_open",
]
CLAUDE_CODE_TEXT_ONLY_TOOL_NAMES = [
    tool_name
    for tool_name in CLAUDE_CODE_TOOL_NAMES
    if tool_name != "mcp__web_eval__web_eval_record"
]
CLAUDE_CODE_BUILTIN_TOOL_NAMES = [
    "Agent",
    "AskUserQuestion",
    "Bash",
    "Edit",
    "EnterPlanMode",
    "ExitPlanMode",
    "Glob",
    "Grep",
    "KillShell",
    "NotebookEdit",
    "Read",
    "SendMessage",
    "Skill",
    "Task",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskOutput",
    "TaskStop",
    "TaskUpdate",
    "TodoWrite",
    "WebFetch",
    "WebSearch",
    "Write",
]

CONTEXT_OVERLIMIT_PATTERNS = [
    "Total tokens of image and text exceed max message tokens",
    "Range of input length should be",
    "maximum context length",
    "context length exceeded",
    "prompt is too long",
    "input is too long",
    "too many tokens",
]

OPENROUTER_NATIVE_VIDEO_MODEL_HINTS = (
    "google/gemini",
    "minimax/",
    "z-ai/glm-5v",
)


def make_litellm_backend(provider_name, provider):
    litellm_model = provider.get("litellm_model") or f"openai/{provider['model']}"
    litellm_base_url = provider.get("litellm_base_url") or provider.get("base_url")
    backend = {
        "model": provider["model"],
        "mode": "litellm",
        "env_key": provider["env"],
        "litellm": {
            "model_name": provider_name,
            "model": litellm_model,
            "api_key_env": provider["env"],
        },
    }
    if litellm_base_url:
        backend["litellm"]["api_base"] = litellm_base_url
    if provider.get("litellm_extra_body"):
        backend["litellm"]["extra_body"] = dict(provider["litellm_extra_body"])
    if provider.get("thinking_type"):
        backend["thinking_type"] = provider["thinking_type"]
    if provider.get("reasoning_effort"):
        backend["reasoning_effort"] = provider["reasoning_effort"]
    if provider.get("reasoning_summary"):
        backend["reasoning_summary"] = provider["reasoning_summary"]
    if provider.get("text_only_browser"):
        backend["text_only_browser"] = True
    if "native_video" in provider:
        backend["native_video"] = bool(provider["native_video"])
    if provider.get("native_video_strategy"):
        backend["native_video_strategy"] = provider["native_video_strategy"]
    if provider.get("stable_prompt_cache"):
        backend["stable_prompt_cache"] = True
    if provider.get("teamrouter_openai_cache"):
        backend["teamrouter_openai_cache"] = True
        if provider.get("native_video"):
            backend["litellm_native_video"] = {
                "model_name": f"{provider_name}__native_video",
                "model": f"gemini/{provider['model']}",
                "api_key_env": provider["env"],
                "api_base": "https://api.teamorouter.com/v1beta",
            }
    if provider.get("teamrouter_chat_completions"):
        backend["teamrouter_chat_completions"] = True
    return backend


MODEL_BACKENDS = {
    name: make_litellm_backend(name, provider) for name, provider in PROVIDERS.items()
}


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
    raise TimeoutError(f"HTTP server did not become ready at {url}: {last_error!r}")


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def write_litellm_config(path, backend):
    model_list = [
        {
            "model_name": backend["litellm"]["model_name"],
            "litellm_params": {
                "model": backend["litellm"]["model"],
                "api_key": f"os.environ/{backend['litellm']['api_key_env']}",
            },
        }
    ]
    if backend["litellm"].get("api_base"):
        model_list[0]["litellm_params"]["api_base"] = (
            backend["litellm"]["api_base"]
        )
    if backend["litellm"].get("extra_body"):
        model_list[0]["litellm_params"]["extra_body"] = dict(
            backend["litellm"]["extra_body"]
        )
    native_video_backend = backend.get("litellm_native_video")
    if native_video_backend:
        native_entry = {
            "model_name": native_video_backend["model_name"],
            "litellm_params": {
                "model": native_video_backend["model"],
                "api_key": (
                    f"os.environ/{native_video_backend['api_key_env']}"
                ),
            },
        }
        if native_video_backend.get("api_base"):
            native_entry["litellm_params"]["api_base"] = (
                native_video_backend["api_base"]
            )
        model_list.append(native_entry)
    cfg = {
        "model_list": model_list,
        "litellm_settings": {
            "drop_params": True,
            "set_verbose": False,
        },
        "general_settings": {
            "master_key": LOCAL_GATEWAY_KEY,
        },
    }
    write_json(path, cfg)


def is_dashscope_litellm_backend(backend):
    if backend.get("mode") != "litellm":
        return False
    litellm_cfg = backend.get("litellm", {})
    model = litellm_cfg.get("model", "")
    api_base = litellm_cfg.get("api_base", "")
    return (
        backend.get("env_key") == "DASHSCOPE_API_KEY"
        or "dashscope.aliyuncs.com" in api_base
        or model.startswith("openai/qwen")
        or model.startswith("dashscope/qwen")
    )


def is_volcengine_litellm_backend(backend):
    if backend.get("mode") != "litellm":
        return False
    litellm_cfg = backend.get("litellm", {})
    model = litellm_cfg.get("model", "")
    api_base = litellm_cfg.get("api_base", "")
    return (
        backend.get("env_key") == "ARK_API_KEY"
        or "volces.com" in api_base
        or model.startswith("openai/doubao")
        or model.startswith("openai/seed")
    )


def is_openrouter_litellm_backend(backend):
    if backend.get("mode") != "litellm":
        return False
    litellm_cfg = backend.get("litellm", {})
    model = litellm_cfg.get("model", "")
    api_base = litellm_cfg.get("api_base", "")
    return (
        backend.get("env_key") == "OPENROUTER_API_KEY"
        or "openrouter.ai" in api_base
        or model.startswith("openrouter/")
    )


def is_moonshot_litellm_backend(backend):
    if backend.get("mode") != "litellm":
        return False
    litellm_cfg = backend.get("litellm", {})
    model = litellm_cfg.get("model", "")
    api_base = litellm_cfg.get("api_base", "")
    return (
        backend.get("env_key") == "MOONSHOT_API_KEY"
        or "moonshot.ai" in api_base
        or "kimi-k3" in model
    )


def is_teamorouter_native_gemini_backend(backend):
    if backend.get("mode") != "litellm":
        return False
    litellm_cfg = backend.get("litellm", {})
    return (
        backend.get("env_key") == "TEAMOROUTER_API_KEY"
        and str(litellm_cfg.get("model", "")).startswith("gemini/")
        and "api.teamorouter.com" in str(litellm_cfg.get("api_base", ""))
    )


def has_teamorouter_native_video_route(backend):
    if backend.get("mode") != "litellm":
        return False
    native_cfg = backend.get("litellm_native_video", {})
    return (
        backend.get("env_key") == "TEAMOROUTER_API_KEY"
        and str(native_cfg.get("model", "")).startswith("gemini/")
        and "api.teamorouter.com" in str(native_cfg.get("api_base", ""))
    )


def is_teamorouter_gemini_backend(backend):
    if backend.get("mode") != "litellm":
        return False
    litellm_cfg = backend.get("litellm", {})
    model = str(litellm_cfg.get("model", ""))
    return (
        backend.get("env_key") == "TEAMOROUTER_API_KEY"
        and (
            model.startswith("gemini/")
            or model.startswith("openai/gemini-")
        )
        and "api.teamorouter.com" in str(litellm_cfg.get("api_base", ""))
    )


def is_teamorouter_cached_gemini_backend(backend):
    return (
        is_teamorouter_gemini_backend(backend)
        and bool(backend.get("teamrouter_openai_cache"))
    )


def is_teamorouter_chat_completions_backend(backend):
    return (
        backend.get("mode") == "litellm"
        and backend.get("env_key") == "TEAMOROUTER_API_KEY"
        and bool(backend.get("teamrouter_chat_completions"))
        and "api.teamorouter.com"
        in str(backend.get("litellm", {}).get("api_base", ""))
    )


def backend_model_haystack(backend):
    litellm_cfg = backend.get("litellm", {})
    return " ".join(
        str(value).lower()
        for value in (
            backend.get("model", ""),
            litellm_cfg.get("model", ""),
            litellm_cfg.get("model_name", ""),
            litellm_cfg.get("api_base", ""),
        )
    )


def supports_native_video_upload(backend):
    if backend.get("mode") != "litellm":
        return False
    if "native_video" in backend:
        return bool(backend["native_video"])
    haystack = backend_model_haystack(backend)
    if is_dashscope_litellm_backend(backend):
        return "qwen" in haystack
    if is_volcengine_litellm_backend(backend):
        return "doubao" in haystack or "seed" in haystack
    if is_moonshot_litellm_backend(backend):
        return "kimi-k3" in haystack
    if backend.get("env_key") == "ZAI_API_KEY":
        return "glm-5v" in haystack
    if backend.get("env_key") == "MINIMAX_API_KEY":
        return "minimax" in haystack
    if is_openrouter_litellm_backend(backend):
        return any(hint in haystack for hint in OPENROUTER_NATIVE_VIDEO_MODEL_HINTS)
    return False


def native_video_strategy_for_backend(backend):
    if not supports_native_video_upload(backend):
        if os.environ.get("WEB_META_EVAL_FORCE_NATIVE_VIDEO_UPLOAD") == "1" and backend.get("mode") == "litellm":
            return "openai_compatible"
        return "disabled"
    if backend.get("native_video_strategy"):
        return backend["native_video_strategy"]
    if is_dashscope_litellm_backend(backend):
        return "dashscope"
    if is_volcengine_litellm_backend(backend):
        return "volcengine"
    if is_moonshot_litellm_backend(backend):
        return "moonshot"
    if is_openrouter_litellm_backend(backend):
        return "openrouter"
    if backend.get("env_key") == "ZAI_API_KEY":
        return "zai"
    if backend.get("env_key") == "MINIMAX_API_KEY":
        return "minimax"
    return "openai_compatible"


def resolve_native_video_upload(args, backend):
    if not getattr(args, "native_video_upload", True):
        return False
    if os.environ.get("WEB_META_EVAL_FORCE_NATIVE_VIDEO_UPLOAD") == "1":
        return backend.get("mode") == "litellm"
    return supports_native_video_upload(backend)


def enable_litellm_provider_patch(
    env,
    *,
    provider_model=None,
    dashscope_prompt_cache=False,
    native_video_upload=True,
    native_video_strategy=None,
    native_video_manifest=None,
    native_video_api_key=None,
    native_video_api_base=None,
    thinking_type=None,
    reasoning_effort=None,
    reasoning_summary=None,
):
    patch_dir = str(LITELLM_PROVIDER_PATCH)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = patch_dir if not existing else f"{patch_dir}:{existing}"
    if provider_model:
        env["WEB_META_EVAL_PROVIDER_MODEL"] = str(provider_model)
    if str(provider_model or "").strip().lower() == "kimi-k2.6":
        env["WEB_EVAL_SCREENSHOT_PREVIEW_MAX_WIDTH"] = "800"
    env["WEB_META_EVAL_ENABLE_REASONING_CAPTURE"] = "1"
    env["WEB_META_EVAL_ENABLE_CACHE_USAGE"] = "1"
    env["WEB_META_EVAL_NATIVE_VIDEO_UPLOAD"] = "1" if native_video_upload else "0"
    env["WEB_META_EVAL_NATIVE_VIDEO_STRATEGY"] = native_video_strategy or "openai_compatible"
    if native_video_strategy == "minimax":
        env["WEB_META_EVAL_MAX_IMAGE_BLOCKS"] = "12"
        env["WEB_META_EVAL_REASONING_SPLIT"] = "1"
        env[
            "WEB_META_EVAL_FORCE_CHAT_COMPLETIONS_FOR_ANTHROPIC_MESSAGES"
        ] = "1"
    if native_video_manifest:
        env["WEB_META_EVAL_NATIVE_VIDEO_MANIFEST"] = str(native_video_manifest)
    if native_video_api_key:
        env["WEB_META_EVAL_NATIVE_VIDEO_API_KEY"] = native_video_api_key
    if native_video_api_base:
        env["WEB_META_EVAL_NATIVE_VIDEO_API_BASE"] = native_video_api_base
    if dashscope_prompt_cache:
        env["WEB_META_EVAL_ENABLE_DASHSCOPE_PROMPT_CACHE"] = "1"
    if thinking_type:
        env["WEB_META_EVAL_THINKING_TYPE"] = thinking_type
    if reasoning_effort:
        env["WEB_META_EVAL_REASONING_EFFORT"] = reasoning_effort
    if reasoning_summary:
        env["WEB_META_EVAL_REASONING_SUMMARY"] = reasoning_summary


def resolve_reasoning_controls(args, backend):
    requested_thinking_type = getattr(args, "thinking_type", "provider-default")
    requested_reasoning_effort = getattr(args, "reasoning_effort", "provider-default")
    thinking_type = requested_thinking_type
    reasoning_effort = requested_reasoning_effort
    if thinking_type == "provider-default":
        thinking_type = backend.get("thinking_type")
    if requested_thinking_type == "disabled" and requested_reasoning_effort == "provider-default":
        reasoning_effort = "minimal"
    elif reasoning_effort == "provider-default":
        reasoning_effort = backend.get("reasoning_effort")
    if thinking_type == "disabled" and reasoning_effort not in (None, "minimal"):
        raise RuntimeError("--thinking-type disabled only supports --reasoning-effort minimal")
    return thinking_type, reasoning_effort


def start_litellm_proxy(config_path, port, log_path, env):
    proxy_env = env.copy()
    # LiteLLM's Click options read DEBUG from the environment as a boolean.
    # Some shells/tooling set DEBUG=release, which makes the proxy exit before
    # binding the port.
    proxy_env.pop("DEBUG", None)
    proxy_env.pop("LITELLM_DEBUG", None)
    log_handle = log_path.open("w", encoding="utf-8")
    litellm_bin = env.get("WEB_META_EVAL_LITELLM_BIN")
    if not litellm_bin:
        bundled_litellm = Path("/opt/web-meta-eval/venv/bin/litellm")
        litellm_bin = (
            str(bundled_litellm)
            if bundled_litellm.is_file()
            else "litellm"
        )
    proc = subprocess.Popen(
        [
            litellm_bin,
            "--config",
            str(config_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--telemetry",
            "False",
        ],
        cwd=ROOT,
        env=proxy_env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    proc._web_meta_log_handle = log_handle
    try:
        wait_http(f"http://127.0.0.1:{port}/health", timeout=60)
    except Exception:
        stop_process(proc)
        raise
    return proc


def start_capture_proxy(listen_port, upstream_port, log_path, env):
    proc = subprocess.Popen(
        [
            "python3",
            str(CAPTURE_PROXY),
            "--listen-port",
            str(listen_port),
            "--upstream-port",
            str(upstream_port),
            "--log-jsonl",
            str(log_path),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        wait_http(f"http://127.0.0.1:{listen_port}/health", timeout=15)
    except Exception:
        stop_subprocess(proc)
        raise
    return proc


def make_mcp_config(path, run_root, sample, urls, browser_port_base, gpu_mode):
    profile_base = Path(
        os.environ.get("WEB_META_EVAL_BROWSER_PROFILE_ROOT", "/tmp/wme-browser")
    ).resolve()
    profile_id = hashlib.sha256(str(run_root.resolve()).encode("utf-8")).hexdigest()[:12]
    profile_root = profile_base / profile_id
    config = {
        "mcpServers": {
            "web_eval": {
                "command": "node",
                "args": [str(MCP_SERVER)],
                "env": {
                    "WEB_EVAL_URL": urls["current"],
                    "WEB_EVAL_WIDTH": str(sample["width"]),
                    "WEB_EVAL_HEIGHT": str(sample["height"]),
                    "WEB_EVAL_WAIT": str(sample.get("wait", 4)),
                    "WEB_EVAL_RUN_DIR": str(run_root / "mcp_artifacts"),
                    "WEB_EVAL_DOWNLOAD_DIR": str(run_root / "mcp_artifacts" / "downloads"),
                    "WEB_EVAL_NETWORK_POLICY": "task-isolated",
                    "WEB_EVAL_BROWSER_PORT_BASE": str(browser_port_base),
                    "WEB_EVAL_GPU_MODE": gpu_mode,
                    "WEB_EVAL_PROFILE_ROOT": str(profile_root),
                },
            }
        }
    }
    chrome_path = os.environ.get("WEB_EVAL_CHROME")
    if not chrome_path and sys.platform != "darwin":
        for candidate in (
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
        ):
            if Path(candidate).is_file():
                chrome_path = candidate
                break
    if chrome_path:
        config["mcpServers"]["web_eval"]["env"]["WEB_EVAL_CHROME"] = chrome_path
    write_json(path, config)
    return config


def make_prompt(sample, text_only_browser=False):
    # Do not synthesize per-defect hints when a public prompt is missing.
    prompt = sample["prompt_override"]
    if not prompt.strip():
        raise ValueError("Missing checklist prompt")
    return prompt


def stop_subprocess(proc):
    if not proc:
        return
    handle = getattr(proc, "_web_meta_log_handle", None)
    try:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=5)
    finally:
        if handle:
            handle.close()


def parse_claude_output(stdout):
    text = stdout.strip()
    if not text:
        return {"raw": "", "final_text": ""}
    try:
        parsed = json.loads(text)
        final = parsed.get("result") or parsed.get("content") or parsed.get("message") or text
        return {"raw": text, "json": parsed, "final_text": str(final)}
    except Exception:
        events = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                events.append({"type": "raw", "text": line})
        final_event = None
        for event in reversed(events):
            if isinstance(event, dict) and event.get("type") == "result":
                final_event = event
                break
        if final_event is None:
            for event in reversed(events):
                if isinstance(event, dict) and event.get("result") is not None:
                    final_event = event
                    break
        if final_event is None:
            final_event = events[-1] if events else {}
        final = ""
        if isinstance(final_event, dict):
            final = final_event.get("result") or final_event.get("content") or final_event.get("message") or ""
        return {"raw": text, "events": events, "json": final_event, "final_text": str(final or text)}


def find_context_overlimit(text):
    lowered = text.lower()
    for pattern in CONTEXT_OVERLIMIT_PATTERNS:
        if pattern.lower() in lowered:
            return pattern
    return None


def find_context_overlimit_in_file(path):
    if not path or not path.exists():
        return None
    try:
        return find_context_overlimit(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return None


def run_claude_code(provider_name, backend, sample, run_root, mcp_config_path, args):
    env = os.environ.copy()
    env.setdefault("CLAUDE_CODE_CONNECT_TIMEOUT_MS", "180000")
    text_only_browser = bool(backend.get("text_only_browser"))
    fs_isolation = (
        os.environ.get("WEB_META_EVAL_FS_ISOLATION", "0") == "1"
        and os.geteuid() == 0
    )
    env["WEB_EVAL_TEXT_ONLY"] = "1" if text_only_browser else "0"
    mcp_config = json.loads(Path(mcp_config_path).read_text(encoding="utf-8"))
    mcp_env = mcp_config["mcpServers"]["web_eval"]["env"]
    mcp_env["WEB_EVAL_TEXT_ONLY"] = env["WEB_EVAL_TEXT_ONLY"]
    browser_profile_root = Path(mcp_env["WEB_EVAL_PROFILE_ROOT"])
    if fs_isolation:
        mcp_config["mcpServers"]["web_eval"]["args"] = [
            str(AGENT_RUNTIME / "mcp_web_eval_server.mjs")
        ]
        mcp_env["WEB_EVAL_RUN_DIR"] = str(run_root / "mcp_artifacts")
        mcp_env["WEB_EVAL_DOWNLOAD_DIR"] = str(
            run_root / "mcp_artifacts" / "downloads"
        )
        mcp_env["WEB_EVAL_NATIVE_VIDEO_MANIFEST"] = (
            str(run_root / "mcp_artifacts" / "native_video_manifest.jsonl")
        )
    write_json(mcp_config_path, mcp_config)
    litellm_log = None
    capture_proc = None
    api_io_log = None
    if backend["mode"] == "litellm":
        native_video_upload = False if text_only_browser else resolve_native_video_upload(args, backend)
        native_video_strategy = native_video_strategy_for_backend(backend)
        native_video_manifest = run_root / "mcp_artifacts" / "native_video_manifest.jsonl"
        thinking_type, reasoning_effort = resolve_reasoning_controls(args, backend)
        reasoning_summary = backend.get("reasoning_summary")
        proxy_port = args.litellm_port
        teamrouter_cached_gemini = is_teamorouter_cached_gemini_backend(backend)
        teamrouter_chat_completions = (
            is_teamorouter_chat_completions_backend(backend)
        )
        use_capture_proxy = bool(args.capture_api_io or teamrouter_cached_gemini)
        upstream_port = (
            getattr(args, "litellm_upstream_port", None)
            or (
                proxy_port + args.capture_port_offset
                if use_capture_proxy
                else proxy_port
            )
        )
        litellm_config = run_root / f"litellm_{provider_name}.json"
        write_litellm_config(litellm_config, backend)
        litellm_log = run_root / f"litellm_{provider_name}.log"
        litellm_env = env.copy()
        is_dashscope_backend = is_dashscope_litellm_backend(backend)
        enable_stable_prompt_cache = (
            is_dashscope_backend or bool(backend.get("stable_prompt_cache"))
        )
        is_moonshot_backend = is_moonshot_litellm_backend(backend)
        enable_litellm_provider_patch(
            litellm_env,
            provider_model=backend.get("model"),
            dashscope_prompt_cache=enable_stable_prompt_cache,
            native_video_upload=native_video_upload,
            native_video_strategy=native_video_strategy,
            native_video_manifest=native_video_manifest,
            native_video_api_key=env.get(backend["env_key"]),
            native_video_api_base=backend["litellm"].get("api_base"),
            thinking_type=thinking_type,
            reasoning_effort=reasoning_effort,
            reasoning_summary=reasoning_summary,
        )
        if is_moonshot_backend or native_video_strategy in {
            "bailian_kimi",
            "mimo",
            "dashscope",
            "minimax",
        }:
            litellm_env[
                "LITELLM_USE_CHAT_COMPLETIONS_URL_FOR_ANTHROPIC_MESSAGES"
            ] = "true"
            litellm_env[
                "WEB_META_EVAL_FORCE_CHAT_COMPLETIONS_FOR_ANTHROPIC_MESSAGES"
            ] = "1"
            litellm_env[
                "LITELLM_ROUTE_ALL_CHAT_OPENAI_TO_RESPONSES"
            ] = "false"
        if (
            is_teamorouter_native_gemini_backend(backend)
            or has_teamorouter_native_video_route(backend)
        ):
            litellm_env["WEB_META_EVAL_TEAMROUTER_GEMINI_CAMELCASE"] = "1"
        if teamrouter_cached_gemini:
            litellm_env[
                "LITELLM_USE_CHAT_COMPLETIONS_URL_FOR_ANTHROPIC_MESSAGES"
            ] = "true"
            litellm_env[
                "LITELLM_ROUTE_ALL_CHAT_OPENAI_TO_RESPONSES"
            ] = "false"
        elif teamrouter_chat_completions:
            litellm_env[
                "LITELLM_USE_CHAT_COMPLETIONS_URL_FOR_ANTHROPIC_MESSAGES"
            ] = "true"
            litellm_env[
                "WEB_META_EVAL_FORCE_CHAT_COMPLETIONS_FOR_ANTHROPIC_MESSAGES"
            ] = "1"
            litellm_env[
                "LITELLM_ROUTE_ALL_CHAT_OPENAI_TO_RESPONSES"
            ] = "false"
            # OpenAI prompt caching requires an identical leading prefix.
            # Remove Claude Code's volatile billing system block and retain
            # stable rolling message prefixes before routing to Chat.
            litellm_env[
                "WEB_META_EVAL_ENABLE_DASHSCOPE_PROMPT_CACHE"
            ] = "1"
        litellm_proc = start_litellm_proxy(litellm_config, upstream_port, litellm_log, litellm_env)
        if use_capture_proxy:
            api_io_log = run_root / f"api_io_{provider_name}.jsonl"
            capture_env = env.copy()
            capture_env["WEB_META_EVAL_CONTEXT_RETRY_MAX"] = str(max(0, getattr(args, "context_retry_max", 0)))
            if is_teamorouter_gemini_backend(backend):
                capture_env["WEB_META_EVAL_ALIAS_TOOL_NAMES"] = "1"
            if teamrouter_cached_gemini:
                capture_env["WEB_META_EVAL_TEAMROUTER_OPENAI_CACHE"] = "1"
                native_video_backend = backend.get("litellm_native_video")
                if native_video_backend:
                    capture_env[
                        "WEB_META_EVAL_TEAMROUTER_NATIVE_VIDEO_MODEL"
                    ] = native_video_backend["model_name"]
                capture_env["WEB_META_EVAL_TEAMROUTER_CACHE_IDENTITY"] = (
                    backend["model"]
                )
                capture_env[
                    "WEB_META_EVAL_TEAMROUTER_CACHE_PRIMER_UNITS"
                ] = env.get(
                    "WEB_META_EVAL_TEAMROUTER_CACHE_PRIMER_UNITS",
                    "4096",
                )
                cache_state_dir = env.get(
                    "WEB_META_EVAL_TEAMROUTER_CACHE_STATE_DIR"
                )
                if not cache_state_dir:
                    cache_root = (
                        Path(TASK_TMP_ROOT).resolve().parent
                        if TASK_TMP_ROOT
                        else run_root.parent
                    )
                    cache_state_dir = str(
                        cache_root / "teamrouter-cache-state"
                    )
                capture_env[
                    "WEB_META_EVAL_TEAMROUTER_CACHE_STATE_DIR"
                ] = cache_state_dir
                capture_env[
                    "WEB_META_EVAL_TEAMROUTER_CACHE_TTL"
                ] = env.get(
                    "WEB_META_EVAL_TEAMROUTER_CACHE_TTL",
                    "240",
                )
            elif is_teamorouter_native_gemini_backend(backend):
                capture_env["WEB_META_EVAL_STRIP_PROMPT_CACHE_CONTROL"] = "1"
            capture_proc = start_capture_proxy(proxy_port, upstream_port, api_io_log, capture_env)
        model_for_claude_code = backend["litellm"]["model_name"]
        env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{proxy_port}"
        env["ANTHROPIC_API_KEY"] = LOCAL_GATEWAY_KEY
        env["WEB_EVAL_NATIVE_VIDEO_UPLOAD"] = "1" if native_video_upload else "0"
        env["WEB_EVAL_NATIVE_VIDEO_MANIFEST"] = str(native_video_manifest)
    else:
        litellm_proc = None
        model_for_claude_code = backend["model"]
        native_video_upload = False
        native_video_strategy = "disabled"
        thinking_type = None
        reasoning_effort = None
        reasoning_summary = None
        env["WEB_EVAL_NATIVE_VIDEO_UPLOAD"] = "0"

    try:
        prompt = make_prompt(sample, text_only_browser=text_only_browser)
        (run_root / f"prompt_{provider_name}.txt").write_text(prompt, encoding="utf-8")
        agent_workspace = run_root / "agent_workspace"
        agent_home = run_root / "agent_home"
        agent_state = run_root / "agent_state"
        for task_dir in (agent_workspace, agent_home, agent_state, run_root / "mcp_artifacts"):
            task_dir.mkdir(parents=True, exist_ok=True)
        child_preexec = None
        claude_user = os.environ.get("WEB_META_EVAL_CLAUDE_USER")
        browser_profile_root.parent.mkdir(mode=0o711, parents=True, exist_ok=True)
        shutil.rmtree(browser_profile_root, ignore_errors=True)
        browser_profile_root.mkdir(mode=0o700)
        if claude_user and os.geteuid() == 0:
            if fs_isolation:
                if not TASK_TMP_ROOT:
                    raise RuntimeError(
                        "WEB_META_EVAL_FS_ISOLATION=1 requires "
                        "WEB_META_EVAL_TASK_TMP_ROOT on the data volume"
                    )
                identity = hashlib.sha256(
                    f"{run_root.resolve()}:{provider_name}".encode("utf-8")
                ).digest()
                task_uid = (
                    100_000_000
                    + int.from_bytes(identity[:4], "big") % 1_900_000_000
                )
                task_gid = task_uid
                task_user = f"webmeta-task-{identity[:6].hex()}"
                # Chromium creates its SingletonSocket below TMPDIR. Keep this path short:
                # Unix-domain socket paths are limited to roughly 100 bytes on Linux.
                task_tmp_root = Path(SHORT_TMP_ROOT or TASK_TMP_ROOT).resolve()
                task_tmp_root.mkdir(mode=0o711, parents=True, exist_ok=True)
                os.chown(task_tmp_root, 0, 0)
                os.chmod(task_tmp_root, 0o711)
                task_tmp = task_tmp_root / identity[:6].hex()
                shutil.rmtree(task_tmp, ignore_errors=True)
                task_tmp.mkdir(mode=0o700)
                os.chown(run_root, 0, task_gid)
                os.chmod(run_root, 0o710)
                for child in run_root.iterdir():
                    if child.is_file() and child != Path(mcp_config_path):
                        os.chown(child, 0, 0)
                        os.chmod(child, 0o600)
                os.chown(mcp_config_path, task_uid, task_gid)
                os.chmod(mcp_config_path, 0o400)
            else:
                user_info = pwd.getpwnam(claude_user)
                task_uid = user_info.pw_uid
                task_gid = user_info.pw_gid
                task_user = claude_user
                task_tmp = agent_home / "tmp"
            for task_dir in (agent_workspace, agent_home, agent_state, run_root / "mcp_artifacts"):
                os.chown(task_dir, task_uid, task_gid)
                os.chmod(task_dir, 0o700)
            os.chown(browser_profile_root.parent, 0, 0)
            os.chmod(browser_profile_root.parent, 0o711)
            os.chown(browser_profile_root, task_uid, task_gid)
            os.chmod(browser_profile_root, 0o700)
            env["HOME"] = str(agent_home)
            env["USER"] = task_user
            env["LOGNAME"] = task_user
            env["XDG_CACHE_HOME"] = str(agent_home / ".cache")
            env["XDG_CONFIG_HOME"] = str(agent_home / ".config")
            env["CLAUDE_CONFIG_DIR"] = str(agent_home / ".claude")
            env["TMPDIR"] = str(task_tmp)
            task_tmp.mkdir(mode=0o700, exist_ok=True)
            os.chown(task_tmp, task_uid, task_gid)

            def demote():
                os.setgid(task_gid)
                os.setuid(task_uid)

            child_preexec = demote
        if backend["mode"] == "litellm":
            for provider in PROVIDERS.values():
                env.pop(provider["env"], None)
        if CLAUDE_CODE_BIN:
            cmd = [CLAUDE_CODE_BIN]
        else:
            cmd = ["npx", "-y", CLAUDE_CODE_PACKAGE]
        cmd += [
            "-p",
            "--bare",
            "--no-session-persistence",
            "--name",
            "web-meta-eval",
            "--debug-file",
            str(agent_state / "claude_debug.log"),
            "--strict-mcp-config",
            "--mcp-config",
            str(mcp_config_path),
            "--permission-mode",
            "bypassPermissions",
            "--tools",
            "",
            "--disallowedTools",
            ",".join(CLAUDE_CODE_BUILTIN_TOOL_NAMES),
            "--allowedTools",
            ",".join(
                CLAUDE_CODE_TEXT_ONLY_TOOL_NAMES
                if text_only_browser
                else CLAUDE_CODE_TOOL_NAMES
            ),
            "--output-format",
            "json",
            "--model",
            model_for_claude_code,
        ]
        if fs_isolation:
            if not claude_user:
                raise RuntimeError(
                    "WEB_META_EVAL_FS_ISOLATION=1 requires WEB_META_EVAL_CLAUDE_USER"
                )
            if not Path(LANDLOCK_EXEC).is_file():
                raise RuntimeError(
                    f"Landlock launcher is unavailable: {LANDLOCK_EXEC}"
                )
            runtime_server = AGENT_RUNTIME / "mcp_web_eval_server.mjs"
            runtime_modules = AGENT_RUNTIME / "node_modules"
            if not runtime_server.is_file() or not runtime_modules.is_dir():
                raise RuntimeError(
                    f"incomplete isolated agent runtime: {AGENT_RUNTIME}"
                )
            read_only_paths = [
                "/usr",
                "/etc/ssl",
                "/etc/ca-certificates",
                "/etc/resolv.conf",
                "/etc/hosts",
                "/etc/nsswitch.conf",
                "/etc/passwd",
                "/etc/group",
                "/etc/localtime",
                "/etc/fonts",
                "/etc/chromium",
                "/var/cache/fontconfig",
                "/sys",
                "/proc",
                "/tmp/.X11-unix",
                "/opt/google/chrome",
                str(AGENT_RUNTIME),
                str(mcp_config_path),
            ]
            read_write_paths = [
                "/dev",
                str(agent_workspace),
                str(agent_home),
                str(agent_state),
                str(run_root / "mcp_artifacts"),
                str(task_tmp),
                str(browser_profile_root),
            ]
            sandbox = [LANDLOCK_EXEC]
            for allowed_path in read_only_paths:
                if Path(allowed_path).exists():
                    sandbox.extend(["--ro", allowed_path])
            for allowed_path in read_write_paths:
                sandbox.extend(["--rw", allowed_path])
            cmd = sandbox + ["--"] + cmd
        proc = subprocess.Popen(
            cmd,
            cwd=agent_workspace,
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            preexec_fn=child_preexec,
        )
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
            proc.stdin = None
        except BrokenPipeError:
            pass
        failure_type = None
        failure_detail = None
        deadline = time.time() + args.timeout
        proxy_context_recovery = bool(args.capture_api_io and getattr(args, "context_retry_max", 0) > 0)
        while proc.poll() is None:
            context_match = find_context_overlimit_in_file(litellm_log)
            if context_match and not proxy_context_recovery:
                failure_type = "context_overlimit"
                failure_detail = context_match
                stop_subprocess(proc)
                break
            if time.time() >= deadline:
                failure_type = "timeout"
                failure_detail = f"exceeded {args.timeout}s"
                stop_subprocess(proc)
                break
            time.sleep(1)

        try:
            stdout, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stop_subprocess(proc)
            try:
                stdout, _ = proc.communicate(timeout=2)
            except Exception:
                stdout = ""
        stdout = stdout or ""
        stdout_context_match = find_context_overlimit(stdout)
        if stdout_context_match:
            failure_type = "context_overlimit"
            failure_detail = stdout_context_match

        returncode = proc.returncode
        if returncode is None:
            returncode = 124 if failure_type == "timeout" else -9
        if failure_type is None and returncode != 0:
            failure_type = "runner_error"
            failure_detail = f"returncode={returncode}"

        (run_root / f"claude_code_{provider_name}.log").write_text(stdout, encoding="utf-8")
        parsed = parse_claude_output(stdout)
        final_text = "" if failure_type else parsed["final_text"]
        reasoning_extract_path = None
        reasoning_extract_rounds = 0
        reasoning_extract_error = None
        if api_io_log and api_io_log.exists():
            reasoning_path = run_root / f"reasoning_extract_{provider_name}.txt"
            try:
                reasoning_extract_rounds = extract_api_trajectory(
                    api_io_log,
                    reasoning_path,
                )
                reasoning_extract_path = str(reasoning_path)
            except Exception as exc:
                reasoning_extract_error = repr(exc)
        return {
            "provider": provider_name,
            "backend": backend["mode"],
            "model": backend["model"],
            "claude_code_model_arg": model_for_claude_code,
            "returncode": returncode,
            "failure_type": failure_type,
            "failure_detail": failure_detail,
            "context_overlimit": failure_type == "context_overlimit",
            "context_retry_max": max(0, getattr(args, "context_retry_max", 0)),
            "proxy_context_recovery": proxy_context_recovery,
            "native_video_upload": native_video_upload,
            "native_video_supported": supports_native_video_upload(backend),
            "native_video_strategy": native_video_strategy,
            "thinking_type": thinking_type,
            "reasoning_effort": reasoning_effort,
            "reasoning_summary": reasoning_summary,
            "api_io_log": str(api_io_log) if api_io_log else None,
            "claude_code_log": str(run_root / f"claude_code_{provider_name}.log"),
            "reasoning_extract_path": reasoning_extract_path,
            "reasoning_extract_rounds": reasoning_extract_rounds,
            "reasoning_extract_error": reasoning_extract_error,
            "stdout_parse": parsed,
            "final_text": final_text,
        }
    finally:
        stop_subprocess(capture_proc)
        stop_subprocess(litellm_proc)


def run_sample_mapping(sample_name, sample, providers, mapping, run_root, args):
    defect_port = args.server_port_base + 1
    deployed_url = sample.get("deployed_url")
    defect_url = deployed_url or f"http://127.0.0.1:{defect_port}{sample['route']}"
    urls = {"current": defect_url}
    ground_truth_defective = bool(sample.get("expected_answer", True))

    defect_proc = None
    try:
        if not deployed_url:
            defect_proc = start_server(sample, "defect", defect_port, run_root / "server_defect.log")
        mcp_config_path = run_root / "mcp_config.json"
        make_mcp_config(mcp_config_path, run_root, sample, urls, args.browser_port_base, args.gpu_mode)
        results = []
        for provider_name in providers:
            result_path = run_root / f"result_{provider_name}.json"
            if args.resume and result_path.exists():
                existing = json.loads(result_path.read_text(encoding="utf-8"))
                if existing.get("returncode") == 0 and not existing.get("failure_type"):
                    results.append(existing)
                    continue
            backend = MODEL_BACKENDS[provider_name]
            output = run_claude_code(provider_name, backend, sample, run_root, mcp_config_path, args)
            output["answer"] = {"freeform": output["final_text"]}
            output["ground_truth_defective"] = ground_truth_defective
            results.append(output)
            write_json(run_root / f"result_{provider_name}.json", output)
        summary = {
            "sample": sample_name,
            "mapping": mapping,
            "setting": "claude_code_mcp_web_agent",
            "run_root": str(run_root),
            "ground_truth_defective": ground_truth_defective,
            "results": results,
        }
        write_json(run_root / "summary.json", summary)
        return summary
    finally:
        stop_process(defect_proc)


def summarize_provider_result(sample_name, mapping, run_root, ground_truth_defective, result):
    summary = {
        "sample": sample_name,
        "mapping": mapping,
        "setting": "claude_code_mcp_web_agent",
        "run_root": str(run_root),
        "ground_truth_defective": ground_truth_defective,
        "results": [result],
    }
    write_json(run_root / "summary.json", summary)
    return summary


def run_provider_cell(job):
    sample_name = job["sample_name"]
    sample = job["sample"]
    provider_name = job["provider_name"]
    mapping = job["mapping"]
    run_root = job["run_root"]
    args = job["args"]
    ports = job["ports"]
    run_root.mkdir(parents=True, exist_ok=True)
    write_json(run_root / "ports.json", ports)

    deployed_url = sample.get("deployed_url")
    defect_url = deployed_url or f"http://127.0.0.1:{ports['defect']}{sample['route']}"
    urls = {"current": defect_url}
    ground_truth_defective = bool(sample.get("expected_answer", True))
    result_path = run_root / f"result_{provider_name}.json"
    if args.resume and result_path.exists():
        existing = json.loads(result_path.read_text(encoding="utf-8"))
        if existing.get("returncode") == 0 and not existing.get("failure_type"):
            return summarize_provider_result(sample_name, mapping, run_root, ground_truth_defective, existing)

    defect_proc = None
    try:
        if not deployed_url:
            defect_proc = start_server(sample, "defect", ports["defect"], run_root / "server_defect.log")
        mcp_config_path = run_root / "mcp_config.json"
        make_mcp_config(mcp_config_path, run_root, sample, urls, ports["browser_base"], args.gpu_mode)
        backend = MODEL_BACKENDS[provider_name]
        cell_args = copy.copy(args)
        cell_args.litellm_port = ports["litellm"]
        cell_args.litellm_upstream_port = ports["litellm_upstream"]
        cell_args.browser_port_base = ports["browser_base"]
        output = run_claude_code(provider_name, backend, sample, run_root, mcp_config_path, cell_args)
    except Exception as exc:
        output = {
            "provider": provider_name,
            "backend": MODEL_BACKENDS.get(provider_name, {}).get("mode"),
            "model": MODEL_BACKENDS.get(provider_name, {}).get("model"),
            "returncode": -1,
            "failure_type": "harness_error",
            "failure_detail": repr(exc),
            "traceback": traceback.format_exc(),
            "context_overlimit": False,
            "final_text": "",
        }
    finally:
        stop_process(defect_proc)

    output["answer"] = {"freeform": output["final_text"]}
    output["ground_truth_defective"] = ground_truth_defective
    write_json(run_root / f"result_{provider_name}.json", output)
    return summarize_provider_result(sample_name, mapping, run_root, ground_truth_defective, output)


def run_root_candidates(args, sample_name, mapping, provider_name):
    provider_root = RUNS_DIR / provider_name
    shared_root = provider_root / f"{args.run_prefix}_{sample_name}_{mapping}"
    provider_root_path = provider_root / (
        f"{args.run_prefix}_{sample_name}_{mapping}_{provider_name}"
    )

    if len(args.providers) == 1:
        # Single-provider runs historically used two layouts depending on
        # concurrency. Keep the serial layout canonical while accepting the
        # old parallel layout so --resume works when concurrency changes.
        return [shared_root, provider_root_path]
    if args.concurrency == 1:
        return [shared_root]
    return [provider_root_path]


def select_run_root(args, sample_name, mapping, provider_name):
    candidates = run_root_candidates(args, sample_name, mapping, provider_name)
    if not args.resume:
        return candidates[0]

    for candidate in candidates:
        result_path = candidate / f"result_{provider_name}.json"
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            continue
        if result.get("returncode") == 0 and not result.get("failure_type"):
            return candidate

    existing = [candidate for candidate in candidates if candidate.exists()]
    if existing:
        return max(existing, key=lambda candidate: candidate.stat().st_mtime)
    return candidates[0]


def make_parallel_jobs(args):
    jobs = []
    index = 0
    for sample_name in args.samples:
        sample = SAMPLES[sample_name]
        for mapping in args.mappings:
            for provider_name in args.providers:
                offset = index * args.job_port_stride
                litellm_port = args.litellm_port + index * args.litellm_port_stride
                run_root = select_run_root(
                    args,
                    sample_name,
                    mapping,
                    provider_name,
                )
                ports = {
                    "defect": args.server_port_base + offset + 1,
                    "litellm": litellm_port,
                    "litellm_upstream": litellm_port + 1,
                    "browser_base": args.browser_port_base + offset,
                    "browser_current": args.browser_port_base + offset,
                }
                jobs.append(
                    {
                        "index": index,
                        "sample_name": sample_name,
                        "sample": sample,
                        "mapping": mapping,
                        "provider_name": provider_name,
                        "run_root": run_root,
                        "ports": ports,
                        "args": args,
                    }
                )
                index += 1
    return jobs


def validate_parallel_ports(jobs, capture_api_io):
    seen = {}
    collisions = []
    for job in jobs:
        port_names = ["defect", "litellm", "browser_current"]
        if capture_api_io:
            port_names.append("litellm_upstream")
        for name in port_names:
            port = job["ports"][name]
            label = f"{job['sample_name']}/{job['mapping']}/{job['provider_name']}:{name}"
            if port in seen:
                collisions.append(f"{port}: {seen[port]} <-> {label}")
            else:
                seen[port] = label
    if collisions:
        preview = "\n".join(collisions[:20])
        raise RuntimeError(f"Parallel port allocation has collisions:\n{preview}")


def main():
    pre_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre_parser.add_argument("--samples-file", type=Path, help="Load single-version samples from a JSON file before parsing --samples choices.")
    pre_args, _ = pre_parser.parse_known_args()
    loaded_sample_names = []
    if pre_args.samples_file:
        samples_data = json.loads(pre_args.samples_file.read_text(encoding="utf-8"))
        for sample in samples_data.get("samples", []):
            sample["path"] = Path(sample["path"])
            SAMPLES[sample["sample_name"]] = sample
            loaded_sample_names.append(sample["sample_name"])

    parser = argparse.ArgumentParser(parents=[pre_parser], allow_abbrev=False)
    parser.add_argument("--samples", nargs="+", choices=sorted(SAMPLES))
    parser.add_argument("--providers", nargs="+", choices=sorted(MODEL_BACKENDS), required=True)
    parser.add_argument("--run-prefix", default=time.strftime("claude_code_%Y%m%d_%H%M%S"))
    parser.add_argument("--browser-port-base", type=int, default=9911)
    parser.add_argument("--litellm-port", type=int, default=4000)
    parser.add_argument(
        "--gpu-mode",
        choices=("default", "metal", "nvidia", "swiftshader", "disabled"),
        default="metal" if sys.platform == "darwin" else "swiftshader",
    )
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--capture-port-offset", type=int, default=1000)
    parser.add_argument("--capture-api-io", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--context-retry-max", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--resume", action="store_true", help="Reuse successful per-provider results already present under the same run prefix.")
    parser.add_argument(
        "--incorrect-only-manifest",
        type=Path,
        help="Run only sample IDs explicitly marked INCORRECT for --answer-id in this rerun manifest.",
    )
    parser.add_argument("--answer-id", help="Tested-model answer_id used in --incorrect-only-manifest.")
    parser.add_argument("--server-port-base", type=int, default=18000)
    parser.add_argument("--job-port-stride", type=int, default=20)
    parser.add_argument("--litellm-port-stride", type=int, default=2)
    parser.add_argument(
        "--native-video-upload",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Allow native mp4 upload only for backends known to support native video; unsupported backends receive independent 480p frames at the requested fps.",
    )
    parser.add_argument(
        "--thinking-type",
        choices=("provider-default", "enabled", "disabled", "auto"),
        default="provider-default",
        help="Provider deep-thinking control. doubao_seed_2_1_pro defaults to enabled.",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=("provider-default", "minimal", "low", "medium", "high", "max"),
        default="provider-default",
        help="Provider reasoning-effort control. doubao_seed_2_1_pro defaults to high; max is only for provider-supported models.",
    )
    parser.add_argument("--run-root-override")
    args = parser.parse_args()
    if bool(args.incorrect_only_manifest) != bool(args.answer_id):
        parser.error("--incorrect-only-manifest and --answer-id must be used together")
    if not args.samples:
        if not args.incorrect_only_manifest:
            parser.error("--samples is required unless --incorrect-only-manifest is used")
        args.samples = loaded_sample_names or sorted(SAMPLES)
    if args.incorrect_only_manifest:
        from rerun_selection import load_incorrect_sample_ids

        incorrect_ids = load_incorrect_sample_ids(
            args.incorrect_only_manifest.expanduser().resolve(), args.answer_id
        )
        available_ids = set(args.samples)
        args.samples = [sample_id for sample_id in args.samples if sample_id in incorrect_ids]
        unavailable = sorted(incorrect_ids - available_ids)
        print(
            f"Incorrect-only selection: answer_id={args.answer_id} selected={len(args.samples)} "
            f"unavailable={len(unavailable)} manifest={args.incorrect_only_manifest}",
            flush=True,
        )
        if unavailable:
            print("Unavailable incorrect sample IDs: " + ", ".join(unavailable), file=sys.stderr)
        if not args.samples:
            print("No explicitly incorrect samples are available; nothing to rerun.", flush=True)
            return 0
    if args.gpu_mode == "nvidia":
        display = os.environ.setdefault("WEB_EVAL_NVIDIA_DISPLAY", ":99")
        subprocess.run(
            [
                str(
                    Path(__file__).resolve().parents[1]
                    / "scripts"
                    / "ensure_nvidia_xorg.sh"
                )
            ],
            check=True,
            env=os.environ.copy(),
        )
        os.environ.setdefault("DISPLAY", display)
        os.environ.setdefault("__NV_PRIME_RENDER_OFFLOAD", "1")
        os.environ.setdefault("__GLX_VENDOR_LIBRARY_NAME", "nvidia")
    args.mappings = ["current"]
    if args.concurrency < 1:
        raise RuntimeError("--concurrency must be >= 1")
    if args.context_retry_max < 0:
        raise RuntimeError("--context-retry-max must be >= 0")
    if args.job_port_stride < 4:
        raise RuntimeError("--job-port-stride must be >= 4")
    if args.litellm_port_stride < 2:
        raise RuntimeError("--litellm-port-stride must be >= 2")
    if args.run_root_override and (
        len(args.samples) != 1
        or len(args.mappings) != 1
        or len(args.providers) != 1
        or args.concurrency != 1
    ):
        raise RuntimeError(
            "--run-root-override is only valid for one sample, one mapping, "
            "one provider, and --concurrency 1"
        )

    load_env(ENV_FILE)
    for provider_name in args.providers:
        backend = MODEL_BACKENDS[provider_name]
        if not os.environ.get(backend["env_key"]):
            raise RuntimeError(f"Missing {backend['env_key']} for provider {provider_name}")

    all_summaries = []
    total_calls = len(args.samples) * len(args.mappings) * len(args.providers)
    completed_calls = 0
    failure_count = 0
    skipped_count = 0
    progress = (
        tqdm(
            total=total_calls,
            desc="Model evaluation",
            unit="call",
            dynamic_ncols=True,
            file=sys.stderr,
        )
        if sys.stderr.isatty() or os.environ.get("WEB_META_EVAL_FORCE_PROGRESS") == "1"
        else None
    )

    def report_completion(summary, result, *, skipped=False):
        nonlocal completed_calls, failure_count, skipped_count
        completed_calls += 1
        if skipped:
            skipped_count += 1
        if result.get("returncode") != 0 or result.get("failure_type"):
            failure_count += 1
        record = {
            "completed": completed_calls,
            "total": total_calls,
            "sample": summary["sample"],
            "mapping": summary["mapping"],
            "provider": result["provider"],
            "returncode": result["returncode"],
            "failure_type": result.get("failure_type"),
            "status": "skipped_completed" if skipped else "completed",
        }
        if progress:
            progress.update(1)
            progress.set_postfix(
                active=min(
                    args.concurrency,
                    max(0, total_calls - completed_calls),
                ),
                errors=failure_count,
                skipped=skipped_count,
                refresh=True,
            )
        else:
            print(
                json.dumps(record, ensure_ascii=False),
                file=sys.stderr,
                flush=True,
            )

    if args.concurrency == 1:
        for sample_name in args.samples:
            sample = SAMPLES[sample_name]
            for mapping in args.mappings:
                for provider_name in args.providers:
                    run_root = (
                        Path(args.run_root_override)
                        if args.run_root_override
                        else select_run_root(
                            args,
                            sample_name,
                            mapping,
                            provider_name,
                        )
                    )
                    run_root.mkdir(parents=True, exist_ok=True)
                    if args.resume:
                        result_path = run_root / f"result_{provider_name}.json"
                        try:
                            existing = json.loads(result_path.read_text(encoding="utf-8"))
                        except (FileNotFoundError, OSError, json.JSONDecodeError):
                            existing = None
                        if (
                            existing
                            and existing.get("returncode") == 0
                            and not existing.get("failure_type")
                        ):
                            summary = summarize_provider_result(
                                sample_name,
                                mapping,
                                run_root,
                                existing.get(
                                    "ground_truth_defective",
                                    mapping == "normal",
                                ),
                                existing,
                            )
                            all_summaries.append(summary)
                            report_completion(summary, existing, skipped=True)
                            continue
                    summary = run_sample_mapping(
                        sample_name,
                        sample,
                        [provider_name],
                        mapping,
                        run_root,
                        args,
                    )
                    all_summaries.append(summary)
                    for result in summary["results"]:
                        report_completion(summary, result)
    else:
        jobs = make_parallel_jobs(args)
        if args.resume:
            pending_jobs = []
            for job in jobs:
                result_path = (
                    job["run_root"] / f"result_{job['provider_name']}.json"
                )
                if not result_path.exists():
                    pending_jobs.append(job)
                    continue
                try:
                    result = json.loads(result_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pending_jobs.append(job)
                    continue
                if result.get("returncode") != 0 or result.get("failure_type"):
                    pending_jobs.append(job)
                    continue
                summary = summarize_provider_result(
                    job["sample_name"],
                    job["mapping"],
                    job["run_root"],
                    result.get(
                        "ground_truth_defective",
                        job["mapping"] == "normal",
                    ),
                    result,
                )
                all_summaries.append(summary)
                report_completion(summary, result, skipped=True)
            jobs = pending_jobs
        validate_parallel_ports(jobs, args.capture_api_io)
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            future_to_job = {executor.submit(run_provider_cell, job): job for job in jobs}
            for future in concurrent.futures.as_completed(future_to_job):
                job = future_to_job[future]
                try:
                    summary = future.result()
                except Exception as exc:
                    run_root = job["run_root"]
                    run_root.mkdir(parents=True, exist_ok=True)
                    provider_name = job["provider_name"]
                    result = {
                        "provider": provider_name,
                        "backend": MODEL_BACKENDS.get(provider_name, {}).get("mode"),
                        "model": MODEL_BACKENDS.get(provider_name, {}).get("model"),
                        "returncode": -1,
                        "failure_type": "harness_error",
                        "failure_detail": repr(exc),
                        "traceback": traceback.format_exc(),
                        "context_overlimit": False,
                        "final_text": "",
                        "answer": {"freeform": ""},
                        "ground_truth_defective": job["mapping"] == "normal",
                    }
                    write_json(run_root / f"result_{provider_name}.json", result)
                    summary = summarize_provider_result(
                        job["sample_name"],
                        job["mapping"],
                        run_root,
                        result["ground_truth_defective"],
                        result,
                    )
                all_summaries.append(summary)
                result = summary["results"][0]
                report_completion(summary, result)
        all_summaries.sort(key=lambda item: (item["sample"], item["mapping"], item["results"][0]["provider"]))

    if progress:
        progress.close()

    usage_summary = []
    for summary in all_summaries:
        for result in summary["results"]:
            usage_summary.append(
                {
                    "sample": summary["sample"],
                    "mapping": summary["mapping"],
                    "setting": summary["setting"],
                    "provider": result["provider"],
                    "model": result["model"],
                    "returncode": result["returncode"],
                    "ground_truth_defective": result["ground_truth_defective"],
                    "usage": result.get("stdout_parse", {}).get("json", {}).get("usage"),
                    "modelUsage": result.get("stdout_parse", {}).get("json", {}).get("modelUsage"),
                    "thinking_type": result.get("thinking_type"),
                    "reasoning_effort": result.get("reasoning_effort"),
                    "api_io_log": result.get("api_io_log"),
                    "claude_code_log": result.get("claude_code_log"),
                }
            )
    combined_paths = {}
    for provider_name in args.providers:
        provider_summaries = [
            summary
            for summary in all_summaries
            if any(
                result.get("provider") == provider_name
                for result in summary.get("results", [])
            )
        ]
        provider_usage = [
            row for row in usage_summary if row.get("provider") == provider_name
        ]
        model_runs_dir = RUNS_DIR / provider_name
        model_runs_dir.mkdir(parents=True, exist_ok=True)
        combined = {
            "run_prefix": args.run_prefix,
            "setting": "claude_code_mcp_web_agent",
            "provider": provider_name,
            "summaries": provider_summaries,
            "usage_summary": provider_usage,
        }
        combined_path = (
            model_runs_dir
            / f"{args.run_prefix}_claude_code_combined_summary.json"
        )
        write_json(combined_path, combined)
        combined_paths[provider_name] = str(combined_path)
    print(
        json.dumps(
            {
                "combined_summary_paths": combined_paths,
                "usage_summary": usage_summary,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 1 if failure_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
