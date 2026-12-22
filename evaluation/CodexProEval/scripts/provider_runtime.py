#!/usr/bin/env python3
"""Per-sample provider gateway for running non-OpenAI models under Codex."""

from __future__ import annotations

import atexit
import inspect
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
CLAUDE_TOOLS = REPO_ROOT / "ClaudeCodeWebAgentHarness" / "tools"
PATCH_DIR = CLAUDE_TOOLS / "litellm_dashscope_cache_patch"
RESPONSES_PROXY = Path(__file__).resolve().with_name("codex_responses_proxy.py")
CLEAN_RESPONSES_PROXY = Path(__file__).resolve().with_name(
    "codex_responses_proxy_clean.py"
)
if str(CLAUDE_TOOLS) not in sys.path:
    sys.path.insert(0, str(CLAUDE_TOOLS))

import run_claude_code_meta_eval as claude_runtime  # noqa: E402


MASTER_KEY = claude_runtime.LOCAL_GATEWAY_KEY


@dataclass(frozen=True)
class ProviderSpec:
    backend_id: str
    model: str
    reasoning_effort: str = "high"
    default_concurrency: int = 6


PROVIDERS: dict[str, ProviderSpec] = {
    "mimo_v2_5": ProviderSpec("mimo25", "mimo-v2.5", default_concurrency=6),
    "minimax_m3": ProviderSpec("minimax_m3", "MiniMax-M3", default_concurrency=2),
    "seed_2_1_pro": ProviderSpec(
        "doubao_seed_2_1_pro", "doubao-seed-2-1-pro-260628", default_concurrency=6
    ),
    "qwen_3_7_plus": ProviderSpec("qwen37_plus", "qwen3.7-plus", default_concurrency=3),
    "kimi_k2_6": ProviderSpec("bailian_kimi_k2_6", "kimi-k2.6", default_concurrency=6),
    "gemini_3_6_flash": ProviderSpec(
        "teamrouter_gemini36_flash", "gemini-3.6-flash", default_concurrency=6
    ),
}

ALIASES = {
    "mimo": "mimo_v2_5",
    "mimo25": "mimo_v2_5",
    "minimax": "minimax_m3",
    "seed": "seed_2_1_pro",
    "seed21pro": "seed_2_1_pro",
    "qwen": "qwen_3_7_plus",
    "qwen37": "qwen_3_7_plus",
    "kimi": "kimi_k2_6",
    "gemini": "gemini_3_6_flash",
}


def canonical_provider(name: str) -> str:
    value = name.strip().lower().replace("-", "_").replace(".", "_")
    value = ALIASES.get(value, value)
    if value not in PROVIDERS:
        raise ValueError(
            f"unsupported Codex provider {name!r}; choose from {', '.join(PROVIDERS)}"
        )
    return value


def provider_spec(name: str) -> ProviderSpec:
    return PROVIDERS[canonical_provider(name)]


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"").strip("'")
        if key and value:
            os.environ.setdefault(key, value)


