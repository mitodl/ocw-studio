"""Tests for Sentry setup and event scrubbing."""

import json
import logging
from wsgiref.util import setup_testing_defaults

import pytest
import sentry_sdk
from sentry_sdk.integrations.django import DjangoRequestExtractor
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.wsgi import SentryWsgiMiddleware
from sentry_sdk.transport import Transport

from main.sentry import (
    before_send,
    init_sentry,
    scrub_pg_detail,
    scrub_pg_details,
    scrub_sensitive_keys,
)

# What sentry-sdk 2.x put in place of a filtered value.
FILTERED = "[Filtered]"

# A real MITXONLINE-6PK exception value, with the learner identifiers replaced.
PG_INTEGRITY_ERROR = (
    'null value in column "name" of relation "users_user" violates not-null '
    "constraint\n"
    "DETAIL:  Failing row contains (1863408, , 2026-08-07 18:38:14.503726+00, f, "
    "learner@example.invalid, learner@example.invalid, null, f, t, "
    "12d7dfc5-6f84-46db-9383-2d7079434173, 1863408, learner@example.invalid, f)."
)
PG_PRIMARY_MESSAGE = (
    'null value in column "name" of relation "users_user" violates not-null constraint'
)


class FakeTransport(Transport):
    """Collect outgoing events instead of sending them."""

    def __init__(self):
        super().__init__()
        self.events = []
        self.item_types = []

    def capture_envelope(self, envelope):
        self.item_types.extend(item.type for item in envelope.items)
        self.events.extend(
            item.payload.json for item in envelope.items if item.type == "event"
        )


@pytest.fixture
def sentry_transport():
    """Initialize the real SDK with before_send, and detach it afterwards."""
    transport = FakeTransport()
    sentry_sdk.init(
        dsn="https://k@o0.ingest.sentry.io/0",
        transport=transport,
        before_send=before_send,
        default_integrations=False,
        integrations=[
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)
        ],
    )
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


@pytest.fixture
def init_sentry_transport(mocker):
    """Run init_sentry with its own options, sending to a fake transport."""
    transport = FakeTransport()
    real_init = sentry_sdk.init
    mocker.patch.object(
        sentry_sdk,
        "init",
        side_effect=lambda **kwargs: real_init(transport=transport, **kwargs),
    )
    init_sentry(
        dsn="https://k@o0.ingest.sentry.io/0",
        environment="test",
        version="0",
        log_level="ERROR",
        heroku_app_name=None,
    )
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


def test_detail_line_is_truncated():
    """The row echo goes; the primary error that names the failure stays."""
    scrubbed = scrub_pg_detail(PG_INTEGRITY_ERROR)
    assert scrubbed.startswith(PG_PRIMARY_MESSAGE)
    assert "learner@example.invalid" not in scrubbed
    assert "12d7dfc5-6f84-46db-9383-2d7079434173" not in scrubbed


def test_escaped_detail_line_is_truncated():
    """repr() turns the newline into a literal backslash-n; that form goes too."""
    scrubbed = scrub_pg_detail(repr(Exception(PG_INTEGRITY_ERROR)))
    assert PG_PRIMARY_MESSAGE in scrubbed
    assert "learner@example.invalid" not in scrubbed


def test_message_without_detail_is_unchanged():
    """A message with no DETAIL line passes through untouched."""
    message = "connection to server failed"
    assert scrub_pg_detail(message) == message


def test_hint_and_context_after_detail_are_dropped():
    """HINT and CONTEXT follow DETAIL and can quote row data too."""
    text = "boom\nDETAIL:  row data\nHINT:  try again\nCONTEXT:  SQL statement"
    scrubbed = scrub_pg_detail(text)
    assert "row data" not in scrubbed
    assert "try again" not in scrubbed
    assert "SQL statement" not in scrubbed


def test_scrubs_exception_values_logentry_and_message():
    """Every place the SDK can put an error string is covered."""
    event = {
        "exception": {"values": [{"value": PG_INTEGRITY_ERROR}]},
        "logentry": {
            "message": PG_INTEGRITY_ERROR,
            "formatted": PG_INTEGRITY_ERROR,
        },
        "message": PG_INTEGRITY_ERROR,
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)


def test_before_send_scrubs_the_event():
    """The scrub is wired into the before_send hook, not just callable."""
    event = {"exception": {"values": [{"value": PG_INTEGRITY_ERROR}]}}
    assert "learner@example.invalid" not in repr(before_send(event, {}))


def test_scrubs_breadcrumb_messages():
    """LoggingIntegration records the log message as a breadcrumb."""
    event = {
        "breadcrumbs": {
            "values": [
                {
                    "type": "log",
                    "category": "django_scim.views",
                    "message": PG_INTEGRITY_ERROR,
                }
            ]
        }
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)


