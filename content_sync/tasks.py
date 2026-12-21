"""Content sync tasks"""

import logging
import os
from datetime import timedelta
from urllib.parse import urlparse

import botocore
import celery
from django.conf import settings
from django.db.models import F, Q
from django.utils.module_loading import import_string
from github.GithubException import RateLimitExceededException
from mitol.common.utils import chunks, now_in_utc
from requests import HTTPError, RequestException

from content_sync import api
from content_sync.apis import github
from content_sync.constants import VERSION_DRAFT, VERSION_LIVE, WEBSITE_LISTING_DIRPATH
from content_sync.decorators import single_task
from content_sync.models import ContentSyncState
from content_sync.utils import get_extra_course_themes, get_publishable_sites
from main.celery import app
from main.s3_utils import get_boto3_resource
from users.models import User
from websites.api import (
    get_website_in_root_website_metadata,
    reset_publishing_fields,
    update_website_status,
)
from websites.constants import (
    CONTENT_TYPE_WEBSITE,
    PUBLISH_STATUS_ABORTED,
    PUBLISH_STATUS_ERRORED,
    PUBLISH_STATUS_NOT_STARTED,
    PUBLISH_STATUSES_FINAL,
)
from websites.models import Website, WebsiteContent

log = logging.getLogger(__name__)


@app.task(acks_late=True)
def sync_content(content_sync_id: str):
    """Sync a piece of content"""
    try:
        sync_state = ContentSyncState.objects.get(id=content_sync_id)
    except ContentSyncState.DoesNotExist:
        log.debug(
            "Attempted to sync ContentSyncState that doesn't exist: id=%s",
            content_sync_id,
        )
    else:
        api.sync_content(sync_state)


@app.task(acks_late=True)
def sync_unsynced_websites(
    *,
    create_backends: bool = False,
    delete: bool | None = False,
    commit_user_id: int | None = None,
    content_ids: list[int] | None = None,
):
    """
    Sync all websites with unsynced content if they have existing repos.
    This should be rarely called, and only in a management command.
    """
    commit_kwargs = {}
    if commit_user_id is not None:
        commit_kwargs["commit_user"] = User.objects.get(
            pk=commit_user_id, is_active=True
        )
    if not settings.CONTENT_SYNC_BACKEND:
        return
    unsynced_states = ContentSyncState.objects.exclude(
        Q(current_checksum=F("synced_checksum"), content__deleted__isnull=True)
        & Q(synced_checksum__isnull=False)
    )
    if content_ids is not None:
        unsynced_states = unsynced_states.filter(content_id__in=content_ids)
    for website_name in (
        unsynced_states.exclude(
            Q(content__website__name__isnull=True) | Q(content__website__name="")
        )
        .values_list("content__website__name", flat=True)
        .distinct()
    ):
        log.debug("Syncing website %s to backend", website_name)
        try:
            reset_publishing_fields(website_name)
            backend = api.get_sync_backend(Website.objects.get(name=website_name))
            api.throttle_git_backend_calls(backend)
            if create_backends or backend.backend_exists():
                backend.create_website_in_backend()
                sync_kwargs = dict(commit_kwargs)
                if content_ids is not None:
                    sync_kwargs["query_set"] = WebsiteContent.all_objects.filter(
                        website__name=website_name, pk__in=content_ids
                    )
                backend.sync_all_content_to_backend(**sync_kwargs)
                if delete:
                    backend.delete_orphaned_content_in_backend(**commit_kwargs)
        except RateLimitExceededException:
            # Too late, can't even check rate limit reset time now so bail
            raise
        except:  # pylint:disable=bare-except  # noqa: E722
            log.exception("Error syncing website %s", website_name)


@app.task(acks_late=True)
def create_website_backend(website_name: str):
    """Create a backend for a website"""
    try:
        website = Website.objects.get(name=website_name)
    except Website.DoesNotExist:
        log.debug(
            "Attempted to create backend for Website that doesn't exist: name=%s",
            website_name,
        )
    else:
        backend = api.get_sync_backend(website)
        backend.create_website_in_backend()


