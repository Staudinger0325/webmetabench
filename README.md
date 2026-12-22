# WebMetaBench

WebMetaBench evaluates browser agents on **black-box testing of complex interactive web applications**. Given an English checklist and a single running website, the agent decides where to navigate, what to try, and which visual evidence to collect. It then reports behavior that violates the requirements.

The benchmark contains [120 single-defect samples](dataset/single_defect.json) and [19 multi-defect samples](dataset/multi_defect.json). The latter list the single defects combined in each project. Agents receive the [task prompts](dataset/prompts/), **not** the original website, [gold answers](dataset/annotations/), or reference recordings.

## Data

| GitHub release | Download | Use |
|---|---:|---|
| [Prebuilt websites](https://github.com/Staudinger0325/webmetabench/releases/tag/dataset-v1) | 5.62 GB | Recommended for browser evaluation. No frontend build required. |
| [Source snapshots](https://github.com/Staudinger0325/webmetabench/releases/tag/sources-v1) | 7.14 GB | Rebuild the original and modified websites. |
| [Reference videos](https://github.com/Staudinger0325/webmetabench/releases/tag/gold-videos-v1) | 179 MB | Evaluate visual understanding without live exploration. |

See [project sources](dataset/provenance.json), [build recipes](dataset/build_recipes.json), and [third-party notices](THIRD_PARTY_NOTICES.md). Run all commands from the repository root.

## Preview a sample

Use Python 3.10+ and `curl`. Open `http://127.0.0.1:8080/` after starting the server. Use `--variant gold` to inspect the original separately.

```bash
git clone https://github.com/Staudinger0325/webmetabench.git
cd webmetabench
python3 scripts/download_projects.py --project martinlaxenaire__portfolio-2025
python3 scripts/serve.py --sample martinlaxenaire__portfolio-2025__defect_01__requirements_v1 --variant defect --port 8080
```

Stop the preview before evaluation. The runner starts a server for each task from `projects/`. For a full run, download all prebuilt websites once with `python3 scripts/download_projects.py --all`.

## Run an evaluation

[The runner](evaluation/bench.py) uses a Playwright-based MCP server for browser interaction, screenshots, and recording. We provide the adapters, not installed CLI binaries or credentials. Supply only the API key needed by each run.

| Model argument | Authentication |
|---|---|
| `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna` | Codex CLI login |
| `opus`, `gemini` | OpenRouter: `OPENROUTER_API_KEY` |
| `qwen`, `kimi` | Alibaba Cloud Model Studio: `DASHSCOPE_API_KEY` |
| `seed` | Volcengine: `ARK_API_KEY`; set `WEB_META_SEED_2_1_PRO_MODEL` for a custom endpoint ID |
| `mimo`, `minimax` | Xiaomi: `MIMO_API_KEY`; MiniMax: `MINIMAX_API_KEY` |

The public runners use OpenRouter for [Gemini 3.6 Flash](https://openrouter.ai/google/gemini-3.6-flash) and [Claude Opus 5](https://openrouter.ai/anthropic/claude-opus-5). The paper used a different gateway. Use a fresh run name when switching providers. For the Docker example below, replace `-e DASHSCOPE_API_KEY` with `-e OPENROUTER_API_KEY` and `--model qwen` with `--model gemini` or `--model opus`.

### Claude Code on Linux

Build the evaluation image independently of the websites. This example runs one sample using software rendering. The host kernel and container policy must allow Landlock and per-task UID/GID changes.

```bash
docker build -f evaluation/Dockerfile --build-arg CLAUDE_CODE_VERSION=2.1.218 -t webmetabench-eval:local evaluation
mkdir -p evaluation/outputs
docker run --rm --init --shm-size=2g -e DASHSCOPE_API_KEY \
  -v "$PWD/dataset:/bench/dataset:ro" -v "$PWD/projects:/bench/projects:ro" \
  -v "$PWD/evaluation/outputs:/bench/evaluation/outputs" \
  webmetabench-eval:local run --task single --model qwen --name qwen-demo \
  --sample-id martinlaxenaire__portfolio-2025__defect_01__requirements_v1 \
  --concurrency 1 --gpu-mode swiftshader
```

### Codex CLI and local scoring

Use Python 3.11 for evaluation and scoring. Browser runs also need Node.js 22, Chrome or Chromium, FFmpeg, and ffprobe. Set `WEB_EVAL_CHROME` to the browser executable. Install the [Codex CLI](https://developers.openai.com/codex/cli/) separately and record its version.

```bash
python3.11 -m venv evaluation/.venv
source evaluation/.venv/bin/activate
python -m pip install -r evaluation/requirements.txt

# Browser runs only. The login step is for GPT, not third-party models.
npm install --prefix evaluation/ClaudeCodeWebAgentHarness --ignore-scripts
bash evaluation/CodexProEval/scripts/setup.sh
bash evaluation/CodexProEval/scripts/login.sh
python evaluation/bench.py run --task single --model gpt-5.6-sol --effort max \
  --name sol-max --concurrency 2 --gpu-mode metal
```

The example uses Metal on macOS. Record the browser version and rendering mode when comparing runs. Resume with the same command and run name. Use a new name when changing the model, sample set, or configuration.

- **Multiple defects:** replace `--task single` with `--task multi`. A requirement can contain more than one defect.
- **Harness comparison:** keep the model and checklist fixed. For third-party models, compare `--harness codex-clean` with `--harness codex-enhanced`. The latter adds evaluation instructions and conditional recovery after premature stops. It is not the default Codex behavior.
- **Reference video:** use the recordings below instead of a live browser session.

### Reference video evaluation

Each recording shows the **modified** website. The runner pairs [each video](dataset/gold_videos.json) with its [recorded actions](dataset/gold_video_actions.json). No website download is needed.

```bash
mkdir -p downloads
curl -fL -C - https://github.com/Staudinger0325/webmetabench/releases/download/gold-videos-v1/webmetabench-gold-videos-v1.tar.gz \
  -o downloads/gold-videos.tar.gz
tar -xzf downloads/gold-videos.tar.gz -C downloads
python evaluation/bench.py run --task gold-video --model gpt-5.6-sol --effort max --name sol-video --concurrency 2
```

Gemini receives an MP4 via OpenRouter Chat Completions. GPT and Opus receive individual frames targeting 16 fps, capped at 96 frames per clip. Native video sampling depends on the provider.

## Score saved reports

We support four lightweight judge models. All four apply the same task-specific rubric to the agent's final report, not its intermediate reasoning.

| Judge model | `--provider` | Authentication |
|---|---|---|
| Qwen 3.7 Flash (default) | `qwen37_flash` | `DASHSCOPE_API_KEY` |
| GPT-5.6 Terra | `gpt56_terra` | Codex CLI login |
| Doubao Seed 2.0 Lite | `doubao_seed_2_0_lite` | `ARK_API_KEY` |
| DeepSeek V4 Flash | `deepseek_v4_flash` | `DEEPSEEK_API_KEY` |

Use the original run name and select a judge with `--provider`:

```bash
python evaluation/bench.py judge --name sol-max --provider qwen37_flash --concurrency 16
```

The [judge prompts](evaluation/Judge/) distinguish browser testing, video evaluation, and multi-defect matching. Single-defect runs report accuracy. Multi-defect runs report Dice and recall averaged over samples, plus micro averages. Missing reports stop scoring unless you pass `--count-missing` to count them as misses. Results are written to `evaluation/outputs/<name>/scoring/<provider>/scores.json`.

## Optional: rebuild or package websites

Rebuilding requires Node.js 22.x (22.12 or later) and npm. Use `--sample <id>` for one sample or `--all` for the full dataset. Add `--replace` to overwrite existing builds.

```bash
python3 scripts/download_projects.py --all --kind sources
python3 scripts/build_sources.py --all --variant both
```

For Docker deployment, we package all projects in **one shared image**. Each task serves only its assigned build on a separate port, keeping reference versions, other samples, and gold answers outside the served directory. Agents get only the `web_eval` browser tools, not shell or file-reading tools. The Linux Claude Code runner also restricts filesystem access using per-task user IDs and Landlock.

With sufficient resources, you can build **one image per sample** for stronger isolation.

```bash
python3 scripts/build_image.py --all --tag webmetabench-projects:local
# Alternatively, package one sample:
python3 scripts/build_image.py --sample martinlaxenaire__portfolio-2025__defect_01__requirements_v1 --tag webmetabench-sample:local
docker run --rm --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  -p 127.0.0.1:8080:8080 webmetabench-sample:local \
  --sample martinlaxenaire__portfolio-2025__defect_01__requirements_v1 --variant defect
```
