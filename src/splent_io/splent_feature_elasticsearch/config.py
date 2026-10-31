"""elasticsearch feature configuration.

[tool.splent.config_schema] in pyproject.toml declares the connection
settings, and the framework resolves each one into app.config, typed, right
after inject_config: the default, the product's [tool.splent.config], then
the environment.

The default URL targets a local node (http://localhost:9200). When the
feature's Docker service is used, the feature's docker/.env sets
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
what keeps two products from writing into one index. The feature ships the
value __PRODUCT__, which product:env --merge and product:build resolve to
the product name; the service falls back to the running product's name when
it is empty or unresolved.
"""


def inject_config(app):
    """Nothing to derive: the framework resolves every declared key."""