@app.task(acks_late=True)
def upsert_website_publishing_pipeline(website_name: str):
    """Create/update a pipeline for previewing & publishing a website"""
    try:
        website = Website.objects.get(name=website_name)
    except Website.DoesNotExist:
        log.debug(
            "Attempted to create pipeline for Website that doesn't exist: name=%s",
            website_name,
        )
    else:
        pipeline = api.get_site_pipeline(website)
        pipeline.upsert_pipeline()


@app.task(acks_late=True)
def upsert_website_pipeline_batch(
    website_names: list[str],
    create_backend=False,  # noqa: FBT002
    unpause=False,  # noqa: FBT002
    hugo_args="",
    *,
    commit_user_id: int | None = None,
):
    """Create/update publishing pipelines for multiple websites"""
    sync_kwargs = {}
    if create_backend and commit_user_id is not None:
        try:
            sync_kwargs["commit_user"] = User.objects.get(
                pk=commit_user_id, is_active=True
            )
        except User.DoesNotExist as exc:
            msg = (
                f"Cannot upsert website pipelines: commit user {commit_user_id} "
                "does not exist or is inactive."
            )
            raise User.DoesNotExist(msg) from exc
    api_instance = None
    for website_name in website_names:
        website = Website.objects.get(name=website_name)
        if create_backend:
            backend = api.get_sync_backend(website)
            api.throttle_git_backend_calls(backend)
            backend.create_website_in_backend()
            backend.sync_all_content_to_backend(**sync_kwargs)
        pipeline = api.get_site_pipeline(website, hugo_args=hugo_args, api=api_instance)
        # Keep using the same api instance to minimize multiple authentication calls
        api_instance = api_instance or pipeline.api
        pipeline.upsert_pipeline()
        unpause_versions = []
        if unpause:
            # Unpublished sites keep their live pipelines paused
            unpause_versions = (
                [VERSION_DRAFT]
                if website.unpublish_status
                else [VERSION_LIVE, VERSION_DRAFT]
            )
        for version in unpause_versions:
            pipeline.unpause_pipeline(version)

        is_default_theme_site = (
            website.starter
            and website.starter.slug == settings.OCW_DEFAULT_COURSE_THEME
        )
        if is_default_theme_site and settings.OCW_EXTRA_COURSE_THEMES:
            for theme_slug in settings.OCW_EXTRA_COURSE_THEMES:
                theme_pipeline = api.get_site_pipeline(
                    website,
                    hugo_args=hugo_args,
                    api=api_instance,
                    theme_slug=theme_slug,
                    prefix=theme_slug,
                )
                theme_pipeline.upsert_pipeline()
                for version in unpause_versions:
                    theme_pipeline_name = f"{version}-{theme_slug}"
                    theme_pipeline.unpause_pipeline(theme_pipeline_name)
    return True


@app.task(bind=True)
def upsert_pipelines(  # pylint: disable=too-many-arguments  # noqa: PLR0913, PLR0917
    self,
    website_names: list[str],
    chunk_size=500,
    create_backend=False,  # noqa: FBT002
    unpause=False,  # noqa: FBT002
    hugo_args="",
    *,
    commit_user_id: int | None = None,
):
    """Chunk and group batches of pipeline upserts for a specified list of websites"""
    tasks = []
    for website_subset in chunks(
        sorted(website_names),
        chunk_size=chunk_size,
    ):
        tasks.append(  # noqa: PERF401
            upsert_website_pipeline_batch.s(
                website_subset,
                create_backend=create_backend,
                unpause=unpause,
                hugo_args=hugo_args,
                commit_user_id=commit_user_id,
            )
        )
    return self.replace(celery.group(tasks))


