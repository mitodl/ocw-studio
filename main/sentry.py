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
# value, where no SDK privacy setting reaches it: data_collection governs
# user, cookie, header, body and frame-local capture, and none of it touches
# exception text.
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
    locals carry it in frame vars, since data_collection's stack_frame_variables
    filters by variable name, not value (serialize_frame).  Walking the whole
    event covers those without enumerating them, and does not go stale when the
    SDK adds another.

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
    return scrub_pg_details(event)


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
        # sentry-sdk 3 collects user info, cookies, request bodies, SQL params
        # and task args by default.  This is the migration guide's block for
        # restoring send_default_pii=False, with cookies off because 2.x sent
        # none.  It sends no request bodies at all
        # (RequestExtractor.extract_into_event checks http_bodies), since 3.x
        # dropped the EventScrubber that used to filter password and token
        # fields out of them.  stack_frame_variables in denylist mode replaces
        # that scrubber for frame locals.  Its built-in terms cover 2.x's list
        # except the names below.
        data_collection={
            "user_info": False,
            "http_bodies": [],
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            "http_headers": {
                "request": {
                    "mode": "denylist",
                    "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
                },
            },
            "cookies": {"mode": "off"},
            "url_query_params": {
                "mode": "denylist",
                "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
            },
            "stack_frame_variables": {
                "mode": "denylist",
                "terms": [
                    "cookie",
                    "ip_address",
                    "remote_addr",
                    "x_forwarded_for",
                    "x_real_ip",
                ],
            },
        },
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
