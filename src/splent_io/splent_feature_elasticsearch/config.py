"""elasticsearch feature configuration.

Injects the Elasticsearch connection settings into Flask app.config.

The default URL targets a local node (http://localhost:9200). When the
feature's Docker service is used, the product's .env sets
ELASTICSEARCH_URL=http://splent_feature_elasticsearch:9200 so containers
resolve the node by service name on splent_network (same pattern as
splent_feature_redis).

To regenerate from source code: splent feature:inject-config splent_feature_elasticsearch
"""

import os


def _as_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def inject_config(app):
    app.config.update(
        {
            "ELASTICSEARCH_URL": os.getenv("ELASTICSEARCH_URL", "http://localhost:9200"),
            "ELASTICSEARCH_ENABLED": _as_bool(os.getenv("ELASTICSEARCH_ENABLED", "true")),
        }
    )
