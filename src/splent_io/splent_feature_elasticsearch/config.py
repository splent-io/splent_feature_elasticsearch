"""elasticsearch feature configuration.

Injects the Elasticsearch connection settings into Flask app.config.

The default URL targets a local node (http://localhost:9200). When the
feature's Docker service is used, the product's .env sets
ELASTICSEARCH_URL=http://splent_feature_elasticsearch:9200 so containers
resolve the node by service name on splent_network (same pattern as
splent_feature_redis).

ELASTICSEARCH_INDEX_PREFIX is what keeps two products apart on that node. In
development every product in the workspace reaches the same container and the
same data volume, because the CLI starts the feature as its own compose
project named after the feature and not after any product. Index names are a
node-wide namespace, so without a prefix two products indexing "pages" would
overwrite each other's documents. The feature's .env ships the value
__PRODUCT__, which product:env --merge and product:build resolve to the
product name.

To regenerate from source code: splent feature:inject-config splent_feature_elasticsearch
"""

import os


def _as_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def inject_config(app):
    app.config.update(
        {
            "ELASTICSEARCH_URL": os.getenv(
                "ELASTICSEARCH_URL", "http://localhost:9200"
            ),
            "ELASTICSEARCH_ENABLED": _as_bool(
                os.getenv("ELASTICSEARCH_ENABLED", "true")
            ),
            # Empty on purpose. The service falls back to the name of the
            # product that is running, which is the namespace wanted and is
            # always known inside one. A shared literal here would be a
            # default that every misconfigured product agrees on, which is
            # exactly the collision this variable exists to prevent.
            "ELASTICSEARCH_INDEX_PREFIX": os.getenv("ELASTICSEARCH_INDEX_PREFIX", ""),
        }
    )
