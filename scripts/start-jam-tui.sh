#!/usr/bin/env bash
# Wrapper: run jam TUI from sibling grok-build checkout.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GB="${GROK_BUILD_ROOT:-$HERE/../grok-build}"
SCRIPT="$GB/scripts/start-jam-tui.sh"
if [[ ! -x "$SCRIPT" ]]; then
  echo "error: missing $SCRIPT" >&2
  echo "  clone/set GROK_BUILD_ROOT to your jam-enabled grok-build tree" >&2
  exit 1
fi
exec "$SCRIPT" "$@"
