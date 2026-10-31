"""
Unit tests for splent_feature_elasticsearch.

The Elasticsearch client is mocked at the boundary (services._build_client),
so no test ever opens a network connection. Exception classes are the real
ones from the ``elasticsearch`` package so the except clauses in the service
are exercised for real.

Index names are asserted as they go on the wire, prefix included, because the
prefix is what keeps two products that share a node out of each other's
documents. Every test runs with ELASTICSEARCH_INDEX_PREFIX=splent, so a plain
"posts" reaches the node as "splent_posts".
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from elasticsearch import AuthenticationException, BadRequestError
from elasticsearch import ConnectionError as ESConnectionError
from elasticsearch import ConnectionTimeout, NotFoundError, SerializationError
from flask import Flask

from splent_io.splent_feature_elasticsearch import commands, config, services
from splent_io.splent_feature_elasticsearch.services import (
    ElasticsearchError,
    ElasticsearchRequestError,
    ElasticsearchService,
    ElasticsearchUnavailable,
)


def _not_found() -> NotFoundError:
    return NotFoundError(
        message="not found", meta=SimpleNamespace(status=404), body={"found": False}
    )


def _already_exists() -> BadRequestError:
    return BadRequestError(
        message="resource_already_exists_exception",
        meta=SimpleNamespace(status=400),
        body={"error": {"type": "resource_already_exists_exception"}},
    )


def _bad_request(message: str = "parsing_exception") -> BadRequestError:
    """A 400 the node returns for a request it will not run."""
    return BadRequestError(
        message=message,
        meta=SimpleNamespace(status=400),
        body={"error": {"type": "parsing_exception", "reason": "unknown field"}},
    )


def _unauthorized() -> AuthenticationException:
    """What a node with security on answers a client without credentials."""
    return AuthenticationException(
        message="security_exception",
        meta=SimpleNamespace(status=401),
        body={"error": {"type": "security_exception", "reason": "missing credentials"}},
    )


def _bulk_response(items, errors=False) -> dict:
    return {"took": 3, "errors": errors, "items": items}


def _bulk_ok(doc_id) -> dict:
    return {"index": {"_id": str(doc_id), "status": 201}}


def _bulk_failed(doc_id, reason="field [title] is malformed") -> dict:
    return {
        "index": {
            "_id": str(doc_id),
            "status": 400,
            "error": {"type": "mapper_parsing_exception", "reason": reason},
        }
    }


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Isolate every test from the host environment and the client cache.

    The prefix is set rather than cleared. There is no default any more:
    with neither a prefix nor a product name the service refuses to name an
    index at all, so a test that left both unset would be testing the
    refusal by accident. SPLENT_APP is cleared for the same reason, since
    the environment these run in has one.
    """
    for key in (
        "ELASTICSEARCH_URL",
        "ELASTICSEARCH_ENABLED",
        "ELASTICSEARCH_USERNAME",
        "ELASTICSEARCH_PASSWORD",
        "ELASTICSEARCH_API_KEY",
        "SPLENT_APP",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "splent")
    services.reset_client_cache()
    yield
    services.reset_client_cache()


@pytest.fixture
def client():
    """Mocked Elasticsearch client injected at the _build_client boundary."""
    mock_client = MagicMock(name="elasticsearch_client")
    with patch.object(services, "_build_client", return_value=mock_client):
        yield mock_client


@pytest.fixture
def service():
    return ElasticsearchService()


# ── Configuration ────────────────────────────────────────────────────────


def test_default_url_is_localhost(service):
    assert service.url == "http://localhost:9200"


def test_url_from_environment(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_URL", "http://es.internal:9200")
    assert service.url == "http://es.internal:9200"


def test_enabled_by_default(service):
    assert service.enabled is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", " FALSE "])
def test_enabled_parses_falsy_strings(monkeypatch, service, raw):
    monkeypatch.setenv("ELASTICSEARCH_ENABLED", raw)
    assert service.enabled is False


# ── Index namespacing ────────────────────────────────────────────────────


def test_index_prefix_defaults_when_unset(service):
    assert service.index_prefix == "splent"


def test_index_prefix_from_environment(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "innosoft_app")
    assert service.index_prefix == "innosoft_app"


def test_index_prefix_ignores_unresolved_product_placeholder(monkeypatch, service):
    """A .env no product ever merged falls back to the product, not to a
    name every misconfigured product would share."""
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "__PRODUCT__")
    monkeypatch.setenv("SPLENT_APP", "egc_wiki")
    assert service.index_prefix == "egc_wiki"
    assert service.index_name("posts") == "egc_wiki_posts"