@app.task(acks_late=True)
def upsert_theme_assets_pipeline(
    unpause=False,  # noqa: FBT002
    themes_branch=None,
) -> bool:
    """Upsert the theme assets pipeline"""
    pipeline = api.get_theme_assets_pipeline(
        themes_branch=themes_branch,
    )
    pipeline.upsert_pipeline()
    if unpause:
        pipeline.unpause()
    return True


@app.task(acks_late=True)
def upsert_test_pipeline(
    unpause=False,  # noqa: FBT002
    themes_branch=None,
    projects_branch=None,
) -> bool:
    """Upsert the end to end testing pipeline"""
    pipeline = api.get_test_pipeline(
        themes_branch=themes_branch, projects_branch=projects_branch
    )
    pipeline.upsert_pipeline()
    if unpause:
        pipeline.unpause()
    return True


@app.task(acks_late=True)
def trigger_mass_build(version: str, *, sync_with_delete: bool = False) -> bool:
    """Trigger the mass build pipeline for the specified version"""
    if settings.CONTENT_SYNC_PIPELINE_BACKEND:
        pipeline = api.get_mass_build_sites_pipeline(
            version, sync_with_delete=sync_with_delete
        )
        if sync_with_delete:
            # The destructive variant is a separate pipeline instance that does
            # not exist until upserted; delete it manually once the run is done
            pipeline.upsert_pipeline()
        pipeline.unpause()
        pipeline.trigger()
    return True


@app.task(acks_late=True)
def trigger_unpublished_removal(website_name: str) -> bool:
    """Trigger the unpublished site removal pipeline and pause the specified site's live pipelines"""  # noqa: E501
    website = Website.objects.get(name=website_name)
    if settings.CONTENT_SYNC_PIPELINE_BACKEND:
        api.pause_live_site_pipelines(website)
        removal_pipeline = api.get_unpublished_removal_pipeline()
        removal_pipeline.unpause()
        removal_pipeline.trigger()
        # A live build of the site in any theme may still be running and upload it
        # again after this removal. Extra theme builds send no webhook when they end.
        rerun_unpublished_removal.delay(website.name)
    # Last, so that a failure while updating the root website cannot keep the site up
    remove_website_in_root_website(website)
    return True


def rerun_unpublished_removal_countdown(retries: int) -> int:
    """
    Seconds to wait before the next try of rerun_unpublished_removal: 1, 2, 4, 8, 16,
    then 32 minutes, about 3 hours over its 10 retries
    """
    return min(60 * 2**retries, 32 * 60)


@app.task(bind=True, acks_late=True, max_retries=10)
def rerun_unpublished_removal(self, website_name: str):
    """
    Run the unpublished site removal again for a site that a live build uploaded
    after it was unpublished. Pausing a pipeline does not stop a build that is
    already running, and a running mass build keeps the sites it started with.
    """
    website = Website.objects.get(name=website_name)
    if website.unpublish_status is None:
        return
    removal_pipeline = api.get_unpublished_removal_pipeline()
    # Extra theme builds of the site send no webhooks, so wait for them here.
    # The removal job is serial. A run that is still pending or running would mark
    # the site removed when it ends, and a run queued behind it would then skip it.
    try:
        busy = (
            api.live_site_builds_running(website)
            or removal_pipeline.has_unfinished_build()
        )
        if not busy and Website.objects.filter(
            name=website_name, unpublish_status__isnull=False
        ).update(
            unpublish_status=PUBLISH_STATUS_NOT_STARTED,
            unpublish_status_updated_on=now_in_utc(),
        ):
            removal_pipeline.unpause()
            removal_pipeline.trigger()
    except RequestException as exc:
        # Concourse could not say whether a build is still uploading the site,
        # or could not start the removal, with or without a response
        raise self.retry(
            exc=exc, countdown=rerun_unpublished_removal_countdown(self.request.retries)
        ) from exc
    if busy:
        raise self.retry(
            countdown=rerun_unpublished_removal_countdown(self.request.retries)
        )


