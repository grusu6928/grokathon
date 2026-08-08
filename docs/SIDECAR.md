# SIDECAR — consolidated design doc (single source of truth)

Supersedes Abi's draft (`docs/PROTOCOL.md`, now removed) and George's
earlier SIDECAR.md. Decisions below are LOCKED unless both agree otherwise.

**One-liner:** a live feed inside grok-build's TUI, built from *your
current problem* — real X posts, Grok-condensed digests, and (only when
justified) generated media — that wakes while your agent works and freezes
when you type. Turns X from a distraction away from building into an input
for building.

## Locked decisions

1. **Fork the TUI** (Abi's finding): plugin system has no UI surface.
   Clone the `ActiveView::AgentDashboard` pattern in `xai-grok-pager` →
   `ActiveView::Sidecar`, hotkey in `event_loop.rs`. Reuse
   `terminal::image::fit_image_to_cells` + `inline_media_ffmpeg.rs`
   (poster frames; no live in-TUI video playback).
2. **Live ambient feed** (George's call, resolves the one open conflict):
   the pane is ambient — it WAKES when the agent starts a long run,
   FREEZES the instant you type, hotkey focuses it for scrolling. Not
   bounded-toggle-only; but Abi's other guardrails stay: every synthetic
   card visibly tagged `AI-generated`, content is query-scoped to current
   context (no engagement-bait replenishment), curator may HOLD (empty
   beats filler), auto-return focus to code on action or idle.
3. **Curator model** (George's): each cycle the curator picks
   pull (`x_search` — real posts: text/images/native video) /
   digest (LLM condenses threads into one card) /
   render (Imagine — ONLY when visualizing a newly-formed idea earns its
   cost; card carries a one-line justification) /
   hold. Generation is argued-for, never filler.
4. **No code-gen cards** (Abi's cut) — v2 roadmap, not tonight.
5. **No algorithmic "For You" feed** — the endpoint does not exist (X API
   exposes only reverse-chronological Following). Dropped, not deferred.
6. **Build-in-public draft** (Abi's): post drafted ONLY from real
   `git diff`/commits, shown with literal diff lines beside the generated
   text, explicit approval, never auto-post.
7. **Voice = 30s spoken briefing** on feed wake/focus (TTS via existing
   `voice.go` session client). Ambient ideation mic = stretch, after
   everything else.
8. **Security (Abi's, verbatim):** ONE outbound filter on every payload
   built from files/diffs/errors — gitignore-aware drop + key-shaped
   string redaction (`sk-`, `AKIA…`, high-entropy 32+). The
   `guard-secrets.sh` Claude-hook protects nothing at Sidecar runtime;
   this is new code. Click-to-import (if built): imported post text is
   delimited untrusted data, links stripped.

## Answered questions (were open in Abi's draft)

- **`x_search` is provisioned TODAY** on the xAI key: `POST
  /v1/responses` with `tools:[{"type":"x_search"}]` — verified working
  this afternoon (note: `live_search` tool name is dead, HTTP 410).
  Latency 2-4 min/query → hidden by wait-window prefetch (below).
- **X API creds fully wired** in `.env` (5 values; OAuth 1.0a user-context
  tested 200 as @grusu10). Only needed for build-in-public POSTING.
  ⚠ Access Token is currently **Read-only** — flip app to Read & Write +
  regenerate + re-inject before the draft feature can post.
- **Demo repo:** seeded fixture repo with a known error + diff, so
  context extraction is deterministic on stage. Build it during rehearsal
  hour, not before.

## Anti-collision architecture (the whole point of this section)

Two components, two codebases, ONE interface. Nobody edits the other's
tree.

- **Abi owns the fork** (grok-build Rust repo): `ActiveView::Sidecar`
  view — layout, render, scroll, hotkey, inline images, wake/freeze
  display states, confirm screen UI. Talks ONLY to the brain's local API.
- **George owns the brain** (`sidecar/` in THIS repo, Go): context
  distiller (open file / last error / recent diff → query), `x_search`
  prefetcher + cache, curator, digest generation, Imagine calls, voice
  briefing synthesis, outbound secret filter, draft-post generation + X
  posting client. Serves the local API.

### The contract — localhost:7717, JSON (frozen; changes need both)

```
GET  /state
  -> { "mode": "waiting|active",        // waiting = agent grinding, feed may advance
       "context": "one-line summary of current problem" }

GET  /cards?since=<seq>
  -> { "cards": [ {
         "id": "c123", "seq": 42,
         "kind": "real|digest|render|draft-post|voice-briefing",
         "title": "...", "body": "...",
         "media_url": "https://... (optional)",
         "source_url": "https://x.com/... (real cards)",
         "generated": true|false,        // drives the AI-generated tag
         "justification": "... (render cards only)",
         "diff_context": "... (draft-post cards only: literal diff lines)"
       } ] }

POST /action  { "card_id": "c123", "action": "save|dismiss|approve_post" }
  -> approve_post is the ONLY path that posts to X. Brain re-checks the
     outbound filter before posting regardless of UI confirm.

GET  /briefing.wav   // current voice briefing audio, TUI plays it
```

TUI polls `/cards` on a timer while `mode=waiting`; renders freeze locally
on keystroke (no brain roundtrip needed).

## Schedule (~2:50pm now, judging ~10pm)

| When | Abi (fork) | George (brain) |
|---|---|---|
| now–4:00 | Spike: `ActiveView::Sidecar` clone renders static mock cards from a fixture JSON. Do NOT re-read the whole pager crate | Brain skeleton + context distiller + `x_search` prefetch loop hitting real API; cards served on the contract |
| 4:00–5:30 | Real cards + inline images + wake/freeze states | Curator + digests + secret filter |
| 5:30–6:30 | **Integration** on the real contract; first end-to-end card | same |
| 6:30–8:00 | Confirm screen + polish (Beauty is formally judged) | Voice briefing + build-in-public drafts + Imagine render path |
| 8:00–9:00 | Rehearsal on fixture repo, record fallback clip (rate-limit/wifi flake is the #1 failure mode), quota headroom check | same |
| 9:00+ | Buffer + pitch | Buffer + pitch |

**Cut line, in order:** Imagine render cards → click-to-import (already
stretch) → voice briefing → build-in-public. Never cut: distiller, real
cards via prefetch, wake/freeze, AI-generated tags, secret filter.

## Kill-risks

1. **TUI fork sprawl** — if the Sidecar view isn't rendering mock cards by
   4pm, fall back to a separate terminal pane talking to the same
   contract. The brain doesn't care who renders it.
2. **`x_search` relevance junk** — one curation-prompt iteration against
   real session context by 4:30pm.
3. **Quota pool burn** — curator caps + check console headroom at 4pm and
   7pm (multiple teams publicly drained theirs today).
4. **Read-only access token** — regenerate before 6:30pm or build-in-
   public demos with a mocked "posted" state.

## Demo script (3 min)

1. Split screen on the fixture repo: agent starts a long build → feed
   WAKES: real posts about the exact error on screen.
2. Digest card condenses three scattered threads → voice speaks the 30s
   briefing.
3. User types → feed freezes mid-scroll (the applause beat: "engagement
   with a governor").
4. New idea typed into the session → Imagine render card appears WITH its
   justification line visible.
5. Build-in-public: draft shown beside the literal diff → explicit
   approve → it's live on X. "X stopped being where focus goes to die."

## Judging axes

- **Usefulness:** kills the tab-to-X flow break; the feed is your problem,
  not an algorithm's engagement target.
- **Beauty:** the in-TUI pane, native to grok-build's own design language.
- **Complexity:** context distillation + curator + wait-window prefetch
  hiding 2-4 min search latency + a real fork of xAI's own TUI.
- **Business:** every agent-tool vendor wants the wait window; this fills
  it with the user's own work instead of someone else's feed.
