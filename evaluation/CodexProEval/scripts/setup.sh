#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="$ROOT/.state"
CODEX_HOME_DIR="$STATE_DIR/codex-home"
WORKSPACE_DIR="$STATE_DIR/eval-workspace"


if ! command -v codex >/dev/null 2>&1; then
  echo "codex CLI is not installed or is not on PATH." >&2
  exit 1
fi

mkdir -p "$CODEX_HOME_DIR" "$WORKSPACE_DIR" "$ROOT/runs"
install -m 600 "$ROOT/config/codex-home.toml" "$CODEX_HOME_DIR/config.toml"
touch "$WORKSPACE_DIR/.codex-eval-root"

echo "Isolated CODEX_HOME: $CODEX_HOME_DIR"
echo "Isolated workspace:  $WORKSPACE_DIR"
echo "Next: bash $ROOT/scripts/login.sh"
