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
    mutes: list[str] | None = None,
) -> list[str]:
    """Return short X-safe search queries (no invalid operators). Improved for pack: up to 6 distinct, respects mutes."""
    ctx = context or {}
    phrases: list[str] = []
    mutes = mutes or []
    mute_set = {m.lower() for m in mutes}

    def add_phrase(raw: str, max_words: int = 6) -> None:
        raw = _clean_phrase(raw)
        if not raw:
            return
        toks = _tokens(raw)
        if not toks:
            return
        phrase = " ".join(toks[:max_words])
        if len(phrase) >= 3 and not any(mut in phrase.lower() for mut in mute_set):
            phrases.append(phrase)

    err = (ctx.get("error_snippet") or "").strip()
    if err:
        add_phrase(err.splitlines()[0][:160], max_words=5)

    prompts = ctx.get("recent_prompts") or []
    if isinstance(prompts, str):
        prompts = [prompts]
    for p in prompts[:6]:  # more prompts for diversity
        add_phrase(str(p)[:200], max_words=6)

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

    # Dedup case-insensitive, prefer longer/more specific, respect mutes again
    seen: set[str] = set()
    terms: list[str] = []
    for p in sorted(phrases, key=len, reverse=True):  # longer first for diversity
        key = p.lower()
        if key in seen:
            continue
        words = p.split()
        if len(words) == 1 and words[0].lower() in _STOP:
            continue
        if len(p) < 3:
            continue
        seen.add(key)
        terms.append(p[:80])
        if len(terms) >= limit:
            break

    if not terms:
        terms = [
            "rust programming",
            "software engineering",
            "developer tools",
            "ai coding assistant",
            "tui interface",
            "database indexing",
        ]
    return terms[:limit]


def expand_query_variants(term: str) -> list[str]:
    """Produce alternate X search phrasings for multi-param fanout.

    Keeps queries operator-safe (no bare colons). Used by mixer.build_query_pack.
    """
    t = _clean_phrase(term)
    if not t:
        return []
    words = t.split()
    out: list[str] = []
    # Shorter core (first 2–3 tokens)
    if len(words) >= 3:
        out.append(" ".join(words[:2]))
        out.append(" ".join(words[:3]))
    elif len(words) == 2:
        out.append(words[0])
    # Dev-flavored expansions
    core = " ".join(words[:3]) if words else t
    suffixes = [
        "debugging",
        "best practices",
        "performance",
        "tutorial",
        "open source",
    ]
    for sfx in suffixes:
        # Avoid "foo debugging debugging"
        if sfx.lower() in core.lower():
            continue
        out.append(f"{core} {sfx}")
        if len(out) >= 4:
            break
    # Dedup
    seen: set[str] = set()
    uniq: list[str] = []
    base_l = t.lower()
    for p in out:
        key = p.lower().strip()
        if not key or key == base_l or key in seen or len(key) < 3:
            continue
        seen.add(key)
        uniq.append(p[:80])
    return uniq