def test_index_prefix_ignores_empty_value(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "   ")
    monkeypatch.setenv("SPLENT_APP", "egc_wiki")
    assert service.index_prefix == "egc_wiki"


def test_index_prefix_is_lowercased(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "InnoSoft_App")
    assert service.index_name("posts") == "innosoft_app_posts"


def test_the_tests_of_a_product_write_to_indices_of_their_own(monkeypatch, service):
    """A product's tests share its node: with TESTING their documents go to
    <product>_test_*, never to the indices a developer browses."""
    from flask import Flask

    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "uvlhub_splent")
    app = Flask(__name__)
    app.config["TESTING"] = True
    with app.app_context():
        assert service.index_name("datasets") == "uvlhub_splent_test_datasets"
    app.config["TESTING"] = False
    with app.app_context():
        assert service.index_name("datasets") == "uvlhub_splent_datasets"


def test_index_name_applies_the_prefix(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "diversolab_app")
    assert service.index_name("courses") == "diversolab_app_courses"


def test_index_name_applies_the_prefix_only_once(monkeypatch, service):
    """Round-tripping a real name back through the service must be a no-op."""
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "diversolab_app")
    real = service.index_name("courses")
    assert service.index_name(real) == real


def test_two_products_do_not_share_an_index(monkeypatch):
    """The whole point: one node, one volume, two products, no overlap."""
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "innosoft_app")
    innosoft = ElasticsearchService().index_name("pages")
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "diversolab_app")
    diversolab = ElasticsearchService().index_name("pages")

    assert innosoft == "innosoft_app_pages"
    assert diversolab == "diversolab_app_pages"
    assert innosoft != diversolab


def test_operations_use_the_prefixed_index(monkeypatch, client, service):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "innosoft_app")
    client.indices.exists.return_value = False
    client.search.return_value = {"hits": {"hits": [], "total": 0}}

    service.ensure_index("pages")
    service.index_document("pages", "1", {"title": "Hello"})
    service.refresh_index("pages")
    service.delete_document("pages", "1")
    service.search("pages", {"query": {"match_all": {}}})
    service.delete_index("pages")

    real = "innosoft_app_pages"
    client.indices.create.assert_called_once_with(index=real)
    client.index.assert_called_once_with(
        index=real, id="1", document={"title": "Hello"}
    )
    client.indices.refresh.assert_called_once_with(index=real)
    client.delete.assert_called_once_with(index=real, id="1")
    client.search.assert_called_once_with(index=real, body={"query": {"match_all": {}}})
    client.indices.delete.assert_called_once_with(index=real)


def test_operations_do_not_prefix_an_already_prefixed_name(
    monkeypatch, client, service
):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "innosoft_app")
    client.search.return_value = {"hits": {"hits": [], "total": 0}}

    service.search(service.index_name("pages"), {"query": {"match_all": {}}})

    client.search.assert_called_once_with(
        index="innosoft_app_pages", body={"query": {"match_all": {}}}
    )


# ── available() — never raises ───────────────────────────────────────────


def test_available_true_when_the_node_answers(client, service):
    client.info.return_value = {"version": {"number": "8.18.4"}}
    assert service.available() is True


def test_available_false_when_the_node_is_unreachable(client, service, caplog):
    client.info.side_effect = ESConnectionError("connection refused")
    with caplog.at_level("DEBUG", logger=services.__name__):
        assert service.available() is False
    # A soft dependency that is down is what consumers handle, not news.
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_available_false_when_the_node_times_out(client, service):
    client.info.side_effect = ConnectionTimeout("timed out")
    assert service.available() is False


def test_available_warns_when_the_node_refuses_the_credentials(
    monkeypatch, client, service, caplog
):
    """A ping made this a silent False, and every search fell back to SQL
    without a line in the log after a password was rotated wrong."""
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "wrong")
    client.info.side_effect = _unauthorized()

    with caplog.at_level("WARNING", logger=services.__name__):
        assert service.available() is False

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "refused" in warnings[0]
    assert "ELASTICSEARCH_PASSWORD" in warnings[0]
    assert "wrong" not in warnings[0]


def test_a_refusal_is_warned_about_once_in_a_while_not_per_search(
    client, service, caplog
):
    client.info.side_effect = _unauthorized()
    clock = [1000.0]

    with (
        patch.object(services.time, "monotonic", side_effect=lambda: clock[0]),
        caplog.at_level("WARNING", logger=services.__name__),
    ):
        for _ in range(5):
            service.available()
        clock[0] += services.REFUSAL_WARNING_INTERVAL
        service.available()

    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 2


