"""Sentry setup and configuration"""

import logging
import re

import sentry_sdk
from celery.exceptions import WorkerLostError
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.unraisablehook import UnraisablehookIntegration

# these errors occur when a shutdown is happening (usually caused by a SIGTERM)
SHUTDOWN_ERRORS = (WorkerLostError, SystemExit)


# Postgres appends a DETAIL line to constraint violations that echoes the whole
# offending row -- on a users table that is the learner's name, email and
# external UUID.  psycopg puts it in str(exc), so it ships inside the exception
# value, where no SDK privacy setting reaches it: data_collection and
# scrub_sensitive_keys decide what is sent by field and key name, and neither
# touches exception text.
#
# The newline is matched both raw and as a literal backslash-n: the SDK repr()s
# frame locals and non-string logging params during serialization, so there the
# DETAIL line arrives as "...constraint\\nDETAIL: ..." inside a repr string.
PG_DETAIL_RE = re.compile(r"(\n|\\n)DETAIL:.*", re.DOTALL)


def scrub_pg_detail(text):
    """Truncate a Postgres error string at its DETAIL line.

    Keeps the primary message, which is what identifies the failure, and drops
    the row echo plus any HINT/CONTEXT Postgres appends after it.
    """
    return PG_DETAIL_RE.sub(
        lambda match: match.group(1) + "DETAIL:  [scrubbed]", text, count=1
    )


def scrub_pg_details(event):
    """Truncate Postgres DETAIL lines everywhere in a Sentry event.

    The row echo reaches Sentry through more fields than the exception value:
    LoggingIntegration puts the log message in a breadcrumb
    (BreadcrumbHandler._breadcrumb_from_record), logger.error("...: %s", exc)
    puts it in logentry.params (EventHandler._emit), and captured stack-frame
    locals carry it in frame vars (serialize_frame), which scrub_sensitive_keys
    filters by name, not value.  Walking the whole event covers those without
    enumerating them, and does not go stale when the SDK adds another.

    Safe to walk naively because Client._prepare_event serializes the event
    before calling before_send, so every leaf here is already a JSON
    primitive -- no live exception objects to coerce.
    """
    return _scrub_node(event)


def _scrub_node(node):
    """Recurse through the serialized event, rewriting strings in place."""
    if isinstance(node, str):
        return scrub_pg_detail(node)
    if isinstance(node, dict):
        for key, value in node.items():
            node[key] = _scrub_node(value)
        return node
    if isinstance(node, list):
        node[:] = [_scrub_node(item) for item in node]
        return node
    return node


# sentry-sdk 2.x ran an EventScrubber on every event, and 3.x removed it.  These
# are its default lists, DEFAULT_DENYLIST plus DEFAULT_PII_DENYLIST because
# send_default_pii was off, copied as they were in 2.77.0.
SENSITIVE_KEYS = frozenset(
    (
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "auth",
        "credentials",
        "mysql_pwd",
        "privatekey",
        "private_key",
        "token",
        "session",
        "csrftoken",
        "sessionid",
        "x_csrftoken",
        "set_cookie",
        "cookie",
        "authorization",
        "proxy-authorization",
        "x_api_key",
        "aiohttp_session",
        "connect.sid",
        "csrf_token",
        "csrf",
        "_csrf",
        "_csrf_token",
        "PHPSESSID",
        "_session",
        "symfony",
        "user_session",
        "_xsrf",
        "XSRF-TOKEN",
        "x_forwarded_for",
        "x_real_ip",
        "ip_address",
        "remote_addr",
    )
)
SENSITIVE_SUBSTITUTE = "[Filtered]"


def scrub_sensitive_keys(event):
    """Filter values by key name the way sentry-sdk 2.x's EventScrubber did.

    A value is filtered when its key, lowercased with dashes as underscores, is
    in SENSITIVE_KEYS.  Like 2.x, only the top level of each place is checked:
    request headers, cookies and body, extra, user, breadcrumb data and the
    locals of each stack frame.  Each filtered value gets the same _meta remark
    2.x added, which Sentry shows as removed by SDK configuration.
    """
    _scrub_dict(event, ("request", "headers"))
    _scrub_dict(event, ("request", "cookies"))
    _scrub_dicts_in(event, ("request", "data"))
    _scrub_dict(event, ("extra",))
    user = event.get("user")
    if isinstance(user, dict):
        user.pop("ip_address", None)
    _scrub_dict(event, ("user",))
    crumbs = _at(event, ("breadcrumbs", "values"))
    for index in range(len(crumbs) if isinstance(crumbs, list) else 0):
        _scrub_dict(event, ("breadcrumbs", "values", index, "data"))
    for path in _stacktrace_paths(event):
        frames = _at(event, (*path, "frames"))
        for index in range(len(frames) if isinstance(frames, list) else 0):
            _scrub_dict(event, (*path, "frames", index, "vars"))
    return event


