"""Probe the Django health endpoint through the production Gunicorn socket."""

import http.client
import json
import os
import socket
import sys


def main(ready=False, tcp=False):
    path = "/healthz/"
    header = ""
    if ready:
        import base64
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
        from common.readiness import signer

        path = "/readyz/"
        header = f"X-Ready-Probe: {signer().sign(path)}\r\n"
        user = os.environ.get("TEST_BASIC_AUTH_USER")
        password = os.environ.get("TEST_BASIC_AUTH_PASSWORD")
        if user and password:
            token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
            header += f"Authorization: Basic {token}\r\n"
    hosts = os.environ.get("ALLOWED_HOSTS", "").split(",")
    host = next((value.strip().lstrip(".") for value in hosts if value.strip() not in ("", "*")), "localhost")
    with socket.socket(socket.AF_INET if tcp else socket.AF_UNIX) as connection:
        connection.settimeout(5 if ready else 3)
        connection.connect(("127.0.0.1", int(os.getenv("PORT", "8000"))) if tcp else "/app/run/gunicorn.sock")
        connection.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\n{header}"
            "X-Forwarded-Proto: https\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        with http.client.HTTPResponse(connection) as response:
            response.begin()
            return response.status == 200 and json.loads(response.read(4096)) == {"status": "ok"}


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--ready"], ["--ready", "--tcp"]):
        raise SystemExit("usage: health-probe.py [--ready [--tcp]]")
    raise SystemExit(0 if main(ready=bool(sys.argv[1:]), tcp="--tcp" in sys.argv) else 1)
