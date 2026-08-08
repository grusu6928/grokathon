# grokathon

Dev environment for tomorrow's Grok hackathon. Stack not chosen yet —
`starters/` has a working, verified reference client per language so
whichever direction the idea takes, you're not writing Grok plumbing live.

## Quick start (once you have the API key)
```
cp .env.example .env      # fill in XAI_API_KEY
source scripts/env.sh
make run-go      # or run-node / run-python
```
All three starters do the same two things: a streaming chat call and a
tool-calling call, against `grok-4.5` via the OpenAI-compatible endpoint
(`https://api.x.ai/v1`). Deps are already installed (`starters/node/node_modules`,
`starters/python/.venv`) so this works even offline.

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
