#!/usr/bin/env bash
# Smoke jam multiplayer against a running feeder (default localhost:8787).
set -euo pipefail

BASE="${FEEDER_BASE_URL:-http://127.0.0.1:8787}"
BASE="${BASE%/}"

echo "smoke_jam → $BASE"

curl -sf "$BASE/health" | grep -q '"ok"'

CREATE=$(curl -sf -X POST "$BASE/v1/jams" \
  -H 'Content-Type: application/json' \
  -d '{"title":"smoke","origin":"alice","seed":{"items":[{"id":"s1","title":"seed alice","text":"hello","kind":"user_post"}]}}')
echo "$CREATE" | grep -q jam_id

JAM=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["jam_id"])' <<<"$CREATE")
TOK=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])' <<<"$CREATE")
PLANE=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["plane_id"])' <<<"$CREATE")

JOIN=$(curl -sf -X POST "$BASE/v1/jams/$JAM/join" \
  -H "X-Jam-Token: $TOK" -H 'Content-Type: application/json' \
  -d "{\"origin\":\"bob\",\"token\":\"$TOK\",\"seed\":{\"items\":[{\"id\":\"s2\",\"title\":\"seed bob\",\"text\":\"hi\",\"kind\":\"user_post\"}]}}")
echo "$JOIN" | grep -q plane_id

curl -sf -X POST "$BASE/v1/jams/$JAM/planes/$PLANE/stream" \
  -H "X-Jam-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"events":[{"kind":"tool_call","title":"rg","tool":{"name":"grep","status":"in_progress"}}]}' \
  | grep -q '"status":"tool"'

curl -sf "$BASE/v1/jams/$JAM/planes" | grep -q alice

FEED=$(curl -sf -X POST "$BASE/v1/feed/query" \
  -H 'Content-Type: application/json' \
  -d "{\"jam_id\":\"$JAM\",\"limit\":5,\"context\":{\"recent_prompts\":[\"smoke\"]}}")
echo "$FEED" | grep -q items

curl -sf -X POST "$BASE/v1/jams/$JAM/end" -H "X-Jam-Token: $TOK" | grep -q ended

echo "PROOF-JAM GREEN jam_id=$JAM"
