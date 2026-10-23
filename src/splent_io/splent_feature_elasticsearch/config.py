"""elasticsearch feature configuration.

Injects the Elasticsearch connection settings into Flask app.config.

The default URL targets a local node (http://localhost:9200). When the
feature's Docker service is used, the product's .env sets
ELASTICSEARCH_URL=http://splent_feature_elasticsearch:9200 so containers
resolve the node by service name on the product's network (same pattern as
splent_feature_redis).

Credentials: the production node runs with security on, and the app signs
in as ELASTICSEARCH_USERNAME with ELASTICSEARCH_PASSWORD, the password
docker-compose.prod.yml gives the node. ELASTICSEARCH_API_KEY, when set, is
used instead, which is how a product talks to a cluster it does not run. The
development node runs without security, and both stay empty there.

ELASTICSEARCH_INDEX_PREFIX names this product's indices on the node. Each
product runs its own node now, but a product pointed at a node somebody else
runs shares one flat namespace of index names with them, and the prefix is
what keeps two products from writing into one index. The feature's .env
ships the value __PRODUCT__, which product:env --merge and product:build
resolve to the product name.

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
            # Only used with a password. "elastic" is the superuser the
            # production node creates from that password.
            "ELASTICSEARCH_USERNAME": os.getenv("ELASTICSEARCH_USERNAME", "elastic"),
            "ELASTICSEARCH_PASSWORD": os.getenv("ELASTICSEARCH_PASSWORD", ""),
            # Wins over the user and the password when both are set.
            "ELASTICSEARCH_API_KEY": os.getenv("ELASTICSEARCH_API_KEY", ""),
        }
    )
