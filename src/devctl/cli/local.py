"""local commands: local development tooling."""

import click


@click.group()
def local() -> None:
    """Local - local dev tooling."""
    pass


@local.group()
def doppler() -> None:
    """Shared Doppler token for running services locally."""
    pass


def _require_config():
    from devctl.core.doppler_token import CONFIG_RELATIVE_PATH, DopplerSyncError, load_config

    try:
        config = load_config()
    except DopplerSyncError as e:
        raise click.ClickException(str(e))
    if config is None:
        raise click.ClickException(
            f"no managed repo has {CONFIG_RELATIVE_PATH}. Run 'devctl ai-kit update' and try again."
        )
    return config


@doppler.command()
def sync() -> None:
    """Download the latest token now and turn on background sync.

    Opens the AWS login page in the browser when the login has expired.
    """
    from devctl.core.doppler_token import DopplerSyncError, force_sync, set_enabled

    config = _require_config()
    click.echo("Fetching the Doppler token. Approve the AWS login if a browser page opens.")
    try:
        message = force_sync(config)
    except DopplerSyncError as e:
        raise click.ClickException(str(e))
    set_enabled(True)
    click.echo(f"Done: {message}. Restart your local services to use it.")


@doppler.command()
def status() -> None:
    """Show whether sync is on and which token version is saved."""
    from devctl.core.doppler_token import is_enabled, local_version

    config = _require_config()
    version = local_version(config)
    click.echo(f"Background sync: {'on' if is_enabled(config) else 'off'}")
    click.echo(f"Token file:      {config.token_file}" + ("" if config.token_file.exists() else " (missing)"))
    click.echo(f"Token version:   {version if version is not None else 'unknown'}")


@doppler.command()
def disable() -> None:
    """Turn off background sync on this machine. Keeps the saved token."""
    from devctl.core.doppler_token import set_enabled

    set_enabled(False)
    click.echo("Background Doppler sync is off. Turn it on with: devctl local doppler sync")
