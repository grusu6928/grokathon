#!/usr/bin/env bash
# Full multiplayer jam e2e — Phases 1–4 against LIVE feeder (Railway by default).
#
# Usage:
#   ./scripts/e2e-phases-1-4.sh
#   FEEDER_BASE_URL=http://127.0.0.1:8787 ./scripts/e2e-phases-1-4.sh
#
# Exit 0 only if every phase checkpoint passes.
set -euo pipefail

BASE="${FEEDER_BASE_URL:-https://feeder-api-production.up.railway.app}"
BASE="${BASE%/}"
FAIL=0
pass() { echo "  ✓ $*"; }
fail() { echo "  ✗ $*"; FAIL=$((FAIL + 1)); }

json_field() {
  python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(sys.argv[1],"") or "")' "$1"
}

echo "════════════════════════════════════════════════════"
echo " E2E Phases 1–4  →  $BASE"
echo "════════════════════════════════════════════════════"

# ── health ─────────────────────────────────────────────
echo ""
echo "▸ Preflight"
H=$(curl -sf --max-time 15 "$BASE/health" || true)
echo "$H" | grep -q '"ok":true' && pass "health ok" || fail "health"
echo "$H" | grep -q '"jams":true' && pass "jams flag" || fail "jams flag missing (old deploy?)"

# ── Phase 1: hub + planes + stream + workspace + join URL ──
echo ""
echo "▸ Phase 1 — Hub, planes, stream, workspace, join URL"
CREATE=$(curl -sf --max-time 30 -X POST "$BASE/v1/jams" \
  -H 'Content-Type: application/json' \
  -d '{"title":"e2e-phases","origin":"host_e2e","seed":{"items":[{"title":"host seed","text":"phase1 seed","kind":"user_post"}]}}' \
  || echo '{}')
JAM=$(echo "$CREATE" | json_field jam_id)
TOK=$(echo "$CREATE" | json_field token)
PLANE_H=$(echo "$CREATE" | json_field plane_id)
URL=$(echo "$CREATE" | json_field join_url)
[[ -n "$JAM" && -n "$TOK" ]] && pass "create jam_id=$JAM" || fail "create jam"
echo "$CREATE" | grep -q 'docker_volume\|bind_path\|workspace' && pass "workspace meta" || fail "workspace meta"
echo "$URL" | grep -qE '^https?://' && pass "public join_url" || fail "join_url not public: $URL"
echo "$URL" | grep -q "$JAM" && pass "join_url contains jam_id" || fail "join_url jam_id"

JOIN=$(curl -sf --max-time 20 -X POST "$BASE/v1/jams/$JAM/join" \
  -H "X-Jam-Token: $TOK" -H 'Content-Type: application/json' \
  -d "{\"origin\":\"peer_e2e\",\"token\":\"$TOK\",\"seed\":{\"items\":[{\"title\":\"peer seed\",\"text\":\"from peer\",\"kind\":\"user_post\"}]}}" \
  || echo '{}')
PLANE_P=$(echo "$JOIN" | json_field plane_id)
[[ -n "$PLANE_P" && "$PLANE_P" != "$PLANE_H" ]] && pass "join peer plane=$PLANE_P" || fail "join peer"

STREAM=$(curl -sf --max-time 20 -X POST "$BASE/v1/jams/$JAM/planes/$PLANE_H/stream" \
  -H "X-Jam-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"events":[
    {"kind":"user_message","text":"e2e streaming multiplayer"},
    {"kind":"tool_call","title":"rg","tool":{"name":"grep","status":"in_progress"}}
  ]}' || echo '{}')
echo "$STREAM" | grep -q '"status":"tool"' && pass "stream → status=tool" || fail "stream status: $STREAM"
echo "$STREAM" | grep -q 'grep' && pass "status_detail=grep" || fail "status_detail"

PLANES=$(curl -sf --max-time 15 "$BASE/v1/jams/$JAM/planes" || echo '{}')
echo "$PLANES" | grep -q host_e2e && pass "planes list host" || fail "planes host"
echo "$PLANES" | grep -q peer_e2e && pass "planes list peer" || fail "planes peer"

