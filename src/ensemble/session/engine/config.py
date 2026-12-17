"""The session layer's configuration entry point."""

from ensemble.utils import LOCAL, read_resources, slow_factor

CONFIG_RESOURCES = (("ensemble.session", "config.toml"),)


def read_config(*, local: str = LOCAL) -> dict:
    found = read_resources(CONFIG_RESOURCES, local=local)
    slow_factor(local)
    return found
