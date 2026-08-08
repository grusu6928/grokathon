# grokathon

Dev environment for the Grok hackathon. Project not locked yet — `starters/`
is generic, verified boilerplate for every xAI API surface, so whichever
direction the idea takes, nobody's writing Grok plumbing live. Candidate
project drafts live on feature branches (`feature/realmweaver`,
`feature/sidecar`).

This branch: **Sidecar** — a `grok-build` TUI mode that turns X from a
distraction into a context-aware feed while coding (see
`docs/PROTOCOL.md` for the full design, feature set, and build plan).

## Quick start (once you have the API key)
```
cp .env.example .env      # fill in XAI_API_KEY
source scripts/env.sh
make run-go      # or run-node / run-python
```
All three starters do the same two things against `grok-4.5` via the
OpenAI-compatible endpoint (`https://api.x.ai/v1`): a streaming chat call
and a tool-calling call. Deps are already installed (`starters/node/node_modules`,
`starters/python/.venv`) so this works even offline.

The Go starter additionally has working (compiled, not yet live-tested —
needs a real key) clients for the other two surfaces:
- `starters/go/grok/imagine.go` — image gen, video gen, and video
  *extension* (last-frame chaining) against the real endpoints
  (`/v1/images/generations`, `/v1/videos/generations`, `/v1/videos/extensions`).
- `starters/go/grok/voice.go` — realtime speech-to-speech over the
  `wss://api.x.ai/v1/realtime` protocol: session config, tool-calling
  inside a voice session, text-turn testing without a mic yet.

## What's set up
- `.claude/agents/` — `ideator`, `scaffolder`, `debugger`, `demo-prep`
  subagents for the idea -> scaffold -> build -> pitch loop. Claude will
  route to them automatically based on what you ask; you can also address
  one directly ("use the ideator agent to...").
- `.claude/skills/demo-checkpoint/` — run `/demo-checkpoint` at every working
  milestone to commit + tag a safe fallback state.
- `.claude/settings.json` — hooks that block Claude from writing to or
  reading `.env`, plus a macOS notification when Claude is waiting on you.
- `CLAUDE.md` — the ground rules (ship the demo path, no premature
  abstraction, commit at milestones).

## Once the idea is locked
Delete the two unused `starters/*` directories, and let the `scaffolder`
agent turn the chosen one into the real project skeleton.
