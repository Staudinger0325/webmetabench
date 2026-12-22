# Use "evaluation" as the build context. Credentials and runs stay outside.
FROM node:22-bookworm-slim
ARG CLAUDE_CODE_VERSION=2.1.218
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/web-meta-eval/venv/bin:$PATH" \
    WEB_META_EVAL_AGENT_RUNTIME=/opt/web-meta-eval/agent-runtime \
    WEB_META_EVAL_LANDLOCK_EXEC=/usr/local/bin/webmeta-landlock-exec \
    CLAUDE_CODE_BIN=/usr/local/bin/claude WEB_EVAL_CHROME=/usr/bin/chromium
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-venv python3-dev build-essential linux-libc-dev ca-certificates \
    chromium ffmpeg fonts-liberation fonts-noto-cjk fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /bench/evaluation
COPY requirements.txt ./
RUN python3 -m venv /opt/web-meta-eval/venv && \
    python3 -m pip install --no-cache-dir -r requirements.txt
COPY ClaudeCodeWebAgentHarness/package.json /opt/web-meta-eval/agent-runtime/package.json
COPY ClaudeCodeWebAgentHarness/tools/landlock_exec.c /tmp/landlock_exec.c
RUN npm install --prefix /opt/web-meta-eval/agent-runtime --ignore-scripts --no-audit --no-fund && \
    npm install -g "@anthropic-ai/claude-code@$CLAUDE_CODE_VERSION" && \
    cc -O2 /tmp/landlock_exec.c -o /usr/local/bin/webmeta-landlock-exec
COPY ClaudeCodeWebAgentHarness/ ./ClaudeCodeWebAgentHarness/
COPY Judge/ ./Judge/
COPY tools/ ./tools/
COPY bench.py bridge.py scoring.py ./
RUN ln -s /opt/web-meta-eval/agent-runtime/node_modules ClaudeCodeWebAgentHarness/node_modules && \
    cp ClaudeCodeWebAgentHarness/tools/mcp_web_eval_server.mjs /opt/web-meta-eval/agent-runtime/ && \
    chmod +x ClaudeCodeWebAgentHarness/scripts/ensure_nvidia_xorg.sh && \
    mkdir -p outputs
ENTRYPOINT ["python3", "/bench/evaluation/bench.py"]
