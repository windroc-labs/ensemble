"""The network slow factor: network_slow_factor in config.local.toml's [docker] table, which the
broker reads too. A wait on the Docker target's network is its base times the factor, read at each
call so a change applies at once.
"""

import contextlib
import os
from typing import cast

from ensemble.utils.config_file import LOCAL, ConfigFileError, load

TABLE = "docker"
KEY = "network_slow_factor"
SLOW_FACTOR_MAX = 10
_good = [1.0]  # the last good factor


def slow_factor(local: str = LOCAL) -> float:
    """1 without the file, table or key; ConfigFileError unless 1 <= factor <= SLOW_FACTOR_MAX."""
    path = os.path.expanduser(local)
    try:
        found = load(path)
    except FileNotFoundError:
        return 1.0
    except ValueError as error:
        raise ConfigFileError(f"{local}: {error}") from None
    table = found.get(TABLE, {})
    if not isinstance(table, dict):
        raise ConfigFileError(f"{local}: [{TABLE}]: want a table")
    value = cast("dict[str, object]", table).get(KEY, 1)
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not 1 <= value <= SLOW_FACTOR_MAX
    ):
        raise ConfigFileError(
            f"{local}: [{TABLE}] {KEY}: want a number from 1 to {SLOW_FACTOR_MAX}"
        )
    return float(value)


def network_wait(seconds: float) -> float:
    """Never raises: an unreadable or invalid file keeps the last good factor."""
    with contextlib.suppress(ConfigFileError, OSError, ValueError):
        _good[0] = slow_factor()
    return seconds * _good[0]
