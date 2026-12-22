#!/usr/bin/env bash
set -euo pipefail

fail() {
  echo "Error: $*" >&2
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || fail "Missing required command: $1"
}

run_step() {
  printf '\n==> %s\n' "$1"
}

run_in_dir() {
  local dir="$1"
  shift
  (
    cd "$dir"
    "$@"
  )
}

sync_models() {
  run_in_dir src/models uv sync --frozen --all-extras
}

sync_core() {
  run_in_dir src/core uv sync --frozen --all-extras
}

sync_frontend() {
  run_in_dir src/frontend uv sync --frozen --all-extras
  run_in_dir src/frontend ./build_tailwindcss.sh
}

sync_worker() {
  run_in_dir src/worker uv sync --frozen --all-extras
}

install_test_browsers() {
  run_in_dir src/frontend uv run --frozen --no-sync playwright install --only-shell chromium
  run_in_dir src/worker uv run --frozen --no-sync playwright install --only-shell chromium
}

run_audit() {
  component=$1
  UV_FROZEN=false uv audit --preview-features audit-command --locked \
    --python-version "$(<"${component}/.python-version")" \
    --python-platform linux \
    --directory "${component}"
}

run_models() {
  run_step "src/models"
  run_audit "src/models"
  run_in_dir src/models uv run --frozen --no-sync ruff check
  run_in_dir src/models uv run --frozen --no-sync ty check
}

run_core() {
  run_step "src/core"
  run_audit "src/core"
  run_in_dir src/core uv run --frozen --no-sync ruff check
  run_in_dir src/core uv run --frozen --no-sync ty check
  run_in_dir src/core uv run --frozen --no-sync pytest
}

run_frontend() {
  run_step "src/frontend"
  run_audit "src/frontend"
  run_in_dir src/frontend uv run --frozen --no-sync ruff check
  run_in_dir src/frontend uv run --frozen --no-sync ty check
  run_in_dir src/frontend uv run --frozen --no-sync djlint --profile=jinja --check frontend/templates
  run_in_dir src/frontend uv run --frozen --no-sync pytest -p no:cacheprovider --ignore=tests/playwright
}

run_frontend_e2e() {
  run_step "src/frontend e2e"
  run_in_dir src/frontend uv run --frozen --no-sync pytest -p no:cacheprovider \
    tests/playwright "$e2e_option" --durations=20
}

run_worker() {
  run_step "src/worker"
  run_audit "src/worker"
  run_in_dir src/worker uv run --frozen --no-sync ruff check
  run_in_dir src/worker uv run --frozen --no-sync ty check
  run_in_dir src/worker uv run --frozen --no-sync pytest
}

start_parallel_step() {
  local name="$1"
  local command="$2"
  local log_file="$PARALLEL_LOG_DIR/${name//\//_}.log"

  printf '\n==> %s (started)\n' "$name"
  "$command" >"$log_file" 2>&1 &

  PARALLEL_NAMES+=("$name")
  PARALLEL_PIDS+=("$!")
  PARALLEL_LOGS+=("$log_file")
}

wait_parallel_steps() {
  local failed_steps=()
  local index
  local status

  for index in "${!PARALLEL_PIDS[@]}"; do
    if wait "${PARALLEL_PIDS[$index]}"; then
      printf '\n==> %s (passed)\n' "${PARALLEL_NAMES[$index]}"
    else
      status=$?
      printf '\n==> %s (failed with exit %s)\n' "${PARALLEL_NAMES[$index]}" "$status" >&2
      failed_steps+=("${PARALLEL_NAMES[$index]} (exit $status)")
    fi

    cat "${PARALLEL_LOGS[$index]}"
  done

  if [ "${#failed_steps[@]}" -ne 0 ]; then
    fail "Parallel steps failed: ${failed_steps[*]}."
  fi
}

case "${SKIP_E2E:-0}:${FULL_E2E:-0}" in
  0:0) e2e_option=--e2e-ci ;;
  0:1) e2e_option=--full-e2e ;;
  1:0) e2e_option= ;;
  1:1) fail "Choose either SKIP_E2E=1 or FULL_E2E=1." ;;
  *) fail "SKIP_E2E and FULL_E2E must be 0 or 1." ;;
esac

usage="Usage: $0 [--skip-e2e | --full-e2e]"
[[ $# -le 1 ]] || fail "$usage"
case "${1-}" in
  "") ;;
  --skip-e2e) e2e_option= ;;
  --full-e2e) e2e_option=--full-e2e ;;
  *) fail "$usage" ;;
esac

require_command git
ROOT_DIR="$(git rev-parse --show-toplevel 2>/dev/null)" || fail "Run this command from inside the taranis-ai git worktree."
cd "$ROOT_DIR"

require_command uv

if [ "$(uname -s)" = "Darwin" ]; then
  require_command brew
  DYLD_FALLBACK_LIBRARY_PATH="$(brew --prefix)/lib${DYLD_FALLBACK_LIBRARY_PATH:+:$DYLD_FALLBACK_LIBRARY_PATH}"
  export DYLD_FALLBACK_LIBRARY_PATH
fi

if [[ -n "$e2e_option" ]] && ! docker compose version >/dev/null 2>&1; then
  fail "Docker Compose is required for frontend e2e tests."
fi

export DEBUG=true
export OTEL_EXPORTER_OTLP_ENDPOINT=""

run_step "documentation links"
python3 dev/check_doc_links.py

PARALLEL_LOG_DIR="$(mktemp -d)"
trap 'rm -rf "$PARALLEL_LOG_DIR"' EXIT
PARALLEL_NAMES=()
PARALLEL_PIDS=()
PARALLEL_LOGS=()

start_parallel_step "sync src/models" sync_models
start_parallel_step "sync src/core" sync_core
start_parallel_step "sync src/frontend" sync_frontend
start_parallel_step "sync src/worker" sync_worker
wait_parallel_steps
install_test_browsers

PARALLEL_NAMES=()
PARALLEL_PIDS=()
PARALLEL_LOGS=()

start_parallel_step "src/models" run_models
start_parallel_step "src/core" run_core
start_parallel_step "src/frontend" run_frontend
start_parallel_step "src/worker" run_worker
if [[ -n "$e2e_option" ]]; then
  start_parallel_step "src/frontend e2e" run_frontend_e2e
else
  run_step "src/frontend e2e (skipped)"
fi
wait_parallel_steps
