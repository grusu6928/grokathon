# Sidecar — design doc, DRAFT

Turns X from a distraction away from building into an input for building.
One hotkey inside `grok-build`'s TUI toggles between normal coding and a
feed built from *your current problem*, not an algorithm optimizing for
time-on-app. Nothing here is final — this is the pre-build alignment doc,
same job `docs/PROTOCOL.md` did for Realmweaver: a 10-minute
review-and-adjust instead of designing from scratch at hour 0.

## Locked decisions (don't relitigate mid-build)

- **Real integration, not a lookalike standalone app.** Sidecar ships as a
  new mode inside `xai-grok-pager` (grok-build's TUI crate), not a separate
  tool styled to resemble one.
- **Feed quality is the whole thesis.** No code generation in scope. The
  build-in-public draft and digest cards are the entire deliverable. Code
  suggestions fed by feed content are an explicit v2/roadmap item, not
  something the demo needs to prove.
- **`grok-build` has no algorithmic-feed API to integrate.** X's API only
  exposes the chronological Following timeline (`reverse_chronological`),
  never the algorithmic For You feed. This was in the original ask and is
  dropped — not deferred, dropped, because the endpoint doesn't exist.

## Why a fork and not a plugin

Checked before committing hours to it: `grok-build`'s plugin system
(skills/commands/agents/hooks/MCP servers) has **no UI-injection surface**.
Hooks are stdin/stdout JSON decisions; MCP tools return text into the
model's context. Neither can open a modal, swap the visible pane, or render
a custom view. The existing modals (`ActiveModal` in `views/modal.rs`) are
a closed enum of purpose-built variants (`CommandPalette`, `Settings`,
`DocViewer`, …) — no generic "render arbitrary content" variant exists.

The pager does have the shape we need already, though:
`AppView.dashboard` / `ActiveView::AgentDashboard` is a toggleable
full-pane mode with its own `layout` / `render` / `peek` / `state`
submodules that replaces the main view. **Sidecar clones this pattern** —
add `ActiveView::Sidecar` as a sibling, wire the hotkey in
`event_loop.rs`. Bounded, precedented core-crate work: follow a template
xAI already shipped, don't invent an extension mechanism.

Reuse, don't rebuild: `terminal::image::fit_image_to_cells` and
`inline_media_ffmpeg.rs` (video-frame extraction) already exist in this
codebase — a digest card with an image or a video-poster frame is a reuse,
not new sixel/kitty work. True in-terminal video playback is still out of
scope; a poster frame with a link is not.

## Feature set

### Must be real (this is the demo)
1. **Context extraction** — current open file, last terminal error, recent
   `git diff` → a search query. Doesn't need to be clever, needs to be
   reliable on the demo repo.
2. **`x_search` pull + relevance filter** — real live X posts matching the
   current problem. This is the product; if it's flaky, nothing else
   matters.
3. **Digest cards** — Grok LLM condenses scattered real threads into one
   card. Every synthetic card carries a visible `AI-generated` tag —
   mixing real and generated posts without labeling is the one thing not
   on the table regardless of time pressure.
4. **Voice briefing** — Grok Voice/TTS gives a ~30s spoken summary on
   mode-switch instead of a wall of text. `starters/go/grok/voice.go`
   already has a working realtime session client (text-turn tested,
   mic/speaker wiring is the remaining piece) — extend, don't rewrite.
5. **Build-in-public draft** — a draft post generated from the actual
   `git diff`/recent commits (never invented), shown with the literal diff
   lines next to the generated text, requiring explicit approval before
   anything posts. No auto-post, ever.

### Stretch (only after 1–5 are solid)
6. **Illustrative diagram cards** via Grok Imagine
   (`starters/go/grok/imagine.go` has working image-gen against
   `/v1/images/generations`) — reuses existing inline-image rendering,
   see above.
7. **Click-to-import** — pull a feed item's content back into coding
   context. Needs an explicit untrusted-content boundary (see Security) if
   built at all.

### Explicitly cut — roadmap only, not this build
- X algorithmic home feed (endpoint doesn't exist — see above).
- Pluggable/swappable feed-source architecture. Nobody judging a 6-hour
  demo cares about the abstraction layer; it's the first thing to cut
  under time pressure.
- Live in-TUI video playback (poster frames only, see above).
- Planning/ideation mode (explore-different-directions). A second product
  bolted onto this one — no connection to the core thesis, don't start it.
- Code suggestions from feed content (the v2 thesis extension).

## Data flow & security

Everything that leaves the machine — search queries built from file/diff/
error content, the digest-generation payload, and the build-in-public
draft's source diff — passes through **one outbound filter** before any
API call:
- Drop anything matching `.gitignore`.
- Regex/entropy scan for key-shaped strings (`sk-`, `sk_live_`,
  `AKIA[A-Z0-9]{16}`, high-entropy 32+ char tokens) and redact before the
  payload is built.

This is a new, small piece of code, not a repurposing of
`scripts/guard-secrets.sh` — that hook only blocks *Claude Code* from
reading/writing `.env` during this session; it has no relationship to
Sidecar's own runtime data path and doesn't protect it.

The build-in-public confirm screen renders the literal diff lines next to
the generated post text — no one-line "Post? Y/n". Under demo-time
pressure a reflexive keypress is exactly how a secret ships publicly if
the confirm step is just a caption.

If click-to-import is built: imported X post content is wrapped as
explicitly delimited untrusted data, never concatenated into anything
resembling an instruction/system prompt, and links are stripped. Feed text
is attacker-reachable input; treat it like one.

## UX: not a doomscroll with a productivity alibi

"This is research for my bug" is the same rationalization that makes
compulsive scrolling worse, not better — it removes the guilt that
currently closes the tab. Concrete, non-negotiable guardrails:
- The feed is **query-scoped**: it shows results for the current context,
  not a continuously replenishing stream.
- **No infinite scroll.** A bounded set of cards per toggle.
- **Auto-return to code mode** after idle timeout or when the user takes
  an action (e.g., approves/dismisses the draft post).
- Every synthetic card is tagged `AI-generated`, visibly, always.

## Hour-by-hour

- **Hours 1–2:** Clone the `AgentDashboard` → `ActiveView::Sidecar`
  pattern, wire the hotkey. This is a known task now, not exploration —
  don't let it sprawl into re-reading the whole pager crate.
- **Hours 2–4:** Context extraction → `x_search` client (new — nothing in
  `starters/` covers X API auth/search yet, only Grok APIs) → relevance
  filter → digest cards rendered in the new view, tagged.
- **Hours 4–5:** Voice briefing on toggle. Build-in-public draft + confirm
  screen, wired to the outbound secret filter.
- **Hours 5–6:** End-to-end rehearsal on the actual demo repo. Record a
  fallback clip in case of API rate-limiting or venue wifi flake during
  judging — every adversarial pass on this idea flagged live third-party
  API calls during judging as the single most likely failure point.

## Open questions for team sync

- Who's building the `x_search` client — new surface, not in
  `starters/go/grok/` yet (only chat/tools/imagine/voice exist). Needs its
  own auth (X API bearer token, separate from `XAI_API_KEY`) and its own
  entry in `.env.example`.
- Confirm X API search access is actually provisioned same-day (pay-per-
  use credits, no monthly minimum as of the current pricing model) —
  don't discover this is blocked mid-build.
- Mic/speaker wiring for `voice.go` is still unbuilt (session client is
  text-turn tested only) — who owns that, and is a text-only fallback
  briefing acceptable if it's not done by hour 4?
- Demo repo: build against this repo's own history, or a seeded fixture
  repo with a known error/diff so the demo path is reliable?
