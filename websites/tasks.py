"""Celery tasks for the websites app."""

import logging
import time
from collections import defaultdict

import celery
from django.conf import settings
from github.GithubException import RateLimitExceededException

from content_sync import api
from content_sync.backends.github import GithubBackend
from content_sync.tasks import sync_website_content
from main.celery import app
from websites.management.commands import _uuid_rename_patch_log as patch_log
from websites.management.commands import remove_uuid_from_filenames as uuid_renames
from websites.models import Website, WebsiteContent

log = logging.getLogger(__name__)

# Redis redelivers a task that is not acknowledged within its 1-hour
# visibility timeout, even one only waiting on a countdown. Waits stay well
# inside it.
SYNC_WAIT_CAP_SECONDS = 1800
SYNC_LOCK_RETRY_SECONDS = 60
# GitHub can report a low count after its reset time. Waiting at least this
# long keeps the task from requeueing itself every second.
SYNC_MIN_WAIT_SECONDS = 60
CHUNK_RETRY_SECONDS = 60
CHUNK_MAX_RETRIES = 3


def _git_rate_limit_wait(website):
    """
    Return the seconds to wait before syncing *website*, or 0 to go now.

    Mirrors api.throttle_git_backend_calls, which sleeps instead. A sleep
    that long inside a task could outlast the visibility timeout.
    """
    if not settings.GITHUB_RATE_LIMIT_CHECK:
        return 0
    backend = api.get_sync_backend(website)
    if not isinstance(backend, GithubBackend):
        return 0
    remaining, _ = backend.api.git.rate_limiting
    if remaining > settings.GITHUB_RATE_LIMIT_CUTOFF:
        return 0
    reset_in = int(backend.api.git.rate_limiting_resettime - time.time())
    return max(SYNC_MIN_WAIT_SECONDS, reset_in)


def _requeue(website_selections, seconds, *, commit_user_id):
    """Run the sync again for the same websites after *seconds*, capped."""
    sync_renamed_websites.apply_async(
        (website_selections,),
        kwargs={"commit_user_id": commit_user_id},
        countdown=min(seconds, SYNC_WAIT_CAP_SECONDS),
    )


@app.task(acks_late=True, reject_on_worker_lost=True)
def sync_renamed_websites(website_selections, *, commit_user_id=None):
    """
    Sync the first of *website_selections* to the backend, then queue the rest.

    Each selection is a website name and the IDs of its changed content.

    One website per run keeps each run short, so a killed run is requeued
    and resumes with the websites still left. Only these websites are
    synced, and publish status is not reset, which is why this does not
    reuse sync_unsynced_websites. Never raises: a failing site is logged and
    the rest continue.
    """
    if not website_selections or commit_user_id is None:
        return
    (name, content_ids), *rest = website_selections
    website = Website.objects.filter(name=name).first()
    if website is not None and content_ids:
        try:
            wait = _git_rate_limit_wait(website)
            if wait:
                log.info("GitHub rate limit is low, will sync %s later", name)
                _requeue(website_selections, wait, commit_user_id=commit_user_id)
                return
            # Called directly, not queued, so it runs here and still takes
            # sync_website_content's per-site lock.
            sync_website_content(
                name, commit_user_id=commit_user_id, content_ids=content_ids
            )
        except BlockingIOError:
            log.info("A sync of %s is already running, will retry", name)
            _requeue(
                website_selections,
                SYNC_LOCK_RETRY_SECONDS,
                commit_user_id=commit_user_id,
            )
            return
        except RateLimitExceededException:
            log.warning("GitHub rate limit hit while syncing %s, will retry", name)
            _requeue(
                website_selections, SYNC_WAIT_CAP_SECONDS, commit_user_id=commit_user_id
            )
            return
        except Exception:
            log.exception("Failed to sync %s after the UUID rename", name)
    if rest:
        sync_renamed_websites.delay(rest, commit_user_id=commit_user_id)


