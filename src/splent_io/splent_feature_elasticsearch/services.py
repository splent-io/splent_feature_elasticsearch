"""Generic Elasticsearch access for SPLENT products (infrastructure service).

A thin, domain-agnostic wrapper around the official ``elasticsearch`` client.
It owns no relational entity, so it is a plain service rather than a
repository-backed one. Consumer features decide *what* to index and *how* to
query; this service only provides the transport:

    es = service_proxy("ElasticsearchService")
    if es.available():
        es.ensure_index("posts", mappings={...})
        es.index_document("posts", post.id, {"title": post.title})

Degradation is explicit (soft-dependency pattern): ``available()`` never
raises — it returns False when Elasticsearch is disabled or unreachable — and
every other operation raises :class:`ElasticsearchUnavailable` on connection
failure so consumers can catch one clear exception and fall back (e.g. to a
SQL LIKE search).

Configuration (see config.py): ELASTICSEARCH_URL, ELASTICSEARCH_ENABLED.
Both are read from app.config when a Flask app context is active, falling
back to the environment so the service also works in plain scripts and tests.
"""

import logging
import os

from flask import current_app, has_app_context

logger = logging.getLogger(__name__)

# Client-wide request timeout (seconds). Deliberately short so an absent
# Elasticsearch fails fast instead of hanging requests; bulk/long operations
# are out of scope for this generic service.
REQUEST_TIMEOUT = 5

DEFAULT_URL = "http://localhost:9200"


class ElasticsearchUnavailable(RuntimeError):
    """Raised when an operation needs Elasticsearch but it cannot be reached.

    Consumers treat Elasticsearch as a soft dependency::

        try:
            results = es.search("posts", query)
        except ElasticsearchUnavailable:
            results = fallback_search(query)
    """


# One client per URL, shared across service instances. service_proxy()
# instantiates a fresh service on every access, so per-instance caching
# would recreate the client constantly.
_clients: dict[str, object] = {}


def _build_client(url: str):
    """Create the raw Elasticsearch client. Isolated so tests can patch it."""
    from elasticsearch import Elasticsearch

    return Elasticsearch(hosts=[url], request_timeout=REQUEST_TIMEOUT)


def reset_client_cache() -> None:
    """Drop cached clients (used by tests and after config changes)."""
    _clients.clear()


class ElasticsearchService:
    """Minimal generic API over an Elasticsearch cluster."""

    # ── Configuration ────────────────────────────────────────────────────

    def _cfg(self, key: str, default):
        if has_app_context():
            return current_app.config.get(key, os.getenv(key, default))
        return os.getenv(key, default)

    @property
    def url(self) -> str:
        return self._cfg("ELASTICSEARCH_URL", DEFAULT_URL)

    @property
    def enabled(self) -> bool:
        value = self._cfg("ELASTICSEARCH_ENABLED", "true")
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    # ── Client ───────────────────────────────────────────────────────────

    def _client(self):
        """Lazy, cached client. Raises ElasticsearchUnavailable when disabled."""
        if not self.enabled:
            raise ElasticsearchUnavailable(
                "Elasticsearch is disabled (ELASTICSEARCH_ENABLED=false)."
            )
        url = self.url
        client = _clients.get(url)
        if client is None:
            client = _build_client(url)
            _clients[url] = client
        return client

    @staticmethod
    def _connection_errors() -> tuple:
        from elasticsearch import ConnectionError as ESConnectionError
        from elasticsearch import ConnectionTimeout

        return (ESConnectionError, ConnectionTimeout)

    def _unavailable(self, exc: Exception) -> "ElasticsearchUnavailable":
        message = f"Elasticsearch at {self.url} is unreachable: {exc}"
        logger.warning(message)
        return ElasticsearchUnavailable(message)

    # ── Public API ───────────────────────────────────────────────────────

    def available(self) -> bool:
        """True when Elasticsearch is enabled and answers a ping. Never raises."""
        if not self.enabled:
            return False
        try:
            return bool(self._client().ping())
        except Exception as exc:
            logger.debug("Elasticsearch ping failed for %s: %s", self.url, exc)
            return False

    def ensure_index(self, name: str, mappings: dict | None = None) -> bool:
        """Create an index if it does not exist. Idempotent.

        Returns True when the index was created, False when it already existed.
        """
        from elasticsearch import BadRequestError

        client = self._client()
        try:
            if client.indices.exists(index=name):
                return False
            kwargs = {}
            if mappings:
                kwargs["mappings"] = mappings
            client.indices.create(index=name, **kwargs)
            return True
        except BadRequestError as exc:
            # Two workers racing to create the same index: the loser sees
            # resource_already_exists_exception — still a success for us.
            if "resource_already_exists_exception" in str(exc.message):
                return False
            raise
        except self._connection_errors() as exc:
            raise self._unavailable(exc) from exc

    def index_document(self, index: str, id: str, body: dict) -> dict:
        """Index (create or overwrite) a document. Returns the ES response."""
        client = self._client()
        try:
            return client.index(index=index, id=id, document=body)
        except self._connection_errors() as exc:
            raise self._unavailable(exc) from exc

    def refresh_index(self, name: str) -> None:
        """Make just-indexed documents searchable immediately.

        Elasticsearch is near-real-time (documents become visible after the
        next periodic refresh, ~1s): consumers that index and search within
        the same request call this after their indexing loop.
        """
        client = self._client()
        try:
            client.indices.refresh(index=name)
        except self._connection_errors() as exc:
            raise self._unavailable(exc) from exc

    def delete_document(self, index: str, id: str) -> bool:
        """Delete a document. Returns False (without failing) if it is missing."""
        from elasticsearch import NotFoundError

        client = self._client()
        try:
            client.delete(index=index, id=id)
            return True
        except NotFoundError:
            logger.debug("Document '%s' not found in '%s'; nothing to delete.", id, index)
            return False
        except self._connection_errors() as exc:
            raise self._unavailable(exc) from exc

    def search(self, index: str, query_body: dict) -> dict:
        """Run a raw query body against an index.

        Returns ``{"hits": [<raw hit dicts>], "total": <int>}`` so consumers
        get both ``_source`` and metadata (``_id``, ``_score``) per hit.
        """
        client = self._client()
        try:
            response = client.search(index=index, body=query_body)
        except self._connection_errors() as exc:
            raise self._unavailable(exc) from exc

        hits = response["hits"]["hits"]
        total = response["hits"]["total"]
        if isinstance(total, dict):  # ES >= 7 shape: {"value": n, "relation": "eq"}
            total = total.get("value", len(hits))
        return {"hits": list(hits), "total": total}

    def delete_index(self, name: str) -> bool:
        """Delete an index. Returns False (without failing) if it is missing."""
        from elasticsearch import NotFoundError

        client = self._client()
        try:
            client.indices.delete(index=name)
            return True
        except NotFoundError:
            logger.debug("Index '%s' not found; nothing to delete.", name)
            return False
        except self._connection_errors() as exc:
            raise self._unavailable(exc) from exc

    def health(self) -> dict:
        """Status snapshot used by the `feature:elasticsearch status` command."""
        return {
            "url": self.url,
            "enabled": self.enabled,
            "available": self.available(),
        }
