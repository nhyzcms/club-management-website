"""Only create disposable local PostgreSQL clusters. Never accept a DSN or an existing DB."""

from contextlib import contextmanager
import os
import re
import secrets
import subprocess
import time

IMAGE = "postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325"


def docker(*args, env=None):
    return subprocess.check_output(["docker", *args], text=True, env=env, timeout=180).strip()


@contextmanager
def postgres():
    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith(("unix://", "npipe://")) or os.getenv("DOCKER_HOST"):
        raise OSError("只允许本地 Docker 默认连接")
    # 随机角色、口令、库名及端口均由本次运行生成。禁止挂载宿主机数据。
    name = "club_test_" + secrets.token_hex(8)
    password = secrets.token_hex(24)
    container = docker(
        "create", "--name", name, "--label", f"club.disposable={name}", "--publish", "127.0.0.1::5432",
        "--tmpfs", "/var/lib/postgresql/data", "--env", "POSTGRES_PASSWORD",
        "--env", f"POSTGRES_USER={name}", "--env", f"POSTGRES_DB={name}", IMAGE,
        env={**os.environ, "POSTGRES_PASSWORD": password},
    )
    if not re.fullmatch("[0-9a-f]{64}", container):
        raise OSError("Docker 未返回容器 ID")
    try:
        docker("start", container)
        address = docker("port", container, "5432/tcp")
        match = re.fullmatch(r"127\.0\.0\.1:(\d{1,5})", address)
        if not match or not 1024 <= int(match[1]) <= 65535:
            raise OSError("拒绝非隔离端口")
        for _ in range(60):
            # 初始化阶段的临时 postmaster 只监听 Unix socket。
            if subprocess.run(["docker", "exec", container, "pg_isready", "-q",
                               "-h", "127.0.0.1", "-U", name, "-d", name], timeout=10).returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise OSError("PostgreSQL 启动超时")
        yield dict(DB_ENGINE="postgresql", DB_HOST="127.0.0.1", DB_PORT=match[1],
                   DB_NAME=name, DB_USER=name, DB_PASSWORD=password)
    finally:
        docker("rm", "-fv", container)
