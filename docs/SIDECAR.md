# SIDECAR — the feed that watches you work

**One-liner:** a scrollable feed pane beside grok-build (or any working
session — coding or pure ideation) that synthesizes content *about your own
work* while you work: real X posts relevant to what you're building,
Imagine-rendered visuals of the ideas you're forming, and runnable
grok-build artifacts of things you just described. It only moves while
you're waiting on the agent; it freezes the moment you type.

Everyone tabs to x.com when their agent starts grinding. SIDECAR keeps the
dopamine in the terminal and points it at your own project.

## The feed: live mixed media, curated — never generated "just because"

The feed is a single live stream of text, images, and video — pulled from
X or generated — in whatever mix the moment calls for. Each cycle, the
**curator** (grok-4.5, seeded by the distiller's read of the session)
decides what the most valuable next card is:

| Curator action | Source | When it's chosen |
|---|---|---|
| Pull | `x_search` via `POST /v1/responses` (verified; 2-4 min latency hides inside agent-wait windows) | Default. Real posts — text, images, native video — about the exact API/idea in the session: prior art, same-bug threads, releases |
| Render | Grok Imagine | ONLY when visualizing earns its cost: a genuinely new idea formed in the session and seeing it would sharpen it. Every generated card carries the curator's one-line justification |
| Build | grok-build | The user described something small enough to hand back runnable: "the 20-line PoC of what you just said," applyable with a keypress |
| Hold | — | Nothing worth showing beats filler. An empty slot is a feature |

Generation-on-justification is also a pitch line: every AI feed today
generates to fill space; this one has to argue for each card it makes.

## Architecture

- **Context distiller** — grok-4.5 over session-transcript deltas, fed by
  hook taps (`UserPromptSubmit`, `PostToolUse`, `SessionStart`). Maintains
  "what are they working on + what's new since last tick." Session-agnostic:
  works for non-coders ideating in chat, not just code.
- **Attention-aware scheduler** — hooks mark when the agent starts a long
  run: feed generates + advances ONLY in those windows; freezes on typing.
  This is the "hard part" slide: doomscrolling with a governor.
- **Generators** — three queues (x_search prefetch / Imagine / grok-build)
  filled during wait windows; capped against the shared quota pool.
- **Pane renderer** — separate process beside the TUI (plugins can't add
  internal panes), inline images via iTerm2/kitty protocol, keyboard scroll.

## Voice (stretch #1, only where it's genuinely useful)

**Ambient ideation mic:** spoken thoughts become feed seeds — mutter "I
wonder if anyone's done X" and a card about X materializes, no keystroke.
Plus hands-free control while scrolling ("save that", "more like this").
NOT doing: feed narration aloud — bolted-on, bad in a shared room.

## Split (~6h wall remaining)

| Who | What | h |
|---|---|---|
| George | Hook taps + context distiller | 1.5 |
| George | x_search prefetcher + curation loop | 1.5 |
| George | Imagine + grok-build generator queues, attention-state machine, quota caps | 2 |
| Abi | Pane renderer (inline images, scroll, layout) — Beauty is a formal judging criterion; this pane IS the product on stage | 2.5 |
| Abi | Card design + feed UX polish | 1.5 |
| Abi | Install page + counter (Most Users evidence) | 1 |
| Both | Integration + rehearsal + fallback recording | 1.5 each |

Cut line, in order: Build cards → install counter → generated video
(pulled video + static images stay). Never cut: distiller, curator with
pull cards, freeze-on-typing.

## Kill-risks (burn down by deadline)

1. **Terminal image rendering** (iTerm2 vs kitty vs neither) — 30-min
   spike by 3:15pm; fallback: styled text cards + open-image keypress.
2. **Quota pool burn** (scout: multiple teams publicly drained theirs
   today) — hard caps per generator; images before video; check console
   headroom NOW.
3. **x_search relevance junk** on niche session context — one curation-
   prompt iteration with a real session by 3:45pm.
4. **Demo pacing** — a feed that updates on 2-4 min latency needs
   pre-warmed content for the stage demo; never demo cold.

## Demo script (3 min)

1. Split screen: grok-build starts a long build → the feed WAKES — real
   posts about the exact API in use scroll in.
2. Type a new idea into the session → ~90s later it comes back as an
   Imagine-rendered Idea card. ("It saw me thinking.")
3. Start typing code → feed freezes mid-scroll. (The applause beat —
   "engagement with a governor.")
4. Synth card: "the PoC of what you described" → applied with a keypress.
5. "Everyone in this room tabbed to x.com today while your agent worked.
   Install it." QR up. Counter on screen.

## Judging axes

- **Adoption:** installs + cards-served counter, live URL.
- **Usefulness:** kills the tab-to-X flow break; works for non-coders too.
- **Complexity:** attention-aware scheduling + context distillation under
  hook constraints (5s, fire-and-forget) + three async generator queues.
- **Beauty:** the pane itself — Abi's surface, formally scored on Devpost.
- **Business:** developer attention is the scarcest resource in the
  agent-wait era; every agent-tool vendor wants the wait window.