@app.task(acks_late=True)
def upsert_s3_bucket_sync_pipeline(
    unpause=False,  # noqa: FBT002
) -> bool:
    """Upsert the S3 bucket sync pipeline"""
    pipeline = api.get_s3_bucket_sync_pipeline()
    pipeline.upsert_pipeline()
    if unpause:
        pipeline.unpause()
    return True


@app.task(acks_late=True, autoretry_for=(BlockingIOError,), retry_backoff=True)
@single_task(10)
def sync_website_content(
    website_name: str,
    *,
    commit_user_id: int | None = None,
    content_ids: list[int] | None = None,
):
    """Commit any unsynced files to the backend for a website"""
    if content_ids == []:
        return

    try:
        website = Website.objects.get(name=website_name)
    except Website.DoesNotExist:
        log.debug(
            "Attempted to update backend for Website that doesn't exist: name=%s",
            website_name,
        )
    else:
        sync_kwargs = {}
        if commit_user_id is not None:
            sync_kwargs["commit_user"] = User.objects.get(
                pk=commit_user_id, is_active=True
            )
        if content_ids is not None:
            sync_kwargs["query_set"] = WebsiteContent.all_objects.filter(
                website=website, pk__in=content_ids
            )
        backend = api.get_sync_backend(website)
        backend.sync_all_content_to_backend(**sync_kwargs)


@app.task(acks_late=True)
def update_mass_build_pipelines_on_publish(
    version: str, website_pk: int, *, both_versions: bool = False
):
    """
    Update the mass-build-sites pipeline definitions upon publishing of a new website,
    but only do so if the site has never been built before or has been unpublished.
    This includes the mass builds of any extra themes the site is also built with.

    Args:
        version(str): The version (draft / live) to update
        website_pk(int): The primary key of the website being published to check build
                         date against
        both_versions(bool): Update the live and draft mass builds whatever the build
                             dates, for a site that was just unpublished or republished
    """
    if settings.CONTENT_SYNC_PIPELINE_BACKEND:
        build_date_field = (
            "live_build_date" if version == VERSION_LIVE else "draft_build_date"
        )
        website = Website.objects.get(pk=website_pk)
        build_date = getattr(website, build_date_field)
        if not build_date or website.unpublish_status or both_versions:
            # Live first, so a failed draft upsert cannot leave the public builds stale
            versions = [VERSION_LIVE, VERSION_DRAFT] if both_versions else [version]
            # Same prefix and theme slug as the extra theme site pipelines
            theme_kwargs = [
                {},
                *[
                    {"prefix": theme_slug, "theme_slug": theme_slug}
                    for theme_slug in get_extra_course_themes(website)
                ],
            ]
            for mass_build_version in versions:
                for kwargs in theme_kwargs:
                    pipeline = api.get_mass_build_sites_pipeline(
                        mass_build_version, **kwargs
                    )
                    pipeline.upsert_pipeline()
                    offline_pipeline = api.get_mass_build_sites_pipeline(
                        mass_build_version, offline=True, **kwargs
                    )
                    offline_pipeline.upsert_pipeline()


@app.task(acks_late=True, autoretry_for=(BlockingIOError,), retry_backoff=True)
@single_task(10)
def publish_website_backend_draft(website_name: str):
    """
    Create a new backend preview for the website.
    """
    try:
        api.publish_website(website_name, VERSION_DRAFT)
        return True  # noqa: TRY300
    except:  # pylint:disable=bare-except  # noqa: E722
        log.exception("Error publishing draft site %s", website_name)
        return website_name


@app.task(acks_late=True, autoretry_for=(BlockingIOError,), retry_backoff=True)
@single_task(10)
def publish_website_backend_live(website_name: str):
    """
    Create a new backend release for the website.
    """
    try:
        api.publish_website(
            website_name,
            VERSION_LIVE,
        )
        return True  # noqa: TRY300
    except:  # pylint:disable=bare-except  # noqa: E722
        log.exception("Error publishing live site %s", website_name)
        return website_name


