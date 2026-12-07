#!/usr/bin/env bash
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

output_dir=
case "${1:-}" in
  --staged)
    if git diff --cached --quiet -- \
      .github/workflows/linting_openapi.yaml .oasdiff.yaml .pre-commit-config.yaml dev/check_openapi.sh \
      src/core/core src/core/.python-version src/core/pyproject.toml src/core/uv.lock \
      src/models/models src/models/.python-version src/models/pyproject.toml src/models/uv.lock; then
      exit 0
    elif [[ $? -ne 1 ]]; then
      exit 1
    fi
    base=origin/master
    ;;
  --export)
    output_dir="${2:?Pass an output directory to --export}"
    base="${3:?Pass a base ref to --export}"
    ;;
  --validate-only) base= ;;
  *) base="${1:-origin/master}" ;;
esac

if ! command -v uvx >/dev/null; then
  echo "The OpenAPI check requires uvx on PATH." >&2
  exit 1
fi

if [[ -n "$base" ]]; then
  if [[ -z "$output_dir" ]] && { ! command -v oasdiff >/dev/null || [[ "$(oasdiff --version)" != "oasdiff version 1.38.0" ]]; }; then
    echo "Install oasdiff v1.38.0 and put it on PATH to check Task API compatibility." >&2
    exit 1
  fi
  if ! base_sha="$(git rev-parse --verify --quiet --end-of-options "${base}^{commit}")"; then
    echo "OpenAPI base ref '$base' is unavailable. Update it locally or pass a base ref to dev/check_openapi.sh." >&2
    exit 1
  fi
fi

tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT

spec=src/core/core/static/openapi3_1.yaml
uvx --from openapi-spec-validator==0.9.0 openapi-spec-validator "$spec"

if [[ -n "$base" ]]; then
  git show "$base_sha:$spec" > "$tmp_dir/base.yaml"
  if [[ -n "$output_dir" ]]; then
    mkdir -p "$output_dir"
    cp "$tmp_dir/base.yaml" "$output_dir/base.yaml"
    cp "$spec" "$output_dir/current.yaml"
  else
    oasdiff breaking --config .oasdiff.yaml "$tmp_dir/base.yaml" "$spec"
  fi
fi
