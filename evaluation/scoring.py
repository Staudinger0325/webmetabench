"""Collect final answers only, and invoke the corresponding original Judge."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

from bridge import DATA, HERE, beneath, checklist, dump, indexed, load, samples


def answer(config, sid):
    root = beneath(HERE, config["results"])
    if config["harness"] == "claude-code":
        provider = config["provider"]
        prefix = f"{config['name']}_{sid}_current"
        candidates = [root / sub / f"result_{provider}.json"
                      for sub in (prefix, f"{prefix}_{provider}")]
        records = [load(p) for p in candidates if p.is_file()]
        if len(records) > 1:
            raise ValueError("Ambiguous Claude Code results for " + sid)
        if not records:
            return ""
        result = records[0]
        if result.get("returncode") != 0 or result.get("failure_type"):
            return ""
        return (result.get("final_text") or "").strip()
    folder = root / sid
    final = folder / "final.txt"
    if not final.is_file() or not (folder / "result.json").is_file():
        return ""
    result = load(folder / "result.json")
    if config["task"].startswith("gold-video"):
        if result.get("sample_id") != sid or result.get("status") != "completed":
            return ""
    elif (result.get("return_code") != 0 or result.get("timed_out")
          or result.get("interrupted") or not result.get("final_output_present")):
        return ""
    return final.read_text(encoding="utf-8").strip()


def gold(item):
    return {"checklist_id": item["requirement_id"], "description": item["description_en"]}


def score(args, out: Path):
    run = load(out / "run.json")
    multi = run["task"] == "multi"
    split = "multi_defect" if multi else "single_defect"
    version = "multi_defect" if multi else ("gvra" if run["task"].startswith("gold-video") else "lenient")
    annotations = indexed(load(DATA / "annotations" / f"{split}.json")["samples"])
    rows = samples(run["task"], run["ids"])
    if run["name"] != args.name or [r["sample_id"] for r in rows] != run["ids"]:
        raise ValueError("Run and public sample IDs disagree")
    if args.provider not in load(HERE / "Judge/models.json"):
        raise ValueError("Unknown judge provider")
    batch, missing = [], []
    missed_targets = 0
    for i, row in enumerate(rows):
        sid = row["sample_id"]
        if hashlib.sha256(row["prompt"].encode()).hexdigest() != run["prompt_hashes"][sid]:
            raise ValueError(f"Public prompt changed since evaluation: {sid}")
        label = annotations[sid]
        count = int(label["target_count"]) if multi else 1
        if multi and (count < 1 or count != len(label["targets"])):
            raise ValueError(f"Invalid target count for {sid}")
        report = answer(run, sid)
        if not report:
            missing.append(sid)
            missed_targets += count
            continue
        items = checklist(row["prompt"])
        gold_items = label["targets"] if multi else [label]
        if any(t["requirement_id"] not in {item["id"] for item in items} for t in gold_items):
            raise ValueError(f"Unknown target requirement in {sid}")
        entry = {"sample_id": sid, "judge_id": f"J{i + 1:04d}",
                 "answer_id": args.name, "model_final_answer": report}
        if multi:
            # The original multi-defect bundle passes the full prompt. Never
            # collapse targets by R number: two faults may share a requirement.
            entry.update(checklist=row["prompt"], gold_answer_count=count,
                         gold_answers=[dict(gold(t), gold_answer_id=f"G{n}")
                                       for n, t in enumerate(gold_items, 1)])
        else:
            entry.update(checklist=items, gold_answer=gold(label))
        batch.append(entry)

    # Keep old verdicts out of a new selection even when the run was resumed.
    work = out / "scoring" / args.provider
    manifest = work / "input.json"
    dump(work / "missing.json", missing)
    dump(manifest, {"items": batch})
    if missing and not args.count_missing:
        raise SystemExit(f"{len(missing)} missing final answers. Resume the run or explicitly "
                         f"use --count-missing. See {work / 'missing.json'}")
    if not batch:
        raise SystemExit("No scoreable answers; not reporting an all-zero experiment")
    target = work / "judge"
    cmd = [sys.executable, HERE / "Judge/run_judge.py", "--manifest", manifest,
           "--provider", args.provider, "--prompt-version", version,
           "--output-root", target, "--concurrency", str(args.concurrency)]
    done = subprocess.run(cmd, cwd=HERE)
    if done.returncode:
        raise SystemExit("Judge process failed; resume it before reporting metrics")

    sys.path.insert(0, str(HERE / "Judge"))
    from run_judge import safe_name
    outcomes = []
    for entry in batch:
        identity = safe_name(f"{entry['judge_id']}__{entry['sample_id']}__{entry['answer_id']}")
        result = load(target / args.provider / version / f"{identity}.json")
        if (result.get("status") != "completed" or result.get("sample_id") != entry["sample_id"]
                or result.get("answer_id") != args.name or result.get("prompt_version") != version):
            raise SystemExit("Incomplete or stale Judge output; retry scoring, not inference")
        outcomes.append(result)

    total = len(rows)
    summary = {"run": args.name, "task": run["task"], "judge": args.provider, "rubric": version,
               "selected": total, "scored": len(outcomes), "missing_answers": len(missing)}
    if multi:
        scores = [r["multi_defect_score"] for r in outcomes]
        tp = sum(s["matched_gold_answer_count"] for s in scores)
        fp = sum(s["wrong_answer_count"] for s in scores)
        fn = missed_targets + sum(s["missed_gold_answer_count"] for s in scores)
        summary.update(
            tp=tp, fp=fp, fn=fn,
            macro_dice=sum(s["dice_score"] for s in scores) / total,
            macro_recall=sum(s["matched_gold_answer_count"] / s["gold_answer_count"]
                             for s in scores) / total,
            micro_dice=(2 * tp) / (2 * tp + fp + fn), micro_recall=tp / (tp + fn))
    else:
        hits = {r["sample_id"] for r in outcomes if r["verdict"] == "CORRECT"}
        stats = {}
        for sid in run["ids"]:
            rec = stats.setdefault(annotations[sid]["category"], dict(correct=0, total=0))
            rec["correct"] += int(sid in hits)
            rec["total"] += 1
            rec["accuracy"] = rec["correct"] / rec["total"]
        summary.update(correct=len(hits), accuracy=len(hits) / total, by_category=stats)
    dump(work / "scores.json", summary)
    print(json.dumps(summary, indent=2))
    return 0