def test_available_false_when_disabled_without_touching_client(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_ENABLED", "false")
    with patch.object(services, "_build_client") as builder:
        assert service.available() is False
        builder.assert_not_called()


# ── Client lifecycle ─────────────────────────────────────────────────────


def test_client_is_lazy_and_cached(service):
    mock_client = MagicMock()
    with patch.object(services, "_build_client", return_value=mock_client) as builder:
        builder.assert_not_called()
        service.available()
        service.available()
        builder.assert_called_once_with("http://localhost:9200")


def test_operations_raise_unavailable_when_disabled(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_ENABLED", "false")
    with pytest.raises(ElasticsearchUnavailable):
        service.ensure_index("posts")
    with pytest.raises(ElasticsearchUnavailable):
        service.search("posts", {"query": {"match_all": {}}})
    with pytest.raises(ElasticsearchUnavailable):
        service.bulk_index("posts", [{"id": "1", "body": {}}])


# ── Typed errors ─────────────────────────────────────────────────────────


def test_both_failures_share_one_base_class():
    """Consumers catch ElasticsearchError once and are covered."""
    assert issubclass(ElasticsearchUnavailable, ElasticsearchError)
    assert issubclass(ElasticsearchRequestError, ElasticsearchError)
    assert not issubclass(ElasticsearchRequestError, ElasticsearchUnavailable)


def test_rejected_search_raises_request_error_not_unavailable(client, service):
    """A malformed query is a bug to fix, not a node to fall back from."""
    client.search.side_effect = _bad_request()

    with pytest.raises(ElasticsearchRequestError) as excinfo:
        service.search("posts", {"query": {"nonsense": {}}})

    assert not isinstance(excinfo.value, ElasticsearchUnavailable)
    assert "rejected" in str(excinfo.value)


def test_rejected_search_is_caught_as_elasticsearch_error(client, service):
    client.search.side_effect = _bad_request()
    with pytest.raises(ElasticsearchError):
        service.search("posts", {"query": {"nonsense": {}}})


def test_rejected_index_creation_raises_request_error(client, service):
    client.indices.exists.return_value = False
    client.indices.create.side_effect = _bad_request("mapper_parsing_exception")

    with pytest.raises(ElasticsearchRequestError):
        service.ensure_index("posts", mappings={"properties": {"title": "nope"}})


def test_rejected_document_raises_request_error(client, service):
    client.index.side_effect = _bad_request("strict_dynamic_mapping_exception")

    with pytest.raises(ElasticsearchRequestError):
        service.index_document("posts", "42", {"unmapped": "value"})


def test_unserializable_body_raises_request_error(client, service):
    """SerializationError is a transport error by inheritance only."""
    client.index.side_effect = SerializationError("cannot serialize")

    with pytest.raises(ElasticsearchRequestError):
        service.index_document("posts", "42", {"title": object()})


# ── ensure_index ─────────────────────────────────────────────────────────


def test_ensure_index_creates_when_missing(client, service):
    client.indices.exists.return_value = False
    mappings = {"properties": {"title": {"type": "text"}}}

    created = service.ensure_index("posts", mappings=mappings)

    assert created is True
    client.indices.create.assert_called_once_with(
        index="splent_posts", mappings=mappings
    )


def test_ensure_index_is_idempotent(client, service):
    client.indices.exists.return_value = True

    assert service.ensure_index("posts") is False
    client.indices.create.assert_not_called()


def test_ensure_index_tolerates_creation_race(client, service):
    client.indices.exists.return_value = False
    client.indices.create.side_effect = _already_exists()

    assert service.ensure_index("posts") is False


def test_ensure_index_raises_unavailable_on_connection_error(client, service):
    client.indices.exists.side_effect = ESConnectionError("connection refused")

    with pytest.raises(ElasticsearchUnavailable):
        service.ensure_index("posts")


# ── refresh_index ────────────────────────────────────────────────────────


def test_refresh_index_calls_indices_refresh(client, service):
    service.refresh_index("posts")
    client.indices.refresh.assert_called_once_with(index="splent_posts")


def test_refresh_index_raises_unavailable_on_connection_error(client, service):
    client.indices.refresh.side_effect = ESConnectionError("connection refused")
    with pytest.raises(ElasticsearchUnavailable):
        service.refresh_index("posts")


def test_refresh_index_raises_unavailable_when_disabled(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_ENABLED", "false")
    with pytest.raises(ElasticsearchUnavailable):
        service.refresh_index("posts")


# ── index_document / delete_document ─────────────────────────────────────


def test_index_document_passes_arguments_through(client, service):
    client.index.return_value = {"result": "created"}

    result = service.index_document("posts", "42", {"title": "Hello"})

    assert result == {"result": "created"}
    client.index.assert_called_once_with(
        index="splent_posts", id="42", document={"title": "Hello"}
    )


def test_index_document_raises_unavailable_on_connection_error(client, service):
    client.index.side_effect = ESConnectionError("connection refused")

    with pytest.raises(ElasticsearchUnavailable):
        service.index_document("posts", "42", {"title": "Hello"})


def test_delete_document_returns_true_on_delete(client, service):
    assert service.delete_document("posts", "42") is True
    client.delete.assert_called_once_with(index="splent_posts", id="42")


def test_delete_document_tolerates_missing_document(client, service):
    client.delete.side_effect = _not_found()
    assert service.delete_document("posts", "42") is False


def test_delete_document_raises_unavailable_on_connection_error(client, service):
    client.delete.side_effect = ConnectionTimeout("timed out")
    with pytest.raises(ElasticsearchUnavailable):
        service.delete_document("posts", "42")


# ── bulk_index ───────────────────────────────────────────────────────────


def test_bulk_index_sends_one_request_per_batch(client, service):
    """Five documents in batches of two are three requests, not five."""
    client.bulk.side_effect = [
        _bulk_response([_bulk_ok(0), _bulk_ok(1)]),
        _bulk_response([_bulk_ok(2), _bulk_ok(3)]),
        _bulk_response([_bulk_ok(4)]),
    ]
    documents = [{"id": str(i), "body": {"title": f"Page {i}"}} for i in range(5)]

    report = service.bulk_index("pages", documents, batch_size=2)

    assert client.bulk.call_count == 3
    assert report["indexed"] == 5
    assert report["failed"] == 0
    assert report["errors"] == []


def test_bulk_index_builds_action_and_document_pairs(client, service):
    client.bulk.return_value = _bulk_response([_bulk_ok("a"), _bulk_ok("b")])
    documents = [
        {"id": "a", "body": {"title": "Alpha"}},
        {"id": "b", "body": {"title": "Beta"}},
    ]

    service.bulk_index("pages", documents)

    client.bulk.assert_called_once_with(
        index="splent_pages",
        operations=[
            {"index": {"_id": "a"}},
            {"title": "Alpha"},
            {"index": {"_id": "b"}},
            {"title": "Beta"},
        ],
    )


def test_bulk_index_uses_the_prefixed_index(monkeypatch, client, service):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "egc_wiki")
    client.bulk.return_value = _bulk_response([_bulk_ok("a")])

    service.bulk_index("pages", [{"id": "a", "body": {}}])

    assert client.bulk.call_args.kwargs["index"] == "egc_wiki_pages"


def test_bulk_index_reports_partial_failure(client, service):
    client.bulk.return_value = _bulk_response(
        [_bulk_ok("a"), _bulk_failed("b", "field [title] is malformed"), _bulk_ok("c")],
        errors=True,
    )
    documents = [{"id": key, "body": {"title": key}} for key in ("a", "b", "c")]

    report = service.bulk_index("pages", documents)

    assert report["indexed"] == 2
    assert report["failed"] == 1
    assert report["errors"] == [{"id": "b", "error": "field [title] is malformed"}]


def test_bulk_index_keeps_going_after_a_failing_batch(client, service):
    client.bulk.side_effect = [
        _bulk_response([_bulk_failed("a")], errors=True),
        _bulk_response([_bulk_ok("b")]),
    ]
    documents = [{"id": "a", "body": {}}, {"id": "b", "body": {}}]

    report = service.bulk_index("pages", documents, batch_size=1)

    assert report["indexed"] == 1
    assert report["failed"] == 1


def test_bulk_index_caps_the_reported_errors_but_not_the_count(client, service):
    count = services.MAX_REPORTED_BULK_FAILURES + 5
    client.bulk.return_value = _bulk_response(
        [_bulk_failed(i) for i in range(count)], errors=True
    )
    documents = [{"id": str(i), "body": {}} for i in range(count)]

    report = service.bulk_index("pages", documents)

    assert report["failed"] == count
    assert len(report["errors"]) == services.MAX_REPORTED_BULK_FAILURES


def test_bulk_index_reports_a_document_without_an_id(client, service):
    client.bulk.return_value = _bulk_response([_bulk_ok("a")])
    documents = [{"id": "a", "body": {}}, {"body": {"title": "orphan"}}]

    report = service.bulk_index("pages", documents)

    assert report["indexed"] == 1
    assert report["failed"] == 1
    assert report["errors"] == [{"id": None, "error": "document has no id"}]


def test_bulk_index_sends_nothing_for_an_empty_iterable(client, service):
    report = service.bulk_index("pages", [])

    client.bulk.assert_not_called()
    assert report == {"indexed": 0, "failed": 0, "errors": []}


def test_bulk_index_consumes_a_generator_lazily(client, service):
    """A full reindex streams out of a query instead of being materialised."""
    produced = []
    produced_when_sent = []

    def documents():
        for i in range(3):
            produced.append(i)
            yield {"id": str(i), "body": {}}

    def send(**kwargs):
        produced_when_sent.append(len(produced))
        return _bulk_response([_bulk_ok(0)])

    client.bulk.side_effect = send

    report = service.bulk_index("pages", documents(), batch_size=1)

    # One document read per request. A materialised iterable would show 3, 3, 3.
    assert produced_when_sent == [1, 2, 3]
    assert report["indexed"] == 3


def test_bulk_index_raises_unavailable_on_connection_error(client, service):
    client.bulk.side_effect = ESConnectionError("connection refused")

    with pytest.raises(ElasticsearchUnavailable):
        service.bulk_index("pages", [{"id": "a", "body": {}}])


def test_bulk_index_raises_request_error_when_rejected(client, service):
    client.bulk.side_effect = _bad_request("illegal_argument_exception")

    with pytest.raises(ElasticsearchRequestError):
        service.bulk_index("pages", [{"id": "a", "body": {}}])


# ── search ───────────────────────────────────────────────────────────────


def test_search_propagates_query_and_parses_hits(client, service):
    hit = {"_id": "1", "_score": 1.2, "_source": {"title": "Hello"}}
    client.search.return_value = {
        "hits": {"hits": [hit], "total": {"value": 7, "relation": "eq"}}
    }
    query = {"query": {"match": {"title": "hello"}}}

    result = service.search("posts", query)

    client.search.assert_called_once_with(index="splent_posts", body=query)
    assert result == {"hits": [hit], "total": 7}


def test_search_parses_legacy_integer_total(client, service):
    client.search.return_value = {"hits": {"hits": [], "total": 3}}
    assert service.search("posts", {"query": {"match_all": {}}}) == {
        "hits": [],
        "total": 3,
    }


def test_search_asks_several_indices_and_keeps_the_aggregations(client, service):
    client.search.return_value = {
        "hits": {"hits": [], "total": {"value": 0}},
        "aggregations": {"tags": {"buckets": [{"key": "a", "doc_count": 2}]}},
    }

    result = service.search(["datasets", "files"], {"size": 0}, missing_ok=True)

    client.search.assert_called_once_with(
        index="splent_datasets,splent_files", body={"size": 0}, ignore_unavailable=True
    )
    assert result["aggregations"]["tags"]["buckets"][0]["doc_count"] == 2
    assert service.index_key("splent_files") == "files"


def test_search_raises_unavailable_on_connection_error(client, service):
    client.search.side_effect = ESConnectionError("connection refused")

    with pytest.raises(ElasticsearchUnavailable) as excinfo:
        service.search("posts", {"query": {"match_all": {}}})
    assert "unreachable" in str(excinfo.value)


# ── delete_index ─────────────────────────────────────────────────────────


def test_delete_index_returns_true_on_delete(client, service):
    assert service.delete_index("posts") is True
    client.indices.delete.assert_called_once_with(index="splent_posts")


def test_delete_index_tolerates_missing_index(client, service):
    client.indices.delete.side_effect = _not_found()
    assert service.delete_index("posts") is False


# ── health ───────────────────────────────────────────────────────────────


def test_health_reports_disabled_without_network(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_ENABLED", "false")
    with patch.object(services, "_build_client") as builder:
        info = service.health()
        builder.assert_not_called()
    assert info == {
        "url": "http://localhost:9200",
        "enabled": False,
        "auth": "none",
        "index_prefix": "splent",
        "available": False,
        "status": "disabled",
        "error": None,
    }


def test_health_reports_available(client, service):
    client.info.return_value = {"version": {"number": "8.18.4"}}
    info = service.health()
    assert info["enabled"] is True
    assert info["available"] is True
    assert info["status"] == "available"
    assert info["error"] is None


def test_health_reports_the_index_namespace(monkeypatch, client, service):
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "egc_wiki")
    client.info.return_value = {"version": {"number": "8.18.4"}}
    assert service.health()["index_prefix"] == "egc_wiki"


# ── Two products must never land in one namespace ────────────────────────
#
# The CLI now gives each product its own node, its own data volume and its
# own network, so the prefix is no longer the only thing keeping two
# products apart. It stays a safety property all the same: a product may be
# pointed at a node somebody else already runs, by setting ELASTICSEARCH_URL
# to a shared cluster, and nothing in the feature can tell. How the prefix
# resolves when nobody set one is therefore still the last line of defence,
# not a convenience.


def test_the_product_name_is_the_prefix_when_nothing_set_one(monkeypatch, client):
    monkeypatch.delenv("ELASTICSEARCH_INDEX_PREFIX", raising=False)
    monkeypatch.setenv("SPLENT_APP", "egc_wiki")

    services.ElasticsearchService().index_document("pages", "1", {"title": "x"})

    client.index.assert_called_once_with(
        index="egc_wiki_pages", id="1", document={"title": "x"}
    )


def test_an_unresolved_placeholder_is_treated_as_unset(monkeypatch, client):
    """__PRODUCT__ survives when no product ever merged this feature's env."""
    monkeypatch.setenv("ELASTICSEARCH_INDEX_PREFIX", "__PRODUCT__")
    monkeypatch.setenv("SPLENT_APP", "isia_wiki")

    assert services.ElasticsearchService().index_name("pages") == "isia_wiki_pages"


def test_with_no_prefix_and_no_product_it_refuses(monkeypatch):
    """It fails closed. A shared literal here would be a default that every
    misconfigured product agrees on, which is the collision itself."""
    monkeypatch.delenv("ELASTICSEARCH_INDEX_PREFIX", raising=False)
    monkeypatch.delenv("SPLENT_APP", raising=False)

    with pytest.raises(services.ElasticsearchRequestError) as raised:
        services.ElasticsearchService().index_name("pages")

    assert "ELASTICSEARCH_INDEX_PREFIX" in str(raised.value)


def test_refreshing_a_missing_index_is_not_an_error(client, service):
    """Deleting a missing index is tolerated and refreshing one was not,
    which put a 404 in front of anyone building an index for the first
    time and made a working reindex read like a broken one."""
    from elasticsearch import NotFoundError

    client.indices.refresh.side_effect = NotFoundError(
        "no such index", meta=MagicMock(status=404), body={}
    )

    assert service.refresh_index("pages") is False


def test_refreshing_an_index_that_is_there_reports_it(client, service):
    assert service.refresh_index("pages") is True


# ── Credentials ──────────────────────────────────────────────────────────
#
# The production node runs with security on, the development one without.
# The client is built with whatever the configuration names, and nothing
# when it names nothing, which is what a node without security expects.


def test_without_credentials_the_client_signs_in_as_nobody(service):
    with patch.object(services, "_build_client") as builder:
        service.available()
    builder.assert_called_once_with("http://localhost:9200")
    assert service.auth_mode == "none"


def test_a_password_signs_in_as_the_elastic_user(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "s3cret")
    with patch.object(services, "_build_client") as builder:
        service.available()
    builder.assert_called_once_with(
        "http://localhost:9200", basic_auth=("elastic", "s3cret")
    )
    assert service.auth_mode == "user elastic"


def test_the_user_is_configurable(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_USERNAME", "uvlhub_app")
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "s3cret")
    assert service.auth == {"basic_auth": ("uvlhub_app", "s3cret")}


def test_a_user_without_a_password_sends_nothing(monkeypatch, service):
    monkeypatch.setenv("ELASTICSEARCH_USERNAME", "uvlhub_app")
    assert service.auth == {}


def test_an_api_key_wins_over_the_password(monkeypatch, service):
    """A product pointed at a cluster it does not run still carries the
    password of its own node."""
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "s3cret")
    monkeypatch.setenv("ELASTICSEARCH_API_KEY", "a2V5OnNlY3JldA==")
    with patch.object(services, "_build_client") as builder:
        service.available()
    builder.assert_called_once_with("http://localhost:9200", api_key="a2V5OnNlY3JldA==")
    assert service.auth_mode == "api key"


def test_new_credentials_get_a_new_client(monkeypatch, service):
    """The cache is per URL and credentials, so a changed password is not
    answered by the client built with the old one."""
    with patch.object(
        services, "_build_client", side_effect=lambda *a, **k: MagicMock()
    ) as builder:
        monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "old")
        first = service._client()
        monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "new")
        second = service._client()
        assert service._client() is second
    assert first is not second
    assert builder.call_count == 2


