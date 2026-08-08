# Realmweaver shared contract — DRAFT, confirm with team before building on it

This is a strawman so the 9am "agree the contract" conversation is a 10-minute
review-and-adjust instead of designing from scratch. Nothing here is final —
change whatever doesn't survive contact with Abi and the third teammate.

## Why this exists

Three people build three subsystems in parallel starting hour 1. They can
only do that without blocking each other if the shape of the shared state
and the messages that mutate it are agreed *before* anyone writes code
against them.

## World state (owned by George's subsystem, read by everyone)

```json
{
  "location_id": "clearing-01",
  "version": 4,
  "description": "A moss-lit clearing, three paths diverging.",
  "video_url": "https://.../clearing-01-v4.mp4",
  "exits": ["cave-mouth", "river-bend", "old-road"],
  "npcs_present": ["blacksmith-01"],
  "players_present": ["player-abc"]
}
```

`version` increments on every mutation to that location — it's the
concurrency guard: a client sending an action against a stale version gets
rejected with the current version, not silently overwritten.

## WebSocket messages — client to server

| type | payload | who sends it |
|---|---|---|
| `player.join` | `{player_id, name}` | client, on connect |
| `player.action` | `{player_id, location_id, location_version, action}` | client, e.g. `action: "move:cave-mouth"` |
| `player.speak` | `{player_id, npc_id, text}` | client, from a voice-session transcript |

## WebSocket messages — server to client (broadcast to everyone in the location)

| type | payload | trigger |
|---|---|---|
| `location.update` | full location object above | new version generated (real or speculative-resolved) |
| `location.pending` | `{location_id, eta_ms}` | action accepted, generation in flight, no speculative hit |
| `player.moved` | `{player_id, from, to}` | any player's move resolves |
| `npc.said` | `{npc_id, player_id, text}` | NPC dialogue turn completes |
| `action.rejected` | `{reason, current_version}` | stale-version conflict |

## Speculative pre-generation (internal to George's subsystem, not exposed over the wire)

For the currently-active location, maintain a small in-memory map of
`predicted_action -> in-flight generation job`. On `player.action`, check
the map first:
- hit → resolve immediately (or await the in-flight job) → broadcast
  `location.update`
- miss → broadcast `location.pending`, generate for real, then
  `location.update`

Track hit/miss as a running counter — that's the number the demo shows live.

## Open questions for the 9am sync

- Auth: is this single-session-per-hackathon (no real accounts), or do we
  need any player identity beyond a client-generated UUID?
- Does `player.speak` carry raw transcript text only, or do we also pass
  through Voice's own turn/interruption events?
- Where does NPC memory retrieval hook in — server-side before the LLM
  call, keyed on `(player_id, npc_id)`?