@app.task()
def publish_website_batch(
    website_names: list[str],
    version: str,
    *,
    prepublish: bool | None = False,
    trigger_pipeline: bool | None = True,
    commit_user_id: int | None = None,
) -> bool:
    """Call api.publish_website for a batch of websites"""
    commit_user = (
        User.objects.get(pk=commit_user_id, is_active=True)
        if commit_user_id is not None
        else None
    )
    result = True
    if trigger_pipeline and settings.CONTENT_SYNC_PIPELINE_BACKEND:
        pipeline_api = import_string(
            f"content_sync.pipelines.{settings.CONTENT_SYNC_PIPELINE_BACKEND}.SitePipeline"
        ).get_api()
    else:
        pipeline_api = None
    for name in website_names:
        try:
            backend = import_string(settings.CONTENT_SYNC_BACKEND)(
                Website.objects.get(name=name)
            )
            api.throttle_git_backend_calls(backend)
            api.publish_website(
                name,
                version,
                pipeline_api=pipeline_api,
                prepublish=prepublish,
                trigger_pipeline=trigger_pipeline,
                commit_user=commit_user,
            )
        except:  # pylint:disable=bare-except  # noqa: E722
            log.exception("Error publishing %s website %s", version, name)
            result = False
    return result


@app.task(bind=True, acks_late=True)
def publish_websites(  # pylint: disable=too-many-arguments  # noqa: PLR0913
    self,
    website_names: list[str],
    version: str,
    chunk_size: int | None = 500,
    *,
    prepublish: bool | None = False,
    no_mass_build: bool | None = False,
    sync_with_delete: bool = False,
    commit_user_id: int | None = None,
):
    """Publish live or draft versions of multiple websites in parallel batches"""
    if not settings.CONTENT_SYNC_BACKEND or not settings.CONTENT_SYNC_PIPELINE_BACKEND:
        return None
    no_mass_build = no_mass_build or api.get_mass_build_sites_pipeline(version) is None
    site_tasks = [
        publish_website_batch.s(
            name_subset,
            version,
            prepublish=prepublish,
            trigger_pipeline=no_mass_build,
            commit_user_id=commit_user_id,
        )
        for name_subset in chunks(sorted(website_names), chunk_size=chunk_size)
    ]
    if no_mass_build:
        return self.replace(celery.group(site_tasks))
    workflow = celery.chain(
        celery.group(site_tasks),
        trigger_mass_build.si(version, sync_with_delete=sync_with_delete),
    )
    return self.replace(celery.group(workflow))


@app.task(acks_late=True)
def sync_github_site_configs(
    url: str,
    files: list[str],
    commit: str | None = None,
    tag: str | None = None,
):
    """
    Sync WebsiteStarter objects from github
    """
    kwargs = {"commit": commit}
    if tag is not None:
        kwargs["tag"] = tag
    github.sync_starter_configs(url, files, **kwargs)


