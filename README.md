# splent_feature_elasticsearch

Reusable Elasticsearch infrastructure for SPLENT products (service archetype).
Ships a single-node Elasticsearch 8.x container and a generic, domain-agnostic
`ElasticsearchService` that any feature can consume through the service locator.

## What it provides

- `ElasticsearchService` (registered in the service locator):
  `available()`, `ensure_index(name, mappings=None)`,
  `index_document(index, id, body)`, `delete_document(index, id)`,
  `search(index, query_body)`, `delete_index(name)`, `health()`.
- Docker: `docker/docker-compose.dev.yml` (host port published) and
  `docker/docker-compose.prod.yml` (internal-only on `splent_network`),
  both with a healthcheck and a named `elasticsearch_data` volume.
- CLI: `splent feature:elasticsearch status`.

## Graceful degradation

Elasticsearch is a soft dependency. `available()` never raises; every other
operation raises `ElasticsearchUnavailable` when the node is disabled or
unreachable, so consumers decide how to fall back:

```python
from splent_framework.services.service_locator import service_proxy
from splent_io.splent_feature_elasticsearch.services import ElasticsearchUnavailable

es = service_proxy("ElasticsearchService")

try:
    results = es.search("posts", {"query": {"match": {"title": query}}})
except ElasticsearchUnavailable:
    results = fallback_sql_search(query)
```

## Configuration

| Env var | Default | Purpose |
| --- | --- | --- |
| `ELASTICSEARCH_URL` | `http://localhost:9200` | Node URL. The Docker `.env` sets `http://splent_feature_elasticsearch:9200` for container-to-container access. |
| `ELASTICSEARCH_ENABLED` | `true` | Feature kill switch; when false all operations degrade immediately. |
| `ELASTICSEARCH_HOST_PORT` | `9201` | Host port published in development only. |

## Tests

```bash
splent feature:test splent_feature_elasticsearch
```

Unit tests mock the client boundary — no network access required.
