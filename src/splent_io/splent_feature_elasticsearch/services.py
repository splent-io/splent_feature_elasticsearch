"""Generic Elasticsearch access for SPLENT products (infrastructure service).

A thin, domain-agnostic wrapper around the official ``elasticsearch`` client.
It owns no relational entity, so it is a plain service rather than a
repository-backed one. Consumer features decide *what* to index and *how* to
query; this service only provides the transport:

    es = service_proxy("ElasticsearchService")
    if es.available():
        es.ensure_index("posts", mappings={...}, settings={...})
        es.index_document("posts", post.id, {"title": post.title})

One node, many products
-----------------------
Index names are a flat, node-wide namespace, so two products writing to one
node that both index "pages" would overwrite each other's documents and
answer searches with each other's material. Each product runs a node of its
own, but nothing stops a product from being pointed at a node somebody else
runs. Every index name given to this service is therefore prefixed with
ELASTICSEARCH_INDEX_PREFIX, which the product's .env resolves to the product
name, so "pages" becomes "innosoft_app_pages" over here and
"diversolab_app_pages" over there. Callers keep passing their own short
names; ``index_name()`` tells them the real one when they need to see it.

Changing a mapping
------------------
An index cannot take new analyzers once it exists, and deleting it to build
it again leaves search empty until the reindex ends. So an index that may
change is built under a versioned name and reached through an alias:
``ensure_index("pages_v2", ...)``, fill it with ``bulk_index``, then
``point_alias("pages", "pages_v2")`` moves every reader in one atomic step.

Credentials
-----------
The production node runs with security on. The client signs in with
ELASTICSEARCH_API_KEY when it is set, else as ELASTICSEARCH_USERNAME with
ELASTICSEARCH_PASSWORD, else not at all, which is what the development node
expects. Credentials never appear in a message this service writes.

An index is a cache and never an authority on who may read what. This service
stores and returns whatever documents it is given, and the feature that owns
the material decides at request time whether a particular reader may see a
particular hit.

Failure modes
-------------
Elasticsearch is a soft dependency, so failures are typed rather than raw:
``available()`` never raises, and every other method raises
:class:`ElasticsearchError`, either :class:`ElasticsearchUnavailable` when the
node could not be reached or :class:`ElasticsearchRequestError` when the node
answered and refused the request. Nothing from the underlying client escapes.

Configuration (see config.py): ELASTICSEARCH_URL, ELASTICSEARCH_ENABLED,
ELASTICSEARCH_INDEX_PREFIX, ELASTICSEARCH_USERNAME, ELASTICSEARCH_PASSWORD,
ELASTICSEARCH_API_KEY. All are read from app.config when a Flask app context
is active, falling back to the environment so the service also works in
plain scripts and tests.
"""

import logging
import os
import time
from contextlib import contextmanager
from itertools import batched
from urllib.parse import urlsplit, urlunsplit

from flask import current_app, has_app_context

logger = logging.getLogger(__name__)

# Client-wide request timeout (seconds). Deliberately short so an absent
# Elasticsearch fails fast instead of hanging requests.
REQUEST_TIMEOUT = 5

DEFAULT_URL = "http://localhost:9200"

# The superuser the production node creates from ELASTIC_PASSWORD, and who
# the client signs in as when only a password is configured.
DEFAULT_USERNAME = "elastic"

# Namespace used when ELASTICSEARCH_INDEX_PREFIX is unset, which happens in
# bare scripts and tests but not in a product: product:env resolves the
# __PRODUCT__ placeholder shipped in this feature's .env into the product name.
# Documents per _bulk request. Elastic's own advice is to keep a bulk body in
# the low megabytes, and a few hundred small documents sit well inside that
# while turning a ten thousand page reindex into twenty requests.
DEFAULT_BULK_BATCH_SIZE = 500

# How many per-document failures a bulk report carries back. A reindex against
# a broken mapping fails on every single document, and handing ten thousand
# error strings to a CLI command helps nobody; the counts stay exact.
MAX_REPORTED_BULK_FAILURES = 20

# Seconds between two warnings about one node refusing available(). Every
# search asks, and one line every few minutes is enough to be found in the
# log without burying the rest of it.
REFUSAL_WARNING_INTERVAL = 300


