"""Bridge the public release to the original per-harness input formats."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DATA = REPO / "dataset"
CLAUDE = HERE / "ClaudeCodeWebAgentHarness"
CODEX = HERE / "CodexProEval"
REPLAY = CLAUDE / "tools" / "gold_video_eval"
OUTPUTS = HERE / "outputs"


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def dump(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def identifier(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}", value):
        raise ValueError(f"Invalid identifier: {value!r}")
    return value


def indexed(rows):
    result = {}
    for row in rows:
        key = identifier(row["sample_id"])
        if key in result:
            raise ValueError(f"Duplicate sample ID: {key}")
        result[key] = row
    return result


def beneath(parent: Path, relative: str) -> Path:
    path = (parent / relative).resolve()
    if not path.is_relative_to(parent.resolve()):
        raise ValueError(f"Path outside {parent}: {relative}")
    return path


def samples(task: str, ids=None, limit=None):
    split = "multi_defect" if task == "multi" else "single_defect"
    table = indexed(load(DATA / f"{split}.json")["samples"])
    requested = set(ids or [])
    if requested - table.keys():
        raise ValueError(f"Unknown sample(s): {sorted(requested - table.keys())}")
    selected = [v for k, v in table.items() if not requested or k in requested][:limit]
    if not selected:
        raise ValueError("Empty selection")
    out = []
    for row in selected:
        path = beneath(REPO, row["prompt_file"])
        if not path.is_relative_to((DATA / "prompts").resolve()):
            raise ValueError(f"Expected a public prompt: {path}")
        prompt = path.read_text(encoding="utf-8")
        if "Acceptance checklist:" not in prompt:
            raise ValueError(f"No checklist in {path}")
        # Explicit field selection: never forward the raw dataset or its annotations.
        out.append(dict(sample_id=row["sample_id"], prompt=prompt,
                        project_id=row["project_id"], version=row["versions"]["defect"]))
    return out


def browser_manifest(rows, project_root: Path, workspace: Path, hosted: bool) -> Path:
    tasks = []
    for row in rows:
        sid = row["sample_id"]
        path = beneath(project_root, row["version"])
        if not (path / "index.html").is_file():
            raise FileNotFoundError(f"{sid}: {path}/index.html missing; download or build {row['project_id']}")
        if hosted:
            # Match the host export, without the old private 'defect' symlink.
            task = dict(sample_name=sid, path=str(path), single_version_path=True,
                        route="/", ready_path="/", ready_timeout=30,
                        width=1280, height=720, wait=5, prompt_override=row["prompt"],
                        start={"defect": ["python3", "-m", "http.server", "{port}",
                                          "--bind", "127.0.0.1"]})
        else:
            # Native Codex reads the public prompt, not Claude's launch instructions.
            task = dict(sample_id=sid, prompt=row["prompt"], defect_static_dir=str(path))
        tasks.append(task)
    manifest = workspace / "browser.json"
    dump(manifest, {"samples": tasks})
    return manifest


def video_manifest(rows, video_root: Path, workspace: Path):
    # Preserve the replay loader and its original event normalization. This is
    # only a file layout adapter: no transcoding, new recording or added events.
    actions = indexed(load(DATA / "gold_video_actions.json")["items"])
    dataset = workspace / "gold"
    videos = dataset / "videos"
    videos.mkdir(parents=True, exist_ok=True)
    items, prompts = [], []
    for row in rows:
        sid = row["sample_id"]
        source = beneath(video_root, f"{sid}.mp4")
        if not source.is_file() or source.stat().st_size == 0:
            raise FileNotFoundError(f"Missing Gold Video: {source}")
        link = videos / f"{sid}.mp4"
        if not link.is_symlink() and not link.exists():
            link.symlink_to(source)
        elif not link.is_symlink() or link.resolve() != source:
            raise FileExistsError(f"Refusing to redirect existing video: {link}")
        rec = actions[sid]
        dump(dataset / "trajectories" / f"{sid}.recording.json",
             {"recording_arguments": rec["recording_arguments"]})
        items.append(dict(sample_id=sid, project_id=row["project_id"], video_probe=rec["video_probe"]))
        prompts.append(dict(sample_id=sid, prompt=row["prompt"]))
    dump(dataset / "manifest.json", {"items": items})
    dump(workspace / "prompts.json", {"items": prompts})
    return dataset, workspace / "prompts.json"


def checklist(prompt: str):
    body = prompt.split("Acceptance checklist:", 1)[1]
    headings = list(re.finditer(r"^###\s+(R\d+)\s*[-:.\u2013\u2014]\s*([^\n]+)$", body, re.M))
    items = []
    for i, heading in enumerate(headings):
        end = headings[i + 1].start() if i + 1 < len(headings) else len(body)
        items.append({"id": heading[1], "title": heading[2].strip(),
                      "requirement": body[heading.end():end].strip()})
    if (not items or len(items) != len(re.findall(r"^###\s+R\d+", body, re.M))
            or len({i["id"] for i in items}) != len(items)
            or not all(i["requirement"] for i in items)):
        raise ValueError("Ambiguous public checklist; not scoring a partial parse")
    return items