def load_provider_secrets() -> None:
    override = os.environ.get("MODEL_API_ENV")
    paths = [Path(override).expanduser()] if override else []
    paths.extend(
        [
            REPO_ROOT / ".secrets" / "model_api.env",
            REPO_ROOT / "ClaudeCodeWebAgentHarness" / ".secrets" / "model_api.env",
        ]
    )
    for path in paths:
        _load_env_file(path)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_gateway(process: Any, port: int, log_path: Path, timeout: float = 90.0) -> None:
    deadline = time.monotonic() + timeout
    last_error = "not ready"
    urls = (
        f"http://127.0.0.1:{port}/health/liveliness",
        f"http://127.0.0.1:{port}/health",
        f"http://127.0.0.1:{port}/",
    )
    while time.monotonic() < deadline:
        if process.poll() is not None:
            tail = ""
            if log_path.is_file():
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
            raise RuntimeError(
                f"provider gateway exited with code {process.returncode}: {tail}"
            )
        for url in urls:
            try:
                request = urllib.request.Request(
                    url, headers={"Authorization": f"Bearer {MASTER_KEY}"}
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    if response.status < 500:
                        return
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = str(exc)
        time.sleep(0.25)
    raise RuntimeError(f"provider gateway on port {port} was not ready: {last_error}")


def _enable_existing_patch(
    env: dict[str, str],
    *,
    backend_id: str,
    backend: dict[str, Any],
    manifest_path: Path,
    strategy: str,
    native_video: bool,
    reasoning_effort: str,
) -> dict[str, str]:
    function = getattr(claude_runtime, "enable_litellm_provider_patch", None)
    if function is None:
        return env
    values: dict[str, Any] = {
        "backend": backend,
        "model_backend": backend,
        "backend_config": backend,
        "backend_name": backend_id,
        "backend_id": backend_id,
        "model": backend.get("model"),
        "model_name": backend.get("model"),
        "native_video_upload": native_video,
        "native_video": native_video,
        "native_video_strategy": strategy,
        "native_video_manifest": manifest_path,
        "native_video_manifest_path": manifest_path,
        "reasoning_effort": reasoning_effort,
        "reasoning_summary": "detailed",
        "stable_prompt_cache": True,
    }
    signature = inspect.signature(function)
    kwargs: dict[str, Any] = {}
    parameters = list(signature.parameters.values())
    for parameter in parameters[1:]:
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            continue
        if parameter.name in values:
            kwargs[parameter.name] = values[parameter.name]
        elif parameter.default is parameter.empty:
            raise RuntimeError(
                "unsupported enable_litellm_provider_patch parameter "
                f"{parameter.name!r} in current Claude harness"
            )
    result = function(env, **kwargs)
    return result if isinstance(result, dict) else env


@dataclass
class ProviderGateway:
    provider: str
    backend_id: str
    model: str
    upstream_model: str
    reasoning_effort: str
    native_video_upload: bool
    native_video_strategy: str
    manifest_path: Path
    api_io_path: Path
    litellm_log_path: Path
    capture_log_path: Path
    transform_audit_path: Path
    clean_codex: bool
    responses_proxy_path: Path
    base_url: str
    litellm_process: Any
    capture_process: Any
    _closed: bool = False

    @property
    def codex_env(self) -> dict[str, str]:
        return {
            "CODEX_EVAL_PROVIDER_BASE_URL": self.base_url,
            "CODEX_EVAL_PROVIDER_NAME": self.provider,
            "CODEX_EVAL_PROVIDER_MODEL": self.model,
            "CODEX_EVAL_PROVIDER_BACKEND": self.backend_id,
            "CODEX_EVAL_NATIVE_VIDEO_UPLOAD": "1" if self.native_video_upload else "0",
            "CODEX_EVAL_NATIVE_VIDEO_MANIFEST": str(self.manifest_path),
            "WEB_META_EVAL_PROXY_KEY": MASTER_KEY,
        }

    @property
    def metadata(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "backend": self.backend_id,
            "model": self.model,
            "upstream_model": self.upstream_model,
            "reasoning_effort": self.reasoning_effort,
            "native_video_upload": self.native_video_upload,
            "native_video_strategy": self.native_video_strategy,
            "native_video_manifest": str(self.manifest_path),
            "api_io": str(self.api_io_path),
            "litellm_log": str(self.litellm_log_path),
            "capture_log": str(self.capture_log_path),
            "transform_audit": str(self.transform_audit_path),
            "clean_codex": self.clean_codex,
            "responses_proxy": str(self.responses_proxy_path),
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for process in (self.capture_process, self.litellm_process):
            try:
                claude_runtime.stop_subprocess(process)
            except Exception:
                pass


def start_provider_gateway(
    provider_name: str, run_dir: Path, manifest_path: Path
) -> ProviderGateway:
    provider = canonical_provider(provider_name)
    spec = PROVIDERS[provider]
    clean_codex = os.environ.get("CODEX_EVAL_CLEAN_MODE", "0") == "1"
    responses_proxy = CLEAN_RESPONSES_PROXY if clean_codex else RESPONSES_PROXY
    load_provider_secrets()
    backend = dict(claude_runtime.MODEL_BACKENDS[spec.backend_id])
    upstream_model = str(backend.get("model") or spec.model)
    model = spec.backend_id
    reasoning_effort = str(backend.get("reasoning_effort") or spec.reasoning_effort)
    native_video = bool(claude_runtime.supports_native_video_upload(backend))
    strategy = str(claude_runtime.native_video_strategy_for_backend(backend))
    key_name = str(backend.get("api_key_env") or backend.get("env") or "")
    if key_name and not os.environ.get(key_name):
        raise RuntimeError(f"missing provider credential {key_name} for {provider}")

    gateway_dir = run_dir / "provider_gateway"
    gateway_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    config_path = gateway_dir / "litellm_config.yaml"
    litellm_log = gateway_dir / "litellm.log"
    capture_log = gateway_dir / "capture_proxy.log"
    transform_audit = gateway_dir / "provider_transform_audit.jsonl"
    api_io_path = gateway_dir / f"api_io_{provider}.jsonl"
    claude_runtime.write_litellm_config(config_path, backend)

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(PATCH_DIR), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    env.update(
        {
            "WEB_META_EVAL_NATIVE_VIDEO_UPLOAD": "1" if native_video else "0",
            "WEB_META_EVAL_NATIVE_VIDEO_MANIFEST": str(manifest_path),
            "WEB_META_EVAL_NATIVE_VIDEO_STRATEGY": strategy,
            "WEB_META_EVAL_NATIVE_VIDEO_MODEL": upstream_model,
            "WEB_META_EVAL_NATIVE_VIDEO_API_BASE": str(backend.get("base_url") or ""),
            "WEB_META_EVAL_NATIVE_VIDEO_API_KEY": os.environ.get(key_name, ""),
            "WEB_META_EVAL_STABLE_PROMPT_CACHE": "1",
            "WEB_META_EVAL_FORCE_RESPONSES_TO_CHAT": "1",
            "WEB_META_EVAL_TRANSFORM_AUDIT": str(transform_audit),
            "WEB_META_EVAL_REASONING_EFFORT": reasoning_effort,
            "WEB_META_EVAL_REASONING_SUMMARY": "detailed",
            "WEB_META_EVAL_REASONING_SPLIT": "1"
            if spec.backend_id == "minimax_m3"
            else "0",
            # TeamRouter cache priming issues a separate inference request.
            # Clean Codex must preserve a one-request/one-response agent loop.
            "WEB_META_EVAL_TEAMROUTER_OPENAI_CACHE": "1"
            if spec.backend_id == "teamrouter_gemini36_flash" and not clean_codex
            else "0",
        }
    )
    env = _enable_existing_patch(
        env,
        backend_id=spec.backend_id,
        backend=backend,
        manifest_path=manifest_path,
        strategy=strategy,
        native_video=native_video,
        reasoning_effort=reasoning_effort,
    )

    upstream_port = _free_port()
    client_port = _free_port()
    litellm_process = claude_runtime.start_litellm_proxy(
        config_path, upstream_port, litellm_log, env
    )
    capture_process = None
    try:
        _wait_for_gateway(litellm_process, upstream_port, litellm_log)
        capture_stream = capture_log.open("w", encoding="utf-8")
        capture_process = subprocess.Popen(
            [
                sys.executable,
                str(responses_proxy),
                "--port",
                str(client_port),
                "--upstream",
                f"http://127.0.0.1:{upstream_port}",
                "--log",
                str(api_io_path),
            ],
            env=env,
            stdout=capture_stream,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        _wait_for_gateway(capture_process, client_port, capture_log)
    except Exception:
        if capture_process is not None:
            claude_runtime.stop_subprocess(capture_process)
        claude_runtime.stop_subprocess(litellm_process)
        raise

    gateway = ProviderGateway(
        provider=provider,
        backend_id=spec.backend_id,
        model=model,
        upstream_model=upstream_model,
        reasoning_effort=reasoning_effort,
        native_video_upload=native_video,
        native_video_strategy=strategy,
        manifest_path=manifest_path,
        api_io_path=api_io_path,
        litellm_log_path=litellm_log,
        capture_log_path=capture_log,
        transform_audit_path=transform_audit,
        clean_codex=clean_codex,
        responses_proxy_path=responses_proxy,
        base_url=f"http://127.0.0.1:{client_port}/v1",
        litellm_process=litellm_process,
        capture_process=capture_process,
    )
    atexit.register(gateway.close)
    return gateway
