# WebMetaBench 复现实验指南（中文草稿）

WebMetaBench 评测的是一个端到端的黑盒测试任务。给定一份英文验收清单和一个已部署的前端，Agent 自主决定去哪里、如何操作、需要收集哪些视觉证据，最后报告与需求不一致的行为。评分时，另一个模型将报告与人工标注的错误现象比对。

**主实验只向 Agent 提供一个待测版本。** 原版工程用于复现、分析和对照，不与待测版本同时提供。金标视频只用于视频理解消融，不能作为主实验的额外输入。

本文的命令都从仓库根目录执行。若从主分支看不到 `evaluation/`，请先切换到包含本文的发布分支。

## 1. 仓库内容

| 路径 | 用途 |
|---|---|
| `dataset/single_defect.json`、`dataset/multi_defect.json` | 120 个单缺陷样本、19 个多缺陷样本及对应的网页版本；多缺陷清单还记录组成它的单缺陷及其来源 |
| `dataset/prompts/` | 每题的实际英文任务输入和完整 Checklist |
| `dataset/annotations/` | 评分用的英文金标。不要把该目录挂载到网页服务根目录 |
| `dataset/provenance.json`、`dataset/build_recipes.json` | 各项目来源、下载地址、安装及构建配方 |
| `dataset/gold_videos.json`、`dataset/gold_video_actions.json` | 参考录像索引，以及按同一 sample ID 对应的录制参数与输入事件 |
| `evaluation/bench.py`、`evaluation/bridge.py` | 统一启动入口、公开数据与各 runner 之间的格式转换 |
| `evaluation/ClaudeCodeWebAgentHarness/` | Claude Code 编排、模型路由、Playwright MCP、金标视频回放 |
| `evaluation/CodexProEval/` | Codex CLI 执行入口、独立配置及第三方模型的两种代理 |
| `evaluation/Judge/`、`evaluation/scoring.py` | 评分提示词、Judge 调用、输出解析和指标汇总 |

数据与代码同仓，二进制资源放在 Releases 中。用户不必下载作者的模型调用轨迹、容器镜像或完整开发工作区。压缩包大小为十进制 GB，解包、依赖安装和评测产物需要额外空间。

