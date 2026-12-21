"""The installer's gh login check, over `gh auth status --json hosts` output."""

import io
import json
import sys
from unittest import mock

from tests.case import Case
from tests.unit.install_script import program


def account(state):
    return {"state": state, "active": False, "host": "github.com", "login": f"user-{state}"}


class GhLoggedInTest(Case):
    def status(self, *states):
        hosts = {"github.com": [account(s) for s in states]} if states else {}
        stdin = io.StringIO(json.dumps({"hosts": hosts}))
        with mock.patch.object(sys, "stdin", stdin), self.assertRaises(SystemExit) as done:
            exec(program("gh_logged_in"), {})
        return done.exception.code

    def test_one_valid_account_among_invalid_ones_is_logged_in(self):
        self.assertEqual(self.status("error", "success", "timeout"), 0)

    def test_a_single_valid_account_is_logged_in(self):
        self.assertEqual(self.status("success"), 0)

    def test_only_invalid_accounts_is_not_logged_in(self):
        self.assertEqual(self.status("error", "timeout"), 1)

    def test_no_account_is_not_logged_in(self):
        self.assertEqual(self.status(), 1)
