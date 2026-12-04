#!/bin/bash
set -eu

port=${GRANIAN_PORT:-8080}
# Compose mounts this directory as a fresh tmpfs on each background Core start.
ready_file=/run/core-healthcheck/ready
if [[ ${1:-} == --background && -f $ready_file ]]; then
    # A worker callback can occupy the only request thread.
    : >"/dev/tcp/127.0.0.1/$port"
    exit 0
fi

root=$(printf '%s' "${APPLICATION_ROOT:-/}" | sed -E 's|^/+||; s|/+$||')
curl -fsS --noproxy '*' --max-time 5 --output /dev/null "http://127.0.0.1:$port/${root:+$root/}api/ready"
if [[ ${1:-} == --background ]]; then
    touch "$ready_file"
fi
