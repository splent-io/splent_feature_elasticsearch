"""
CLI commands contributed by splent_feature_elasticsearch.

These commands are auto-discovered by the framework and exposed in the
SPLENT CLI under the ``feature:elasticsearch`` group.

Usage::

    splent feature:elasticsearch status
"""

import click

from splent_io.splent_feature_elasticsearch.services import ElasticsearchService


@click.command("status")
def status():
    """Show the Elasticsearch connection status for the active product."""
    service = ElasticsearchService()
    info = service.health()

    click.echo(f"  URL:     {info['url']}")
    click.echo(f"  Auth:    {info['auth']}")
    click.echo(f"  Enabled: {'yes' if info['enabled'] else 'no'}")
    # A node somebody else runs may hold other products' indices too, and the
    # prefix is the only thing telling this product's apart.
    click.echo(f"  Indices: {info['index_prefix']}_*")

    if not info["enabled"]:
        click.secho("  Status:  disabled (ELASTICSEARCH_ENABLED=false)", fg="yellow")
        return

    if info["available"]:
        click.secho("  Status:  available", fg="green")
        return

    click.secho(f"  Status:  {info['status']}", fg="red")
    click.echo(f"  Reason:  {info['error']}")
    if info["status"] == "refused":
        click.echo(
            "  A node with security on refuses a client without the right "
            "credentials: check ELASTICSEARCH_PASSWORD or ELASTICSEARCH_API_KEY."
        )
    raise SystemExit(1)


cli_commands = [status]
