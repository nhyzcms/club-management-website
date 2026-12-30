"""Serialize short read/modify/write operations on keys without a backing row."""

from contextlib import contextmanager
from threading import RLock

from django.db import connection, transaction

_local_lock = RLock()


@contextmanager
def transaction_key_lock(key: str):
    """Use a PostgreSQL transaction lock, or a process lock for local SQLite."""
    if connection.vendor == "postgresql":
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [key])
            yield
    else:
        with _local_lock, transaction.atomic():
            yield