@app.task(acks_late=True)
def check_incomplete_publish_build_statuses():  # noqa: C901
    """
    Check statuses of concourse builds that have not been updated in a reasonable amount of time
    """  # noqa: E501
    if not settings.CONTENT_SYNC_PIPELINE_BACKEND:
        return
    now = now_in_utc()
    wait_dt = now - timedelta(seconds=settings.PUBLISH_STATUS_WAIT_TIME)
    cutoff_dt = now - timedelta(seconds=settings.PUBLISH_STATUS_CUTOFF)
    for website in (
        Website.objects.exclude(
            (
                Q(draft_publish_status__isnull=True)
                | Q(draft_publish_status__in=PUBLISH_STATUSES_FINAL)
            )
            & (
                Q(live_publish_status__isnull=True)
                | Q(live_publish_status__in=PUBLISH_STATUSES_FINAL)
            )
        )
        .filter(
            Q(draft_publish_status_updated_on__lte=wait_dt)
            | Q(live_publish_status_updated_on__lte=wait_dt)
        )
        .iterator()
    ):
        try:
            versions_to_check = []
            if (
                website.draft_publish_status not in PUBLISH_STATUSES_FINAL
                and website.draft_publish_status_updated_on
                and website.draft_publish_status_updated_on <= wait_dt
            ):
                versions_to_check.append(
                    (
                        VERSION_DRAFT,
                        website.draft_publish_status_updated_on,
                        website.draft_publish_status,
                    )
                )
            if (
                website.live_publish_status not in PUBLISH_STATUSES_FINAL
                and website.live_publish_status_updated_on
                and website.live_publish_status_updated_on <= wait_dt
            ):
                versions_to_check.append(
                    (
                        VERSION_LIVE,
                        website.live_publish_status_updated_on,
                        website.live_publish_status,
                    )
                )
            for version, update_dt, last_status in versions_to_check:
                build_id = getattr(website, f"latest_build_id_{version}")
                if build_id is not None:
                    pipeline = api.get_site_pipeline(website)
                    try:
                        status = pipeline.get_build_status(build_id)
                    except HTTPError as err:
                        if err.response.status_code == 404:  # noqa: PLR2004
                            log.error(  # noqa: TRY400
                                "Could not find %s build %s for %s",
                                version,
                                build_id,
                                website.name,
                            )
                            status = PUBLISH_STATUS_ERRORED
                        else:
                            raise
                    if status not in PUBLISH_STATUSES_FINAL and update_dt <= cutoff_dt:
                        # Abort so another attempt can be made
                        pipeline.abort_build(build_id)
                        status = PUBLISH_STATUS_ABORTED
                    if status != last_status:
                        update_website_status(
                            website, version, status, now, build_id=build_id
                        )
        except:  # pylint: disable=bare-except  # noqa: E722
            log.exception(
                "Error updating publishing status for website %s", website.name
            )


@app.task(acks_late=True)
def update_websites_in_root_website(
    *, commit_user_id: int | None = None, website_short_ids: list[str] | None = None
):
    """Rebuild root listings for the selected websites, or all websites if omitted."""
    if settings.CONTENT_SYNC_BACKEND:
        commit_user = (
            User.objects.get(pk=commit_user_id, is_active=True)
            if commit_user_id is not None
            else None
        )
        if website_short_ids == []:
            return
        root_website = Website.objects.get(name=settings.ROOT_WEBSITE_NAME)
        # Get all sites, minus any sites that have never been successfully published
        # and have downloading disabled
        sites = get_publishable_sites(is_offline=True)
        # Exclude the root website
        sites = sites.exclude(name=settings.ROOT_WEBSITE_NAME)
        content_filter = Q(website=root_website, type=CONTENT_TYPE_WEBSITE)
        listing_filter = content_filter & Q(dirpath=WEBSITE_LISTING_DIRPATH)
        listings = WebsiteContent.bulk_objects
        if website_short_ids is not None:
            sites = sites.filter(short_id__in=website_short_ids)
            # Scope by every selected site, including those no longer publishable
            listing_filter &= Q(filename__in=website_short_ids)
            content_filter = listing_filter
            listings = listings.filter(listing_filter)

        # Remove the root website's listings for sites that are no longer publishable.
        # Test sites are never publishable, so their listings are kept.
        WebsiteContent.objects.filter(listing_filter).exclude(
            filename__in=sites.values("short_id")
        ).exclude(
            filename__in=Website.objects.filter(
                name__in=settings.OCW_TEST_SITE_SLUGS
            ).values("short_id")
        ).delete()

        fields = [
            "website",
            "type",
            "title",
            "dirpath",
            "filename",
            "is_page_content",
            "metadata",
        ]
        with listings.bulk_update_or_create_context(
            fields, match_field="filename", batch_size=100
        ) as bulk_update:
            for website in sites:
                version = (
                    VERSION_DRAFT
                    if (
                        website.draft_publish_date is not None
                        and website.publish_date is None
                    )
                    else VERSION_LIVE
                )
                bulk_update.queue(
                    WebsiteContent(
                        website=root_website,
                        type=CONTENT_TYPE_WEBSITE,
                        title=website.title,
                        dirpath=WEBSITE_LISTING_DIRPATH,
                        filename=website.short_id,
                        is_page_content=True,
                        metadata=get_website_in_root_website_metadata(website, version),
                    )
                )

        website_content = WebsiteContent.objects.filter(content_filter)
        with ContentSyncState.objects.bulk_update_or_create_context(
            ["content", "current_checksum"], match_field="content", batch_size=100
        ) as bulk_update:
            for content in website_content:
                bulk_update.queue(
                    ContentSyncState(
                        content=content, current_checksum=content.calculate_checksum()
                    )
                )
        backend = api.get_sync_backend(website=root_website)
        # Include the soft-deleted listings, so the sync removes them from git
        backend.sync_all_content_to_backend(
            query_set=WebsiteContent.all_objects.filter(content_filter),
            commit_user=commit_user,
        )