def _resolved_app():
    """An app with this feature's settings resolved as the boot does."""
    import tomllib
    from pathlib import Path

    from splent_framework.params import runtime
    from splent_framework.params.schema import read_pyproject

    root = Path(__file__).resolve().parents[5]
    declared = read_pyproject(
        "splent_feature_elasticsearch",
        tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")),
    )
    app = Flask(__name__)
    registry = runtime.ParamRegistry()
    registry.add(declared)
    app.extensions[runtime.PARAMS_KEY] = registry
    config.inject_config(app)
    runtime.resolve_feature(app, "splent_io.splent_feature_elasticsearch")
    return app


def test_the_credentials_come_from_the_app_config():
    """The framework and the service agree on the keys, in an app context."""
    with patch.dict(
        "os.environ",
        {"ELASTICSEARCH_PASSWORD": "s3cret", "ELASTICSEARCH_USERNAME": "uvlhub_app"},
    ):
        app = _resolved_app()
    assert app.config["ELASTICSEARCH_PASSWORD"] == "s3cret"

    with app.app_context():
        assert ElasticsearchService().auth == {"basic_auth": ("uvlhub_app", "s3cret")}


def test_the_user_defaults_to_elastic_in_the_app_config():
    app = _resolved_app()
    assert app.config["ELASTICSEARCH_URL"] == "http://localhost:9200"
    assert app.config["ELASTICSEARCH_ENABLED"] is True
    assert app.config["ELASTICSEARCH_USERNAME"] == "elastic"
    assert app.config["ELASTICSEARCH_PASSWORD"] == ""
    assert app.config["ELASTICSEARCH_API_KEY"] == ""


