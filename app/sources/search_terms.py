"""Curate X-compatible search terms from live harness context + usage.

Focus on *content* words from the user prompt — not conversational filler.
\"Tell me more about finetuning\" → [\"finetuning\", \"llm finetuning\", ...],
never \"Tell more\" or \"LLM give\".
"""

from __future__ import annotations

import re
from typing import Any

# Conversational / prompt filler — never become search terms or Matched labels.
_STOP = {
    "the", "a", "an", "and", "or", "to", "of", "in", "on", "for", "is", "it",
    "this", "that", "with", "from", "as", "at", "be", "by", "we", "you", "i",
    "my", "our", "fix", "please", "help", "me", "how", "what", "why", "can",
    "could", "would", "should", "just", "like", "using", "use", "into", "about",
    "failed", "error", "exception",
    # chatty prompt words
    "tell", "more", "give", "show", "explain", "describe", "need", "want",
    "know", "think", "look", "looking", "see", "get", "got", "make", "made",
    "really", "very", "also", "something", "anything", "stuff", "thing",
    "things", "info", "information", "details", "detail", "please", "thanks",
    "thank", "hey", "hi", "hello", "ok", "okay", "yes", "no", "maybe",
    "someone", "some", "any", "all", "does", "did", "doing", "done", "been",
    "being", "have", "has", "had", "will", "shall", "may", "might", "must",
    "than", "then", "there", "here", "when", "where", "who", "which", "whom",
    "your", "youre", "im", "ive", "dont", "cant", "wont", "its", "thats",
    "they", "them", "their", "there", "were", "was", "are", "am",
}

# X recent search treats bare FOO: as operators — strip those.
_BAD_OP = re.compile(r"[:\"'()\[\]{}]")
_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_./-]{1,40}")
_CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\W|$)|\d+")
# Keep short tech acronyms
_KEEP = {
    "llm", "llms", "gpt", "api", "apis", "rls", "gpu", "cpu", "tui", "cli",
    "oauth", "jwt", "sql", "http", "tcp", "rpc", "sdk", "ide", "ci", "cd",
    "rag", "nlp", "ml", "ai", "db", "ux", "ui", "ios", "wasm", "k8s",
    "lora", "qlora", "peft", "rlhf", "sft", "dpo",
}

# Domain expansions for common single-token topics
_TOPIC_EXPAND: dict[str, list[str]] = {
    "finetuning": ["fine tuning", "llm finetuning", "model fine-tuning", "lora finetuning"],
    "finetune": ["fine tune", "llm fine tune", "finetuning"],
    "fine-tuning": ["fine tuning", "llm finetuning"],
    "oauth": ["oauth refresh token", "oauth2", "token refresh"],
    "tokio": ["tokio async rust", "tokio spawn"],
    "async": ["async rust", "async await"],
    "embedding": ["vector embeddings", "voyage embeddings"],
    "rag": ["retrieval augmented generation", "rag pipeline"],
}


def _clean_phrase(s: str) -> str:
    s = _BAD_OP.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _is_content_token(t: str) -> bool:
    tl = t.lower()
    if tl in _KEEP:
        return True
    if tl in _STOP or t.isdigit():
        return False
    # Prefer real content: length >= 4, or 3-letter tech-ish
    if len(tl) >= 4:
        return True
    if len(tl) == 3 and tl.isalpha():
        return tl not in _STOP
    return False


def _tokens(s: str) -> list[str]:
    """Content tokens only (filler stripped)."""
    out: list[str] = []
    for t in _TOKEN.findall(s):
        tl = t.lower()
        keep = tl in _KEEP or tl.rstrip("s") in _KEEP
        if not keep and not _is_content_token(t):
            continue
        if keep and len(t) < 2:
            continue
        parts = _CAMEL.findall(t)
        if len(parts) > 1 and any(c.isupper() for c in t) and not keep:
            for p in parts:
                if _is_content_token(p) or p.lower() in _KEEP:
                    out.append(p)
        else:
            out.append(t)
    return out


def content_phrase(raw: str, *, max_words: int = 6) -> str:
    """Strip conversational fluff → content phrase suitable for Matched: labels."""
    raw = _clean_phrase(raw)
    if not raw:
        return ""
    toks = _tokens(raw)
    if not toks:
        return ""
    return " ".join(toks[:max_words]).strip()


def match_label_from_context(
    context: dict[str, Any] | None = None,
    *,
    fallback_terms: list[str] | None = None,
    min_chars: int = 6,
) -> str:
    """Best human-readable match label for the current session query."""
    ctx = context or {}
    prompts = ctx.get("recent_prompts") or []
    if isinstance(prompts, str):
        prompts = [prompts]
    for p in prompts:
        phrase = content_phrase(str(p), max_words=5)
        if len(phrase) >= min_chars:
            return phrase[:60]
    err = (ctx.get("error_snippet") or "").strip()
    if err:
        phrase = content_phrase(err.splitlines()[0], max_words=5)
        if len(phrase) >= min_chars:
            return phrase[:60]
    for t in fallback_terms or []:
        phrase = content_phrase(str(t), max_words=5)
        if len(phrase) >= min_chars:
            return phrase[:60]
        if len(str(t).strip()) >= min_chars and _is_content_token(str(t).split()[0]):
            return str(t).strip()[:60]
    return ""