| 资源 | 下载规模 | 用途 |
|---|---:|---|
| [预编译网页](https://github.com/Staudinger0325/webmetabench/releases/tag/dataset-v1) | 44 个包，约 5.62 GB | 推荐。直接部署原版和不同缺陷版本 |
| [项目源码](https://github.com/Staudinger0325/webmetabench/releases/tag/sources-v1) | 44 个包，约 7.14 GB | 可选。从源代码重新构建，或研究具体改动 |
| [金标视频](https://github.com/Staudinger0325/webmetabench/releases/tag/gold-videos-v1) | 1 个包，约 179 MB | 仅视频消融需要，每个单缺陷样本一段 |

包数不等于项目数。一个项目可能有多个版本，较大的项目包也可能分卷。优先通过下载脚本读取索引，不要按压缩包名推测样本归属。第三方资源的许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 2. 先部署一个样本

下载脚本需要 Python 3.10+ 和 curl。直接运行预编译版本不需要为前端项目安装 npm 依赖。

```bash
python3 scripts/download_projects.py --project martinlaxenaire__portfolio-2025
python3 scripts/serve.py --sample martinlaxenaire__portfolio-2025__defect_01__requirements_v1 --variant defect --port 8080
```

浏览器访问 `http://127.0.0.1:8080/`。手动查看后停止该服务。批量评测会为每个任务启动并回收网页服务，不要求预先开放 120 个端口，也不需要 SSH 转发。

全量运行单缺陷及多缺陷实验只需下载一次网页：

```bash
python3 scripts/download_projects.py --all
```

若需要从源码构建，使用 Node.js 22.12 至 22.x 和 npm。项目专用的 pnpm、Yarn 命令由配方给出。涉及原生模块的项目还可能要求编译工具或 Rust。建议在独立工作区构建，避免替换用于复现的预编译版本。

```bash
python3 scripts/download_projects.py --all --kind sources
python3 scripts/build_sources.py --all --variant both
```

也可用 `--sample <sample_id>` 代替构建命令的 `--all`。已有产物不会默认覆盖，只有确实需要替换时才加 `--replace`。主实验建议直接使用发布的静态产物，避免构建时的依赖或远端资源变化。

### 可选：将网页资源装入 Docker 镜像

默认提供**一个容纳全部网页资源的大镜像**的构建脚本。如果实验环境支持按任务调度，也可以构建单独的小镜像。三个命令是不同的打包粒度，不需要全部执行。

```bash
python3 scripts/build_image.py --all --tag webmetabench-projects:all
python3 scripts/build_image.py --project martinlaxenaire__portfolio-2025 --tag webmetabench-projects:portfolio
python3 scripts/build_image.py --sample martinlaxenaire__portfolio-2025__defect_01__requirements_v1 --tag webmetabench-projects:example
```

```bash
docker run --rm -p 127.0.0.1:8080:8080 webmetabench-projects:example \
  --sample martinlaxenaire__portfolio-2025__defect_01__requirements_v1 --variant defect
```

这些镜像只包含网页资源和静态服务，不包含推理代码。下面的自动评测入口从 `projects/` 读取静态目录，不是连接上述手动演示的容器。无需先把资源做成镜像再运行评测。

## 3. 评测环境

仓库发布的是编排代码和适配层，不随仓库分发 Claude Code、Codex CLI、浏览器二进制、模型权重、账号配置或 API Key。模型推理由外部服务完成；GPU 用于渲染。有些网站在软件渲染下帧率较低，不能把软件渲染和 GPU 渲染混作同一实验条件。

### 3.1 Python、Node 和浏览器

推荐在 Linux 上运行第三方模型，在已登录 Codex 的机器上运行 GPT。以下为本地环境；只使用下文的 Claude Code 容器时，宿主机不必再安装容器内的依赖。

```bash
python3.11 -m venv evaluation/.venv
source evaluation/.venv/bin/activate
python -m pip install -r evaluation/requirements.txt
npm install --prefix evaluation/ClaudeCodeWebAgentHarness --ignore-scripts
```

在 Debian 系环境可安装以下系统依赖。其他系统请提供等价的 Chrome 或 Chromium、FFmpeg 和 ffprobe。

```bash
sudo apt-get update
sudo apt-get install -y chromium ffmpeg fonts-liberation fonts-noto-cjk fonts-noto-color-emoji
export WEB_EVAL_CHROME="$(command -v chromium)"
```

macOS 已安装 Google Chrome 时可使用：

```bash
export WEB_EVAL_CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
```

依赖参考：服务器保留的环境中，Claude Code 为 2.1.218、Google Chrome 为 150.0.7871.181、LiteLLM 为 1.93.0、OpenAI Python SDK 为 2.48.0。MCP 采用项目自有的 `web_eval` 服务，依赖 MCP SDK 1.29.0、Playwright Core 1.61.0、Zod 4.4.3。这里区分**已保留环境**与**每次历史调用**：这些版本不能证明所有历史任务使用了同一个二进制。下文容器通过发行版安装 Chromium，不保证与历史 Chrome 构建完全相同。

建议为每次新实验记录 CLI、浏览器和运行时版本，以及模型服务商、端点、推理强度和 GPU 模式。不要把安装时的 latest 当作论文中的固定版本号。

### 3.2 密钥

只配置当前实验所需的变量，推荐让调度器注入。不要把真实密钥写进代码、镜像、命令记录或仓库。主实验和 Judge 可以分开运行，在不同进程中分别提供所需的凭据。

| 命令中的模型名 | 对应模型 | 渠道及认证 |
|---|---|---|
| `gpt-5.6-sol`、`gpt-5.6-terra`、`gpt-5.6-luna` | GPT-5.6 系列 | Codex CLI 登录，使用独立 CODEX_HOME |
| `opus` | Claude Opus 5 | Teamorouter，`TEAMOROUTER_API_KEY` |
| `gemini` | Gemini 3.6 Flash | Teamorouter，`TEAMOROUTER_API_KEY` |
| `qwen`、`kimi` | Qwen 3.7 Plus、Kimi K2.6 | 百炼，`DASHSCOPE_API_KEY` |
| `seed` | Seed 2.1 Pro | 火山引擎，`ARK_API_KEY`；如需自有部署 ID，设置 `WEB_META_SEED_2_1_PRO_MODEL` |
| `mimo` | MiMo V2.5 | 小米，`MIMO_API_KEY` |
| `minimax` | MiniMax M3 | MiniMax，`MINIMAX_API_KEY` |
| Judge：`qwen37_flash` | Qwen 3.7 Flash | 百炼，`DASHSCOPE_API_KEY` |

渠道名称与实际部署 ID 不同。供应商端的可用性和历史别名可能变化；无法访问某一模型时请不要在同一运行目录中静默替换成其他模型。

### 3.3 Claude Code 运行环境

以下构建的是**评测运行环境**，与第 2 节的网页镜像独立。构建时从 npm 安装用户选择的 Claude Code 版本。项目目录只读挂载，升级 CLI 无需重编译网页。镜像不包含数据集、轨迹或私钥。

```bash
docker build -f evaluation/Dockerfile --build-arg CLAUDE_CODE_VERSION=2.1.218 \
  -t webmetabench-eval:local evaluation
mkdir -p evaluation/outputs
```

使用独立 Linux 环境中的任务 UID 和 Landlock 约束文件访问，父进程准备工作区和本地代理，子进程降权后运行。运行时需要内核及容器策略允许 Landlock、设置 UID/GID 和目录权限。挂载路径的父目录须允许任务 UID 穿越。不要把整个开发目录、Docker 控制套接字或个人主目录挂给 Agent。若平台只能构建镜像而不能在开发机内运行容器，可将上述运行镜像作为开发机基础环境，再按相同目录布局提供数据和输出路径。

下面用已下载的一个项目演示完整调用。将真实的 `DASHSCOPE_API_KEY` 置于宿主机环境中，Docker 只按变量名转交。例子使用软件渲染，目的是降低首次部署的硬件要求，不代表原论文所有实验都使用 CPU。

```bash
docker run --rm --init --shm-size=2g -e DASHSCOPE_API_KEY \
  -v "$PWD/dataset:/bench/dataset:ro" \
  -v "$PWD/projects:/bench/projects:ro" \
  -v "$PWD/evaluation/outputs:/bench/evaluation/outputs" \
  webmetabench-eval:local run --task single --model qwen --name demo-qwen \
  --sample-id martinlaxenaire__portfolio-2025__defect_01__requirements_v1 \
  --concurrency 1 --gpu-mode swiftshader
```

多任务使用不同任务目录和本地端口，不等同于每个样本独享一台虚拟机。MCP 只指向待测页面；使用严格工具白名单和任务网络策略，Claude Code 不向被测模型开放通用命令行及文件工具。文件系统隔离也不等同于完全断网，模型代理仍需能访问指定服务。使用独立机器或容器运行第三方网页代码。

### 3.4 Codex CLI

先自行安装 Codex CLI。指定版本时将 `CODEX_VERSION` 设为选定的 npm 版本；以下安装命令只在需要时手动执行一次。若机器已有可用 CLI，跳过安装即可。实验入口不会主动执行 CLI 升级。

```bash
npm install -g "@openai/codex@${CODEX_VERSION:?set CODEX_VERSION first}"
codex --version
bash evaluation/CodexProEval/scripts/setup.sh
bash evaluation/CodexProEval/scripts/login.sh
```

`setup.sh` 初始化实验专用的 `evaluation/CodexProEval/.state/codex-home`，不复用 IDE 的对话和记忆。GPT 订阅通道需要登录；第三方模型的 Codex 对照只需 setup 和对应服务商的密钥，不需要另用 GPT 参与评测。保留原配置中的工具白名单、记忆开关、推理参数和服务层设置。使用不同 CLI 版本时，先确认其支持配置文件中的选项。

## 4. 运行实验

`--name` 标识一次实验。以下各命令相互独立。使用同一个名称、同一组样本和同一配置重复执行即可断点续跑；更换模型、输入、样本范围或实验条件请换名称。可用 `--limit 1` 或重复 `--sample-id` 选子集。不同实验别共用同一输出目录。CLI 不代替用户选择服务商，也不会自动评分。

### 主实验：单缺陷

GPT 主实验使用 Codex 订阅通道。其他模型使用 Claude Code。GPT 的默认推理强度为 max；Sol 的强度消融可指定 `xhigh`、`high`、`medium` 或 `low`。模型并不知道每题一定有且只有一个错误。

```bash
python evaluation/bench.py run --task single --model gpt-5.6-sol \
  --effort max --name sol-max --concurrency 2 --gpu-mode metal
```

以下函数用于批量启动 Claude Code。只传递该模型所需的环境变量名。若在同一台宿主机同时运行多组实验，应避免共用相同的端口空间；容器默认采用单独的网络命名空间。

```bash
run_cc() {
  local key="$1"
  shift
  docker run --rm --init --shm-size=2g -e "$key" \
    -v "$PWD/dataset:/bench/dataset:ro" \
    -v "$PWD/projects:/bench/projects:ro" \
    -v "$PWD/evaluation/outputs:/bench/evaluation/outputs" \
    webmetabench-eval:local run "$@" --gpu-mode swiftshader
}
run_cc TEAMOROUTER_API_KEY --task single --model opus --name opus-main --concurrency 2
run_cc DASHSCOPE_API_KEY --task single --model qwen --name qwen-main --concurrency 4
```

如果使用 CUDA 渲染环境，需在宿主机先配置 NVIDIA 驱动和容器 GPU 支持，并在运行环境内提供 Xorg、NVIDIA 图形驱动库及可用的 DISPLAY。使用适合该环境的镜像，启动时提供 GPU，再将示例中的 `--gpu-mode swiftshader` 改为 `--gpu-mode nvidia`。仅添加 GPU 参数不会自动证明浏览器启用了硬件渲染。

### Harness 对照：固定模型，更换执行框架

用相同的项目、Checklist 和 Judge 比较 Claude Code 与 Codex。第三方模型通过本地协议适配器接入 Codex。干净版与增强版必须分别运行，不混用结果。

```bash
python evaluation/bench.py run --task single --model qwen --harness codex-clean \
  --name qwen-clean --concurrency 4 --gpu-mode swiftshader
python evaluation/bench.py run --task single --model qwen --harness codex-enhanced \
  --name qwen-enhanced --concurrency 4 --gpu-mode swiftshader
```

干净版使用原有的 clean 代理，不加载附加的评测指令，不启用增强版的条件式继续交互。增强版使用另一份代理和评测指令，保留原实现中的条件式恢复及渠道兼容设置。它不是 Codex 出厂默认行为。两者的区别并非只改一个参数，发布代码没有把两个入口合并成一种策略。GPT 订阅入口也不经过第三方模型的增强代理。

### 多缺陷

同一个项目可能合并多个改动，同一个 R 也可能对应多个独立缺陷。以标注中的目标列表为准，不以不同 R 的数量替代真实缺陷数。

```bash
python evaluation/bench.py run --task multi --model gpt-5.6-sol \
  --effort max --name sol-multi --concurrency 4 --gpu-mode metal
run_cc TEAMOROUTER_API_KEY --task multi --model opus --name opus-multi --concurrency 2
```

### Gold Video：给定证据的视频理解消融

使用 120 个单缺陷样本的**缺陷版本录像**，不是未修改原版的录像。录像与输入事件已配对，不重新操作网页，不需要安装前端项目。视频回放的系统提示词和主实验不同。

```bash
mkdir -p downloads
curl -fL --retry 3 -C - \
  https://github.com/Staudinger0325/webmetabench/releases/download/gold-videos-v1/webmetabench-gold-videos-v1.tar.gz \
  -o downloads/webmetabench-gold-videos-v1.tar.gz
tar -xzf downloads/webmetabench-gold-videos-v1.tar.gz -C downloads

python evaluation/bench.py run --task gold-video --model gpt-5.6-sol --effort max \
  --name sol-video --concurrency 2
python evaluation/bench.py run --task gold-video --model seed --name seed-video --concurrency 4
python evaluation/bench.py run --task gold-video-16fps --model gemini \
  --name gemini-frames --concurrency 4
```

已解包到其他位置时，`--videos` 指向直接包含 `<sample_id>.mp4` 的目录。运行时由原代码规范化操作参数。仅保留录制时的机械操作，不提供观察结论、命中目标或内部路径。GPT 通过专用 MCP 工具取回已录好的证据，其他模型走原有服务商回放代码，不执行实时探索。

| 输入协议 | 适用范围及注意事项 |
|---|---|
| 实时浏览中的 `web_eval_record` | 省略时默认 4 fps，上限 30 fps。按模型路由发送 MP4 或逐张 480p 帧；上传 MP4 不等于服务商按录制帧率处理 |
| `gold-video` 的原生视频通道 | 由原适配器发送视频，实际采样取决于服务商和请求参数，不将其称为固定 16 fps |
| `gold-video` 的 GPT、Opus 帧输入 | 每帧独立图像。原入口默认目标 16 fps、最多 96 帧、最大宽度 1280；超过上限时降低有效帧率以覆盖全片。例如 12 秒视频可降为 8 fps |
| `gold-video-16fps` 补充实验 | 仅 MiMo、MiniMax、Gemini。使用单独的多图入口，目标 16 fps，默认最大宽度 854。MiniMax 最多 200 帧，超过后均匀覆盖全片；其他两款超过配置上限则报错 |

不要把模型的原生视频结果和补充多帧结果拼成一次实验。实际输入方式和帧数应以每次运行的配置与产物为准。

## 5. 评分与结果

评测和评分分开。下面以百炼 Qwen 3.7 Flash 为 Judge。评分命令从已保存的运行记录中取模型最终回答，不把推理日志、截图路径或另一个模型的答案作为最终回答。只在此步骤读取 `dataset/annotations/`。

```bash
python evaluation/bench.py judge --name sol-max --provider qwen37_flash --concurrency 16
python evaluation/bench.py judge --name qwen-clean --provider qwen37_flash --concurrency 16
python evaluation/bench.py judge --name sol-video --provider qwen37_flash --concurrency 16
python evaluation/bench.py judge --name opus-multi --provider qwen37_flash --concurrency 16
```

| 实验 | Judge 口径 | 主指标 |
|---|---|---|
| 主实验、Harness 对照 | `single_defect_lenient.md` | 按样本统计正确率，并按缺陷类别拆分 |
| Gold Video | `gold_video_replay.md` | 给定证据后的正确率 |
| 多缺陷 | `multi_defect_dice_lenient_en.md` | 每个样本分别计算 Dice、Recall，再对样本取平均；同时给出微平均 |

评分的完整输入还包括 `evaluation/Judge/run_judge.py` 中相应的末尾提醒与 JSON 输出要求，不能仅用提示词文件替代程序。单缺陷按原宽松规则判定，不是仅看 R 编号，也不是随意命中一个词就算正确。多缺陷逐项匹配既定金标，重复报告不重复得分。Dice = 2TP / (2TP + FP + FN)，Recall = TP / (TP + FN)。微平均先跨样本累积 TP、FP、FN 再计算。

默认缺少最终报告时停止并列出样本，便于先排查服务中断。若明确将无最终回答的样本计为未命中，加入 `--count-missing`；分母仍为这次选定的全部样本。Judge 自身出现错误时应重新执行评分，不可将其视为被测模型答错。对子集运行的成绩不代表全量成绩。

- 运行配置：`evaluation/outputs/<name>/run.json`。
- Claude Code、视频回放：`evaluation/outputs/<name>/runs/`；订阅和第三方 Codex 实时轨迹：`evaluation/CodexProEval/runs/<name>/`。
- 每题评分、缺失名单和汇总：`evaluation/outputs/<name>/scoring/<provider>/` 下的 `judge/`、`missing.json` 和 `scores.json`。最终以本次成功完成的 `scores.json` 为准。

输出目录包含调用轨迹、截图和视频，可能还包含代理请求内容。不要提交输出、登录目录、密钥或调试日志。若使用容器，须保持输出卷可写、可读，避免把容器中的绝对路径误当成宿主机路径。

## 6. 复现边界

发布版只把公开目录转换为原 runner 所需的输入，保留两套框架本身的配置差异。例如 Claude Code 的 host 模板和第三方 Codex 单缺陷模板采用 1280 × 720、初始等待 5 秒；原生 GPT Codex 使用 runner 默认的 1440 × 1000、等待 4 秒。任务超时默认 3600 秒。并发数只控制同时处理的任务数量，不是单条轨迹的轮数限制。

复现时请区分任务版本、模型服务端版本、实际使用的 CLI、浏览器与渲染环境，以及媒体输入方式。此仓库提供可重新运行的实验路径，不承诺外部模型、网页远端资源或随机动态行为在未来逐帧复现。历史实验若采用过不同的媒体传输实现，应以对应运行记录为准。
