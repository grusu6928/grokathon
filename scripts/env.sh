#!/usr/bin/env bash
# source this to load .env into your shell: `source scripts/env.sh`
set -a
# shellcheck disable=SC1091
[ -f "$(dirname "${BASH_SOURCE[0]}")/../.env" ] && source "$(dirname "${BASH_SOURCE[0]}")/../.env"
set +a

if [ -z "$XAI_API_KEY" ]; then
  echo "XAI_API_KEY is not set — copy .env.example to .env and fill it in." >&2
fi
