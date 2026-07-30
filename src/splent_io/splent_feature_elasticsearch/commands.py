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
    click.echo(f"  Enabled: {'yes' if info['enabled'] else 'no'}")
    # The node is shared by every product in the workspace, so the prefix is
    # the only thing telling one product's indices from another's.
    click.echo(f"  Indices: {info['index_prefix']}_*")

    if not info["enabled"]:
        click.secho("  Status:  disabled (ELASTICSEARCH_ENABLED=false)", fg="yellow")
        return

    if info["available"]:
        click.secho("  Status:  available", fg="green")
    else:
        click.secho("  Status:  unreachable", fg="red")
        raise SystemExit(1)


cli_commands = [status]
