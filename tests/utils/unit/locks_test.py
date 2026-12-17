import fcntl
import os
from unittest import mock

from ensemble.utils import locks
from tests.utils.case import Case
from tests.utils.sandbox import scratch


class PollUntil(Case):
    def test_done_at_once_never_sleeps(self):
        with mock.patch("time.sleep") as slept:
            self.assertTrue(locks.poll_until(lambda: True, 0))
        slept.assert_not_called()

    def test_retried_every_poll_until_the_timeout(self):
        retrying = mock.Mock()
        with (
            mock.patch("time.monotonic", side_effect=[0, 0, 0.5, 1]),
            mock.patch("time.sleep") as slept,
        ):
            self.assertFalse(locks.poll_until(lambda: False, 1, retrying=retrying))
        self.assertEqual(slept.call_args_list, [mock.call(locks.LOCK_POLL)] * 2)
        self.assertEqual(retrying.call_count, 2)

    def test_done_on_a_retry(self):
        answers = iter([False, True])
        with mock.patch("time.sleep") as slept:
            self.assertTrue(locks.poll_until(lambda: next(answers), 5))
        slept.assert_called_once_with(locks.LOCK_POLL)

    def test_retrying_may_stop_the_wait(self):
        stop = mock.Mock(side_effect=KeyboardInterrupt)
        with mock.patch("time.sleep"), self.assertRaises(KeyboardInterrupt):
            locks.poll_until(lambda: False, 5, retrying=stop)
        stop.assert_called_once_with()


class FlockWithin(Case):
    def setUp(self):
        path = os.path.join(scratch(self, real=False), "lock")
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, self.fd)
        self.other = os.open(path, os.O_RDWR)
        self.addCleanup(os.close, self.other)

    def test_a_free_lock_is_taken(self):
        self.assertTrue(locks.flock_within(self.fd, fcntl.LOCK_EX, 0))
        with self.assertRaises(BlockingIOError):
            fcntl.flock(self.other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_held_lock_is_taken_once_freed(self):
        fcntl.flock(self.other, fcntl.LOCK_EX)
        with mock.patch("time.sleep", side_effect=lambda _: fcntl.flock(self.other, fcntl.LOCK_UN)):
            self.assertTrue(locks.flock_within(self.fd, fcntl.LOCK_EX, 5))

    def test_a_lock_still_held_past_the_timeout_is_not_taken(self):
        fcntl.flock(self.other, fcntl.LOCK_SH)
        with mock.patch("time.monotonic", side_effect=[0, 1]), mock.patch("time.sleep"):
            self.assertFalse(locks.flock_within(self.fd, fcntl.LOCK_EX, 1))
        self.assertTrue(locks.flock_within(self.fd, fcntl.LOCK_SH, 0))
