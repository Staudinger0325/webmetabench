#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CODEX_HOME_DIR="$ROOT/.state/codex-home"

if [[ ! -f "$CODEX_HOME_DIR/config.toml" ]]; then
  echo "Run 'bash $ROOT/scripts/setup.sh' first." >&2
  exit 1
fi

export CODEX_HOME="$CODEX_HOME_DIR"
exec codex login