class ElasticsearchError(RuntimeError):
    """Base class for every failure this service reports.

    Public methods let nothing from the underlying client escape, so a caller
    that treats Elasticsearch as a soft dependency can catch this one class
    and be sure it has caught everything. Which subclass arrives says whether
    falling back is the right answer or whether there is a bug to fix.
    """


class ElasticsearchUnavailable(ElasticsearchError):
    """The node could not be reached, or the feature is switched off.

    Nothing is wrong with the request, so consumers degrade and carry on::

        try:
            results = es.search("posts", query)
        except ElasticsearchUnavailable:
            results = fallback_search(query)
    """


class ElasticsearchRequestError(ElasticsearchError):
    """The node answered, refusing the request.

    A malformed query body, a field the mapping will not accept, a missing
    permission. These used to travel up as raw client exceptions, so a caller
    that had carefully handled the unreachable case still returned a 500 the
    first time somebody mistyped a query. Retrying will not help and a silent
    fallback would hide the defect, so consumers normally let this surface.
    """


# One client per URL and credentials, shared across service instances.
# service_proxy() instantiates a fresh service on every access, so
# per-instance caching would recreate the client constantly.
_clients: dict[tuple, object] = {}

# When available() last warned about each node refusing it, by display URL.
_refusals_warned_at: dict[str, float] = {}


def _build_client(url: str, **auth):
    """Create the raw Elasticsearch client. Isolated so tests can patch it.

    ``auth`` is what the client takes for a node with security on,
    ``api_key=...`` or ``basic_auth=(user, password)``, and nothing at all
    for a node without it.
    """
    from elasticsearch import Elasticsearch

    return Elasticsearch(hosts=[url], request_timeout=REQUEST_TIMEOUT, **auth)


def _without_credentials(url: str) -> str:
    """``url`` with any user and password in it taken out.

    Every message this service writes names the node, and a URL may carry
    credentials, which a log line or a pasted status must not.
    """
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def reset_client_cache() -> None:
    """Drop cached clients (used by tests and after config changes)."""
    _clients.clear()
    _refusals_warned_at.clear()


