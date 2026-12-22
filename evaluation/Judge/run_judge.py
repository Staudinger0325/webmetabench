#!/usr/bin/env python3
"""Concurrent, resumable Judge-model runner for the shared Judge input format."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai import OpenAI
from tqdm import tqdm


JUDGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = JUDGE_DIR.parent
PROMPT_PATHS = {
    "strict": JUDGE_DIR / "prompts" / "single_defect_strict.md",
    "lenient": JUDGE_DIR / "prompts" / "single_defect_lenient.md",
    "gvra": JUDGE_DIR / "prompts" / "gold_video_replay.md",
    "multi_defect": JUDGE_DIR / "prompts" / "multi_defect_dice_lenient_en.md",
}
SCHEMA_PATHS = {
    "strict": JUDGE_DIR / "verdict_schema.json",
    "lenient": JUDGE_DIR / "verdict_schema.json",
    "gvra": JUDGE_DIR / "verdict_schema.json",
    "multi_defect": JUDGE_DIR / "multi_defect_schema.json",
}
DEFAULT_SECRET_FILES = (
    REPO_ROOT / ".secrets" / "model_api.env",
    REPO_ROOT / "ClaudeCodeWebAgentHarness" / ".secrets" / "model_api.env",
)

GENERIC_FINAL_REMINDER = (
    "Before output, reapply the system rubric in its stated priority order and derive the verdict "
    "mechanically. Do not replace a required target match with a same-component guess."
)
GVRA_FINAL_REMINDER = (
    "Derive the binary verdict mechanically. A concrete directional observation of the target failure "
    "counts even when the report later hedges or says no definitive violation. However, return INCORRECT "
    "if the report reverses which channels continue versus stop, denies a prerequisite or recovery phase "
    "that the gold explicitly preserves, substitutes total failure for a downstream partial-state defect, "
    "infers unobserved dynamics from a visual proxy, confuses no transition with an instantaneous successful "
    "toggle, or confuses wrong-direction motion with no displacement. Checklist-ID mismatch alone is not "
    "disqualifying when the behavior matches. An extra claim that reverses a preserved part of the same "
    "observation is not unrelated and always invalidates the match."
    " For motion, timing, physics, and staged visibility, require the same discriminating observable: "
    "trigger, temporal phase, affected subcomponent, direction or topology, reveal order, and final state. "
    "A shared component or broad behavior family alone is insufficient."
)
LENIENT_FINAL_REMINDER = (
    "Before output, apply HIGHEST-PRIORITY BOUNDARY OVERRIDES before every later rule. "
    "Do not reinterpret a binding boundary: distinguish an available input whose generated output "
    "is absent (MATCH) from an absent tool/control (BLOCKED). Planetary orbital motion frozen after "
    "return is MATCH whether a subset freezes after a normal return or every planet stops after an "
    "interrupted return because displayed speed became zero; for that case do not set a preserved "
    "contradiction. In contrast, horizontal versus vertical drag and door-handle hover versus door-panel "
    "hover/click are independent channels: if gold preserves one and the model says it also fails, set "
    "preserved_contradiction=true. This check is mechanical: in particular, if gold says section scrolling "
    "works while highlighting is stale, but the model says scrolling is wrong as well, preserved_contradiction "
    "must be true even though it found the highlight failure. Treat a visible target plus attempted input plus a directional "
    "likely-failure statement as MATCH. Count every affirmative additional defect even under PARTIAL, "
    "UNMET, discrepancy, issue, or summary headings; more than four makes the verdict INCORRECT. "
    "Then derive the JSON fields and verdict mechanically."
)
MULTI_DEFECT_FINAL_REMINDER = (
    "Atomize only affirmative defect claims, deduplicate repeated phenomena, match every fixed gold item "
    "at most once, and count every distinct unmatched affirmative claim once. Bare untested or unverifiable "
    "statements are non-scoring. Omitted exact triggers and coarse animation descriptions may match the same "
    "target failure, but a different failed channel or a contradiction of a gold-preserved recovery phase may not. "
    "Use the exact schema field names and recompute TP, FP, FN, and Dice from the output arrays before returning JSON."
)


class JudgeRunError(RuntimeError):
    pass


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    raw = value if isinstance(value, str) else canonical_json(value)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def final_reminder(system_prompt: str) -> str:
    if "MULTI-DEFECT" in system_prompt:
        return MULTI_DEFECT_FINAL_REMINDER
    if "single-defect gold-video-replay" in system_prompt:
        return GVRA_FINAL_REMINDER
    if "HIGHEST-PRIORITY BOUNDARY OVERRIDES" in system_prompt:
        return LENIENT_FINAL_REMINDER
    return GENERIC_FINAL_REMINDER


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return (cleaned or digest(value)[:16])[:180]


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".{os.getpid()}.{threading.get_ident()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key and value:
            os.environ.setdefault(key, value)


def load_secrets() -> None:
    for path in DEFAULT_SECRET_FILES:
        load_env_file(path)


def load_json_or_jsonl(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    value = json.loads(text)
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("items", "answers", "samples", "manifest"):
            if isinstance(value.get(key), list):
                return value[key]
    raise JudgeRunError(f"Manifest must be a JSON list, JSONL, or contain a recognized list: {path}")


def resolve_input_path(reference: str, manifest_path: Path) -> Path:
    path = Path(reference).expanduser()
    candidates = [path] if path.is_absolute() else [REPO_ROOT / path, manifest_path.parent / path]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise JudgeRunError(f"Judge input file not found: {reference}")


def normalize_input(
    row: dict[str, Any], manifest_path: Path, index: int, multi_defect: bool = False
) -> dict[str, Any]:
    source = row
    if isinstance(row.get("input"), str):
        source = json.loads(resolve_input_path(row["input"], manifest_path).read_text(encoding="utf-8"))

    answer = source.get("answer") if isinstance(source.get("answer"), dict) else {}
    model_final_answer = source.get("model_final_answer")
    if model_final_answer is None:
        model_final_answer = answer.get("model_final_answer")

    gold_key = "gold_answers" if multi_defect else "gold_answer"
    missing = [key for key in ("checklist", gold_key) if source.get(key) is None]
    if model_final_answer is None:
        missing.append("model_final_answer")
    if missing:
        raise JudgeRunError(f"Manifest item {index} is missing: {', '.join(missing)}")

    judge_id = str(source.get("judge_id") or row.get("judge_id") or f"J{index + 1:06d}")
    sample_id = str(source.get("sample_id") or row.get("sample_id") or judge_id)
    answer_id = str(answer.get("answer_id") or row.get("answer_id") or "answer")
    if multi_defect:
        gold_answers = source["gold_answers"]
        if not isinstance(gold_answers, list):
            raise JudgeRunError(f"Manifest item {index} gold_answers must be a list")
        gold_count = int(source.get("gold_answer_count", len(gold_answers)))
        if gold_count != len(gold_answers):
            raise JudgeRunError(
                f"Manifest item {index} gold_answer_count={gold_count} but has {len(gold_answers)} items"
            )
        payload = {
            "checklist": source["checklist"],
            "gold_answer_count": gold_count,
            "gold_answers": gold_answers,
            "model_final_answer": str(model_final_answer),
        }
    else:
        payload = {
            "checklist": source["checklist"],
            "gold_answer": source["gold_answer"],
            "model_final_answer": str(model_final_answer),
        }
    return {
        "judge_id": judge_id,
        "sample_id": sample_id,
        "answer_id": answer_id,
        "payload": payload,
    }


def extract_json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    candidates = [stripped]
    candidates.extend(
        re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
    )
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            value = json.loads(candidate)
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    for offset, char in enumerate(stripped):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(stripped[offset:])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            continue
    raise JudgeRunError("Judge response did not contain a JSON object")


def parse_verdict(text: str) -> str:
    value = extract_json_object(text)
    verdict = str(value.get("verdict", "")).upper()
    if verdict not in {"CORRECT", "INCORRECT"}:
        raise JudgeRunError(f"Invalid Judge verdict: {value.get('verdict')!r}")
    return verdict


def parse_multi_defect_score(text: str, payload: dict[str, Any]) -> dict[str, Any]:
    value = extract_json_object(text)
    gold_answers = payload["gold_answers"]
    expected_ids = [str(item["gold_answer_id"]) for item in gold_answers]
    gold_results = value.get("gold_results")
    model_claims = value.get("model_claims")
    # Some OpenAI-compatible endpoints accept a response schema but do not enforce it.
    # Normalize their compact, semantically equivalent shape before validation.
    if not isinstance(gold_results, list) and isinstance(value.get("gold_matches"), list):
        compact_matches = {
            str(item.get("gold_answer_id")): item
            for item in value["gold_matches"]
            if isinstance(item, dict)
        }
        gold_results = []
        linked_claims: dict[str, list[str]] = {}
        for gold in gold_answers:
            gold_id = str(gold["gold_answer_id"])
            compact = compact_matches.get(gold_id, {})
            relation = str(compact.get("target_relation") or compact.get("relation") or "NO_FINDING").upper()
            if relation in {"MISS", "MISSED", "MISSING", "OMITTED"}:
                relation = "NO_FINDING"
            linked = compact.get("matched_model_claim_ids")
            if not isinstance(linked, list):
                one = compact.get("linked_claim_id") or compact.get("model_claim_id")
                linked = [one] if one else []
            linked = [str(item) for item in linked]
            for claim_id in linked:
                linked_claims.setdefault(claim_id, []).append(gold_id)
            gold_results.append(
                {
                    "gold_answer_id": gold_id,
                    "checklist_id": str(gold.get("checklist_id", "")),
                    "target_relation": relation,
                    "matched_model_claim_ids": linked,
                    "rationale": str(compact.get("rationale", "normalized compact Judge output")),
                }
            )
        compact_claims = value.get("model_claims")
        if isinstance(compact_claims, list):
            model_claims = []
            for index, compact in enumerate(compact_claims, 1):
                if not isinstance(compact, dict):
                    continue
                claim_id = str(compact.get("model_claim_id") or compact.get("id") or f"M{index}")
                matched_ids = linked_claims.get(claim_id, [])
                model_claims.append(
                    {
                        "model_claim_id": claim_id,
                        "checklist_id": compact.get("checklist_id"),
                        "claim": str(compact.get("claim") or compact.get("text") or ""),
                        "classification": str(
                            compact.get("classification")
                            or ("MATCHED_GOLD" if matched_ids else "FALSE_POSITIVE")
                        ).upper(),
                        "matched_gold_answer_ids": matched_ids,
                        "rationale": str(compact.get("rationale", "normalized compact Judge output")),
                    }
                )
        value = dict(value)
        value["gold_results"] = gold_results
        value["model_claims"] = model_claims
    if not isinstance(gold_results, list) or not isinstance(model_claims, list):
        raise JudgeRunError("Multi-defect response must contain gold_results and model_claims arrays")

    actual_ids = [str(item.get("gold_answer_id")) for item in gold_results if isinstance(item, dict)]
    if actual_ids != expected_ids:
        raise JudgeRunError(f"gold_results IDs/order mismatch: expected {expected_ids}, got {actual_ids}")
    claim_ids = [str(item.get("model_claim_id")) for item in model_claims if isinstance(item, dict)]
    if len(claim_ids) != len(model_claims) or len(set(claim_ids)) != len(claim_ids):
        raise JudgeRunError("model_claim_ids must be present and unique")

    valid_relations = {"MATCH", "BLOCKED", "DIFFERENT", "NO_FINDING"}
    for item in gold_results:
        if str(item.get("target_relation")) not in valid_relations:
            raise JudgeRunError(f"Invalid target_relation: {item.get('target_relation')!r}")
    valid_classes = {"MATCHED_GOLD", "FALSE_POSITIVE", "DUPLICATE", "NON_SCORING"}
    for item in model_claims:
        classification = str(item.get("classification", "")).upper()
        if classification not in valid_classes:
            matched_ids = item.get("matched_gold_answer_ids")
            item["classification"] = (
                "MATCHED_GOLD" if isinstance(matched_ids, list) and matched_ids else "FALSE_POSITIVE"
            )

    gold_count = len(expected_ids)
    matched = sum(str(item["target_relation"]) == "MATCH" for item in gold_results)
    missed = gold_count - matched
    wrong = sum(str(item["classification"]) == "FALSE_POSITIVE" for item in model_claims)
    numerator = 2 * matched
    denominator = numerator + wrong + missed
    dice = 1.0 if denominator == 0 else round(numerator / denominator, 6)
    reported = {
        key: value.get(key)
        for key in (
            "gold_answer_count",
            "matched_gold_answer_count",
            "missed_gold_answer_count",
            "wrong_answer_count",
            "dice_numerator",
            "dice_denominator",
            "dice_score",
        )
    }
    normalized = dict(value)
    normalized.update(
        {
            "gold_answer_count": gold_count,
            "matched_gold_answer_count": matched,
            "missed_gold_answer_count": missed,
            "wrong_answer_count": wrong,
            "dice_numerator": numerator,
            "dice_denominator": denominator,
            "dice_score": dice,
            "judge_reported_counts": reported,
        }
    )
    return normalized


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                chunks.append(item["text"])
        return "\n".join(chunks)
    return str(content or "")


def normalized_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    usage = usage or {}
    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (input_tokens + output_tokens))
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    cached_tokens = int(details.get("cached_tokens") or details.get("cache_read_input_tokens") or 0) if isinstance(details, dict) else 0
    cached_tokens = int(usage.get("cached_input_tokens") or cached_tokens)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cached_input_tokens": cached_tokens,
    }


@dataclass
class ProviderResponse:
    text: str
    reasoning: str
    usage: dict[str, Any]
    trace: list[dict[str, Any]]


class OpenAIChatProvider:
    def __init__(self, config: dict[str, Any], request_timeout: float):
        key = next((os.environ.get(name) for name in config["api_key_env"] if os.environ.get(name)), None)
        if not key:
            raise JudgeRunError(f"Missing API key; expected one of: {', '.join(config['api_key_env'])}")
        self.config = config
        self.client = OpenAI(api_key=key, base_url=config["base_url"], timeout=request_timeout)

    def run(
        self, system_prompt: str, payload: dict[str, Any], output_schema: Path
    ) -> ProviderResponse:
        response = self.client.chat.completions.create(
            model=self.config["model"],
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=2)},
                {"role": "user", "content": final_reminder(system_prompt)},
            ],
            max_tokens=int(self.config.get("max_tokens", 4096)),
            temperature=float(self.config.get("temperature", 0)),
        )
        message = response.choices[0].message
        extra = getattr(message, "model_extra", None) or {}
        reasoning = getattr(message, "reasoning_content", None) or extra.get("reasoning_content") or ""
        usage = response.usage.model_dump(exclude_none=True) if response.usage else {}
        return ProviderResponse(
            text=message_text(message.content),
            reasoning=message_text(reasoning),
            usage=usage,
            trace=[],
        )


def discover_codex() -> str:
    candidates = [
        os.environ.get("CODEX_BIN"),
        shutil.which("codex"),
        "/Applications/Codex.app/Contents/Resources/codex",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise JudgeRunError("Codex CLI was not found; set CODEX_BIN")


class CodexCliProvider:
    def __init__(self, config: dict[str, Any], request_timeout: float):
        self.config = config
        self.timeout = float(config.get("timeout_seconds") or request_timeout)
        self.codex = discover_codex()
        default_home = REPO_ROOT / "CodexProEval" / ".state" / "codex-home"
        self.codex_home = Path(os.environ.get("JUDGE_CODEX_HOME") or default_home).expanduser().resolve()
        if not self.codex_home.is_dir():
            raise JudgeRunError(f"Codex login home not found: {self.codex_home}")
        self.state_dir = JUDGE_DIR / ".state" / "codex"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def run(
        self, system_prompt: str, payload: dict[str, Any], output_schema: Path
    ) -> ProviderResponse:
        combined_prompt = (
            system_prompt.rstrip()
            + "\n\nJUDGE INPUT DATA\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)
            + "\n\nFINAL DECISION REMINDER\n"
            + final_reminder(system_prompt)
        )
        with tempfile.TemporaryDirectory(prefix="judge_", dir=self.state_dir) as temporary:
            workspace = Path(temporary)
            final_path = workspace / "final.json"
            command = [
                self.codex,
                "exec",
                "--json",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "-C",
                str(workspace),
                "-m",
                self.config["model"],
                "--output-schema",
                str(output_schema),
                "-o",
                str(final_path),
                "-",
            ]
            environment = os.environ.copy()
            environment["CODEX_HOME"] = str(self.codex_home)
            completed = subprocess.run(
                command,
                input=combined_prompt,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
                timeout=self.timeout,
                check=False,
            )
            trace = []
            for line in completed.stdout.splitlines():
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        trace.append(event)
                except json.JSONDecodeError:
                    continue
            if completed.returncode != 0:
                detail = completed.stderr.strip() or completed.stdout.strip()
                raise JudgeRunError(f"Codex exited {completed.returncode}: {detail[-2000:]}")
            if not final_path.is_file():
                raise JudgeRunError("Codex completed without a final output file")
            final_text = final_path.read_text(encoding="utf-8")
            usage = {}
            reasoning_parts = []
            for event in trace:
                if event.get("type") == "thread.completed" and isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                if item.get("type") == "reasoning" and isinstance(item.get("text"), str):
                    reasoning_parts.append(item["text"])
            return ProviderResponse(final_text, "\n".join(reasoning_parts), usage, trace)


def retryable_message(error: BaseException) -> bool:
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        return status == 429 or status >= 500
    text = str(error).lower()
    markers = ("timeout", "timed out", "connection", "temporar", "rate limit", "429", "502", "503", "504")
    return any(marker in text for marker in markers)


def run_with_retries(callable_run: Any, max_retries: int) -> tuple[ProviderResponse, int]:
    attempts = 0
    while True:
        attempts += 1
        try:
            return callable_run(), attempts
        except Exception as error:
            if attempts > max_retries or not retryable_message(error):
                raise
            time.sleep(min(16.0, 2.0 ** (attempts - 1)))


def result_is_current(path: Path, provider_id: str, model: str, prompt_hash: str, input_hash: str) -> bool:
    if not path.is_file():
        return False
    try:
        prior = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return (
        prior.get("status") == "completed"
        and prior.get("provider") == provider_id
        and prior.get("model") == model
        and prior.get("prompt_sha256") == prompt_hash
        and prior.get("input_sha256") == input_hash
    )


def main() -> int:
    model_configs = json.loads((JUDGE_DIR / "models.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", required=True, choices=sorted(model_configs))
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument(
        "--prompt-version",
        choices=("strict", "lenient", "gvra", "multi_defect", "both"),
        default="both",
    )
    parser.add_argument("--concurrency", type=int)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--output-root", type=Path, default=JUDGE_DIR / "results")
    parser.add_argument("--model", help="Override the configured provider model ID")
    parser.add_argument("--max-output-tokens", type=int)
    parser.add_argument("--max-retries", type=int, default=4)
    parser.add_argument("--request-timeout", type=float, default=3600.0)
    parser.add_argument("--rerun", action="store_true")
    args = parser.parse_args()

    if args.concurrency is not None and args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    manifest_path = args.manifest.expanduser().resolve()
    rows = load_json_or_jsonl(manifest_path)
    if args.limit:
        rows = rows[: args.limit]
    is_multi_defect = args.prompt_version == "multi_defect"
    inputs = [
        normalize_input(row, manifest_path, index, multi_defect=is_multi_defect)
        for index, row in enumerate(rows)
    ]
    prompt_versions = ["strict", "lenient"] if args.prompt_version == "both" else [args.prompt_version]
    prompts = {version: PROMPT_PATHS[version].read_text(encoding="utf-8") for version in prompt_versions}

    load_secrets()
    provider_config = dict(model_configs[args.provider])
    if args.model:
        provider_config["model"] = args.model
    if args.max_output_tokens:
        provider_config["max_tokens"] = args.max_output_tokens
    elif is_multi_defect:
        provider_config["max_tokens"] = max(int(provider_config.get("max_tokens", 4096)), 16384)
    concurrency = args.concurrency or int(provider_config["default_concurrency"])
    provider = (
        OpenAIChatProvider(provider_config, args.request_timeout)
        if provider_config["kind"] == "openai_chat"
        else CodexCliProvider(provider_config, args.request_timeout)
    )

    output_root = args.output_root.expanduser().resolve()
    tasks = []
    skipped = 0
    expected_paths: dict[str, list[Path]] = {version: [] for version in prompt_versions}
    for item in inputs:
        input_hash = digest(item["payload"])
        identity = safe_name(f"{item['judge_id']}__{item['sample_id']}__{item['answer_id']}")
        for version in prompt_versions:
            prompt_hash = digest(
                {
                    "system_prompt": prompts[version],
                    "final_reminder": final_reminder(prompts[version]),
                }
            )
            output_path = output_root / args.provider / version / f"{identity}.json"
            expected_paths[version].append(output_path)
            if not args.rerun and result_is_current(
                output_path, args.provider, provider_config["model"], prompt_hash, input_hash
            ):
                skipped += 1
                continue
            tasks.append((item, version, prompts[version], prompt_hash, input_hash, output_path))

    totals = {"completed": 0, "failed": 0, "skipped": skipped}
    usage_totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cached_input_tokens": 0}

    def execute(task: tuple[Any, ...]) -> dict[str, Any]:
        item, version, prompt, prompt_hash, input_hash, output_path = task
        started = time.time()
        response = None
        try:
            response, attempts = run_with_retries(
                lambda: provider.run(prompt, item["payload"], SCHEMA_PATHS[version]), args.max_retries
            )
            multi_score = (
                parse_multi_defect_score(response.text, item["payload"])
                if version == "multi_defect"
                else None
            )
            verdict = None if multi_score is not None else parse_verdict(response.text)
            usage = normalized_usage(response.usage)
            result = {
                "status": "completed",
                "provider": args.provider,
                "model": provider_config["model"],
                "prompt_version": version,
                "prompt_sha256": prompt_hash,
                "input_sha256": input_hash,
                "judge_id": item["judge_id"],
                "sample_id": item["sample_id"],
                "answer_id": item["answer_id"],
                "raw_response": response.text,
                "reasoning_summary": response.reasoning,
                "usage": usage,
                "provider_usage": response.usage,
                "agent_trace": response.trace,
                "attempts": attempts,
                "latency_seconds": round(time.time() - started, 3),
                "completed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            if multi_score is None:
                result["verdict"] = verdict
            else:
                result["multi_defect_score"] = multi_score
            atomic_json(output_path, result)
            return result
        except Exception as error:
            result = {
                "status": "failed",
                "provider": args.provider,
                "model": provider_config["model"],
                "prompt_version": version,
                "prompt_sha256": prompt_hash,
                "input_sha256": input_hash,
                "judge_id": item["judge_id"],
                "sample_id": item["sample_id"],
                "answer_id": item["answer_id"],
                "error_type": type(error).__name__,
                "error": str(error),
                "raw_response": response.text if response is not None else None,
                "reasoning_summary": response.reasoning if response is not None else None,
                "provider_usage": response.usage if response is not None else None,
                "agent_trace": response.trace if response is not None else None,
                "latency_seconds": round(time.time() - started, 3),
                "completed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            atomic_json(output_path, result)
            return result

    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(execute, task) for task in tasks]
        with tqdm(total=len(tasks), desc=f"Judge {args.provider}", unit="judgment", dynamic_ncols=True) as progress:
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                totals[result["status"]] += 1
                if result["status"] == "completed":
                    for key, value in result["usage"].items():
                        usage_totals[key] += int(value)
                progress.set_postfix(ok=totals["completed"], failed=totals["failed"], skipped=totals["skipped"])
                progress.update(1)

    score_summary: dict[str, Any] = {}
    for version, paths in expected_paths.items():
        completed_results = []
        for path in paths:
            if not path.is_file():
                continue
            result = json.loads(path.read_text(encoding="utf-8"))
            if result.get("status") == "completed":
                completed_results.append(result)
        if version == "multi_defect":
            scores = [item["multi_defect_score"] for item in completed_results]
            tp = sum(int(item["matched_gold_answer_count"]) for item in scores)
            fp = sum(int(item["wrong_answer_count"]) for item in scores)
            fn = sum(int(item["missed_gold_answer_count"]) for item in scores)
            micro_denominator = 2 * tp + fp + fn
            score_summary[version] = {
                "scoreable": len(scores),
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "macro_dice": (
                    round(sum(float(item["dice_score"]) for item in scores) / len(scores), 6)
                    if scores
                    else 0.0
                ),
                "micro_dice": round((2 * tp) / micro_denominator, 6) if micro_denominator else 1.0,
            }
        else:
            verdicts = [item.get("verdict") for item in completed_results]
            score_summary[version] = {
                "scoreable": len(verdicts),
                "correct": verdicts.count("CORRECT"),
                "incorrect": verdicts.count("INCORRECT"),
                "accuracy": (
                    round(verdicts.count("CORRECT") / len(verdicts), 6) if verdicts else 0.0
                ),
            }

    summary = {
        "provider": args.provider,
        "model": provider_config["model"],
        "manifest": str(manifest_path),
        "prompt_versions": prompt_versions,
        "concurrency": concurrency,
        "counts": totals,
        "usage": usage_totals,
        "scores": score_summary,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    atomic_json(output_root / args.provider / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted; completed outputs remain resumable.", file=sys.stderr)
        raise SystemExit(130)