def test_scrubs_logentry_params():
    """logger.error("...: %s", exc) puts the repr'd exception in logentry.params."""
    event = {
        "logentry": {
            "message": "Unable to complete SCIM call: %s",
            "formatted": "Unable to complete SCIM call: " + PG_INTEGRITY_ERROR,
            "params": [repr(Exception(PG_INTEGRITY_ERROR))],
        }
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)


def test_scrubs_captured_frame_locals():
    """Frame locals are on, so their repr()s carry it."""
    event = {
        "exception": {
            "values": [
                {
                    "value": "boom",
                    "stacktrace": {
                        "frames": [
                            {
                                "function": "save",
                                "vars": {
                                    "exc": repr(Exception(PG_INTEGRITY_ERROR)),
                                    "retries": 3,
                                },
                            }
                        ]
                    },
                }
            ]
        }
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)
    frame = event["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert frame["vars"]["retries"] == 3


def test_walk_preserves_non_string_leaves():
    """The walk must not coerce timestamps, ints or None into strings."""
    event = {
        "timestamp": 1757345533.179,
        "level": "error",
        "extra": {"count": 42, "missing": None, "flag": True},
        "message": PG_INTEGRITY_ERROR,
    }
    scrub_pg_details(event)
    assert event["timestamp"] == 1757345533.179
    assert event["extra"] == {"count": 42, "missing": None, "flag": True}
    assert "learner@example.invalid" not in event["message"]


def test_real_sdk_scrubs_params_and_local_variables(sentry_transport):
    """Go through the real SDK, which repr()s params and locals before before_send."""

    def save():
        exc = Exception(PG_INTEGRITY_ERROR)
        raise exc

    try:
        save()
    except Exception as e:  # noqa: BLE001
        logging.getLogger("x").error("Unable to save: %s", e)  # noqa: TRY400
        sentry_sdk.capture_exception(e)
    sentry_sdk.flush()

    assert len(sentry_transport.events) == 2
    for event in sentry_transport.events:
        assert "learner@example.invalid" not in json.dumps(event)


def test_init_sentry_sends_logged_errors_as_events(init_sentry_transport):
    """logger.error becomes a Sentry event, and a warning does not."""
    log = logging.getLogger(__name__)
    log.warning("Site sync is slow")
    log.error("Unable to sync site %s", "some-course")
    sentry_sdk.flush()

    (event,) = init_sentry_transport.events
    assert event["level"] == "error"
    assert event["logentry"]["formatted"] == "Unable to sync site some-course"


def test_init_sentry_sends_no_sentry_logs(init_sentry_transport):
    """Log lines are not sent to Sentry Logs."""
    logging.getLogger(__name__).error("Unable to sync site")
    sentry_sdk.flush()

    assert "log" not in init_sentry_transport.item_types


def test_init_sentry_attaches_no_stack_to_log_messages(init_sentry_transport):
    """A logged message without an exception is grouped by its message."""
    logging.getLogger(__name__).error("Unable to sync site")
    sentry_sdk.flush()

    (event,) = init_sentry_transport.events
    assert "threads" not in event


def test_init_sentry_filters_frame_locals_like_sdk_2(init_sentry_transport):
    """Only locals named exactly like a 2.x denylist entry are filtered."""

    def sync():
        password = "hunter2"  # noqa: F841, S105
        s3_key = "courses/some-course/file.pdf"  # noqa: F841
        author = "someone"  # noqa: F841
        msg = "boom"
        raise ValueError(msg)

    try:
        sync()
    except ValueError:
        logging.getLogger(__name__).exception("Unable to sync site")
    sentry_sdk.flush()

    (event,) = init_sentry_transport.events
    frames = event["exception"]["values"][0]["stacktrace"]["frames"]
    index = next(i for i, frame in enumerate(frames) if frame["function"] == "sync")
    assert frames[index]["vars"] == {
        "password": FILTERED,
        "s3_key": "'courses/some-course/file.pdf'",
        "author": "'someone'",
        "msg": "'boom'",
    }
    frames_meta = event["_meta"]["exception"]["values"]["0"]["stacktrace"]["frames"]
    assert frames_meta[str(index)]["vars"] == {
        "password": {"": {"rem": [["!config", "s"]]}}
    }


def test_init_sentry_request_headers_and_query_like_sdk_2(init_sentry_transport):
    """Credentials and client IPs are filtered, proxy headers and the query stay."""

    def app(environ, start_response):
        msg = "boom"
        raise ValueError(msg)

    environ = {}
    setup_testing_defaults(environ)
    environ.update(
        {
            "PATH_INFO": "/api/websites/",
            "QUERY_STRING": "type=page&offset=10",
            "HTTP_HOST": "studio.example",
            "HTTP_AUTHORIZATION": "Bearer secret-token",
            "HTTP_COOKIE": "sessionid=abc; theme=dark",
            "HTTP_X_FORWARDED_FOR": "203.0.113.7",
            "HTTP_X_REAL_IP": "203.0.113.7",
            "HTTP_X_FORWARDED_PROTO": "https",
            "HTTP_X_FORWARDED_HOST": "studio.example",
            "HTTP_X_FORWARDED_PORT": "443",
            "HTTP_VIA": "1.1 ingress",
            "HTTP_X_HUB_SIGNATURE": "sha1=abc",
        }
    )
    with pytest.raises(ValueError, match="boom"):
        SentryWsgiMiddleware(app)(environ, lambda *_: None)
    sentry_sdk.flush()

    (event,) = init_sentry_transport.events
    request = event["request"]
    assert "cookies" not in request
    assert request["query_string"] == "type=page&offset=10"
    headers = request["headers"]
    for name in ("Authorization", "Cookie", "X-Forwarded-For", "X-Real-Ip"):
        assert headers[name] == FILTERED
    assert headers["X-Forwarded-Proto"] == "https"
    assert headers["X-Forwarded-Host"] == "studio.example"
    assert headers["X-Forwarded-Port"] == "443"
    assert headers["Via"] == "1.1 ingress"
    assert headers["X-Hub-Signature"] == "sha1=abc"


def test_init_sentry_sends_small_request_bodies_like_sdk_2(init_sentry_transport, rf):
    """Bodies up to 1,000 bytes are sent with denylisted fields filtered, cookies are not."""
    small = rf.post(
        "/api/websites/some-course/collaborators/",
        data={"email": "editor@example.invalid", "role": "editor", "password": "x"},
        content_type="application/json",
        HTTP_COOKIE="theme=dark; sessionid=abc",
    )
    large = rf.post(
        "/api/websites/some-course/content/",
        data={"markdown": "x" * 2000},
        content_type="application/json",
    )
    for request in (small, large):
        event = {"message": "boom"}
        DjangoRequestExtractor(request).extract_into_event(event)
        sentry_sdk.capture_event(event)
    sentry_sdk.flush()

    small_event, large_event = init_sentry_transport.events
    assert "cookies" not in small_event["request"]
    assert small_event["request"]["data"] == {
        "email": "editor@example.invalid",
        "role": "editor",
        "password": FILTERED,
    }
    assert "x" * 2000 not in json.dumps(large_event)


def test_init_sentry_filters_log_extras_like_sdk_2(init_sentry_transport):
    """Log extras are filtered by exact name in the event and its breadcrumbs."""
    log = logging.getLogger(__name__)
    log.error("Webhook rejected", extra={"token": "abc", "site_name": "some-course"})
    log.error("Second failure")
    sentry_sdk.flush()

    first, second = init_sentry_transport.events
    assert first["extra"]["token"] == FILTERED
    assert first["extra"]["site_name"] == "some-course"
    (crumb,) = [
        crumb
        for crumb in second["breadcrumbs"]["values"]
        if crumb.get("message") == "Webhook rejected"
    ]
    assert crumb["data"]["token"] == FILTERED
    assert crumb["data"]["site_name"] == "some-course"


def test_scrub_sensitive_keys_matches_exact_names_only():
    """Dashes and case are normalized, and a name that only contains a term stays."""
    event = {
        "request": {
            "headers": {"X-Api-Key": "k", "X-CSRFToken": "t", "X-Hub-Signature": "s"}
        },
        "extra": {"Token": "t", "api_token": "a", "s3_key": "courses/a.pdf"},
    }
    scrub_sensitive_keys(event)
    assert event["request"]["headers"] == {
        "X-Api-Key": FILTERED,
        "X-CSRFToken": FILTERED,
        "X-Hub-Signature": "s",
    }
    assert event["extra"] == {
        "Token": FILTERED,
        "api_token": "a",
        "s3_key": "courses/a.pdf",
    }
    assert event["_meta"]["extra"] == {"Token": {"": {"rem": [["!config", "s"]]}}}


def test_scrub_sensitive_keys_only_checks_the_top_level():
    """Like 2.x, nested dicts are left alone, but dicts inside body lists are checked."""
    event = {
        "request": {
            "data": [{"password": "p", "nested": {"password": "q"}}, [{"token": "t"}]]
        },
        "extra": {"payload": {"password": "p"}},
    }
    scrub_sensitive_keys(event)
    assert event["request"]["data"] == [
        {"password": FILTERED, "nested": {"password": "q"}},
        [{"token": FILTERED}],
    ]
    assert event["extra"] == {"payload": {"password": "p"}}


def test_scrub_sensitive_keys_drops_user_ip_and_scrubs_thread_frames():
    """The user IP goes, and locals in thread stacks are filtered like exception ones."""
    event = {
        "user": {"id": "1", "ip_address": "203.0.113.7"},
        "threads": {
            "values": [
                {"stacktrace": {"frames": [{"vars": {"secret": "s", "site": "a"}}]}}
            ]
        },
    }
    scrub_sensitive_keys(event)
    assert event["user"] == {"id": "1"}
    assert event["threads"]["values"][0]["stacktrace"]["frames"][0]["vars"] == {
        "secret": FILTERED,
        "site": "a",
    }
