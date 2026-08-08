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
