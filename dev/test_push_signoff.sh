#!/usr/bin/env bash
set -euo pipefail

fail() {
  echo "Error: $*" >&2
  exit 1
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || fail "Missing required command: $1"
}

ensure_clean_worktree() {
  if [ -n "$(git status --short --untracked-files=normal)" ]; then
    fail "$1"
  fi
}

if [[ $# -gt 1 || ($# -eq 1 && ${1-} != --full-e2e) ]]; then
  fail "Usage: $0 [--full-e2e]"
fi

require_command git
ROOT_DIR="$(git rev-parse --show-toplevel 2>/dev/null)" || fail "Run this command from inside the taranis-ai git worktree."
cd "$ROOT_DIR"

require_command gh
require_command uv

ensure_clean_worktree "Working tree is not clean. Commit or stash changes before running signoff."

if ! gh auth status --hostname github.com >/dev/null 2>&1; then
  fail "GitHub CLI is not authenticated for github.com. Run 'gh auth login'."
fi

if ! gh extension list | grep -F 'basecamp/gh-signoff' >/dev/null; then
  fail "gh-signoff is not installed. Run 'gh extension install basecamp/gh-signoff'."
fi

SKIP_E2E=0 "$ROOT_DIR/dev/testpipeline.sh" "$@"

ensure_clean_worktree "Working tree changed during local validation. Review the changes before running signoff."

git push

gh signoff
