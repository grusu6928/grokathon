"""Voyage AI embeddings client — single entrypoint for all embed calls.

Uses voyage-3 (1024-d) by default. input_type: query | document.
"""

from __future__ import annotations

import logging
from typing import Literal, Optional, Sequence

from app.config import Settings, get_settings

log = logging.getLogger("feeder.embeddings")

InputType = Literal["search_document", "search_query", "document", "query"]


def _voyage_input_type(input_type: InputType) -> str:
    """Map internal names to Voyage input_type values."""
    if input_type in ("search_query", "query"):
        return "query"
    return "document"


class EmbeddingsClient:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._client = None

    @property
    def available(self) -> bool:
        return self.settings.has_voyage

    def _get_client(self):
        if self._client is None:
            import voyageai

            self._client = voyageai.Client(api_key=self.settings.voyage_api_key)
        return self._client

    def embed(
        self,
        texts: Sequence[str],
        *,
        input_type: InputType = "search_document",
    ) -> list[Optional[list[float]]]:
        """Embed texts. Returns list aligned with input; None entries on failure."""
        if not texts:
            return []
        if not self.available:
            return [None] * len(texts)

        cleaned = [t if t and str(t).strip() else " " for t in texts]
        vtype = _voyage_input_type(input_type)
        try:
            client = self._get_client()
            # voyageai Client.embed(texts, model=..., input_type=...)
            resp = client.embed(
                cleaned,
                model=self.settings.voyage_embed_model,
                input_type=vtype,
            )
            embeddings = list(resp.embeddings)
            out: list[Optional[list[float]]] = []
            for emb in embeddings:
                out.append(list(emb) if emb is not None else None)
            while len(out) < len(texts):
                out.append(None)
            return out[: len(texts)]
        except Exception as e:
            log.warning("voyage embed failed: %s", e)
            return [None] * len(texts)

    def embed_query(self, text: str) -> Optional[list[float]]:
        return self.embed([text], input_type="search_query")[0]

    def embed_document(self, text: str) -> Optional[list[float]]:
        return self.embed([text], input_type="search_document")[0]


_default: EmbeddingsClient | None = None


def get_embeddings() -> EmbeddingsClient:
    global _default
    if _default is None:
        _default = EmbeddingsClient()
    return _default
