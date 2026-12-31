"""隔离边界不依赖开发机实际安装 Docker。"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import test_postgres as pg


class ServerGuardTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "CI 使用 Bash 验证 E2E 启动前的拒绝路径")
    def test_rejects_external_targets_before_migration(self):
        script = Path(__file__).resolve().parents[2] / "scripts/e2e-server.sh"
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "keep.sqlite3"
            sentinel.write_text("unchanged")
            for env in [
                {"DJANGO_DB_FILE": str(sentinel)},
                {"DB_ENGINE": "postgresql", "DB_NAME": "club", "DB_HOST": "db.invalid"},
                {"DB_ENGINE": "mysql"},
                {"CLUB_E2E_PORT": "70000"},
            ]:
                with self.subTest(env=env):
                    result = subprocess.run(["bash", str(script)], env={"PATH": os.environ["PATH"], **env},
                                            capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(sentinel.read_text(), "unchanged")


@unittest.skipUnless(os.getenv("CLUB_RUN_CONTAINER_TESTS") == "1", "需显式启用 Docker 隔离集成验证")
class ContainerLifecycleTests(unittest.TestCase):
    def test_overlap_failure_retry_and_cleanup(self):
        def query(db, sql):
            name = db["DB_NAME"]
            return pg.docker("exec", name, "psql", "-U", name, "-d", name, "-v", "ON_ERROR_STOP=1", "-Atc", sql)

        exists = "SELECT to_regclass('public.isolation_probe') IS NOT NULL"
        with pg.postgres() as first:
            query(first, "CREATE TABLE isolation_probe (id integer)")
            with self.assertRaisesRegex(RuntimeError, "模拟中断"):
                with pg.postgres() as other:
                    self.assertNotEqual(first["DB_PORT"], other["DB_PORT"])
                    self.assertEqual(query(other, exists), "f")
                    query(other, "CREATE TABLE isolation_probe (id integer)")
                    raise RuntimeError("模拟中断")
            self.assertEqual(query(first, exists), "t")
            with pg.postgres() as retry:
                self.assertEqual(query(retry, exists), "f")
        for db in (first, other, retry):
            self.assertEqual(pg.docker("ps", "-aq", "--filter", "name=" + db["DB_NAME"]), "")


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
