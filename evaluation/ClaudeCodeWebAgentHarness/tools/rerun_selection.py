#!/usr/bin/env python3
"""Build and consume auditable per-model incorrect-only rerun manifests."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


VALID_VERDICTS = {"CORRECT", "INCORRECT"}


def _resolved_answer_id(record: dict[str, Any]) -> str:
    answer_id = str(record.get("answer_id", "")).strip()
    judge_id = str(record.get("judge_id", "")).strip()
    if answer_id == "answer" and "::" in judge_id:
        tested_model_id = judge_id.split("::", 1)[0].strip()
        if tested_model_id:
            return tested_model_id
    return answer_id


def _record_order(record: dict[str, Any], path: Path) -> tuple[str, int]:
    timestamp = str(record.get("completed_at") or record.get("updated_at") or "")
    return timestamp, path.stat().st_mtime_ns


def collect_latest_verdicts(
    results_root: Path,
    *,
    judge_provider: str | None = None,
    prompt_version: str | None = None,
) -> dict[tuple[str, str], tuple[dict[str, Any], Path]]:
    latest: dict[tuple[str, str], tuple[dict[str, Any], Path]] = {}
    for path in sorted(results_root.rglob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        if judge_provider and record.get("provider") != judge_provider:
            continue
        if prompt_version and record.get("prompt_version") != prompt_version:
            continue
        if record.get("status") != "completed":
            continue
        verdict = str(record.get("verdict", "")).upper()
        answer_id = _resolved_answer_id(record)
        sample_id = str(record.get("sample_id", "")).strip()
        if verdict not in VALID_VERDICTS or not answer_id or not sample_id:
            continue
        key = (answer_id, sample_id)
        previous = latest.get(key)
        if previous is None or _record_order(record, path) > _record_order(*previous):
            latest[key] = (record, path)
    return latest


def build_manifest(
    results_root: Path,
    *,
    judge_provider: str | None = None,
    prompt_version: str | None = None,
) -> dict[str, Any]:
    latest = collect_latest_verdicts(
        results_root,
        judge_provider=judge_provider,
        prompt_version=prompt_version,
    )
    grouped: dict[str, dict[str, str]] = {}
    for (answer_id, sample_id), (record, _) in latest.items():
        grouped.setdefault(answer_id, {})[sample_id] = str(record["verdict"]).upper()

    models: dict[str, Any] = {}
    for answer_id, verdicts in sorted(grouped.items()):
        incorrect = sorted(
            sample_id for sample_id, verdict in verdicts.items() if verdict == "INCORRECT"
        )
        correct = sum(verdict == "CORRECT" for verdict in verdicts.values())
        models[answer_id] = {
            "judged_count": len(verdicts),
            "correct_count": correct,
            "incorrect_count": len(incorrect),
            "incorrect_sample_ids": incorrect,
        }

    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "selection_rule": "latest completed explicit INCORRECT verdict only",
        "judge_provider": judge_provider,
        "prompt_version": prompt_version,
        "source_results_root": str(results_root.resolve()),
        "models": models,
    }


def load_incorrect_sample_ids(manifest_path: Path, answer_id: str) -> set[str]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise ValueError(f"Unsupported rerun manifest schema: {manifest.get('schema_version')!r}")
    models = manifest.get("models")
    if not isinstance(models, dict) or answer_id not in models:
        available = ", ".join(sorted(models or {})) or "<none>"
        raise ValueError(
            f"answer_id {answer_id!r} is absent from {manifest_path}; available: {available}"
        )
    values = models[answer_id].get("incorrect_sample_ids")
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise ValueError(f"Invalid incorrect_sample_ids for {answer_id!r} in {manifest_path}")
    return set(values)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create an auditable per-model rerun manifest from individual Judge verdicts."
    )
    parser.add_argument("--results-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--judge-provider")
    parser.add_argument("--prompt-version")
    args = parser.parse_args()

    manifest = build_manifest(
        args.results_root.expanduser().resolve(),
        judge_provider=args.judge_provider,
        prompt_version=args.prompt_version,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {args.output} with {len(manifest['models'])} model selections")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