@app.task(acks_late=True)
def update_website_in_root_website(
    website, version, *, commit_user: User | None = None
):
    """
    Create or update a WebsiteContent object of type website in the website denoted by settings.ROOT_WEBSITE_NAME

    Args:
        website (Website): The Website to look up
        version (string): The version (draft / live)
        commit_user (User | None): Active Studio user credited for the listing
    """  # noqa: E501
    if (
        website.name != settings.ROOT_WEBSITE_NAME
        and WebsiteContent.objects.filter(website=website, type="sitemetadata").exists()
    ):
        root_website = Website.objects.get(name=settings.ROOT_WEBSITE_NAME)
        root_has_unpublished = (
            root_website.has_unpublished_live
            if version == VERSION_LIVE
            else root_website.has_unpublished_draft
        )
        (
            website_content,
            _created,
        ) = WebsiteContent.all_objects.update_or_create(
            website=root_website,
            dirpath=WEBSITE_LISTING_DIRPATH,
            filename=website.short_id,
            defaults={
                "title": website.title,
                "type": CONTENT_TYPE_WEBSITE,
                "is_page_content": True,
                "metadata": get_website_in_root_website_metadata(website, version),
            },
        )
        listing = WebsiteContent.objects.filter(pk=website_content.pk)
        backend = api.get_sync_backend(website=root_website)
        backend.sync_all_content_to_backend(query_set=listing, commit_user=commit_user)
        if not root_has_unpublished:
            # Only mass_publish limits the root publish to this listing.
            api.publish_website(
                root_website.name,
                version,
                trigger_pipeline=False,
                commit_user=commit_user,
                query_set=listing if commit_user is not None else None,
            )


@app.task(acks_late=True)
def remove_website_in_root_website(
    website, version="draft", *, commit_user: User | None = None
):
    """
    Delete a WebsiteContent object of type website in the root website and
    trigger rebuild.

    Args:
        website (Website): The Website to remove from the root website
        version (str): The pipeline version to rebuild (draft or live),
            defaults to draft
        commit_user (User | None): Active Studio user credited for the removal

    Returns:
        bool: True if a listing was removed, False if there was none to remove
    """
    if website.name != settings.ROOT_WEBSITE_NAME:
        root_website = Website.objects.get(name=settings.ROOT_WEBSITE_NAME)
        website_content = WebsiteContent.objects.filter(
            website=root_website,
            type="website",
            title=website.title,
            dirpath=WEBSITE_LISTING_DIRPATH,
            filename=website.short_id,
            is_page_content=True,
        ).first()
        if website_content is None:
            log.info("No root website listing to remove for %s", website.name)
            return False
        listing_pk = website_content.pk
        website_content.delete()
        backend = api.get_sync_backend(website=root_website)
        if commit_user is None:
            backend.sync_all_content_to_backend()
        else:
            backend.sync_all_content_to_backend(
                query_set=WebsiteContent.all_objects.filter(pk=listing_pk),
                commit_user=commit_user,
            )

        # Trigger root website pipeline to rebuild with updated content
        if settings.CONTENT_SYNC_PIPELINE_BACKEND:
            pipeline = api.get_site_pipeline(root_website)
            pipeline.trigger_pipeline_build(version)
        return True
    return False


