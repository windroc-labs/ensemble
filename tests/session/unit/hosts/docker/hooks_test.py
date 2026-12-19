"""hosts/docker/hooks.py: a hook worker's wait for its resident process's reply."""

from ensemble.session.hosts.docker import hooks
from tests.session.case import Case


class HookWorkerTest(Case):
    def test_its_wait_takes_the_network_slow_factor(self):
        self.assertEqual(hooks.HookWorker(["hook", self.home]).wait, hooks.HOOK_WAIT)
        self.network_slow_factor(3)
        self.assertEqual(hooks.HookWorker(["hook", self.home]).wait, 3 * hooks.HOOK_WAIT)
