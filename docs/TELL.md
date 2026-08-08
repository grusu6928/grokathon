# TELL — the coding agent that reads your face

**One-liner:** a grok-build plugin + camera sidecar that watches your
reactions while the agent works, classifies them with grok-4.5 vision, and
steers the agent off approaches you visibly hate — without you typing a
word. Every reaction is a labeled RLHF signal attributed to a specific
agent action: the feedback channel every agent lab wants and none
instrument.

## Verified architecture (hook spec checked against docs.x.ai)

Hooks are 5s fire-and-forget scripts; only `PreToolUse` blocks, via
`{decision: deny, reason}` — the reason string is the ONLY model-visible
channel. So:

- **Sidecar (persistent process)** owns everything stateful: camera
  capture, reaction windows, grok-4.5 vision classification, per-user
  baseline calibration, the intervention policy, the reaction ledger.
- **Hook taps (thin, <5s):**
  - `PostToolUse` → HTTP ping sidecar: "agent just presented output,
    capture the next 2-3s of face."
  - `PreToolUse` → query sidecar: negative affect since last action?
    → exit 2 + deny reason carrying the signal ("user grimaced at the
    proposed refactor — reconsider") → agent changes course aloud.
  - `SessionStart` → begin baseline calibration.
- Steering is quantized to tool-call boundaries. That's fine — the demo
  beat IS "agent tries to continue, gets steered, pivots visibly."

**Signal tiers:** deliberate gestures (nod/shake) = reliable tier, always
works on stage. Spontaneous emotion = wow tier. Calibrate per-user resting
face in first 10s ("resting dev face reads as annoyed").
**Sampling:** event-triggered windows only (never continuous streaming) —
frames batched into one contact-sheet image per vision call.

## Split

| Who | What | h |
|---|---|---|
| George | Sidecar core: reaction-window state machine, vision classification loop, baseline calibration | 3 |
| George | Intervention policy: soft (annotate) vs hard (deny) thresholds, debounce, ledger | 2.5 |
| George | Hook scripts + plugin packaging (installable via /plugin, one command) | 1.5 |
| Abi | Camera capture + reaction recorder (browser page, getUserMedia) | 2.5 |
| Abi | Live overlay: emotion timeline + intervention log on screen (the demo surface) | 2.5 |
| Abi | Onboarding page + install counter (Most Users evidence) | 1.5 |
| Both | Integration + rehearsal under venue lighting + fallback recording | 1.5 each |

~16.5 person-hours vs ~16 available. **Cut line, in order:** install
counter → emotion tier (gestures stay) → overlay polish.

## Kill-risks (burn down by deadline)

1. **Vision latency >3s per window** → contact-sheet batching; verify with
   real key by 2:30pm.
2. **Deny-reason not surfaced to model** (fail-open semantics) → verify by
   2:30pm with a live grok-build session; fallback: fork grok-build
   (Apache 2.0, local builds explicitly permitted, no PR needed) and patch
   affect injection into the conversation loop directly. Fork also unlocks
   mid-stream interruption — keep as the ~7pm encore if ahead of schedule,
   but the PLUGIN stays the distribution path (one-command install =
   the Most Users counter; a forked binary gets zero room installs).
3. Also capture the typing window: `UserPromptSubmit` tap → sidecar samples
   user mood while the prompt was written → pre-arms the intervention
   threshold before the agent acts.
3. **Stage lighting breaks classification** → gesture tier is the
   rehearsed script; emotion tier is the encore if it's working.

## Demo script (3 min)

1. Live: agent proposes an ugly refactor → George grimaces → overlay shows
   "negative affect captured → attributed to diff #4" → agent's next
   action denied with reason → agent says it's changing approach. No
   keyboard touched.
2. Deliberate head-shake mid-plan → hard steer, instantly.
3. The ledger: "N reactions captured today, each attributed to a specific
   agent action — this is an RLHF dataset that didn't exist this morning."
4. Room stat: installs from the audience (one command, marketplace-style).

## Judging axes

- **Adoption:** install counter + reactions-captured counter, live.
- **Usefulness:** hands-free steering (also a real accessibility story).
- **Complexity:** the intervention policy + event-attributed affect under
  a 5s/sync-only hook constraint — shown as one architecture slide.
- **Business:** "facial reactions as attributed RLHF labels" — telemetry
  xAI itself would want.
