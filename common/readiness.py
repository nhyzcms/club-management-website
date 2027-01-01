"""Internal readiness, independent of sessions, policy caches and liveness."""
import logging
from concurrent.futures import Future
from threading import BoundedSemaphore, Thread

from django.conf import settings
from django.core.signing import BadSignature, TimestampSigner
from django.db import connections
from django.http import HttpResponseNotFound, JsonResponse
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

logger = logging.getLogger(__name__)
DEADLINE = 3
_slot = BoundedSemaphore(1)


def signer():
    return TimestampSigner(salt="common.readiness.v1", fallback_keys=[])


def authorized(request):
    if request.method != "GET" or settings.SECRET_KEY.startswith("django-insecure-"):
        return False
    try:
        return signer().unsign(request.headers.get("X-Ready-Probe", ""), max_age=15) == "/readyz/"
    except (BadSignature, ValueError):
        return False


def database_ready():
    # A short-lived connection with its own timeouts, never mutate application connections.
    db = connections["default"].copy()
    if db.vendor == "postgresql":
        db.settings_dict["OPTIONS"].update(connect_timeout=2, options="-c statement_timeout=1000")
    try:
        with db.cursor() as cursor:
            cursor.execute("SELECT 1")
            return cursor.fetchone() == (1,)
    finally:
        db.close()


def dependencies_ready():
    dependency = "database"
    try:
        if not database_ready():
            return False
        if settings.REDIS_URL:
            dependency = "redis"
            with Redis.from_url(settings.REDIS_URL, socket_connect_timeout=0.5,
                                socket_timeout=0.5, retry=Retry(NoBackoff(), 0)) as client:
                return bool(client.ping())
        return True
    except Exception as exc:  # noqa: BLE001 — 探活异常只记录类型并返回未就绪
        # Driver messages may contain connection details.
        logger.warning("readiness failed: %s (%s)", dependency, type(exc).__name__)
        return False


def probe():
    # Bound even DNS stalls. A stuck driver cannot spawn a queue of new threads.
    if not _slot.acquire(blocking=False):
        return False
    result = Future()

    def run():
        try:
            ok = dependencies_ready()
        finally:
            _slot.release()
        result.set_result(ok)

    try:
        Thread(target=run, daemon=True).start()
    except RuntimeError:
        _slot.release()
        return False
    try:
        return result.result(timeout=DEADLINE)
    except TimeoutError:
        logger.warning("readiness deadline exceeded")
        return False


def readiness_middleware(get_response):
    def middleware(request):
        if request.path_info != "/readyz/":
            return get_response(request)
        if not authorized(request):
            return HttpResponseNotFound(headers={"Cache-Control": "no-store"})
        ready = probe()
        return JsonResponse({"status": "ok" if ready else "unavailable"},
                            status=200 if ready else 503, headers={"Cache-Control": "no-store"})

    return middleware