def test_a_kill_switch_set_to_a_word_it_does_not_know_stops_the_start(monkeypatch):
    """Before, anything but a yes turned search off without a word."""
    from splent_framework.params.schema import ParamError

    monkeypatch.setenv("ELASTICSEARCH_ENABLED", "maybe")
    with pytest.raises(ParamError, match="ELASTICSEARCH_ENABLED"):
        _resolved_app()


def test_credentials_in_the_url_never_reach_a_message(monkeypatch, client, service):
    monkeypatch.setenv("ELASTICSEARCH_URL", "http://elastic:s3cret@es.internal:9200")
    client.search.side_effect = ESConnectionError("connection refused")

    with pytest.raises(ElasticsearchUnavailable) as raised:
        service.search("posts", {"query": {"match_all": {}}})

    assert "s3cret" not in str(raised.value)
    assert "http://es.internal:9200" in str(raised.value)
    assert service.health()["url"] == "http://es.internal:9200"


def test_refused_credentials_are_told_apart_from_an_absent_node(client, service):
    """A ping says False for both. The status has to say which."""
    client.info.side_effect = _unauthorized()

    info = service.health()

    assert info["available"] is False
    assert info["status"] == "refused"
    assert "security_exception" in info["error"]


def test_an_absent_node_is_unreachable(client, service):
    client.info.side_effect = ESConnectionError("connection refused")

    info = service.health()

    assert info["status"] == "unreachable"
    assert info["available"] is False