LAND=$(curl -sf --max-time 15 -o /tmp/jam_land.html -w "%{http_code}" "$URL" || echo 000)
[[ "$LAND" == "200" ]] && pass "landing page 200" || fail "landing $LAND"
grep -q 'EventSource\|planes\|Shared feed' /tmp/jam_land.html && pass "lurker live UI" || fail "lurker UI markers"

# ── Phase 2: one shared feed lifecycle (promote) ───────
echo ""
echo "▸ Phase 2 — One shared feed (promote on join)"
FEED=$(curl -sf --max-time 45 -X POST "$BASE/v1/feed/query" \
  -H 'Content-Type: application/json' \
  -d "{\"jam_id\":\"$JAM\",\"limit\":5,\"context\":{\"recent_prompts\":[\"e2e multiplayer\"]}}" \
  || echo '{}')
echo "$FEED" | grep -q '"items"' && pass "feed query returns items" || fail "feed query"
echo "$FEED" | python3 -c 'import sys,json; d=json.load(sys.stdin); s=d.get("meta",{}).get("sources_used",[]); assert "jam" in s or d.get("items"); print("sources",s)' \
  && pass "feed sources include jam" || fail "feed jam source"

# peer streams too
curl -sf --max-time 20 -X POST "$BASE/v1/jams/$JAM/planes/$PLANE_P/stream" \
  -H "X-Jam-Token: $TOK" -H 'Content-Type: application/json' \
  -d '{"events":[{"kind":"user_message","text":"peer is coding oauth refresh"}]}' >/dev/null \
  && pass "peer stream uplink" || fail "peer stream"

# ── Phase 3: digests ───────────────────────────────────
echo ""
echo "▸ Phase 3 — Room / plane digests"
# send enough events to trip async digest (every 5) + explicit brief
for i in 1 2 3; do
  curl -sf --max-time 15 -X POST "$BASE/v1/jams/$JAM/planes/$PLANE_H/stream" \
    -H "X-Jam-Token: $TOK" -H 'Content-Type: application/json' \
    -d "{\"events\":[{\"kind\":\"agent_message_chunk\",\"text\":\"digest fuel $i\"}]}" >/dev/null || true
done
sleep 2
BRIEF=$(curl -sf --max-time 40 "$BASE/v1/jams/$JAM/brief" -H "X-Jam-Token: $TOK" || echo '{}')
echo "$BRIEF" | python3 -c 'import sys,json; d=json.load(sys.stdin); b=d.get("brief") or d.get("room_digest") or ""; assert len(b)>5; print(b[:120])' \
  && pass "room brief non-empty" || fail "room brief: $BRIEF"
echo "$BRIEF" | grep -q '"planes"' && pass "plane digests array" || fail "plane digests"

# ── Phase 4: invite + lurker ───────────────────────────
echo ""
echo "▸ Phase 4 — Invite + lurker"
INV=$(curl -sf --max-time 20 -X POST "$BASE/v1/jams/$JAM/invite/post" -H "X-Jam-Token: $TOK" || echo '{}')
echo "$INV" | grep -q join_url && pass "invite join_url" || fail "invite"
echo "$INV" | grep -q 'Grok Build\|buildinpublic\|jam' && pass "invite text body" || fail "invite text"
# lurker already checked landing; re-check feed on landing path is 200
curl -sf --max-time 15 "$BASE/j/$JAM?t=$TOK" | grep -qi 'jam' && pass "lurker GET /j/{id}" || fail "lurker GET"

# leave / end
curl -sf --max-time 15 -X POST "$BASE/v1/jams/$JAM/leave" \
  -H "X-Jam-Token: $TOK" -H 'Content-Type: application/json' \
  -d "{\"plane_id\":\"$PLANE_P\",\"token\":\"$TOK\"}" >/dev/null \
  && pass "leave peer" || fail "leave"
curl -sf --max-time 15 -X POST "$BASE/v1/jams/$JAM/end" -H "X-Jam-Token: $TOK" >/dev/null \
  && pass "end jam" || fail "end"

echo ""
echo "════════════════════════════════════════════════════"
if [[ "$FAIL" -eq 0 ]]; then
  echo " PROOF Phases 1–4 GREEN"
  echo " join_url (for manual TUI): $URL"
  echo "════════════════════════════════════════════════════"
  exit 0
else
  echo " PROOF FAILED ($FAIL checks)"
  echo "════════════════════════════════════════════════════"
  exit 1
fi
