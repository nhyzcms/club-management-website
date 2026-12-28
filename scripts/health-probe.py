"""Probe the Django health endpoint through the production Gunicorn socket."""

import http.client
import json
import os
import socket


def main():
    hosts = os.environ.get("ALLOWED_HOSTS", "").split(",")
    host = next((value.strip().lstrip(".") for value in hosts if value.strip() not in ("", "*")), "localhost")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(3)
        connection.connect("/app/run/gunicorn.sock")
        connection.sendall(
            f"GET /healthz/ HTTP/1.1\r\nHost: {host}\r\n"
            "X-Forwarded-Proto: https\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        with http.client.HTTPResponse(connection) as response:
            response.begin()
            return response.status == 200 and json.loads(response.read(4096)) == {"status": "ok"}


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