def test_a_refused_request_is_a_request_error(client, service):
    client.search.side_effect = _unauthorized()
    with pytest.raises(ElasticsearchRequestError):
        service.search("posts", {"query": {"match_all": {}}})


# ── ensure_index with settings ───────────────────────────────────────────


def test_ensure_index_creates_with_settings_and_mappings(client, service):
    """Custom analyzers are settings, and an open index takes no new ones."""
    client.indices.exists.return_value = False
    settings = {
        "analysis": {
            "analyzer": {"folded": {"type": "custom", "tokenizer": "standard"}}
        }
    }
    mappings = {"properties": {"title": {"type": "text", "analyzer": "folded"}}}

    assert service.ensure_index("posts", mappings=mappings, settings=settings) is True

    client.indices.create.assert_called_once_with(
        index="splent_posts", mappings=mappings, settings=settings
    )


def test_ensure_index_with_settings_only(client, service):
    client.indices.exists.return_value = False
    settings = {"index": {"number_of_shards": 1, "number_of_replicas": 0}}

    service.ensure_index("posts", settings=settings)

    client.indices.create.assert_called_once_with(
        index="splent_posts", settings=settings
    )


def test_ensure_index_leaves_an_existing_index_alone_whatever_the_settings(
    client, service
):
    client.indices.exists.return_value = True

    assert (
        service.ensure_index("posts", settings={"index": {"number_of_shards": 3}})
        is False
    )
    client.indices.create.assert_not_called()


