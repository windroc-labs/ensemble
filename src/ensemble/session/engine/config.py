"""The session layer's configuration entry point."""

from ensemble.utils import LOCAL, read_resources
from ensemble.utils.network import slow_factor

CONFIG_RESOURCES = (("ensemble.session", "config.toml"),)


def read_config(*, local: str = LOCAL) -> dict:
    slow_factor(local)
    return read_resources(CONFIG_RESOURCES, local=local)