def is_good_match_label(label: str) -> bool:
    """Reject garbage Matched chips like 'Tell more' or 'LLM give'."""
    s = (label or "").strip()
    if len(s) < 4:
        return False
    words = [w for w in s.split() if w]
    if not words:
        return False
    content = [w for w in words if _is_content_token(w)]
    filler = [w for w in words if w.lower() in _STOP]
    if not content:
        return False
    # Strong content: any word length >= 5 (finetuning, oauth, async…)
    strong = [w for w in content if len(w) >= 5]
    # Acronym-only + filler ("LLM give", "API more") is NOT enough
    acronyms = [w for w in content if w.lower() in _KEEP and len(w) <= 4]
    if not strong and acronyms and filler:
        return False
    if not strong and len(content) == 1 and len(content[0]) <= 4:
        # bare "llm" / "api" alone is too thin as a Matched label
        return content[0].lower() in _KEEP and len(words) == 1 and len(s) >= 3
    # Majority filler
    if filler and len(filler) >= len(content):
        return False
    return True


def curate_search_terms(
    context: dict[str, Any] | None = None,
    usage: list[dict[str, Any]] | None = None,
    *,
    limit: int = 6,
    mutes: list[str] | None = None,
) -> list[str]:
    """Return short X-safe *content* search queries (no chat filler)."""
    ctx = context or {}
    phrases: list[str] = []
    mutes = mutes or []
    mute_set = {m.lower() for m in mutes}

    def add_phrase(raw: str, max_words: int = 6) -> None:
        phrase = content_phrase(raw, max_words=max_words)
        if len(phrase) < 3:
            return
        if any(mut in phrase.lower() for mut in mute_set):
            return
        if not is_good_match_label(phrase) and len(phrase.split()) < 2:
            # allow strong single tokens (finetuning, oauth, tokio)
            w = phrase.split()[0].lower()
            if len(w) < 5 and w not in _KEEP:
                return
        phrases.append(phrase)

    err = (ctx.get("error_snippet") or "").strip()
    if err:
        add_phrase(err.splitlines()[0][:160], max_words=5)

    prompts = ctx.get("recent_prompts") or []
    if isinstance(prompts, str):
        prompts = [prompts]
    for p in prompts[:6]:
        add_phrase(str(p)[:200], max_words=6)
        # Also add domain expansions for head content token
        head = content_phrase(str(p), max_words=1).lower()
        for extra in _TOPIC_EXPAND.get(head, [])[:3]:
            add_phrase(extra, max_words=5)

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

    # Prefer longer / more specific first
    seen: set[str] = set()
    terms: list[str] = []
    for p in sorted(phrases, key=lambda x: (len(x.split()), len(x)), reverse=True):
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
            "machine learning",
            "software engineering",
            "developer tools",
            "llm fine tuning",
            "rust async",
            "database indexing",
        ]
    return terms[:limit]


def expand_query_variants(term: str) -> list[str]:
    """Alternate X search phrasings — content-preserving only."""
    t = content_phrase(term) or _clean_phrase(term)
    if not t or not is_good_match_label(t) and len(t.split()) < 1:
        return []
    words = t.split()
    out: list[str] = []

    # Known topic expansions
    head = words[0].lower() if words else ""
    for extra in _TOPIC_EXPAND.get(head, []):
        out.append(extra)

    # Shorter cores only if they remain contentful
    if len(words) >= 3:
        two = " ".join(words[:2])
        three = " ".join(words[:3])
        if is_good_match_label(two) or len(two) >= 8:
            out.append(two)
        out.append(three)
    elif len(words) == 2:
        # only emit single word if it's strong content
        if len(words[0]) >= 5 or words[0].lower() in _KEEP:
            out.append(words[0])

    core = " ".join(words[:3]) if words else t
    # Domain suffixes that add signal (not noise like "debugging" on finetuning)
    if any(k in core.lower() for k in ("fine", "train", "llm", "model", "lora")):
        suffixes = ["tutorial", "best practices", "huggingface"]
    elif any(k in core.lower() for k in ("async", "tokio", "rust")):
        suffixes = ["rust", "performance", "debugging"]
    else:
        suffixes = ["best practices", "tutorial"]
    for sfx in suffixes:
        if sfx.lower() in core.lower():
            continue
        candidate = f"{core} {sfx}"
        if is_good_match_label(candidate) or len(core) >= 5:
            out.append(candidate)
        if len(out) >= 5:
            break

    seen: set[str] = set()
    uniq: list[str] = []
    base_l = t.lower()
    for p in out:
        key = p.lower().strip()
        if not key or key == base_l or key in seen or len(key) < 3:
            continue
        # Drop variants that collapsed to filler
        if not is_good_match_label(p) and len(p.split()) < 2:
            continue
        seen.add(key)
        uniq.append(p[:80])
    return uniq
