"""The session layer's configuration entry point."""

from ensemble import utils
from ensemble.utils import LOCAL, read_resources

CONFIG_RESOURCES = (("ensemble.session", "config.toml"),)


def read_config(*, local: str = LOCAL) -> dict:
    utils.slow_factor(local)
    return read_resources(CONFIG_RESOURCES, local=local)
