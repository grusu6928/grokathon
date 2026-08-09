"""Curate X-compatible search terms from live harness context + usage."""

from __future__ import annotations

import re
from typing import Any

_STOP = {
    "the", "a", "an", "and", "or", "to", "of", "in", "on", "for", "is", "it",
    "this", "that", "with", "from", "as", "at", "be", "by", "we", "you", "i",
    "my", "our", "fix", "please", "help", "me", "how", "what", "why", "can",
    "could", "would", "should", "just", "like", "using", "use", "into", "about",
    "failed", "error", "exception",
}

# X recent search treats bare FOO: as operators — strip those.
_BAD_OP = re.compile(r"[:\"'()\[\]{}]")
# Allow short tech acronyms (LLM, API, RLS, GPU…) — 2+ chars alnum.
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_./-]{1,40}")
_CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\W|$)|\d+")
# Keep these even if short / in stop-adjacent forms
_KEEP = {
    "llm", "llms", "gpt", "api", "apis", "rls", "gpu", "cpu", "tui", "cli",
    "oauth", "jwt", "sql", "http", "tcp", "rpc", "sdk", "ide", "ci", "cd",
    "rag", "nlp", "ml", "ai", "db", "ux", "ui", "ios", "wasm", "k8s",
}


def _clean_phrase(s: str) -> str:
    s = _BAD_OP.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _tokens(s: str) -> list[str]:
    out = []
    for t in _TOKEN.findall(s):
        tl = t.lower().rstrip("s") if len(t) > 3 else t.lower()
        # normalize trailing plural for keep-list check
        keep = t.lower() in _KEEP or tl in _KEEP
        if not keep and (t.lower() in _STOP or t.isdigit() or len(t) < 3):
            continue
        if keep and len(t) < 2:
            continue
        # split CamelCase Error names into words for search
        parts = _CAMEL.findall(t)
        if len(parts) > 1 and any(c.isupper() for c in t) and not keep:
            for p in parts:
                pl = p.lower()
                if pl in _STOP and pl not in _KEEP:
                    continue
                if len(p) >= 2:
                    out.append(p)
        else:
            out.append(t)
    return out


def curate_search_terms(
    context: dict[str, Any] | None = None,
    usage: list[dict[str, Any]] | None = None,
    *,
    limit: int = 6,
) -> list[str]:
    """Return short X-safe search queries (no invalid operators)."""
    ctx = context or {}
    phrases: list[str] = []

    def add_phrase(raw: str, max_words: int = 6) -> None:
        raw = _clean_phrase(raw)
        if not raw:
            return
        toks = _tokens(raw)
        if not toks:
            return
        # Prefer multi-word technical phrases
        phrase = " ".join(toks[:max_words])
        if len(phrase) >= 4:
            phrases.append(phrase)

    err = (ctx.get("error_snippet") or "").strip()
    if err:
        add_phrase(err.splitlines()[0][:160], max_words=5)

    prompts = ctx.get("recent_prompts") or []
    if isinstance(prompts, str):
        prompts = [prompts]
    for p in prompts[:5]:
        # Prefer keeping the full technical phrase (e.g. "how LLMs work")
        add_phrase(str(p)[:160], max_words=8)

    diff = (ctx.get("diff_summary") or "").strip()
    if diff:
        add_phrase(diff[:120], max_words=5)

    for f in (ctx.get("open_files") or [])[:6]:
        base = str(f).rsplit("/", 1)[-1]
        stem = base.rsplit(".", 1)[0]
        add_phrase(stem.replace("_", " ").replace("-", " "), max_words=4)

    for ev in usage or []:
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload") or {}
        t = ev.get("type")
        if t == "prompt" and payload.get("text"):
            add_phrase(str(payload["text"])[:160])
        if t == "error" and payload.get("snippet"):
            add_phrase(str(payload["snippet"])[:140])
        if t == "tool_end" and payload.get("name"):
            add_phrase(str(payload["name"]).replace("_", " "))

    # Dedup case-insensitive, drop tiny garbage
    seen: set[str] = set()
    terms: list[str] = []
    for p in phrases:
        key = p.lower()
        if key in seen:
            continue
        # drop single very generic tokens
        words = p.split()
        if len(words) == 1 and words[0].lower() in _STOP:
            continue
        if len(p) < 4:
            continue
        seen.add(key)
        terms.append(p[:80])

    if not terms:
        terms = [
            "rust programming",
            "software engineering",
            "developer tools",
        ]
    return terms[:limit]
