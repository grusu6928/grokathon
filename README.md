# feeder-service

Shared Feeder backend for Grok Build. Contracts live in `../grokathon-shared/`.

## Quick start

```bash
cp ../grokathon-shared/ENV.example .env
# fill secrets
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --reload --port 8787
```

Docker: see `../grokathon-shared/DEPLOY.md`.

## Ownership

See `../grokathon-shared/README.md` workstream table. Do not edit other streams' paths.

## Jam multiplayer quickstart

One shared feed per jam (`workspace_key = jam:{jam_id}`). Seed items promote into the jam catalog on **create/join**; local TUI snapshots stay client-side until you pass them as `seed.items`.

```bash
BASE="${FEEDER_BASE_URL:-http://127.0.0.1:8787}"

# 1) create jam (host plane)
CREATE=$(curl -sS -X POST "$BASE/v1/jams" \
  -H 'Content-Type: application/json' \
  -d '{"title":"hack night","origin":"alice","display_name":"Alice","seed":{"items":[{"id":"seed1","title":"starter note","text":"shared seed"}]}}')
echo "$CREATE" | jq .
JAM_ID=$(echo "$CREATE" | jq -r .jam_id)
TOKEN=$(echo "$CREATE" | jq -r .token)
HOST_PLANE=$(echo "$CREATE" | jq -r .plane_id)

# 2) join as bob
JOIN=$(curl -sS -X POST "$BASE/v1/jams/$JAM_ID/join" \
  -H 'Content-Type: application/json' \
  -H "X-Jam-Token: $TOKEN" \
  -d "{"origin":"bob","token":"$TOKEN","display_name":"Bob"}")
echo "$JOIN" | jq .
BOB_PLANE=$(echo "$JOIN" | jq -r .plane_id)

# 3) stream batch (ACP-shaped events; thoughts are dropped server-side)
curl -sS -X POST "$BASE/v1/jams/$JAM_ID/planes/$BOB_PLANE/stream" \
  -H 'Content-Type: application/json' \
  -H "X-Jam-Token: $TOKEN" \
  -d "{\"token\":\"$TOKEN\",\"events\":[{\"kind\":\"user_message\",\"text\":\"shipping the feed slice\",\"title\":\"bob\"}]}" | jq .

# 4) SSE live stream (long-lived; Ctrl-C to stop)
# curl -N "$BASE/v1/jams/$JAM_ID/stream?token=$TOKEN"
# Events: hello, plane, events, seed, ended, heartbeat

# 5) planes + feed query scoped to this jam
curl -sS "$BASE/v1/jams/$JAM_ID/planes" | jq .
curl -sS -X POST "$BASE/v1/feed/query" \
  -H 'Content-Type: application/json' \
  -d "{\"jam_id\":\"$JAM_ID\",\"limit\":5,\"context\":{\"recent_prompts\":[\"jam feed\"]}}" | jq '{sources: .meta.sources_used, n: (.items|length), titles: [.items[].title]}'

# 6) leave / end
curl -sS -X POST "$BASE/v1/jams/$JAM_ID/leave" \
  -H 'Content-Type: application/json' \
  -H "X-Jam-Token: $TOKEN" \
  -d "{\"token\":\"$TOKEN\",\"plane_id\":\"$BOB_PLANE\"}" | jq .
curl -sS -X POST "$BASE/v1/jams/$JAM_ID/end?token=$TOKEN" \
  -H "X-Jam-Token: $TOKEN" | jq .
```

**Lifecycle note:** promote-on-join writes seed `items` into the jam feed hints and the shared catalog under `workspace_key=jam:{id}`. A TUI’s local feed snapshot is **not** auto-uploaded — pass it explicitly as `seed.items` on create/join. Feed queries with `jam_id` merge those hints and generate under the jam workspace (one feed for the room).

Smoke: `./scripts/smoke_jam.sh` (server on `:8787` or `$FEEDER_BASE_URL`).

**Phases 1–4 live e2e (Railway production by default):**

```bash
./scripts/e2e-phases-1-4.sh
# or local: FEEDER_BASE_URL=http://127.0.0.1:8787 ./scripts/e2e-phases-1-4.sh
```

Mint a shareable jam: `./scripts/live-jam-share.sh "session name"`.

### Digests + invite

```bash
# room + plane LLM digests (fixture text when FEEDER_FIXTURE_MODE=1)
curl -sS "$BASE/v1/jams/$JAM_ID/brief" -H "X-Jam-Token: $TOKEN" | jq .

# compose invite tweet text (mock post)
curl -sS -X POST "$BASE/v1/jams/$JAM_ID/invite/post" -H "X-Jam-Token: $TOKEN" | jq .
```

### Grok Build TUI (product path)

```bash
export FEEDER_BASE_URL=http://127.0.0.1:8787
export FEEDER_USER_ID=alice
# in grok-build:
#   /feeder                  # open dock
#   /feeder jam start demo   # promote personal slate → shared jam
#   /feeder jam invite       # join URL + invite text
# peer:
#   /feeder jam join '<join_url>'
# both type prompts → uplink stream events; shared feed; plane strip
#   /feeder jam leave|end    # snapshot to ~/.grok/feeder/jams/ + local feed
```
