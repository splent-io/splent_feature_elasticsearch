"""
Unit tests for splent_feature_elasticsearch.

The Elasticsearch client is mocked at the boundary (services._build_client),
so no test ever opens a network connection. Exception classes are the real
ones from the ``elasticsearch`` package so the except clauses in the service
are exercised for real.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from elasticsearch import BadRequestError
from elasticsearch import ConnectionError as ESConnectionError
from elasticsearch import ConnectionTimeout, NotFoundError

from splent_io.splent_feature_elasticsearch import services
from splent_io.splent_feature_elasticsearch.services import (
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


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Isolate every test from the host environment and the client cache."""
    monkeypatch.delenv("ELASTICSEARCH_URL", raising=False)
    monkeypatch.delenv("ELASTICSEARCH_ENABLED", raising=False)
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


# ── available() — never raises ───────────────────────────────────────────


def test_available_true_when_ping_succeeds(client, service):
    client.ping.return_value = True
    assert service.available() is True


def test_available_false_when_ping_returns_false(client, service):
    client.ping.return_value = False
    assert service.available() is False


def test_available_false_when_ping_raises(client, service):
    client.ping.side_effect = ESConnectionError("connection refused")
    assert service.available() is False


def test_available_false_when_ping_times_out(client, service):
    client.ping.side_effect = ConnectionTimeout("timed out")
    assert service.available() is False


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


# ── ensure_index ─────────────────────────────────────────────────────────


def test_ensure_index_creates_when_missing(client, service):
    client.indices.exists.return_value = False
    mappings = {"properties": {"title": {"type": "text"}}}

    created = service.ensure_index("posts", mappings=mappings)

    assert created is True
    client.indices.create.assert_called_once_with(index="posts", mappings=mappings)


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
    client.indices.refresh.assert_called_once_with(index="posts")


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
    client.index.assert_called_once_with(index="posts", id="42", document={"title": "Hello"})


def test_index_document_raises_unavailable_on_connection_error(client, service):
    client.index.side_effect = ESConnectionError("connection refused")

    with pytest.raises(ElasticsearchUnavailable):
        service.index_document("posts", "42", {"title": "Hello"})


def test_delete_document_returns_true_on_delete(client, service):
    assert service.delete_document("posts", "42") is True
    client.delete.assert_called_once_with(index="posts", id="42")


def test_delete_document_tolerates_missing_document(client, service):
    client.delete.side_effect = _not_found()
    assert service.delete_document("posts", "42") is False


def test_delete_document_raises_unavailable_on_connection_error(client, service):
    client.delete.side_effect = ConnectionTimeout("timed out")
    with pytest.raises(ElasticsearchUnavailable):
        service.delete_document("posts", "42")


# ── search ───────────────────────────────────────────────────────────────


def test_search_propagates_query_and_parses_hits(client, service):
    hit = {"_id": "1", "_score": 1.2, "_source": {"title": "Hello"}}
    client.search.return_value = {
        "hits": {"hits": [hit], "total": {"value": 7, "relation": "eq"}}
    }
    query = {"query": {"match": {"title": "hello"}}}

    result = service.search("posts", query)

    client.search.assert_called_once_with(index="posts", body=query)
    assert result == {"hits": [hit], "total": 7}


def test_search_parses_legacy_integer_total(client, service):
    client.search.return_value = {"hits": {"hits": [], "total": 3}}
    assert service.search("posts", {"query": {"match_all": {}}}) == {
        "hits": [],
        "total": 3,
    }


def test_search_raises_unavailable_on_connection_error(client, service):
    client.search.side_effect = ESConnectionError("connection refused")

    with pytest.raises(ElasticsearchUnavailable) as excinfo:
        service.search("posts", {"query": {"match_all": {}}})
    assert "unreachable" in str(excinfo.value)


# ── delete_index ─────────────────────────────────────────────────────────


def test_delete_index_returns_true_on_delete(client, service):
    assert service.delete_index("posts") is True
    client.indices.delete.assert_called_once_with(index="posts")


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
        "available": False,
    }


def test_health_reports_available(client, service):
    client.ping.return_value = True
    info = service.health()
    assert info["enabled"] is True
    assert info["available"] is True