# ── delete_by_query ──────────────────────────────────────────────────────


def test_delete_by_query_deletes_in_the_prefixed_index(client, service):
    client.delete_by_query.return_value = {"deleted": 4, "version_conflicts": 0}

    deleted = service.delete_by_query("posts", {"term": {"dataset_id": 7}})

    assert deleted == 4
    client.delete_by_query.assert_called_once_with(
        index="splent_posts",
        query={"term": {"dataset_id": 7}},
        conflicts="proceed",
        refresh=True,
    )


def test_delete_by_query_can_skip_the_refresh(client, service):
    client.delete_by_query.return_value = {"deleted": 0}

    service.delete_by_query("posts", {"match_all": {}}, refresh=False)

    assert client.delete_by_query.call_args.kwargs["refresh"] is False


def test_delete_by_query_on_a_missing_index_deletes_nothing(client, service):
    client.delete_by_query.side_effect = _not_found()
    assert service.delete_by_query("posts", {"match_all": {}}) == 0


def test_delete_by_query_raises_unavailable_on_connection_error(client, service):
    client.delete_by_query.side_effect = ESConnectionError("connection refused")
    with pytest.raises(ElasticsearchUnavailable):
        service.delete_by_query("posts", {"match_all": {}})


def test_delete_by_query_raises_request_error_when_rejected(client, service):
    client.delete_by_query.side_effect = _bad_request()
    with pytest.raises(ElasticsearchRequestError):
        service.delete_by_query("posts", {"query": {"match_all": {}}})


