"""A caller's timeout outlasts the broker work it waits for, across layers and languages."""

import re
from pathlib import Path

from ensemble import utils
from ensemble.manager.engine import crew
from ensemble.session.harness import guard
from ensemble.session.hosts.docker import broker
from ensemble.utils import host_gh
from tests.case import REPO, Case


def go_seconds(path: str, name: str) -> int:
    """`name`'s whole seconds, declared in src/broker/<path> as `<var|const> name = N * time.Second`."""
    text = Path(REPO, "src/broker", path).read_text(encoding="utf-8")
    found = re.search(rf"^(?:var|const) {name} = ([0-9]+) \* time\.Second$", text, re.MULTILINE)
    if found is None:
        raise AssertionError(f"src/broker/{path}: no {name} in whole seconds")
    return int(found[1])


class TimeoutOrder(Case):
    def test_a_crew_start_outlasts_the_docker_brokers_command(self):
        self.assertGreaterEqual(crew.BROKER_START, broker.TIMEOUT)
        self.assertGreater(crew.start_timeout(), broker.TIMEOUT)

    def test_host_gh_outlasts_the_brokers_gh_login(self):
        self.assertGreater(host_gh.BROKER_TIMEOUT, go_seconds("host_gh.go", "ghLoginTimeout"))


class SlowFactorRange(Case):
    def test_the_broker_python_and_the_guard_take_one_range(self):
        text = Path(REPO, "src/broker/internal/docker/target.go").read_text(encoding="utf-8")
        found = re.search(r"^\s+maxSlowFactor\s+= ([0-9]+)$", text, re.MULTILINE)
        assert found is not None
        self.assertEqual(int(found[1]), utils.network.SLOW_FACTOR_MAX)
        self.assertEqual(guard.SLOW_FACTOR_MAX, utils.network.SLOW_FACTOR_MAX)
