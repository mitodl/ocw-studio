"""UUID rename logs contain JSON lines of [content ID, parts], then a final summary."""  # noqa: INP001

import json
from contextlib import contextmanager
from os import SEEK_END

from django.db import connection, transaction

_LOCK_NAMESPACE = 0x55554944  # UUID
_INV_WRITE = 0x20000  # PostgreSQL lo_open mode


def create(count):
    """Allocate an empty patch log for each chunk before dispatch."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT lo_create(0) FROM generate_series(1, %s)", [count])
        return [log_id for (log_id,) in cursor.fetchall()]


def _lock(cursor, log_id):
    """Serialize changes to this log across deliveries of the same chunk."""
    cursor.execute(
        "SELECT pg_advisory_xact_lock(%s, %s::oid::integer)",
        [_LOCK_NAMESPACE, log_id],
    )


@contextmanager
def chunk_lock(log_id):
    """Serialize deliveries without holding a database transaction across S3 calls."""
    if log_id is None:
        yield
        return
    params = [_LOCK_NAMESPACE, log_id]
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s, %s::oid::integer)", params)
        try:
            yield
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s, %s::oid::integer)", params)


def record(log_id, content_id, parts):
    """Append a patch transactionally, returning False if the log was consumed."""
    return _append(log_id, (content_id, parts))


def complete(log_id, summary):
    """Seal the log with the terminal summary while holding the chunk lock."""
    _append(log_id, summary)


def completed_summary(data):
    """Return the terminal summary, or None while the chunk can still write."""
    last = data.rstrip(b"\n").rpartition(b"\n")[2]
    return json.loads(last) if last.startswith(b"{") else None


def _append(log_id, value):
    entry = json.dumps(value).encode() + b"\n"
    with transaction.atomic(savepoint=False), connection.cursor() as cursor:
        _lock(cursor, log_id)
        cursor.execute(
            "SELECT lo_open(oid, %s) FROM pg_largeobject_metadata WHERE oid = %s::oid",
            [_INV_WRITE, log_id],
        )
        opened = cursor.fetchone()
        if opened is None:
            return False
        (descriptor,) = opened
        cursor.execute("SELECT lo_lseek64(%s, 0, %s)", [descriptor, SEEK_END])
        cursor.execute("SELECT lowrite(%s, %s)", [descriptor, entry])
        cursor.execute("SELECT lo_close(%s)", [descriptor])
    return True


def load(log_ids):
    """Read the logs for reported chunks, skipping missing logs."""
    if not log_ids:
        return {}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT oid, lo_get(oid) FROM pg_largeobject_metadata "
            "WHERE oid = ANY(%s::oid[])",
            [list(log_ids)],
        )
        return {log_id: bytes(data) for log_id, data in cursor.fetchall()}


def patches(logs):
    """Yield each saved content ID and the parts it changed."""
    for data in logs.values():
        for entry in data.splitlines():
            if entry.startswith(b"["):
                yield json.loads(entry)


def discard(logs):
    """Remove completed logs that still match the callback's snapshot."""
    for log_id, data in logs.items():
        with transaction.atomic(), connection.cursor() as cursor:
            _lock(cursor, log_id)
            # Another delivery may have added patches since the callback read it.
            cursor.execute(
                """
                SELECT CASE WHEN lo_get(oid) = %s THEN lo_unlink(oid) END
                FROM pg_largeobject_metadata WHERE oid = %s::oid
                """,
                [data, log_id],
            )
