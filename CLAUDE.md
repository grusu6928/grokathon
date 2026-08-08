# grokathon

One-day hackathon project built on xAI's Grok API. Stack for the actual
project isn't chosen yet — `starters/{go,node,python}` are working
reference clients (chat, streaming, tool-calling) against Grok, kept only
as copy-from boilerplate. Once we pick a real project direction, that
becomes the actual app; delete the unused starters then.

## Grok API
- OpenAI-compatible. Base URL `https://api.x.ai/v1`, `Authorization: Bearer $XAI_API_KEY`.
- Default model: `grok-4.5` (general/agentic/coding/vision). `.env.example` has the vars.
- Never print, log, or read `.env` contents into chat — hooks block this, don't work around them.

## Commands
- Go: `cd starters/go && go run .`
- Node: `cd starters/node && npm start`
- Python: `cd starters/python && ./.venv/bin/python main.py`
- `source scripts/env.sh` loads `.env` into the current shell.

## Ground rules (hackathon mode)
- Ship the demo path first. No new abstractions, config layers, or "for later"
  code unless asked. Three similar lines beats a premature helper.
- Prefer editing existing files over creating new ones.
- Commit at every working milestone (use `/demo-checkpoint`), not continuously.
- If stuck >15 min on one bug, say so — don't silently keep grinding.
- Judges see the demo, not the architecture. Bias toward what's visibly working.
