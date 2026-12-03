#!/bin/bash

set -euo pipefail

WATCH_MODE=${1:-}

if ! command -v deno >/dev/null 2>&1; then
  echo "Error: deno is not installed. Install it with: curl -fsSL https://deno.land/install.sh | sh"
  exit 1
fi

deno install --allow-scripts
deno task vendor:bundle
deno task vendor:bundle:codemirror
mkdir -p frontend/static/vendor/leaflet
cp -R node_modules/leaflet/dist/leaflet.css node_modules/leaflet/dist/images node_modules/leaflet/LICENSE frontend/static/vendor/leaflet/
deno task vendor:bundle:geography

if [ -n "$WATCH_MODE" ]; then
  deno task tw:watch
else
  deno task tw:build
fi
