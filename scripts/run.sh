#!/usr/bin/env bash
# Start Atrium, failing loudly instead of silently.
#
# Three things once conspired to hide a dead daemon for twenty minutes:
#
#   1. `python -m atrium` exits instantly with "No module named atrium" when the
#      editable-install .pth is skipped. macOS re-applies UF_HIDDEN to files in
#      site-packages, and CPython silently ignores hidden .pth files — so the
#      package is installed, `pip show` agrees, and the import still fails.
#      PYTHONPATH=src does not depend on the .pth at all.
#   2. `nohup ... &` swallowed the error into a log nobody read.
#   3. A stale daemon from an earlier run still held port 8080 and answered
#      /healthz, so every check said "ok" while the real process was dead.
#
# This script removes all three: it exports PYTHONPATH, refuses to start when
# the port is already taken, and waits for the health endpoint to answer before
# claiming success.

set -euo pipefail

cd "$(dirname "$0")/.."

PORT="${ATRIUM_PORT:-$(grep -E '^ATRIUM_PORT=' .env 2>/dev/null | cut -d= -f2 || echo 8080)}"
PYTHON="${PYTHON:-.venv/bin/python}"
LOG="${ATRIUM_LOG:-/tmp/atrium.log}"

if [[ ! -x "$PYTHON" ]]; then
  echo "error: no interpreter at $PYTHON — run: uv venv --python 3.12" >&2
  exit 1
fi

# 3: never let a leftover process masquerade as a healthy one.
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "error: something is already listening on port $PORT:" >&2
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >&2
  echo >&2
  echo "Stop it first, or set ATRIUM_PORT to a free port." >&2
  exit 1
fi

# 1: the .pth cannot be trusted on macOS, so put src on the path directly.
export PYTHONPATH="src${PYTHONPATH:+:$PYTHONPATH}"

if ! "$PYTHON" -c "import atrium" 2>/dev/null; then
  echo "error: 'atrium' is not importable even with PYTHONPATH=src." >&2
  echo "Are you in the repo root? Is src/atrium/ present?" >&2
  exit 1
fi

if [[ "${1:-}" == "--foreground" || "${1:-}" == "-f" ]]; then
  shift
  exec "$PYTHON" -m atrium "$@"
fi

echo "starting atrium on port $PORT (log: $LOG)"
"$PYTHON" -m atrium "$@" > "$LOG" 2>&1 &
PID=$!

# 2: prove it is actually serving before reporting success.
for _ in $(seq 1 40); do
  if ! kill -0 "$PID" 2>/dev/null; then
    echo "error: atrium exited during startup. Log:" >&2
    tail -20 "$LOG" >&2
    exit 1
  fi
  if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
    echo "atrium is up (pid $PID)"
    # Single-quoted heredoc-free python: no f-string quote nesting, no bash
    # escaping games (the previous version was a SyntaxError in the success path).
    curl -fsS "http://127.0.0.1:$PORT/healthz" \
      | "$PYTHON" -c 'import json,sys
d = json.load(sys.stdin)
b = d["backend"]
print("  backend:", b["name"], "ok=" + str(b["ok"]), "-", b["detail"])
print("  rtms:   ", d["rtms"])'
    echo "  logs:    tail -f $LOG"
    exit 0
  fi
  sleep 1
done

echo "error: atrium did not answer /healthz within 40s. Log:" >&2
tail -20 "$LOG" >&2
kill "$PID" 2>/dev/null || true
exit 1