@app.task(acks_late=True, reject_on_worker_lost=True)
def rename_uuid_files(website_ids, chunk_size, *, skip_sync, commit_user_id=None):
    """
    Queue UUID renames for *website_ids*, or all sites if None.

    Worker loss between log allocation and dispatch can orphan empty scratch logs.
    """
    chunks, skipped = uuid_renames.plan_job(website_ids, chunk_size)
    finish = {
        "skipped": skipped,
        "chunk_count": len(chunks),
        "skip_sync": skip_sync,
        "commit_user_id": commit_user_id,
    }
    if not chunks:
        return finish_uuid_rename.delay([], **finish).id
    if commit_user_id is not None and not skip_sync and settings.CONTENT_SYNC_BACKEND:
        patch_log_ids = patch_log.create(len(chunks))
        log.info("Allocated UUID rename scratch log OIDs %s", patch_log_ids)
    else:
        patch_log_ids = [None] * len(chunks)
    header = [
        rename_uuid_files_chunk.si(index, *chunk, patch_log_id=log_id)
        for index, (chunk, log_id) in enumerate(zip(chunks, patch_log_ids, strict=True))
    ]
    callback = finish_uuid_rename.s(**finish)
    return celery.chord(header)(callback).id


@app.task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=CHUNK_MAX_RETRIES,
)
def rename_uuid_files_chunk(  # noqa: PLR0913
    self,
    chunk_id,
    assignments,
    content_pks,
    website_ids,
    *,
    previous_summary=None,
    patch_log_id=None,
):
    """
    Rename and patch one chunk. Never fails, see run_chunk.

    A chunk that may have left a reference unpatched is retried, waiting
    longer each time (1, 2, then 4 minutes) so a short database outage can
    pass. Rows it already renamed are not copied again, and their patches
    run again. A retry does not count toward the chord, so the callback
    still waits.
    """
    summary = uuid_renames.run_chunk(
        chunk_id,
        assignments,
        content_pks,
        website_ids,
        previous_summary=previous_summary,
        patch_log_id=patch_log_id,
    )
    if summary["incomplete"] and self.request.retries < self.max_retries:
        raise self.retry(
            kwargs={"previous_summary": summary, "patch_log_id": patch_log_id},
            countdown=CHUNK_RETRY_SECONDS * 2**self.request.retries,
        )
    return summary


@app.task(acks_late=True, reject_on_worker_lost=True)
def finish_uuid_rename(
    summaries, *, skipped, chunk_count, skip_sync, commit_user_id=None
):
    """Log the job's final summary, then start syncing the renamed websites."""
    logs = patch_log.load(
        {
            summary["patch_log_id"]
            for summary in summaries
            if summary.get("patch_log_id")
        }
    )
    websites, _, content_ids = uuid_renames.finish_job(
        summaries,
        skipped,
        chunk_count,
        recorded_patches=patch_log.patches(logs),
    )
    if (
        websites
        and content_ids
        and commit_user_id is not None
        and not skip_sync
        and settings.CONTENT_SYNC_BACKEND
    ):
        content_ids_by_site = defaultdict(list)
        rows = (
            WebsiteContent.objects.filter(
                website__name__in=websites, pk__in=content_ids
            )
            .order_by("pk")
            .values_list("website__name", "pk")
        )
        for name, pk in rows.iterator():
            content_ids_by_site[name].append(pk)
        sync_renamed_websites.delay(
            [(name, content_ids_by_site[name]) for name in websites],
            commit_user_id=commit_user_id,
        )
    # A delivery that lost a file update can report before the winner is done.
    unfinished_logs = {
        summary.get("patch_log_id")
        for summary in summaries
        if summary.get("errors") != 0 or summary.get("incomplete")
    }
    patch_log.discard(
        {log_id: data for log_id, data in logs.items() if log_id not in unfinished_logs}
    )
    return websites
