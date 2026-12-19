"""utils/network.py: config.local.toml's [docker] network_slow_factor and the waits it scales."""

import os

from ensemble.utils import ConfigFileError, network_wait, slow_factor
from tests.utils.case import Case


class SlowFactorTest(Case):
    def local(self, text: str) -> str:
        path = os.path.join(self.home, "config.local.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_absent_file_table_or_key_is_one(self):
        self.assertEqual(slow_factor(os.path.join(self.home, "missing.toml")), 1.0)
        self.assertEqual(slow_factor(self.local("[session]\n")), 1.0)
        self.assertEqual(slow_factor(self.local('[docker]\nhost = "ssh://pc"\n')), 1.0)

    def test_a_number_from_one_to_ten(self):
        for text, want in (("1", 1.0), ("3", 3.0), ("2.5", 2.5), ("10", 10.0)):
            with self.subTest(text):
                path = self.local(f"[docker]\nnetwork_slow_factor = {text}\n")
                self.assertEqual(slow_factor(path), want)
                self.assertIsInstance(slow_factor(path), float)

    def test_anything_else_names_the_key(self):
        for text in ("0", "0.5", "-1", "11", "10.5", '"2"', "true", "nan", "inf", "[2]"):
            with (
                self.subTest(text),
                self.assertRaisesRegex(
                    ConfigFileError, r"\[docker\] network_slow_factor: want a number from 1 to 10"
                ),
            ):
                slow_factor(self.local(f"[docker]\nnetwork_slow_factor = {text}\n"))

    def test_a_docker_key_that_is_not_a_table_is_an_error(self):
        with self.assertRaisesRegex(ConfigFileError, r"\[docker\]: want a table"):
            slow_factor(self.local("docker = 1\n"))

    def test_invalid_toml_is_an_error(self):
        with self.assertRaisesRegex(ConfigFileError, "config.local.toml"):
            slow_factor(self.local("[docker\n"))

    def test_the_default_file_is_read_at_each_call(self):
        os.makedirs(self.ensemble, exist_ok=True)
        path = os.path.join(self.ensemble, "config.local.toml")
        self.assertEqual(network_wait(10), 10)
        with open(path, "w", encoding="utf-8") as f:
            f.write("[docker]\nnetwork_slow_factor = 3\n")
        self.assertEqual(network_wait(10), 30)
        self.assertEqual(network_wait(2.5), 7.5)

    def test_a_file_broken_mid_run_keeps_the_last_good_factor(self):
        os.makedirs(self.ensemble, exist_ok=True)
        path = os.path.join(self.ensemble, "config.local.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[docker]\nnetwork_slow_factor = 3\n")
        self.assertEqual(network_wait(10), 30)
        for broken in ("[docker]\nnetwork_slow_factor = 0.5\n", "[docker\n", "docker = 1\n"):
            with self.subTest(broken), open(path, "w", encoding="utf-8") as f:
                f.write(broken)
            self.assertEqual(network_wait(10), 30)
        os.remove(path)
        self.assertEqual(network_wait(10), 10)
