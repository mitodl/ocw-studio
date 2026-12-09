"""
As described in
http://celery.readthedocs.org/en/latest/django/first-steps-with-django.html
"""

import logging
import os
import time

from celery import Celery
from celery.signals import before_task_publish, setup_logging, task_postrun
from mitol.observability.celery import setup_celery_logging

from main.constants import DEFAULT_PRIORITY, PRIORITY_STEPS

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "main.settings")

log = logging.getLogger(__name__)

app = Celery("ocw_studio")

# Using a string here means the worker will not have to
# pickle the object when using Windows.
app.conf.task_default_queue = "default"
app.conf.task_default_priority = DEFAULT_PRIORITY
app.conf.broker_transport_options = {
    "priority_steps": list(range(PRIORITY_STEPS)),
    "sep": ":",
    "queue_order_strategy": "priority",
}
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

app.conf.task_routes = {
    "content_sync.tasks.sync_website_content": {"queue": "publish"},
    "content_sync.tasks.create_website_backend": {"queue": "publish"},
    "content_sync.tasks.publish_website_backend_draft": {"queue": "publish"},
    "content_sync.tasks.publish_website_backend_live": {"queue": "publish"},
    "content_sync.tasks.check_incomplete_publish_build_statuses": {"queue": "publish"},
    "content_sync.tasks.upsert_website_publishing_pipeline": {"queue": "publish"},
    "content_sync.tasks.sync_unsynced_websites": {"queue": "batch"},
    "content_sync.tasks.upsert_pipelines": {"queue": "batch"},
    "content_sync.tasks.trigger_mass_build": {"queue": "batch"},
    "content_sync.tasks.publish_website_batch": {"queue": "batch"},
    "content_sync.tasks.publish_websites": {"queue": "batch"},
    "external_resources.tasks.check_external_resources": {"queue": "batch"},
    "videos.tasks.remove_youtube_course_tags": {"queue": "batch"},
    "external_resources.tasks.submit_url_to_wayback_task": {"queue": "batch"},
    "external_resources.tasks.update_wayback_jobs_status_batch": {"queue": "batch"},
    "websites.tasks.rename_uuid_files": {"queue": "batch"},
    "websites.tasks.rename_uuid_files_chunk": {"queue": "batch"},
    "websites.tasks.finish_uuid_rename": {"queue": "batch"},
    "websites.tasks.sync_renamed_websites": {"queue": "batch"},
}


# Keep the worker and beat on the structlog setup from ObservabilityConfig.
# With no receiver for this signal, Celery puts a plain-text handler on the
# root logger, so our task logs aren't JSON, and strips the handler from the
# `celery` logger, which mitol's config doesn't let propagate. That silently
# drops task succeeded/failed lines, beat's "Sending due task" lines and
# print() output. With the receiver the worker's `-l` flag is ignored: LOG_LEVEL
# sets the level, and settings.py defaults it to OCW_STUDIO_LOG_LEVEL.
setup_logging.connect(setup_celery_logging)


@before_task_publish.connect
def timestamp_task_send(
    headers=None,
    **kwargs,  # noqa: ARG001
):  # pylint: disable=unused-argument
    """Before a task is sent, timestamp the task with the current time"""
    headers.setdefault("task_sent_timestamp", time.time())


@task_postrun.connect
def log_task_deltatime(
    task=None,
    state=None,
    **kwargs,  # noqa: ARG001
):  # pylint: disable=unused-argument
    """If the task provided a timestamp for which it was sent, log timing information"""
    # Note: you'd think headers would come in on `task.request.headers` but you'd be wrong  # noqa: E501
    try:
        task_sent_timestamp = getattr(task.request, "task_sent_timestamp", None)
        task_id = task.request.id
        task_name = task.request.task

        if task_sent_timestamp:
            task_postrun_timestamp = time.time()
            task_deltatime = task_postrun_timestamp - task_sent_timestamp
            # ignore deltas below zero in case of clock drift
            task_deltatime = max(task_deltatime, 0)

            log.info(
                "task_event=log_task_deltatime "
                "task_name=%s task_id=%s task_state=%s "
                "task_sent_timestamp=%s task_postrun_timstamp=%s "
                "task_deltatime=%s",
                task_name,
                task_id,
                state,
                task_sent_timestamp,
                task_postrun_timestamp,
                task_deltatime,
            )
        else:
            log.error(
                "Task had no task_sent_timestamp: name=%s id=%s ", task_name, task_id
            )
    except:  # pylint: disable=bare-except  # noqa: E722
        log.exception("Unexpected error trying to log task deltatime")