def _describe_bulk_error(error) -> str:
    """The one useful line out of a per-item _bulk error object.

    Elasticsearch reports item failures as a nested object whose ``reason``
    already reads as a sentence, so that is what a log line or a CLI report
    wants; the type is the fallback for the rare error without one.
    """
    if not isinstance(error, dict):
        return str(error)
    return error.get("reason") or error.get("type") or "unknown error"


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
    def display_url(self) -> str:
        """The node's URL as it may be shown, without credentials."""
        return _without_credentials(self.url)

    @property
    def auth(self) -> dict:
        """The credentials the client signs in with, as client arguments.

        An API key wins when there is one: it is what a cluster this feature
        does not run hands out, and a product pointed at such a cluster
        still carries the password of its own idle node. Without a key, a
        password means the user and that password. Without either, the
        client sends nothing, which is what a node without security wants.
        """
        api_key = str(self._cfg("ELASTICSEARCH_API_KEY", "") or "").strip()
        if api_key:
            return {"api_key": api_key}
        password = str(self._cfg("ELASTICSEARCH_PASSWORD", "") or "")
        if password:
            username = str(self._cfg("ELASTICSEARCH_USERNAME", "") or "").strip()
            return {"basic_auth": (username or DEFAULT_USERNAME, password)}
        return {}

    @property
    def auth_mode(self) -> str:
        """How the client signs in, as the status command shows it."""
        auth = self.auth
        if "api_key" in auth:
            return "api key"
        if "basic_auth" in auth:
            return f"user {auth['basic_auth'][0]}"
        return "none"

    @property
    def enabled(self) -> bool:
        value = self._cfg("ELASTICSEARCH_ENABLED", "true")
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    @property
    def index_prefix(self) -> str:
        """The namespace this product's indices live under on the node.

        Every product on a node shares one flat namespace. Each product runs
        a node of its own, but one may be pointed at a node somebody else
        runs, and two products that landed on the same prefix there would
        write into each other's indices, and a reindex by either would
        delete the other's.

        So an unset prefix, or one still holding the unresolved __PRODUCT__
        placeholder because no product ever merged this feature's .env,
        falls back to the name of the product that is running, which is
        exactly the namespace wanted and is always known inside a product.
        It does NOT fall back to a shared constant: sharing is the failure
        being prevented, and a default that every misconfigured product
        agrees on fails in the direction that hurts.
        """
        value = str(self._cfg("ELASTICSEARCH_INDEX_PREFIX", "")).strip()
        if not value or "__PRODUCT__" in value:
            value = str(os.getenv("SPLENT_APP", "")).strip()
        if not value:
            raise ElasticsearchRequestError(
                "No index prefix and no SPLENT_APP, so there is no way to tell "
                "this product's indices from another product's on the same "
                "node. Set ELASTICSEARCH_INDEX_PREFIX."
            )
        # Elasticsearch rejects an index name containing an uppercase letter,
        # and product names are free to carry one.
        value = value.lower()
        # The tests run on the node of the product they test: their
        # documents go to indices of their own, never to the ones a
        # developer browses on that product.
        if has_app_context() and current_app.config.get("TESTING"):
            if not value.endswith("_test"):
                value = f"{value}_test"
        return value

    def index_name(self, name: str) -> str:
        """The real index name behind a caller's logical one.

        Callers work in short names ("pages") and this service puts them in
        the product's namespace. Use this when the real name has to be shown,
        logged, or handed to something that talks to the node directly.

        Prefixing a name that already carries the prefix is a no-op, so a
        caller that reads a name back out of here and passes it to search()
        still queries its own index rather than an empty
        "prefix_prefix_pages" that would quietly return no results.
        """
        prefix = self.index_prefix
        name = str(name)
        if name == prefix or name.startswith(f"{prefix}_"):
            return name
        return f"{prefix}_{name}"

    # ── Client ───────────────────────────────────────────────────────────

    def _client(self):
        """Lazy, cached client. Raises ElasticsearchUnavailable when disabled."""
        if not self.enabled:
            raise ElasticsearchUnavailable(
                "Elasticsearch is disabled (ELASTICSEARCH_ENABLED=false)."
            )
        url = self.url
        auth = self.auth
        key = (url, *sorted(auth.items()))
        client = _clients.get(key)
        if client is None:
            client = _build_client(url, **auth)
            _clients[key] = client
        return client

    # ── Error translation ────────────────────────────────────────────────

    @staticmethod
    def _rejection_errors() -> tuple:
        """Client exceptions meaning the request itself was not acceptable.

        SerializationError is a TransportError by inheritance, but it is
        raised over a body this caller built rather than over a network that
        went away, so it belongs with the rejections. That is also why this
        tuple has to be tried before the transport one.
        """
        from elasticsearch import ApiError, SerializationError

        return (ApiError, SerializationError)

    @staticmethod
    def _transport_errors() -> tuple:
        """Client exceptions meaning the request never reached an answer.

        The two named ones are what a stopped container produces and what
        consumers see day to day; TransportError covers the rest of the family
        (TLS handshake, node sniffing) so nothing raw escapes.
        """
        from elasticsearch import ConnectionError as ESConnectionError
        from elasticsearch import ConnectionTimeout, TransportError

        return (ESConnectionError, ConnectionTimeout, TransportError)

    def _unavailable(self, exc: Exception) -> ElasticsearchUnavailable:
        message = f"Elasticsearch at {self.display_url} is unreachable: {exc}"
        logger.warning(message)
        return ElasticsearchUnavailable(message)

    def _rejected(self, exc: Exception) -> ElasticsearchRequestError:
        message = f"Elasticsearch at {self.display_url} rejected the request: {exc}"
        logger.warning(message)
        return ElasticsearchRequestError(message)

    @contextmanager
    def _translated_errors(self):
        """Run a client call and report its failure as one of our two kinds.

        Every public method wraps its call in this, which is what makes the
        promise in the module docstring true: catching ElasticsearchError
        catches everything this service can do to a caller.
        """
        try:
            yield
        except self._rejection_errors() as exc:
            raise self._rejected(exc) from exc
        except self._transport_errors() as exc:
            raise self._unavailable(exc) from exc

    # ── Public API ───────────────────────────────────────────────────────

    def available(self) -> bool:
        """True when Elasticsearch is enabled and answers. Never raises.

        It asks the node who it is rather than pinging it. A ping turns a
        node that refuses the credentials into a plain False with nothing in
        the log, and that is the usual failure once security is on: every
        search would fall back without a word. So a refusal is a warning, at
        most one every REFUSAL_WARNING_INTERVAL seconds per node, while a
        node that does not answer stays at debug, since that is the soft
        dependency being down, which consumers already handle.
        """
        if not self.enabled:
            return False
        try:
            self._client().info()
        except Exception as exc:
            if self._is_rejection(exc):
                self._warn_refused(exc)
            else:
                logger.debug(
                    "Elasticsearch at %s did not answer: %s", self.display_url, exc
                )
            return False
        return True

    def _is_rejection(self, exc: Exception) -> bool:
        try:
            return isinstance(exc, self._rejection_errors())
        except ImportError:
            # No client installed, so nothing can have been refused, and
            # available() promises not to raise.
            return False

    def _warn_refused(self, exc: Exception) -> None:
        node = self.display_url
        now = time.monotonic()
        last = _refusals_warned_at.get(node)
        if last is not None and now - last < REFUSAL_WARNING_INTERVAL:
            return
        _refusals_warned_at[node] = now
        logger.warning(
            "Elasticsearch at %s refused the client, so searches fall back "
            "until it is fixed; check ELASTICSEARCH_PASSWORD or "
            "ELASTICSEARCH_API_KEY: %s",
            node,
            exc,
        )

    def ensure_index(
        self, name: str, mappings: dict | None = None, settings: dict | None = None
    ) -> bool:
        """Create an index if it does not exist. Idempotent.

        ``settings`` are the index settings, analyzers and tokenizers among
        them. A mapping that names a custom analyzer needs it at creation,
        because an open index takes no new analyzers. An index that already
        exists, or an alias of that name, is left as it is, whatever either
        argument says: changing a mapping is a new index and ``point_alias``.

        Returns True when the index was created, False when it already existed.
        """
        from elasticsearch import BadRequestError

        client = self._client()
        index = self.index_name(name)
        with self._translated_errors():
            try:
                if client.indices.exists(index=index):
                    return False
                kwargs = {}
                if mappings:
                    kwargs["mappings"] = mappings
                if settings:
                    kwargs["settings"] = settings
                client.indices.create(index=index, **kwargs)
                return True
            except BadRequestError as exc:
                # Two workers racing to create the same index. The loser sees
                # resource_already_exists_exception, still a success for us.
                if "resource_already_exists_exception" in str(exc.message):
                    return False
                raise

    def index_document(self, index: str, id: str, body: dict) -> dict:
        """Index (create or overwrite) a document. Returns the ES response."""
        client = self._client()
        with self._translated_errors():
            return client.index(index=self.index_name(index), id=id, document=body)

    def bulk_index(
        self,
        index: str,
        documents,
        batch_size: int = DEFAULT_BULK_BATCH_SIZE,
    ) -> dict:
        """Index many documents in as few requests as possible.

        ``documents`` is any iterable of ``{"id": ..., "body": {...}}`` and is
        consumed lazily, so a full reindex can stream out of a query without
        ever holding the whole corpus in memory. Reindexing a wiki is
        thousands of documents, and one HTTP round trip each turns a
        maintenance command into something nobody runs.

        Returns ``{"indexed": int, "failed": int, "errors": [...]}``. A
        document the node refuses does not abort the run: ten thousand pages
        that trip over one bad field should still leave 9999 searchable, and
        the caller gets exact counts plus a capped sample of reasons to log.
        Only a failure of the request itself raises.
        """
        client = self._client()
        real_index = self.index_name(index)

        indexed = 0
        failed = 0
        errors: list[dict] = []

        def record_failure(doc_id, reason) -> None:
            nonlocal failed
            failed += 1
            if len(errors) < MAX_REPORTED_BULK_FAILURES:
                errors.append({"id": doc_id, "error": reason})

        for batch in batched(documents, max(1, int(batch_size))):
            operations: list[dict] = []
            for document in batch:
                doc_id = document.get("id")
                if doc_id is None:
                    # Without a stable id the node invents one, so every run
                    # would append another copy instead of overwriting.
                    record_failure(None, "document has no id")
                    continue
                operations.append({"index": {"_id": str(doc_id)}})
                operations.append(document.get("body") or {})

            if not operations:
                continue

            with self._translated_errors():
                response = client.bulk(index=real_index, operations=operations)

            items = response.get("items") or []
            if not response.get("errors"):
                # One item per document, but fall back to the operation count
                # for a node that answered without the detail.
                indexed += len(items) if items else len(operations) // 2
                continue

            # One key per item, named after the action ("index"), holding the
            # per-document result.
            for item in items:
                result = next(iter(item.values()), {}) if item else {}
                error = result.get("error")
                if error:
                    record_failure(result.get("_id"), _describe_bulk_error(error))
                else:
                    indexed += 1

        return {"indexed": indexed, "failed": failed, "errors": errors}

    def refresh_index(self, name: str) -> bool:
        """Make just-indexed documents searchable immediately.

        Elasticsearch is near-real-time (documents become visible after the
        next periodic refresh, ~1s): consumers that index and search within
        the same request call this after their indexing loop.

        An index that is not there is not an error, the same way deleting a
        missing one is not: asking for documents to become searchable when
        there are none has already happened. It used to raise, which put a
        four hundred and four in front of anyone building an index for the
        first time and made a working reindex read like a broken one.
        Returns whether there was anything to refresh.
        """
        from elasticsearch import NotFoundError

        client = self._client()
        with self._translated_errors():
            try:
                client.indices.refresh(index=self.index_name(name))
                return True
            except NotFoundError:
                logger.debug("Index '%s' not found; nothing to refresh.", name)
                return False

    def delete_document(self, index: str, id: str) -> bool:
        """Delete a document. Returns False (without failing) if it is missing."""
        from elasticsearch import NotFoundError

        client = self._client()
        with self._translated_errors():
            try:
                client.delete(index=self.index_name(index), id=id)
                return True
            except NotFoundError:
                logger.debug(
                    "Document '%s' not found in '%s'; nothing to delete.", id, index
                )
                return False

    def delete_by_query(self, index: str, query: dict, refresh: bool = True) -> int:
        """Delete every document ``query`` matches. Returns how many went.

        ``query`` is the query clause itself, ``{"term": {"dataset_id": 7}}``,
        not a whole search body. A document changed while the deletion runs
        is skipped rather than failing the rest, and ``refresh`` makes the
        deletion visible to the next search, which is what a caller that
        removes something and redirects to a listing expects. An index that
        is not there has nothing to delete, which is not an error.
        """
        from elasticsearch import NotFoundError

        client = self._client()
        with self._translated_errors():
            try:
                response = client.delete_by_query(
                    index=self.index_name(index),
                    query=query,
                    conflicts="proceed",
                    refresh=refresh,
                )
            except NotFoundError:
                logger.debug("Index '%s' not found; nothing to delete.", index)
                return 0
        return int(response.get("deleted") or 0)

    def search(self, index, query_body: dict, missing_ok: bool = False) -> dict:
        """Run a raw query body against an index, or a list of them.

        Returns ``{"hits": [<raw hit dicts>], "total": <int>}`` so consumers
        get both ``_source`` and metadata (``_id``, ``_score``, ``_index``,
        whose logical name ``index_key`` gives back) per hit, and
        ``"aggregations"`` when the body asked for any. What comes back is a
        list of candidates, not a list of things the reader is allowed to
        see; deciding that is the owning feature's job.

        ``missing_ok`` answers no hit for an index nobody has created yet,
        instead of a request error, for a search that is asked before the
        first document is indexed.
        """
        names = index if isinstance(index, (list, tuple)) else [index]
        target = ",".join(self.index_name(name) for name in names)
        kwargs = {"ignore_unavailable": True} if missing_ok else {}
        client = self._client()
        with self._translated_errors():
            response = client.search(index=target, body=query_body, **kwargs)

        hits = response["hits"]["hits"]
        total = response["hits"]["total"]
        if isinstance(total, dict):  # ES >= 7 shape: {"value": n, "relation": "eq"}
            total = total.get("value", len(hits))
        answer = {"hits": list(hits), "total": total}
        if response.get("aggregations"):
            answer["aggregations"] = response["aggregations"]
        return answer

    def index_key(self, physical: str) -> str:
        """The logical name behind a real index name (a hit's ``_index``),
        the reverse of index_name."""
        prefix = f"{self.index_prefix}_"
        physical = str(physical)
        return physical[len(prefix) :] if physical.startswith(prefix) else physical

    def delete_index(self, name: str) -> bool:
        """Delete an index. Returns False (without failing) if it is missing."""
        from elasticsearch import NotFoundError

        client = self._client()
        with self._translated_errors():
            try:
                client.indices.delete(index=self.index_name(name))
                return True
            except NotFoundError:
                logger.debug("Index '%s' not found; nothing to delete.", name)
                return False

    # ── Aliases ──────────────────────────────────────────────────────────

    def alias_targets(self, alias: str) -> list[str]:
        """Real names of the indices ``alias`` points at, [] if it is no alias.

        A concrete index of that name is not an alias either, so it gives [].
        The names come back prefixed, ready for ``delete_index``.
        """
        from elasticsearch import NotFoundError

        client = self._client()
        with self._translated_errors():
            try:
                response = client.indices.get_alias(name=self.index_name(alias))
            except NotFoundError:
                return []
        return sorted(response)

    def point_alias(
        self, alias: str, index: str, replace_index: bool = False
    ) -> list[str]:
        """Point ``alias`` at ``index`` and nothing else, in one atomic step.

        How a mapping changes without a moment of empty search::

            es.ensure_index("pages_v2", mappings=..., settings=...)
            es.bulk_index("pages_v2", documents)
            es.refresh_index("pages_v2")
            for old in es.point_alias("pages", "pages_v2"):
                es.delete_index(old)

        Readers and writers keep using "pages" throughout. Returns the real
        names of the indices the alias pointed at before, for the caller to
        delete once it is satisfied with the new one.

        An alias cannot share its name with an index, and an index built
        before versioning is exactly that: "pages" created directly. With
        ``replace_index=True`` that index is deleted in the same atomic step;
        without it the call is refused, because it would throw away an index
        the caller may not have meant to.
        """
        real_alias = self.index_name(alias)
        real_index = self.index_name(index)
        if real_alias == real_index:
            raise ElasticsearchRequestError(
                f"'{real_alias}' cannot be an alias of itself. Build the index "
                f"under a versioned name, such as '{alias}_v1'."
            )

        targets = self.alias_targets(alias)
        previous = [name for name in targets if name != real_index]
        actions = [
            {"remove": {"index": name, "alias": real_alias}} for name in previous
        ]

        client = self._client()
        with self._translated_errors():
            if not targets and client.indices.exists(index=real_alias):
                if not replace_index:
                    raise ElasticsearchRequestError(
                        f"'{real_alias}' is an index, not an alias. Pass "
                        f"replace_index=True to delete it as the alias takes "
                        f"its name."
                    )
                actions.append({"remove_index": {"index": real_alias}})
            actions.append({"add": {"index": real_index, "alias": real_alias}})
            client.indices.update_aliases(actions=actions)
        return previous

    # ── Status ───────────────────────────────────────────────────────────

    def health(self) -> dict:
        """Status snapshot used by the `feature:elasticsearch status` command.

        ``status`` is "disabled", "available", "unreachable" (nothing
        answered) or "refused" (the node answered and said no, which after
        turning security on usually means the credentials), with the reason
        in ``error``. A ping cannot tell the last two apart, so this asks the
        node who it is instead. A node that fails is reported, not raised.
        """
        info = {
            "url": self.display_url,
            "enabled": self.enabled,
            "auth": self.auth_mode,
            "index_prefix": self.index_prefix,
            "available": False,
            "status": "disabled",
            "error": None,
        }
        if not info["enabled"]:
            return info
        try:
            client = self._client()
            with self._translated_errors():
                client.info()
        except ElasticsearchRequestError as exc:
            info.update(status="refused", error=str(exc))
        except Exception as exc:
            info.update(status="unreachable", error=str(exc))
        else:
            info.update(status="available", available=True)
        return info