# ── Aliases ──────────────────────────────────────────────────────────────


def test_alias_targets_lists_the_real_indices(client, service):
    client.indices.get_alias.return_value = {
        "splent_pages_v2": {"aliases": {"splent_pages": {}}},
        "splent_pages_v1": {"aliases": {"splent_pages": {}}},
    }

    assert service.alias_targets("pages") == ["splent_pages_v1", "splent_pages_v2"]
    client.indices.get_alias.assert_called_once_with(name="splent_pages")


def test_alias_targets_of_no_alias_is_empty(client, service):
    client.indices.get_alias.side_effect = _not_found()
    assert service.alias_targets("pages") == []


def test_point_alias_moves_every_reader_in_one_step(client, service):
    client.indices.get_alias.return_value = {"splent_pages_v1": {"aliases": {}}}

    previous = service.point_alias("pages", "pages_v2")

    assert previous == ["splent_pages_v1"]
    client.indices.update_aliases.assert_called_once_with(
        actions=[
            {"remove": {"index": "splent_pages_v1", "alias": "splent_pages"}},
            {"add": {"index": "splent_pages_v2", "alias": "splent_pages"}},
        ]
    )


def test_point_alias_creates_the_alias_the_first_time(client, service):
    client.indices.get_alias.side_effect = _not_found()
    client.indices.exists.return_value = False

    assert service.point_alias("pages", "pages_v1") == []
    client.indices.update_aliases.assert_called_once_with(
        actions=[{"add": {"index": "splent_pages_v1", "alias": "splent_pages"}}]
    )


def test_point_alias_to_where_it_already_points_changes_nothing(client, service):
    client.indices.get_alias.return_value = {"splent_pages_v1": {"aliases": {}}}

    assert service.point_alias("pages", "pages_v1") == []
    client.indices.update_aliases.assert_called_once_with(
        actions=[{"add": {"index": "splent_pages_v1", "alias": "splent_pages"}}]
    )


def test_point_alias_refuses_to_delete_an_index_in_its_way(client, service):
    """An index built before versioning holds the alias's name. Deleting it
    is the caller's decision, not a side effect."""
    client.indices.get_alias.side_effect = _not_found()
    client.indices.exists.return_value = True

    with pytest.raises(ElasticsearchRequestError) as raised:
        service.point_alias("pages", "pages_v1")

    assert "replace_index=True" in str(raised.value)
    client.indices.update_aliases.assert_not_called()


def test_point_alias_replaces_an_index_in_its_way_when_asked(client, service):
    client.indices.get_alias.side_effect = _not_found()
    client.indices.exists.return_value = True

    service.point_alias("pages", "pages_v1", replace_index=True)

    client.indices.update_aliases.assert_called_once_with(
        actions=[
            {"remove_index": {"index": "splent_pages"}},
            {"add": {"index": "splent_pages_v1", "alias": "splent_pages"}},
        ]
    )


def test_an_alias_cannot_be_its_own_index(client, service):
    with pytest.raises(ElasticsearchRequestError):
        service.point_alias("pages", "pages")
    client.indices.update_aliases.assert_not_called()


def test_point_alias_raises_unavailable_on_connection_error(client, service):
    client.indices.get_alias.side_effect = ESConnectionError("connection refused")
    with pytest.raises(ElasticsearchUnavailable):
        service.point_alias("pages", "pages_v2")


# ── feature:elasticsearch status ─────────────────────────────────────────


def test_status_names_the_credentials_when_the_node_refuses(monkeypatch, client):
    monkeypatch.setenv("ELASTICSEARCH_PASSWORD", "wrong")
    client.info.side_effect = _unauthorized()

    result = CliRunner().invoke(commands.status)

    assert result.exit_code == 1
    assert "Auth:    user elastic" in result.output
    assert "Status:  refused" in result.output
    assert "ELASTICSEARCH_PASSWORD" in result.output
    assert "wrong" not in result.output


def test_status_of_an_available_node(client):
    client.info.return_value = {"version": {"number": "8.18.4"}}

    result = CliRunner().invoke(commands.status)

    assert result.exit_code == 0
    assert "Status:  available" in result.output
