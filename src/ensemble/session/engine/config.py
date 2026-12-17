"""The session layer's configuration entry point; its network waits read the slow factor here."""

from ensemble.utils import LOCAL, network_wait, read_resources, slow_factor

CONFIG_RESOURCES = (("ensemble.session", "config.toml"),)

__all__ = ["CONFIG_RESOURCES", "network_wait", "read_config"]


def read_config(*, local: str = LOCAL) -> dict:
    found = read_resources(CONFIG_RESOURCES, local=local)
    slow_factor(local)
    return found