@app.task(acks_late=True)
def backpopulate_archive_videos_batch(
    bucket,
    prefix,
    website_names: list[str],
):  # pylint:disable=too-many-locals
    """Populate archive videos from batches of legacy websites"""
    error_messages = ""
    s3 = get_boto3_resource("s3")
    for website_name in website_names:
        website = Website.objects.get(name=website_name)
        videos = WebsiteContent.objects.filter(website=website).exclude(
            metadata__video_files__archive_url__isnull=True
        )
        for video in videos:
            archive_url = video.metadata["video_files"]["archive_url"]
            if archive_url:
                archive_path = urlparse(archive_url).path
                archive_path, filename = os.path.split(archive_path)
                parent_folder = archive_path.split("/")[-1:][0]
                archive_path = os.path.join(parent_folder, filename)  # noqa: PTH118
                extra_args = {"ACL": "public-read"}
                source_s3_path = os.path.join(  # noqa: PTH118
                    prefix, archive_path
                ).lstrip("/")
                online_destination_s3_path = os.path.join(  # noqa: PTH118
                    website.url_path,
                    os.path.basename(archive_path),  # noqa: PTH119
                )
                offline_destination_s3_path = os.path.join(  # noqa: PTH118
                    website.url_path,
                    "static_resources",
                    os.path.basename(archive_path),  # noqa: PTH119
                )
                try:
                    s3.Object(bucket, source_s3_path).load()
                    online_destination_buckets = [
                        settings.AWS_STORAGE_BUCKET_NAME,
                        settings.AWS_PREVIEW_BUCKET_NAME,
                        settings.AWS_PUBLISH_BUCKET_NAME,
                    ]
                    offline_destination_buckets = [
                        settings.AWS_OFFLINE_PREVIEW_BUCKET_NAME,
                        settings.AWS_OFFLINE_PUBLISH_BUCKET_NAME,
                    ]
                    for destination_bucket in online_destination_buckets:
                        s3.meta.client.copy(
                            {
                                "Bucket": bucket,
                                "Key": source_s3_path,
                            },
                            destination_bucket,
                            online_destination_s3_path,
                            extra_args,
                        )
                    for destination_bucket in offline_destination_buckets:
                        s3.meta.client.copy(
                            {
                                "Bucket": bucket,
                                "Key": source_s3_path,
                            },
                            destination_bucket,
                            offline_destination_s3_path,
                            extra_args,
                        )
                except botocore.exceptions.ClientError:
                    error_message = f"Could not find {source_s3_path} in {bucket}"
                    log.error(error_message)  # noqa: TRY400
                    if error_messages != "":
                        error_messages += ", "
                    error_messages += error_message
    return error_messages if error_messages else True


@app.task(bind=True)
def backpopulate_archive_videos(  # pylint: disable=too-many-arguments
    self,
    bucket: str,
    prefix: str,
    website_names: list[str],
    chunk_size=500,
):
    """Chunk and group batches of legacy video backpopulate tasks for a specified list of websites"""  # noqa: E501
    tasks = []
    for website_subset in chunks(
        sorted(website_names),
        chunk_size=chunk_size,
    ):
        tasks.append(  # noqa: PERF401
            backpopulate_archive_videos_batch.s(
                bucket,
                prefix,
                website_subset,
            )
        )
    return self.replace(celery.group(tasks))
