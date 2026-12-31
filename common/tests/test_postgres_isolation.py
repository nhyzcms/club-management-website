"""隔离边界不依赖开发机实际安装 Docker。"""

import unittest
from unittest.mock import patch

from scripts import test_postgres as pg


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {}, clear=True))
        self.docker = self.enterContext(patch.object(pg, "docker"))
        self.container = "a" * 64

    def test_remote_engine_rejected_before_creation(self):
        self.docker.return_value = "tcp://remote:2376"
        with self.assertRaises(OSError), pg.postgres():
            self.fail("unexpected connection")
        self.assertEqual(self.docker.call_count, 1)

    def test_invalid_address_never_reaches_django(self):
        self.docker.side_effect = ["unix:///var/run/docker.sock", self.container, "", "0.0.0.0:5432", ""]
        with self.assertRaises(OSError), pg.postgres():
            self.fail("unexpected connection")
        self.docker.assert_called_with("rm", "-fv", self.container)

    def test_cleanup_even_on_cancel(self):
        self.docker.side_effect = ["npipe:////./pipe/docker_engine", self.container, "", "127.0.0.1:32101", ""]
        with patch.object(pg.subprocess, "run") as ready, self.assertRaises(KeyboardInterrupt):
            ready.return_value.returncode = 0
            with pg.postgres() as env:
                self.assertEqual(env["DB_HOST"], "127.0.0.1")
                self.assertEqual(env["DB_PORT"], "32101")
                self.assertRegex(env["DB_NAME"], "^club_test_[0-9a-f]{16}$")
                raise KeyboardInterrupt
        self.docker.assert_called_with("rm", "-fv", self.container)
