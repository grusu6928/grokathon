#!/usr/bin/env bash
# Create a LIVE jam on Railway production and print share instructions for two TUIs.
set -euo pipefail

BASE="${FEEDER_BASE_URL:-https://feeder-api-production.up.railway.app}"
BASE="${BASE%/}"
TITLE="${1:-george-abi live}"
HOST_ORIGIN="${JAM_ORIGIN:-george}"

echo "Creating live jam on $BASE …"
CREATE=$(curl -sf --max-time 30 -X POST "$BASE/v1/jams" \
  -H 'Content-Type: application/json' \
  -d "{\"title\":\"${TITLE//\"/}\",\"origin\":\"${HOST_ORIGIN//\"/}\",\"seed\":{\"items\":[{\"title\":\"session open\",\"text\":\"live multiplayer\",\"kind\":\"user_post\"}]}}")

JAM=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["jam_id"])' <<<"$CREATE")
TOK=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])' <<<"$CREATE")
URL=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["join_url"])' <<<"$CREATE")
PLANE=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["plane_id"])' <<<"$CREATE")

cat <<EOF

════════════════════════════════════════════════════════════
 LIVE JAM READY
════════════════════════════════════════════════════════════
  jam_id:     $JAM
  join_url:   $URL
  host plane: $PLANE
  landing:    $BASE/j/$JAM?t=$TOK

── George (host) ───────────────────────────────────────────
  export FEEDER_BASE_URL=$BASE
  export FEEDER_USER_ID=george
  export JAM_ORIGIN=george
  # in TUI (needs jam-enabled feeder dock build):
  /feeder
  /feeder jam start $TITLE
  # OR join the jam just created:
  /feeder jam join '$URL'
  /feeder jam invite

── Abi (peer) ──────────────────────────────────────────────
  export FEEDER_BASE_URL=$BASE
  export FEEDER_USER_ID=abi
  export JAM_ORIGIN=abi
  /feeder
  /feeder jam join '$URL'

── API-only peer (no TUI yet) ──────────────────────────────
  curl -sS -X POST '$BASE/v1/jams/$JAM/join' \\
    -H 'X-Jam-Token: $TOK' -H 'Content-Type: application/json' \\
    -d '{"origin":"abi","token":"$TOK"}'

  # stream a status event:
  # curl -sS -X POST '$BASE/v1/jams/$JAM/planes/<plane_id>/stream' \\
  #   -H 'X-Jam-Token: $TOK' -H 'Content-Type: application/json' \\
  #   -d '{"events":[{"kind":"user_message","text":"hello from abi"}]}'

  # shared feed:
  curl -sS -X POST '$BASE/v1/feed/query' \\
    -H 'Content-Type: application/json' \\
    -d '{"jam_id":"$JAM","limit":5,"context":{"recent_prompts":["live"]}}'

════════════════════════════════════════════════════════════
EOF
