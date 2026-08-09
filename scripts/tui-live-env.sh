# Source before launching Grok Build TUI for LIVE multiplayer
export FEEDER_BASE_URL="${FEEDER_BASE_URL:-https://feeder-api-production.up.railway.app}"
export FEEDER_URL="$FEEDER_BASE_URL"
export GROK_FEEDER=1
# unique per person:
export FEEDER_USER_ID="${FEEDER_USER_ID:-$(scutil --get LocalHostName 2>/dev/null || hostname -s | tr '[:upper:]' '[:lower:]')}"
export JAM_ORIGIN="${JAM_ORIGIN:-$FEEDER_USER_ID}"
echo "LIVE feeder: $FEEDER_BASE_URL"
echo "  FEEDER_USER_ID=$FEEDER_USER_ID  JAM_ORIGIN=$JAM_ORIGIN"