def _stacktrace_paths(event):
    """Yield the path to each stack trace, as 2.x's iter_event_stacktraces did."""
    if "stacktrace" in event:
        yield ("stacktrace",)
    for field in ("threads", "exception"):
        values = _at(event, (field, "values"))
        for index, value in enumerate(values if isinstance(values, list) else ()):
            if isinstance(value, dict) and "stacktrace" in value:
                yield (field, "values", index, "stacktrace")


def _at(node, path):
    """Return the value at path in the event, or None."""
    for key in path:
        if isinstance(node, dict):
            node = node.get(key)
        elif isinstance(node, list) and isinstance(key, int) and key < len(node):
            node = node[key]
        else:
            return None
    return node


def _scrub_dict(event, path):
    """Filter the denylisted keys of the dict at path, noting each in _meta."""
    node = _at(event, path)
    if not isinstance(node, dict):
        return
    for key in node:
        if isinstance(key, str) and key.lower().replace("-", "_") in SENSITIVE_KEYS:
            node[key] = SENSITIVE_SUBSTITUTE
            meta = event.setdefault("_meta", {})
            for part in (*path, key):
                meta = meta.setdefault(str(part), {})
            meta[""] = {"rem": [["!config", "s"]]}


def _scrub_dicts_in(event, path):
    """Filter a dict, or each dict inside nested lists, like 2.x did for bodies."""
    node = _at(event, path)
    if isinstance(node, dict):
        _scrub_dict(event, path)
    elif isinstance(node, list):
        for index in range(len(node)):
            _scrub_dicts_in(event, (*path, index))


def before_send(event, hint):
    """
    Filter or transform events before they're sent to Sentry

    Args:
        event (dict): event object
        hint (dict): event hints, see https://docs.sentry.io/platforms/python/#hints

    Returns:
        dict or None: returns the modified event or None to filter out the event
    """
    if "exc_info" in hint:
        _, exc_value, _ = hint["exc_info"]
        if isinstance(exc_value, SHUTDOWN_ERRORS):
            # so we don't want to report expected shutdown errors to sentry
            return None
    return scrub_pg_details(scrub_sensitive_keys(event))


def init_sentry(*, dsn, environment, version, log_level, heroku_app_name):
    """
    Initializes sentry

    Args:
        dsn (str): the sentry DSN key
        environment (str): the application environment
        version (str): the version of the application
        log_level (str): the sentry log level
        heroku_app_name (str or None): the name of the heroku review app
    """  # noqa: D401
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=version,
        before_send=before_send,
        # sentry-sdk 3 replaced send_default_pii with data_collection, whose
        # defaults collect more.  These collect what 2.x did with it off: no
        # user, cookies, SQL params, task args or AI and GraphQL payloads.
        # Request bodies and frame locals are collected whole and filtered by
        # key name in before_send (scrub_sensitive_keys), as 2.x did.  Headers
        # and query strings keep 3.x's built-in filter, which no option turns
        # off: it hides values whose names contain words like "key", "token" or
        # "session", where 2.x hid only exact names.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_bodies": ["incoming_request"],
            "stack_frame_variables": True,
            "database_query_data": False,
            "queues": False,
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
        },
        # Request bodies up to this size are sent (request_body_within_bounds).
        # Left unset it defaults to "medium", i.e. 10,000-byte bodies -- website
        # content edits, collaborator email addresses, and the Concourse and
        # GitHub webhook payloads.  Set explicitly so the choice is findable
        # here rather than in a dependency's defaults.
        max_request_body_size="small",
        # 3.x defaults to True, which adds the current stack to logged messages
        # and regroups them in Sentry by stack instead of by message.
        attach_stacktrace=False,
        # 3.x turns this on by default.  2.x did not report unraisable
        # exceptions (from __del__ or garbage collection).
        disabled_integrations=[UnraisablehookIntegration()],
        integrations=[
            DjangoIntegration(),
            CeleryIntegration(),
            # In 3.x, level is the Sentry Logs level and event_level defaults
            # to None.  This keeps 2.x's split: events at ERROR, breadcrumbs at
            # log_level, and no Sentry Logs.
            LoggingIntegration(
                level=None,
                event_level=logging.ERROR,
                breadcrumb_level=log_level,
            ),
        ],
    )

    scope = sentry_sdk.get_global_scope()
    if heroku_app_name:
        scope.set_tag("review_app_name", heroku_app_name)
